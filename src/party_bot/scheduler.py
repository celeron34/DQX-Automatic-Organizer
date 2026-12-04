"""Schedule reconciliation and concurrent event advancement."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from .events.party_event import run_scheduled_event, now_jst


class EventScheduler:
    def __init__(self, guild, get_schedule, runtime, refresh_interval=timedelta(hours=6)):
        self.guild = guild
        self.get_schedule = get_schedule
        self.runtime = runtime
        self.refresh_interval = refresh_interval
        self.last_refresh = None
        self.last_error = None
        self._refresh_lock = asyncio.Lock()
        self._tick_lock = asyncio.Lock()

    async def refresh(self, now=None):
        now = now or now_jst()
        async with self._refresh_lock:
            entries = await self.get_schedule()
            self.guild.sync_schedule(entries, now=now)
            self.last_refresh = now
            self.last_error = None
            return list(self.guild.events)

    async def tick(self, now=None):
        now = now or now_jst()
        async with self._tick_lock:
            if self.last_refresh is None or now - self.last_refresh >= self.refresh_interval:
                try:
                    await self.refresh(now)
                except Exception as error:
                    self.last_error = f"{type(error).__name__}: {error}"
                    self.runtime.print_traceback(error)
            results = await run_scheduled_event(self.runtime, now=now)
            for result in results:
                if isinstance(result, Exception):
                    self.runtime.print_traceback(result)
            self.guild.events[:] = [event for event in self.guild.events if not event.completed or event.persistent]
            await self._reboot_if_idle(now)

    async def _reboot_if_idle(self, now):
        request = self.runtime.get_reboot_schedule()
        if not request or self.guild.reboot_handled:
            return
        # Recruitment, a failed event awaiting cleanup, and imminent starts all
        # prevent restarting the single Bot while an event still needs it.
        if any(not event.completed and (event.is_live or event.starts_at - timedelta(minutes=30) <= now < event.ends_at)
               for event in self.guild.events):
            return
        self.guild.reboot_handled = True
        if hasattr(request, "send"):
            await request.send("進行中の全イベントが終了したため再起動します")
        await self.runtime.reboot()
