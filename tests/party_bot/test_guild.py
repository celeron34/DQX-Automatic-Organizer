import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from party_bot.guild import Guild
from party_bot.events.definition import EventDefinition
from party_bot.services.defense_schedule import DefenseScheduleEntry


class GuildStateTests(unittest.TestCase):
    def setUp(self):
        self.server = object()
        self.client = SimpleNamespace(get_guild=Mock(return_value=self.server))
        self.guild = Guild(123, self.client)
        self.now = datetime(2026, 11, 3, 10)

    def test_guild_uses_injected_client_without_duplicate_timeline(self):
        self.client.get_guild.assert_called_once_with(123)
        self.assertIs(self.guild.GUILD, self.server)
        self.assertEqual(self.guild.events, [])
        self.assertFalse(hasattr(self.guild, "timeTable"))

    def test_same_time_different_forces_keep_independent_events(self):
        starts_at = self.now + timedelta(hours=1)
        self.guild.selected_force_ids = {2, 3}
        self.guild.sync_schedule([DefenseScheduleEntry(starts_at, 2, False), DefenseScheduleEntry(starts_at, 3, False)], self.now)
        self.assertEqual(len(self.guild.events), 2)
        self.assertEqual({event.definition.force_id for event in self.guild.events}, {2, 3})
        self.assertEqual(len({event.event_id for event in self.guild.events}), 2)

    def test_force_names_update_existing_future_slots_on_refresh(self):
        starts_at = self.now + timedelta(hours=1)
        self.guild.selected_force_ids = {None, 3, 4}
        self.guild.force_names = {0: '全兵団カスタム', 3: 'テスト兵団'}
        entries = [DefenseScheduleEntry(starts_at, 19, True),
                   DefenseScheduleEntry(starts_at, 3, False),
                   DefenseScheduleEntry(starts_at, 4, False)]
        self.guild.sync_schedule(entries, self.now)
        self.assertEqual({event.title for event in self.guild.events},
                         {'全兵団カスタム', 'テスト兵団', '兵団ID 4'})
        self.guild.force_names[3] = '変更後'
        self.guild.sync_schedule(entries + [DefenseScheduleEntry(starts_at + timedelta(hours=1), 3, False)], self.now)
        self.assertEqual([event.title for event in self.guild.events if event.definition.force_id == 3],
                         ['変更後', '変更後'])

    def test_refresh_preserves_live_and_manual_events_and_reuses_future_slot(self):
        self.guild.selected_force_ids = {None}
        starts_at = self.now + timedelta(hours=1)
        entry = DefenseScheduleEntry(starts_at, 19, True)
        self.guild.sync_schedule([entry], self.now)
        original = self.guild.events[0]
        self.guild.sync_schedule([entry], self.now)
        self.assertIs(self.guild.events[0], original)
        original.recruiting_message = object()
        manual = self.guild.add_event(EventDefinition(title="manual", starts_at=starts_at, force_id=2))
        self.guild.selected_force_ids = {3}
        self.guild.sync_schedule([], self.now)
        self.assertCountEqual(self.guild.events, [original, manual])

    def test_filters_past_slots_and_unselected_forces(self):
        self.guild.selected_force_ids = {None}
        entries = [DefenseScheduleEntry(self.now + timedelta(minutes=30), 19, True),
                   DefenseScheduleEntry(self.now + timedelta(hours=1), 2, False)]
        self.guild.sync_schedule(entries, self.now)
        self.assertEqual(self.guild.events, [])

    def test_refresh_at_recruitment_boundary_does_not_drop_scheduled_instance(self):
        self.guild.selected_force_ids = {None}
        entry = DefenseScheduleEntry(self.now + timedelta(hours=1), 19, True)
        self.guild.sync_schedule([entry], self.now)
        original = self.guild.events[0]
        self.guild.sync_schedule([entry], self.now + timedelta(minutes=30))
        self.assertEqual(self.guild.events, [original])
        self.guild.sync_schedule([], self.now + timedelta(minutes=31))
        self.assertEqual(self.guild.events, [original])
