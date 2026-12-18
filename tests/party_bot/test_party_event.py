import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import discord

from party_bot.guild import Guild
from party_bot.events.definition import EventDefinition, EventPhase
from party_bot.events.party_event import EventRuntime, advance_event, run_scheduled_event


class FakeSpeedParty:
    def getPartyMessage(self, roles):
        return "party"
    def membersNum(self):
        return 2
    number = 1


class EventRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 3, 12)
        server = SimpleNamespace(id=1, name="test", chunk=AsyncMock())
        self.guild = Guild(1, SimpleNamespace(get_guild=lambda _: server))
        self.guild.ROLES = {"healer": object()}
        self.guild.MEMBER_ROLE = "member"
        self.guild.LIGHT_PARTY_ROLE = "light"
        self.guild.RECRUITING_EMOJI = "join"
        self.guild.PARTY_LOG = SimpleNamespace(send=AsyncMock())
        self.guild.DEV_CH = None
        self.message = SimpleNamespace(id=10, jump_url="message", reactions=[], add_reaction=AsyncMock(), create_thread=AsyncMock())
        self.guild.PARTY_CH = SimpleNamespace(send=AsyncMock(return_value=self.message), fetch_message=AsyncMock(return_value=self.message))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        def participant(user, roles):
            return SimpleNamespace(user=user, id=user.id, roles=roles)
        self.runtime = EventRuntime(get_guild=lambda: self.guild,
            client=SimpleNamespace(user=object(), change_presence=AsyncMock()),
            get_directory_items=Mock(return_value=[]), recruit_message_replace=lambda text, at: text,
            create_speed_parties=Mock(return_value=[]), create_light_parties=Mock(return_value=[]),
            formation_top_view=Mock(), party_view=Mock(), print_traceback=Mock(),
            reboot=AsyncMock(), get_reboot_schedule=lambda: False, participant_type=participant,
            speed_party_type=FakeSpeedParty, light_party_type=type("FakeLightParty", (), {}),
            log_directory=Path(self.temp.name))

    async def test_custom_formation_runs_once_at_configured_boundary(self):
        event = self.guild.add_event(EventDefinition(
            title='custom', starts_at=self.now + timedelta(minutes=30), formation_before=5))
        await advance_event(self.runtime, event, event.recruit_at)
        await advance_event(self.runtime, event, event.formation_at - timedelta(seconds=1))
        self.runtime.create_speed_parties.assert_not_called()
        await advance_event(self.runtime, event, event.formation_at)
        await advance_event(self.runtime, event, event.formation_at + timedelta(seconds=1))
        self.assertIsNone(event.error)
        self.runtime.create_speed_parties.assert_called_once()
        self.assertIn(EventPhase.FORMATION, event.processed_phases)

    async def test_recruitment_reminder_and_formation_share_event_color(self):
        event = self.guild.add_event(EventDefinition(
            title='周回募集', starts_at=self.now + timedelta(minutes=30), remind_before=15))
        self.runtime.create_speed_parties.return_value = [FakeSpeedParty()]
        for at in (event.recruit_at, event.remind_at, event.formation_at):
            await advance_event(self.runtime, event, at)
        self.assertIsNone(event.error)
        calls = self.guild.PARTY_CH.send.await_args_list
        self.assertEqual(len(calls), 4)
        for call in calls:
            self.assertEqual(call.kwargs['embeds'][0].color.value, event.color)
        self.assertIn('view', calls[2].kwargs)
        self.message.add_reaction.assert_awaited_once_with(self.guild.RECRUITING_EMOJI)

    async def test_recruitment_shows_deadline_for_default_and_custom_text(self):
        for text in ('', '専用募集 {count}人'):
            with self.subTest(recruitment_text=text):
                event = self.guild.add_event(EventDefinition(
                    title='深夜募集', starts_at=datetime(2030, 1, 2, 0, 5),
                    recruitment_text=text))
                await advance_event(self.runtime, event, event.recruit_at)
                self.assertIsNone(event.error)
                sent = ''.join(embed.description for embed in
                               self.guild.PARTY_CH.send.await_args.kwargs['embeds'])
                self.assertEqual(sent.splitlines()[1], '01/01 23:55')
                self.assertEqual(event.recruitment_template.splitlines()[1], '01/01 23:55')
                if text:
                    self.assertIn(text, sent)

    async def test_category_formation_creates_party_thread_in_new_text_channel(self):
        category = Mock(spec=discord.CategoryChannel)
        channel = Mock(spec=discord.TextChannel)
        channel.send = AsyncMock(return_value=self.message)
        channel.fetch_message = AsyncMock(return_value=self.message)
        category.create_text_channel = AsyncMock(return_value=channel)
        self.guild.GUILD.get_channel = lambda _: category
        event = self.guild.add_event(EventDefinition(
            title='category event', starts_at=self.now + timedelta(minutes=30), channel_id=20))
        party = FakeSpeedParty()
        self.runtime.create_speed_parties.return_value = [party]
        await advance_event(self.runtime, event, self.now)
        await advance_event(self.runtime, event, event.formation_at)
        self.assertIsNone(event.error)
        self.assertIs(party.thread, self.message.create_thread.return_value)
        self.message.create_thread.assert_awaited_once_with(name='category event FullParty:1', auto_archive_duration=60)
        category.create_text_channel.assert_awaited_once()
        self.guild.PARTY_CH.send.assert_not_awaited()

    async def test_late_tick_catches_up_once_and_keeps_event_members_separate(self):
        first = self.guild.add_event(EventDefinition(title="force2", starts_at=self.now+timedelta(minutes=29), force_id=2))
        second = self.guild.add_event(EventDefinition(title="force3", starts_at=first.starts_at, force_id=3))
        first.recruiting_members.append("alice")
        await run_scheduled_event(self.runtime, self.now)
        await run_scheduled_event(self.runtime, self.now+timedelta(minutes=1))
        self.assertEqual(self.guild.PARTY_CH.send.await_count, 2)
        self.assertEqual(first.recruiting_members, ["alice"])
        self.assertEqual(second.recruiting_members, [])
        self.assertIn("force2", first.recruitment_template)
        self.assertIn("force3", second.recruitment_template)

    async def test_failed_event_does_not_cancel_another_or_repeat_partial_send(self):
        first = self.guild.add_event(EventDefinition(title="first", starts_at=self.now+timedelta(minutes=30)))
        second = self.guild.add_event(EventDefinition(title="second", starts_at=first.starts_at))
        failed_message = SimpleNamespace(add_reaction=AsyncMock(side_effect=RuntimeError("failed reaction")))
        self.guild.PARTY_CH.send.side_effect = [failed_message, self.message]
        await run_scheduled_event(self.runtime, self.now)
        self.assertEqual(first.failed_phase, EventPhase.RECRUITING)
        self.assertNotIn(EventPhase.RECRUITING, first.processed_phases)
        self.assertIn(EventPhase.RECRUITING, second.processed_phases)
        await run_scheduled_event(self.runtime, self.now)
        self.assertEqual(self.guild.PARTY_CH.send.await_count, 2)
        await advance_event(self.runtime, first, first.starts_at+timedelta(hours=1))
        self.assertTrue(first.completed)

    async def test_phase_waits_for_interaction_mutations_and_runs_once(self):
        event = self.guild.add_event(EventDefinition(title="event", starts_at=self.now+timedelta(minutes=30)))
        await event.interaction_lock.acquire()
        first = asyncio.create_task(advance_event(self.runtime, event, self.now))
        second = asyncio.create_task(advance_event(self.runtime, event, self.now))
        await asyncio.sleep(0)
        self.guild.PARTY_CH.send.assert_not_awaited()
        event.interaction_lock.release()
        await asyncio.gather(first, second)
        self.guild.PARTY_CH.send.assert_awaited_once()

    async def test_formation_logs_full_party_members_without_mutating_roles(self):
        event = self.guild.add_event(EventDefinition(title="force2", starts_at=self.now+timedelta(minutes=10)))
        event.recruiting_message = self.message
        event.processed_phases.update({EventPhase.RECRUITING, EventPhase.REMINDER})
        users = [SimpleNamespace(id=i, roles=["member", "healer"], add_roles=Mock(), remove_roles=Mock()) for i in (1, 2)]
        event.recruiting_members.extend(users)
        def speed(participants, owner):
            participants.clear()
            return [FakeSpeedParty()]
        self.runtime.create_speed_parties.side_effect = speed
        await advance_event(self.runtime, event, self.now)
        self.assertIsNone(event.error)
        lines = (Path(self.temp.name)/"test.csv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual({line.split(",")[1] for line in lines}, {"1", "2"})
        for user in users:
            user.add_roles.assert_not_called()
            user.remove_roles.assert_not_called()
