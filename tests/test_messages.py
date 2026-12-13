import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from bot_common.messages import message_box
from party_bot.events.definition import EventDefinition, EventInstance
from party_bot.guild import Guild
from party_bot.services.defense_schedule import DefenseScheduleEntry
from party_bot.services.event_store import decode, snapshot


class MessageTests(unittest.TestCase):
    def guild(self):
        return Guild(1, SimpleNamespace(get_guild=lambda _: SimpleNamespace(id=1)))

    def definition(self):
        return EventDefinition(title='募集', starts_at=datetime(2030, 1, 1, 21))

    def test_colliding_random_colors_are_unique_and_existing_colors_stay(self):
        guild = self.guild()
        with patch('party_bot.events.definition.randbelow', return_value=42):
            events = [guild.add_event(self.definition()) for _ in range(100)]
        self.assertEqual(len({e.color for e in events}), 100)
        colors = [e.color for e in events]
        for event in events:
            guild.assign_event_color(event)
        self.assertEqual([e.color for e in events], colors)

    def test_finished_colors_can_be_reused(self):
        guild = self.guild()
        with patch('party_bot.events.definition.randbelow', return_value=42):
            first = guild.add_event(self.definition())
            first.completed = True
            second = guild.add_event(self.definition())
        self.assertEqual(first.color, second.color)

    def test_schedule_refresh_preserves_colors_and_resolves_new_collisions(self):
        guild = self.guild()
        guild.selected_force_ids = {2}
        now = datetime(2030, 1, 1, 12)
        entries = [DefenseScheduleEntry(now + timedelta(hours=i), 2, False) for i in (2, 3)]
        with patch('party_bot.events.definition.randbelow', return_value=42):
            guild.sync_schedule(entries, now)
            original = {e.event_id: e.color for e in guild.events}
            guild.sync_schedule(entries + [DefenseScheduleEntry(now + timedelta(hours=4), 2, False)], now)
        self.assertEqual(len({e.color for e in guild.events}), 3)
        self.assertTrue(all(e.color == original[e.event_id] for e in guild.events if e.event_id in original))

    def test_colors_round_trip_and_legacy_records_get_a_valid_color(self):
        event = EventInstance(self.definition(), color=0xABCD12)
        data = snapshot(event)
        self.assertEqual(decode(data).color, event.color)
        for invalid in (None, -1, 0, 0x1000000, 'red', True):
            data['color'] = invalid
            restored = decode(data)
            self.assertTrue(0 < restored.color <= 0xFFFFFF)
        del data['color']
        self.assertTrue(0 < decode(data).color <= 0xFFFFFF)

    def test_payload_color_notifications_and_edits(self):
        event = EventInstance(self.definition(), color=0xABCD12)
        text = '@everyone <@12> <@12> <@&34> 募集中'
        sent = message_box(text, event=event, notify=True)
        self.assertEqual(sent['content'], '@everyone <@12> <@&34>')
        self.assertEqual(sent['embeds'][0].description, text)
        self.assertEqual(sent['embeds'][0].color.value, event.color)
        updated = message_box('参加者1人', event=event)
        self.assertIsNone(updated['content'])
        self.assertEqual(updated['embeds'][0].color, sent['embeds'][0].color)

    def test_long_text_is_preserved_within_discord_limits(self):
        text = '長' * 6000
        payload = message_box(text)
        self.assertEqual(''.join(embed.description for embed in payload['embeds']), text)
        self.assertTrue(all(len(embed.description) <= 4096 for embed in payload['embeds']))
        with self.assertRaises(ValueError):
            message_box(text + '長')

    def test_image_only_announcements_do_not_add_an_empty_embed(self):
        self.assertEqual(message_box(''), {'content': None, 'embeds': []})
