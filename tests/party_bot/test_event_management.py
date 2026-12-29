from tests import message_text
import asyncio
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from . import test_application
from party_bot.commands import register_slash_commands
from party_bot.events.definition import EventDefinition, EventPhase
from party_bot.events.party_event import advance_event
from party_bot.main import PartyApplication
from party_bot.parties.models import Guest, Participant, LightParty, RoleInfo, SpeedParty
from party_bot.services.defense_schedule import DefenseScheduleEntry


class EventManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        test_application.ApplicationTests.setUp(self)
        self.now = datetime(2030, 1, 1, 12)
        self.guild.name = 'test'
        self.channels = {key: SimpleNamespace(id=key, guild=self.guild, send=AsyncMock(), fetch_message=AsyncMock())
                         for key in (1, 2, 3, 4, 9)}
        self.channels[9].permissions_for = lambda _: SimpleNamespace(**{
            name: True for name in ('view_channel', 'send_messages', 'read_message_history',
                                   'add_reactions', 'create_public_threads', 'send_messages_in_threads')})
        self.client.get_channel = self.channels.get
        self.guild.get_channel = self.channels.get
        self.guild.get_channel_or_thread = self.channels.get
        self.guild.get_member = lambda uid: SimpleNamespace(id=uid, mention=f'<@{uid}>', display_name=str(uid))
        self.clock = patch('party_bot.commands.now_jst', return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    async def command(self, name):
        await self.app.fetch()
        bot = discord.Bot()
        self.addAsyncCleanup(bot.close)
        register_slash_commands(bot, self.app)
        ctx = SimpleNamespace(guild=self.guild, author=SimpleNamespace(id=777,
            guild_permissions=SimpleNamespace(manage_guild=True)), respond=AsyncMock(), defer=AsyncMock())
        return next(c for c in bot.pending_application_commands if c.name == name), ctx

    async def create(self, **options):
        command, ctx = await self.command('f-formation')
        await command.callback(ctx, title='周回', starts_at='2030-01-02 21:00', **options)
        return self.app.states[123].events[-1]

    async def test_recruit_settings_admin_lists_and_changes_roles(self):
        original_config = self.config.read_text(encoding='utf-8')
        command, ctx = await self.command('f-recruit-settings')
        self.assertTrue(command.default_member_permissions.administrator)
        role = self.roles[40]
        role.guild = self.guild
        ctx.author.guild_permissions = discord.Permissions(manage_guild=True)
        await command.callback(ctx, target='member', role=role)
        self.assertIn('管理者権限', ctx.respond.await_args.args[0])
        self.assertFalse(self.app.recruitment_settings_store.path.exists())

        ctx.author.guild_permissions = discord.Permissions(administrator=True)
        await command.callback(ctx)
        current = ctx.respond.await_args.args[0]
        self.assertIn('<@&20>', current)
        self.assertIn('参加リアクション絵文字', current)
        await command.callback(ctx, target='member', role=SimpleNamespace(id=40, guild=SimpleNamespace(id=999)))
        self.assertIn('同じサーバー', ctx.respond.await_args.args[0])
        self.assertFalse(self.app.recruitment_settings_store.path.exists())

        await command.callback(ctx, target='member', role=role)
        self.assertIs(self.app.states[123].MEMBER_ROLE, role)
        self.assertIn('<@&40>', ctx.respond.await_args.args[0])
        await self.restart()
        self.assertIs(self.app.states[123].MEMBER_ROLE, role)
        self.assertIs(self.app.states[123].LIGHT_PARTY_ROLE, self.roles[60])
        self.assertEqual(self.config.read_text(encoding='utf-8'), original_config)

    async def test_admin_can_change_feedback_destination_and_forum_tag(self):
        config = json.loads(self.config.read_text(encoding='utf-8'))
        config[0]['channels']['party-feedback'] = 9
        self.config.write_text(json.dumps(config), encoding='utf-8')
        tag = SimpleNamespace(id=15, name='周回', moderated=False)
        forum = self.channels[11] = Mock(
            spec=discord.ForumChannel, id=11, guild=self.guild, available_tags=[tag],
            get_tag=Mock(return_value=tag), flags=SimpleNamespace(require_tag=True),
            permissions_for=Mock(return_value=discord.Permissions.all()))
        command, ctx = await self.command('f-channels')
        target_field, field, tag_field = command.options
        self.assertEqual(field.channel_types, [discord.ChannelType.text, discord.ChannelType.category, discord.ChannelType.forum])
        self.assertEqual([choice.value for choice in target_field.choices],
                         ['party', 'recruit-log', 'party-log', 'develop', 'party-feedback'])
        self.assertTrue(command.default_member_permissions.administrator)

        ctx.author.guild_permissions = discord.Permissions(manage_guild=True)
        await command.callback(ctx, target='party-feedback', channel=forum, tag='15')
        self.assertIn('管理者権限', ctx.respond.await_args.args[0])
        self.assertFalse(self.app.channel_settings_store.path.exists())

        ctx.author.guild_permissions = discord.Permissions(administrator=True)
        await command.callback(ctx)
        self.assertIn('<#9>', ctx.respond.await_args.args[0])
        await command.callback(ctx, target='party-feedback', channel=forum)
        self.assertIn('タグ必須', ctx.respond.await_args.args[0])
        self.assertFalse(self.app.channel_settings_store.path.exists())

        self.app.channel_settings_store.legacy_feedback_path.write_text(
            json.dumps({'123': {'channel_id': 10, 'tag_id': None}}), encoding='utf-8')
        await self.app.fetch()
        await command.callback(ctx, target='party-feedback')
        self.assertIn('<#10>', ctx.respond.await_args.args[0])

        choices = await tag_field.autocomplete(SimpleNamespace(
            interaction=SimpleNamespace(guild=self.guild, user=ctx.author),
            options={'target': 'party-feedback', 'channel': '11'}, value='周'))
        self.assertEqual([(choice.name, choice.value) for choice in choices], [('周回', '15')])
        await command.callback(ctx, target='party-feedback', channel=forum, tag=choices[0].value)
        self.assertIn('<#11>', ctx.respond.await_args.args[0])
        self.assertIn('周回」', ctx.respond.await_args.args[0])
        self.assertEqual(json.loads(self.config.read_text(encoding='utf-8')), config)

        await self.restart()
        state = self.app.states[123]
        setting = state.channel_settings['party-feedback']
        self.assertEqual((setting.channel_id, setting.tag_id), (11, 15))
        command, ctx = await self.command('f-channels')
        ctx.author.guild_permissions = discord.Permissions(administrator=True)
        text_channel = self.channels[12] = Mock(
            spec=discord.TextChannel, id=12, guild=self.guild,
            permissions_for=Mock(return_value=discord.Permissions.all()))
        text_channel.permissions_for.return_value.embed_links = False
        await command.callback(ctx, target='party-feedback', channel=text_channel)
        self.assertIn('埋め込みリンク', ctx.respond.await_args.args[0])
        self.assertEqual(state.channel_settings['party-feedback'].channel_id, 11)
        text_channel.permissions_for.return_value.embed_links = True
        await command.callback(ctx, target='party-feedback', channel=text_channel)
        await self.app.fetch()
        setting = state.channel_settings['party-feedback']
        self.assertEqual((setting.channel_id, setting.tag_id), (12, None))

    async def test_channel_command_updates_default_recruitment_and_log_destinations(self):
        command, ctx = await self.command('f-channels')
        ctx.author.guild_permissions = discord.Permissions(administrator=True)
        category = self.category()
        destinations = {'party': category}
        for channel_id, target in enumerate(('recruit-log', 'party-log', 'develop'), 31):
            destinations[target] = self.channels[channel_id] = Mock(
                spec=discord.TextChannel, id=channel_id, guild=self.guild,
                permissions_for=Mock(return_value=discord.Permissions.all()))

        await command.callback(ctx, channel=category)
        self.assertIn('用途', ctx.respond.await_args.args[0])
        await command.callback(ctx, target='party-log', channel=category)
        self.assertIn('テキストチャンネル', ctx.respond.await_args.args[0])
        self.assertFalse(self.app.channel_settings_store.path.exists())

        state = self.app.states[123]
        attributes = {'party': 'PARTY_CH', 'recruit-log': 'RECRUIT_LOG_CH',
                      'party-log': 'PARTY_LOG', 'develop': 'DEV_CH'}
        for target, destination in destinations.items():
            await command.callback(ctx, target=target, channel=destination)
            self.assertIs(getattr(state, attributes[target]), destination)
        await command.callback(ctx)
        message = ctx.respond.await_args.args[0]
        for destination in destinations.values():
            self.assertIn(f'<#{destination.id}>', message)

        await self.restart()
        state = self.app.states[123]
        for target, destination in destinations.items():
            self.assertIs(getattr(state, attributes[target]), destination)

    async def test_admin_can_import_check_and_reset_feedback_message(self):
        default = '周回の感想を、このスレッドに投稿してください。'
        link = 'https://discord.com/channels/123/11/21'
        custom = '**お疲れさまでした！**\n気づいたことを書いてください。'
        source = Mock(spec=discord.Thread, fetch_message=AsyncMock(return_value=SimpleNamespace(content=custom)))
        self.guild.fetch_channel = AsyncMock(return_value=source)
        command, ctx = await self.command('f-feedback-message')
        self.assertTrue(command.default_member_permissions.administrator)
        ctx.author.guild_permissions = discord.Permissions(manage_guild=True)
        await command.callback(ctx, link=link)
        self.assertIn('管理者権限', message_text(ctx.respond.await_args))
        self.assertFalse(self.app.feedback_message_store.path.exists())
        self.guild.fetch_channel.assert_not_awaited()

        ctx.author.guild_permissions = discord.Permissions(administrator=True)
        await command.callback(ctx)
        self.assertIn(default, message_text(ctx.respond.await_args))
        await command.callback(ctx, link=f'<{link}>')
        self.assertIn(custom, message_text(ctx.respond.await_args))
        self.assertTrue(ctx.respond.await_args.kwargs['ephemeral'])
        self.guild.fetch_channel.assert_awaited_once_with(11)
        source.fetch_message.assert_awaited_once_with(21)
        self.assertEqual(self.app.states[123].feedback_message, custom)
        self.assertEqual(self.app.feedback_message_store.get(456), default)
        invalid = ({'link': 'https://example.com/channels/123/11/21'},
                   {'link': 'https://discord.com/channels/456/11/21'}, {'link': link, 'reset': True})
        for options in invalid:
            with self.subTest(options=options):
                await command.callback(ctx, **options)
                self.assertEqual(self.app.states[123].feedback_message, custom)
        self.guild.fetch_channel.assert_awaited_once_with(11)
        source.fetch_message.return_value.content = ''
        await command.callback(ctx, link=link)
        self.assertIn('本文のある投稿', message_text(ctx.respond.await_args))
        self.assertEqual(self.app.states[123].feedback_message, custom)

        await self.restart()
        command, ctx = await self.command('f-feedback-message')
        ctx.author.guild_permissions = discord.Permissions(administrator=True)
        await command.callback(ctx)
        self.assertIn(custom, message_text(ctx.respond.await_args))
        await command.callback(ctx, reset=True)
        self.assertIn(default, message_text(ctx.respond.await_args))
        await self.restart()
        self.assertEqual(self.app.states[123].feedback_message, default)

    async def test_text_feedback_links_each_party_and_rounds_work_after_restart(self):
        config = json.loads(self.config.read_text(encoding='utf-8'))
        config[0]['channels']['party-feedback'] = 9
        self.config.write_text(json.dumps(config), encoding='utf-8')
        destination = self.channels[11] = Mock(
            spec=discord.TextChannel, id=11, guild=self.guild,
            permissions_for=Mock(return_value=discord.Permissions.all()))
        feedback_threads = [
            Mock(spec=discord.Thread, id=40 + number, jump_url=f'feedback/{number}',
                 send=AsyncMock(), edit=AsyncMock())
            for number in (1, 2)
        ]
        starters = [SimpleNamespace(create_thread=AsyncMock(return_value=thread))
                    for thread in feedback_threads]
        destination.send = AsyncMock(side_effect=starters)
        event = await self.create(create_feedback_threads=True)
        command, ctx = await self.command('f-channels')
        ctx.author.guild_permissions = discord.Permissions(administrator=True)
        await command.callback(ctx, target='party-feedback', channel=destination)
        command, ctx = await self.command('f-feedback-message')
        ctx.author.guild_permissions = discord.Permissions(administrator=True)
        custom_guide = '**お疲れさまでした！** @everyone\n'.ljust(4000, '感')
        self.channels[12] = Mock(spec=discord.TextChannel, guild=self.guild,
                                 fetch_message=AsyncMock(return_value=SimpleNamespace(content=custom_guide)))
        await command.callback(ctx, link='https://discord.com/channels/123/12/22')
        event.definition.title = '防' * 100
        state = self.app.states[123]
        context = self.app.party_context(state, event)
        role = self.roles[10]
        full = SpeedParty(1, {role: 2}, context=context)
        full.addMember(Participant(self.guild.get_member(101), {role}), role)
        light = LightParty(2, [Participant(self.guild.get_member(102), {role}), Guest()], context=context)
        event.parties = [full, light]
        for party in event.parties:
            party.thread = SimpleNamespace(id=20 + party.number, parent_id=1,
                                           jump_url=f'party/{party.number}', send=AsyncMock())
        runtime = self.app.schedulers[123].runtime
        event.processed_phases.update(phase for phase in EventPhase if phase is not EventPhase.FINISH)
        await advance_event(runtime, event, event.ends_at - timedelta(seconds=1))
        destination.send.assert_not_awaited()
        await advance_event(runtime, event, event.ends_at)
        await advance_event(runtime, event, event.ends_at + timedelta(minutes=1))

        self.assertTrue(event.completed)
        self.assertIsNone(event.error)
        self.assertEqual(destination.send.await_count, 2)
        for party, thread, starter, slot in zip(event.parties, feedback_threads, starters, ('空き', 'ゲスト')):
            title = starter.create_thread.await_args.kwargs['name']
            self.assertLessEqual(len(title), 100)
            self.assertTrue(title.endswith(f'パーティ{party.number}'))
            roster_post, guide_post = thread.send.await_args_list
            posted = roster_post.kwargs
            self.assertEqual(posted['content'], '## 終了時のパーティ編成')
            embed, = posted['embeds']
            self.assertEqual(embed.color.value, event.color)
            self.assertNotIn('終了時のパーティ編成', embed.description)
            self.assertIn(f'<@{100 + party.number}>emoji10', embed.description)
            self.assertIn(slot, embed.description)
            self.assertEqual(posted['allowed_mentions'].to_dict()['parse'], [])
            self.assertIn(party.thread.jump_url, guide_post.kwargs['content'])
            guide = message_text(guide_post)
            self.assertTrue(guide.startswith(custom_guide + '\n'))
            self.assertIn('/f-rounds', guide)
            self.assertEqual(guide_post.kwargs['allowed_mentions'].to_dict()['parse'], [])
            self.assertIn(thread.jump_url, party.thread.send.await_args.args[0])

        restored, = await self.restart()
        self.assertEqual(restored.feedback_threads, {41: 1, 42: 2})
        command, ctx = await self.command('f-rounds')
        ctx.author.guild_permissions = discord.Permissions.none()
        ctx.channel = Mock(spec=discord.Thread, id=21, edit=AsyncMock())
        await command.callback(ctx, count=7)
        ctx.channel.edit.assert_not_awaited()
        ctx.defer.assert_not_awaited()
        ctx.channel = feedback_threads[1]
        await command.callback(ctx, count=7)
        await command.callback(ctx, count=12)
        titles = [call.kwargs['name'] for call in ctx.channel.edit.await_args_list]
        self.assertEqual([title.rsplit('｜', 1)[-1] for title in titles], ['7周', '12周'])
        self.assertTrue(titles[-1].endswith('パーティ2｜12周'))
        self.assertLessEqual(len(titles[-1]), 100)

    async def test_allied_parties_share_a_tagged_forum_post_and_round_count(self):
        config = json.loads(self.config.read_text(encoding='utf-8'))
        config[0]['channels']['party-feedback'] = 11
        config[0]['party_feedback_tag_id'] = 15
        self.config.write_text(json.dumps(config), encoding='utf-8')
        feedback = Mock(spec=discord.Thread, id=42, jump_url='feedback/1', send=AsyncMock(), edit=AsyncMock())
        tag = SimpleNamespace(id=15)
        destination = self.channels[11] = Mock(
            spec=discord.ForumChannel, id=11, get_tag=Mock(return_value=tag),
            flags=SimpleNamespace(require_tag=True), create_thread=AsyncMock(return_value=feedback))
        event = await self.create(create_feedback_threads=True, light_party_limit=50)
        state = self.app.states[123]
        role = self.roles[10]
        state.ROLES[role].emoji = '<:healer:1234567890123456789>'
        members = [Participant(self.guild.get_member(10**17 + index), {role}) for index in range(100)]
        context = self.app.party_context(state, event)
        first = LightParty(1, members[:50], context=context)
        second = LightParty(2, members[50:], context=context)
        event.parties = [second, first]
        self.assertTrue(await second.addAllianceParty(first))
        for party in event.parties:
            party.thread = SimpleNamespace(id=20 + party.number, parent_id=1,
                                           jump_url=f'party/{party.number}', send=AsyncMock())
        await advance_event(self.app.schedulers[123].runtime, event, event.ends_at)

        self.assertIsNone(event.error)
        self.assertEqual(event.feedback_threads, {42: (1, 2)})
        destination.get_tag.assert_called_once_with(15)
        destination.create_thread.assert_awaited_once()
        forum_post = destination.create_thread.await_args.kwargs
        self.assertTrue(forum_post['name'].endswith('パーティ1・2（同盟）'))
        self.assertEqual(forum_post['applied_tags'], [tag])
        self.assertEqual(forum_post['content'], '## 終了時のパーティ編成')
        first_embed, = forum_post['embeds']
        self.assertEqual(first_embed.color.value, event.color)
        self.assertEqual(forum_post['allowed_mentions'].to_dict()['parse'], [])
        continuation_post, guide_post = feedback.send.await_args_list
        continuation = continuation_post.kwargs
        next_embed, = continuation['embeds']
        self.assertEqual(next_embed.color.value, event.color)
        self.assertEqual(continuation['allowed_mentions'].to_dict()['parse'], [])
        self.assertLessEqual(len(first_embed.description), 4096)
        self.assertLessEqual(len(next_embed.description), 4096)
        roles = event.roles(state)
        self.assertEqual(f'{first_embed.description}\n{next_embed.description}',
                         f'{first.getPartyMessage(roles)}\n\n{second.getPartyMessage(roles)}')
        guide, = guide_post.args
        self.assertIn('周回の感想を、このスレッドに投稿してください。', guide)
        self.assertIn('/f-rounds', guide)
        for party in event.parties:
            self.assertIn(party.thread.jump_url, guide)
            party.thread.send.assert_awaited_once()
            self.assertIn(feedback.jump_url, party.thread.send.await_args.args[0])

        restored, = await self.restart()
        self.assertEqual(restored.feedback_threads, {42: (1, 2)})
        command, ctx = await self.command('f-rounds')
        ctx.channel = feedback
        await command.callback(ctx, count=12)
        feedback.edit.assert_awaited_once_with(name=f"{forum_post['name']}｜12周")

    async def test_event_feedback_setting_survives_restart_and_skips_posts_when_disabled(self):
        config = json.loads(self.config.read_text(encoding='utf-8'))
        config[0]['channels']['party-feedback'] = 11
        self.config.write_text(json.dumps(config), encoding='utf-8')
        destination = self.channels[11] = Mock(spec=discord.TextChannel, id=11, send=AsyncMock())
        initially_disabled = await self.create(create_feedback_threads=False)
        initially_enabled = await self.create(create_feedback_threads=True)
        self.assertFalse(initially_disabled.definition.create_feedback_threads)
        self.assertTrue(initially_enabled.definition.create_feedback_threads)
        edit, ctx = await self.command('f-event-edit')
        await edit.callback(ctx, event_id=initially_disabled.event_id, create_feedback_threads=True)
        await edit.callback(ctx, event_id=initially_enabled.event_id, create_feedback_threads=False)
        await edit.callback(ctx, event_id=initially_enabled.event_id, title='報告なし')

        restored = {event.event_id: event for event in await self.restart()}
        self.assertTrue(restored[initially_disabled.event_id].definition.create_feedback_threads)
        event = restored[initially_enabled.event_id]
        self.assertFalse(event.definition.create_feedback_threads)
        listing, ctx = await self.command('f-events')
        await listing.callback(ctx)
        self.assertIn('報告スレッド: 作成しない', message_text(ctx.respond.call_args))

        state = self.app.states[123]
        party = LightParty(1, context=self.app.party_context(state, event))
        party.thread = SimpleNamespace(id=21, parent_id=1, jump_url='party/1', send=AsyncMock())
        event.parties = [party]
        await advance_event(self.app.schedulers[123].runtime, event, event.ends_at)
        self.assertTrue(event.completed)
        self.assertIsNone(event.error)
        self.assertEqual(event.feedback_threads, {})
        state.PARTY_LOG.send.assert_awaited_once()
        destination.send.assert_not_awaited()
        party.thread.send.assert_not_awaited()

    async def restart(self):
        self.app = PartyApplication(self.client, config=self.config, data_dir=self.directory,
                                    selections=self.directory / 'schedules.json')
        await self.app.fetch()
        return self.app.states[123].events

    def message(self, message_id, channel_id=9):
        return SimpleNamespace(id=message_id, channel=self.channels[channel_id], edit=AsyncMock(),
                               add_reaction=AsyncMock(), remove_reaction=AsyncMock(),
                               jump_url=f'message/{message_id}', reactions=[])

    async def test_create_saves_fields_and_restores_once_without_scraping(self):
        event = await self.create(recruitment_text='参加者 {count}人', channel=self.channels[9],
                                  end_after=120)
        event_id = event.event_id
        color = event.color
        restored, = await self.restart()
        await self.app.fetch()
        self.assertEqual(len(self.app.states[123].events), 1)
        self.assertEqual(restored.event_id, event_id)
        self.assertEqual(restored.color, color)
        self.assertEqual(restored.definition.recruitment_text, '参加者 {count}人')
        self.assertEqual(restored.definition.channel_id, 9)
        self.assertEqual(restored.ends_at, datetime(2030, 1, 2, 23))
        self.assertEqual(restored.definition.formation, {10: 1})

    async def test_edit_is_saved_and_failed_save_rolls_back(self):
        event = await self.create()
        command, ctx = await self.command('f-event-edit')
        await command.callback(ctx, event_id=event.event_id[:8], title='変更後',
                               starts_at='2030-01-03 21:00', end_after=120,
                               recruitment_text='募集文', channel=self.channels[9])
        self.assertEqual(event.title, '変更後')
        with patch.object(self.app, 'save_events', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                await command.callback(ctx, event_id=event.event_id[:8], title='保存失敗')
        self.assertEqual(event.title, '変更後')
        restored, = await self.restart()
        self.assertEqual(restored.title, '変更後')
        self.assertEqual(restored.starts_at, datetime(2030, 1, 3, 21))

    async def test_invalid_end_channel_and_empty_edit_do_not_change_events(self):
        command, ctx = await self.command('f-formation')
        foreign = SimpleNamespace(id=8, guild=SimpleNamespace(id=999))
        for kwargs in ({'end_after': 0}, {'channel': foreign}):
            await command.callback(ctx, title='周回', starts_at='2030-01-02 21:00', **kwargs)
            self.assertEqual(self.app.states[123].events, [])
        event = await self.create()
        edit, ctx = await self.command('f-event-edit')
        await edit.callback(ctx, event_id=event.event_id[:8])
        self.assertIn('イベント設定', message_text(ctx.respond.call_args))
        self.assertIn('view', ctx.respond.call_args.kwargs)
        event.processed_phases.add(EventPhase.RECRUITING)
        await edit.callback(ctx, event_id=event.event_id[:8], title='不可')
        self.assertEqual(event.title, '周回')

    async def test_custom_recruitment_uses_only_selected_channel_and_saved_template(self):
        event = await self.create(recruitment_text='専用募集 {count}人', channel=self.channels[9])
        scheduler = self.app.schedulers[123]
        await scheduler.discord_events._task
        fields = self.guild.create_scheduled_event.await_args.kwargs
        self.assertEqual(fields['location'], 'https://discord.com/channels/123/9')
        self.assertNotIn('募集投稿:', fields['description'])
        remote = SimpleNamespace(id=1234, creator_id=self.guild.me.id, edit=AsyncMock(),
                                 status=discord.ScheduledEventStatus.scheduled, **fields)
        remote.location = discord.ScheduledEventLocation(state=None, value=fields['location'])
        self.guild.fetch_scheduled_events.return_value = [remote]
        message = self.channels[9].send.return_value = self.message(55)
        message.jump_url = 'https://discord.com/channels/123/9/55'

        async def add_reaction(_):
            self.assertTrue((await scheduler.discord_events._task).complete)

        message.add_reaction.side_effect = add_reaction
        await advance_event(scheduler.runtime, event, event.recruit_at)
        self.assertIsNone(event.error)
        self.assertIn('専用募集 0人', message_text(self.channels[9].send.call_args))
        self.channels[1].send.assert_not_awaited()
        marker = f'募集インスタンスID: {event.event_id}'
        description = fields['description'].replace(marker, f'募集: {message.jump_url}\n\n{marker}')
        remote.edit.assert_awaited_once_with(description=description)
        self.guild.create_scheduled_event.assert_awaited_once()
        message.add_reaction.side_effect = None
        self.channels[9].fetch_message.return_value = event.recruiting_message
        restored, = await self.restart()
        self.assertIsNone(restored.error)
        self.assertEqual(restored.recruiting_message.id, 55)
        before = self.channels[9].send.await_count
        await advance_event(self.app.schedulers[123].runtime, restored,
                            restored.starts_at - timedelta(minutes=20))
        self.assertEqual(self.channels[9].send.await_count, before)

    def category(self, *, manage_channels=True):
        category = Mock(spec=discord.CategoryChannel)
        category.id, category.guild = 20, self.guild
        permissions = discord.Permissions.all()
        permissions.manage_channels = manage_channels
        category.permissions_for.return_value = permissions
        category.create_text_channel = AsyncMock(return_value=self.channels[9])
        self.channels[20] = category
        return category

    async def test_category_creates_channel_and_restores_destination_for_reminder_and_formation(self):
        category = self.category()
        event = await self.create(channel=category, recruitment_text='募集 {count}人', remind_before=15)
        scheduler = self.app.schedulers[123]
        await scheduler.discord_events._task
        fields = self.guild.create_scheduled_event.await_args.kwargs
        self.assertEqual(fields['location'], 'https://discord.com/channels/123/20')
        remote = SimpleNamespace(id=1234, creator_id=self.guild.me.id,
                                 status=discord.ScheduledEventStatus.scheduled, **fields)
        remote.edit = AsyncMock(side_effect=lambda **changes: vars(remote).update(changes))
        self.guild.fetch_scheduled_events.return_value = [remote]
        self.channels[9].send.return_value = self.message(55)
        await advance_event(scheduler.runtime, event, event.recruit_at)
        self.assertTrue((await scheduler.discord_events.force_sync()).complete)
        self.assertEqual(remote.location, 'https://discord.com/channels/123/9')
        self.assertIsNone(event.error)
        category.create_text_channel.assert_awaited_once_with(
            name='周回-20300102-2100', reason=f'募集イベント {event.event_id}')
        self.assertIs(event.channel(self.app.states[123]), self.channels[9])
        self.assertEqual(event.definition.channel_id, 20)
        self.channels[1].send.assert_not_awaited()
        self.channels[9].fetch_message.return_value = event.recruiting_message
        restored, = await self.restart()
        self.assertIs(restored.created_channel, self.channels[9])
        runtime = self.app.schedulers[123].runtime
        await advance_event(runtime, restored, restored.remind_at)
        self.assertIn('開始', message_text(self.channels[9].send.call_args))
        self.guild.chunk = AsyncMock()
        await advance_event(runtime, restored, restored.formation_at)
        self.assertIsNone(restored.error)
        self.assertIn('編成が完了', message_text(self.channels[9].send.call_args))
        category.create_text_channel.assert_awaited_once()
        listing, ctx = await self.command('f-events')
        await listing.callback(ctx)
        self.assertIn('<#9>', message_text(ctx.respond.call_args))

    async def test_category_requires_channel_management_permission(self):
        command, ctx = await self.command('f-formation')
        await command.callback(ctx, title='周回', starts_at='2030-01-02 21:00',
                               channel=self.category(manage_channels=False))
        self.assertEqual(self.app.states[123].events, [])
        self.assertIn('チャンネル管理', message_text(ctx.respond.call_args))

    async def test_category_creation_failure_stops_without_posting_or_retry(self):
        category = self.category()
        category.create_text_channel.side_effect = RuntimeError('cannot create')
        event = await self.create(channel=category)
        runtime = self.app.schedulers[123].runtime
        await advance_event(runtime, event, event.recruit_at)
        self.assertEqual(event.failed_phase, EventPhase.RECRUITING)
        await advance_event(runtime, event, event.recruit_at)
        category.create_text_channel.assert_awaited_once()
        self.channels[1].send.assert_not_awaited()
        self.channels[9].send.assert_not_awaited()

    async def test_cancel_live_event_persists_and_stops_progress_and_controls(self):
        event = await self.create()
        event.recruiting_message = self.message(55)
        event.formation_message = self.message(56)
        command, ctx = await self.command('f-event-cancel')
        await command.callback(ctx, event_id=event.event_id[:8])
        self.assertTrue(event.cancelled)
        event.formation_message.edit.assert_awaited_once_with(view=None)
        await advance_event(self.app.schedulers[123].runtime, event, event.starts_at)
        self.channels[1].send.assert_not_awaited()
        restored, = await self.restart()
        self.assertTrue(restored.completed)
        self.assertTrue(restored.cancelled)
        listing, ctx = await self.command('f-events')
        await listing.callback(ctx, include_finished=True)
        self.assertIn('取消済み', message_text(ctx.respond.call_args))

    async def test_cancel_save_failure_keeps_event_running(self):
        event = await self.create()
        command, ctx = await self.command('f-event-cancel')
        with patch.object(self.app, 'save_events', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                await command.callback(ctx, event_id=event.event_id[:8])
        self.assertFalse(event.completed)
        self.assertFalse(event.cancelled)

    async def test_custom_end_controls_completion_and_survives_default_end_time(self):
        event = await self.create(end_after=180)
        event.processed_phases.update(p for p in EventPhase if p is not EventPhase.FINISH)
        runtime = self.app.schedulers[123].runtime
        await advance_event(runtime, event, event.starts_at + timedelta(hours=1))
        self.assertFalse(event.completed)
        await advance_event(runtime, event, event.ends_at)
        self.assertTrue(event.completed)

    async def test_per_event_formation_changes_factory_without_changing_other_events(self):
        first = await self.create()
        second = await self.create()
        role = Mock(id=99, managed=False)
        role.name, role.guild = '専用ロール', self.guild
        role.is_default.return_value = False
        self.roles[99] = role
        command, ctx = await self.command('f-event-role')
        await command.callback(ctx, event_id=first.event_id[:8], role=role, count=2)
        self.assertIn('専用ロール を 2人', message_text(ctx.respond.await_args))
        self.assertEqual(first.definition.formation, {10: 1, 99: 2})
        self.assertEqual(second.definition.formation, {10: 1})
        participants = [Participant(SimpleNamespace(id=i, mention=str(i), display_name=str(i)), {r})
                        for i, r in enumerate((self.roles[10], role, role), 1)]
        parties = self.app.factories[123].speed(participants, first)
        self.assertEqual(len(parties), 1)
        self.assertEqual(parties[0].membersNum(), 3)
        self.assertEqual(len(parties[0].members[role]), 2)
        self.assertEqual(self.app.states[123].ROLES[self.roles[10]].count, 1)

        configured_role = self.roles[10]
        configured_role.guild = self.guild
        configured_role.managed = False
        configured_role.is_default.return_value = False
        await command.callback(ctx, event_id=first.event_id[:8], role=configured_role, count=1)
        self.assertIn('emoji10 を 1人', message_text(ctx.respond.await_args))

        listing, ctx = await self.command('f-events')
        state = self.app.states[123]
        emoji = discord.PartialEmoji(name='healer', id=1234567890123456789)
        state.ROLES[self.roles[10]].emoji = emoji
        await listing.callback(ctx)
        self.assertIn(f'編成: {emoji}×1, 専用ロール×2', message_text(ctx.respond.await_args))

        restored = await self.restart()
        self.assertEqual(next(e for e in restored if e.event_id == first.event_id).definition.formation, {10: 1, 99: 2})

    async def test_restore_formed_party_members_guests_and_controls(self):
        event = await self.create(channel=self.channels[9])
        user = self.guild.get_member(100)
        party = LightParty(1, [Participant(user, {self.roles[10]}), Guest()],
                           context=self.app.party_context(self.app.states[123], event))
        party.message, party.threadControlMessage = self.message(55), self.message(56)
        event.parties = [party]
        speed = SpeedParty(2, {self.roles[10]: 2}, context=party.context)
        speed.addMember(Participant(user, {self.roles[10]}), self.roles[10])
        speed.message = self.message(58)
        event.parties.append(speed)
        event.formation_message = self.message(57)
        event.processed_phases.update([EventPhase.RECRUITING, EventPhase.FORMATION])
        messages = {m.id: m for m in (party.message, party.threadControlMessage, event.formation_message, speed.message)}
        self.channels[9].fetch_message.side_effect = lambda mid: messages[mid]
        self.app.save_events()
        restored, = await self.restart()
        self.assertIsNone(restored.error)
        self.assertEqual(restored.parties[0].membersNum(), 2)
        self.assertIsInstance(restored.parties[0].members[1], Guest)
        self.assertEqual(restored.parties[0].members[0].id, 100)
        self.assertEqual(restored.parties[1].membersNum(), 1)
        self.assertIsNone(restored.parties[1].members[self.roles[10]][1])
        self.assertIs(party.threadControlMessage.edit.call_args.kwargs['view'].context.event, restored)
        self.channels[9].send.assert_not_awaited()

    async def test_interrupted_phase_is_suspended_instead_of_replayed(self):
        event = await self.create()
        event.phase_in_progress = EventPhase.RECRUITING
        self.app.save_events()
        restored, = await self.restart()
        self.assertEqual(restored.failed_phase, EventPhase.RECRUITING)
        await advance_event(self.app.schedulers[123].runtime, restored,
                            restored.starts_at - timedelta(minutes=20))
        self.channels[1].send.assert_not_awaited()

    async def test_configured_force_ids_scrape_and_generate_only_matching_persistent_events(self):
        configs = json.loads(self.config.read_text(encoding='utf-8'))
        configs[0]['force_ids'] = [2]
        self.config.write_text(json.dumps(configs), encoding='utf-8')
        await self.app.fetch()
        entries = [DefenseScheduleEntry(self.now + timedelta(hours=2), 2, False),
                   DefenseScheduleEntry(self.now + timedelta(hours=3), 3, False),
                   DefenseScheduleEntry(self.now + timedelta(hours=4), 19, True)]
        with patch('party_bot.main.getTable', return_value=entries) as scrape:
            await self.app.schedulers[123].refresh(self.now)
        scrape.assert_called_once()
        event, = self.app.states[123].events
        self.assertEqual(event.definition.force_id, 2)
        self.assertTrue(event.persistent)
        self.assertTrue(event.scheduled)
        await self.app.schedulers[123].discord_events._task
        self.guild.create_scheduled_event.assert_awaited_once()
        fields = self.guild.create_scheduled_event.await_args.kwargs
        remote = SimpleNamespace(id=1234, creator_id=self.guild.me.id,
                                 status=discord.ScheduledEventStatus.scheduled, **fields,
                                 edit=AsyncMock(), delete=AsyncMock())
        self.guild.fetch_scheduled_events.return_value = [remote]
        restored, = await self.restart()
        self.assertEqual(restored.event_id, event.event_id)
        self.app.states[123].sync_schedule(entries, self.now)
        await self.app.schedulers[123].discord_events._task
        self.guild.create_scheduled_event.assert_awaited_once()
        remote.edit.assert_not_awaited()
        self.assertEqual(len(self.app.states[123].events), 1)
        cancel, ctx = await self.command('f-event-cancel')
        await cancel.callback(ctx, event_id=restored.event_id[:8])
        await self.app.schedulers[123].discord_events._task
        remote.delete.assert_awaited_once()
        self.app.states[123].sync_schedule(entries, self.now)
        self.assertEqual(len(self.app.states[123].events), 1)
        self.assertTrue(self.app.states[123].events[0].cancelled)

    async def test_timetable_publishes_existing_automatic_events_after_upgrade(self):
        configs = json.loads(self.config.read_text(encoding="utf-8"))
        configs[0]["force_ids"] = [2]
        self.config.write_text(json.dumps(configs), encoding="utf-8")
        starts_at = self.now + timedelta(hours=2)
        future = {"id": "d" * 32, "title": "保存済みの自動募集", "starts_at": starts_at.isoformat(),
                  "color": 0x445566, "scheduled": True, "force_id": 2, "publish_to_discord": False}
        path = self.app.event_store.path
        path.write_text(json.dumps({"123": [future]}), encoding="utf-8")
        command, ctx = await self.command('f-timetable')
        entry = DefenseScheduleEntry(starts_at, 2, False)

        with patch('party_bot.main.getTable', return_value=[entry]):
            await command.callback(ctx)
        await self.app.schedulers[123].discord_events._task

        self.guild.create_scheduled_event.assert_awaited_once()
        description = self.guild.create_scheduled_event.await_args.kwargs["description"]
        self.assertIn(f"募集インスタンスID: {future['id']}", description.splitlines())
        saved, = json.loads(path.read_text(encoding="utf-8"))["123"]
        self.assertEqual(saved["id"], future["id"])
        self.assertTrue(saved["publish_to_discord"])

    async def test_editing_automatic_event_keeps_original_schedule_identity(self):
        await self.app.fetch()
        state = self.app.states[123]
        state.selected_force_ids = {2}
        entries = [DefenseScheduleEntry(self.now + timedelta(hours=2), 2, False)]
        state.sync_schedule(entries, self.now)
        event, = state.events
        await self.app.schedulers[123].discord_events._task
        remote = SimpleNamespace(id=1234, creator_id=self.guild.me.id, edit=AsyncMock(),
                                 status=discord.ScheduledEventStatus.scheduled,
                                 **self.guild.create_scheduled_event.await_args.kwargs)
        self.guild.fetch_scheduled_events.return_value = [remote]
        command, ctx = await self.command('f-event-edit')
        await command.callback(ctx, event_id=event.event_id[:8], starts_at='2030-01-01 16:00',
                               recruit_before=45, create_feedback_threads=True)
        state.sync_schedule(entries, self.now)
        await self.app.schedulers[123].discord_events._task
        remote.edit.assert_awaited_once_with(
            start_time=remote.start_time + timedelta(hours=2),
            end_time=remote.end_time + timedelta(hours=2),
            description=(
                '日時\n'
                '募集開始: 2030-01-01 15:15\n'
                '募集終了: 2030-01-01 15:50\n'
                '開始: 2030-01-01 16:00\n'
                '終了: 2030-01-01 17:00\n\n'
                '編成\n'
                'emoji10: 1人\n\n'
                f'募集インスタンスID: {event.event_id}'
            ))
        self.assertEqual(state.events, [event])
        self.assertEqual(event.starts_at.hour, 16)
        self.assertEqual(event.schedule_key[0].hour, 14)
        self.assertTrue(event.definition.create_feedback_threads)
        state.sync_schedule([], self.now + timedelta(hours=4))
        self.assertEqual(state.events, [event])

    async def test_discord_event_description_updates_when_formation_changes(self):
        event = await self.create()
        sync = self.app.schedulers[123].discord_events
        await sync._task
        fields = self.guild.create_scheduled_event.await_args.kwargs
        remote = SimpleNamespace(id=1234, creator_id=self.guild.me.id, edit=AsyncMock(),
                                 status=discord.ScheduledEventStatus.scheduled, **fields)
        self.guild.fetch_scheduled_events.return_value = [remote]
        role = self.roles[40]
        role.guild = self.guild
        role.is_default.return_value = False
        role.managed = False

        command, ctx = await self.command('f-event-role')
        await command.callback(ctx, event_id=event.event_id, role=role, count=2)
        self.assertTrue(await sync._task)

        self.assertEqual(event.definition.formation, {10: 1, 40: 2})
        remote.edit.assert_awaited_once_with(
            description=fields['description'].replace('emoji10: 1人', 'emoji10: 1人\nrole40: 2人'))
        self.guild.create_scheduled_event.assert_awaited_once()

    async def test_discord_registration_recovers_after_lost_create_response(self):
        async def create_then_time_out(**fields):
            remote = SimpleNamespace(id=1234, creator_id=self.guild.me.id, edit=AsyncMock(),
                                     status=discord.ScheduledEventStatus.scheduled, **fields)
            self.guild.fetch_scheduled_events.return_value = [remote]
            raise TimeoutError

        self.guild.create_scheduled_event.side_effect = create_then_time_out
        with self.assertLogs(level='ERROR'):
            event = await self.create()
            sync = self.app.schedulers[123].discord_events
            await sync._task
        self.assertTrue(event.persistent)
        self.assertFalse(event.failed_phase)
        with patch('party_bot.services.discord_events.monotonic', return_value=sync._retry_at + 1):
            sync.request_sync()
            await sync._task
        self.guild.create_scheduled_event.assert_awaited_once()
        self.guild.fetch_scheduled_events.return_value[0].edit.assert_not_awaited()

    async def test_discord_registration_waits_for_guild_event_capacity(self):
        events = [SimpleNamespace(id=index, description=None, status=discord.ScheduledEventStatus.scheduled)
                  for index in range(100)]
        self.guild.fetch_scheduled_events.return_value = events
        await self.create()
        sync = self.app.schedulers[123].discord_events
        await sync._task
        self.guild.create_scheduled_event.assert_not_awaited()
        command, ctx = await self.command('f-discord-event-sync')
        await command.callback(ctx)
        self.assertIn('1件が登録待ち', message_text(ctx.respond.call_args))
        events.pop()
        with patch('party_bot.services.discord_events.monotonic', return_value=sync._retry_at + 1):
            sync.request_sync()
            await sync._task
        self.guild.create_scheduled_event.assert_awaited_once()

    async def test_forced_discord_sync_repairs_edited_and_deleted_events(self):
        event = await self.create()
        await self.app.schedulers[123].discord_events._task
        fields = self.guild.create_scheduled_event.await_args.kwargs
        remote = SimpleNamespace(id=1234, creator_id=self.guild.me.id, edit=AsyncMock(),
                                 status=discord.ScheduledEventStatus.scheduled, **fields)
        remote.name = 'Discordで変更'
        remote.description = f'DQX募集ID: {event.event_id}'
        self.guild.fetch_scheduled_events.return_value = [remote]

        command, ctx = await self.command('f-discord-event-sync')
        self.assertTrue(command.default_member_permissions.manage_guild)
        await command.callback(ctx)
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        remote.edit.assert_awaited_once_with(name=event.title, description=fields['description'])
        self.guild.create_scheduled_event.assert_awaited_once()
        self.assertIn('強制同期が完了', message_text(ctx.respond.call_args))

        self.guild.fetch_scheduled_events.return_value = []
        await command.callback(ctx)
        self.assertEqual(self.guild.create_scheduled_event.await_count, 2)
        self.guild.create_scheduled_event.assert_awaited_with(**fields)

    async def test_discord_sync_updates_legacy_active_event_description_and_location(self):
        event = await self.create()
        sync = self.app.schedulers[123].discord_events
        await sync._task
        fields = self.guild.create_scheduled_event.await_args.kwargs
        remote = SimpleNamespace(id=1234, creator_id=self.guild.me.id, edit=AsyncMock(),
                                 status=discord.ScheduledEventStatus.active, **fields)
        remote.start_time -= timedelta(minutes=10)
        remote.description = f'DQX募集ID: {event.event_id}'
        remote.location = discord.ScheduledEventLocation(state=None, value='ドラゴンクエストX')
        self.guild.fetch_scheduled_events.return_value = [remote]

        self.assertTrue((await sync.force_sync()).complete)

        remote.edit.assert_awaited_once_with(description=fields['description'], location=fields['location'])
        self.guild.create_scheduled_event.assert_awaited_once()

    async def test_forced_discord_sync_enrolls_only_future_legacy_events(self):
        future = {"id": "a" * 32, "title": "既存の募集", "starts_at": "2030-01-02T21:00:00"}
        completed = {"id": "b" * 32, "title": "取消済みの募集", "starts_at": "2030-01-03T21:00:00",
                     "cancelled": True, "completed": True}
        past = {"id": "c" * 32, "title": "終了した募集", "starts_at": "2020-01-01T21:00:00"}
        path = self.app.event_store.path
        path.write_text(json.dumps({"123": [future, completed, past]}), encoding="utf-8")

        command, ctx = await self.command('f-discord-event-sync')
        await command.callback(ctx)

        self.guild.create_scheduled_event.assert_awaited_once()
        fields = self.guild.create_scheduled_event.await_args.kwargs
        self.assertEqual(fields["name"], future["title"])
        self.assertIn(f"募集インスタンスID: {future['id']}", fields["description"].splitlines())
        self.assertIn('作成 1件', message_text(ctx.respond.call_args))
        saved = json.loads(path.read_text(encoding="utf-8"))["123"]
        self.assertEqual([item["id"] for item in saved if item["publish_to_discord"]], [future["id"]])

    async def test_forced_discord_sync_reports_failure_and_ignores_retry_delay(self):
        command, ctx = await self.command('f-discord-event-sync')
        self.guild.fetch_scheduled_events.side_effect = [TimeoutError(), []]
        with patch('party_bot.services.discord_events.monotonic', return_value=10):
            with self.assertLogs(level='ERROR'):
                await command.callback(ctx)
            self.assertIn('同期を完了できませんでした', message_text(ctx.respond.call_args))
            await command.callback(ctx)
        self.assertIn('強制同期が完了', message_text(ctx.respond.call_args))
        self.assertEqual(self.guild.fetch_scheduled_events.await_count, 2)

    async def test_forced_discord_sync_reports_missing_discord_permission(self):
        self.guild.fetch_scheduled_events.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), {"code": 50013, "message": "Missing Permissions"})
        command, ctx = await self.command('f-discord-event-sync')
        with self.assertLogs(level='ERROR'):
            await command.callback(ctx)
        self.assertIn('Botの「イベントの作成」権限', message_text(ctx.respond.call_args))

    async def test_forced_discord_sync_waits_for_background_sync(self):
        started = asyncio.Event()
        release = asyncio.Event()
        remote_events = []

        async def fetch_events(**_):
            started.set()
            await release.wait()
            return list(remote_events)

        async def create_event(**fields):
            remote_events.append(SimpleNamespace(id=1234, creator_id=self.guild.me.id,
                status=discord.ScheduledEventStatus.scheduled, **fields))

        self.guild.fetch_scheduled_events.side_effect = fetch_events
        self.guild.create_scheduled_event.side_effect = create_event
        await self.create()
        await asyncio.wait_for(started.wait(), timeout=2)
        command, ctx = await self.command('f-discord-event-sync')
        forced = asyncio.create_task(command.callback(ctx))
        try:
            await asyncio.sleep(0)
            self.guild.fetch_scheduled_events.assert_awaited_once()
        finally:
            release.set()
            await forced
        self.assertEqual(self.guild.fetch_scheduled_events.await_count, 2)
        self.guild.create_scheduled_event.assert_awaited_once()

    async def test_store_write_failure_preserves_file_and_rejects_creation(self):
        await self.create()
        await self.app.schedulers[123].discord_events._task
        before = self.app.event_store.path.read_bytes()
        state = self.app.states[123]
        with patch('party_bot.services.event_store.Path.replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.app.create_event(state, EventDefinition(title='失敗', starts_at=datetime(2030, 1, 3)))
        self.assertEqual(len(state.events), 1)
        self.assertEqual(self.app.event_store.path.read_bytes(), before)
        self.guild.create_scheduled_event.assert_awaited_once()

    async def test_config_selection_is_authoritative_and_all_force_slots_can_be_enabled(self):
        configs = json.loads(self.config.read_text(encoding='utf-8'))
        configs[0]['force_ids'] = [0]
        self.config.write_text(json.dumps(configs), encoding='utf-8')
        select, ctx = await self.command('f-force')
        await select.callback(ctx, force_id=2)
        state = self.app.states[123]
        self.assertEqual(state.selected_force_ids, {None})
        state.sync_schedule([DefenseScheduleEntry(self.now + timedelta(hours=2), 19, True),
                             DefenseScheduleEntry(self.now + timedelta(hours=3), 2, False)], self.now)
        self.assertEqual(len(state.events), 1)
        self.assertIsNone(state.events[0].definition.force_id)
        self.assertIn('force_ids', message_text(ctx.respond.call_args))

    async def test_mutation_checkpoint_and_unavailable_guild_records_survive_save(self):
        event = await self.create()
        self.app.event_store.records['999'] = []
        async with event.mutation():
            event.recruiting_members.append(self.guild.get_member(100))
        saved = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))
        self.assertEqual(saved['123'][0]['recruiting_members'], [100])
        self.assertIn('999', saved)

    async def test_event_list_buttons_change_pages_and_keep_finished_filter(self):
        events = sorted([await self.create() for _ in range(5)], key=lambda event: event.event_id)
        listing, ctx = await self.command('f-events')
        events[-1].completed = True
        await listing.callback(ctx)
        initial = ctx.respond.await_args
        self.assertTrue(initial.kwargs['ephemeral'])
        self.assertEqual(initial.kwargs['view'].page_number.label, '1/2')

        await listing.callback(ctx, page=2, include_finished=True)
        initial = ctx.respond.await_args
        view = initial.kwargs['view']
        row, = view.to_components()
        self.assertEqual([button['label'] for button in row['components']], ['<', '2/3', '>'])
        self.assertEqual([button.disabled for button in view.children], [False, True, False])
        self.assertEqual(len(initial.kwargs['embeds']), 2)
        self.assertIn(events[2].event_id[:8], message_text(initial))

        response = SimpleNamespace(edit_message=AsyncMock())
        interaction = SimpleNamespace(response=response)
        await view.next_page.callback(interaction)
        last_page = response.edit_message.await_args
        self.assertIs(last_page.kwargs['view'], view)
        self.assertEqual(view.page_number.label, '3/3')
        self.assertEqual([button.disabled for button in view.children], [False, True, True])
        self.assertEqual(len(last_page.kwargs['embeds']), 1)
        self.assertIn(events[4].event_id[:8], message_text(last_page))

        await view.previous_page.callback(interaction)
        self.assertEqual(view.page_number.label, '2/3')
        self.assertEqual(message_text(response.edit_message.await_args), message_text(initial))
        await view.previous_page.callback(interaction)
        self.assertEqual(view.page_number.label, '1/3')
        self.assertEqual([button.disabled for button in view.children], [True, True, False])
        self.assertIn(events[0].event_id[:8], message_text(response.edit_message.await_args))

    async def test_event_list_handles_empty_results_and_invalid_page(self):
        listing, ctx = await self.command('f-events')
        await listing.callback(ctx)
        initial = ctx.respond.await_args
        view = initial.kwargs['view']
        self.assertEqual(view.page_number.label, '1/1')
        self.assertTrue(all(button.disabled for button in view.children))
        self.assertIn('イベントはありません', message_text(initial))

        await listing.callback(ctx, page=2)
        self.assertEqual(message_text(ctx.respond.await_args), 'ページは1〜1を指定してください')

    async def test_event_list_keeps_emoji_markup_whole_in_long_formations(self):
        event = await self.create()
        listing, ctx = await self.command('f-events')
        state = self.app.states[123]
        emoji = discord.PartialEmoji(name='formation_role', id=1234567890123456789, animated=True)
        for role_id in range(100, 140):
            role = self.roles[role_id] = Mock(id=role_id)
            role.name = f'role{role_id}'
            state.ROLES[role] = RoleInfo(emoji, role.name, 1)
        event.definition.formation = dict.fromkeys(range(100, 140), 1)

        await listing.callback(ctx)

        description = message_text(ctx.respond.await_args)
        summary = description.split('編成: ', 1)[1]
        entries = summary.split(', ')
        self.assertGreater(len(entries), 1)
        self.assertLess(len(entries), 40)
        self.assertEqual(entries[-1], '…')
        self.assertTrue(all(entry == f'{emoji}×1' for entry in entries[:-1]))

    async def test_event_commands_accept_discord_role_override(self):
        event = await self.create()
        for name, kwargs in [('f-events', {}), ('f-event-edit', {'event_id': event.event_id, 'title': '不可'}),
                             ('f-event-role', {'event_id': event.event_id, 'role': self.roles[10], 'count': 2}),
                             ('f-event-cancel', {'event_id': event.event_id})]:
            command, ctx = await self.command(name)
            ctx.author.guild_permissions.manage_guild = False
            await command.callback(ctx, **kwargs)
            ctx.respond.assert_awaited()
        self.assertEqual(event.title, '不可')
        self.assertTrue(event.completed)

    async def test_missing_discord_message_restores_as_suspended_without_losing_reference(self):
        event = await self.create()
        event.recruiting_message = self.message(55)
        self.app.save_events()
        self.channels[9].fetch_message.side_effect = ValueError('deleted')
        with self.assertLogs(level='ERROR'):
            restored, = await self.restart()
        self.assertIsNotNone(restored.failed_phase)
        self.app.save_events()
        saved = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))['123'][0]
        self.assertEqual(saved['recruiting_message']['message'], 55)
        self.assertIn('復元に失敗', saved['error'])

    async def test_custom_end_is_used_for_formation_control_lifetime(self):
        event = await self.create(channel=self.channels[9], end_after=180)
        event.recruiting_message = self.message(55)
        self.channels[9].fetch_message.return_value = event.recruiting_message
        self.channels[9].send.return_value = self.message(56)
        self.guild.chunk = AsyncMock()
        event.processed_phases.update([EventPhase.RECRUITING, EventPhase.REMINDER])
        now = event.starts_at - timedelta(minutes=10)
        await advance_event(self.app.schedulers[123].runtime, event, now)
        self.assertIsNone(event.error)
        view = self.channels[9].send.call_args.kwargs['view']
        self.assertEqual(view.duration, (event.ends_at - now).total_seconds())
        self.channels[1].send.assert_not_awaited()

    async def test_event_specific_role_can_join_without_default_formation_role(self):
        from party_bot.ui.reactions import handle_reaction

        event = await self.create()
        role = Mock(id=99)
        role.name = 'イベント専用'
        self.roles[99] = role
        event.definition.formation = {99: 1}
        event.recruiting_message = self.message(55)
        event.recruiting_message.guild = self.guild
        event.recruitment_template = '募集 {count}'
        user = SimpleNamespace(id=100, display_name='参加者', roles=[self.roles[20], role])
        reaction = SimpleNamespace(message=event.recruiting_message,
                                   emoji=self.app.states[123].RECRUITING_EMOJI)
        with patch('party_bot.ui.reactions.now_jst', return_value=event.starts_at - timedelta(minutes=20)):
            await handle_reaction(self.app, reaction, user)
        self.assertEqual(event.recruiting_members, [user])
        saved = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))['123'][0]
        self.assertEqual(saved['recruiting_members'], [100])

    async def test_posted_event_keeps_its_channel_when_default_channel_changes(self):
        event = await self.create()
        state = self.app.states[123]
        event.recruiting_message = self.message(55, channel_id=1)
        state.PARTY_CH = self.channels[9]
        self.assertIs(event.channel(state), self.channels[1])

    async def test_relative_times_are_saved_and_move_with_start_time(self):
        event = await self.create(recruit_before=90, formation_before=20, remind_before=30, end_after=120)
        self.assertEqual(event.recruit_at, datetime(2030, 1, 2, 19, 30))
        self.assertEqual(event.remind_at, datetime(2030, 1, 2, 20, 30))
        edit, ctx = await self.command('f-event-edit')
        await edit.callback(ctx, event_id=event.event_id, starts_at='2030-01-03 22:00')
        restored, = await self.restart()
        self.assertEqual(restored.recruit_at, datetime(2030, 1, 3, 20, 30))
        self.assertEqual(restored.remind_at, datetime(2030, 1, 3, 21, 30))
        self.assertEqual(restored.ends_at, datetime(2030, 1, 4))
        self.assertEqual(restored.formation_at, datetime(2030, 1, 3, 21, 40))

    async def test_recruitment_and_reminder_run_once_at_relative_boundaries(self):
        event = await self.create(recruit_before=90, remind_before=30)
        self.channels[1].send.return_value = self.message(55, channel_id=1)
        runtime = self.app.schedulers[123].runtime
        await advance_event(runtime, event, event.recruit_at - timedelta(seconds=1))
        self.channels[1].send.assert_not_awaited()
        await advance_event(runtime, event, event.recruit_at)
        await advance_event(runtime, event, event.remind_at - timedelta(seconds=1))
        self.assertEqual(self.channels[1].send.await_count, 1)
        await advance_event(runtime, event, event.remind_at)
        await advance_event(runtime, event, event.remind_at + timedelta(seconds=1))
        self.assertEqual(self.channels[1].send.await_count, 2)
        self.assertIn('開始 01/02 21:00', message_text(self.channels[1].send.call_args))
        self.assertIn('編成 20:50', message_text(self.channels[1].send.call_args))

    async def test_formation_offset_edit_preserves_other_events_and_validates_order(self):
        event = await self.create()
        other = await self.create()
        edit, ctx = await self.command('f-event-edit')
        await edit.callback(ctx, event_id=event.event_id, formation_before=5)
        self.assertEqual(event.formation_at, event.starts_at - timedelta(minutes=5))
        self.assertEqual(other.definition.formation_before, 10)
        await edit.callback(ctx, event_id=event.event_id, formation_before=30)
        self.assertEqual(event.definition.formation_before, 5)
        restored = await self.restart()
        self.assertEqual(next(e for e in restored if e.event_id == event.event_id).definition.formation_before, 5)

    async def test_reminder_defaults_to_disabled_and_can_be_enabled_then_removed(self):
        event = await self.create()
        self.assertIsNone(event.remind_at)
        self.assertNotIn(EventPhase.REMINDER, event.due_phases(event.starts_at))
        edit, ctx = await self.command('f-event-edit')
        await edit.callback(ctx, event_id=event.event_id, remind_before=20)
        self.assertEqual(event.remind_at, event.starts_at - timedelta(minutes=20))
        await edit.callback(ctx, event_id=event.event_id, remind_before=0)
        restored, = await self.restart()
        self.assertIsNone(restored.remind_at)
        self.channels[1].send.return_value = self.message(55, channel_id=1)
        runtime = self.app.schedulers[123].runtime
        await advance_event(runtime, restored, restored.recruit_at)
        await advance_event(runtime, restored, restored.starts_at - timedelta(minutes=11))
        self.assertEqual(self.channels[1].send.await_count, 1)

    async def test_invalid_relative_times_do_not_create_event(self):
        create, ctx = await self.command('f-formation')
        for options in ({'recruit_before': 10}, {'recruit_before': 15, 'remind_before': 20},
                        {'remind_before': 10}, {'remind_before': -1}, {'end_after': 0},
                        {'recruit_before': 525601}, {'formation_before': -1}, {'formation_before': 525601},
                        {'formation_before': 30}, {'formation_before': 20, 'remind_before': 20}):
            with self.subTest(options=options):
                await create.callback(ctx, title='周回', starts_at='2030-01-02 21:00', **options)
                self.assertEqual(self.app.states[123].events, [])

    async def test_edit_and_role_changes_use_configured_recruitment_boundary(self):
        event = await self.create(recruit_before=90)
        edit, ctx = await self.command('f-event-edit')
        with patch('party_bot.commands.now_jst', return_value=event.starts_at - timedelta(minutes=60)):
            await edit.callback(ctx, event_id=event.event_id, title='不可')
        self.assertEqual(event.title, '周回')
        self.assertIn('募集開始前', message_text(ctx.respond.call_args))
        event.definition.recruit_before = 20
        with patch('party_bot.commands.now_jst', return_value=event.starts_at - timedelta(minutes=25)):
            await edit.callback(ctx, event_id=event.event_id, title='変更可')
        self.assertEqual(event.title, '変更可')

    async def test_relative_recruitment_window_applies_to_reactions_and_buttons(self):
        from party_bot.ui.reactions import handle_reaction
        from party_bot.ui.views import RecruitView

        event = await self.create(recruit_before=90)
        state = self.app.states[123]
        event.recruiting_message = self.message(55)
        event.recruiting_message.guild = self.guild
        event.recruitment_template = '募集 {count}'
        user = SimpleNamespace(id=100, display_name='参加者', roles=[self.roles[20], self.roles[10]])
        now = event.starts_at - timedelta(minutes=60)
        reaction = SimpleNamespace(message=event.recruiting_message, emoji=state.RECRUITING_EMOJI)
        with patch('party_bot.ui.reactions.now_jst', return_value=now):
            await handle_reaction(self.app, reaction, user)
        self.assertEqual(event.recruiting_members, [user])
        view = RecruitView('募集', context=self.app.view_context(state, event))
        interaction = SimpleNamespace(user=user, response=SimpleNamespace(send_message=AsyncMock()))
        with patch('party_bot.ui.views.now_jst', return_value=now):
            self.assertTrue(await view.recruitment_open(interaction))
        with patch('party_bot.ui.views.now_jst', return_value=event.recruit_at - timedelta(seconds=1)):
            self.assertFalse(await view.recruitment_open(interaction))

    async def test_legacy_absolute_end_is_migrated_to_relative_duration(self):
        event = await self.create()
        data = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))
        saved = data['123'][0]
        for key in ('recruit_before', 'remind_before', 'end_after', 'formation_before', 'create_feedback_threads'):
            saved.pop(key)
        saved['ends_at'] = '2030-01-02T23:00:00'
        self.app.event_store.path.write_text(json.dumps(data), encoding='utf-8')
        restored, = await self.restart()
        self.assertEqual(restored.definition.end_after, 120)
        self.assertEqual(restored.definition.remind_before, 15)
        self.assertEqual(restored.definition.recruit_before, 30)
        self.assertEqual(restored.definition.formation_before, 10)
        self.assertFalse(restored.definition.create_feedback_threads)
        self.assertEqual(restored.ends_at, datetime(2030, 1, 2, 23))

    async def test_light_capacity_can_be_created_edited_and_restored(self):
        event = await self.create(light_party_limit=3)
        other = await self.create()
        edit, ctx = await self.command('f-event-edit')
        await edit.callback(ctx, event_id=event.event_id[:8], light_party_limit=6)
        self.assertEqual(event.definition.light_party_limit, 6)
        self.assertEqual(other.definition.light_party_limit, 4)
        restored = await self.restart()
        self.assertEqual(next(e for e in restored if e.event_id == event.event_id).definition.light_party_limit, 6)
        listing, ctx = await self.command('f-events')
        await listing.callback(ctx)
        self.assertIn('定員: 6人', message_text(ctx.respond.call_args))

    async def test_invalid_light_capacity_is_rejected_without_creating_or_changing_events(self):
        create, ctx = await self.command('f-formation')
        for limit in (0, -1, 100):
            await create.callback(ctx, title='周回', starts_at='2030-01-02 21:00', light_party_limit=limit)
            self.assertEqual(self.app.states[123].events, [])
        event = await self.create(light_party_limit=3)
        edit, ctx = await self.command('f-event-edit')
        await edit.callback(ctx, event_id=event.event_id, light_party_limit=0)
        self.assertEqual(event.definition.light_party_limit, 3)

    async def test_light_formation_groups_use_each_events_capacity(self):
        first = await self.create(light_party_limit=3)
        second = await self.create(light_party_limit=6)
        participants = [Participant(self.guild.get_member(i), {self.roles[10]}) for i in range(7)]
        factory = self.app.factories[123]
        for event, count in ((first, 3), (second, 2)):
            with self.subTest(capacity=event.definition.light_party_limit):
                parties = factory.light(participants, 0, event)
                self.assertEqual(len(parties), count)
                self.assertEqual(sum(p.membersNum() for p in parties), 7)
                self.assertTrue(all(p.limit == event.definition.light_party_limit for p in parties))
                self.assertTrue(all(p.membersNum() <= p.limit for p in parties))

    async def test_automatic_join_uses_capacity_and_includes_pending_requests(self):
        event = await self.create(light_party_limit=6)
        state = self.app.states[123]
        party = LightParty(1, [Guest()] * 4, context=self.app.party_context(state, event))
        party.joinRequest = AsyncMock()
        party.joins = {object(): object()}
        event.parties = [party]
        user = self.guild.get_member(100)
        factory = self.app.factories[123]
        await factory.auto_join(user, event)
        party.joinRequest.assert_awaited_once_with(user)
        party.joins[object()] = object()
        with patch.object(factory, 'create', new_callable=AsyncMock) as create:
            await factory.auto_join(user, event)
            create.assert_awaited_once_with(user, event=event)

    async def test_formed_party_restores_capacity_above_four(self):
        event = await self.create(light_party_limit=6)
        party = LightParty(1, [Guest()] * 5, context=self.app.party_context(self.app.states[123], event))
        event.parties = [party]
        self.app.save_events()
        restored, = await self.restart()
        self.assertEqual(restored.parties[0].limit, 6)
        self.assertEqual(restored.parties[0].membersNum(), 5)

    async def test_old_saved_events_default_to_four_member_light_parties(self):
        await self.create()
        data = json.loads(self.app.event_store.path.read_text(encoding='utf-8'))
        data['123'][0].pop('light_party_limit')
        self.app.event_store.path.write_text(json.dumps(data), encoding='utf-8')
        restored, = await self.restart()
        party = LightParty(1, context=self.app.party_context(self.app.states[123], restored))
        self.assertEqual(party.limit, 4)

    async def test_first_participation_removes_only_bot_reaction(self):
        from party_bot.ui.reactions import handle_reaction

        event = await self.create()
        state = self.app.states[123]
        message = self.message(55)
        message.guild = self.guild
        event.recruiting_message = message
        event.recruitment_template = '募集 {count}'
        user = SimpleNamespace(id=100, display_name='参加者', roles=[self.roles[20], self.roles[10]])
        reaction = SimpleNamespace(message=message, emoji=state.RECRUITING_EMOJI)
        message.channel.fetch_message.return_value = SimpleNamespace(
            reactions=[SimpleNamespace(emoji=reaction.emoji, me=True, count=2)],
            remove_reaction=message.remove_reaction)
        with patch('party_bot.ui.reactions.now_jst', return_value=event.recruit_at):
            await handle_reaction(self.app, reaction, user)
            await handle_reaction(self.app, reaction, self.client.user, remove=True)
        message.remove_reaction.assert_awaited_once_with(reaction.emoji, self.client.user)
        self.assertEqual(event.recruiting_members, [user])
        self.assertIn('1', message_text(message.edit.call_args))

    async def test_party_join_request_removes_bot_reaction_once(self):
        from party_bot.ui.reactions import handle_reaction

        event = await self.create()
        state = self.app.states[123]
        party = LightParty(1, context=self.app.party_context(state, event))
        party.message = self.message(55)
        party.message.guild = self.guild
        party.joinRequest = AsyncMock(return_value=True)
        event.parties = [party]
        user = SimpleNamespace(id=100, roles=[self.roles[20], self.roles[10]])
        reaction = SimpleNamespace(emoji=state.RECRUITING_EMOJI, me=True, count=2, message=party.message)
        party.message.channel.fetch_message.return_value = party.message
        party.message.reactions = [reaction]
        await handle_reaction(self.app, reaction, user)
        party.joinRequest.assert_awaited_once_with(user)
        party.message.remove_reaction.assert_awaited_once_with(reaction.emoji, self.client.user)
        party.joinRequest.return_value = False
        reaction.me, reaction.count = False, 1
        await handle_reaction(self.app, reaction, user)
        party.message.remove_reaction.assert_awaited_once_with(reaction.emoji, self.client.user)

    async def test_unauthorized_participation_keeps_bot_reaction(self):
        from party_bot.ui.reactions import handle_reaction

        event = await self.create()
        state = self.app.states[123]
        event.recruiting_message = self.message(55)
        event.recruiting_message.guild = self.guild
        user = SimpleNamespace(id=100, roles=[])
        reaction = SimpleNamespace(message=event.recruiting_message, emoji=state.RECRUITING_EMOJI, me=True)
        with patch('party_bot.ui.reactions.now_jst', return_value=event.recruit_at):
            await handle_reaction(self.app, reaction, user)
        event.recruiting_message.remove_reaction.assert_awaited_once_with(state.RECRUITING_EMOJI, user)
        self.assertEqual(event.recruiting_members, [])

    async def test_template_save_select_restore_and_changes_are_independent(self):
        original = await self.create(light_party_limit=6)
        original.definition.formation = {10: 2, 30: 1}
        save, ctx = await self.command('f-template-save')
        await save.callback(ctx, name='周回用', event_id=original.event_id[:8])
        created = await self.create(template='周回用')
        overridden = await self.create(template='周回用', light_party_limit=3)
        self.assertEqual(created.definition.formation, {10: 2, 30: 1})
        self.assertEqual(created.definition.light_party_limit, 6)
        self.assertEqual(overridden.definition.light_party_limit, 3)
        original.definition.formation[10] = 5
        await save.callback(ctx, name='周回用', event_id=original.event_id[:8])
        self.assertEqual(created.definition.formation[10], 2)
        delete, ctx = await self.command('f-template-delete')
        await delete.callback(ctx, name='周回用')
        self.assertEqual(created.definition.formation, {10: 2, 30: 1})
        restored = await self.restart()
        self.assertEqual(next(e for e in restored if e.event_id == created.event_id).definition.light_party_limit, 6)
        self.assertEqual(self.app.formation_templates.names(123), [])

    async def test_default_template_survives_restart_and_can_be_selected_from_candidates(self):
        save, ctx = await self.command('f-template-save')
        await save.callback(ctx, name='標準編成')
        await self.restart()
        create, ctx = await self.command('f-formation')
        option = next(option for option in create.options if option.name == 'template')
        choices = await option.autocomplete(SimpleNamespace(interaction=SimpleNamespace(guild=self.guild), value='標準'))
        self.assertEqual(choices, ['標準編成'])
        event = await self.create(template='標準編成')
        self.assertEqual(event.definition.formation, {10: 1})
        listing, ctx = await self.command('f-templates')
        await listing.callback(ctx)
        self.assertIn('標準編成', message_text(ctx.respond.call_args))
        self.assertIn('定員 4人', message_text(ctx.respond.call_args))
        self.assertIn('emoji10×1', message_text(ctx.respond.call_args))

    async def test_templates_are_guild_scoped_and_deleted_roles_block_creation(self):
        from party_bot.services.formation_templates import FormationTemplate

        await self.command('f-formation')
        self.app.formation_templates.save(999, FormationTemplate('他サーバー', {10: 1}))
        create, ctx = await self.command('f-formation')
        await create.callback(ctx, title='不可', starts_at='2030-01-02 21:00', template='他サーバー')
        self.assertEqual(self.app.states[123].events, [])
        choices = next(option for option in create.options if option.name == 'template').autocomplete
        self.assertEqual(await choices(SimpleNamespace(interaction=SimpleNamespace(guild=self.guild), value='')), [])
        self.app.formation_templates.save(123, FormationTemplate('削除済み', {999: 1}))
        await create.callback(ctx, title='不可', starts_at='2030-01-02 21:00', template='削除済み')
        self.assertIn('ロールが見つかりません', message_text(ctx.respond.call_args))
        self.assertEqual(self.app.states[123].events, [])
        listing, ctx = await self.command('f-templates')
        await listing.callback(ctx)
        self.assertIn('削除済みロール×1', message_text(ctx.respond.await_args))

    async def test_template_write_failure_preserves_existing_template(self):
        from party_bot.services.formation_templates import FormationTemplate

        save, ctx = await self.command('f-template-save')
        await save.callback(ctx, name='標準')
        before = self.app.formation_templates.path.read_bytes()
        with patch('party_bot.services.formation_templates.Path.replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.app.formation_templates.save(123, FormationTemplate('標準', {10: 8}, 6))
        self.assertEqual(self.app.formation_templates.get(123, '標準').formation, {10: 1})
        self.assertEqual(self.app.formation_templates.path.read_bytes(), before)

    async def test_template_commands_accept_discord_role_override_and_reject_empty_names(self):
        for command_name, args in [('f-template-save', {'name': '標準'}), ('f-templates', {}),
                                   ('f-template-delete', {'name': '標準'})]:
            command, ctx = await self.command(command_name)
            ctx.author.guild_permissions.manage_guild = False
            await command.callback(ctx, **args)
            ctx.respond.assert_awaited()
        self.assertEqual(self.app.formation_templates.names(123), [])
        save, ctx = await self.command('f-template-save')
        await save.callback(ctx, name=' ')
        self.assertEqual(self.app.formation_templates.names(123), [])

    async def test_legacy_event_color_is_saved_on_restore_and_survives_another_restart(self):
        event = await self.create()
        path = self.app.event_store.path
        data = json.loads(path.read_text(encoding='utf-8'))
        del data['123'][0]['color']
        path.write_text(json.dumps(data), encoding='utf-8')
        restored, = await self.restart()
        color = restored.color
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['123'][0]['color'], color)
        again, = await self.restart()
        self.assertEqual(again.event_id, event.event_id)
        self.assertEqual(again.color, color)
