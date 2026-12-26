"""Publish saved recruitment instances as Discord scheduled events."""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from time import monotonic

import discord


JST = timezone(timedelta(hours=9))
LIVE_STATUSES = (discord.ScheduledEventStatus.scheduled, discord.ScheduledEventStatus.active)
EVENT_LIMIT = 100
RETRY_SECONDS = 300
RECRUITMENT_ID = re.compile(r"DQX募集ID: ([0-9a-f]{32})")


class DiscordEventSync:
    def __init__(self, state):
        self.state = state
        self._task = None
        self._saved = {}
        self._applied = None
        self._last_attempt = None
        self._retry_at = 0

    def update_saved_events(self, events):
        self._saved = {
            event.event_id: {
                "name": event.title,
                "start_time": event.starts_at.replace(tzinfo=JST),
                "end_time": event.ends_at.replace(tzinfo=JST),
            }
            for event in events
            if event.publish_to_discord and not event.completed
        }

    def request_sync(self, *, force=False):
        if self._task is not None and not self._task.done():
            return
        now = datetime.now(JST)
        desired = {event_id: fields for event_id, fields in self._saved.items() if fields["end_time"] > now}
        if not force and (desired == self._applied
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
        while self._task is not None and not self._task.done():
            await asyncio.shield(self._task)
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
        synced = False
        try:
            synced = await self._reconcile(guild, desired)
            if synced:
                self._applied = desired
        except Exception:
            logging.exception("Could not sync Discord scheduled events for guild %s", guild.id)
        finally:
            self._retry_at = monotonic() + RETRY_SECONDS
        # A save may have changed the desired schedule during an HTTP request.
        self._task = None
        self.request_sync()
        return synced

    async def _reconcile(self, guild, desired):
        remote_events = [
            event for event in await guild.fetch_scheduled_events(with_user_count=False)
            if event.status in LIVE_STATUSES
        ]
        available_slots = EVENT_LIMIT - len(remote_events)
        linked = {}
        synced = True
        for remote in sorted(remote_events, key=lambda event: event.id):
            # The description survives a lost create response or a restart before the next sync.
            match = RECRUITMENT_ID.fullmatch(remote.description or "")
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
            except discord.NotFound:
                pass
            except discord.Forbidden:
                raise
            except discord.HTTPException:
                logging.exception("Could not delete Discord scheduled event %s", remote.id)
                synced = False
                continue
            available_slots += 1

        for event_id, fields in sorted(desired.items(), key=lambda item: item[1]["start_time"]):
            remote = linked.get(event_id)
            try:
                if remote is not None:
                    changes = {field: value for field, value in fields.items() if getattr(remote, field) != value}
                    if changes and remote.status == discord.ScheduledEventStatus.scheduled:
                        await remote.edit(**changes)
                elif fields["start_time"] > datetime.now(JST):
                    if available_slots <= 0:
                        synced = False
                        continue
                    await guild.create_scheduled_event(
                        **fields, location="ドラゴンクエストX", description=f"DQX募集ID: {event_id}")
                    available_slots -= 1
            except discord.Forbidden:
                raise
            except discord.HTTPException:
                logging.exception("Could not publish Discord scheduled event for recruitment %s", event_id)
                synced = False
        return synced
