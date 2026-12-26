"""Keep the participation emoji available when nobody has reacted."""
import logging

import discord


async def sync_recruitment_reaction(message, emoji, bot_user, *, refresh=True):
    if emoji is None:
        return
    try:
        if refresh:
            # Raw events can reference a message that is no longer in the gateway cache.
            message = await message.channel.fetch_message(message.id)
        reaction = next((reaction for reaction in message.reactions if reaction.emoji == emoji), None)
        if reaction is None:
            await message.add_reaction(emoji)
        elif reaction.me and reaction.count > 1:
            await message.remove_reaction(emoji, bot_user)
    except discord.NotFound:
        pass
    except discord.HTTPException:
        logging.warning('Could not update participation reaction on message %s', message.id, exc_info=True)
