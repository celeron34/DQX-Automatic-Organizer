"""Route Discord reactions to their owning event, never a global party list."""
import logging
import discord
from types import SimpleNamespace
from party_bot.parties.models import LightParty
from party_bot.services.defense_schedule import now_jst
from party_bot.support_utils import recruitMessageReplace
from .views import DummyApproveView
from bot_common.messages import message_box


def search_party(message, parties):
    target_id = getattr(message, 'id', None)
    if target_id is None:
        return None
    for party in parties or []:
        if not isinstance(party, LightParty):
            continue
        if any(getattr(item, 'id', None) == target_id for item in
               (party.message, party.thread, party.threadControlMessage)):
            return party
    return None


def find_event(guild, message):
    for event in guild.events:
        if event.completed:
            continue
        if event.recruiting_message == message:
            return event
        for party in event.parties or []:
            if message in (party.message, getattr(party, 'threadControlMessage', None)):
                return event
    return None


async def handle_raw_reaction(app, payload, *, remove=False):
    received_at = now_jst()
    state = app.states.get(payload.guild_id)
    if state is None or payload.user_id == app.client.user.id or payload.emoji != state.RECRUITING_EMOJI:
        return
    message = next((message for event in state.events if not event.completed
                    for message in [event.recruiting_message,
                                    *(party.message for party in event.parties or []),
                                    *(getattr(party, 'threadControlMessage', None) for party in event.parties or [])]
                    if message is not None and message.id == payload.message_id
                    and message.channel.id == payload.channel_id), None)
    if message is None:
        return
    user = getattr(payload, 'member', None) or state.GUILD.get_member(payload.user_id)
    if user is None:
        try:
            user = await state.GUILD.fetch_member(payload.user_id)
        except discord.NotFound:
            return
    # Stored Message objects need not share the gateway cache's reaction state.
    # Removing our own reaction is idempotent; never infer it from stale .me.
    reaction = SimpleNamespace(message=message, emoji=payload.emoji, me=not remove)
    await handle_reaction(app, reaction, user, remove=remove, received_at=received_at)


async def handle_reaction(app, reaction, user, *, remove=False, received_at=None):
    received_at = received_at or now_jst()
    if user == app.client.user or not getattr(reaction.message, 'guild', None):
        return
    guild = app.states.get(reaction.message.guild.id)
    if guild is None or reaction.emoji != guild.RECRUITING_EMOJI:
        return
    event = find_event(guild, reaction.message)
    if event is None or not hasattr(user, 'roles'):
        return

    async def remove_bot_reaction():
        if getattr(reaction, 'me', False):
            try:
                await reaction.message.remove_reaction(reaction.emoji, app.client.user)
            except discord.HTTPException:
                logging.warning('Could not remove bot participation reaction', exc_info=True)

    async with event.mutation():
        if event.completed or event.failed_phase is not None or received_at >= event.ends_at:
            return
        if event.parties is not None:
            if remove:
                party = search_party(reaction.message, event.parties)
                if party:
                    for message, member in list(party.joins.items()):
                        if user == member:
                            del party.joins[message]
                            await message.edit(**message_box(f'{user.display_name} が参加取り下げ', event=event), view=DummyApproveView())
                return
            if guild.MEMBER_ROLE not in user.roles or not (set(user.roles) & event.roles(guild).keys()):
                await reaction.message.remove_reaction(reaction.emoji, user)
                return
            if any(p.isMember(user) for p in event.parties if not isinstance(p, LightParty)):
                await reaction.message.remove_reaction(reaction.emoji, user)
                return
            if reaction.message == event.recruiting_message:
                if not any(p.isMember(user) for p in event.parties):
                    accepted = await app.factories[guild.GUILD.id].auto_join(user, event)
                    if accepted is not False:
                        await remove_bot_reaction()
            else:
                party = search_party(reaction.message, event.parties)
                if party:
                    if await party.joinRequest(user):
                        await remove_bot_reaction()
            return
        now = received_at
        if not event.recruit_at <= now < event.formation_at:
            return
        if remove:
            if user not in event.recruiting_members:
                return
            event.recruiting_members.remove(user)
        else:
            if guild.MEMBER_ROLE not in user.roles or not (set(user.roles) & event.roles(guild).keys()):
                await reaction.message.remove_reaction(reaction.emoji, user)
                return
            if user in event.recruiting_members:
                return
            event.recruiting_members.append(user)
            await remove_bot_reaction()
        text = event.recruitment_template
        await reaction.message.edit(**message_box(recruitMessageReplace(text, event.starts_at, len(event.recruiting_members)), event=event))
        marker = ':red_square:' if remove else ':green_square:'
        log = received_at.strftime('[%y-%m-%d %H:%M:%S.%f]') + f' {marker} {user.display_name} '
        if not remove and guild.LIGHT_PARTY_ROLE in user.roles:
            log += str(guild.LIGHTPARTY_EMOJI)
        roles = event.roles(guild)
        log += ''.join(str(roles[role].emoji) for role in user.roles if role in roles)
        await guild.RECRUIT_LOG_CH.send(log)
