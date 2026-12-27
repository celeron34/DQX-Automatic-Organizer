"""Publish saved recruitment instances as Discord scheduled events."""

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic

import discord


JST = timezone(timedelta(hours=9))
LIVE_STATUSES = (discord.ScheduledEventStatus.scheduled, discord.ScheduledEventStatus.active)
EVENT_LIMIT = 100
DESCRIPTION_LIMIT = 1000
RETRY_SECONDS = 300
RECRUITMENT_ID = re.compile(r"^(?:DQX募集ID|募集インスタンスID): ([0-9a-f]{32})$", re.MULTILINE)


def _formation_description(event, state, limit):
    heading = "編成"
    try:
        roles = event.roles(state)
    except ValueError:
        return f"{heading}\n設定したロールが見つかりません"

    lines = [heading]
    remaining = limit - len(heading) - len("\n…")
    for info in roles.values():
        if info.count <= 0:
            continue
        label = " ".join(info.label.splitlines())
        line = f"{label}: {info.count}人"
        remaining -= 1 + len(line.encode("utf-16-le")) // 2
        if remaining < 0:
            lines.append("…")
            break
        lines.append(line)
    return "\n".join(lines) if len(lines) > 1 else ""


def _event_description(event, state):
    sections = [
        "日時\n"
        f"募集開始: {event.recruit_at:%Y-%m-%d %H:%M}\n"
        f"募集終了: {event.formation_at:%Y-%m-%d %H:%M}\n"
        f"開始: {event.starts_at:%Y-%m-%d %H:%M}\n"
        f"終了: {event.ends_at:%Y-%m-%d %H:%M}",
    ]
    if event.recruiting_message is not None:
        sections.append(f"募集: {event.recruiting_message.jump_url}")
    sections.append(f"募集インスタンスID: {event.event_id}")

    description = "\n\n".join(sections)
    formation_limit = DESCRIPTION_LIMIT - len(description.encode("utf-16-le")) // 2 - len("\n\n")
    formation = _formation_description(event, state, formation_limit)
    if formation:
        sections.insert(1, formation)
    return "\n\n".join(sections)


def _channel_location(guild_id, channel_id):
    if channel_id is not None:
        return f"https://discord.com/channels/{guild_id}/{channel_id}"


def _event_location(event, guild_id):
    channel = event.created_channel or getattr(event.recruiting_message, "channel", None)
    channel_id = channel.id if channel is not None else event.definition.channel_id
    return _channel_location(guild_id, channel_id)


@dataclass
class DiscordEventSyncResult:
    targets: int
    created: int = 0
    updated: int = 0
    deleted: int = 0
    waiting_for_capacity: int = 0
    api_error: bool = False
    permission_denied: bool = False

    @property
    def complete(self):
        return not (self.waiting_for_capacity or self.api_error or self.permission_denied)


class DiscordEventSync:
    def __init__(self, state):
        self.state = state
        self._task = None
        self._saved = {}
        self._applied = None
        self._last_attempt = None
        self._retry_at = 0
        self._force_waiters = 0

    def update_saved_events(self, events):
        self._saved = {
            event.event_id: {
                "name": event.title,
                "start_time": event.starts_at.replace(tzinfo=JST),
                "end_time": event.ends_at.replace(tzinfo=JST),
                "description": _event_description(event, self.state),
                "location": _event_location(event, self.state.GUILD.id),
            }
            for event in events
            if event.publish_to_discord and not event.completed
        }

    def request_sync(self, *, force=False):
        if self._task is not None and not self._task.done():
            return
        now = datetime.now(JST)
        setting = self.state.channel_settings.get("party")
        default_location = _channel_location(self.state.GUILD.id, setting.channel_id if setting else None)
        desired = {
            event_id: {**fields, "location": fields["location"] or default_location or "募集チャンネル未設定"}
            for event_id, fields in self._saved.items()
            if fields["end_time"] > now
        }
        if not force and (self._force_waiters or desired == self._applied
                          or (desired == self._last_attempt and monotonic() < self._retry_at)):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # A later scheduler tick can publish events saved outside the loop.
        self._last_attempt = desired
        self._task = loop.create_task(self._sync(desired))
        return self._task

    async def force_sync(self):
        """Wait for the current sync, then reconcile against a fresh Discord listing."""
        self._force_waiters += 1
        try:
            while self._task is not None and not self._task.done():
                await asyncio.shield(self._task)
        finally:
            self._force_waiters -= 1
        return await asyncio.shield(self.request_sync(force=True))

    async def close(self):
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _sync(self, desired):
        guild = self.state.GUILD
        self._applied = None
        result = DiscordEventSyncResult(targets=len(desired))
        try:
            await self._reconcile(guild, desired, result)
            if result.complete:
                self._applied = desired
        except discord.Forbidden:
            result.permission_denied = True
            logging.exception("Discord scheduled event permissions denied for guild %s", guild.id)
        except Exception:
            result.api_error = True
            logging.exception("Could not sync Discord scheduled events for guild %s", guild.id)
        finally:
            self._retry_at = monotonic() + RETRY_SECONDS
        # A save may have changed the desired schedule during an HTTP request.
        self._task = None
        self.request_sync()
        return result

    async def _reconcile(self, guild, desired, result):
        remote_events = [
            event for event in await guild.fetch_scheduled_events(with_user_count=False)
            if event.status in LIVE_STATUSES
        ]
        available_slots = EVENT_LIMIT - len(remote_events)
        linked = {}
        for remote in sorted(remote_events, key=lambda event: event.id):
            # The description survives a lost create response or a restart before the next sync.
            match = RECRUITMENT_ID.search(remote.description or "")
            if match is None or remote.creator_id != guild.me.id:
                continue
            event_id = match[1]
            if event_id in desired and event_id not in linked:
                linked[event_id] = remote
                continue
            if remote.end_time and remote.end_time <= datetime.now(JST):
                continue  # Discord automatically ends external events.
            try:
                await remote.delete()
                result.deleted += 1
            except discord.NotFound:
                pass
            except discord.Forbidden:
                raise
            except discord.HTTPException:
                logging.exception("Could not delete Discord scheduled event %s", remote.id)
                result.api_error = True
                continue
            available_slots += 1

        for event_id, fields in sorted(desired.items(), key=lambda item: item[1]["start_time"]):
            remote = linked.get(event_id)
            try:
                if remote is not None:
                    editable = fields if remote.status == discord.ScheduledEventStatus.scheduled else {
                        "description": fields["description"],
                        "location": fields["location"],
                    }
                    changes = {
                        field: value for field, value in editable.items()
                        if (str(remote.location) if field == "location" else getattr(remote, field)) != value
                    }
                    if changes:
                        await remote.edit(**changes)
                        result.updated += 1
                elif fields["start_time"] > datetime.now(JST):
                    if available_slots <= 0:
                        result.waiting_for_capacity += 1
                        continue
                    await guild.create_scheduled_event(**fields)
                    available_slots -= 1
                    result.created += 1
            except discord.Forbidden:
                raise
            except discord.HTTPException:
                logging.exception("Could not publish Discord scheduled event for recruitment %s", event_id)
                result.api_error = True
