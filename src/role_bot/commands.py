"""Administrator commands for the independent role management bot."""

import discord


def register_commands(bot, application):
    @bot.slash_command(
        name='role-restart', description='ロールBotを再起動します',
        default_member_permissions=discord.Permissions(manage_guild=True),
        guild_only=True,
    )
    async def role_restart(ctx: discord.ApplicationContext):
        if ctx.guild is None:
            await ctx.respond('サーバー内で実行してください', ephemeral=True)
            return
        permissions = ctx.author.guild_permissions
        if not (permissions.administrator or permissions.manage_guild):
            await ctx.respond('サーバー管理権限が必要です', ephemeral=True)
            return
        if ctx.guild.id not in application.guild_configs:
            await ctx.respond('このサーバーは設定されていません', ephemeral=True)
            return
        await application.restart(ctx)

    @bot.slash_command(
        name='role-settings', description='ロール設定メッセージを作成・更新します',
        default_member_permissions=discord.Permissions(manage_roles=True),
        guild_only=True,
    )
    async def role_settings(ctx: discord.ApplicationContext):
        if ctx.guild is None:
            await ctx.respond('サーバー内で実行してください', ephemeral=True)
            return
        permissions = ctx.author.guild_permissions
        if not (permissions.administrator or permissions.manage_roles):
            await ctx.respond('ロール管理権限が必要です', ephemeral=True)
            return
        if ctx.guild.id not in application.guild_configs:
            await ctx.respond('このサーバーは設定されていません', ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        message = await application.publish_settings(ctx.guild.id)
        await ctx.followup.send(f'ロール設定を更新しました: {message.jump_url}', ephemeral=True)
