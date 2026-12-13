"""Embed payloads shared by initial sends and subsequent edits."""
import re

import discord


DEFAULT_COLOR = 0x5865F2


def message_box(text, *, event=None, color=None, notify=False):
    """Keep message text intact; leave notification mentions outside the embed.

    Explicitly clear content on edits so legacy plain-text posts also migrate.
    Callers retain control of allowed_mentions and attached files/views.
    """
    text = str(text)
    color = color if color is not None else event.color if event is not None else DEFAULT_COLOR
    # Discord allows 4096 characters per description and 6000 across embeds.
    if len(text) > 6000:
        raise ValueError('埋め込みメッセージは6000文字以内にしてください')
    chunks = [text[i:i + 4096] for i in range(0, len(text), 4096)]
    mentions = re.findall(r'<@!?\d+>|<@&\d+>|@everyone\b|@here\b', text) if notify else []
    return {
        'content': ' '.join(dict.fromkeys(mentions)) or None,
        'embeds': [discord.Embed(description=chunk, color=color) for chunk in chunks],
    }
