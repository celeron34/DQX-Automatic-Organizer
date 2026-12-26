"""Convert the generic formation results to Discord party models."""
from .formation import speedFormation, randomFormation
from .models import Participant, LightParty, SpeedParty
from ..support_utils import party_thread_name
from bot_common.messages import message_box


class PartyFactory:
    def __init__(self, guild, party_context, view_context):
        self.guild = guild
        self.party_context = party_context
        self.view_context = view_context

    def speed(self, participants, event):
        roles = {p: set(p.roles) for p in participants}
        formation = {role: info.count for role, info in event.roles(self.guild).items()}
        formed = speedFormation(roles, formation)
        assigned = {p for party in formed for members in party.values() for p in members}
        participants[:] = [p for p in participants if p not in assigned]
        result = []
        for number, members_by_role in enumerate(formed, 1):
            party = SpeedParty(number, formation, context=self.party_context(event))
            for role, members in members_by_role.items():
                for member in members:
                    party.addMember(member, role)
            result.append(party)
        return result

    def light(self, participants, offset, event):
        groups = randomFormation({p: set(p.roles) for p in participants}, event.definition.light_party_limit)
        return [LightParty(offset + index, list(members), context=self.party_context(event))
                for index, members in enumerate(groups, 1)]

    async def create(self, user, free=False, event=None):
        from party_bot.ui.views import PartyView
        from party_bot.services.defense_schedule import now_jst

        if event is None or event.parties is None or event.completed:
            raise ValueError("編成済みの進行中イベントを指定してください")
        number = max((p.number for p in event.parties), default=0) + 1
        member = Participant(user, set(user.roles) & event.roles(self.guild).keys())
        party = LightParty(number, [member], free=free, context=self.party_context(event))
        party.message = await event.channel(self.guild).send(**message_box(party.getPartyMessage(event.roles(self.guild)), event=event, notify=True))
        party.thread = await party.message.create_thread(name=party_thread_name(event.title, 'Party', number), auto_archive_duration=60)
        party.threadControlMessage = await party.thread.send(view=PartyView(
            context=self.view_context(event),
            duration=max(1, (event.ends_at - now_jst()).total_seconds())))
        if party.membersNum() < party.limit:
            await party.message.add_reaction(event.recruitment_emoji(self.guild))
        event.parties.append(party)
        return party

    async def auto_join(self, user, event):
        parties = [p for p in event.parties if isinstance(p, LightParty)
                   and p.membersNum() + len(p.joins) < p.limit]
        if not parties:
            return await self.create(user, event=event)
        party = min(parties, key=lambda p: p.membersNum() + len(p.joins))
        return await party.joinRequest(user)
