import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from bot_common.permissions import CommandRoleStore, install_command_roles


class CommandRoleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'roles.json'
        self.bot = discord.Bot()
        self.addAsyncCleanup(self.bot.close)
        self.bot.command_guild_ids = lambda: [10, 20]

        @self.bot.slash_command(name='edit', default_member_permissions=discord.Permissions(manage_guild=True))
        async def edit(ctx):
            pass

        @self.bot.slash_command(name='public')
        async def public(ctx):
            pass

        @self.bot.slash_command(name='settings', default_member_permissions=discord.Permissions(administrator=True))
        async def settings(ctx):
            pass

        self.edit, self.public, self.settings = edit, public, settings
        self.store = install_command_roles(self.bot, store=CommandRoleStore(self.path), name='command-role',
                                           administrator_only=('settings',))
        self.manager = self.bot.pending_application_commands[-1]
        self.ctx = SimpleNamespace(guild=SimpleNamespace(id=10), command=edit,
                                   author=SimpleNamespace(guild_permissions=discord.Permissions(), roles=[]),
                                   respond=AsyncMock())
        self.role = SimpleNamespace(id=50, guild=self.ctx.guild, managed=False, is_default=lambda: False)

    async def check(self):
        return await self.bot.can_run(self.ctx)

    async def configure(self, action, role=None, command='edit'):
        await self.manager.callback(self.ctx, command=command, action=action, role=role)

    async def test_default_permissions_and_public_commands(self):
        self.assertFalse(await self.check())
        self.ctx.author.guild_permissions.manage_guild = True
        self.assertTrue(await self.check())
        self.ctx.author.guild_permissions.manage_guild = False
        self.ctx.command = self.public
        self.assertTrue(await self.check())
        self.ctx.guild = None
        self.assertFalse(await self.check())

    async def test_allow_remove_reset_persist_and_isolate_guilds(self):
        self.ctx.author.guild_permissions.administrator = True
        await self.configure('allow', self.role)
        self.assertEqual(CommandRoleStore(self.path).roles(10, 'edit'), [50])
        self.assertIsNone(self.store.roles(20, 'edit'))
        self.ctx.author.guild_permissions.administrator = False
        self.assertFalse(await self.check())
        self.ctx.author.roles = [self.role]
        self.assertTrue(await self.check())
        self.ctx.author.guild_permissions.administrator = True
        await self.configure('remove', self.role)
        self.ctx.author.guild_permissions.administrator = False
        self.assertFalse(await self.check())
        self.ctx.author.guild_permissions.manage_guild = True
        self.assertFalse(await self.check())
        self.ctx.author.guild_permissions.administrator = True
        await self.configure('reset')
        self.ctx.author.guild_permissions.administrator = False
        self.assertTrue(await self.check())
        self.assertIsNone(self.store.roles(10, 'edit'))

    async def test_only_administrators_can_configure_even_with_role(self):
        self.ctx.author.guild_permissions.manage_guild = True
        self.ctx.author.roles = [self.role]
        await self.configure('allow', self.role)
        self.assertFalse(self.path.exists())
        self.store.update(10, self.manager.name, 'allow', 50)
        self.ctx.command = self.manager
        self.assertFalse(await self.check())

    async def test_administrator_only_commands_cannot_be_delegated(self):
        self.ctx.author.guild_permissions.administrator = True
        await self.configure('allow', self.role, 'settings')
        self.assertFalse(self.path.exists())
        self.ctx.command = self.settings
        self.assertTrue(await self.check())
        self.store.update(10, 'settings', 'allow', 50)
        self.ctx.author.guild_permissions.administrator = False
        self.ctx.author.roles = [self.role]
        self.assertFalse(await self.check())

    async def test_validation_and_show_do_not_write(self):
        self.ctx.author.guild_permissions.administrator = True
        await self.configure('show')
        self.assertFalse(self.path.exists())
        for action, role, command in [('allow', None, 'edit'), ('allow', self.role, 'unknown'),
                                      ('allow', self.role, self.manager.name), ('bad', None, 'edit'),
                                      ('reset', self.role, 'edit')]:
            await self.configure(action, role, command)
            self.assertFalse(self.path.exists())
        self.role.guild = SimpleNamespace(id=999)
        await self.configure('allow', self.role)
        self.assertFalse(self.path.exists())
        self.role.guild = self.ctx.guild
        self.role.managed = True
        await self.configure('allow', self.role)
        self.assertFalse(self.path.exists())
        self.role.managed = False
        self.role.is_default = lambda: True
        await self.configure('allow', self.role)
        self.assertFalse(self.path.exists())
        self.ctx.guild = SimpleNamespace(id=999)
        await self.configure('reset')
        self.assertFalse(self.path.exists())

    async def test_corrupt_data_denies_and_failed_save_preserves_policy(self):
        self.path.write_text('{broken', encoding='utf-8')
        with self.assertLogs(level='ERROR'):
            self.assertFalse(await self.check())
        self.ctx.author.guild_permissions.administrator = True
        self.assertTrue(await self.check())
        self.path.write_text('{}', encoding='utf-8')
        self.store.update(10, 'edit', 'allow', 50)
        with patch.object(Path, 'replace', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                await self.configure('remove', self.role)
        self.assertEqual(self.store.roles(10, 'edit'), [50])

    async def test_policy_overrides_public_access_but_not_administrator(self):
        self.store.update(10, 'public', 'allow', 50)
        self.ctx.command = self.public
        self.assertFalse(await self.check())
        self.ctx.author.roles = [self.role]
        self.assertTrue(await self.check())
        self.ctx.author.roles = []
        self.ctx.author.guild_permissions.administrator = True
        self.assertTrue(await self.check())
