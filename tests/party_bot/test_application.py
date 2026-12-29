from tests import message_text
import asyncio
import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from discord import CheckFailure, PartialEmoji, Permissions

from bot_common.permissions import CommandRoleStore
from party_bot.events.definition import EventDefinition, EventInstance, EventPhase
from party_bot.main import PartyApplication, create_bot
from party_bot.services.defense_schedule import now_jst
from party_bot.services.defense_schedule import DefenseScheduleEntry
from party_bot.services.settings import load_selections
from party_bot.ui.reactions import handle_reaction
from datetime import datetime, timedelta, timezone


class ApplicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.config = self.directory / 'IDs.json'
        self.config.write_text(json.dumps([{
            'guildID': 123, 'channels': {'party': 1, 'party-log': 2, 'develop': 3, 'recluit-log': 4},
            'emojis': {'recluting': 1, 'fullparty': 2, 'lightparty': 3},
            'raidRoles': {'healer': {'role': 10, 'emoji': 10, 'count': 1}},
            'roles': {'member': 20, 'priority': 30, 'staticPriority': 40, 'master': 50, 'liteParty': 60}
        }]), encoding='utf-8')
        self.roles = {key: Mock(id=key, name=f'role{key}') for key in (10, 20, 30, 40, 50, 60)}
        for role in self.roles.values():
            role.name = f'role{role.id}'
        self.guild = SimpleNamespace(id=123, get_role=lambda key: self.roles.get(key),
                                     me=SimpleNamespace(id=4242), fetch_scheduled_events=AsyncMock(return_value=[]),
                                     create_scheduled_event=AsyncMock())
        self.client = SimpleNamespace(get_guild=lambda key: self.guild, get_channel=Mock(),
                                      get_emoji=lambda key: f'emoji{key}', user=object(),
                                      change_presence=AsyncMock(), close=AsyncMock())
        self.app = PartyApplication(self.client, config=self.config, data_dir=self.directory,
                                    selections=self.directory / 'schedules.json')

    async def test_export_subcommands_preserve_csv_and_separate_legacy_role_policies(self):
        await self.app.fetch()
        self.guild.name = 'test-guild'

        async def fetch_members():
            yield SimpleNamespace(id=99, name='user', display_name='参加者', bot=False,
                                  joined_at='2030-01-01', roles=[self.roles[10]])
            yield SimpleNamespace(id=100, bot=True)

        self.guild.fetch_members = fetch_members
        bot = create_bot(config=self.config, data_dir=self.directory)
        self.addAsyncCleanup(bot.close)
        bot.application.states = self.app.states
        commands = {command.name: command for command in bot.pending_application_commands}
        user = SimpleNamespace(guild_permissions=Permissions(manage_guild=True), roles=[])
        ctx = SimpleNamespace(bot=bot, guild=self.guild, author=user,
                              interaction=SimpleNamespace(), respond=AsyncMock(), defer=AsyncMock())

        async def invoke(kind):
            ctx.respond.reset_mock()
            ctx.interaction.data = {'options': [{'name': kind}]}
            await commands['f-export'].invoke(ctx)
            self.assertTrue(ctx.respond.await_args.kwargs['ephemeral'])
            return ctx.respond.await_args

        empty = await invoke('history')
        self.assertIn('参加履歴はまだありません', message_text(empty))
        history = self.directory / 'reactionLog' / 'test-guild.csv'
        history.parent.mkdir(exist_ok=True)
        history.write_text('2030-01-02-21,99,h\n', encoding='utf-8')
        result = await invoke('history')
        attachment = result.kwargs['file']
        self.addCleanup(attachment.close)
        self.assertEqual(attachment.filename, 'test-guild.csv')
        self.assertEqual(attachment.fp.read(), history.read_bytes())

        for kind, trailing_columns, trailing_values in (
            ('names', ['加入時期'], ['2030-01-01']),
            ('roles', ['role60', 'role10'], ['', 'role10']),
        ):
            with self.subTest(kind=kind):
                result = await invoke(kind)
                attachment = result.kwargs['file']
                self.addCleanup(attachment.close)
                self.assertEqual(attachment.filename, f'participant_{kind}.csv')
                self.assertEqual(list(csv.reader(attachment.fp.read().decode('utf-8-sig').splitlines())), [
                    ['ユーザーID', 'ユーザー名', '表示名', *trailing_columns],
                    ['99', 'user', '参加者', *trailing_values],
                ])

        store = CommandRoleStore(self.directory / 'party_command_roles.json')
        store.update(123, 'f-get-participant-name', 'allow', 40)
        with self.assertRaises(CheckFailure):
            await invoke('names')
        user.guild_permissions = Permissions()
        user.roles = [self.roles[40]]
        attachment = (await invoke('names')).kwargs['file']
        self.addCleanup(attachment.close)
        with self.assertRaises(CheckFailure):
            await invoke('roles')

        async def reset_name_permission():
            ctx.interaction.data = {'options': [{'name': 'command-role', 'options': [
                {'name': 'command', 'type': 3, 'value': 'f-export names'},
                {'name': 'action', 'type': 3, 'value': 'reset'},
            ]}]}
            await commands['f-admin-settings'].invoke(ctx)

        with self.assertRaises(CheckFailure):
            await reset_name_permission()
        self.assertEqual(store.roles(123, 'f-get-participant-name'), [40])
        user.guild_permissions = Permissions(administrator=True)
        await reset_name_permission()
        self.assertIsNone(store.roles(123, 'f-get-participant-name'))
        user.guild_permissions = Permissions(manage_guild=True)
        attachment = (await invoke('names')).kwargs['file']
        self.addCleanup(attachment.close)

    async def test_auto_schedule_preserves_public_reads_and_legacy_role_policies(self):
        await self.app.fetch()
        bot = create_bot(config=self.config, data_dir=self.directory)
        self.addAsyncCleanup(bot.close)
        bot.application.states = self.app.states
        bot.application.get_schedule = AsyncMock(return_value=[])
        scheduler = SimpleNamespace(refresh=AsyncMock(), close=AsyncMock())
        bot.application.schedulers[123] = scheduler
        schedule = next(command for command in bot.pending_application_commands if command.name == 'f-auto-schedule')
        user = SimpleNamespace(id=777, guild_permissions=Permissions(), roles=[])
        ctx = SimpleNamespace(bot=bot, guild=self.guild, author=user, interaction=SimpleNamespace(),
                              respond=AsyncMock(), defer=AsyncMock())

        async def invoke(name):
            ctx.interaction.data = {'options': [{'name': name}]}
            await schedule.invoke(ctx)

        await invoke('list')
        self.assertIn('取得済みの時刻表', message_text(ctx.respond.await_args))
        bot.application.get_schedule.assert_not_awaited()
        await invoke('forces')
        bot.application.get_schedule.assert_awaited_once()
        for action in ('settings', 'force-name', 'refresh'):
            with self.subTest(action=action), self.assertRaises(CheckFailure):
                await invoke(action)
        scheduler.refresh.assert_not_awaited()
        user.guild_permissions.manage_guild = True
        await invoke('settings')
        self.assertIn('view', ctx.respond.await_args.kwargs)

        store = CommandRoleStore(self.directory / 'party_command_roles.json')
        store.update(123, 'f-auto-schedule', 'allow', 40)
        store.update(123, 'f-schedule-list', 'allow', 50)
        with self.assertRaises(CheckFailure):
            await invoke('settings')
        store.update(123, 'f-force-name', 'allow', 60)
        store.update(123, 'f-timetable', 'allow', 30)
        user.guild_permissions.manage_guild = False
        user.roles = [self.roles[40]]
        await invoke('settings')
        with self.assertRaises(CheckFailure):
            await invoke('list')
        user.roles = [self.roles[50]]
        await invoke('list')
        with self.assertRaises(CheckFailure):
            await invoke('settings')
        user.roles = [self.roles[60]]
        await invoke('force-name')
        self.assertIn('兵団ID', message_text(ctx.respond.await_args))
        with self.assertRaises(CheckFailure):
            await invoke('refresh')
        user.roles = [self.roles[30]]
        await invoke('refresh')
        scheduler.refresh.assert_awaited_once()
        with self.assertRaises(CheckFailure):
            await invoke('force-name')

    async def test_fetch_prefers_canonical_config_keys(self):
        configs = json.loads(self.config.read_text(encoding='utf-8'))
        configs[0]['channels']['recruit-log'] = 44
        configs[0]['emojis'].update(recruiting=11, liteparty=3, lightparty=33)
        configs[0]['roles'].update(lightParty=50)
        self.config.write_text(json.dumps(configs), encoding='utf-8')
        self.client.get_channel = lambda key: f'channel{key}'
        await self.app.fetch()
        state = self.app.states[123]
        self.assertEqual(state.RECRUIT_LOG_CH, 'channel44')
        self.assertEqual(state.RECRUITING_EMOJI, 'emoji11')
        self.assertEqual(state.LIGHTPARTY_EMOJI, 'emoji33')
        self.assertEqual(state.LIGHT_PARTY_ROLE, self.roles[50])
        del configs[0]['channels']['recluit-log']
        del configs[0]['emojis']['recluting']
        del configs[0]['emojis']['liteparty']
        del configs[0]['roles']['liteParty']
        self.config.write_text(json.dumps(configs), encoding='utf-8')
        await self.app.fetch()
        self.assertEqual(state.RECRUIT_LOG_CH, 'channel44')
        self.assertEqual(state.RECRUITING_EMOJI, 'emoji11')
        self.assertEqual(state.LIGHTPARTY_EMOJI, 'emoji33')
        self.assertEqual(state.LIGHT_PARTY_ROLE, self.roles[50])

    async def test_fetch_accepts_legacy_light_party_config_keys(self):
        configs = json.loads(self.config.read_text(encoding='utf-8'))
        configs[0]['emojis']['liteparty'] = configs[0]['emojis'].pop('lightparty')
        self.config.write_text(json.dumps(configs), encoding='utf-8')
        await self.app.fetch()
        state = self.app.states[123]
        self.assertEqual(state.LIGHTPARTY_EMOJI, 'emoji3')
        self.assertEqual(state.LIGHT_PARTY_ROLE, self.roles[60])

    async def test_recruitment_reads_data_dir_with_legacy_fallback_and_canonical_precedence(self):
        from party_bot.events.party_event import advance_event

        guild_dir = self.directory / 'guilds' / '123'
        legacy = guild_dir / 'recluitingMessage'
        legacy.mkdir(parents=True)
        (legacy / '1.txt').write_text('legacy template {hour}', encoding='utf-8')
        canonical = guild_dir / 'recruitingMessage'
        for directory, expected in ((legacy, 'legacy template'), (canonical, 'canonical template')):
            with self.subTest(directory=directory.name):
                if directory == canonical:
                    canonical.mkdir()
                    (canonical / '1.txt').write_text('canonical template {hour}', encoding='utf-8')
                await self.app.fetch()
                state = self.app.states[123]
                message = SimpleNamespace(add_reaction=AsyncMock())
                state.PARTY_CH = SimpleNamespace(send=AsyncMock(return_value=message))
                now = now_jst()
                event = state.add_event(EventDefinition(title='test', starts_at=now + timedelta(minutes=30)))
                await advance_event(self.app.schedulers[123].runtime, event, now)
                self.assertIsNone(event.error)
                self.assertIn(expected, message_text(state.PARTY_CH.send.call_args))
                self.assertNotIn('{hour}', message_text(state.PARTY_CH.send.call_args))
                message.add_reaction.assert_awaited_once_with(state.RECRUITING_EMOJI)

    async def test_new_guild_schedules_nothing_until_forces_are_selected(self):
        await self.app.fetch()
        state = self.app.states[123]
        now = now_jst()
        starts_at = now + timedelta(hours=2)
        state.sync_schedule([DefenseScheduleEntry(starts_at, 19, True),
                             DefenseScheduleEntry(starts_at, 2, False)], now=now)
        self.assertEqual(state.selected_force_ids, set())
        self.assertEqual(state.events, [])

    async def test_fetch_keeps_live_event_and_context(self):
        await self.app.fetch()
        state = self.app.states[123]
        event = state.add_event(EventDefinition(title='first', starts_at=now_jst()))
        event.parties = []
        context = self.app.party_context(state, event)
        await self.app.fetch()
        self.assertIs(self.app.states[123], state)
        self.assertIs(self.app.states[123].events[0], event)
        self.assertIs(context.guild, state)
        self.assertIs(context.event, event)
        self.assertFalse(hasattr(state, 'timeTable'))

    async def test_selected_forces_round_trip(self):
        await self.app.fetch()
        self.app.states[123].selected_force_ids = {None, 2, 23}
        self.app.save_selections()
        self.assertEqual(load_selections(self.app.selections_path), {123: {None, 2, 23}})
        self.app = PartyApplication(self.client, config=self.config, data_dir=self.directory,
                                    selections=self.app.selections_path)
        await self.app.fetch()
        self.assertEqual(self.app.states[123].selected_force_ids, {None, 2, 23})

    async def test_reconnect_does_not_start_second_loop(self):
        self.app.loop = SimpleNamespace(is_running=Mock(side_effect=[False, True]), start=Mock())
        channel = SimpleNamespace(send=AsyncMock())
        self.client.get_channel.return_value = channel
        with patch('party_bot.main.subprocess.check_output', return_value='abc123\n') as git:
            await self.app.on_ready()
            await self.app.on_ready()
        channel.send.assert_awaited_once_with('commit hash: abc123')
        git.assert_called_once()
        command = git.call_args.args[0]
        self.assertEqual(command[0:2], ['git', '-C'])
        self.assertTrue(Path(command[2]).is_absolute())
        self.assertEqual(command[3:], ['rev-parse', 'HEAD'])
        self.app.loop.start.assert_called_once()

    async def test_missing_git_does_not_prevent_startup(self):
        self.app.loop = SimpleNamespace(is_running=Mock(return_value=False), start=Mock())
        with patch('party_bot.main.subprocess.check_output', side_effect=FileNotFoundError('git')), self.assertLogs(level='WARNING'):
            await self.app.on_ready()
        self.app.loop.start.assert_called_once()

    async def test_commit_post_failure_does_not_skip_other_guild_or_startup(self):
        first = SimpleNamespace(GUILD=SimpleNamespace(id=1), DEV_CH=SimpleNamespace(send=AsyncMock(side_effect=RuntimeError('forbidden'))))
        second = SimpleNamespace(GUILD=SimpleNamespace(id=2), DEV_CH=SimpleNamespace(send=AsyncMock()))
        self.app.states = {1: first, 2: second}
        self.app.fetch = AsyncMock()
        self.app.loop = SimpleNamespace(is_running=Mock(return_value=False), start=Mock())
        with patch('party_bot.main.subprocess.check_output', return_value='abc123\n'), self.assertLogs(level='ERROR'):
            await self.app.on_ready()
        second.DEV_CH.send.assert_awaited_once_with('commit hash: abc123')
        self.app.loop.start.assert_called_once()

    async def test_reaction_join_routes_only_owning_event(self):
        await self.app.fetch()
        state = self.app.states[123]
        channel = SimpleNamespace(id=1, fetch_message=AsyncMock())
        first_message = SimpleNamespace(id=100, guild=self.guild, channel=channel)
        second_message = SimpleNamespace(id=200, guild=self.guild, channel=channel)
        channel.fetch_message.return_value = SimpleNamespace(reactions=[SimpleNamespace(
            emoji=state.RECRUITING_EMOJI, me=False, count=1)])
        first = EventInstance(EventDefinition(title='one', starts_at=now_jst()), parties=[], recruiting_message=first_message)
        second = EventInstance(EventDefinition(title='two', starts_at=now_jst()), parties=[], recruiting_message=second_message)
        state.events = [first, second]
        factory = self.app.factories[123] = SimpleNamespace(auto_join=AsyncMock())
        user = SimpleNamespace(roles=[self.roles[10], self.roles[20]])
        await handle_reaction(self.app, SimpleNamespace(message=second_message, emoji=state.RECRUITING_EMOJI), user)
        factory.auto_join.assert_awaited_once_with(user, second)
        self.assertEqual(first.parties, [])

    async def test_reboot_waits_for_live_event_in_another_guild(self):
        await self.app.fetch()
        event = EventInstance(EventDefinition(title='other', starts_at=now_jst()), parties=[])
        self.app.states[999] = SimpleNamespace(events=[event], reboot_handled=False)
        context = SimpleNamespace(channel=Mock(), respond=AsyncMock())
        with patch('party_bot.main.subprocess.Popen') as popen:
            await self.app.reboot(context)
        popen.assert_not_called()
        self.assertIs(self.app.reboot_request, context.channel)

    async def test_reboot_preserves_arguments_and_launches_only_once(self):
        self.app.cli_args = ['--config', 'custom.json', '--data-dir', 'data']
        with patch('party_bot.main.subprocess.Popen') as popen:
            await self.app.reboot()
            await self.app.reboot()
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0][-4:], self.app.cli_args)
        self.client.close.assert_awaited_once()

    async def test_immediate_reboot_ignores_live_events_in_all_guilds(self):
        await self.app.fetch()
        self.app.states[123].add_event(EventDefinition(title='local', starts_at=now_jst()))
        event = EventInstance(EventDefinition(title='other', starts_at=now_jst()), parties=[])
        self.app.states[999] = SimpleNamespace(events=[event])
        with patch('party_bot.main.subprocess.Popen') as popen:
            await self.app.reboot(force=True)
        popen.assert_called_once()
        self.client.close.assert_awaited_once()
        self.assertFalse(self.app.reboot_request)

    async def test_stable_reboot_waits_for_checkout_before_launch_and_close(self):
        self.app.cli_args = ['--config', 'custom.json']
        self.app.states[123] = SimpleNamespace(events=[
            EventInstance(EventDefinition(title='live', starts_at=now_jst()), parties=[])])
        order = []

        def checkout(*args, **kwargs):
            order.append('checkout')
            self.client.close.assert_not_awaited()

        with patch('party_bot.main.subprocess.run', side_effect=checkout) as run, \
                patch('party_bot.main.subprocess.Popen', side_effect=lambda *args: order.append('launch')) as popen:
            await self.app.reboot(stable=True)
            await self.app.reboot(stable=True)
        self.assertEqual(order, ['checkout', 'launch'])
        run.assert_called_once_with(['git', 'checkout', 'main'],
                                    cwd=Path(__file__).resolve().parents[2],
                                    check=True, capture_output=True, text=True)
        self.assertEqual(popen.call_args.args[0][-2:], self.app.cli_args)
        self.client.close.assert_awaited_once()

    async def test_stable_checkout_failure_keeps_bot_open_and_allows_retry(self):
        with patch('party_bot.main.subprocess.run', side_effect=subprocess.CalledProcessError(1, 'git')), \
                patch('party_bot.main.subprocess.Popen') as popen:
            with self.assertRaises(subprocess.CalledProcessError):
                await self.app.reboot(stable=True)
        popen.assert_not_called()
        self.client.close.assert_not_awaited()
        self.assertFalse(self.app._rebooting)
        with patch('party_bot.main.subprocess.run') as run, patch('party_bot.main.subprocess.Popen') as popen:
            await self.app.reboot(stable=True)
        run.assert_called_once()
        popen.assert_called_once()
        self.client.close.assert_awaited_once()

    async def test_bot_maintenance_subcommands_use_separate_legacy_role_policies(self):
        from party_bot.ui.views import RebootView

        await self.app.fetch()
        bot = create_bot(config=self.config, data_dir=self.directory)
        self.addAsyncCleanup(bot.close)
        bot.application.states = self.app.states
        bot.application.factories = self.app.factories
        group = next(command for command in bot.pending_application_commands if command.name == 'f-bot')
        user = SimpleNamespace(id=42, guild_permissions=Permissions(), roles=[self.roles[40]])
        ctx = SimpleNamespace(bot=bot, guild=self.guild, author=user, interaction=SimpleNamespace(),
                              respond=AsyncMock(), defer=AsyncMock())

        async def invoke(action):
            ctx.interaction.data = {'options': [{'name': action}]}
            await group.invoke(ctx)

        policies = self.app.command_roles
        policies.update(123, 'f-restart', 'allow', 40)
        policies.update(123, 'f-fetch', 'allow', 50)
        policies.update(123, 'f-stop', 'allow', 60)
        with patch('party_bot.main.subprocess.Popen') as popen:
            await invoke('restart')
        popen.assert_not_called()
        view = ctx.respond.await_args.kwargs['view']
        self.addCleanup(view.stop)
        self.assertIsInstance(view, RebootView)
        self.assertEqual({button.label for button in view.children},
                         {'全イベント終了後に再起動', 'すぐに再起動', '安定版再起動'})
        self.assertTrue(ctx.respond.await_args.kwargs['ephemeral'])

        with patch.object(bot.application, 'fetch', new_callable=AsyncMock) as reload_config, \
                patch.object(bot.application.loop, 'cancel') as cancel_loop, \
                patch.object(bot, 'close', new_callable=AsyncMock) as close:
            for action in ('reload', 'stop'):
                with self.subTest(action=action), self.assertRaises(CheckFailure):
                    await invoke(action)
            reload_config.assert_not_awaited()
            close.assert_not_awaited()

            user.roles = [self.roles[50]]
            await invoke('reload')
            reload_config.assert_awaited_once_with()
            self.assertIn('サーバー設定を再取得しました', message_text(ctx.respond.await_args))
            with self.assertRaises(CheckFailure):
                await invoke('stop')

            user.roles = [self.roles[60]]
            await invoke('stop')
            cancel_loop.assert_called_once_with()
            close.assert_awaited_once_with()

    async def test_reboot_launch_failure_keeps_bot_open_and_allows_retry(self):
        with patch('party_bot.main.subprocess.Popen', side_effect=OSError('launch failed')):
            with self.assertRaises(OSError):
                await self.app.reboot()
        self.assertFalse(self.app._rebooting)
        self.client.close.assert_not_awaited()
        with patch('party_bot.main.subprocess.Popen') as popen:
            await self.app.reboot()
        popen.assert_called_once()
        self.client.close.assert_awaited_once()

    async def test_presence_clears_after_event_finishes(self):
        await self.app.fetch()
        now = now_jst()
        event = self.app.states[123].add_event(EventDefinition(title='hunt', starts_at=now))
        event.processed_phases.add(EventPhase.START)
        with patch('party_bot.main.now_jst', return_value=now):
            await self.app.update_presence()
            self.assertEqual(self.client.change_presence.call_args.kwargs['activity'].name, 'Hunting:hunt ' + now.strftime('%H時'))
            event.completed = True
            await self.app.update_presence()
            self.client.change_presence.assert_awaited_with(activity=None)
            await self.app.update_presence()
        self.assertEqual(self.client.change_presence.await_count, 2)

    async def test_presence_tracks_overlapping_guilds_and_expired_events(self):
        await self.app.fetch()
        now = now_jst()
        first = self.app.states[123].add_event(EventDefinition(title='first', starts_at=now-timedelta(minutes=10)))
        second = EventInstance(EventDefinition(title='second', starts_at=now))
        self.app.states[999] = SimpleNamespace(events=[second])
        for event in (first, second):
            event.processed_phases.add(EventPhase.START)
        with patch('party_bot.main.now_jst', return_value=now):
            await self.app.update_presence()
            self.assertTrue(self.client.change_presence.call_args.kwargs['activity'].name.startswith('Hunting:second '))
            second.completed = True
            await self.app.update_presence()
            self.assertTrue(self.client.change_presence.call_args.kwargs['activity'].name.startswith('Hunting:first '))
        with patch('party_bot.main.now_jst', return_value=first.ends_at):
            await self.app.update_presence()
        self.client.change_presence.assert_awaited_with(activity=None)

    async def test_restart_during_recruitment_waits_then_reboots_on_finish(self):
        await self.app.fetch()
        state = self.app.states[123]
        state.PARTY_LOG = SimpleNamespace(send=AsyncMock())
        now = now_jst()
        event = state.add_event(EventDefinition(title='hunt', starts_at=now+timedelta(minutes=20)))
        event.processed_phases.add(EventPhase.RECRUITING)
        context = SimpleNamespace(channel=SimpleNamespace(send=AsyncMock()), respond=AsyncMock())
        scheduler = self.app.schedulers[123]
        scheduler.last_refresh = now
        with patch('party_bot.main.now_jst', return_value=now), patch('party_bot.main.subprocess.Popen') as popen:
            await self.app.reboot(context)
            popen.assert_not_called()
            context.respond.assert_awaited_once_with('進行中の全イベントが終了してから再起動します')
            with patch('party_bot.main.now_jst', return_value=event.ends_at):
                await scheduler.tick(event.ends_at)
            self.assertTrue(event.completed)
            popen.assert_called_once()
            self.client.close.assert_awaited_once()

    async def test_scheduled_restart_closes_discord_before_loop_exits(self):
        bot = create_bot()
        self.addAsyncCleanup(bot.close)
        bot.ws = SimpleNamespace(open=True, close=AsyncMock())
        app = bot.application
        app.loop.change_interval(seconds=0.01)
        scheduler = SimpleNamespace(tick=AsyncMock(side_effect=app.reboot_when_idle), close=AsyncMock())
        app.schedulers[123] = scheduler
        with patch('party_bot.main.subprocess.Popen') as popen:
            await asyncio.wait_for(app.loop.start(), timeout=2)
        popen.assert_called_once()
        scheduler.close.assert_awaited_once()
        bot.ws.close.assert_awaited_once_with(code=1000)
        self.assertTrue(bot.is_closed())

    async def test_normal_close_cancels_running_scheduler_and_disconnects(self):
        bot = create_bot()
        self.addAsyncCleanup(bot.close)
        bot.ws = SimpleNamespace(open=True, close=AsyncMock())
        app = bot.application
        started = asyncio.Event()

        async def blocked_tick():
            started.set()
            await asyncio.Event().wait()

        app.schedulers[123] = SimpleNamespace(tick=blocked_tick, close=AsyncMock())
        task = app.loop.start()
        await asyncio.wait_for(started.wait(), timeout=2)
        await bot.close()
        with self.assertRaises(asyncio.CancelledError):
            await task
        bot.ws.close.assert_awaited_once_with(code=1000)
        self.assertTrue(bot.is_closed())

    async def test_tick_restores_presence_without_replaying_start_phase(self):
        await self.app.fetch()
        now = now_jst()
        event = self.app.states[123].add_event(EventDefinition(title='restored', starts_at=now))
        event.processed_phases.update(phase for phase in EventPhase if phase is not EventPhase.FINISH)
        self.app.schedulers[123].last_refresh = now
        with patch('party_bot.main.now_jst', return_value=now):
            await self.app.tick()
        self.assertTrue(self.client.change_presence.call_args.kwargs['activity'].name.startswith('Hunting:restored '))

    async def test_presence_failure_retries_on_next_tick(self):
        self.client.change_presence.side_effect = [RuntimeError('disconnected'), None]
        with self.assertLogs(level='ERROR'):
            await self.app.tick()
        await self.app.tick()
        self.assertEqual(self.client.change_presence.await_count, 2)
        self.client.change_presence.assert_awaited_with(activity=None)

    async def test_real_bot_registers_commands_without_role_management(self):
        bot = create_bot()
        commands = {command.name: command for command in bot.pending_application_commands}
        self.assertTrue({'f-auto-schedule', 'f-events', 'f-bot', 'f-admin-settings'} <= commands.keys())
        self.assertNotIn('role-settings', commands)
        command = next(c for c in commands['f-events'].subcommands if c.name == 'create')
        self.assertEqual([(option.name, option.required) for option in command.options],
                         [('title', False), ('starts_at', False), ('recruitment_text', False),
                          ('channel', False), ('formation_before', False), ('recruit_before', False), ('remind_before', False),
                          ('end_after', False), ('light_party_limit', False), ('template', False),
                          ('create_feedback_threads', False)])
        await bot.close()

    async def formation_command(self):
        await self.app.fetch()
        bot = create_bot()
        self.addAsyncCleanup(bot.close)
        from party_bot.commands import register_slash_commands
        # Bind the real commands to the configured, isolated application.
        bot.pending_application_commands.clear()
        register_slash_commands(bot, self.app)
        group = next(c for c in bot.pending_application_commands if c.name == 'f-events')
        command = next(c for c in group.subcommands if c.name == 'create')
        ctx = SimpleNamespace(guild=self.guild, author=SimpleNamespace(
            guild_permissions=Permissions(manage_guild=True)), respond=AsyncMock(), defer=AsyncMock())
        return command, ctx

    async def test_formation_creates_named_event_at_requested_time_and_survives_refresh(self):
        get_emoji = self.client.get_emoji
        role_emoji = PartialEmoji(name='healer', id=1234567890123456789, animated=True)
        self.client.get_emoji = lambda key: role_emoji if key == 10 else get_emoji(key)
        command, ctx = await self.formation_command()
        with patch('party_bot.commands.now_jst', return_value=datetime(2030, 1, 1, 12)):
            await command.callback(ctx, title=' 防衛軍周回 ', starts_at='2030-01-02 00:15')
        state = self.app.states[123]
        event, = state.events
        await self.app.schedulers[123].discord_events._task
        jst = timezone(timedelta(hours=9))
        self.guild.create_scheduled_event.assert_awaited_once_with(
            name='防衛軍周回', start_time=datetime(2030, 1, 2, 0, 15, tzinfo=jst),
            end_time=datetime(2030, 1, 2, 1, 15, tzinfo=jst), location='https://discord.com/channels/123/1',
            description=(
                '日時\n'
                '募集開始: 2030-01-01 23:45\n'
                '募集終了: 2030-01-02 00:05\n'
                '開始: 2030-01-02 00:15\n'
                '終了: 2030-01-02 01:15\n\n'
                '編成\n'
                '<a:healer:1234567890123456789>: 1人\n\n'
                f'募集インスタンスID: {event.event_id}'
            ))
        self.assertEqual(event.title, '防衛軍周回')
        self.assertEqual(event.starts_at, datetime(2030, 1, 2, 0, 15))
        self.assertIsNone(event.definition.force_id)
        self.assertFalse(event.scheduled)
        self.assertEqual(state.selected_force_ids, set())
        state.sync_schedule([], now=datetime(2030, 1, 1, 12))
        self.assertEqual(state.events, [event])
        self.assertIn('2030-01-02 00:15', message_text(ctx.respond.call_args))
        self.assertTrue(ctx.respond.call_args.kwargs['ephemeral'])

    async def test_formation_can_start_recruiting_immediately(self):
        from party_bot.events.party_event import advance_event

        command, ctx = await self.formation_command()
        now = datetime(2030, 1, 1, 20, 40)
        with patch('party_bot.commands.now_jst', return_value=now):
            await command.callback(ctx, title='周回募集', starts_at='2030-01-01 21:00')
        state = self.app.states[123]
        event, = state.events
        self.assertIsNone(event.definition.force_id)
        message = SimpleNamespace(id=321, channel=SimpleNamespace(id=1), add_reaction=AsyncMock(),
                                  jump_url='https://discord.com/channels/123/1/321')
        state.PARTY_CH = SimpleNamespace(send=AsyncMock(return_value=message))
        await advance_event(self.app.schedulers[123].runtime, event, now)
        self.assertIsNone(event.error)
        self.assertIn('周回募集', message_text(state.PARTY_CH.send.call_args))
        message.add_reaction.assert_awaited_once_with(state.RECRUITING_EMOJI)

    async def test_formation_rejects_invalid_settings_without_creating_events(self):
        command, ctx = await self.formation_command()
        cases = [
            (' ', '2030-01-02 21:00'),
            ('周回', 'tomorrow'),
            ('周回', '2030-02-30 21:00'),
            ('周回', '2030-01-01 11:59'),
            ('周回', '2030-01-01 12:00'),
        ]
        for title, starts_at in cases:
            with self.subTest(title=title, starts_at=starts_at):
                ctx.respond.reset_mock()
                with patch('party_bot.commands.now_jst', return_value=datetime(2030, 1, 1, 12)):
                    await command.callback(ctx, title=title, starts_at=starts_at)
                self.assertEqual(self.app.states[123].events, [])
                ctx.respond.assert_awaited_once()
                self.assertTrue(ctx.respond.call_args.kwargs['ephemeral'])

    async def test_events_create_inherits_legacy_permission_without_granting_other_actions(self):
        await self.app.fetch()
        bot = create_bot(config=self.config, data_dir=self.directory)
        self.addAsyncCleanup(bot.close)
        bot.application.states = self.app.states
        group = next(command for command in bot.pending_application_commands if command.name == 'f-events')
        user = SimpleNamespace(id=777, guild_permissions=Permissions(), roles=[self.roles[40]])
        ctx = SimpleNamespace(bot=bot, guild=self.guild, author=user, interaction=SimpleNamespace(),
                              respond=AsyncMock(), defer=AsyncMock())

        async def invoke(action, **values):
            options = [{'name': key, 'type': 3, 'value': value} for key, value in values.items()]
            ctx.interaction.data = {'options': [{'name': action, 'options': options}]}
            await group.invoke(ctx)

        with self.assertRaises(CheckFailure):
            await invoke('create')
        self.app.command_roles.update(123, 'f-formation', 'allow', 40)
        await invoke('create')
        self.assertIn('view', ctx.respond.await_args.kwargs)
        self.assertEqual(self.app.states[123].events, [])
        with self.assertRaises(CheckFailure):
            await invoke('list')

        with patch('party_bot.commands.now_jst', return_value=datetime(2030, 1, 1, 12)):
            await invoke('create', title='周回', starts_at='2030-01-02 21:00')
        self.assertEqual(len(self.app.states[123].events), 1)
        self.assertEqual(self.app.states[123].events[0].title, '周回')

    async def test_force_command_persists_selection_and_preserves_live_events(self):
        from party_bot.commands import register_slash_commands
        import discord

        await self.app.fetch()
        state = self.app.states[123]
        live = state.add_event(EventDefinition(title='live', starts_at=now_jst()))
        live.parties = []
        starts_at = now_jst() + timedelta(hours=2)
        self.app.get_schedule = AsyncMock(return_value=[DefenseScheduleEntry(starts_at, 2, False)])
        bot = discord.Bot()
        register_slash_commands(bot, self.app)
        group = next(c for c in bot.pending_application_commands if c.name == 'f-auto-schedule')
        command = next(c for c in group.subcommands if c.name == 'force')
        ctx = SimpleNamespace(guild=self.guild, author=SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_guild=True)),
            respond=AsyncMock(), defer=AsyncMock())
        await command.callback(ctx, force_id=2, enabled=True)
        self.assertIn(2, state.selected_force_ids)
        self.assertIn(2, load_selections(self.app.selections_path)[123])
        self.assertTrue(any(e.definition.force_id == 2 for e in state.events))
        await command.callback(ctx, force_id=2, enabled=False)
        self.assertNotIn(2, state.selected_force_ids)
        self.assertEqual(state.events, [live])
        await bot.close()

    async def test_force_subcommand_inherits_legacy_permission(self):
        await self.app.fetch()
        bot = create_bot(config=self.config, data_dir=self.directory, selections=self.app.selections_path)
        self.addAsyncCleanup(bot.close)
        bot.application.states = self.app.states
        bot.application.get_schedule = AsyncMock(return_value=[
            DefenseScheduleEntry(now_jst() + timedelta(hours=2), 2, False)])
        group = next(command for command in bot.pending_application_commands if command.name == 'f-auto-schedule')
        user = SimpleNamespace(guild_permissions=Permissions(), roles=[self.roles[40]])
        ctx = SimpleNamespace(bot=bot, guild=self.guild, author=user, interaction=SimpleNamespace(),
                              respond=AsyncMock(), defer=AsyncMock())

        async def invoke():
            ctx.interaction.data = {'options': [{'name': 'force', 'options': [
                {'name': 'force_id', 'type': 4, 'value': 2},
            ]}]}
            await group.invoke(ctx)

        with self.assertRaises(CheckFailure):
            await invoke()
        bot.application.get_schedule.assert_not_awaited()
        self.app.command_roles.update(123, 'f-force', 'allow', 40)
        await invoke()
        self.assertEqual(self.app.states[123].selected_force_ids, {2})
        self.assertTrue(self.app.selections_path.exists())


class ImportTests(unittest.TestCase):
    def test_import_has_no_bot_or_role_bot_dependency(self):
        source = str(Path(__file__).resolve().parents[2] / 'src')
        code = ('import sys; sys.path.insert(0, ' + repr(source) + '); '
                'import party_bot.main as m; '
                'assert not hasattr(m, "client"); '
                'assert "role_bot.main" not in sys.modules')
        result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
