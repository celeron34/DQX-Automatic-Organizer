"""Administrator commands for the independent role management bot."""

import discord
from bot_common.command_log import respond_command_error


def register_commands(bot, application):
    @bot.slash_command(
        name='role-restart', description='ロールBotを再起動します',
        default_member_permissions=discord.Permissions(manage_guild=True),
        guild_only=True,
    )
    async def role_restart(ctx: discord.ApplicationContext):
        if ctx.guild is None:
            await respond_command_error(ctx, 'サーバー内で実行してください')
            return
        # Discord enforces default permissions and server role/user overrides.
        if ctx.guild.id not in application.guild_configs:
            await respond_command_error(ctx, 'このサーバーは設定されていません')
            return
        await application.restart(ctx)

    @bot.slash_command(
        name='role-settings', description='ロール設定メッセージを作成・更新します',
        default_member_permissions=discord.Permissions(manage_roles=True),
        guild_only=True,
    )
    async def role_settings(ctx: discord.ApplicationContext):
        if ctx.guild is None:
            await respond_command_error(ctx, 'サーバー内で実行してください')
            return
        if ctx.guild.id not in application.guild_configs:
            await respond_command_error(ctx, 'このサーバーは設定されていません')
            return
        await ctx.defer(ephemeral=True)
        message = await application.publish_settings(ctx.guild.id)
        await ctx.followup.send(f'ロール設定を更新しました: {message.jump_url}', ephemeral=True)
