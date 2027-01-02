"""Send slash command results to the guild's development channel."""

from datetime import timedelta, timezone
import io
import json
import logging

import discord


JST = timezone(timedelta(hours=9), 'JST')
MAX_MESSAGE_UTF16_BYTES = 4000
LINE_BREAKS = str.maketrans({'\n': r'\n', '\r': r'\r', '\u0085': r'\u0085',
                             '\u2028': r'\u2028', '\u2029': r'\u2029'})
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
        username = escape(ctx.author.name.translate(LINE_BREAKS))
        nickname = escape((getattr(ctx.author, 'nick', None) or 'なし').translate(LINE_BREAKS))
        outcome = '失敗' if getattr(ctx, 'command_failed', False) else '成功'
        argument_json = json.dumps(arguments, ensure_ascii=False, separators=(',', ':'))
        argument_text = escape(argument_json.translate(LINE_BREAKS))
        prefix = f'[{executed_at:%Y-%m-%d %H:%M:%S %Z}] {outcome} | {username}（{nickname}） | {command} | '
        content = prefix + argument_text
        send_options = {'allowed_mentions': discord.AllowedMentions.none(), 'suppress': True}
        if len(content.encode('utf-16-le')) <= MAX_MESSAGE_UTF16_BYTES:
            await channel.send(content, **send_options)
            return

        # Keep one log line per invocation even when the arguments need an attachment.
        with io.BytesIO(argument_json.encode('utf-8')) as stream:
            attachment = discord.File(stream, filename='command-arguments.json')
            try:
                await channel.send(prefix + '（引数は添付ファイル）', file=attachment, **send_options)
            except discord.Forbidden:
                suffix = '…（引数の全文を添付できませんでした）'
                remaining = MAX_MESSAGE_UTF16_BYTES - len((prefix + suffix).encode('utf-16-le'))
                preview = argument_text.encode('utf-16-le')[:remaining].decode('utf-16-le', errors='ignore')
                await channel.send(prefix + preview + suffix, **send_options)
            finally:
                attachment.close()
    except Exception:
        logging.exception('Could not post slash command log: guild=%s command=%s', ctx.guild.id, command)
