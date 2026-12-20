import importlib
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from role_bot.main import RoleBotApplication, SETTINGS_CONTENT, create_bot
from role_bot.commands import register_commands
from role_bot.views import RoleManageView


class Role:
    def __init__(self, role_id):
        self.id = role_id


class RoleBotImportTests(unittest.TestCase):
    def test_import_does_not_construct_bot_or_access_configuration(self):
        with patch('discord.Bot') as bot, patch('builtins.open') as opened:
            importlib.reload(importlib.import_module('role_bot.main'))
        bot.assert_not_called()
        opened.assert_not_called()

    def test_create_bot_is_independent_and_registers_only_role_commands(self):
        with patch('role_bot.main.CommandSyncBot') as bot_type:
            bot = create_bot(guild_configs=[])
        self.assertIs(bot, bot_type.return_value)
        self.assertEqual({call.kwargs['name'] for call in bot.slash_command.call_args_list},
                         {'role-settings', 'role-restart', 'role-command-role'})
        self.assertEqual(bot.add_listener.call_count, 2)


class RoleBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.role_a, self.role_b, self.unrelated = Role(1), Role(2), Role(3)
        self.config = {
            'guildID': 10, 'channels': {'command': 20},
            'settingRoles': [
                {'name': 'A', 'role': 1, 'emoji': 100},
                {'name': 'B', 'role': 2, 'emoji': 200},
            ],
        }
        self.user = SimpleNamespace(
            roles=[self.role_b, self.unrelated], add_roles=AsyncMock(),
            remove_roles=AsyncMock(),
        )
        self.interaction = SimpleNamespace(
            user=self.user, guild=SimpleNamespace(id=10),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        self.message = SimpleNamespace(
            id=30, author=SimpleNamespace(id=99), content=SETTINGS_CONTENT,
            edit=AsyncMock(), jump_url='https://discord.test/message',
        )

        async def history(**kwargs):
            for item in self.history:
                yield item

        self.history = []
        self.channel = SimpleNamespace(
            guild=SimpleNamespace(id=10), send=AsyncMock(return_value=self.message),
            history=Mock(side_effect=history), purge=AsyncMock(),
        )
        server = SimpleNamespace(get_role=lambda role_id: {1: self.role_a, 2: self.role_b}[role_id])
        self.bot = SimpleNamespace(
            get_guild=Mock(return_value=server),
            get_channel=Mock(return_value=self.channel),
            get_emoji=Mock(return_value=None), add_view=Mock(),
            user=SimpleNamespace(id=99),
            close=AsyncMock(),
        )
        self.application = RoleBotApplication(self.bot, [self.config])

    async def press(self, view, label):
        await next(item for item in view.children if item.label == label).callback(self.interaction)

    async def test_buttons_toggle_their_own_role(self):
        view = self.application.make_view(10)
        await self.press(view, 'A')
        await self.press(view, 'B')
        self.user.add_roles.assert_awaited_once_with(self.role_a)
        self.user.remove_roles.assert_awaited_once_with(self.role_b)
        self.assertTrue(view.is_persistent())

    async def test_clear_keeps_roles_outside_configuration(self):
        view = self.application.make_view(10)
        await self.press(view, 'オールクリア')
        self.user.remove_roles.assert_awaited_once_with(self.role_b)

    async def test_check_lists_only_configured_roles_privately_without_changing_roles(self):
        view = self.application.make_view(10)
        for held, expected in (([self.role_b, self.unrelated], '❌ A：なし\n✅ B：あり'),
                               ([self.role_a, self.role_b], '✅ A：あり\n✅ B：あり'),
                               ([], '❌ A：なし\n❌ B：なし')):
            with self.subTest(held=held):
                self.user.roles = held
                await self.press(view, 'ロール確認')
                response = self.interaction.response.send_message.call_args.kwargs
                self.assertEqual(response['embed'].description, expected)
                self.assertTrue(response['ephemeral'])
        self.user.add_roles.assert_not_awaited()
        self.user.remove_roles.assert_not_awaited()
        self.assertTrue(view.is_persistent())

    async def test_check_handles_empty_configuration(self):
        await self.press(RoleManageView({}), 'ロール確認')
        self.assertEqual(self.interaction.response.send_message.call_args.kwargs['embed'].description,
                         'ロールが設定されていません')

    async def test_role_limit_reserves_both_action_buttons(self):
        roles = {str(i): {'role': Role(i), 'emoji': None} for i in range(23)}
        view = RoleManageView(roles)
        self.assertEqual(len(view.children), 25)
        self.assertTrue(view.is_persistent())
        roles['extra'] = {'role': Role(24), 'emoji': None}
        with self.assertRaisesRegex(ValueError, '23'):
            RoleManageView(roles)

    async def test_reconnect_does_not_publish_again(self):
        await self.application.on_ready()
        await self.application.on_ready()
        self.channel.send.assert_awaited_once()
        self.channel.purge.assert_not_awaited()
        self.bot.add_view.assert_called_once()

    async def test_restart_restores_only_owned_settings(self):
        other_message = SimpleNamespace(author=SimpleNamespace(id=98), content=SETTINGS_CONTENT)
        self.history = [other_message, self.message]
        await self.application.publish_settings(10)
        self.message.edit.assert_awaited_once()
        self.channel.send.assert_not_awaited()
        self.assertIs(self.application.messages[10], self.message)

    async def test_deleted_unrelated_message_is_ignored(self):
        await self.application.on_ready()
        await self.application.on_raw_message_delete(SimpleNamespace(guild_id=10, message_id=31))
        self.channel.send.assert_awaited_once()

    async def test_deleted_owned_message_is_recreated(self):
        await self.application.on_ready()
        await self.application.on_raw_message_delete(SimpleNamespace(guild_id=10, message_id=30))
        self.assertEqual(self.channel.send.await_count, 2)

    async def test_settings_command_accepts_discord_authorized_non_manager(self):
        commands = {}
        def slash_command(**options):
            def register(callback):
                commands[options['name']] = callback
                return callback
            return register
        register_commands(SimpleNamespace(slash_command=slash_command), self.application)
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=10),
            author=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=False, manage_roles=False)),
            respond=AsyncMock(), defer=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()),
        )
        await commands['role-settings'](ctx)
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        self.channel.send.assert_awaited_once()
        ctx.followup.send.assert_awaited_once()

    async def test_restart_preserves_arguments_and_launches_only_once(self):
        self.application.cli_args = ['--config', 'custom IDs.json', '--token-file', 'custom_token.json']
        ctx = SimpleNamespace(respond=AsyncMock())
        with patch('role_bot.main.subprocess.Popen') as popen:
            await self.application.restart(ctx)
            await self.application.restart(ctx)
        popen.assert_called_once_with([sys.executable, '-m', 'role_bot', *self.application.cli_args])
        self.bot.close.assert_awaited_once()

    async def test_restart_launch_failure_keeps_bot_open_and_allows_retry(self):
        ctx = SimpleNamespace(respond=AsyncMock())
        with patch('role_bot.main.subprocess.Popen', side_effect=OSError('cannot launch')):
            with self.assertRaises(OSError):
                await self.application.restart(ctx)
        self.bot.close.assert_not_awaited()
        with patch('role_bot.main.subprocess.Popen') as popen:
            await self.application.restart(ctx)
        popen.assert_called_once()
        self.bot.close.assert_awaited_once()

    async def test_restart_command_keeps_defaults_and_accepts_discord_role_override(self):
        import discord
        bot = discord.Bot()
        self.addAsyncCleanup(bot.close)
        register_commands(bot, self.application)
        command = next(c for c in bot.pending_application_commands if c.name == 'role-restart')
        self.assertTrue(command.default_member_permissions.manage_guild)
        self.application.restart = AsyncMock()
        for guild_id, administrator, manage_guild, allowed in (
            (None, True, True, False), (999, True, True, False),
            (10, False, False, True), (10, False, True, True), (10, True, False, True),
        ):
            with self.subTest(guild_id=guild_id, administrator=administrator, manage_guild=manage_guild):
                self.application.restart.reset_mock()
                ctx = SimpleNamespace(
                    guild=SimpleNamespace(id=guild_id) if guild_id else None,
                    author=SimpleNamespace(guild_permissions=SimpleNamespace(
                        administrator=administrator, manage_guild=manage_guild)), respond=AsyncMock())
                await command.callback(ctx)
                if allowed:
                    self.application.restart.assert_awaited_once_with(ctx)
                else:
                    self.application.restart.assert_not_awaited()
                    ctx.respond.assert_awaited_once()

    async def test_entry_point_passes_startup_arguments_to_application(self):
        import role_bot.main as module
        args = ['--config', 'custom IDs.json', '--token-file', 'custom_token.json']
        with patch('pathlib.Path.open', unittest.mock.mock_open(read_data='{"token": "test"}')), \
                patch.object(module, 'create_bot') as factory:
            module.main(args)
        factory.assert_called_once_with('custom IDs.json', cli_args=args)
        factory.return_value.run.assert_called_once_with('test')


if __name__ == '__main__':
    unittest.main()
