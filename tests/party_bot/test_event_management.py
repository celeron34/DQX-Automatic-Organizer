import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from . import test_application
from party_bot.commands import register_slash_commands
from party_bot.events.definition import EventDefinition, EventPhase
from party_bot.events.party_event import advance_event
from party_bot.main import PartyApplication
from party_bot.parties.models import Guest, Participant, LightParty, SpeedParty
from party_bot.services.defense_schedule import DefenseScheduleEntry


class EventManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        test_application.ApplicationTests.setUp(self)
        self.now = datetime(2030, 1, 1, 12)
        self.guild.me = object()
        self.guild.name = 'test'
        self.channels = {key: SimpleNamespace(id=key, guild=self.guild, send=AsyncMock(), fetch_message=AsyncMock())
                         for key in (1, 2, 3, 4, 9)}
        self.channels[9].permissions_for = lambda _: SimpleNamespace(**{
            name: True for name in ('view_channel', 'send_messages', 'read_message_history',
                                   'add_reactions', 'create_public_threads', 'send_messages_in_threads')})
        self.client.get_channel = self.channels.get
        self.guild.get_channel = self.channels.get
        self.guild.get_member = lambda uid: SimpleNamespace(id=uid, mention=f'<@{uid}>', display_name=str(uid))
        self.clock = patch('party_bot.commands.now_jst', return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    async def command(self, name):
        await self.app.fetch()
        bot = discord.Bot()
        self.addAsyncCleanup(bot.close)
        register_slash_commands(bot, self.app)
        ctx = SimpleNamespace(guild=self.guild, author=SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_guild=True)), respond=AsyncMock(), defer=AsyncMock())
        return next(c for c in bot.pending_application_commands if c.name == name), ctx

    async def create(self, **options):
        command, ctx = await self.command('f-formation')
        await command.callback(ctx, title='周回', starts_at='2030-01-02 21:00', **options)
        return self.app.states[123].events[-1]

    async def restart(self):
        self.app = PartyApplication(self.client, config=self.config, data_dir=self.directory,
                                    selections=self.directory / 'schedules.json')
        await self.app.fetch()
        return self.app.states[123].events

    def message(self, message_id, channel_id=9):
        return SimpleNamespace(id=message_id, channel=self.channels[channel_id], edit=AsyncMock(),
                               add_reaction=AsyncMock(), jump_url=f'message/{message_id}', reactions=[])

    async def test_create_saves_fields_and_restores_once_without_scraping(self):
        event = await self.create(recruitment_text='参加者 {count}人', channel=self.channels[9],
                                  ends_at='2030-01-02 23:00')
        event_id = event.event_id
        restored, = await self.restart()
        await self.app.fetch()
        self.assertEqual(len(self.app.states[123].events), 1)
        self.assertEqual(restored.event_id, event_id)
        self.assertEqual(restored.definition.recruitment_text, '参加者 {count}人')
        self.assertEqual(restored.definition.channel_id, 9)
        self.assertEqual(restored.ends_at, datetime(2030, 1, 2, 23))
        self.assertEqual(restored.definition.formation, {10: 1})

    async def test_edit_is_saved_and_failed_save_rolls_back(self):
        event = await self.create()
        command, ctx = await self.command('f-event-edit')
        await command.callback(ctx, event_id=event.event_id[:8], title='変更後',
                               starts_at='2030-01-03 21:00', ends_at='2030-01-03 23:00',
                               recruitment_text='募集文', channel=self.channels[9])
        self.assertEqual(event.title, '変更後')
        with patch.object(self.app, 'save_events', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                await command.callback(ctx, event_id=event.event_id[:8], title='保存失敗')
        self.assertEqual(event.title, '変更後')
        restored, = await self.restart()
        self.assertEqual(restored.title, '変更後')
        self.assertEqual(restored.starts_at, datetime(2030, 1, 3, 21))

    async def test_invalid_end_channel_and_empty_edit_do_not_change_events(self):
        command, ctx = await self.command('f-formation')
        foreign = SimpleNamespace(id=8, guild=SimpleNamespace(id=999))
        for kwargs in ({'ends_at': '2030-01-02 20:00'}, {'channel': foreign}):
            await command.callback(ctx, title='周回', starts_at='2030-01-02 21:00', **kwargs)
            self.assertEqual(self.app.states[123].events, [])
        event = await self.create()
        edit, ctx = await self.command('f-event-edit')
        await edit.callback(ctx, event_id=event.event_id[:8])
        self.assertIn('変更する項目', ctx.respond.call_args.args[0])
        event.processed_phases.add(EventPhase.RECRUITING)
        await edit.callback(ctx, event_id=event.event_id[:8], title='不可')
        self.assertEqual(event.title, '周回')

    async def test_custom_recruitment_uses_only_selected_channel_and_saved_template(self):
        event = await self.create(recruitment_text='専用募集 {count}人', channel=self.channels[9])
        self.channels[9].send.return_value = self.message(55)
        runtime = self.app.schedulers[123].runtime
        await advance_event(runtime, event, event.starts_at - timedelta(minutes=20))
        self.assertIsNone(event.error)
        self.assertIn('専用募集 0人', self.channels[9].send.call_args.kwargs['content'])
        self.channels[1].send.assert_not_awaited()
        self.channels[9].fetch_message.return_value = event.recruiting_message
        restored, = await self.restart()
        self.assertEqual(restored.recruiting_message.id, 55)
        before = self.channels[9].send.await_count
        await advance_event(self.app.schedulers[123].runtime, restored,
                            restored.starts_at - timedelta(minutes=20))
        self.assertEqual(self.channels[9].send.await_count, before)

    async def test_cancel_live_event_persists_and_stops_progress_and_controls(self):
        event = await self.create()
        event.recruiting_message = self.message(55)
        event.formation_message = self.message(56)
        command, ctx = await self.command('f-event-cancel')
        await command.callback(ctx, event_id=event.event_id[:8])
        self.assertTrue(event.cancelled)
        event.formation_message.edit.assert_awaited_once_with(view=None)
        await advance_event(self.app.schedulers[123].runtime, event, event.starts_at)
        self.channels[1].send.assert_not_awaited()
        restored, = await self.restart()
        self.assertTrue(restored.completed)
        self.assertTrue(restored.cancelled)
        listing, ctx = await self.command('f-events')
        await listing.callback(ctx, include_finished=True)
        self.assertIn('取消済み', ctx.respond.call_args.args[0])

    async def test_cancel_save_failure_keeps_event_running(self):
        event = await self.create()
        command, ctx = await self.command('f-event-cancel')
        with patch.object(self.app, 'save_events', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                await command.callback(ctx, event_id=event.event_id[:8])
        self.assertFalse(event.completed)
        self.assertFalse(event.cancelled)

    async def test_custom_end_controls_completion_and_survives_default_end_time(self):
        event = await self.create(ends_at='2030-01-03 00:00')
        event.processed_phases.update(p for p in EventPhase if p is not EventPhase.FINISH)
        runtime = self.app.schedulers[123].runtime
        await advance_event(runtime, event, event.starts_at + timedelta(hours=1))
        self.assertFalse(event.completed)
        await advance_event(runtime, event, event.ends_at)
        self.assertTrue(event.completed)

    async def test_per_event_formation_changes_factory_without_changing_other_events(self):
        first = await self.create()
        second = await self.create()
        role = Mock(id=99, managed=False)
        role.name, role.guild = '専用ロール', self.guild
        role.is_default.return_value = False
        self.roles[99] = role
        command, ctx = await self.command('f-event-role')
        await command.callback(ctx, event_id=first.event_id[:8], role=role, count=2)
        self.assertEqual(first.definition.formation, {10: 1, 99: 2})
        self.assertEqual(second.definition.formation, {10: 1})
        participants = [Participant(SimpleNamespace(id=i, mention=str(i), display_name=str(i)), {r})
                        for i, r in enumerate((self.roles[10], role, role), 1)]
        parties = self.app.factories[123].speed(participants, first)
        self.assertEqual(len(parties), 1)
        self.assertEqual(parties[0].membersNum(), 3)
        self.assertEqual(len(parties[0].members[role]), 2)
        self.assertEqual(self.app.states[123].ROLES[self.roles[10]].count, 1)
        restored = await self.restart()
        self.assertEqual(next(e for e in restored if e.event_id == first.event_id).definition.formation, {10: 1, 99: 2})

    async def test_restore_formed_party_members_guests_and_controls(self):
        event = await self.create(channel=self.channels[9])
        user = self.guild.get_member(100)
        party = LightParty(1, [Participant(user, {self.roles[10]}), Guest()],
                           context=self.app.party_context(self.app.states[123], event))
        party.message, party.threadControlMessage = self.message(55), self.message(56)
        event.parties = [party]
        speed = SpeedParty(2, {self.roles[10]: 2}, context=party.context)
        speed.addMember(Participant(user, {self.roles[10]}), self.roles[10])
        speed.message = self.message(58)
        event.parties.append(speed)
        event.formation_message = self.message(57)
        event.processed_phases.update([EventPhase.RECRUITING, EventPhase.FORMATION])
        messages = {m.id: m for m in (party.message, party.threadControlMessage, event.formation_message, speed.message)}
        self.channels[9].fetch_message.side_effect = lambda mid: messages[mid]
        self.app.save_events()
        restored, = await self.restart()
        self.assertIsNone(restored.error)
        self.assertEqual(restored.parties[0].membersNum(), 2)
        self.assertIsInstance(restored.parties[0].members[1], Guest)
        self.assertEqual(restored.parties[0].members[0].id, 100)
        self.assertEqual(restored.parties[1].membersNum(), 1)
        self.assertIsNone(restored.parties[1].members[self.roles[10]][1])
        self.assertIs(party.threadControlMessage.edit.call_args.kwargs['view'].context.event, restored)
        self.channels[9].send.assert_not_awaited()

    async def test_interrupted_phase_is_suspended_instead_of_replayed(self):
        event = await self.create()
        event.phase_in_progress = EventPhase.RECRUITING
        self.app.save_events()
        restored, = await self.restart()
        self.assertEqual(restored.failed_phase, EventPhase.RECRUITING)
        await advance_event(self.app.schedulers[123].runtime, restored,
                            restored.starts_at - timedelta(minutes=20))
        self.channels[1].send.assert_not_awaited()

    async def test_configured_force_ids_scrape_and_generate_only_matching_persistent_events(self):
        configs = json.loads(self.config.read_text(encoding='utf-8'))
        configs[0]['force_ids'] = [2]
        self.config.write_text(json.dumps(configs), encoding='utf-8')
        await self.app.fetch()
        entries = [DefenseScheduleEntry(self.now + timedelta(hours=2), 2, False),
                   DefenseScheduleEntry(self.now + timedelta(hours=3), 3, False),
                   DefenseScheduleEntry(self.now + timedelta(hours=4), 19, True)]
        with patch('party_bot.main.getTable', return_value=entries) as scrape:
            await self.app.schedulers[123].refresh(self.now)
        scrape.assert_called_once()
        event, = self.app.states[123].events
        self.assertEqual(event.definition.force_id, 2)
        self.assertTrue(event.persistent)
        self.assertTrue(event.scheduled)
        restored, = await self.restart()
        self.assertEqual(restored.event_id, event.event_id)
        self.app.states[123].sync_schedule(entries, self.now)
        self.assertEqual(len(self.app.states[123].events), 1)
        cancel, ctx = await self.command('f-event-cancel')
        await cancel.callback(ctx, event_id=restored.event_id[:8])
        self.app.states[123].sync_schedule(entries, self.now)
        self.assertEqual(len(self.app.states[123].events), 1)
        self.assertTrue(self.app.states[123].events[0].cancelled)

    async def test_editing_automatic_event_keeps_original_schedule_identity(self):
        await self.app.fetch()
        state = self.app.states[123]
        state.selected_force_ids = {2}
        entries = [DefenseScheduleEntry(self.now + timedelta(hours=2), 2, False)]
        state.sync_schedule(entries, self.now)
        event, = state.events
        command, ctx = await self.command('f-event-edit')
        await command.callback(ctx, event_id=event.event_id[:8], starts_at='2030-01-01 16:00')
        state.sync_schedule(entries, self.now)
        self.assertEqual(state.events, [event])
        self.assertEqual(event.starts_at.hour, 16)
        self.assertEqual(event.schedule_key[0].hour, 14)
        state.sync_schedule([], self.now + timedelta(hours=4))
        self.assertEqual(state.events, [event])

    async def test_store_write_failure_preserves_file_and_rejects_creation(self):
        await self.create()
        before = self.app.event_store.path.read_bytes()
        state = self.app.states[123]
        with patch('party_bot.services.event_store.Path.replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.app.create_event(state, EventDefinition(title='失敗', starts_at=datetime(2030, 1, 3)))
        self.assertEqual(len(state.events), 1)
        self.assertEqual(self.app.event_store.path.read_bytes(), before)

    async def test_config_selection_is_authoritative_and_all_force_slots_can_be_enabled(self):
        configs = json.loads(self.config.read_text(encoding='utf-8'))
        configs[0]['force_ids'] = [0]
        self.config.write_text(json.dumps(configs), encoding='utf-8')
        select, ctx = await self.command('f-force')
        await select.callback(ctx, force_id=2)
        state = self.app.states[123]
        self.assertEqual(state.selected_force_ids, {None})
        state.sync_schedule([DefenseScheduleEntry(self.now + timedelta(hours=2), 19, True),
                             DefenseScheduleEntry(self.now + timedelta(hours=3), 2, False)], self.now)
        self.assertEqual(len(state.events), 1)
        self.assertIsNone(state.events[0].definition.force_id)
        self.assertIn('force_ids', ctx.respond.call_args.args[0])

    async def test_mutation_checkpoint_and_unavailable_guild_records_survive_save(self):
        event = await self.create()
        self.app.event_store.records['999'] = []
        async with event.mutation():
            event.recruiting_members.append(self.guild.get_member(100))
        saved = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))
        self.assertEqual(saved['123'][0]['recruiting_members'], [100])
        self.assertIn('999', saved)

    async def test_list_paginates_and_all_event_management_commands_require_operator(self):
        for _ in range(4):
            await self.create()
        listing, ctx = await self.command('f-events')
        await listing.callback(ctx, page=2)
        self.assertIn('2/2', ctx.respond.call_args.args[0])
        self.assertLessEqual(len(ctx.respond.call_args.args[0]), 2000)
        event = self.app.states[123].events[0]
        for name, kwargs in [('f-events', {}), ('f-event-edit', {'event_id': event.event_id, 'title': '不可'}),
                             ('f-event-cancel', {'event_id': event.event_id}),
                             ('f-event-role', {'event_id': event.event_id, 'role': self.roles[10], 'count': 2})]:
            command, ctx = await self.command(name)
            ctx.author.guild_permissions.manage_guild = False
            await command.callback(ctx, **kwargs)
            self.assertIn('管理権限', ctx.respond.call_args.args[0])
        self.assertEqual(event.title, '周回')
        self.assertFalse(event.completed)

    async def test_missing_discord_message_restores_as_suspended_without_losing_reference(self):
        event = await self.create()
        event.recruiting_message = self.message(55)
        self.app.save_events()
        self.channels[9].fetch_message.side_effect = ValueError('deleted')
        with self.assertLogs(level='ERROR'):
            restored, = await self.restart()
        self.assertIsNotNone(restored.failed_phase)
        self.app.save_events()
        saved = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))['123'][0]
        self.assertEqual(saved['recruiting_message']['message'], 55)
        self.assertIn('復元に失敗', saved['error'])

    async def test_custom_end_is_used_for_formation_control_lifetime(self):
        event = await self.create(channel=self.channels[9], ends_at='2030-01-03 00:00')
        event.recruiting_message = self.message(55)
        self.channels[9].fetch_message.return_value = event.recruiting_message
        self.channels[9].send.return_value = self.message(56)
        self.guild.chunk = AsyncMock()
        event.processed_phases.update([EventPhase.RECRUITING, EventPhase.REMINDER])
        now = event.starts_at - timedelta(minutes=10)
        await advance_event(self.app.schedulers[123].runtime, event, now)
        self.assertIsNone(event.error)
        view = self.channels[9].send.call_args.kwargs['view']
        self.assertEqual(view.duration, (event.ends_at - now).total_seconds())
        self.channels[1].send.assert_not_awaited()

    async def test_event_specific_role_can_join_without_default_formation_role(self):
        from party_bot.ui.reactions import handle_reaction

        event = await self.create()
        role = Mock(id=99)
        role.name = 'イベント専用'
        self.roles[99] = role
        event.definition.formation = {99: 1}
        event.recruiting_message = self.message(55)
        event.recruiting_message.guild = self.guild
        event.recruitment_template = '募集 {count}'
        user = SimpleNamespace(id=100, display_name='参加者', roles=[self.roles[20], role])
        reaction = SimpleNamespace(message=event.recruiting_message,
                                   emoji=self.app.states[123].RECRUITING_EMOJI)
        with patch('party_bot.ui.reactions.now_jst', return_value=event.starts_at - timedelta(minutes=20)):
            await handle_reaction(self.app, reaction, user)
        self.assertEqual(event.recruiting_members, [user])
        saved = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))['123'][0]
        self.assertEqual(saved['recruiting_members'], [100])

    async def test_posted_event_keeps_its_channel_when_default_channel_changes(self):
        event = await self.create()
        state = self.app.states[123]
        event.recruiting_message = self.message(55, channel_id=1)
        state.PARTY_CH = self.channels[9]
        self.assertIs(event.channel(state), self.channels[1])
