import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from party_bot.guild import Guild
from party_bot.events.definition import EventDefinition, EventPhase
from party_bot.scheduler import EventScheduler


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 3, 12)
        discord_guild = SimpleNamespace(id=1, fetch_scheduled_events=AsyncMock(return_value=[]))
        self.guild = Guild(1, SimpleNamespace(get_guild=lambda _: discord_guild))
        self.guild.PARTY_LOG = SimpleNamespace(send=AsyncMock())
        self.guild.DEV_CH = None
        self.runtime = SimpleNamespace(get_guild=lambda: self.guild,
            print_traceback=Mock(), get_reboot_schedule=lambda: True, reboot=AsyncMock())
        self.get_schedule = AsyncMock(return_value=[])
        self.scheduler = EventScheduler(self.guild, self.get_schedule, self.runtime)
        self.scheduler.last_refresh = self.now

    async def test_reboot_waits_for_every_overlapping_event(self):
        ending = self.guild.add_event(EventDefinition(title="ending", starts_at=self.now-timedelta(hours=1)))
        active = self.guild.add_event(EventDefinition(title="active", starts_at=self.now+timedelta(minutes=10)))
        active.processed_phases.update(phase for phase in EventPhase if phase is not EventPhase.FINISH)
        await self.scheduler.tick(self.now)
        self.assertTrue(ending.completed)
        self.assertEqual(self.guild.events, [active])
        self.runtime.reboot.assert_not_awaited()
        await self.scheduler.tick(active.starts_at+timedelta(hours=1))
        self.runtime.reboot.assert_awaited_once()
        await self.scheduler.tick(active.starts_at+timedelta(hours=1, minutes=1))
        self.runtime.reboot.assert_awaited_once()

    async def test_schedule_failure_does_not_prevent_active_event_finishing(self):
        ending = self.guild.add_event(EventDefinition(title="ending", starts_at=self.now-timedelta(hours=1)))
        self.scheduler.last_refresh = None
        self.get_schedule.side_effect = RuntimeError("schedule unavailable")
        await self.scheduler.tick(self.now)
        self.assertTrue(ending.completed)
        self.assertIn("schedule unavailable", self.scheduler.last_error)
        self.assertEqual(self.guild.events, [])
