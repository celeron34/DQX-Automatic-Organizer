from __future__ import annotations

import discord

from party_bot.parties.models import RoleInfo
from party_bot.events.definition import EventDefinition, EventInstance


class Guild:
    def __init__(self, guild, client):
        self.GUILD:discord.Guild = client.get_guild(guild) # ギルド

        self.DEV_CH:discord.TextChannel = None # デベロッパーチャンネル
        self.PARTY_CH:discord.TextChannel = None # 募集チャンネル
        self.PARTY_LOG:discord.TextChannel = None # パーティログチャンネル
        self.RECRUIT_LOG_CH:discord.TextChannel = None # 募集ログチャンネル
        self.recruitingMessageDirectory = f"guilds/{guild}/recruitingMessage"

        self.selected_force_ids: set[int | None] = set()
        self.events:list[EventInstance] = [] # 進行中または今後予定されているイベント
        self.reboot_handled = False
        self.checkpoint = lambda: None
        self.force_ids_from_config = False

        # リアクション
        self.RECRUITING_EMOJI:discord.Emoji = None # 参加リアクション
        self.FULLPARTY_EMOJI:discord.Emoji = None
        self.LIGHTPARTY_EMOJI:discord.Emoji = None
        self.MEMBER_ROLE:discord.Role = None
        self.PRIORITY_ROLE:discord.Role = None # フルパーティ動的参加優先権ロール
        self.STATIC_PRIORITY_ROLE:discord.Role = None # 静的参加優先権ロール
        self.MASTER_ROLE:discord.Role = None # マスターロール
        self.LITE_PARTY_ROLE:discord.Role = None # ライトパーティロール

        self.ROLES:dict[discord.Role, RoleInfo] = None


    def add_event(self, definition: EventDefinition) -> EventInstance:
        if not definition.is_configured:
            raise ValueError("An event needs a title and start time")
        event = EventInstance(definition)
        self.events.append(event)
        return event

    def sync_schedule(self, entries, now=None):
        """Refresh selected future slots without replacing live/manual instances."""
        from datetime import timedelta
        from party_bot.events.party_event import now_jst
        now = now or now_jst()
        existing = {event.schedule_key: event for event in self.events if event.scheduled}
        selected = {}
        for entry in entries:
            force_id = None if entry.is_all_forces else entry.force_id
            if force_id not in self.selected_force_ids or entry.datetime + timedelta(hours=1) <= now:
                continue
            key = (entry.datetime, force_id)
            if entry.datetime <= now + timedelta(minutes=30) and key not in existing:
                continue
            title = "全兵団" if force_id is None else f"兵団ID {force_id}"
            selected[key] = existing.get(key) or EventInstance(
                EventDefinition(title=title, starts_at=entry.datetime, force_id=force_id,
                                formation={role.id: info.count for role, info in self.ROLES.items()} if self.ROLES else None),
                scheduled=True, persistent=True, schedule_starts_at=entry.datetime, checkpoint=self.checkpoint)
        retained = [event for event in self.events
                    if event.persistent and (not event.scheduled or event.completed
                                            or event.schedule_override and event.definition.force_id in self.selected_force_ids)
                    or not event.completed and (event.is_live or not event.scheduled or (
                        event.definition.force_id in self.selected_force_ids
                        and event.starts_at - timedelta(minutes=30) <= now < event.starts_at + timedelta(hours=1)))]
        retained_ids = {event.event_id for event in retained}
        retained.extend(event for event in selected.values() if event.event_id not in retained_ids)
        self.events[:] = sorted(retained, key=lambda event: (event.starts_at, event.event_id))
        self.checkpoint()
