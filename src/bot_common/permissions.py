"""Local command role policies; Discord's permission API requires user OAuth."""
import json
import logging
from pathlib import Path

import discord

from .command_log import respond_command_error


class CommandRoleStore:
    def __init__(self, path, *, storage_keys=None):
        self.path = Path(path)
        self.storage_keys = storage_keys or {}

    def load(self):
        if not self.path.exists():
            return {}
        data = json.loads(self.path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or any(
            not isinstance(commands, dict) or any(
                not isinstance(roles, list) or any(type(role) is not int or role <= 0 for role in roles)
                for roles in commands.values()) for commands in data.values()
        ):
            raise ValueError('コマンド権限の保存データが不正です')
        return data

    def roles(self, guild_id, command):
        return self.load().get(str(guild_id), {}).get(self.storage_keys.get(command, command))

    def allows(self, guild_id, command, member, default_permissions):
        permissions = member.guild_permissions
        if permissions.administrator:
            return True
        roles = self.roles(guild_id, command)
        if roles is None:
            return default_permissions is None or permissions.value & default_permissions.value == default_permissions.value
        return bool(set(roles) & {role.id for role in member.roles})

    def update(self, guild_id, command, action, role_id=None):
        data = self.load()
        commands = data.setdefault(str(guild_id), {})
        command = self.storage_keys.get(command, command)
        if action == 'reset':
            commands.pop(command, None)
        else:
            roles = set(commands.get(command, []))
            if action == 'allow':
                roles.add(role_id)
            elif action == 'remove':
                roles.discard(role_id)
            else:
                raise ValueError('操作が不正です')
            commands[command] = sorted(roles)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + '.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(self.path)


def install_command_roles(bot, *, store, name, administrator_only=(), group=None):
    manager = name if group is None else f'{group.qualified_name} {name}'
    # Local checks must receive interactions from roles without Manage Guild.
    defaults = {}
    for command in bot.pending_application_commands:
        if command.name in administrator_only:
            continue
        if isinstance(command, discord.SlashCommandGroup):
            for subcommand in command.walk_commands():
                if isinstance(subcommand, discord.SlashCommand):
                    required = subcommand.default_member_permissions
                    defaults[subcommand.qualified_name] = command.default_member_permissions if required is None else required
                    subcommand.default_member_permissions = None
        else:
            defaults[command.qualified_name] = command.default_member_permissions
        command.default_member_permissions = None

    async def check(ctx):
        if ctx.guild is None:
            await ctx.respond('サーバー内で実行してください', ephemeral=True)
            return False
        if ctx.author.guild_permissions.administrator:
            return True
        command = ctx.command.qualified_name
        if command == manager or command.split(' ', 1)[0] in administrator_only:
            await ctx.respond('このコマンドには管理者権限が必要です', ephemeral=True)
            return False
        if isinstance(ctx.command, discord.SlashCommandGroup):
            return True  # The global check also runs on the selected subcommand.
        try:
            allowed = store.allows(ctx.guild.id, command, ctx.author, defaults.get(command))
        except (OSError, ValueError):
            logging.exception('Could not read command role permissions')
            await ctx.respond('コマンド権限を読み込めません。管理者に連絡してください', ephemeral=True)
            return False
        if not allowed:
            await ctx.respond('このコマンドの利用権限がありません', ephemeral=True)
        return allowed

    bot.add_check(check)

    async def command_choices(ctx):
        return [command for command in defaults if (ctx.value or '').casefold() in command.casefold()][:25]

    async def command_role(
        ctx: discord.ApplicationContext,
        command: discord.Option(str, description='対象コマンド名', autocomplete=command_choices),
        action: discord.Option(str, choices=['show', 'allow', 'remove', 'reset'],
                               description='確認・許可追加・許可削除・既定に戻す') = 'show',
        role: discord.Option(discord.Role, description='追加・削除するロール') = None,
    ):
        # Keep this guard even when invoked outside the normal dispatch path.
        if ctx.guild is None or not ctx.author.guild_permissions.administrator:
            await respond_command_error(ctx, 'サーバー内で管理者が実行してください')
            return
        if ctx.guild.id not in {int(value) for value in bot.command_guild_ids()}:
            await respond_command_error(ctx, 'このサーバーは設定されていません')
            return
        command = command.lstrip('/')
        if command not in defaults:
            await respond_command_error(ctx, '対象コマンドが見つかりません')
            return
        if action not in ('show', 'allow', 'remove', 'reset'):
            await respond_command_error(ctx, '操作が不正です')
            return
        if action in ('allow', 'remove'):
            if role is None or role.guild.id != ctx.guild.id or role.is_default() or role.managed:
                await respond_command_error(ctx, '同じサーバーの通常のロールを指定してください')
                return
        elif role is not None:
            await respond_command_error(ctx, 'ロールは allow・remove のときだけ指定してください')
            return
        try:
            if action != 'show':
                store.update(ctx.guild.id, command, action, role.id if role else None)
            roles = store.roles(ctx.guild.id, command)
        except (OSError, ValueError):
            logging.exception('Could not read or save command role permissions')
            await respond_command_error(ctx, 'コマンド権限の読み込み・保存に失敗しました')
            return
        if roles is None:
            required = defaults[command]
            policy = ('既定の権限: ' + ', '.join(key for key, enabled in required if enabled)
                      if required else '既定: 全員が利用可能')
        else:
            policy = '許可ロール: ' + (', '.join(f'<@&{value}>' for value in roles) or 'なし（管理者のみ）')
        text = f'/{command}\n{policy}\n管理者は常に利用できます。'
        for offset in range(0, len(text), 1900):
            await ctx.respond(text[offset:offset + 1900], ephemeral=True,
                              allowed_mentions=discord.AllowedMentions.none())

    description = 'コマンドの許可ロールを確認・追加・削除・初期化（管理者専用）'
    if group is None:
        bot.slash_command(name=name, description=description, guild_only=True,
                          default_member_permissions=discord.Permissions(administrator=True))(command_role)
    else:
        group.command(name=name, description=description)(command_role)
    return store
