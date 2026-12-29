import asyncio
import subprocess
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from party_bot.events.definition import EventDefinition, EventInstance
from party_bot.parties.models import Guest, LightParty, Participant, PartyContext, SpeedParty
from party_bot.ui import views
from party_bot.services.defense_schedule import now_jst


def user(number):
    return SimpleNamespace(id=number, mention=f'<@{number}>', display_name=f'user{number}', roles=['member', 'healer'])


def search_party(message, parties):
    identity = getattr(message, 'id', None)
    for party in parties:
        if identity in (getattr(party.message, 'id', None), getattr(party.threadControlMessage, 'id', None)):
            return party
    return None


def fixture():
    event = EventInstance(EventDefinition(title='test', starts_at=now_jst() + timedelta(minutes=20)))
    event.parties = []
    guild = SimpleNamespace(MEMBER_ROLE='member', ROLES={'healer': SimpleNamespace(emoji='💚')},
                            RECRUITING_EMOJI='✅', FULLPARTY_EMOJI='⚔️',
                            PARTY_CH=SimpleNamespace(send=AsyncMock()), RECRUIT_LOG_CH=SimpleNamespace(send=AsyncMock()))
    context = views.ViewContext(
        lambda: guild, lambda: event, search_party, LightParty, SpeedParty, Participant, Guest,
        AsyncMock(return_value=True), AsyncMock(),
        lambda msg, start, count: msg.replace('{count}', str(count)), Mock(), AsyncMock(), Mock(),
    )
    party_context = PartyContext(lambda: guild, lambda: event,
                                 lambda **kwargs: views.ApproveView(context=context, **kwargs),
                                 lambda: views.DummyApproveView())
    return event, guild, context, party_context


def make_party(event, party_context, number=1, members=None, identity=101):
    party = LightParty(number, members, context=party_context)
    party.message = Mock(id=identity, jump_url=f'https://example.test/{identity}', edit=AsyncMock(),
                         remove_reaction=AsyncMock(), clear_reaction=AsyncMock(), add_reaction=AsyncMock(), delete=AsyncMock())
    party.threadControlMessage = Mock(id=identity + 100)
    party.thread = SimpleNamespace(id=identity, send=AsyncMock(), add_user=AsyncMock(), remove_user=AsyncMock(), delete=AsyncMock())
    event.parties.append(party)
    return party


def interaction(member, party=None, message=None):
    return SimpleNamespace(user=member, message=message or party.threadControlMessage,
                           channel=party.thread if party else None,
                           response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock(), defer=AsyncMock()))


async def press(view, label, interaction):
    await next(button for button in view.children if button.label == label).callback(interaction)


class ViewTests(unittest.IsolatedAsyncioTestCase):
    def reboot_dialog(self):
        _, _, context, _ = fixture()
        view = views.RebootView(context=context, user_id=1, guild_id=123)
        self.addCleanup(view.stop)
        action = interaction(user(1), message=Mock())
        action.guild = SimpleNamespace(id=123)
        action.user.guild_permissions = SimpleNamespace(manage_guild=True)
        return view, context, action

    async def test_immediate_reboot_button_forces_restart_and_disables_choices(self):
        view, context, action = self.reboot_dialog()
        await press(view, 'すぐに再起動', action)
        context.reboot.assert_awaited_once_with(force=True)
        context.schedule_reboot.assert_not_called()
        self.assertTrue(all(button.disabled for button in view.children))
        self.assertTrue(view.is_finished())
        await press(view, 'すぐに再起動', action)
        context.reboot.assert_awaited_once()

    async def test_scheduled_reboot_button_only_schedules(self):
        view, context, action = self.reboot_dialog()
        action.channel = SimpleNamespace(send=AsyncMock())
        await press(view, '全イベント終了後に再起動', action)
        context.schedule_reboot.assert_called_once_with(action.channel)
        context.reboot.assert_not_awaited()
        self.assertTrue(all(button.disabled for button in view.children))

    async def test_discord_authorized_non_manager_can_select_stable_reboot(self):
        view, context, action = self.reboot_dialog()
        action.user.guild_permissions.manage_guild = False
        await press(view, '安定版再起動', action)
        context.reboot.assert_awaited_once_with(stable=True)
        context.schedule_reboot.assert_not_called()
        self.assertTrue(all(button.disabled for button in view.children))

    async def test_stable_reboot_failure_reports_retry_instructions(self):
        view, context, action = self.reboot_dialog()
        action.followup = SimpleNamespace(send=AsyncMock())
        error = subprocess.CalledProcessError(1, 'git')
        context.reboot.side_effect = error
        await press(view, '安定版再起動', action)
        context.report_error.assert_called_once_with(error)
        action.followup.send.assert_awaited_once()
        self.assertIn('/f-bot restart', action.followup.send.call_args.args[0])

    async def test_reboot_dialog_rechecks_owner_and_guild(self):
        for change in ('owner', 'guild', 'dm'):
            with self.subTest(change=change):
                view, context, action = self.reboot_dialog()
                if change == 'owner':
                    action.user.id = 2
                elif change == 'guild':
                    action.guild.id = 999
                else:
                    action.guild = None
                await press(view, 'すぐに再起動', action)
                context.reboot.assert_not_awaited()
                action.response.send_message.assert_awaited_once()

    async def test_role_management_is_not_part_of_party_ui(self):
        self.assertFalse(hasattr(views, 'RoleManageView'))

    async def test_timeout_removes_correct_reaction_and_pending_request(self):
        event, guild, context, pc = fixture()
        owner, applicant = user(1), user(2)
        party = make_party(event, pc, members=[Participant(owner, {'healer'})])
        request = Mock(channel=party.thread, edit=AsyncMock())
        party.joins[request] = applicant
        view = views.ApproveView(context=context, duration=600)
        view.message = request
        await view.on_timeout()
        self.assertFalse(party.joins)
        party.message.remove_reaction.assert_awaited_once_with(guild.RECRUITING_EMOJI, applicant)
        request.edit.assert_awaited_once_with(view=view)
        self.assertTrue(all(button.disabled for button in view.children))
        await view.on_timeout()  # Previously cleared requests remain harmless.
        party.message.remove_reaction.assert_awaited_once()

    async def test_same_numbered_party_in_another_event_is_untouched(self):
        event, _, context, pc = fixture()
        other, _, _, other_pc = fixture()
        owner = user(1)
        a = make_party(event, pc, members=[Participant(owner, {'healer'})])
        b = make_party(other, other_pc, members=[Participant(owner, {'healer'})])
        await press(views.PartyView(context=context), 'ゲスト追加', interaction(owner, a))
        self.assertEqual(a.membersNum(), 2)
        self.assertEqual(b.membersNum(), 1)

    async def test_full_party_rejects_guest_button(self):
        event, _, context, pc = fixture()
        owner = user(1)
        party = make_party(event, pc, members=[Participant(owner, {'healer'}), Guest(), Guest(), Guest()])
        action = interaction(owner, party)
        await press(views.PartyView(context=context), 'ゲスト追加', action)
        self.assertEqual(party.membersNum(), 4)
        action.response.send_message.assert_awaited_once_with('パーティは満員です', ephemeral=True)

    async def test_approval_transfers_only_within_own_event(self):
        event, _, context, pc = fixture()
        other, _, _, other_pc = fixture()
        owner, applicant = user(1), user(2)
        previous = make_party(event, pc, number=1, members=[Participant(applicant, {'healer'})], identity=101)
        target = make_party(event, pc, number=2, members=[Participant(owner, {'healer'})], identity=102)
        foreign = make_party(other, other_pc, members=[Participant(applicant, {'healer'})], identity=103)
        request = Mock(channel=target.thread, edit=AsyncMock())
        target.joins[request] = applicant
        view = views.ApproveView(context=context)
        await press(view, '承認', interaction(owner, target, request))
        self.assertFalse(previous.isMember(applicant))
        self.assertNotIn(previous, event.parties)
        previous.message.delete.assert_awaited_once()
        previous.thread.delete.assert_awaited_once()
        self.assertTrue(target.isMember(applicant))
        self.assertTrue(foreign.isMember(applicant))
        self.assertFalse(target.joins)
        self.assertIsInstance(request.edit.await_args.kwargs['view'], views.DummyApproveView)

    async def test_concurrent_approvals_never_overfill_party(self):
        event, _, context, pc = fixture()
        owner = user(1)
        party = make_party(event, pc, members=[Participant(owner, {'healer'}), Guest(), Guest()])
        requests = [Mock(channel=party.thread, edit=AsyncMock()) for _ in range(2)]
        for request, applicant in zip(requests, [user(2), user(3)]):
            party.joins[request] = applicant
        await asyncio.gather(*(
            press(views.ApproveView(context=context), '承認', interaction(owner, party, request))
            for request in requests
        ))
        self.assertEqual(party.membersNum(), 4)
        self.assertFalse(party.joins)
        for request in requests:
            self.assertTrue(request.edit.await_count)

    async def test_non_member_cannot_approve(self):
        event, _, context, pc = fixture()
        party = make_party(event, pc, members=[Participant(user(1), {'healer'})])
        request = Mock(channel=party.thread, edit=AsyncMock())
        applicant = user(2)
        party.joins[request] = applicant
        action = interaction(user(3), party, request)
        await press(views.ApproveView(context=context), '承認', action)
        self.assertEqual(party.joins, {request: applicant})
        action.response.send_message.assert_awaited_once()

    async def test_new_party_callback_receives_own_event(self):
        event, _, context, _ = fixture()
        action = interaction(user(1), message=Mock())
        await press(views.FormationTopView(context=context), '新規パーティ生成', action)
        context.create_party.assert_awaited_once_with(action.user, free=True, event=event)

    async def test_leaving_deletes_guest_only_party_and_thread(self):
        event, _, context, pc = fixture()
        owner = user(1)
        party = make_party(event, pc, members=[Participant(owner, {'healer'}), Guest()])
        await press(views.PartyView(context=context), 'パーティを抜ける', interaction(owner, party))
        self.assertEqual(event.parties, [])
        party.message.delete.assert_awaited_once()
        party.thread.delete.assert_awaited_once()
        party.thread.remove_user.assert_not_awaited()

    async def test_creating_new_party_deletes_previous_guest_only_party(self):
        event, _, context, pc = fixture()
        owner = user(1)
        party = make_party(event, pc, members=[Participant(owner, {'healer'}), Guest()])
        await press(views.FormationTopView(context=context), '新規パーティ生成', interaction(owner, party))
        self.assertEqual(event.parties, [])
        party.message.delete.assert_awaited_once()
        party.thread.delete.assert_awaited_once()
        context.create_party.assert_awaited_once_with(owner, free=True, event=event)

    async def test_completed_event_blocks_party_actions(self):
        event, _, context, pc = fixture()
        owner = user(1)
        party = make_party(event, pc, members=[Participant(owner, {'healer'})])
        event.completed = True
        action = interaction(owner, party)
        await press(views.PartyView(context=context), 'ゲスト追加', action)
        self.assertEqual(party.membersNum(), 1)
        self.assertIn('終了', action.response.send_message.await_args.args[0])

    async def test_recruitment_members_are_independent_and_close_at_formation(self):
        event, guild, context, _ = fixture()
        other, _, _, _ = fixture()
        event.parties = None
        other.parties = None
        action = interaction(user(1), message=Mock(edit=AsyncMock(), remove_reaction=AsyncMock()))
        view = views.RecruitView('参加数 {count}', context=context)
        now = now_jst()
        prefix = now.strftime('[%y-%m-%d %H:%M]')
        with patch('party_bot.ui.views.now_jst', return_value=now):
            await press(view, '参加', action)
        guild.RECRUIT_LOG_CH.send.assert_awaited_with(f'{prefix} :green_square: user1\n現在の参加者: user1')
        self.assertEqual(event.recruiting_members, [action.user])
        self.assertEqual(other.recruiting_members, [])
        self.assertEqual(action.message.edit.await_args.kwargs['embeds'][0].description, '参加数 1')
        self.assertEqual(action.message.edit.await_args.kwargs['embeds'][0].color.value, event.color)
        self.assertIsNone(action.message.edit.await_args.kwargs['content'])
        with patch('party_bot.ui.views.now_jst', return_value=now):
            await press(view, '辞退', action)
        guild.RECRUIT_LOG_CH.send.assert_awaited_with(f'{prefix} :red_square: user1\n現在の参加者:')
        self.assertEqual(event.recruiting_members, [])
        event.parties = []
        await press(view, '参加', action)
        self.assertEqual(event.recruiting_members, [])

    async def test_missing_or_failed_event_blocks_actions_before_locking(self):
        event, _, context, _ = fixture()
        event.failed_phase = 'formation'
        action = interaction(user(1), message=Mock())
        await press(views.FormationTopView(context=context), '新規パーティ生成', action)
        context.create_party.assert_not_awaited()
        context = __import__('dataclasses').replace(context, get_event=lambda: None)
        action = interaction(user(1), message=Mock())
        await press(views.FormationTopView(context=context), '新規パーティ生成', action)
        action.response.send_message.assert_awaited_once()

    async def test_timeout_disables_common_event_controls(self):
        _, _, context, _ = fixture()
        for view in (views.PartyView(context=context, duration=60),
                     views.FormationTopView(context=context, duration=60),
                     views.RecruitView('募集', context=context, duration=60)):
            view.message = Mock(edit=AsyncMock())
            await view.on_timeout()
            self.assertEqual(view.timeout, 60)
            self.assertTrue(all(button.disabled for button in view.children))
            view.message.edit.assert_awaited_once_with(view=view)


if __name__ == '__main__':
    unittest.main()
