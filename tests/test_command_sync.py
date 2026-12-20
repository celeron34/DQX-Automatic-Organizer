import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot_common.commands import CommandSyncBot
from party_bot.main import create_bot as create_party_bot
from role_bot.main import create_bot as create_role_bot


class CommandSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_role_configuration_is_admin_only_and_other_commands_use_local_checks(self):
        party = create_party_bot()
        role = create_role_bot(guild_configs=[])
        self.addAsyncCleanup(party.close)
        self.addAsyncCleanup(role.close)
        for bot, manager in ((party, 'f-command-role'), (role, 'role-command-role')):
            for command in bot.pending_application_commands:
                with self.subTest(command=command.name):
                    if command.name == manager:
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

    async def test_uploads_force_name_definition_and_removes_global_commands(self):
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
        command = next(command for command in uploaded if command['name'] == 'f-force-name')
        self.assertEqual([(option['name'], option['required']) for option in command['options']],
                         [('force_id', False), ('name', False), ('delete', False)])
        self.assertEqual(command['options'][0]['min_value'], 0)
        self.assertEqual(command['options'][1]['max_length'], 100)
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
