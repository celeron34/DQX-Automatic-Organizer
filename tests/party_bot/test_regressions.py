import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from . import test_event_management
from party_bot.events.definition import EventPhase
from party_bot.events.party_event import advance_event
from party_bot.parties.models import SpeedParty
from party_bot.ui.views import EventView


class RegressionTests(unittest.IsolatedAsyncioTestCase):
    command = test_event_management.EventManagementTests.command
    create = test_event_management.EventManagementTests.create
    restart = test_event_management.EventManagementTests.restart
    message = test_event_management.EventManagementTests.message

    def setUp(self):
        test_event_management.EventManagementTests.setUp(self)
        self.client.user = SimpleNamespace(id=999)
        self.member = SimpleNamespace(id=100, display_name='参加者', mention='<@100>', roles=[self.roles[20], self.roles[10]])
        self.guild.get_member = lambda uid: self.member if uid == 100 else None

    async def test_raw_reactions_work_after_restore_without_message_cache(self):
        event = await self.create()
        message = self.message(55, 1)
        message.guild = self.guild
        emoji = self.app.states[123].RECRUITING_EMOJI
        message.reactions = [SimpleNamespace(emoji=emoji, me=True, count=1)]
        event.recruiting_message = message
        event.recruitment_template = '募集 {count}'
        event.processed_phases.add(EventPhase.RECRUITING)
        self.app.save_events()
        self.channels[1].fetch_message.return_value = message
        restored, = await self.restart()
        fresh = self.message(55, 1)
        self.channels[1].fetch_message.return_value = fresh
        payload = SimpleNamespace(guild_id=123, channel_id=1, message_id=55, user_id=100, member=None, emoji=emoji)
        second = SimpleNamespace(id=101, display_name='参加者2', roles=self.member.roles)
        second_payload = replace_payload(payload, user_id=second.id, member=second)
        with patch('party_bot.ui.reactions.now_jst', return_value=restored.recruit_at):
            fresh.reactions = [SimpleNamespace(emoji=emoji, me=True, count=2)]
            await self.app.on_raw_reaction_add(payload)
            self.assertEqual(restored.recruiting_members, [self.member])
            fresh.remove_reaction.assert_awaited_once_with(emoji, self.client.user)
            await self.app.on_raw_reaction_remove(replace_payload(payload, user_id=999))
            self.assertEqual(restored.recruiting_members, [self.member])
            fresh.reactions = [SimpleNamespace(emoji=emoji, me=False, count=2)]
            await self.app.on_raw_reaction_add(second_payload)
            self.assertEqual(restored.recruiting_members, [self.member, second])
            fresh.reactions[0].count = 1
            await self.app.on_raw_reaction_remove(payload)
            self.assertEqual(restored.recruiting_members, [second])
            fresh.add_reaction.assert_not_awaited()
            fresh.reactions = []
            await self.app.on_raw_reaction_remove(second_payload)
        self.assertEqual(restored.recruiting_members, [])
        fresh.add_reaction.assert_awaited_once_with(emoji)
        fresh.remove_reaction.assert_awaited_once_with(emoji, self.client.user)
        message.remove_reaction.assert_not_awaited()

    async def test_changing_recruitment_emoji_keeps_live_reactions_after_restart(self):
        original_emoji = discord.Emoji(guild=self.guild, state=None, data={'id': '1', 'name': 'join_old'})
        new_emoji = discord.Emoji(guild=self.guild, state=None,
                                  data={'id': '123456789012345678', 'name': 'join_new', 'animated': True})
        self.guild.emojis = [original_emoji, new_emoji]
        self.client.get_emoji = {item.id: item for item in self.guild.emojis}.get
        event = await self.create()
        message = self.message(55, 1)
        message.guild = self.guild
        self.channels[1].send.return_value = message
        await advance_event(self.app.schedulers[123].runtime, event, event.recruit_at)
        message.add_reaction.assert_awaited_once_with(original_emoji)

        command, ctx = await self.command('f-recruit-settings')
        ctx.author.guild_permissions = discord.Permissions(administrator=True)
        emoji_field = next(option for option in command.options if option.name == 'emoji')
        choices = await emoji_field.autocomplete(SimpleNamespace(
            interaction=SimpleNamespace(guild=self.guild, user=ctx.author),
            options={'target': 'recruiting'}, value='new'))
        self.assertEqual([(choice.name, choice.value) for choice in choices], [('join_new', str(new_emoji.id))])
        await command.callback(ctx, target='recruiting', emoji=str(new_emoji))
        self.assertEqual(self.app.states[123].RECRUITING_EMOJI, new_emoji)
        self.assertIn(str(new_emoji), ctx.respond.await_args.args[0])

        self.channels[1].fetch_message.return_value = message
        message.reactions = [SimpleNamespace(emoji=original_emoji, me=True, count=2)]
        restored, = await self.restart()
        message.remove_reaction.assert_awaited_once_with(original_emoji, self.client.user)
        message.reactions[0].me, message.reactions[0].count = False, 1
        state = self.app.states[123]
        self.assertEqual(state.RECRUITING_EMOJI, new_emoji)
        payload = SimpleNamespace(guild_id=123, channel_id=1, message_id=55, user_id=self.member.id,
                                  member=self.member, emoji=discord.PartialEmoji(name=original_emoji.name,
                                                                               id=original_emoji.id))
        with patch('party_bot.ui.reactions.now_jst', return_value=restored.recruit_at):
            await self.app.on_raw_reaction_add(replace_payload(payload, emoji=new_emoji))
            self.assertEqual(restored.recruiting_members, [])
            await self.app.on_raw_reaction_add(payload)
            self.assertEqual(restored.recruiting_members, [self.member])

        fresh = await self.create()
        fresh_message = self.message(56, 1)
        self.channels[1].send.return_value = fresh_message
        await advance_event(self.app.schedulers[123].runtime, fresh, fresh.recruit_at)
        fresh_message.add_reaction.assert_awaited_once_with(new_emoji)

    async def test_top_recruitment_restores_bot_reaction_after_last_removal_after_formation(self):
        event = await self.create()
        message = self.message(55, 1)
        message.guild = self.guild
        message.channel.fetch_message.return_value = message
        event.recruiting_message = message
        event.parties = []
        state = self.app.states[123]
        payload = SimpleNamespace(guild_id=123, channel_id=1, message_id=55, user_id=100,
                                  member=self.member, emoji=state.RECRUITING_EMOJI)
        auto_join = AsyncMock()
        with patch.object(self.app.factories[123], 'auto_join', auto_join), \
                patch('party_bot.ui.reactions.now_jst', return_value=event.starts_at):
            for result in (True, False, None):
                with self.subTest(result=result):
                    auto_join.return_value = result
                    message.reactions = [SimpleNamespace(emoji=payload.emoji, me=True, count=2)]
                    await self.app.on_raw_reaction_add(payload)
                    auto_join.assert_awaited_with(self.member, event)
                    message.remove_reaction.assert_awaited_once_with(payload.emoji, self.client.user)
                    message.reactions = []
                    await self.app.on_raw_reaction_remove(payload)
                    message.add_reaction.assert_awaited_once_with(payload.emoji)
                    message.remove_reaction.reset_mock()
                    message.add_reaction.reset_mock()
        self.assertEqual(auto_join.await_count, 3)

    async def test_raw_unknown_messages_and_bots_do_not_fetch_members(self):
        await self.create()
        self.guild.fetch_member = AsyncMock()
        payload = SimpleNamespace(guild_id=123, channel_id=1, message_id=55, user_id=100, member=None,
                                  emoji=self.app.states[123].RECRUITING_EMOJI)
        await self.app.on_raw_reaction_add(payload)
        await self.app.on_raw_reaction_add(replace_payload(payload, user_id=999))
        self.guild.fetch_member.assert_not_awaited()

    async def test_reaction_logs_keep_legacy_format(self):
        event = await self.create()
        message = self.message(55, 1)
        message.guild = self.guild
        event.recruiting_message = message
        event.recruitment_template = '募集 {count}'
        state = self.app.states[123]
        payload = SimpleNamespace(guild_id=123, channel_id=1, message_id=55, user_id=100,
                                  member=self.member, emoji=state.RECRUITING_EMOJI)
        received_at = event.recruit_at.replace(second=12, microsecond=345678)
        prefix = received_at.strftime('[%y-%m-%d %H:%M:%S.%f]')
        for light in (False, True):
            with self.subTest(light=light):
                self.member.roles = [self.roles[20], self.roles[10]] + ([self.roles[60]] if light else [])
                with patch('party_bot.ui.reactions.now_jst', return_value=received_at):
                    await self.app.on_raw_reaction_add(payload)
                    state.RECRUIT_LOG_CH.send.assert_awaited_with(
                        f'{prefix} :green_square: 参加者 ' + ('emoji3' if light else '') + 'emoji10')
                    await self.app.on_raw_reaction_remove(payload)
                    state.RECRUIT_LOG_CH.send.assert_awaited_with(f'{prefix} :red_square: 参加者 emoji10')

    async def test_raw_party_requests_route_after_formation(self):
        from party_bot.parties.models import LightParty

        event = await self.create()
        state = self.app.states[123]
        party = LightParty(1, context=self.app.party_context(state, event))
        party.message = self.message(55, 1)
        party.message.guild = self.guild
        party.message.channel.fetch_message.return_value = party.message
        party.joinRequest = AsyncMock(return_value=True)
        event.parties = [party]
        payload = SimpleNamespace(guild_id=123, channel_id=1, message_id=55, user_id=100, member=self.member,
                                  emoji=state.RECRUITING_EMOJI)
        party.message.reactions = [SimpleNamespace(emoji=payload.emoji, me=True, count=2)]
        with patch('party_bot.ui.reactions.now_jst', return_value=event.starts_at):
            await self.app.on_raw_reaction_add(payload)
        party.joinRequest.assert_awaited_once_with(self.member)
        party.message.remove_reaction.assert_awaited_once_with(payload.emoji, self.client.user)

    async def test_light_party_request_withdrawal_and_retry_keep_participation_reaction(self):
        from party_bot.parties.models import LightParty, Participant

        event = await self.create()
        state = self.app.states[123]
        owner = SimpleNamespace(id=101, mention='<@101>', display_name='リーダー')
        party = LightParty(1, [Participant(owner, [])], context=self.app.party_context(state, event))
        party.message = self.message(55, 1)
        party.message.guild = self.guild
        party.message.channel.fetch_message.return_value = party.message
        party.threadControlMessage = self.message(56, 1)
        party.threadControlMessage.guild = self.guild
        request = Mock(id=58, channel=SimpleNamespace(id=57), edit=AsyncMock())
        party.thread = SimpleNamespace(id=57, send=AsyncMock(return_value=request))
        event.parties = [party]
        for message in (party.message, party.threadControlMessage):
            with self.subTest(message_id=message.id):
                payload = SimpleNamespace(guild_id=123, channel_id=1, message_id=message.id,
                                          user_id=100, member=self.member, emoji=state.RECRUITING_EMOJI)
                with patch('party_bot.ui.reactions.now_jst', return_value=event.starts_at):
                    for _ in range(2):
                        message.reactions = [SimpleNamespace(emoji=payload.emoji, me=True, count=2)]
                        await self.app.on_raw_reaction_add(payload)
                        self.assertEqual(list(party.joins.values()), [self.member])
                        message.reactions = []
                        await self.app.on_raw_reaction_remove(payload)
                        self.assertEqual(party.joins, {})
        self.assertEqual(party.message.remove_reaction.await_count, 2)
        party.message.remove_reaction.assert_awaited_with(state.RECRUITING_EMOJI, self.client.user)
        self.assertEqual(party.message.add_reaction.await_count, 2)
        party.threadControlMessage.remove_reaction.assert_not_awaited()
        party.threadControlMessage.add_reaction.assert_not_awaited()
        self.assertEqual(party.thread.send.await_count, 4)
        self.assertEqual(request.edit.await_count, 4)

    async def test_scraping_does_not_block_recruitment_or_start_duplicate_refreshes(self):
        event = await self.create()
        self.channels[1].send.return_value = self.message(55, 1)
        scheduler = self.app.schedulers[123]
        self.addAsyncCleanup(scheduler.close)
        started, release = asyncio.Event(), asyncio.Event()
        async def scrape():
            started.set()
            await release.wait()
            return []
        scheduler.get_schedule = AsyncMock(side_effect=scrape)
        await asyncio.wait_for(scheduler.tick(event.recruit_at), 1)
        await asyncio.wait_for(started.wait(), 1)
        self.assertIn(EventPhase.RECRUITING, event.processed_phases)
        await scheduler.tick(event.recruit_at)
        self.assertEqual(scheduler.get_schedule.await_count, 1)
        self.assertFalse(scheduler._refresh_task.done())
        release.set()
        await scheduler._refresh_task

    async def test_late_reactions_do_not_enter_initial_formation(self):
        from party_bot.ui.reactions import handle_reaction

        event = await self.create()
        message = self.message(55, 1)
        message.guild = self.guild
        async def users():
            yield self.member
        reaction = SimpleNamespace(message=message, emoji=self.app.states[123].RECRUITING_EMOJI, users=Mock(side_effect=users))
        message.reactions = [reaction]
        event.recruiting_message = message
        event.processed_phases.add(EventPhase.RECRUITING)
        with patch('party_bot.ui.reactions.now_jst', return_value=event.formation_at):
            await handle_reaction(self.app, reaction, self.member)
        self.assertEqual(event.recruiting_members, [])
        self.guild.chunk = AsyncMock()
        self.channels[1].fetch_message.return_value = message
        self.channels[1].send.return_value = self.message(56, 1)
        speed = Mock(return_value=[])
        runtime = replace(self.app.schedulers[123].runtime, create_speed_parties=speed)
        await advance_event(runtime, event, event.formation_at)
        self.assertIsNone(event.error)
        speed.assert_called_once_with([], event)
        reaction.users.assert_not_called()

    async def test_long_titles_fit_thread_limit_for_initial_and_later_parties(self):
        event = await self.create()
        event.definition.title = '長' * 100
        event.recruiting_message = self.message(55, 1)
        event.processed_phases.add(EventPhase.RECRUITING)
        self.guild.chunk = AsyncMock()
        self.channels[1].fetch_message.return_value = event.recruiting_message
        msg = self.message(56, 1)
        names = []
        thread = SimpleNamespace(id=57, send=AsyncMock(return_value=self.message(58, 1)))
        async def create_thread(**kwargs):
            names.append(kwargs['name'])
            self.assertLessEqual(len(kwargs['name']), 100)
            return thread
        msg.create_thread = create_thread
        self.channels[1].send.return_value = msg
        party = SpeedParty(1, {self.roles[10]: 1}, context=self.app.party_context(self.app.states[123], event))
        runtime = replace(self.app.schedulers[123].runtime, create_speed_parties=Mock(return_value=[party]))
        await advance_event(runtime, event, event.formation_at)
        self.assertIsNone(event.error)
        await self.app.factories[123].create(self.member, event=event)
        self.assertTrue(names[0].endswith('FullParty:1'))
        self.assertTrue(names[1].endswith('Party:2'))

    async def test_interaction_does_not_extend_absolute_expiry_and_expired_callbacks_are_blocked(self):
        event = await self.create()
        context = self.app.view_context(self.app.states[123], event)
        with patch('party_bot.ui.views.monotonic', return_value=100):
            view = EventView(context=context, duration=600)
        item = SimpleNamespace(callback=AsyncMock())
        interaction = SimpleNamespace(user=self.member, response=SimpleNamespace(send_message=AsyncMock()))
        with patch('party_bot.ui.views.monotonic', return_value=650), patch('discord.ui.view.time.monotonic', return_value=650):
            await view._scheduled_task(item, interaction)
        self.assertEqual(view._View__timeout_expiry, 700)
        item.callback.assert_awaited_once()
        with patch('party_bot.ui.views.monotonic', return_value=701):
            await view._scheduled_task(item, interaction)
        item.callback.assert_awaited_once()
        interaction.response.send_message.assert_awaited_once()

    async def test_rebinding_a_view_keeps_original_deadline(self):
        event = await self.create()
        context = self.app.view_context(self.app.states[123], event)
        import time
        start = time.monotonic()
        with patch('party_bot.ui.views.monotonic', return_value=start):
            view = EventView(context=context, duration=600)
        store = SimpleNamespace(remove_view=Mock())
        try:
            with patch('party_bot.ui.views.monotonic', return_value=start + 200), patch('discord.ui.view.time.monotonic', return_value=start + 200):
                view._start_listening_from_store(store)
            self.assertAlmostEqual(view._View__timeout_expiry, start + 600)
        finally:
            view.stop()


def replace_payload(payload, **kwargs):
    return SimpleNamespace(**(vars(payload) | kwargs))
