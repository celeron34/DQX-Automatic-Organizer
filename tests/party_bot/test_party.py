import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from party_bot.events.definition import EventDefinition, EventInstance
from party_bot.parties.models import (
    Guest, LightParty, Participant, PartyContext, RoleInfo, SpeedParty,
)


def member(number):
    return SimpleNamespace(id=number, mention=f'<@{number}>', display_name=f'user{number}', roles=[])


def fixture():
    event = EventInstance(EventDefinition(title='test', starts_at=datetime(2026, 11, 3, 12)))
    event.parties = []
    guild = SimpleNamespace(ROLES={}, RECRUITING_EMOJI='✅', FULLPARTY_EMOJI='⚔️',
                            PARTY_CH=SimpleNamespace(send=AsyncMock()))
    context = PartyContext(lambda: guild, lambda: event, Mock(), Mock(return_value=object()))
    return event, guild, context


def attach_messages(party, number=100):
    party.message = Mock(id=number, jump_url=f'https://example.test/{number}')
    party.message.edit = AsyncMock()
    party.message.remove_reaction = AsyncMock()
    party.message.clear_reaction = AsyncMock()
    party.message.add_reaction = AsyncMock()
    party.message.delete = AsyncMock()
    party.thread = SimpleNamespace(id=number, send=AsyncMock(), add_user=AsyncMock(), delete=AsyncMock())
    return party


class PartyModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_capacity_applies_to_guests_requests_and_alliances(self):
        for limit in (2, 6):
            with self.subTest(limit=limit):
                event, _, context = fixture()
                event.definition.light_party_limit = limit
                first = attach_messages(LightParty(1, [Guest()] * (limit - 1), context=context), 101)
                second = attach_messages(LightParty(2, [Guest()] * limit, context=context), 102)
                event.parties = [first, second]
                self.assertTrue(await first.joinMember(Guest()))
                self.assertIs(first.alliance, second)
                self.assertFalse(await first.joinMember(Guest()))
                self.assertFalse(await first.joinRequest(member(100)))
                self.assertEqual(first.membersNum(), limit)
                with self.assertRaises(ValueError):
                    LightParty(3, [Guest()] * (limit + 1), context=context)

    async def test_party_state_is_event_specific_and_defaults_do_not_share_members(self):
        first, _, context = fixture()
        second, _, other_context = fixture()
        a = LightParty(1, context=context)
        b = LightParty(1, context=other_context)
        self.assertTrue(await a.joinMember(Participant(member(1), set())))
        self.assertEqual(b.membersNum(), 0)
        self.assertIs(a.context.event, first)
        self.assertIs(b.context.event, second)

    async def test_light_party_rejects_fifth_member_including_guests(self):
        event, _, context = fixture()
        party = LightParty(1, [Participant(member(1), set())], context=context)
        event.parties = [party]
        for _ in range(3):
            self.assertTrue(await party.joinMember(Guest()))
        self.assertFalse(await party.joinMember(Guest()))
        self.assertEqual(party.membersNum(), 4)

    async def test_join_rejects_duplicate_participant(self):
        event, _, context = fixture()
        user = member(1)
        party = LightParty(1, [Participant(user, set())], context=context)
        event.parties = [party]
        self.assertFalse(await party.joinMember(Participant(user, set())))
        self.assertEqual(party.membersNum(), 1)

    async def test_full_party_expires_every_pending_request(self):
        event, guild, context = fixture()
        party = attach_messages(LightParty(1, [Guest(), Guest(), Guest()], context=context))
        event.parties = [party]
        requests = [Mock(edit=AsyncMock()), Mock(edit=AsyncMock())]
        applicants = [member(10), member(11)]
        party.joins = dict(zip(requests, applicants))
        await party.joinMember(Guest())
        self.assertEqual(party.joins, {})
        for request in requests:
            request.edit.assert_awaited_once()
            self.assertIn('view', request.edit.await_args.kwargs)
        self.assertEqual(party.message.remove_reaction.await_count, 2)
        party.message.clear_reaction.assert_awaited_once_with(guild.RECRUITING_EMOJI)

    async def test_removing_requests_does_not_touch_another_event(self):
        event, _, context = fixture()
        other, _, other_context = fixture()
        target = member(9)
        party = attach_messages(LightParty(1, context=context))
        foreign = attach_messages(LightParty(1, context=other_context))
        event.parties = [party]
        other.parties = [foreign]
        request = Mock(edit=AsyncMock())
        foreign_request = Mock(edit=AsyncMock())
        party.joins[request] = target
        foreign.joins[foreign_request] = target
        await party.removeJoinRequest(target)
        self.assertFalse(party.joins)
        self.assertEqual(foreign.joins, {foreign_request: target})
        foreign_request.edit.assert_not_awaited()

    async def test_repeated_join_request_only_creates_one_notification(self):
        event, _, context = fixture()
        party = attach_messages(LightParty(1, [Participant(member(1), set())], context=context))
        event.parties = [party]
        applicant = member(2)
        self.assertTrue(await party.joinRequest(applicant))
        self.assertFalse(await party.joinRequest(applicant))
        party.thread.send.assert_awaited_once()

    async def test_leaving_alliance_clears_both_sides_before_searching(self):
        event, _, context = fixture()
        first = attach_messages(LightParty(1, [Guest()] * 4, context=context), 101)
        second = attach_messages(LightParty(2, [Guest()] * 4, context=context), 102)
        third = attach_messages(LightParty(3, [Guest()] * 4, context=context), 103)
        event.parties = [first, second, third]
        await first.addAllianceParty(second)
        first.members.pop()
        await first.leaveAllianceParty()
        self.assertIsNone(first.alliance)
        self.assertIs(second.alliance, third)
        self.assertIs(third.alliance, second)

    async def test_member_removal_uses_stored_message_without_cached_thread_start(self):
        event, _, context = fixture()
        user = member(1)
        party = attach_messages(LightParty(1, [Participant(user, set())], context=context))
        event.parties = [party]
        self.assertTrue(await party.removeMember(user))
        party.message.delete.assert_awaited_once()
        party.thread.delete.assert_awaited_once()
        self.assertNotIn(party, event.parties)
        self.assertEqual(party.membersNum(), 0)

    async def test_guest_only_party_is_deleted_and_requests_and_alliance_are_closed(self):
        event, _, context = fixture()
        owner = member(1)
        party = attach_messages(LightParty(1, [Participant(owner, set()), Guest(), Guest(), Guest()], context=context), 101)
        partner = attach_messages(LightParty(2, [Participant(member(2), set()), Guest(), Guest(), Guest()], context=context), 102)
        event.parties = [party, partner]
        await party.addAllianceParty(partner)
        request = Mock(edit=AsyncMock())
        party.joins[request] = member(3)
        await party.removeMember(owner)
        self.assertEqual(event.parties, [partner])
        self.assertIsNone(partner.alliance)
        self.assertFalse(party.joins)
        request.edit.assert_awaited_once()
        party.message.delete.assert_awaited_once()
        party.thread.delete.assert_awaited_once()
        partner.thread.delete.assert_not_awaited()

    async def test_removing_member_keeps_party_with_another_participant(self):
        event, _, context = fixture()
        owner = member(1)
        party = attach_messages(LightParty(1, [Participant(owner, set()), Participant(member(2), set()), Guest()], context=context))
        event.parties = [party]
        await party.removeMember(owner)
        self.assertEqual(event.parties, [party])
        party.message.delete.assert_not_awaited()
        party.thread.delete.assert_not_awaited()
        party.message.add_reaction.assert_not_awaited()

    async def test_removing_member_from_full_party_restores_participation_reaction(self):
        event, guild, context = fixture()
        owner = member(1)
        players = [Participant(owner, set()), Participant(member(2), set()), Guest(), Guest()]
        party = attach_messages(LightParty(1, players, context=context))
        event.parties = [party]
        await party.removeMember(owner)
        party.message.add_reaction.assert_awaited_once_with(guild.RECRUITING_EMOJI)

    async def test_speed_party_uses_role_capacity_and_handles_empty_slots(self):
        _, _, context = fixture()
        party = SpeedParty(1, {'healer': 2}, context=context)
        first, second = Participant(member(1), {'healer'}), Participant(member(2), {'healer'})
        self.assertFalse(party.isMember(first.user))
        self.assertTrue(party.addMember(first, 'healer'))
        self.assertTrue(party.addMember(second, 'healer'))
        self.assertFalse(party.addMember(Participant(member(3), {'healer'}), 'healer'))
        self.assertTrue(party.removeMember('healer', second))
        self.assertEqual(party.membersNum(), 1)
        self.assertEqual(party.noneCount(), 1)
        self.assertIn('募集中', party.getPartyMessage({'healer': RoleInfo('💚', 'heal', 2)}))


if __name__ == '__main__':
    unittest.main()
