import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from discord import Permissions

from bot_common.commands import CommandSyncBot
from party_bot.main import create_bot as create_party_bot
from role_bot.main import create_bot as create_role_bot


class CommandSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_role_configuration_is_admin_only_and_other_commands_use_local_checks(self):
        party = create_party_bot()
        role = create_role_bot(guild_configs=[])
        self.addAsyncCleanup(party.close)
        self.addAsyncCleanup(role.close)
        for bot, admin_commands in ((party, {'f-admin-settings'}), (role, {'role-command-role'})):
            for command in bot.pending_application_commands:
                with self.subTest(command=command.name):
                    if command.name in admin_commands:
                        self.assertTrue(command.default_member_permissions.administrator)
                    else:
                        self.assertIsNone(command.default_member_permissions)

    async def make_bot(self):
        bot = CommandSyncBot()
        self.addAsyncCleanup(bot.close)
        bot.wait_until_ready = AsyncMock()
        bot.command_guild_ids = lambda: [2, 1, 2, 999]
        bot.get_guild = lambda guild_id: object() if guild_id != 999 else None
        return bot

    async def test_sync_forces_startup_and_rechecks_on_reconnect(self):
        bot = await self.make_bot()
        bot.sync_commands = AsyncMock()
        self.assertFalse(bot.auto_sync_commands)
        await bot.on_connect()
        await asyncio.wait_for(bot._command_sync_task, timeout=2)
        bot.sync_commands.assert_awaited_once_with(force=True, guild_ids=[1, 2])
        await bot.on_connect()
        await asyncio.wait_for(bot._command_sync_task, timeout=2)
        bot.sync_commands.assert_awaited_with(force=False, guild_ids=[1, 2])

    async def test_failed_sync_retries_without_duplicate_tasks(self):
        bot = await self.make_bot()
        bot.sync_commands = AsyncMock(side_effect=[RuntimeError('temporary error'), None])
        sleeping = asyncio.Event()
        resume = asyncio.Event()

        async def sleep(seconds):
            self.assertEqual(seconds, 30)
            sleeping.set()
            await resume.wait()

        with patch('bot_common.commands.asyncio.sleep', side_effect=sleep), self.assertLogs(level='ERROR'):
            await bot.on_connect()
            await asyncio.wait_for(sleeping.wait(), timeout=2)
            task = bot._command_sync_task
            await bot.on_connect()
            self.assertIs(bot._command_sync_task, task)
            resume.set()
            await asyncio.wait_for(task, timeout=2)
        self.assertEqual(bot.sync_commands.await_count, 2)
        bot.sync_commands.assert_awaited_with(force=True, guild_ids=[1, 2])

    async def test_close_cancels_sync_and_disconnects(self):
        bot = await self.make_bot()
        started = asyncio.Event()

        async def sync(**kwargs):
            started.set()
            await asyncio.Event().wait()

        bot.sync_commands = sync
        bot.ws = SimpleNamespace(open=True, close=AsyncMock())
        await bot.on_connect()
        await asyncio.wait_for(started.wait(), timeout=2)
        await bot.close()
        self.assertTrue(bot._command_sync_task.cancelled())
        bot.ws.close.assert_awaited_once_with(code=1000)

    async def test_uploads_current_definitions_and_removes_global_commands(self):
        bot = create_party_bot()
        self.addAsyncCleanup(bot.close)
        bot.wait_until_ready = AsyncMock()
        bot.command_guild_ids = lambda: [123]
        bot.get_guild = lambda guild_id: object()
        uploaded = []

        async def upsert(application_id, guild_id, payload):
            uploaded.extend(payload)
            return [dict(command, id=str(index+100), type=1, guild_id=str(guild_id))
                    for index, command in enumerate(payload)]

        bot.http.bulk_upsert_global_commands = AsyncMock(return_value=[])
        bot.http.bulk_upsert_guild_commands = AsyncMock(side_effect=upsert)
        await asyncio.wait_for(bot._sync_commands_with_retry(), timeout=2)
        bot.http.bulk_upsert_global_commands.assert_awaited_once_with(None, [])
        export = next(command for command in uploaded if command['name'] == 'f-export')
        self.assertEqual([(option['name'], option['type']) for option in export['options']],
                         [('history', 1), ('names', 1), ('roles', 1)])
        self.assertFalse(any(command['name'].startswith('f-get-participant-') for command in uploaded))
        events = next(command for command in uploaded if command['name'] == 'f-events')
        self.assertEqual([option['name'] for option in events['options']], ['create', 'list', 'edit', 'role', 'cancel'])
        old_event_commands = {'f-formation', 'f-event-edit', 'f-event-role', 'f-event-cancel'}
        self.assertFalse(old_event_commands & {command['name'] for command in uploaded})
        maintenance = next(command for command in uploaded if command['name'] == 'f-bot')
        self.assertEqual([option['name'] for option in maintenance['options']], ['sync', 'reload', 'restart', 'stop'])
        old_bot_commands = {'f-discord-event-sync', 'f-fetch', 'f-restart', 'f-stop'}
        self.assertFalse(old_bot_commands & {command['name'] for command in uploaded})
        schedule = next(command for command in uploaded if command['name'] == 'f-auto-schedule')
        self.assertEqual({option['name'] for option in schedule['options']},
                         {'settings', 'list', 'forces', 'force', 'force-name', 'refresh'})
        self.assertTrue(all('default_member_permissions' not in option for option in schedule['options']))
        old_schedule_commands = {'f-forces', 'f-force', 'f-schedule-list', 'f-force-name', 'f-timetable'}
        self.assertFalse(old_schedule_commands & {command['name'] for command in uploaded})
        force_name = next(option for option in schedule['options'] if option['name'] == 'force-name')
        self.assertEqual([(option['name'], option['required']) for option in force_name['options']],
                         [('force_id', False), ('name', False), ('delete', False)])
        self.assertEqual(force_name['options'][0]['min_value'], 0)
        self.assertEqual(force_name['options'][1]['max_length'], 100)
        template = next(command for command in uploaded if command['name'] == 'f-template')
        self.assertEqual({option['name'] for option in template['options']}, {'list', 'save', 'delete'})
        self.assertFalse({'f-templates', 'f-template-save', 'f-template-delete'} & {command['name'] for command in uploaded})
        admin = next(command for command in uploaded if command['name'] == 'f-admin-settings')
        self.assertEqual([option['name'] for option in admin['options']], ['server', 'command-role'])
        self.assertEqual(admin['default_member_permissions'], Permissions(administrator=True).value)
        self.assertFalse(any(command['name'] == 'f-command-role' for command in uploaded))
        self.assertEqual(len(bot.application_commands), len(bot.pending_application_commands))

    async def test_role_bot_uses_same_sync_without_party_commands(self):
        bot = create_role_bot(guild_configs=[{'guildID': 10}])
        self.addAsyncCleanup(bot.close)
        bot.wait_until_ready = AsyncMock()
        bot.get_guild = lambda guild_id: object()
        bot.sync_commands = AsyncMock()
        await asyncio.wait_for(bot._sync_commands_with_retry(), timeout=2)
        bot.sync_commands.assert_awaited_once_with(force=True, guild_ids=[10])
        self.assertEqual({command.name for command in bot.pending_application_commands},
                         {'role-settings', 'role-restart', 'role-command-role'})
