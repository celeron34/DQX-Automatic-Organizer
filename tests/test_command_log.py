from datetime import datetime, timezone
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from party_bot.main import create_bot as create_party_bot
from role_bot.main import create_bot as create_role_bot


class CommandLogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.guild = SimpleNamespace(id=123, get_channel=Mock())
        self.author = SimpleNamespace(name='user_name', nick='サーバー名', roles=[],
                                      guild_permissions=discord.Permissions(administrator=True))
        self.channel = Mock(spec=discord.TextChannel, guild=self.guild, send=AsyncMock())
        self.party = create_party_bot(data_dir=directory.name)
        self.party.application.states[self.guild.id] = SimpleNamespace(GUILD=self.guild, DEV_CH=self.channel)
        self.addAsyncCleanup(self.party.close)

        @self.party.slash_command(name='test-arguments')
        async def accept_text(ctx, text: str):
            await ctx.respond('received')

    async def invoke(self, bot, name, *, options=(), subcommand=None):
        if subcommand:
            options = [{'name': subcommand, 'type': 1, 'options': list(options)}]
        interaction = SimpleNamespace(
            id=discord.utils.time_snowflake(datetime(2026, 12, 31, 15, tzinfo=timezone.utc)),
            type=discord.InteractionType.application_command,
            data={'id': '42', 'type': 1, 'name': name, 'options': list(options)},
            guild=self.guild, user=self.author, _state=bot._connection,
            respond=AsyncMock(), response=SimpleNamespace(defer=AsyncMock()),
        )
        with patch.object(bot, 'dispatch'):
            await bot.process_application_commands(interaction)
        interaction.respond.assert_awaited_once()

    def posted_content(self):
        self.channel.send.assert_awaited_once()
        return self.channel.send.await_args.args[0]

    async def test_group_command_logs_the_invocation_and_supplied_arguments(self):
        await self.invoke(self.party, 'f-template', subcommand='list',
                          options=[{'name': 'page', 'type': 4, 'value': 1}])
        self.assertEqual(self.posted_content(),
                         '[2027-01-01 00:00:00 JST] 成功 | user\\_name（サーバー名） | /f-template list | {"page":1}')
        self.assertEqual(self.channel.send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})

    async def test_handled_validation_error_logs_failure(self):
        await self.invoke(self.party, 'f-rand', options=[{'name': 'min', 'type': 4, 'value': 2},
                                                        {'name': 'max', 'type': 4, 'value': 1}])
        self.assertEqual(self.posted_content(),
                         '[2027-01-01 00:00:00 JST] 失敗 | user\\_name（サーバー名） | /f-rand | {"min":2,"max":1}')

    async def test_permission_denial_logs_failure_with_full_command_name(self):
        self.author.guild_permissions = discord.Permissions.none()
        await self.invoke(self.party, 'f-bot', subcommand='stop')
        content = self.posted_content()
        self.assertIn('失敗', content)
        self.assertIn('/f-bot stop', content)

    async def test_stop_posts_once_before_closing(self):
        async def close():
            self.assertIn('成功', self.posted_content())

        with patch.object(self.party, 'close', side_effect=close) as closing:
            await self.invoke(self.party, 'f-bot', subcommand='stop')
            closing.assert_awaited_once()
        self.channel.send.assert_awaited_once()

    async def test_role_bot_uses_its_guild_config_and_logs_callback_exceptions(self):
        role = create_role_bot(guild_configs=[{'guildID': self.guild.id, 'channels': {'develop': 456}}])
        self.addAsyncCleanup(role.close)
        self.guild.get_channel.return_value = self.channel
        self.author.nick = None
        with patch('role_bot.main.subprocess.Popen', side_effect=OSError('restart failed')):
            await self.invoke(role, 'role-restart')
        self.guild.get_channel.assert_called_once_with(456)
        self.assertEqual(self.posted_content(),
                         '[2027-01-01 00:00:00 JST] 失敗 | user\\_name（なし） | /role-restart | {}')

    async def test_unavailable_or_cross_guild_destination_does_not_interrupt_commands(self):
        state = self.party.application.states[self.guild.id]
        state.DEV_CH = None
        await self.invoke(self.party, 'f-template', subcommand='list')
        state.DEV_CH = self.channel
        self.channel.guild = SimpleNamespace(id=999)
        await self.invoke(self.party, 'f-template', subcommand='list')
        self.channel.send.assert_not_awaited()

    async def test_discord_send_failure_does_not_interrupt_command(self):
        self.channel.send.side_effect = discord.HTTPException(SimpleNamespace(status=403, reason='Forbidden'), '')
        with self.assertLogs(level='ERROR') as logs:
            await self.invoke(self.party, 'f-template', subcommand='list')
        self.assertIn('/f-template list', logs.output[0])

    async def test_multiline_arguments_and_nickname_stay_on_one_line(self):
        self.author.nick = 'サーバー\n名'
        value = 'first\nsecond\u2028third @everyone'
        await self.invoke(self.party, 'test-arguments', options=[{'name': 'text', 'type': 3, 'value': value}])
        content = self.posted_content()
        self.assertEqual(content.splitlines(), [content])
        self.assertIn(r'サーバー\\n名', content)
        self.assertTrue(content.endswith(r'{"text":"first\\nsecond\\u2028third @everyone"}'))
        self.assertEqual(self.channel.send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})

    async def test_long_arguments_are_attached_in_full_to_one_log_message(self):
        value = '🎮' * 1100 + '@everyone'

        async def verify_attachment(content, *, file, **kwargs):
            self.assertEqual(file.filename, 'command-arguments.json')
            self.assertEqual(json.load(file.fp), {'text': value})

        self.channel.send.side_effect = verify_attachment
        await self.invoke(self.party, 'test-arguments', options=[{'name': 'text', 'type': 3, 'value': value}])
        self.assertEqual(self.posted_content(),
                         '[2027-01-01 00:00:00 JST] 成功 | user\\_name（サーバー名） | /test-arguments | （引数は添付ファイル）')

    async def test_attachment_denial_still_posts_one_line_with_an_argument_preview(self):
        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), '')
        self.channel.send.side_effect = [forbidden, None]
        value = '🎮' * 1100
        await self.invoke(self.party, 'test-arguments', options=[{'name': 'text', 'type': 3, 'value': value}])
        upload, posted = self.channel.send.await_args_list
        self.assertIn('file', upload.kwargs)
        self.assertNotIn('file', posted.kwargs)
        content = posted.args[0]
        self.assertIn('/test-arguments | {"text":"🎮', content)
        self.assertTrue(content.endswith('…（引数の全文を添付できませんでした）'))
        self.assertEqual(content.splitlines(), [content])
        self.assertLessEqual(len(content.encode('utf-16-le')), 4000)
