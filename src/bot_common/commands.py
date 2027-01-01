"""Explicit command synchronization for configured Discord servers."""
import asyncio
import logging

import discord

from .command_log import post_command_log, slash_command_details


class CommandSyncBot(discord.Bot):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, auto_sync_commands=False, **kwargs)
        self.command_guild_ids = lambda: []
        self.command_log_channel = lambda guild: None
        self._command_sync_task = None
        self._commands_synced = False

    async def invoke_application_command(self, ctx):
        if ctx.guild is not None and isinstance(ctx.command, (discord.SlashCommand, discord.SlashCommandGroup)):
            ctx._command_log_details = slash_command_details(ctx.interaction.data)
        try:
            await super().invoke_application_command(ctx)
        except (Exception, asyncio.CancelledError):
            ctx.command_failed = True
            raise
        finally:
            await post_command_log(ctx)

    async def on_connect(self):
        if self._command_sync_task is None or self._command_sync_task.done():
            self._command_sync_task = asyncio.create_task(self._sync_commands_with_retry())

    async def _sync_commands_with_retry(self):
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                guild_ids = sorted({int(value) for value in self.command_guild_ids()
                                    if self.get_guild(int(value)) is not None})
                if not guild_ids:
                    raise ValueError('Bot has not joined any configured command server')
                # Register the full definition once per process, including option
                # changes omitted by Pycord's diff. This also removes old globals.
                await self.sync_commands(force=not self._commands_synced, guild_ids=guild_ids)
            except Exception:
                logging.exception('Slash command sync failed; retrying in 30 seconds')
                await asyncio.sleep(30)
            else:
                self._commands_synced = True
                logging.info('Slash commands synced: bot=%s guilds=%s commands=%s',
                             self.user, guild_ids,
                             ', '.join(command.name for command in self.pending_application_commands))
                return

    async def close(self):
        task = self._command_sync_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await super().close()
