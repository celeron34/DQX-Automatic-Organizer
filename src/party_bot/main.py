"""Party Bot lifecycle and dependency wiring; importing does not start a Bot."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import timedelta
from pathlib import Path
import subprocess
import sys

import discord
from discord.ext import tasks
from bot_common.commands import CommandSyncBot
from bot_common.permissions import CommandRoleStore, install_command_roles

from .commands import (
    AUTO_SCHEDULE_ROLE_KEYS, BOT_ROLE_KEYS, EVENT_ROLE_KEYS, EXPORT_ROLE_KEYS, TEMPLATE_ROLE_KEYS,
    register_slash_commands,
)
from .events.party_event import EventRuntime
from .events.definition import EventPhase, EventDefinition
from .guild import Guild
from .parties.factory import PartyFactory
from .parties.models import PartyContext, RoleInfo, Participant, Guest, LightParty, SpeedParty
from .scheduler import EventScheduler
from .services.defense_schedule import getTable, now_jst
from .services.settings import (PARTY_CHANNEL_SETTINGS, RECRUITMENT_EMOJIS, RECRUITMENT_ROLES,
                                ChannelSetting, ChannelSettingsStore, FeedbackMessageStore, RecruitmentSettingsStore,
                                load_selections, save_selections)
from .services.event_store import EventStore, decode, restore_runtime
from .services.formation_templates import FormationTemplateStore
from .services.auto_schedule import AutoScheduleSettings, AutoScheduleStore
from .services.force_names import ForceNameStore
from .support_utils import (getCompatibleConfigValue, getDirectoryItems,
                            getRecruitingMessageDirectory, recruitMessageReplace,
                            printTraceback, checkRoleRight)
from .ui.reactions import handle_reaction, handle_raw_reaction, search_party
from .ui.views import ViewContext, ApproveView, DummyApproveView, PartyView, FormationTopView


class PartyApplication:
    def __init__(self, client, *, config="IDs.json", data_dir=".", selections="schedules.json",
                 browser_path=None, driver_path=None, cli_args=(), events=None):
        self.client = client
        self.config = Path(config)
        self.data_dir = Path(data_dir)
        self.command_roles = CommandRoleStore(
            self.data_dir / 'party_command_roles.json',
            storage_keys={**AUTO_SCHEDULE_ROLE_KEYS, **BOT_ROLE_KEYS, **EVENT_ROLE_KEYS, **EXPORT_ROLE_KEYS, **TEMPLATE_ROLE_KEYS},
        )
        self.selections_path = Path(selections)
        self.event_store = EventStore(events or self.data_dir / "events.json")
        self.formation_templates = FormationTemplateStore(self.data_dir / "formation_templates.json")
        self.auto_schedule_store = AutoScheduleStore(self.data_dir / "auto_schedules.json")
        self.force_names = ForceNameStore(self.data_dir / "force_names.json")
        self.channel_settings_store = ChannelSettingsStore(self.data_dir / "channel_settings.json")
        self.feedback_message_store = FeedbackMessageStore(self.data_dir / "feedback_messages.json")
        self.recruitment_settings_store = RecruitmentSettingsStore(self.data_dir / "recruitment_settings.json")
        self._restored_guilds = set()
        self._commit_reported = False
        self.browser_path = browser_path
        self.driver_path = driver_path
        self.cli_args = list(cli_args)
        self.states = {}
        self.schedulers = {}
        self.factories = {}
        self.reboot_request = False
        self.schedule_entries = []
        self.schedule_loaded_at = None
        self._schedule_lock = asyncio.Lock()
        self._ready_lock = asyncio.Lock()
        self._rebooting = False
        self._presence_name = ...
        self.loop = tasks.loop(seconds=30)(self.tick)

    async def get_schedule(self):
        async with self._schedule_lock:
            if self.schedule_loaded_at is None or now_jst() - self.schedule_loaded_at > timedelta(minutes=5):
                self.schedule_entries = await asyncio.to_thread(getTable, self.browser_path, self.driver_path)
                self.schedule_loaded_at = now_jst()
            return list(self.schedule_entries)

    def state_for(self, ctx):
        state = self.states.get(getattr(ctx.guild, "id", None))
        if state is None:
            raise ValueError("設定済みのサーバー内で実行してください")
        return state

    def development_channel(self, guild):
        state = self.states.get(guild.id)
        return state.DEV_CH if state is not None else None

    async def fetch(self):
        configs = json.loads(self.config.read_text(encoding="utf-8"))
        selections = load_selections(self.selections_path)
        saved_events = self.event_store.load()
        colors_changed = False
        for info in configs:
            guild_id = info["guildID"]
            if self.client.get_guild(guild_id) is None:
                continue
            state = self.states.get(guild_id)
            if state is None:
                state = self.states[guild_id] = Guild(guild_id, self.client)
                state.selected_force_ids = selections.get(guild_id, set())
            state.force_ids_from_config = "force_ids" in info
            state.force_names = self.force_names.get(guild_id)
            if state.force_ids_from_config:
                force_ids = info["force_ids"]
                if not isinstance(force_ids, list) or any(type(value) is not int or value < 0 for value in force_ids):
                    raise ValueError("force_ids は0以上の兵団IDの配列で指定してください")
                state.selected_force_ids = {None if value == 0 else value for value in force_ids}
            # Update configuration in place: live events and their contexts survive.
            state.GUILD = self.client.get_guild(guild_id)
            state.feedback_message = self.feedback_message_store.get(guild_id)
            channels = info["channels"]
            saved_channels = self.channel_settings_store.get(guild_id)
            for target, (_, attribute) in PARTY_CHANNEL_SETTINGS.items():
                setting = saved_channels.get(target)
                if setting is None:
                    if target == "party-feedback":
                        setting = ChannelSetting(channels.get(target), info.get("party_feedback_tag_id"))
                    elif target == "recruit-log":
                        setting = ChannelSetting(getCompatibleConfigValue(channels, target, "recluit-log"))
                    elif target == "develop":
                        setting = ChannelSetting(channels.get(target))
                    else:
                        setting = ChannelSetting(channels[target])
                channel = self.client.get_channel(setting.channel_id) if attribute and setting.channel_id else None
                state.set_channel(target, setting, channel)
            state.recruitingMessageDirectory = getRecruitingMessageDirectory(
                guild_id, root=str(self.data_dir / "guilds"))
            saved_recruitment = self.recruitment_settings_store.get(guild_id)
            roles = info.get("roles", {})
            emojis = info.get("emojis", {})
            role_defaults = {**roles, "lightParty": roles.get("lightParty", roles.get("liteParty"))}
            emoji_defaults = {
                **emojis,
                "recruiting": emojis.get("recruiting", emojis.get("recluting")),
                "lightparty": emojis.get("lightparty", emojis.get("liteparty")),
            }
            for target in RECRUITMENT_ROLES:
                value_id = saved_recruitment.get(target, role_defaults.get(target))
                state.set_recruitment_setting(target, value_id, state.GUILD.get_role(value_id) if value_id else None)
            for target in RECRUITMENT_EMOJIS:
                value_id = saved_recruitment.get(target, emoji_defaults.get(target))
                state.set_recruitment_setting(target, value_id, self.client.get_emoji(value_id) if value_id else None)
            state.MASTER_ROLE = state.GUILD.get_role(roles.get("master"))
            state.ROLES = {state.GUILD.get_role(item["role"]):
                           RoleInfo(self.client.get_emoji(item["emoji"]), name, item["count"])
                           for name, item in info["raidRoles"].items()}
            if None in state.ROLES:
                raise ValueError(f"サーバー {guild_id} の編成ロールが見つかりません")
            if guild_id not in self.schedulers:
                factory = self.factories[guild_id] = PartyFactory(
                    state, lambda event, s=state: self.party_context(s, event),
                    lambda event, s=state: self.view_context(s, event))
                runtime = EventRuntime(
                    get_guild=lambda s=state: s, client=self.client,
                    get_directory_items=getDirectoryItems,
                    recruit_message_replace=recruitMessageReplace,
                    create_speed_parties=factory.speed, create_light_parties=factory.light,
                    formation_top_view=lambda event, s=state, **kw: FormationTopView(context=self.view_context(s, event), **kw),
                    party_view=lambda event, s=state, **kw: PartyView(context=self.view_context(s, event), **kw),
                    print_traceback=printTraceback, reboot=self.reboot_when_idle,
                    get_reboot_schedule=lambda: self.reboot_request,
                    participant_type=Participant, speed_party_type=SpeedParty, light_party_type=LightParty,
                    log_directory=self.data_dir / "reactionLog")
                self.schedulers[guild_id] = EventScheduler(state, self.get_schedule, runtime)
            if guild_id not in self._restored_guilds:
                for data in saved_events.get(str(guild_id), []):
                    event = decode(data)
                    state.assign_event_color(event)
                    colors_changed |= data.get("color") != event.color
                    state.events.append(event)
                    if event.ends_at <= now_jst():
                        event.completed = True
                    elif not event.completed:
                        try:
                            await restore_runtime(self, state, event, data)
                        except Exception as error:
                            event.failed_phase = event.failed_phase or EventPhase.RECRUITING
                            event.error = f"復元に失敗しました: {type(error).__name__}: {error}"
                            event.recovery_snapshot = data
                            logging.exception('Could not restore event %s', event.event_id)
                    event.checkpoint = self.save_events
                self._restored_guilds.add(guild_id)
                self.schedulers[guild_id].discord_events.update_saved_events(state.events)
            state.checkpoint = self.save_events
            self.schedulers[guild_id].last_refresh = None
            settings = self.auto_schedule_store.get(guild_id)
            if settings is not None:
                try:
                    self.configure_auto(state, settings, persist=False)
                except ValueError as error:
                    state.auto_settings = settings
                    state.selected_force_ids = set()
                    state.auto_error = str(error)
                    logging.exception('Invalid automatic schedule settings in guild %s', guild_id)
            else:
                state.auto_settings = AutoScheduleSettings(force_ids=sorted(0 if v is None else v for v in state.selected_force_ids))

        if colors_changed:
            self.save_events()

    def configure_auto(self, state, settings, *, persist=True):
        settings.validate()
        template = self.formation_templates.get(state.GUILD.id, settings.template) if settings.template else None
        formation = dict(template.formation) if template else {role.id: info.count for role, info in state.ROLES.items()}
        if any(state.GUILD.get_role(role_id) is None for role_id in formation):
            raise ValueError("テンプレートに削除済みロールがあります")
        definition = EventDefinition(formation=formation, formation_before=settings.formation_before, recruit_before=settings.recruit_before,
                                     remind_before=settings.remind_before or None, end_after=settings.end_after,
                                     light_party_limit=settings.light_party_limit or (template.light_party_limit if template else 4),
                                     create_feedback_threads=settings.create_feedback_threads)
        if persist:
            self.auto_schedule_store.save(state.GUILD.id, settings)
        state.auto_settings = settings
        state.auto_error = None
        state.auto_definition = definition
        state.force_ids_from_config = True
        state.selected_force_ids = {None if v == 0 else v for v in settings.force_ids} if settings.enabled else set()
        self.schedulers[state.GUILD.id].refresh_interval = timedelta(hours=settings.refresh_hours)
        self.schedulers[state.GUILD.id].last_refresh = None
        now = now_jst()
        retained = [event for event in state.events if not event.scheduled or event.completed or event.is_live
                    or now >= event.recruit_at or event.definition.force_id in state.selected_force_ids]
        state.events[:] = retained
        for event in retained:
            state.update_auto_definition(event, now)
        try:
            if self.schedule_entries:
                state.sync_schedule(self.schedule_entries, now)
            else:
                self.save_events()
        except OSError:
            logging.exception('Automatic settings saved, but event history could not be updated')

    def save_events(self, *, defer_discord_sync_for=None):
        self.event_store.save(self.states)
        for guild_id in self._restored_guilds:
            discord_events = self.schedulers[guild_id].discord_events
            discord_events.update_saved_events(self.states[guild_id].events)
            if guild_id != defer_discord_sync_for:
                discord_events.request_sync()

    def enroll_existing_discord_events(self, state):
        now = now_jst()
        pending = [event for event in state.events
                   if event.persistent and not event.publish_to_discord and not event.completed
                   and not event.cancelled and event.starts_at > now]
        if not pending:
            return
        for event in pending:
            event.publish_to_discord = True
        try:
            self.save_events(defer_discord_sync_for=state.GUILD.id)
        except Exception:
            for event in pending:
                event.publish_to_discord = False
            raise

    def create_event(self, state, definition):
        event = state.add_event(definition)
        event.persistent = True
        event.publish_to_discord = True
        event.checkpoint = self.save_events
        try:
            self.save_events()
        except Exception:
            state.events.remove(event)
            raise
        return event

    async def on_ready(self):
        async with self._ready_lock:
            self._presence_name = ...
            await self.fetch()
            await self.report_commit_hash()
            if not self.loop.is_running():
                # Let the scheduler handle temporary scraping failures and retry.
                self.loop.start()

    async def report_commit_hash(self):
        if self._commit_reported:
            return
        self._commit_reported = True
        try:
            commit_hash = (await asyncio.to_thread(
                subprocess.check_output,
                ['git', '-C', str(Path(__file__).resolve().parent), 'rev-parse', 'HEAD'],
                text=True, stderr=subprocess.DEVNULL, timeout=5)).strip()
        except (OSError, subprocess.SubprocessError):
            logging.warning('Could not read startup commit hash', exc_info=True)
            return
        for state in self.states.values():
            if state.DEV_CH is None:
                continue
            try:
                await state.DEV_CH.send(f'commit hash: {commit_hash}')
            except Exception:
                logging.exception('Could not report startup commit hash for guild %s', state.GUILD.id)

    async def tick(self):
        results = await asyncio.gather(*(scheduler.tick() for scheduler in self.schedulers.values()), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logging.error("Scheduler failed", exc_info=(type(result), result, result.__traceback__))
        if not self._rebooting:
            try:
                await self.update_presence()
            except Exception:
                logging.exception('Could not update presence; retrying next tick')

    async def update_presence(self):
        now = now_jst()
        active = [event for state in self.states.values() for event in state.events
                  if not event.completed and event.starts_at <= now < event.ends_at
                  and EventPhase.START in event.processed_phases]
        event = max(active, key=lambda event: (event.starts_at, event.event_id), default=None)
        name = f"Hunting:{event.title} {event.starts_at:%H時}" if event else None
        if name != self._presence_name:
            await self.client.change_presence(activity=discord.CustomActivity(name=name) if name else None)
            self._presence_name = name

    def view_context(self, state, event=None):
        return ViewContext(
            get_guild=lambda: state, get_event=lambda: event, search_party=search_party,
            light_party_type=LightParty, speed_party_type=SpeedParty,
            make_participant=Participant, make_guest=Guest, check_role_right=checkRoleRight,
            create_party=self.factories[state.GUILD.id].create,
            format_recruit_message=recruitMessageReplace, report_error=printTraceback,
            reboot=self.reboot, schedule_reboot=self.schedule_reboot)

    def party_context(self, state, event):
        return PartyContext(get_guild=lambda: state, get_event=lambda: event,
            approve_view=lambda **kw: ApproveView(context=self.view_context(state, event), **kw),
            dummy_approve_view=DummyApproveView)

    def schedule_reboot(self, channel):
        self.reboot_request = channel
        for state in self.states.values():
            state.reboot_handled = False

    def has_live_events(self):
        now = now_jst()
        return any(not e.completed and (e.is_live or e.recruit_at <= now < e.ends_at)
                   for state in self.states.values() for e in state.events)

    async def reboot_when_idle(self):
        if not self.has_live_events():
            await self.reboot()

    async def reboot(self, ctx=None, *, force=False, stable=False):
        if self._rebooting:
            return
        if not (force or stable) and self.has_live_events():
            self.schedule_reboot(getattr(ctx, "channel", True))
            if ctx:
                await ctx.respond("進行中の全イベントが終了してから再起動します")
            return
        self._rebooting = True
        try:
            if ctx:
                await ctx.respond("安定版で再起動します" if stable else "再起動します")
            if stable:
                await asyncio.to_thread(
                    subprocess.run, ['git', 'checkout', 'main'],
                    cwd=Path(__file__).resolve().parents[2],
                    check=True, capture_output=True, text=True)
            self.launch_replacement()
        except Exception:
            self._rebooting = False
            raise
        await self.client.close()

    def launch_replacement(self):
        launcher = Path(__file__).resolve().parents[2] / "main.py"
        command = [sys.executable, str(launcher)] if launcher.exists() else [sys.executable, "-m", "party_bot"]
        subprocess.Popen(command + self.cli_args)

    def save_selections(self):
        save_selections(self.selections_path, self.states)

    async def on_reaction_add(self, reaction, user):
        await handle_reaction(self, reaction, user)

    async def on_reaction_remove(self, reaction, user):
        await handle_reaction(self, reaction, user, remove=True)

    async def on_raw_reaction_add(self, payload):
        await handle_raw_reaction(self, payload)

    async def on_raw_reaction_remove(self, payload):
        await handle_raw_reaction(self, payload, remove=True)


class PartyBot(CommandSyncBot):
    async def close(self):
        app = getattr(self, 'application', None)
        if app is not None:
            if app._rebooting:
                # A scheduled reboot runs inside this loop. Cancelling it here
                # also cancels close() before Discord is disconnected.
                app.loop.stop()
            else:
                app.loop.cancel()
            await asyncio.gather(*(scheduler.close() for scheduler in app.schedulers.values()))
        await super().close()


def create_bot(**options):
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    client = PartyBot(intents=intents)
    app = PartyApplication(client, **options)
    client.application = app
    client.command_guild_ids = lambda: [info['guildID'] for info in json.loads(app.config.read_text(encoding='utf-8'))]
    client.command_log_channel = app.development_channel
    for handler in (app.on_ready, app.on_raw_reaction_add, app.on_raw_reaction_remove):
        client.event(handler)
    admin_group = register_slash_commands(client, app)
    install_command_roles(client, store=app.command_roles, name='command-role', group=admin_group,
                          administrator_only=(admin_group.name,))
    return client


def main(argv=None):
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="DQX パーティBot")
    parser.add_argument("browser_path", nargs="?", help="Chrome実行ファイル（省略可）")
    parser.add_argument("driver_path", nargs="?", help="ChromeDriver実行ファイル（省略可）")
    parser.add_argument("--config", default="IDs.json")
    parser.add_argument("--token-file", default="token.json")
    parser.add_argument("--data-dir", default=".")
    parser.add_argument("--selections", default="schedules.json")
    parser.add_argument("--events", help="イベントの保存先（既定: --data-dir 内の events.json）")
    args = parser.parse_args(argv)
    options = vars(args).copy()
    token_file = Path(options.pop("token_file"))
    options["cli_args"] = list(sys.argv[1:] if argv is None else argv)
    bot = create_bot(**options)
    token = json.loads(token_file.read_text(encoding="utf-8"))["token"]
    bot.run(token)
