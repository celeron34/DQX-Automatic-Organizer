from tests import message_text
import unittest
import tempfile
import json
from pathlib import Path
from datetime import timedelta
from unittest.mock import patch

from . import test_event_management
from party_bot.services.defense_schedule import DefenseScheduleEntry
from party_bot.services.force_names import ForceNameStore
from party_bot.events.definition import EventDefinition, EventPhase


class ForceNameStoreTests(unittest.TestCase):
    def test_persistence_isolation_delete_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'force_names.json'
            store = ForceNameStore(path)
            self.assertEqual(store.get(123), {})
            store.save(123, {0: '全兵団カスタム', 3: 'テスト兵団'})
            store.save(456, {3: '別サーバー'})
            restored = ForceNameStore(path)
            self.assertEqual(restored.get(123), {0: '全兵団カスタム', 3: 'テスト兵団'})
            self.assertEqual(restored.get(456), {3: '別サーバー'})
            for names in ({-1: '不可'}, {3: ' '}, {3: 'a\nb'}, {3: 'a' * 101}):
                with self.assertRaises(ValueError):
                    restored.save(123, names)
            self.assertEqual(restored.get(123)[3], 'テスト兵団')
            restored.save(123, {})
            self.assertEqual(ForceNameStore(path).get(123), {})
            self.assertEqual(ForceNameStore(path).get(456), {3: '別サーバー'})


class ForceNameTests(unittest.IsolatedAsyncioTestCase):
    setUp = test_event_management.EventManagementTests.setUp
    command = test_event_management.EventManagementTests.command
    restart = test_event_management.EventManagementTests.restart

    async def test_edit_list_delete_and_restart(self):
        command, ctx = await self.command('f-auto-schedule force-name')
        await command.callback(ctx, force_id=3, name='  テスト兵団  ')
        self.assertEqual(self.app.states[123].force_names, {3: 'テスト兵団'})
        await command.callback(ctx)
        self.assertIn('3: テスト兵団', message_text(ctx.respond.call_args))
        self.assertEqual(ForceNameStore(self.directory / 'force_names.json').get(999), {})
        await self.restart()
        self.assertEqual(self.app.states[123].force_names, {3: 'テスト兵団'})
        command, ctx = await self.command('f-auto-schedule force-name')
        await command.callback(ctx, force_id=3, delete=True)
        await self.restart()
        self.assertEqual(self.app.states[123].force_names, {})

    async def test_schedule_updates_names_and_preserves_instance_identity(self):
        command, ctx = await self.command('f-auto-schedule force-name')
        await command.callback(ctx, force_id=3, name='テスト兵団')
        await command.callback(ctx, force_id=0, name='全兵団カスタム')
        state = self.app.states[123]
        state.selected_force_ids = {3, None, 4}
        starts_at = self.now + timedelta(hours=2)
        entries = [DefenseScheduleEntry(starts_at, 3, False),
                   DefenseScheduleEntry(starts_at, 19, True),
                   DefenseScheduleEntry(starts_at, 4, False)]
        state.sync_schedule(entries, self.now)
        self.assertEqual({event.title for event in state.events},
                         {'テスト兵団', '全兵団カスタム', '兵団ID 4'})
        old_ids = {event.event_id for event in state.events}
        await command.callback(ctx, force_id=3, name='変更後')
        state.sync_schedule(entries + [DefenseScheduleEntry(starts_at + timedelta(hours=1), 3, False)], self.now)
        self.assertEqual({event.title for event in state.events if event.event_id in old_ids},
                         {'変更後', '全兵団カスタム', '兵団ID 4'})
        self.assertEqual([event.title for event in state.events if event.event_id not in old_ids], ['変更後'])

    async def test_name_changes_and_deletion_immediately_update_and_persist_future_instances(self):
        command, ctx = await self.command('f-auto-schedule force-name')
        state = self.app.states[123]
        state.selected_force_ids = {3, None}
        state.sync_schedule([DefenseScheduleEntry(self.now + timedelta(hours=2), 3, False),
                             DefenseScheduleEntry(self.now + timedelta(hours=3), 19, True)], self.now)
        originals = [(event, event.event_id, event.color) for event in state.events]
        for force_id, name in ((3, '変更後'), (0, '全兵団変更後')):
            await command.callback(ctx, force_id=force_id, name=name)
        self.assertEqual([event.title for event in state.events], ['変更後', '全兵団変更後'])
        saved = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))['123']
        self.assertEqual([item['title'] for item in saved], ['変更後', '全兵団変更後'])
        for force_id in (3, 0):
            await command.callback(ctx, force_id=force_id, delete=True)
        self.assertEqual([event.title for event in state.events], ['兵団ID 3', '全兵団'])
        for current, (original, event_id, color) in zip(state.events, originals):
            self.assertIs(current, original)
            self.assertEqual((current.event_id, current.color), (event_id, color))
        await self.restart()
        self.assertEqual([event.title for event in self.app.states[123].events], ['兵団ID 3', '全兵団'])

    async def test_name_change_preserves_started_finished_edited_and_manual_names(self):
        command, ctx = await self.command('f-auto-schedule force-name')
        state = self.app.states[123]
        state.selected_force_ids = {3}
        entries = [DefenseScheduleEntry(self.now + timedelta(hours=2 + i), 3, False) for i in range(5)]
        state.sync_schedule(entries, self.now)
        future, live, finished, edited, due = state.events
        live.processed_phases.add(EventPhase.RECRUITING)
        finished.completed = True
        edited.schedule_override = True
        edited.definition.title = '個別編集名'
        due.definition.recruit_before = 1000
        manual = state.add_event(EventDefinition(title='手動募集名', starts_at=self.now + timedelta(hours=2), force_id=3))
        protected = [(event, event.definition) for event in (live, finished, edited, due, manual)]
        await command.callback(ctx, force_id=3, name='変更後')
        state.sync_schedule(entries, self.now)
        self.assertEqual(future.title, '変更後')
        for event, definition in protected:
            self.assertIn(event, state.events)
            self.assertIs(event.definition, definition)

    async def test_name_save_reports_instance_persistence_failure(self):
        command, ctx = await self.command('f-auto-schedule force-name')
        with patch.object(self.app, 'save_events', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                await command.callback(ctx, force_id=3, name='保存済みの兵団名')
        self.assertEqual(ForceNameStore(self.directory / 'force_names.json').get(123), {3: '保存済みの兵団名'})
        self.assertIn('兵団表示名は保存しましたが', message_text(ctx.respond.call_args))
        self.assertIn('/f-auto-schedule refresh', message_text(ctx.respond.call_args))

    async def test_rejects_invalid_input_and_accepts_discord_authorized_non_manager(self):
        command, ctx = await self.command('f-auto-schedule force-name')
        for options in ({'name': '名前'}, {'force_id': -1, 'name': '名前'},
                        {'force_id': 3, 'name': '   '}, {'force_id': 3, 'name': 'a\nb'},
                        {'force_id': 3, 'name': 'a' * 101},
                        {'force_id': 3, 'name': '名前', 'delete': True}):
            await command.callback(ctx, **options)
            self.assertEqual(self.app.states[123].force_names, {})
        ctx.author.guild_permissions.manage_guild = False
        await command.callback(ctx, force_id=3, name='ロールで許可')
        self.assertEqual(self.app.states[123].force_names, {3: 'ロールで許可'})
        self.assertTrue((self.directory / 'force_names.json').exists())

    async def test_failed_save_keeps_previous_mapping(self):
        command, ctx = await self.command('f-auto-schedule force-name')
        await command.callback(ctx, force_id=3, name='元の名前')
        with patch.object(self.app.force_names, 'save', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                await command.callback(ctx, force_id=3, name='変更後')
        self.assertEqual(self.app.states[123].force_names, {3: '元の名前'})
        await self.restart()
        self.assertEqual(self.app.states[123].force_names, {3: '元の名前'})

    async def test_forces_displays_registered_names(self):
        command, ctx = await self.command('f-auto-schedule force-name')
        await command.callback(ctx, force_id=3, name='テスト兵団')
        command, ctx = await self.command('f-auto-schedule forces')
        with patch.object(self.app, 'get_schedule', return_value=[
                DefenseScheduleEntry(self.now + timedelta(hours=2), 3, False)]):
            await command.callback(ctx)
        self.assertIn('3: テスト兵団', message_text(ctx.respond.call_args))

    async def test_schedule_list_shows_all_cached_slots_without_fetching(self):
        command, ctx = await self.command('f-auto-schedule list')
        state = self.app.states[123]
        state.force_names = {3: 'テスト兵団', 0: '全兵団カスタム'}
        state.selected_force_ids = {3}
        entries = [DefenseScheduleEntry(self.now + timedelta(hours=2), 19, True),
                   DefenseScheduleEntry(self.now - timedelta(hours=1), 3, False),
                   DefenseScheduleEntry(self.now + timedelta(hours=1), 4, False)]
        self.app.schedule_entries = entries.copy()
        ctx.author.guild_permissions.manage_guild = False
        with patch.object(self.app, 'get_schedule') as fetch:
            await command.callback(ctx)
        fetch.assert_not_called()
        text = message_text(ctx.respond.call_args)
        self.assertIn('2030-01-01 11:00 / 3 / テスト兵団', text)
        self.assertIn('2030-01-01 13:00 / 4 / 兵団ID 4', text)
        self.assertIn('2030-01-01 14:00 / 0 / 全兵団カスタム', text)
        self.assertLess(text.index('11:00'), text.index('13:00'))
        self.assertLess(text.index('13:00'), text.index('14:00'))
        self.assertEqual(self.app.schedule_entries, entries)
        self.assertEqual(state.selected_force_ids, {3})
        self.assertEqual(state.events, [])
        self.assertTrue(ctx.respond.call_args.kwargs['ephemeral'])
        self.assertFalse(ctx.respond.call_args.kwargs['allowed_mentions'].everyone)

    async def test_schedule_list_empty_and_large_cache(self):
        command, ctx = await self.command('f-auto-schedule list')
        await command.callback(ctx)
        self.assertIn('取得済みの時刻表はありません', message_text(ctx.respond.call_args))
        ctx.respond.reset_mock()
        self.app.schedule_entries = [DefenseScheduleEntry(self.now + timedelta(hours=i), 3, False)
                                     for i in range(120)]
        await command.callback(ctx)
        messages = [message_text(call) for call in ctx.respond.call_args_list]
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(message) <= 1900 for message in messages))
        rows = ''.join(messages).splitlines()[1:]
        self.assertEqual(rows, [f'{entry.datetime:%Y-%m-%d %H:%M} / 3 / 兵団ID 3'
                                for entry in self.app.schedule_entries])
