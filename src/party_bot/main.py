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

from .commands import register_slash_commands
from .events.party_event import EventRuntime
from .events.definition import EventPhase
from .guild import Guild
from .parties.factory import PartyFactory
from .parties.models import PartyContext, RoleInfo, Participant, Guest, LightParty, SpeedParty
from .scheduler import EventScheduler
from .services.defense_schedule import getTable, now_jst
from .services.settings import load_selections, save_selections
from .services.event_store import EventStore, decode, restore_runtime
from .services.formation_templates import FormationTemplateStore
from .support_utils import (getCompatibleConfigValue, getDirectoryItems,
                            getRecruitingMessageDirectory, recruitMessageReplace,
                            printTraceback, checkRoleRight)
from .ui.reactions import handle_reaction, search_party
from .ui.views import ViewContext, ApproveView, DummyApproveView, PartyView, FormationTopView, RebootView


class PartyApplication:
    def __init__(self, client, *, config="IDs.json", data_dir=".", selections="schedules.json",
                 browser_path=None, driver_path=None, cli_args=(), events=None):
        self.client = client
        self.config = Path(config)
        self.data_dir = Path(data_dir)
        self.selections_path = Path(selections)
        self.event_store = EventStore(events or self.data_dir / "events.json")
        self.formation_templates = FormationTemplateStore(self.data_dir / "formation_templates.json")
        self._restored_guilds = set()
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

    async def fetch(self):
        configs = json.loads(self.config.read_text(encoding="utf-8"))
        selections = load_selections(self.selections_path)
        saved_events = self.event_store.load()
        for info in configs:
            guild_id = info["guildID"]
            if self.client.get_guild(guild_id) is None:
                continue
            state = self.states.get(guild_id)
            if state is None:
                state = self.states[guild_id] = Guild(guild_id, self.client)
                state.selected_force_ids = selections.get(guild_id, set())
            state.force_ids_from_config = "force_ids" in info
            if state.force_ids_from_config:
                force_ids = info["force_ids"]
                if not isinstance(force_ids, list) or any(type(value) is not int or value < 0 for value in force_ids):
                    raise ValueError("force_ids は0以上の兵団IDの配列で指定してください")
                state.selected_force_ids = {None if value == 0 else value for value in force_ids}
            # Update configuration in place: live events and their contexts survive.
            state.GUILD = self.client.get_guild(guild_id)
            for attr, key in (("PARTY_CH", "party"), ("PARTY_LOG", "party-log"),
                              ("DEV_CH", "develop")):
                setattr(state, attr, self.client.get_channel(info["channels"][key]))
            state.RECRUIT_LOG_CH = self.client.get_channel(
                getCompatibleConfigValue(info["channels"], "recruit-log", "recluit-log"))
            state.recruitingMessageDirectory = getRecruitingMessageDirectory(
                guild_id, root=str(self.data_dir / "guilds"))
            state.RECRUITING_EMOJI = self.client.get_emoji(
                getCompatibleConfigValue(info["emojis"], "recruiting", "recluting"))
            state.FULLPARTY_EMOJI = self.client.get_emoji(info["emojis"]["fullparty"])
            state.LIGHTPARTY_EMOJI = self.client.get_emoji(
                getCompatibleConfigValue(info["emojis"], "liteparty", "lightparty"))
            state.ROLES = {state.GUILD.get_role(item["role"]):
                           RoleInfo(self.client.get_emoji(item["emoji"]), name, item["count"])
                           for name, item in info["raidRoles"].items()}
            if None in state.ROLES:
                raise ValueError(f"サーバー {guild_id} の編成ロールが見つかりません")
            for attr, key in (("MEMBER_ROLE", "member"), ("PRIORITY_ROLE", "priority"),
                              ("STATIC_PRIORITY_ROLE", "staticPriority"), ("MASTER_ROLE", "master"),
                              ("LITE_PARTY_ROLE", "liteParty")):
                setattr(state, attr, state.GUILD.get_role(info["roles"].get(key)))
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
            state.checkpoint = self.save_events
            self.schedulers[guild_id].last_refresh = None

    def save_events(self):
        self.event_store.save(self.states)

    def create_event(self, state, definition):
        event = state.add_event(definition)
        event.persistent = True
        event.checkpoint = self.save_events
        try:
            self.save_events()
        except Exception:
            state.events.remove(event)
            raise
        return event

    async def on_ready(self):
        async with self._ready_lock:
            await self.fetch()
            if not self.loop.is_running():
                # Let the scheduler handle temporary scraping failures and retry.
                self.loop.start()

    async def tick(self):
        results = await asyncio.gather(*(scheduler.tick() for scheduler in self.schedulers.values()), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logging.error("Scheduler failed", exc_info=(type(result), result, result.__traceback__))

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

    async def reboot(self, ctx=None):
        if self.has_live_events():
            self.schedule_reboot(getattr(ctx, "channel", True))
            if ctx:
                await ctx.respond("進行中の全イベントが終了してから再起動します")
            return
        if self._rebooting:
            return
        self._rebooting = True
        if ctx:
            await ctx.respond("再起動します")
        launcher = Path(__file__).resolve().parents[2] / "main.py"
        command = [sys.executable, str(launcher)] if launcher.exists() else [sys.executable, "-m", "party_bot"]
        subprocess.Popen(command + self.cli_args)
        await self.client.close()

    def save_selections(self):
        save_selections(self.selections_path, self.states)

    async def on_reaction_add(self, reaction, user):
        await handle_reaction(self, reaction, user)

    async def on_reaction_remove(self, reaction, user):
        await handle_reaction(self, reaction, user, remove=True)


def create_bot(**options):
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    client = discord.Bot(intents=intents)
    app = PartyApplication(client, **options)
    client.application = app
    for handler in (app.on_ready, app.on_reaction_add, app.on_reaction_remove):
        client.event(handler)
    register_slash_commands(client, app)
    return client


def main(argv=None):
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
