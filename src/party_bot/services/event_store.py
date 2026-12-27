"""Atomic storage for events and their Discord runtime state."""
from datetime import datetime, timedelta
import json
from pathlib import Path

import discord

from ..events.definition import DEFAULT_CREATE_FEEDBACK_THREADS, EventDefinition, EventInstance, EventPhase, random_event_color
from ..parties.models import Guest, Participant, LightParty, SpeedParty
from .recruitment_reactions import sync_recruitment_reaction


def message_ref(message):
    if message is None:
        return None
    return {"channel": message.channel.id, "message": message.id}


def snapshot(event):
    if getattr(event, "recovery_snapshot", None) and not event.completed:
        data = dict(event.recovery_snapshot)
        data.update(error=event.error, failed_phase=event.failed_phase.value, color=event.color,
                    publish_to_discord=event.publish_to_discord)
        return data
    definition = event.definition
    emoji = event.recruiting_emoji
    if isinstance(emoji, (discord.Emoji, discord.PartialEmoji)):
        emoji = {"id": emoji.id, "name": emoji.name, "animated": emoji.animated}
    def player(member):
        if member is None:
            return None
        return {"id": member.id, "roles": [role.id for role in member.roles]}
    parties = None
    if event.parties is not None:
        parties = []
        for party in event.parties:
            data = {"number": party.number, "message": message_ref(party.message),
                    "thread": party.thread.id if party.thread else None,
                    "joins": [{"message": message_ref(msg), "user": user.id}
                              for msg, user in party.joins.items()]}
            if isinstance(party, LightParty):
                data.update(kind="light", members=[player(p) for p in party.members], free=party.free,
                            alliance=party.alliance.number if party.alliance else None,
                            control=message_ref(party.threadControlMessage))
            else:
                data.update(kind="speed", members={str(role.id): [player(p) for p in members]
                                                   for role, members in party.members.items()})
            parties.append(data)
    return {"id": event.event_id, "title": definition.title, "color": event.color,
            "starts_at": event.starts_at.isoformat(),
            "formation_before": definition.formation_before,
            "recruit_before": definition.recruit_before, "remind_before": definition.remind_before,
            "end_after": definition.end_after,
            "light_party_limit": definition.light_party_limit,
            "create_feedback_threads": definition.create_feedback_threads,
            "channel_id": definition.channel_id, "recruitment_text": definition.recruitment_text,
            "created_channel_id": event.created_channel.id if event.created_channel else None,
            "formation": definition.formation, "force_id": definition.force_id, "scheduled": event.scheduled,
            "schedule_override": event.schedule_override,
            "publish_to_discord": event.publish_to_discord,
            "schedule_starts_at": event.schedule_starts_at.isoformat() if event.schedule_starts_at else None,
            "completed": event.completed, "cancelled": event.cancelled,
            "processed_phases": [phase.value for phase in event.processed_phases],
            "phase_in_progress": event.phase_in_progress.value if event.phase_in_progress else None,
            "failed_phase": event.failed_phase.value if event.failed_phase else None, "error": event.error,
            "recruiting_message": message_ref(event.recruiting_message),
            "recruiting_emoji": emoji,
            "formation_message": message_ref(event.formation_message),
            "recruitment_template": event.recruitment_template,
            "feedback_threads": {str(thread_id): numbers for thread_id, numbers in event.feedback_threads.items()},
            "recruiting_members": [member.id for member in event.recruiting_members], "parties": parties}


def decode(data):
    starts_at = datetime.fromisoformat(data["starts_at"])
    emoji = data.get("recruiting_emoji")
    if isinstance(emoji, dict):
        emoji = discord.PartialEmoji.from_dict(emoji)
    end_after = data.get("end_after", 60)
    if "end_after" not in data and data.get("ends_at"):
        end_after = int((datetime.fromisoformat(data["ends_at"]) - starts_at).total_seconds() / 60)
    event = EventInstance(EventDefinition(
        title=data["title"], starts_at=starts_at,
        formation_before=data.get("formation_before", 10), recruit_before=data.get("recruit_before", 30), remind_before=data.get("remind_before", 15), end_after=end_after,
        light_party_limit=data.get("light_party_limit", 4),
        create_feedback_threads=data.get("create_feedback_threads", DEFAULT_CREATE_FEEDBACK_THREADS),
        channel_id=data.get("channel_id"), recruitment_text=data.get("recruitment_text", ""),
        force_id=data.get("force_id"),
        formation={int(role): count for role, count in data["formation"].items()} if data.get("formation") is not None else None),
        event_id=data["id"], persistent=True, completed=data.get("completed", False),
        color=data["color"] if type(data.get("color")) is int and 0 < data["color"] <= 0xFFFFFF else random_event_color(),
        scheduled=data.get("scheduled", False),
        schedule_override=data.get("schedule_override", False),
        publish_to_discord=data.get("publish_to_discord", False),
        schedule_starts_at=datetime.fromisoformat(data["schedule_starts_at"]) if data.get("schedule_starts_at") else None,
        cancelled=data.get("cancelled", False), error=data.get("error"),
        recruiting_emoji=emoji,
        recruitment_template=data.get("recruitment_template", ""),
        feedback_threads={int(thread_id): tuple(numbers) if isinstance(numbers, list) else numbers
                          for thread_id, numbers in data.get("feedback_threads", {}).items()},
        processed_phases={EventPhase(p) for p in data.get("processed_phases", [])})
    if data.get("failed_phase"):
        event.failed_phase = EventPhase(data["failed_phase"])
    if data.get("phase_in_progress"):
        event.failed_phase = EventPhase(data["phase_in_progress"])
        event.error = "再起動前の処理が未完了です。重複投稿を防ぐため停止しています。"
    return event


class EventStore:
    def __init__(self, path):
        self.path = Path(path)
        self.records = None

    def load(self):
        if self.records is None:
            self.records = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        return self.records

    def save(self, states):
        records = dict(self.load())
        for guild_id, state in states.items():
            records[str(guild_id)] = [snapshot(event) for event in state.events if event.persistent]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)
        self.records = records


async def restore_runtime(app, state, event, data):
    """Resolve saved Discord identities without sending recruitment a second time."""
    guild = state.GUILD
    async def member(user_id):
        user = guild.get_member(user_id)
        return user or await guild.fetch_member(user_id)
    async def channel(channel_id):
        result = app.client.get_channel(channel_id) or await app.client.fetch_channel(channel_id)
        if result.guild.id != guild.id:
            raise ValueError("保存先チャンネルのサーバーが一致しません")
        return result
    async def message(ref):
        return await (await channel(ref["channel"])).fetch_message(ref["message"]) if ref else None
    async def player(value):
        if value is None:
            return None
        if value["id"] == -1:
            return Guest()
        roles = {guild.get_role(role_id) for role_id in value["roles"]}
        if None in roles:
            raise ValueError("保存済み参加者のロールが見つかりません")
        return Participant(await member(value["id"]), roles)
    if data.get("created_channel_id"):
        event.created_channel = await channel(data["created_channel_id"])
    event.recruiting_message = await message(data.get("recruiting_message"))
    if event.recruiting_message is not None and event.recruiting_emoji is None:
        event.recruiting_emoji = next((reaction.emoji for reaction in event.recruiting_message.reactions if reaction.me),
                                     state.RECRUITING_EMOJI)
    event.formation_message = await message(data.get("formation_message"))
    event.recruiting_members = [await member(uid) for uid in data.get("recruiting_members", [])]
    if data.get("parties") is not None:
        event.parties = []
        context = app.party_context(state, event)
        for saved in data["parties"]:
            if saved["kind"] == "light":
                party = LightParty(saved["number"], [await player(p) for p in saved["members"]],
                                   free=saved["free"], context=context)
                party.threadControlMessage = await message(saved.get("control"))
            else:
                roles = {guild.get_role(int(role_id)): values for role_id, values in saved["members"].items()}
                if None in roles:
                    raise ValueError("保存済み編成ロールが見つかりません")
                party = SpeedParty(saved["number"], {r: len(v) for r, v in roles.items()}, context=context)
                party.members = {r: [await player(value) for value in values] for r, values in roles.items()}
            party.message = await message(saved.get("message"))
            party.thread = await channel(saved["thread"]) if saved.get("thread") else None
            for request in saved.get("joins", []):
                party.joins[await message(request["message"])] = await member(request["user"])
            event.parties.append(party)
        parties = {p.number: p for p in event.parties}
        for party, saved in zip(event.parties, data["parties"]):
            if isinstance(party, LightParty):
                party.alliance = parties.get(saved.get("alliance"))
    if event.failed_phase is not None:
        return
    emoji = event.recruitment_emoji(state)
    if event.recruiting_message is not None:
        await sync_recruitment_reaction(event.recruiting_message, emoji, app.client.user, refresh=False)
    for party in event.parties or []:
        if isinstance(party, LightParty) and party.message is not None and party.membersNum() < party.limit:
            await sync_recruitment_reaction(party.message, emoji, app.client.user, refresh=False)
    from ..services.defense_schedule import now_jst
    from ..ui.views import ApproveView, FormationTopView, PartyView
    duration = max(1, (event.ends_at - now_jst()).total_seconds())
    context = app.view_context(state, event)
    if event.formation_message:
        await event.formation_message.edit(view=FormationTopView(context=context, duration=duration))
    for party in event.parties or []:
        if isinstance(party, LightParty) and party.threadControlMessage:
            await party.threadControlMessage.edit(view=PartyView(context=context, duration=duration))
        for request in party.joins:
            remaining = (request.created_at.replace(tzinfo=None) + timedelta(hours=9, seconds=600) - now_jst()).total_seconds()
            await request.edit(view=ApproveView(context=context, duration=max(0.1, min(remaining, duration))))
