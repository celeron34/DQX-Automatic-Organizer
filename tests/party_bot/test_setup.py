from types import SimpleNamespace
import asyncio
import json
from datetime import timedelta
import unittest
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from discord import Permissions

from tests import message_text
from . import test_event_management
from party_bot.events.definition import EventPhase
from party_bot.services.defense_schedule import DefenseScheduleEntry
from party_bot.services.formation_templates import FormationTemplate


class SetupTests(unittest.IsolatedAsyncioTestCase):
    setUp = test_event_management.EventManagementTests.setUp
    command = test_event_management.EventManagementTests.command
    create = test_event_management.EventManagementTests.create
    restart = test_event_management.EventManagementTests.restart
    message = test_event_management.EventManagementTests.message

    def interaction(self, user_id=777):
        return SimpleNamespace(guild=self.guild,
            user=SimpleNamespace(id=user_id, guild_permissions=Permissions(manage_guild=True)),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())

    async def button(self, view, label, interaction):
        await next(item for item in view.children if getattr(item, 'label', None) == label).callback(interaction)

    async def open_create(self):
        command, ctx = await self.command('f-events create')
        await command.callback(ctx)
        return ctx.respond.call_args.kwargs['view']

    async def enter_basics(self, view, interaction):
        await self.button(view, '基本設定', interaction)
        modal = interaction.response.send_modal.call_args.args[0]
        for item, value in zip(modal.children, ['対話イベント', '2030-01-03 21:00', '90', '30', '120']):
            item.value = value
        await modal.callback(interaction)

    async def test_saved_formation_default_applies_to_new_manual_events_after_restart(self):
        existing = await self.create()
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx, formation_before=20)
        await self.restart()
        created = await self.create()
        self.assertEqual(created.definition.formation_before, 20)
        self.assertEqual(created.formation_at, created.starts_at - timedelta(minutes=20))
        self.assertEqual(next(e for e in self.app.states[123].events
                              if e.event_id == existing.event_id).definition.formation_before, 10)
        view = await self.open_create()
        self.assertEqual(view.definition.formation_before, 20)
        explicit = await self.create(formation_before=5)
        self.assertEqual(explicit.definition.formation_before, 5)
        explicit_zero = await self.create(formation_before=0)
        self.assertEqual(explicit_zero.formation_at, explicit_zero.starts_at)

    async def test_zero_formation_default_and_other_guild_settings_are_independent(self):
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx, formation_before=0)
        await self.restart()
        event = await self.create()
        self.assertEqual(event.formation_at, event.starts_at)
        self.assertIsNone(self.app.auto_schedule_store.get(456))
        await command.callback(ctx, formation_before=-1)
        self.assertEqual(self.app.auto_schedule_store.get(123).formation_before, 0)

    async def test_formation_time_modals_save_for_manual_and_automatic_events(self):
        view = await self.open_create()
        action = self.interaction()
        await self.enter_basics(view, action)
        await self.button(view, '編成時刻', action)
        modal = action.response.send_modal.call_args.args[0]
        modal.children[0].value = '20'
        await modal.callback(action)
        await self.button(view, 'この内容で保存', action)
        self.assertEqual(self.app.states[123].events[0].definition.formation_before, 20)
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx)
        view = ctx.respond.call_args.kwargs['view']
        await self.button(view, '編成時刻', action)
        modal = action.response.send_modal.call_args.args[0]
        modal.children[0].value = '5'
        await modal.callback(action)
        await self.button(view, 'この内容で保存', action)
        await self.restart()
        self.assertEqual(self.app.states[123].auto_settings.formation_before, 5)
        created = await self.create()
        self.assertEqual(created.definition.formation_before, 5)

    async def test_discord_authorized_non_manager_can_use_modal_and_confirm_all_settings(self):
        view = await self.open_create()
        self.assertLessEqual(len(view.to_components()), 5)
        action = self.interaction()
        action.user.guild_permissions.manage_guild = False
        await self.enter_basics(view, action)
        await self.button(view, '募集文・小規模定員', action)
        modal = action.response.send_modal.call_args.args[0]
        modal.children[0].value = '対話で募集 {count}人'
        modal.children[1].value = '6'
        await modal.callback(action)
        with patch.object(type(view._channels), 'values', new_callable=PropertyMock, return_value=[self.channels[9]]):
            await view.choose_channel(action)
        await self.button(view, '報告スレッド切替', action)
        self.assertIn('報告スレッド: 作成する', message_text(action.response.edit_message.call_args))
        self.assertEqual(self.app.states[123].events, [])
        await self.button(view, 'この内容で保存', action)
        event, = self.app.states[123].events
        self.assertEqual(event.title, '対話イベント')
        self.assertEqual(event.definition.recruit_before, 90)
        self.assertEqual(event.definition.channel_id, 9)
        self.assertEqual(event.definition.light_party_limit, 6)
        self.assertEqual(event.definition.recruitment_text, '対話で募集 {count}人')
        self.assertTrue(event.definition.create_feedback_threads)
        await self.button(view, 'この内容で保存', action)
        self.assertEqual(len(self.app.states[123].events), 1)

    async def test_dialog_cancel_and_other_user_cannot_save(self):
        view = await self.open_create()
        action = self.interaction(user_id=888)
        self.assertFalse(await view.interaction_check(action))
        await self.button(view, 'この内容で保存', action)
        self.assertEqual(self.app.states[123].events, [])
        owner = self.interaction()
        await self.button(view, '中止', owner)
        await self.button(view, 'この内容で保存', owner)
        self.assertEqual(self.app.states[123].events, [])

    async def test_edit_dialog_keeps_original_until_save_and_rechecks_live_state(self):
        event = await self.create()
        command, ctx = await self.command('f-events edit')
        await command.callback(ctx, event_id=event.event_id)
        view = ctx.respond.call_args.kwargs['view']
        action = self.interaction()
        await self.enter_basics(view, action)
        self.assertEqual(event.title, '周回')
        event.processed_phases.add(EventPhase.RECRUITING)
        with self.assertLogs(level='WARNING'):
            await self.button(view, 'この内容で保存', action)
        self.assertEqual(event.title, '周回')
        self.assertIn('募集開始前', action.followup.send.call_args.args[0])

    async def test_dialog_template_selection_and_role_count_modal(self):
        view = await self.open_create()
        emoji = '<:healer:1234567890123456789>'
        self.app.states[123].ROLES[self.roles[10]].emoji = emoji
        self.app.formation_templates.save(123, FormationTemplate('専用', {10: 2}, 6))
        view.update_templates()
        action = self.interaction()
        with patch.object(type(view._template_select), 'values', new_callable=PropertyMock, return_value=['name:専用']):
            await view.choose_template(action)
        self.assertEqual(view.definition.formation, {10: 2})
        self.assertEqual(view.definition.light_party_limit, 6)
        role = self.roles[10]
        role.managed = False
        role.is_default.return_value = False
        with patch.object(type(view._roles), 'values', new_callable=PropertyMock, return_value=[role]):
            await view.choose_role(action)
        modal = action.response.send_modal.call_args.args[0]
        modal.children[0].value = '3'
        await modal.callback(action)
        self.assertEqual(view.definition.formation, {10: 3})
        self.assertEqual(self.app.formation_templates.get(123, '専用').formation, {10: 2})
        self.assertIn(f'編成: {emoji}×3', message_text(action.response.edit_message.await_args))

    async def test_dialog_save_failure_allows_retry_without_duplicate_event(self):
        view = await self.open_create()
        action = self.interaction()
        await self.enter_basics(view, action)
        with patch.object(self.app, 'save_events', side_effect=OSError('disk full')):
            with self.assertLogs(level='WARNING'):
                await self.button(view, 'この内容で保存', action)
        self.assertEqual(self.app.states[123].events, [])
        self.assertFalse(view.finished)
        await self.button(view, 'この内容で保存', action)
        self.assertEqual(len(self.app.states[123].events), 1)

    async def test_pending_save_blocks_duplicate_save_and_cancel(self):
        view = await self.open_create()
        action = self.interaction()
        await self.enter_basics(view, action)
        started, release = asyncio.Event(), asyncio.Event()
        async def defer():
            started.set()
            await release.wait()
        action.response.defer.side_effect = defer
        task = asyncio.create_task(self.button(view, 'この内容で保存', action))
        try:
            await asyncio.wait_for(started.wait(), 1)
            second = self.interaction()
            await self.button(view, 'この内容で保存', second)
            await self.button(view, '中止', second)
            self.assertFalse(view.finished)
            self.assertEqual(self.app.states[123].events, [])
        finally:
            release.set()
            await task
        self.assertEqual(len(self.app.states[123].events), 1)

    async def test_auto_slash_settings_persist_and_generate_template_based_events(self):
        manual = await self.create()
        self.assertFalse(manual.definition.create_feedback_threads)
        self.app.formation_templates.save(123, FormationTemplate('周回用', {10: 2}, 6))
        command, ctx = await self.command('f-auto-schedule settings')
        refresh_option = next(option for option in command.options if option.name == 'refresh_hours')
        self.assertEqual(refresh_option.max_value, 96)
        await command.callback(ctx, force_ids='2,3', refresh_hours=96, template='周回用',
                               recruit_before=90, formation_before=20, remind_before=30, end_after=120,
                               create_feedback_threads=True)
        await self.restart()
        state = self.app.states[123]
        self.assertEqual(state.selected_force_ids, {2, 3})
        self.assertEqual(self.app.schedulers[123].refresh_interval, timedelta(hours=96))
        state.sync_schedule([DefenseScheduleEntry(self.now + timedelta(hours=2), 2, False),
                             DefenseScheduleEntry(self.now + timedelta(hours=3), 4, False)], self.now)
        event, = (item for item in state.events if item.scheduled)
        self.assertEqual(event.definition.formation, {10: 2})
        self.assertEqual(event.definition.light_party_limit, 6)
        self.assertEqual(event.definition.recruit_before, 90)
        self.assertEqual(event.definition.remind_before, 30)
        self.assertEqual(event.definition.end_after, 120)
        self.assertEqual(event.definition.formation_before, 20)
        self.assertTrue(event.definition.create_feedback_threads)
        restored_manual = next(item for item in state.events if item.event_id == manual.event_id)
        self.assertFalse(restored_manual.definition.create_feedback_threads)
        self.assertTrue((await self.create()).definition.create_feedback_threads)
        self.assertFalse((await self.create(create_feedback_threads=False)).definition.create_feedback_threads)

    async def test_auto_disable_removes_future_events_and_preserves_live_events(self):
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx, force_ids='2', enabled=True)
        state = self.app.states[123]
        state.sync_schedule([DefenseScheduleEntry(self.now + timedelta(hours=2), 2, False),
                             DefenseScheduleEntry(self.now + timedelta(hours=3), 2, False)], self.now)
        live = state.events[0]
        live.recruiting_message = self.message(55)
        await command.callback(ctx, enabled=False)
        self.assertEqual(state.events, [live])
        self.assertEqual(state.selected_force_ids, set())
        self.assertFalse(self.app.auto_schedule_store.get(123).enabled)

    async def test_auto_settings_immediately_update_and_persist_existing_instances(self):
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx, force_ids='2')
        state = self.app.states[123]
        entries = [DefenseScheduleEntry(self.now + timedelta(hours=3 + i), 2, False) for i in range(4)]
        state.sync_schedule(entries, self.now)
        self.app.schedule_entries = entries
        future, live, edited, due = state.events
        self.assertFalse(future.definition.create_feedback_threads)
        live.recruiting_message = self.message(55)
        edited.schedule_override = True
        due.definition.recruit_before = 525600
        original_definitions = [event.definition for event in (live, edited, due)]
        identity = future.event_id, future.color
        self.app.formation_templates.save(123, FormationTemplate('変更用', {10: 3}, 6))
        with patch('party_bot.main.now_jst', return_value=self.now):
            await command.callback(ctx, template='変更用', recruit_before=90, formation_before=20, remind_before=45,
                                   end_after=120, create_feedback_threads=True)
        self.assertEqual((future.event_id, future.color), identity)
        self.assertEqual(future.definition.formation, {10: 3})
        self.assertEqual(future.definition.light_party_limit, 6)
        self.assertEqual(future.recruit_at, future.starts_at - timedelta(minutes=90))
        self.assertEqual(future.remind_at, future.starts_at - timedelta(minutes=45))
        self.assertEqual(future.formation_at, future.starts_at - timedelta(minutes=20))
        self.assertEqual(future.ends_at, future.starts_at + timedelta(minutes=120))
        self.assertTrue(future.definition.create_feedback_threads)
        for event, definition in zip((live, edited, due), original_definitions):
            self.assertIs(event.definition, definition)
        saved = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))['123']
        saved_future = next(item for item in saved if item['id'] == future.event_id)
        self.assertEqual(saved_future['formation'], {'10': 3})
        self.assertTrue(saved_future['create_feedback_threads'])
        with patch('party_bot.main.now_jst', return_value=self.now):
            await command.callback(ctx, create_feedback_threads=False)
        self.assertFalse(future.definition.create_feedback_threads)
        self.assertFalse(self.app.auto_schedule_store.get(123).create_feedback_threads)

    async def test_auto_dialog_updates_instances_and_adds_cached_force_slots(self):
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx, force_ids='2')
        state = self.app.states[123]
        self.app.schedule_entries = [DefenseScheduleEntry(self.now + timedelta(hours=3), 2, False),
                                     DefenseScheduleEntry(self.now + timedelta(hours=4), 3, False)]
        state.sync_schedule(self.app.schedule_entries, self.now)
        original, = state.events
        await command.callback(ctx)
        view = ctx.respond.call_args.kwargs['view']
        view.settings.force_ids = [2, 3]
        view.settings.recruit_before = 90
        action = self.interaction()
        await self.button(view, '報告スレッドの既定値を切替', action)
        self.assertIn('報告スレッドの既定値: 作成する', message_text(action.response.edit_message.call_args))
        self.assertFalse(original.definition.create_feedback_threads)
        await self.button(view, 'この内容で保存', action)
        self.assertEqual(len(state.events), 2)
        self.assertIs(state.events[0], original)
        self.assertTrue(all(event.definition.recruit_before == 90 for event in state.events))
        self.assertTrue(all(event.definition.create_feedback_threads for event in state.events))

    async def test_timetable_refreshes_instances_with_latest_settings(self):
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx, force_ids='2')
        state = self.app.states[123]
        entries = [DefenseScheduleEntry(self.now + timedelta(hours=3), 2, False)]
        state.sync_schedule(entries, self.now)
        original, = state.events
        command, ctx = await self.command('f-auto-schedule refresh')
        # fetch() reloads saved settings; simulate a stale instance after that reload.
        original.definition.recruit_before = 30
        state.auto_definition.recruit_before = 90
        state.force_names = {2: '手動更新後の兵団名'}
        with patch.object(self.app, 'get_schedule', new_callable=AsyncMock, return_value=entries):
            self.app.schedulers[123].get_schedule = self.app.get_schedule
            await command.callback(ctx)
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        self.assertIs(state.events[0], original)
        self.assertEqual(original.definition.recruit_before, 90)
        self.assertEqual(original.title, '手動更新後の兵団名')
        self.assertIn('募集インスタンス情報を更新', message_text(ctx.respond.call_args))

    async def test_timetable_reports_refresh_failure_for_discord_authorized_non_manager(self):
        command, ctx = await self.command('f-auto-schedule refresh')
        ctx.author.guild_permissions.manage_guild = False
        with patch.object(self.app.schedulers[123], 'refresh', side_effect=RuntimeError('unavailable')):
            with self.assertLogs(level='ERROR'):
                await command.callback(ctx)
        self.assertIn('更新に失敗', ctx.respond.call_args.args[0])

    async def test_auto_dialog_and_saved_settings_take_precedence_over_ids_file(self):
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx)
        view = ctx.respond.call_args.kwargs['view']
        action = self.interaction()
        await self.button(view, '兵団・取得間隔', action)
        modal = action.response.send_modal.call_args.args[0]
        self.assertEqual(modal.children[1].label, '取得間隔（1〜96時間）')
        modal.children[0].value, modal.children[1].value = '2,0', '97'
        await modal.callback(action)
        self.assertIn('取得間隔は1〜96時間', action.response.send_message.call_args.args[0])
        modal.children[1].value = '96'
        await modal.callback(action)
        self.assertEqual(self.app.states[123].selected_force_ids, set())
        await self.button(view, 'この内容で保存', action)
        await self.restart()
        self.assertEqual(self.app.states[123].selected_force_ids, {2, None})
        self.assertEqual(self.app.schedulers[123].refresh_interval, timedelta(hours=96))

    async def test_auto_invalid_settings_and_failed_save_leave_existing_settings(self):
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx, force_ids='2')
        for kwargs in ({'force_ids': '-1'}, {'refresh_hours': 0}, {'remind_before': 40}, {'template': '不明'},
                       {'formation_before': -1}, {'formation_before': 30},
                       {'formation_before': 20, 'remind_before': 20}):
            await command.callback(ctx, **kwargs)
            self.assertEqual(self.app.states[123].selected_force_ids, {2})
        with patch.object(self.app.auto_schedule_store, 'save', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                await command.callback(ctx, force_ids='3')
        self.assertEqual(self.app.states[123].selected_force_ids, {2})
        self.assertEqual(self.app.auto_schedule_store.get(123).force_ids, [2])

    async def test_auto_settings_accept_discord_authorized_non_manager(self):
        command, ctx = await self.command('f-auto-schedule settings')
        ctx.author.guild_permissions.manage_guild = False
        await command.callback(ctx, force_ids='2')
        self.assertTrue(self.app.auto_schedule_store.path.exists())
        self.assertEqual(self.app.states[123].selected_force_ids, {2})

    async def test_template_selection_can_page_past_twenty_five_choices(self):
        view = await self.open_create()
        for index in range(26):
            self.app.formation_templates.save(123, FormationTemplate(f'編成{index:02}', {10: 1}))
        view.update_templates()
        self.assertEqual(len(view._template_select.options), 25)
        action = self.interaction()
        await self.button(view, 'テンプレート次ページ', action)
        self.assertIn('編成25', [option.label for option in view._template_select.options])

    async def test_auto_template_cannot_be_deleted_until_detached(self):
        self.app.formation_templates.save(123, FormationTemplate('周回', {10: 1}))
        command, ctx = await self.command('f-auto-schedule settings')
        await command.callback(ctx, force_ids='2', template='周回')
        delete, ctx = await self.command('f-template delete')
        await delete.callback(ctx, name='周回')
        self.assertEqual(self.app.formation_templates.names(123), ['周回'])
        await command.callback(ctx, template='-')
        await delete.callback(ctx, name='周回')
        self.assertEqual(self.app.formation_templates.names(123), [])
