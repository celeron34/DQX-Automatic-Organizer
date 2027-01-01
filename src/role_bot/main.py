"""Independent role bot. Importing this module does not construct or run a bot."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from pathlib import Path
import subprocess
import sys

import discord
from bot_common.command_log import post_command_log, respond_command_error
from bot_common.commands import CommandSyncBot
from bot_common.permissions import CommandRoleStore, install_command_roles
from bot_common.messages import message_box

from .commands import register_commands
from .views import RoleManageView

SETTINGS_CONTENT = '## 追加・削除したいロールをタップ\n-# role-bot:settings'
SETTINGS_MARKER = '-# role-bot:settings'


def settings_payload():
    return {**message_box('追加・削除したいロールをタップ'), 'content': SETTINGS_MARKER}


class RoleBotApplication:
    def __init__(self, bot, guild_configs, *, cli_args=()):
        self.bot = bot
        self.guild_configs = {int(config['guildID']): config for config in guild_configs}
        self.messages = {}
        self.views = {}
        self._locks = {guild_id: asyncio.Lock() for guild_id in self.guild_configs}
        self._ready = set()
        self.cli_args = list(cli_args)
        self._restarting = False

    async def restart(self, ctx):
        if self._restarting:
            await respond_command_error(ctx, 'ロールBotは再起動中です')
            return
        self._restarting = True
        try:
            await ctx.respond('ロールBotを再起動します', ephemeral=True)
            subprocess.Popen([sys.executable, '-m', 'role_bot', *self.cli_args])
        except Exception:
            self._restarting = False
            raise
        await post_command_log(ctx)
        await self.bot.close()

    def development_channel(self, guild):
        config = self.guild_configs.get(guild.id, {})
        channel_id = config.get('channels', {}).get('develop')
        return guild.get_channel(int(channel_id)) if channel_id else None

    def make_view(self, guild_id):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            raise ValueError(f'Role bot has not joined configured guild {guild_id}')
        roles = {}
        for setting in self.guild_configs[guild_id]['settingRoles']:
            role = guild.get_role(int(setting['role']))
            if role is None:
                raise ValueError(f"Configured role {setting['role']} is unavailable")
            roles[setting['name']] = {
                'role': role, 'emoji': self.bot.get_emoji(int(setting['emoji'])),
            }
        return RoleManageView(roles)

    async def publish_settings(self, guild_id):
        """Update only this bot's settings message; never purge a channel."""
        async with self._locks[guild_id]:
            config = self.guild_configs[guild_id]
            channel = self.bot.get_channel(int(config['channels']['command']))
            if channel is None or channel.guild.id != guild_id:
                raise ValueError(f'Role settings channel is unavailable in guild {guild_id}')
            view = self.make_view(guild_id)
            message = self.messages.get(guild_id)
            if message is None:
                # Restore ownership after a process restart without touching other bots.
                async for candidate in channel.history(limit=100):
                    if candidate.author.id == self.bot.user.id and candidate.content in (SETTINGS_CONTENT, SETTINGS_MARKER):
                        message = candidate
                        break
            if message is not None:
                try:
                    await message.edit(**settings_payload(), view=view)
                except discord.NotFound:
                    message = None
            if message is None:
                message = await channel.send(**settings_payload(), view=view)
            old_view = self.views.get(guild_id)
            if old_view is not None:
                old_view.stop()
            self.messages[guild_id] = message
            self.views[guild_id] = view
            self.bot.add_view(view, message_id=message.id)
            return message

    async def on_ready(self):
        for guild_id in self.guild_configs:
            if guild_id in self._ready:
                continue
            try:
                await self.publish_settings(guild_id)
            except Exception:
                logging.exception('Could not publish role settings for guild %s', guild_id)
            else:
                self._ready.add(guild_id)

    async def on_raw_message_delete(self, payload):
        message = self.messages.get(payload.guild_id)
        if message is None or message.id != payload.message_id:
            return
        self.messages.pop(payload.guild_id, None)
        await self.publish_settings(payload.guild_id)


def create_bot(config_path='IDs.json', *, guild_configs=None, cli_args=()):
    """Construct a role bot explicitly; token loading belongs to the entry point."""
    if guild_configs is None:
        with Path(config_path).open(encoding='utf-8') as stream:
            guild_configs = json.load(stream)
    intents = discord.Intents.default()
    intents.members = True
    bot = CommandSyncBot(intents=intents)
    application = RoleBotApplication(bot, guild_configs, cli_args=cli_args)
    bot.application = application
    bot.command_guild_ids = lambda: list(application.guild_configs)
    bot.command_log_channel = application.development_channel
    bot.add_listener(application.on_ready, 'on_ready')
    bot.add_listener(application.on_raw_message_delete, 'on_raw_message_delete')
    register_commands(bot, application)
    install_command_roles(bot, store=CommandRoleStore(Path(config_path).parent / 'role_command_roles.json'),
                          name='role-command-role')
    return bot


def main(argv=None):
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description='DQX ロール管理Bot')
    parser.add_argument('--config', default='IDs.json')
    parser.add_argument('--token-file', default='role_token.json')
    args = parser.parse_args(argv)
    with Path(args.token_file).open(encoding='utf-8') as stream:
        token = json.load(stream)['token']
    create_bot(args.config, cli_args=list(sys.argv[1:] if argv is None else argv)).run(token)
