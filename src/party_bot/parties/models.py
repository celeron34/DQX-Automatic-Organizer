from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import discord

from bot_common.messages import message_box


@dataclass(frozen=True)
class PartyContext:
    """Access to the guild and the event that owns this party."""

    get_guild: Callable[[], Any]
    get_event: Callable[[], Any]
    approve_view: Callable[..., Any]
    dummy_approve_view: Callable[[], Any]

    @property
    def guild(self):
        return self.get_guild()

    @property
    def event(self):
        return self.get_event()

    @property
    def roles(self):
        return self.event.roles(self.guild)

    @property
    def recruitment_emoji(self):
        return self.event.recruitment_emoji(self.guild)


@dataclass
class RoleInfo:
    emoji: discord.Emoji
    name: str
    count: int

    @property
    def label(self) -> str:
        return str(self.emoji or self.name)


class PartyMember:
    def __init__(self, user, roles):
        self.user = user
        self.roles = set(roles)


class Participant(PartyMember):
    def __init__(self, user, roles):
        super().__init__(user, roles)
        self.mention = user.mention
        self.id = user.id
        self.display_name = user.display_name


class Guest(PartyMember):
    def __init__(self):
        super().__init__(None, set())
        self.user = self
        self.mention = 'ゲスト'
        self.id = -1
        self.display_name = 'ゲスト'


class Party:
    def __init__(self, number, *, context: PartyContext):
        self.context = context
        self.number = number
        self.message = None
        self.joins = {}
        self.thread = None


class LightParty(Party):
    def __init__(self, number, players=None, free=False, *, context):
        super().__init__(number, context=context)
        self.limit = context.event.definition.light_party_limit
        if type(self.limit) is not int or not 1 <= self.limit <= 99:
            raise ValueError('Light party capacity must be an integer between 1 and 99')
        self.members = list(players or [])
        if len(self.members) > self.limit:
            raise ValueError(f'A light party supports at most {self.limit} members')
        self.threadControlMessage = None
        self.alliance = None
        self.free = free

    async def addAllianceParty(self, party):
        if (party is self or party not in (self.context.event.parties or [])
                or self.membersNum() != self.limit or party.membersNum() != party.limit
                or self.alliance is not None or party.alliance is not None):
            return False
        self.alliance = party
        party.alliance = self
        await self.sendAllianceInfo()
        await party.sendAllianceInfo()
        for allied in (self, party):
            if allied.message:
                await allied.message.edit(**message_box(allied.getPartyMessage(self.context.roles), event=self.context.event))
        return True

    async def leaveAllianceParty(self):
        partner = self.alliance
        if partner is None:
            return
        self.alliance = None
        partner.alliance = None
        for party, previous in ((self, partner), (partner, self)):
            if party.thread:
                await party.thread.send(**message_box(f'@everyone\n## パーティ:{previous.number} の同盟を解除', event=self.context.event, notify=True))
            if party.message:
                await party.message.edit(**message_box(party.getPartyMessage(self.context.roles), event=self.context.event))
        # Only consider parties owned by this event.
        await partner.allianceCheck(self.context.event.parties or [])

    async def sendAllianceInfo(self):
        if self.alliance is None or self.thread is None:
            return
        partner = self.alliance
        link = partner.message.jump_url if partner.message else ''
        msg = f'@everyone\n## [パーティ:{partner.number}]({link}) と同盟'
        msg += ''.join(f'\n- {member.display_name}' for member in partner.members)
        await self.thread.send(**message_box(msg, event=self.context.event, notify=True))

    async def allianceCheck(self, parties):
        if self.membersNum() == self.limit and self.alliance is None:
            for party in parties:
                if (isinstance(party, LightParty) and party is not self
                        and party.membersNum() == party.limit and party.alliance is None):
                    if await self.addAllianceParty(party):
                        break

    def membersNum(self):
        return len(self.members)

    def getPartyMessage(self, guildRolesEmoji):
        msg = '## 途中抜けOK\n' if self.free else ''
        msg += f'\\| 【パーティ:{self.number}】'
        if self.alliance and self.alliance.message:
            msg += f'同盟 -> [パーティ{self.alliance.number}]({self.alliance.message.jump_url})'
        for player in self.members:
            msg += f'\n\\| {player.mention}'
            msg += ''.join(str(guildRolesEmoji[role].emoji or guildRolesEmoji[role].name) for role in player.roles if role in guildRolesEmoji)
        return msg

    async def joinRequest(self, member):
        if self.membersNum() >= self.limit or self.isMember(member):
            if self.message:
                await self.message.remove_reaction(self.context.recruitment_emoji, member)
            return False
        if member in self.joins.values():
            return False
        if self.isEmpty():
            roles = set(member.roles) & set(self.context.roles)
            return await self.joinMember(Participant(member, roles))
        request = await self.thread.send(
            **message_box(f'@everyone {member.display_name} から加入申請', event=self.context.event, notify=True),
            view=self.context.approve_view(duration=600),
        )
        self.joins[request] = member
        return True

    async def removeJoinRequest(self, target=None):
        target = self if target is None else target
        parties = [target] if isinstance(target, LightParty) else self.context.event.parties or []
        for party in parties:
            if not isinstance(party, LightParty):
                continue
            for message, member in list(party.joins.items()):
                if isinstance(target, LightParty) or member == target:
                    del party.joins[message]
                    if party.message:
                        await party.message.remove_reaction(self.context.recruitment_emoji, member)
                    await message.edit(
                        **message_box(f'{member.display_name} の参加申請を終了しました', event=self.context.event),
                        view=self.context.dummy_approve_view(),
                    )
        return True

    def addMember(self, participant):
        if self.membersNum() >= self.limit:
            return False
        if not isinstance(participant, Guest) and self.isMember(participant.user):
            return False
        self.members.append(participant)
        return True

    async def joinMember(self, participant):
        # Capacity and membership are updated before the first await.
        if not self.addMember(participant):
            return False
        if self.thread is not None:
            if isinstance(participant, Participant):
                await self.thread.add_user(participant.user)
            await self.thread.send(**message_box(f'{participant.display_name} が加入\n{self.getPartyMessage(self.context.roles)}', event=self.context.event, notify=True))
        await self.allianceCheck(self.context.event.parties or [])
        if self.membersNum() == self.limit:
            await self.removeJoinRequest(self)
            if self.message:
                await self.message.clear_reaction(self.context.recruitment_emoji)
        if self.message:
            await self.message.edit(**message_box(self.getPartyMessage(self.context.roles), event=self.context.event))
        return True

    async def removeMember(self, member):
        user = member.user if isinstance(member, PartyMember) else member
        participant = next((p for p in self.members if p.user == user), None)
        if participant is None:
            return False
        was_full = self.membersNum() == self.limit
        self.members.remove(participant)
        if self.isEmpty():
            await self.delete()
            return True
        if self.thread:
            await self.thread.send(**message_box(f'{participant.display_name} が離脱\n{self.getPartyMessage(self.context.roles)}', event=self.context.event, notify=True))
        if self.alliance and self.membersNum() < self.limit:
            await self.leaveAllianceParty()
        if self.message:
            await self.message.edit(**message_box(self.getPartyMessage(self.context.roles), event=self.context.event))
            if was_full:
                await self.message.add_reaction(self.context.recruitment_emoji)
        return True

    async def delete(self):
        parties = self.context.event.parties
        if parties is not None and self in parties:
            parties.remove(self)
        await self.leaveAllianceParty()
        await self.removeJoinRequest()
        for target in (self.thread, self.message):
            if target is not None:
                try:
                    await target.delete()
                except discord.NotFound:
                    pass

    async def removeGuest(self):
        guest = next((p for p in reversed(self.members) if isinstance(p, Guest)), None)
        if guest is not None:
            return await self.removeMember(guest)
        return False

    def isMember(self, user):
        return any(p.user == user for p in self.members)

    def isEmpty(self):
        return not any(isinstance(p, Participant) for p in self.members)


class SpeedParty(Party):
    def __init__(self, number, rolesNum, *, context):
        super().__init__(number, context=context)
        if any(count < 0 for count in rolesNum.values()):
            raise ValueError('Role counts must be non-negative')
        self.members = {role: [None] * count for role, count in rolesNum.items()}

    def getPartyMessage(self, guildRolesEmoji):
        emoji = self.context.guild.FULLPARTY_EMOJI or ''
        vacant_slot = '空き' if self.context.event.completed else '募集中'
        msg = f'\\| {emoji} フルパーティ:{self.number}'
        for index, (role, members) in enumerate(self.members.items()):
            if index == 4:
                msg += '\n-# = = = = = = = = = = = = = ='
            for member in members:
                role_emoji = str(guildRolesEmoji[role].emoji or guildRolesEmoji[role].name) if role in guildRolesEmoji else ''
                msg += f'\n{role_emoji} \\| {member.mention if member else vacant_slot}'
                if member:
                    msg += ''.join(str(guildRolesEmoji[r].emoji or guildRolesEmoji[r].name) for r in member.roles if r in guildRolesEmoji)
        return msg

    def noneCount(self):
        return sum(m is None for members in self.members.values() for m in members)

    def addMember(self, member, role):
        if self.isMember(member.user):
            return False
        for index, slot in enumerate(self.members.get(role, [])):
            if slot is None:
                self.members[role][index] = member
                return True
        return False

    def removeMember(self, role, member):
        for index, slot in enumerate(self.members.get(role, [])):
            if slot == member:
                self.members[role][index] = None
                return True
        return False

    def isMember(self, user):
        return any(m is not None and m.user == user for members in self.members.values() for m in members)

    def membersNum(self):
        return sum(m is not None for members in self.members.values() for m in members)
