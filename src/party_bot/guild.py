from __future__ import annotations

import discord
from dataclasses import replace

from party_bot.parties.models import RoleInfo
from party_bot.events.definition import EventDefinition, EventInstance
from party_bot.services.settings import DEFAULT_FEEDBACK_MESSAGE, PARTY_CHANNEL_SETTINGS, RECRUITMENT_SETTINGS, force_label


class Guild:
    def __init__(self, guild, client):
        self.GUILD:discord.Guild = client.get_guild(guild) # ギルド

        self.DEV_CH:discord.TextChannel = None # デベロッパーチャンネル
        self.PARTY_CH:discord.TextChannel | discord.CategoryChannel = None # 募集チャンネル
        self.PARTY_LOG:discord.TextChannel = None # パーティログチャンネル
        self.RECRUIT_LOG_CH:discord.TextChannel = None # 募集ログチャンネル
        self.channel_settings = {}
        self.recruitment_settings = {}
        self.feedback_message = DEFAULT_FEEDBACK_MESSAGE
        self.recruitingMessageDirectory = f"guilds/{guild}/recruitingMessage"

        self.selected_force_ids: set[int | None] = set()
        self.events:list[EventInstance] = [] # 進行中または今後予定されているイベント
        self.reboot_handled = False
        self.checkpoint = lambda: None
        self.force_ids_from_config = False
        self.auto_settings = None
        self.auto_definition = None
        self.force_names = {}

        # リアクション
        self.RECRUITING_EMOJI:discord.Emoji = None # 参加リアクション
        self.FULLPARTY_EMOJI:discord.Emoji = None
        self.LIGHTPARTY_EMOJI:discord.Emoji = None
        self.MEMBER_ROLE:discord.Role = None
        self.PRIORITY_ROLE:discord.Role = None # フルパーティ動的参加優先権ロール
        self.STATIC_PRIORITY_ROLE:discord.Role = None # 静的参加優先権ロール
        self.MASTER_ROLE:discord.Role = None # マスターロール
        self.LIGHT_PARTY_ROLE:discord.Role = None # ライトパーティロール

        self.ROLES:dict[discord.Role, RoleInfo] = None


    def set_channel(self, target, setting, channel=None):
        self.channel_settings[target] = setting
        _, attribute = PARTY_CHANNEL_SETTINGS[target]
        if attribute is not None:
            setattr(self, attribute, channel)

    def set_recruitment_setting(self, target, value_id, value):
        self.recruitment_settings[target] = value_id
        _, attribute = RECRUITMENT_SETTINGS[target]
        setattr(self, attribute, value)

    def formation_role_label(self, role):
        if role is None:
            return "削除済みロール"
        info = self.ROLES.get(role)
        return str(info.emoji) if info and info.emoji else role.name

    def add_event(self, definition: EventDefinition) -> EventInstance:
        if not definition.is_configured:
            raise ValueError("An event needs a title and start time")
        event = EventInstance(definition)
        self.assign_event_color(event)
        self.events.append(event)
        return event

    def assign_event_color(self, event, *, others=()):
        """Reserve an exact RGB value among this guild's unfinished events."""
        used = {other.color for other in (*self.events, *others) if other is not event and not other.completed}
        while event.color in used:
            event.color = event.color % 0xFFFFFF + 1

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
            recruit_before = self.auto_definition.recruit_before if self.auto_definition else 30
            if entry.datetime <= now + timedelta(minutes=recruit_before) and key not in existing:
                continue
            title = force_label(force_id, self.force_names)
            formation = (dict(self.auto_definition.formation) if self.auto_definition and self.auto_definition.formation is not None else
                         {role.id: info.count for role, info in self.ROLES.items()} if self.ROLES else None)
            definition = replace(self.auto_definition or EventDefinition(), title=title, starts_at=entry.datetime,
                                 force_id=force_id, formation=formation)
            selected[key] = existing.get(key) or EventInstance(
                definition,
                scheduled=True, persistent=True, publish_to_discord=True,
                schedule_starts_at=entry.datetime, checkpoint=self.checkpoint)
            self.update_auto_definition(selected[key], now)
            if key not in existing:
                self.assign_event_color(selected[key], others=selected.values())
        retained = [event for event in self.events
                    if event.persistent and (not event.scheduled or event.completed
                                            or event.schedule_override and event.definition.force_id in self.selected_force_ids)
                    or not event.completed and (event.is_live or not event.scheduled or (
                        event.definition.force_id in self.selected_force_ids
                        and event.recruit_at <= now < event.ends_at))]
        retained_ids = {event.event_id for event in retained}
        retained.extend(event for event in selected.values() if event.event_id not in retained_ids)
        for event in retained:
            if (event.scheduled and event.persistent and not event.publish_to_discord
                    and not event.completed and not event.cancelled and event.starts_at > now):
                event.publish_to_discord = True
        self.events[:] = sorted(retained, key=lambda event: (event.starts_at, event.event_id))
        self.checkpoint()

    def update_auto_definition(self, event, now):
        """Apply automatic settings while preserving started and individually edited events."""
        if (not event.scheduled or event.completed
                or event.is_live or event.schedule_override or now >= event.recruit_at):
            return
        event.definition = replace(event.definition, title=force_label(event.definition.force_id, self.force_names))
        defaults = self.auto_definition
        if defaults is None:
            return
        event.definition = replace(
            event.definition,
            formation=dict(defaults.formation) if defaults.formation is not None else None,
            formation_before=defaults.formation_before, recruit_before=defaults.recruit_before, remind_before=defaults.remind_before,
            end_after=defaults.end_after, light_party_limit=defaults.light_party_limit,
            create_feedback_threads=defaults.create_feedback_threads)
