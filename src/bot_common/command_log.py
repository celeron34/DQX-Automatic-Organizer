"""Send slash command results to the guild's development channel."""

from datetime import timedelta, timezone
import json
import logging

import discord


JST = timezone(timedelta(hours=9), 'JST')
SUBCOMMAND_TYPES = (discord.SlashCommandOptionType.sub_command.value,
                    discord.SlashCommandOptionType.sub_command_group.value)


def slash_command_details(data):
    # Pycord replaces interaction.data with the selected option for grouped commands.
    names = [data['name']]
    options = data.get('options', [])
    while options and options[0]['type'] in SUBCOMMAND_TYPES:
        subcommand = options[0]
        names.append(subcommand['name'])
        options = subcommand.get('options', [])
    return '/' + ' '.join(names), {option['name']: option['value'] for option in options}


async def respond_command_error(ctx, message, *, ephemeral=True, **kwargs):
    ctx.command_failed = True
    await ctx.respond(str(message), ephemeral=ephemeral, **kwargs)


async def post_command_log(ctx):
    details = getattr(ctx, '_command_log_details', None)
    if details is None:
        return
    # Stop/restart commands can post before closing the Discord connection.
    ctx._command_log_details = None
    command, arguments = details
    try:
        channel = ctx.bot.command_log_channel(ctx.guild)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != ctx.guild.id:
            return
        executed_at = discord.utils.snowflake_time(ctx.interaction.id).astimezone(JST)
        escape = discord.utils.escape_markdown
        nickname = getattr(ctx.author, 'nick', None)
        outcome = '失敗' if getattr(ctx, 'command_failed', False) else '成功'
        argument_text = escape(json.dumps(arguments, ensure_ascii=False)) if arguments else 'なし'
        content = (
            f'**コマンドログ｜{outcome}**\n'
            f'実行時刻：{executed_at:%Y-%m-%d %H:%M:%S %Z}\n'
            f'ユーザー名：{escape(ctx.author.name)}\n'
            f'ニックネーム：{escape(nickname) if nickname is not None else "なし"}\n'
            f'コマンド：{command}\n'
            f'引数：{argument_text}'
        )
        # Keep the full argument values within Discord's message length limit.
        if len(content.encode('utf-16-le')) <= 4000:
            chunks = [content]
        else:
            chunks = [content[offset:offset + 1000] for offset in range(0, len(content), 1000)]
        for chunk in chunks:
            await channel.send(chunk, allowed_mentions=discord.AllowedMentions.none(), suppress=True)
    except Exception:
        logging.exception('Could not post slash command log: guild=%s command=%s', ctx.guild.id, command)
