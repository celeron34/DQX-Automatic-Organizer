"""Discord side effects for one independent party event."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
import csv
import discord

from .definition import EventInstance, EventPhase
from .feedback import post_party_feedback
from ..support_utils import party_thread_name
from bot_common.messages import message_box


def now_jst():
    return datetime.now(timezone(timedelta(hours=9))).replace(tzinfo=None)


@dataclass(frozen=True)
class EventRuntime:
    get_guild: Callable[[], Any]
    client: Any
    get_directory_items: Callable[..., Any]
    recruit_message_replace: Callable[..., Any]
    create_speed_parties: Callable[..., Any]
    create_light_parties: Callable[..., Any]
    formation_top_view: Any
    party_view: Any
    print_traceback: Callable[..., Any]
    reboot: Callable[..., Any]
    get_reboot_schedule: Callable[[], Any]
    participant_type: Any
    speed_party_type: Any
    light_party_type: Any
    log_directory: Path = Path("reactionLog")


async def run_scheduled_event(runtime, now=None):
    """Advance all events; failure in one event cannot cancel another."""
    import asyncio
    now = now or now_jst()
    return await asyncio.gather(*(
        advance_event(runtime, event, now) for event in list(runtime.get_guild().events)
    ), return_exceptions=True)


async def advance_event(runtime, event: EventInstance, now=None):
    now = now or now_jst()
    async with event.lock:
        if event.completed:
            return
        for phase in event.due_phases(now):
            if phase in event.processed_phases:
                continue
            # A partially sent phase must be inspected before retrying. Expired
            # failed events can still finish and release their runtime state.
            if event.failed_phase is not None and phase is not EventPhase.FINISH:
                return
            event.phase_in_progress = phase
            event.checkpoint()
            try:
                async with event.interaction_lock:
                    await _process_phase(runtime, event, phase, now)
            except Exception as error:
                event.failed_phase = phase
                event.error = f"{type(error).__name__}: {error}"
                event.phase_in_progress = None
                event.checkpoint()
                runtime.print_traceback(error)
                channel = runtime.get_guild().DEV_CH
                if channel is not None:
                    try:
                        await channel.send(f"{event.title} {event.starts_at:%m/%d %H:%M} の{phase.value}に失敗: {event.error}", allowed_mentions=discord.AllowedMentions.none())
                    except Exception:
                        pass
                return
            event.processed_phases.add(phase)
            event.phase_in_progress = None
            event.checkpoint()


async def _process_phase(runtime, event, phase, now):
    guild = runtime.get_guild()
    channel = event.channel(guild) if phase in (EventPhase.RECRUITING, EventPhase.REMINDER) else None
    if phase is EventPhase.RECRUITING:
        event.recruiting_emoji = guild.RECRUITING_EMOJI
        if isinstance(channel, discord.CategoryChannel):
            suffix = f"-{event.starts_at:%Y%m%d-%H%M}"
            event.created_channel = await channel.create_text_channel(
                name=event.title[:100 - len(suffix)] + suffix,
                reason=f"募集イベント {event.event_id}")
            event.checkpoint()
            channel = event.created_channel
        items = [] if event.definition.recruitment_text else runtime.get_directory_items(guild.recruitingMessageDirectory)
        template = event.definition.recruitment_text
        if not template:
            template = items[-1].text if items else "{hour}時の参加者を募集します。参加者: {count}人"
        # Keep the exact template for subsequent count edits, independently of
        # configuration refreshes and other concurrently recruiting events.
        event.recruitment_template = (
            f"## {event.title}\n{event.formation_at:%m/%d %H:%M}\n{template}"
        )
        for item in items[:-1]:
            await channel.send(**message_box(runtime.recruit_message_replace(item.text, event.starts_at), event=event, notify=True), files=item.imgs)
        event.recruiting_message = await channel.send(
            **message_box(runtime.recruit_message_replace(event.recruitment_template, event.starts_at), event=event, notify=True),
            files=items[-1].imgs if items else [])
        if event.publish_to_discord:
            event.checkpoint()
        await event.recruiting_message.add_reaction(event.recruitment_emoji(guild))
    elif phase is EventPhase.REMINDER:
        if event.recruiting_message is not None:
            await channel.send(**message_box(f"{event.title} 開始 {event.starts_at:%m/%d %H:%M} / 編成 {event.formation_at:%H:%M}（日本時間） {event.recruiting_message.jump_url}", event=event))
    elif phase is EventPhase.FORMATION:
        await _form_parties(runtime, event, now)
    elif phase is EventPhase.START:
        # The application reconciles presence across all guilds after each tick.
        pass
    elif phase is EventPhase.FINISH:
        member_sum = sum(party.membersNum() for party in event.parties or [])
        await guild.PARTY_LOG.send(f"{event.starts_at:%y/%m/%d %H:%M} {event.title} 最終参加数 {member_sum}")
        event.completed = True
        if event.definition.create_feedback_threads:
            await post_party_feedback(guild, event)


async def _form_parties(runtime, event, now):
    guild = runtime.get_guild()
    channel = event.channel(guild)
    if event.recruiting_message is None:
        raise RuntimeError("Recruitment message is missing")
    await guild.GUILD.chunk()
    event.recruiting_message = await channel.fetch_message(event.recruiting_message.id)
    users = {user.id: user for user in event.recruiting_members}
    participants = []
    for user in users.values():
        # Reaction users outside the cache may be Users rather than Members.
        if not hasattr(user, "roles"):
            user = guild.GUILD.get_member(user.id)
        if user is None or guild.MEMBER_ROLE not in user.roles:
            continue
        roles = set(user.roles) & set(event.roles(guild))
        if roles:
            participants.append(runtime.participant_type(user, roles))
    priority_roles = {guild.PRIORITY_ROLE, guild.STATIC_PRIORITY_ROLE} - {None}
    participants.sort(key=lambda participant: not bool(priority_roles & set(participant.user.roles)))
    all_participants = list(participants)
    event.parties = list(runtime.create_speed_parties(participants, event))
    light_participants = [p for p in participants if guild.LIGHT_PARTY_ROLE in p.user.roles]
    event.parties.extend(runtime.create_light_parties(light_participants, len(event.parties), event))
    duration = max(0, (event.ends_at - now).total_seconds())
    event.formation_message = await channel.send(
        **message_box(f"## {event.starts_at:%H:%M} {event.title} のパーティ編成が完了しました\n参加者は ___**サーバー3**___ へ\n原則、一番上がリーダーです", event=event),
        view=runtime.formation_top_view(event=event, duration=duration))
    for party in event.parties:
        party.message = await channel.send(**message_box(party.getPartyMessage(event.roles(guild)), event=event, notify=True))
    for party in event.parties:
        name = "FullParty" if isinstance(party, runtime.speed_party_type) else "LightParty"
        party.thread = await party.message.create_thread(name=party_thread_name(event.title, name, party.number), auto_archive_duration=60)
        if isinstance(party, runtime.light_party_type):
            if party.membersNum() < party.limit:
                await party.message.add_reaction(event.recruitment_emoji(guild))
            party.threadControlMessage = await party.thread.send(view=runtime.party_view(event=event, duration=duration))
    for party in event.parties:
        if isinstance(party, runtime.light_party_type):
            await party.allianceCheck(event.parties)
    directory = Path(runtime.log_directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{guild.GUILD.name}.csv").open("a", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        for participant in all_participants:
            writer.writerow([event.starts_at.strftime("%y-%m-%d-%H"), participant.id,
                             "l" if guild.LIGHT_PARTY_ROLE in participant.user.roles else "h"])
    await guild.PARTY_LOG.send(f"{event.starts_at:%y/%m/%d %H:%M} {event.title} 初期編成参加数 {len(all_participants)}")
    event.recruiting_members.clear()
