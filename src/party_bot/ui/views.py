from __future__ import annotations

from asyncio import Lock
from dataclasses import dataclass
from datetime import datetime as dt
from typing import Any, Awaitable, Callable
from time import monotonic
import subprocess

import discord
from bot_common.messages import message_box

from party_bot.services.defense_schedule import now_jst
from party_bot.support_utils import formation_summary


@dataclass(frozen=True)
class ViewContext:
    get_guild: Callable[[], Any]
    get_event: Callable[[], Any]
    search_party: Callable[..., Any]
    light_party_type: type
    speed_party_type: type
    make_participant: Callable[..., Any]
    make_guest: Callable[[], Any]
    check_role_right: Callable[..., Awaitable[bool]]
    create_party: Callable[..., Awaitable[None]]
    format_recruit_message: Callable[[str, dt, int], str]
    report_error: Callable[[Exception], None]
    reboot: Callable[..., Awaitable[None]]
    schedule_reboot: Callable[[discord.TextChannel | bool], None]

    @property
    def guild(self):
        return self.get_guild()

    @property
    def event(self):
        return self.get_event()

    @property
    def roles(self):
        return self.event.roles(self.guild)

    @property
    def recruitment_emoji(self):
        return self.event.recruitment_emoji(self.guild)


class EventView(discord.ui.View):
    """Controls belong to a single event and share its mutation lock."""

    def __init__(self, *items, duration=None, timeout=None, disable_on_timeout=True, context):
        self.context = context
        if duration is not None and context.event is not None:
            duration = min(duration, max(0, (context.event.ends_at - now_jst()).total_seconds()))
        self.duration = duration
        self.deadline = monotonic() + duration if duration is not None else None
        super().__init__(*items, timeout=duration if duration is not None else timeout,
                         disable_on_timeout=False if duration is not None else disable_on_timeout)

    async def _scheduled_task(self, item, interaction):
        if self.deadline is not None:
            remaining = self.deadline - monotonic()
            if remaining <= 0:
                await interaction.response.send_message('この操作の受付期限は終了しています', ephemeral=True)
                return
            self.timeout = remaining
        await super()._scheduled_task(item, interaction)

    def _start_listening_from_store(self, store):
        if self.deadline is not None:
            self.timeout = max(0.001, self.deadline - monotonic())
        super()._start_listening_from_store(store)

    async def on_timeout(self):
        self.disable_all_items()
        if self.message:
            await self.message.edit(view=self)

    def active(self):
        event = self.context.event
        return (event is not None and not getattr(event, 'completed', False)
                and getattr(event, 'failed_phase', None) is None)

    async def ensure_active(self, interaction):
        if self.deadline is not None and monotonic() >= self.deadline:
            await interaction.response.send_message('この操作の受付期限は終了しています', ephemeral=True)
            return False
        if not self.active():
            await interaction.response.send_message('このイベントは終了または停止しています', ephemeral=True)
            return False
        return True

    async def interaction_check(self, interaction):
        if not await self.ensure_active(interaction):
            return False
        if self.context.guild.MEMBER_ROLE not in interaction.user.roles:
            await interaction.response.send_message('参加権がありません', ephemeral=True, delete_after=5)
            return False
        return True

    def party_for(self, interaction):
        return self.context.search_party(interaction.message, self.context.event.parties or [])

    async def owned_party(self, interaction):
        if not await self.interaction_check(interaction):
            return None
        party = self.party_for(interaction)
        if party is None or not party.isMember(interaction.user):
            await interaction.response.send_message('パーティ外からの操作はできません', ephemeral=True, delete_after=5)
            return None
        return party


class ApproveView(EventView):
    def party_for(self, interaction):
        return self.context.search_party(interaction.channel, self.context.event.parties or [])

    async def on_timeout(self):
        if self.context.event is not None and not self.context.event.completed and self.message:
            async with self.context.event.mutation():
                party = self.context.search_party(self.message.channel, self.context.event.parties or [])
                member = party.joins.pop(self.message, None) if party else None
                if member is not None:
                    if party.message:
                        await party.message.remove_reaction(self.context.recruitment_emoji, member)
                    await self.context.event.channel(self.context.guild).send(
                        f'{member.mention} パーティ{party.number}の参加申請がタイムアウト', delete_after=30)
        await super().on_timeout()

    @discord.ui.button(label='承認', style=discord.ButtonStyle.blurple)
    async def approve(self, button, interaction):
        if not await self.ensure_active(interaction):
            return
        async with self.context.event.mutation():
            party = await self.owned_party(interaction)
            if party is None:
                return
            member = party.joins.get(interaction.message)
            if member is None:
                await interaction.response.send_message('この参加申請は終了しています', ephemeral=True)
                return
            if party.membersNum() >= party.limit:
                await party.removeJoinRequest(member)
                await interaction.response.send_message('パーティは満員です', ephemeral=True)
                return
            if any(isinstance(p, self.context.speed_party_type) and p.isMember(member)
                   for p in self.context.event.parties or []):
                await interaction.response.send_message('フルパーティメンバは移動できません', ephemeral=True)
                return
            await interaction.response.defer()
            for previous in self.context.event.parties or []:
                if (isinstance(previous, self.context.light_party_type)
                        and previous is not party and previous.isMember(member)):
                    await previous.removeMember(member)
                    break
            await party.removeJoinRequest(member)
            roles = set(member.roles) & set(self.context.roles)
            await party.joinMember(self.context.make_participant(member, roles))
            self.disable_all_items()
            self.stop()
            await interaction.message.edit(view=DummyApproveView())


class DummyApproveView(discord.ui.View):
    def __init__(self, *items, timeout=None, disable_on_timeout=True):
        super().__init__(*items, timeout=timeout, disable_on_timeout=disable_on_timeout)

    @discord.ui.button(label='承認', disabled=True, style=discord.ButtonStyle.blurple)
    async def approve(self, button, interaction):
        pass


class PartyView(EventView):
    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        party = self.party_for(interaction)
        if party is None or not party.isMember(interaction.user):
            await interaction.response.send_message('パーティ外からの操作はできません', ephemeral=True, delete_after=5)
            return False
        return True

    @discord.ui.button(label='パーティを抜ける', style=discord.ButtonStyle.gray, row=2)
    async def leaveParty(self, button, interaction):
        if not await self.ensure_active(interaction):
            return
        async with self.context.event.mutation():
            party = await self.owned_party(interaction)
            if party is None:
                return
            await interaction.response.defer()
            await party.removeMember(interaction.user)
            if party.thread and party in (self.context.event.parties or []):
                await party.thread.remove_user(interaction.user)

    @discord.ui.button(label='ゲスト追加', style=discord.ButtonStyle.green, row=1)
    async def addGuest(self, button, interaction):
        if not await self.ensure_active(interaction):
            return
        async with self.context.event.mutation():
            party = await self.owned_party(interaction)
            if party is None:
                return
            if party.membersNum() >= party.limit:
                await interaction.response.send_message('パーティは満員です', ephemeral=True)
                return
            await interaction.response.defer()
            await party.joinMember(self.context.make_guest())

    @discord.ui.button(label='ゲスト削除', style=discord.ButtonStyle.red, row=1)
    async def removeGuest(self, button, interaction):
        if not await self.ensure_active(interaction):
            return
        async with self.context.event.mutation():
            party = await self.owned_party(interaction)
            if party is None:
                return
            await interaction.response.defer()
            await party.removeGuest()


class FormationTopView(EventView):
    @discord.ui.button(label='新規パーティ生成', style=discord.ButtonStyle.blurple)
    async def newPartyButton(self, button, interaction):
        if not await self.ensure_active(interaction):
            return
        async with self.context.event.mutation():
            if not await self.interaction_check(interaction):
                return
            if not (set(interaction.user.roles) & set(self.context.roles)):
                await interaction.response.send_message('ロールが設定されていません', ephemeral=True)
                return
            if self.context.event.parties is None:
                await interaction.response.send_message('編成がまだ完了していません', ephemeral=True)
                return
            if any(isinstance(p, self.context.speed_party_type) and p.isMember(interaction.user)
                   for p in self.context.event.parties):
                await interaction.response.send_message('フルパーティメンバは新規パーティを生成できません', ephemeral=True)
                return
            await interaction.response.defer()
            for party in list(self.context.event.parties):
                if isinstance(party, self.context.light_party_type) and party.isMember(interaction.user):
                    await party.removeMember(interaction.user)
                    break
            await self.context.create_party(interaction.user, free=True, event=self.context.event)


class RecruitView(EventView):
    def __init__(self, msg, duration=None, *items, **kwargs):
        self.msg = msg
        super().__init__(*items, duration=duration, **kwargs)

    async def recruitment_open(self, interaction):
        if not await self.interaction_check(interaction):
            return False
        event = self.context.event
        if (event.parties is not None or not event.recruit_at
                <= now_jst() < event.formation_at):
            await interaction.response.send_message('募集受付は終了しています', ephemeral=True)
            return False
        return True

    @discord.ui.button(label='参加', style=discord.ButtonStyle.green)
    async def joinRecruit(self, button, interaction):
        if not await self.ensure_active(interaction):
            return
        async with self.context.event.mutation():
            if not await self.recruitment_open(interaction):
                return
            if not set(interaction.user.roles) & set(self.context.roles):
                await interaction.response.send_message('ロールが設定されていません', ephemeral=True)
                return
            members = self.context.event.recruiting_members
            if interaction.user in members:
                await interaction.response.send_message('参加済です', ephemeral=True)
                return
            members.append(interaction.user)
            await interaction.response.send_message('参加を受け付けました', ephemeral=True, delete_after=10)
            await self.update_recruitment(interaction)

    @discord.ui.button(label='辞退', style=discord.ButtonStyle.red)
    async def leaveRecruit(self, button, interaction):
        if not await self.ensure_active(interaction):
            return
        async with self.context.event.mutation():
            if not await self.recruitment_open(interaction):
                return
            members = self.context.event.recruiting_members
            if interaction.user in members:
                members.remove(interaction.user)
                await interaction.message.remove_reaction(self.context.recruitment_emoji, interaction.user)
            await interaction.response.send_message('辞退を受け付けました', ephemeral=True, delete_after=10)
            await self.update_recruitment(interaction, remove=True)

    async def update_recruitment(self, interaction, *, remove=False):
        event = self.context.event
        await interaction.message.edit(**message_box(self.context.format_recruit_message(self.msg, event.starts_at, len(event.recruiting_members)), event=event))
        marker = ':red_square:' if remove else ':green_square:'
        log = now_jst().strftime('[%y-%m-%d %H:%M]') + f' {marker} {interaction.user.display_name}\n現在の参加者:'
        log += ''.join(f' {member.display_name}' for member in event.recruiting_members)
        await self.context.guild.RECRUIT_LOG_CH.send(log)


class EventListView(discord.ui.View):
    PAGE_SIZE = 2

    def __init__(self, state, events, page, *, user_id, open_event):
        self.pages = max(1, (len(events) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        if not 1 <= page <= self.pages:
            raise ValueError(f'ページは1〜{self.pages}を指定してください')
        super().__init__(disable_on_timeout=True)
        self.state = state
        self.events = events
        self.user_id, self.open_event = user_id, open_event
        self._page_lock = Lock()
        self.event_select = None
        if events:
            self.event_select = discord.ui.Select(placeholder='操作するイベントを選ぶ', row=1)
            self.event_select.callback = self.select_event
            self.add_item(self.event_select)
        self._set_page(page)

    def page_events(self):
        start = (self.page - 1) * self.PAGE_SIZE
        return self.events[start:start + self.PAGE_SIZE]

    def _set_page(self, page):
        self.page = page
        self.previous_page.disabled = page == 1
        self.page_number.label = f'{page}/{self.pages}'
        self.next_page.disabled = page == self.pages
        if self.event_select is not None:
            self.event_select.options = [
                discord.SelectOption(label=event.title[:100], value=event.event_id,
                                     description=f'{event.starts_at:%Y/%m/%d %H:%M} / {event.event_id[:8]}')
                for event in self.page_events()
            ]

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id and interaction.guild_id == self.state.GUILD.id:
            return True
        await interaction.response.send_message('この一覧は開いたユーザーだけが操作できます', ephemeral=True)
        return False

    async def select_event(self, interaction):
        values = self.event_select.values
        event = next((event for event in self.page_events() if values and event.event_id == values[0]), None)
        if event is None:
            await interaction.response.send_message('現在のページからイベントを選び直してください', ephemeral=True)
            return
        await self.open_event(interaction, event)

    def payload(self):
        embeds = []
        for event in self.page_events():
            status = ("取消済み" if event.cancelled else "終了" if event.completed else
                      "停止中" if event.failed_phase else "進行中" if event.is_live else "予定")
            channel_id = (getattr(event.created_channel, "id", None)
                          or event.definition.channel_id
                          or getattr(getattr(event.recruiting_message, "channel", None), "id", None)
                          or self.state.PARTY_CH.id)
            kind = "自動" if event.scheduled else "手動"
            lines = [f"`{event.event_id[:8]}` {event.title} [{kind}・{status}]\n"
                     f"{event.starts_at:%Y-%m-%d %H:%M} 〜 {event.ends_at:%Y-%m-%d %H:%M}（日本時間） / <#{channel_id}>"]
            reminder = (f"{event.remind_at:%m/%d %H:%M}（{event.definition.remind_before}分前）"
                        if event.remind_at else "なし")
            lines.append(f"募集 {event.recruit_at:%m/%d %H:%M}（{event.definition.recruit_before}分前） / "
                         f"編成 {event.formation_at:%m/%d %H:%M}（{event.definition.formation_before}分前） / 通知 {reminder} / 終了 {event.definition.end_after}分後")
            feedback = "作成する" if event.definition.create_feedback_threads else "作成しない"
            lines.append(f"小規模パーティ定員: {event.definition.light_party_limit}人 / 報告スレッド: {feedback}")
            try:
                formation = event.roles(self.state)
                lines.append("編成: " + formation_summary((info.label, info.count) for info in formation.values()))
            except ValueError:
                lines.append("編成: 設定したロールが見つかりません")
            if event.error:
                lines.append(f"理由: {event.error[:150]}")
            embeds.extend(message_box("\n".join(lines), event=event)["embeds"])
        return dict(embeds=embeds or message_box("イベントはありません")["embeds"],
                    view=self, allowed_mentions=discord.AllowedMentions.none())

    async def _move_page(self, interaction, offset):
        async with self._page_lock:
            previous = self.page
            page = previous + offset
            if not 1 <= page <= self.pages:
                await interaction.response.defer()
                return
            self._set_page(page)
            try:
                await interaction.response.edit_message(**self.payload())
            except Exception:
                self._set_page(previous)
                raise

    @discord.ui.button(label='<', style=discord.ButtonStyle.primary, row=0)
    async def previous_page(self, button, interaction):
        await self._move_page(interaction, -1)

    @discord.ui.button(label='1/1', style=discord.ButtonStyle.gray, disabled=True, row=0)
    async def page_number(self, button, interaction):
        pass

    @discord.ui.button(label='>', style=discord.ButtonStyle.primary, row=0)
    async def next_page(self, button, interaction):
        await self._move_page(interaction, 1)


class RebootView(discord.ui.View):
    def __init__(self, *, context, user_id, guild_id):
        self.context = context
        self.user_id = user_id
        self.guild_id = guild_id
        super().__init__(timeout=60, disable_on_timeout=True)

    async def interaction_check(self, interaction):
        if (self.is_finished() or interaction.guild is None or interaction.guild.id != self.guild_id
                or interaction.user.id != self.user_id):
            await interaction.response.send_message('この画面は開始したユーザーだけが操作できます', ephemeral=True)
            return False
        return True

    async def finish(self, interaction, message):
        self.disable_all_items()
        self.stop()
        await interaction.response.edit_message(content=message, view=self)

    @discord.ui.button(label='全イベント終了後に再起動', style=discord.ButtonStyle.green)
    async def scheduleReboot(self, button, interaction):
        if not await self.interaction_check(interaction):
            return
        self.context.schedule_reboot(interaction.channel)
        await self.finish(interaction, '進行中の全イベントが終了してから再起動します')

    @discord.ui.button(label='すぐに再起動', style=discord.ButtonStyle.red)
    async def justReboot(self, button, interaction):
        await self.restart_now(interaction)

    @discord.ui.button(label='安定版再起動', style=discord.ButtonStyle.red)
    async def stableReboot(self, button, interaction):
        await self.restart_now(interaction, stable=True)

    async def restart_now(self, interaction, *, stable=False):
        if not await self.interaction_check(interaction):
            return
        await self.finish(interaction, '安定版で再起動します' if stable else 'すぐに再起動します')
        try:
            if stable:
                await self.context.reboot(stable=True)
            else:
                await self.context.reboot(force=True)
        except (OSError, subprocess.SubprocessError) as error:
            self.context.report_error(error)
            await interaction.followup.send(
                '再起動に失敗しました。Botは継続稼働しています。'
                '安定版の場合はmainブランチの有無と作業ツリーの変更を確認し、/f-bot restart で再試行してください。',
                ephemeral=True)
