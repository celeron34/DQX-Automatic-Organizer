"""Party and scheduling commands. Role management belongs to role_bot."""
from datetime import datetime
from dataclasses import replace
import csv
import io
import logging
from typing import Union

import discord
from bot_common.command_log import post_command_log, respond_command_error
from bot_common.messages import message_box
from .events.definition import EventDefinition
from .events.feedback import feedback_post_content, feedback_thread_title, validate_feedback_destination
from .services.auto_schedule import MAX_REFRESH_HOURS
from .services.defense_schedule import now_jst
from .services.settings import ChannelSetting, force_label
from .services.formation_templates import FormationTemplate
from .ui.admin_settings import AdminSettingsView
from .ui.event_management import EventActionsView
from .ui.setup import EventSetupView, AutoSetupView
from .ui.views import EventListView, RebootView
from .support_utils import formation_summary


ADMIN_SETTINGS_COMMAND = "f-admin-settings"
AUTO_SCHEDULE_COMMAND = "f-auto-schedule"
AUTO_SCHEDULE_ROLE_KEYS = {
    f"{AUTO_SCHEDULE_COMMAND} settings": AUTO_SCHEDULE_COMMAND,
    f"{AUTO_SCHEDULE_COMMAND} list": "f-schedule-list",
    f"{AUTO_SCHEDULE_COMMAND} forces": "f-forces",
    f"{AUTO_SCHEDULE_COMMAND} force": "f-force",
    f"{AUTO_SCHEDULE_COMMAND} force-name": "f-force-name",
    f"{AUTO_SCHEDULE_COMMAND} refresh": "f-timetable",
}
BOT_COMMAND = "f-bot"
BOT_ROLE_KEYS = {
    f"{BOT_COMMAND} sync": "f-discord-event-sync",
    f"{BOT_COMMAND} reload": "f-fetch",
    f"{BOT_COMMAND} restart": "f-restart",
    f"{BOT_COMMAND} stop": "f-stop",
}
EVENTS_COMMAND = "f-events"
EVENT_ROLE_KEYS = {
    f"{EVENTS_COMMAND} create": "f-formation",
    f"{EVENTS_COMMAND} list": "f-events",
    f"{EVENTS_COMMAND} edit": "f-event-edit",
    f"{EVENTS_COMMAND} role": "f-event-role",
    f"{EVENTS_COMMAND} cancel": "f-event-cancel",
}
EVENT_PERMISSIONS = discord.Permissions(manage_guild=True)
EXPORT_COMMAND = "f-export"
EXPORT_ROLE_KEYS = {
    f"{EXPORT_COMMAND} history": "f-get-participant-data",
    f"{EXPORT_COMMAND} names": "f-get-participant-name",
    f"{EXPORT_COMMAND} roles": "f-get-participant-role",
}
TEMPLATE_COMMAND = "f-template"
TEMPLATE_ROLE_KEYS = {
    f"{TEMPLATE_COMMAND} list": "f-templates",
    f"{TEMPLATE_COMMAND} save": "f-template-save",
    f"{TEMPLATE_COMMAND} delete": "f-template-delete",
}


def register_slash_commands(client, app):
    async def template_choices(ctx):
        guild = ctx.interaction.guild
        if guild is None or guild.id not in app.states:
            return []
        try:
            query = (ctx.value or "").casefold()
            return [name for name in app.formation_templates.names(guild.id) if query in name.casefold()][:25]
        except (OSError, ValueError):
            logging.exception('Could not read formation template choices')
            return []

    def parse_time(value):
        try:
            return datetime.strptime(value, "%Y-%m-%d %H:%M")
        except ValueError:
            raise ValueError("日時は YYYY-MM-DD HH:MM 形式の日本時間で入力してください") from None

    def validate_recruitment_channel(state, channel):
        if channel.guild.id != state.GUILD.id:
            raise ValueError("投稿先は同じサーバーのテキストチャンネルまたはカテゴリーを指定してください")
        permissions = channel.permissions_for(channel.guild.me)
        if isinstance(channel, discord.CategoryChannel) and not permissions.manage_channels:
            raise ValueError("投稿先カテゴリーでBotにチャンネル管理の権限が必要です")
        required = ("view_channel", "send_messages", "read_message_history", "add_reactions",
                    "create_public_threads", "send_messages_in_threads")
        if not all(getattr(permissions, name) for name in required):
            raise ValueError("投稿先でBotに閲覧・投稿・履歴閲覧・リアクション追加・公開スレッド作成・スレッド投稿の権限が必要です")

    def validate_event(state, definition, channel=None):
        if not definition.is_configured:
            raise ValueError("基本設定からイベント名と開始日時を入力してください")
        if definition.formation is not None and (not definition.formation or
                any(state.GUILD.get_role(role_id) is None for role_id in definition.formation)):
            raise ValueError("編成ロールが見つかりません。編成を確認してください")
        if type(definition.light_party_limit) is not int or not 1 <= definition.light_party_limit <= 99:
            raise ValueError("小規模パーティの定員は1〜99人で指定してください")
        if not definition.title.strip() or len(definition.title) > 100:
            raise ValueError("イベント名は1〜100文字で入力してください")
        if definition.starts_at <= now_jst():
            raise ValueError("開催日時は現在より未来を指定してください（日本時間）")
        values = (definition.recruit_before, definition.end_after)
        if any(type(value) is not int or not 1 <= value <= 525600 for value in values):
            raise ValueError("相対時間は1〜525600の整数（分）で指定してください")
        if type(definition.formation_before) is not int or not 0 <= definition.formation_before <= 525600:
            raise ValueError("編成は開始0〜525600分前で指定してください")
        if definition.recruit_before <= definition.formation_before:
            raise ValueError("募集開始は編成より前になるよう指定してください")
        if definition.remind_before is not None and (type(definition.remind_before) is not int
                or not definition.recruit_before >= definition.remind_before > definition.formation_before):
            raise ValueError("募集開始はリマインド以前、リマインドは編成より前になるよう指定してください")
        if len(definition.recruitment_text) > 1500:
            raise ValueError("募集文は1500文字以内で入力してください")
        if channel is not None:
            validate_recruitment_channel(state, channel)

    def validate_channel_setting(state, target, channel, tag):
        if target == "party-feedback":
            return validate_feedback_destination(state, channel, tag)
        if tag is not None:
            raise ValueError("タグは感想投稿先のフォーラムに指定できます")
        if target == "party":
            if not isinstance(channel, (discord.TextChannel, discord.CategoryChannel)):
                raise ValueError("募集先にテキストチャンネルまたはカテゴリーを指定してください")
            validate_recruitment_channel(state, channel)
            if channel.id == state.channel_settings["party-feedback"].channel_id:
                raise ValueError("感想投稿先とは別のチャンネルを指定してください")
        else:
            if not isinstance(channel, discord.TextChannel) or channel.guild.id != state.GUILD.id:
                raise ValueError("同じサーバーのテキストチャンネルを指定してください")
            permissions = channel.permissions_for(state.GUILD.me)
            if not (permissions.view_channel and permissions.send_messages):
                raise ValueError("投稿先でBotにチャンネルの閲覧・投稿権限が必要です")
        return ChannelSetting(channel.id)

    def find_event(state, event_id):
        matches = [event for event in state.events if event.persistent and event.event_id.startswith(event_id)]
        if len(matches) != 1 or not event_id:
            raise ValueError("イベントIDが見つからないか一意ではありません。/f-events list で確認してください")
        return matches[0]

    async def event_error(ctx, error):
        await respond_command_error(ctx, error, allowed_mentions=discord.AllowedMentions.none())

    async def state_for(ctx):
        # Discord enforces command permissions, including role/user overrides.
        if ctx.guild is None:
            await respond_command_error(ctx, "設定済みのサーバー内で実行してください")
            return None
        try:
            return app.state_for(ctx)
        except ValueError as error:
            await respond_command_error(ctx, error)
            return None

    schedule = client.create_group(AUTO_SCHEDULE_COMMAND, "自動募集の設定・兵団名・時刻表の確認と更新")

    @schedule.command(name="settings", description="自動スケジュールと募集の既定値を設定（引数なしで対話画面）")
    @discord.default_permissions(manage_guild=True)
    async def auto_schedule(
        ctx: discord.ApplicationContext, enabled: bool = None,
        force_ids: discord.Option(str, description="兵団IDをカンマ区切り（0は全兵団、空欄で対象なし）") = None,
        refresh_hours: discord.Option(
            int, description="取得間隔（時間）", min_value=1, max_value=MAX_REFRESH_HOURS
        ) = None,
        template: discord.Option(str, description="編成テンプレート（-でBot設定に戻す）", autocomplete=template_choices) = None,
        formation_before: discord.Option(int, description="開始何分前に編成するか（既定10、0で開始時）", min_value=0, max_value=525600) = None,
        recruit_before: discord.Option(int, min_value=1, max_value=525600) = None,
        remind_before: discord.Option(int, description="開始何分前に通知（0でなし）", min_value=0, max_value=525600) = None,
        end_after: discord.Option(int, min_value=1, max_value=525600) = None,
        light_party_limit: discord.Option(int, description="小規模定員（0でテンプレート・既定値）", min_value=0, max_value=99) = None,
        create_feedback_threads: discord.Option(bool, description="終了時に報告スレッドを作成するかの既定値") = None,
    ):
        state = await state_for(ctx)
        if state is None:
            return
        settings = replace(state.auto_settings, force_ids=list(state.auto_settings.force_ids))
        if not state.force_ids_from_config:
            settings.force_ids = sorted(0 if value is None else value for value in state.selected_force_ids)
        updates = dict(enabled=enabled, refresh_hours=refresh_hours, formation_before=formation_before,
                       recruit_before=recruit_before, remind_before=remind_before, end_after=end_after,
                       create_feedback_threads=create_feedback_threads)
        if all(v is None for v in (force_ids, template, light_party_limit, *updates.values())):
            view = AutoSetupView(state, ctx.author.id, settings, lambda value: app.configure_auto(state, value))
            await ctx.respond(**view.payload(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            if force_ids is not None:
                settings.force_ids = sorted({int(v.strip()) for v in force_ids.replace('，', ',').split(',') if v.strip()})
            for name, value in updates.items():
                if value is not None:
                    setattr(settings, name, value)
            if template is not None:
                settings.template = None if template == '-' else template
            if light_party_limit is not None:
                settings.light_party_limit = light_party_limit or None
            app.configure_auto(state, settings)
            await ctx.respond(**message_box(AutoSetupView(state, ctx.author.id, settings, None).render().replace('（保存するまで反映されません）', '（保存済み）')),
                              ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)
        except OSError:
            logging.exception('Could not save automatic schedule settings')
            await event_error(ctx, "自動スケジュール設定の保存に失敗しました。保存先を確認してください")

    @schedule.command(name="force-name", description="兵団IDの表示名を登録・確認・削除（引数なしで一覧）")
    @discord.default_permissions(manage_guild=True)
    async def force_name(
        ctx: discord.ApplicationContext,
        force_id: discord.Option(int, description="兵団ID（0は全兵団）", min_value=0) = None,
        name: discord.Option(str, description="募集に使う表示名", min_length=1, max_length=100) = None,
        delete: discord.Option(bool, description="登録した表示名を削除し既定名に戻す") = False,
    ):
        state = await state_for(ctx)
        if state is None:
            return
        try:
            if force_id is not None and force_id < 0:
                raise ValueError("兵団IDは0以上で指定してください")
            if force_id is None and (name is not None or delete):
                raise ValueError("登録・削除する兵団IDを指定してください")
            if delete and name is not None:
                raise ValueError("表示名の登録と削除は同時に指定できません")
            if name is None and not delete:
                if force_id is not None:
                    text = f"{force_id}: {force_label(force_id, state.force_names)}"
                else:
                    lines = [f"{key}: {value}" for key, value in sorted(state.force_names.items())]
                    text = "兵団ID → 表示名（このサーバー）\n" + ('\n'.join(lines) or "登録なし（0は全兵団、その他は兵団IDで表示）")
                # Split on lines so large tables remain fully inspectable.
                chunk = ''
                for line in text.splitlines():
                    if len(chunk) + len(line) + 1 > 1900:
                        await ctx.respond(**message_box(chunk), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                        chunk = ''
                    chunk += line + '\n'
                await ctx.respond(**message_box(chunk), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                return
            names = dict(state.force_names)
            if delete:
                names.pop(force_id, None)
            else:
                names[force_id] = name.strip()
            app.force_names.save(state.GUILD.id, names)
            state.force_names = names
            now = now_jst()
            for event in state.events:
                state.update_auto_definition(event, now)
            try:
                app.save_events()
            except OSError:
                logging.exception('Force names saved, but recruitment instances could not be saved')
                await event_error(ctx, "兵団表示名は保存しましたが、募集情報の保存に失敗しました。保存先を確認し /f-auto-schedule refresh を再実行してください")
                return
            await ctx.respond(f"{force_id}: {force_label(force_id, names)} を保存し、募集開始前の自動募集名を更新しました。",
                              ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)
        except OSError:
            logging.exception('Could not save force names')
            await event_error(ctx, "兵団表示名の保存に失敗しました。保存先を確認してください")

    @schedule.command(name="list", description="取得済みの開催日時・兵団ID・登録兵団名を一覧表示")
    async def schedule_list(ctx: discord.ApplicationContext):
        state = await state_for(ctx)
        if state is None:
            return
        entries = sorted(app.schedule_entries, key=lambda entry: entry.datetime)
        lines = ["取得済み時刻表（日本時間） / 兵団ID / 登録兵団名"]
        if not entries:
            lines.append("取得済みの時刻表はありません。")
        for entry in entries:
            force_id = 0 if entry.is_all_forces else entry.force_id
            lines.append(f"{entry.datetime:%Y-%m-%d %H:%M} / {force_id} / {force_label(force_id, state.force_names)}")
        chunk = ''
        for line in lines:
            if len(chunk) + len(line) + 1 > 1900:
                await ctx.respond(**message_box(chunk), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                chunk = ''
            chunk += line + '\n'
        await ctx.respond(**message_box(chunk), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @schedule.command(name="forces", description="兵団ID・次回開催・自動募集の選択状態を表示")
    async def forces(ctx: discord.ApplicationContext):
        state = await state_for(ctx)
        if state is None:
            return
        await ctx.defer(ephemeral=True)
        entries = await app.get_schedule()
        upcoming = {}
        for entry in sorted(entries, key=lambda entry: entry.datetime):
            force_id = None if entry.is_all_forces else entry.force_id
            if entry.datetime > now_jst():
                upcoming.setdefault(force_id, entry.datetime)
        hint = "/f-auto-schedule settings で自動募集の対象を設定できます。"
        lines = ["0 = 全兵団。" + hint]
        for force_id, starts_at in upcoming.items():
            selected = "選択中" if force_id in state.selected_force_ids else "未選択"
            lines.append(f"{0 if force_id is None else force_id}: {force_label(force_id, state.force_names)} / {starts_at:%m/%d %H:%M} / {selected}")
        await ctx.respond(**message_box("\n".join(lines)[:1900]), allowed_mentions=discord.AllowedMentions.none())

    @schedule.command(name="force", description="自動募集する兵団を追加・解除（旧設定向け、0は全兵団）")
    @discord.default_permissions(manage_guild=True)
    async def select_force(ctx: discord.ApplicationContext, force_id: int = 0, enabled: bool = True):
        state = await state_for(ctx)
        if state is None:
            return
        if state.force_ids_from_config:
            await event_error(ctx, "兵団IDは force_ids で管理されています。/f-auto-schedule settings で変更してください（IDs.json の初期値は /f-bot reload で再読み込み）")
            return
        if force_id < 0:
            await respond_command_error(ctx, "兵団IDは0以上で指定してください")
            return
        await ctx.defer(ephemeral=True)
        target = None if force_id == 0 else force_id
        entries = await app.get_schedule()
        available = {None if entry.is_all_forces else entry.force_id for entry in entries}
        if enabled and target not in available:
            await respond_command_error(ctx, "現在の時刻表にない兵団です。/f-auto-schedule forces で確認してください",
                                        ephemeral=False)
            return
        previous = set(state.selected_force_ids)
        if enabled:
            state.selected_force_ids.add(target)
        else:
            state.selected_force_ids.discard(target)
        try:
            app.save_selections()
        except Exception:
            state.selected_force_ids = previous
            raise
        state.sync_schedule(entries)
        await ctx.respond(f"{force_label(target, state.force_names)} の自動募集を" + ("有効にしました" if enabled else "解除しました") + "。進行中のイベントは保持します。",
                          allowed_mentions=discord.AllowedMentions.none())

    events = client.create_group(EVENTS_COMMAND, "イベントの作成・一覧・編集・編成ロール変更・取消",
                                 default_member_permissions=EVENT_PERMISSIONS)

    @events.command(name="create", description="手動イベントを作成（引数なしで対話画面）")
    async def formation(
        ctx: discord.ApplicationContext,
        title: discord.Option(str, description="イベント名（省略で対話画面）", min_length=1, max_length=100) = None,
        starts_at: discord.Option(str, description="開催日時（日本時間）: YYYY-MM-DD HH:MM") = None,
        recruitment_text: discord.Option(str, description="募集文（省略するとBot設定の募集文）", max_length=1500) = "",
        channel: Union[discord.TextChannel, discord.CategoryChannel] = None,
        formation_before: discord.Option(int, description="開始何分前に編成するか（省略でサーバーの既定値、0で開始時）", min_value=0, max_value=525600) = None,
        recruit_before: discord.Option(int, description="開始何分前に募集するか（既定30）", min_value=1, max_value=525600) = 30,
        remind_before: discord.Option(int, description="開始何分前にリマインドするか（省略または0で通知なし）", min_value=0, max_value=525600) = 0,
        end_after: discord.Option(int, description="開始何分後に終了するか（既定60）", min_value=1, max_value=525600) = 60,
        light_party_limit: discord.Option(int, description="小規模パーティ定員（省略するとテンプレートの定員、未選択なら4人）", min_value=1, max_value=99) = None,
        template: discord.Option(str, description="登録済みの編成テンプレート", autocomplete=template_choices, max_length=60) = None,
        create_feedback_threads: discord.Option(bool, description="終了時に報告スレッドを作成するか（省略でサーバーの既定値）") = None,
    ):
        state = await state_for(ctx)
        if state is None:
            return
        try:
            selected = app.formation_templates.get(state.GUILD.id, template) if template is not None else None
            formation = (dict(selected.formation) if selected else
                         {role.id: info.count for role, info in state.ROLES.items()})
            if any(state.GUILD.get_role(role_id) is None for role_id in formation):
                raise ValueError("テンプレートの編成ロールが見つかりません。ロール設定を確認してテンプレートを更新してください")
            limit = (light_party_limit if light_party_limit is not None else
                     selected.light_party_limit if selected else 4)
            definition = EventDefinition(
                title=(title or '').strip(), starts_at=parse_time(starts_at) if starts_at is not None else None,
                recruitment_text=recruitment_text, channel_id=channel.id if channel else None,
                formation_before=state.auto_settings.formation_before if formation_before is None else formation_before,
                recruit_before=recruit_before, remind_before=remind_before or None, end_after=end_after,
                light_party_limit=limit, formation=formation,
                create_feedback_threads=(state.auto_settings.create_feedback_threads
                                         if create_feedback_threads is None else create_feedback_threads))
            if title is None or starts_at is None:
                async def save(draft):
                    selected_channel = state.GUILD.get_channel(draft.channel_id) if draft.channel_id else None
                    if draft.channel_id and selected_channel is None:
                        raise ValueError('投稿先が見つかりません')
                    validate_event(state, draft, selected_channel)
                    return app.create_event(state, replace(draft, formation=dict(draft.formation)))
                view = EventSetupView(app, state, ctx.author.id, definition, validate_event, save)
                await ctx.respond(**view.payload(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                return
            validate_event(state, definition, channel)
            event = app.create_event(state, definition)
        except ValueError as error:
            await event_error(ctx, error)
            return
        except OSError:
            logging.exception('Could not save created event')
            await event_error(ctx, "イベントを保存できませんでした。保存先を確認してください")
            return
        reminder = event.remind_at.strftime('%m/%d %H:%M') if event.remind_at else 'なし'
        await ctx.respond(f"`{event.event_id[:8]}` {event.title} を {event.starts_at:%Y-%m-%d %H:%M}（日本時間）に作成・保存しました。"
                          f"募集 {event.recruit_at:%m/%d %H:%M} / リマインド {reminder} / 終了 {event.ends_at:%m/%d %H:%M}。"
                          f"編成 {event.formation_at:%m/%d %H:%M}（開始{event.definition.formation_before}分前）。募集開始時刻を過ぎている場合は次の定期処理で募集を開始します。",
                          ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    template_group = client.create_group(TEMPLATE_COMMAND, "編成テンプレートの一覧・保存・削除",
                                         default_member_permissions=discord.Permissions(manage_guild=True))

    @template_group.command(name="save", description="イベントの編成をテンプレートに保存（同名は更新）")
    async def save_template(ctx: discord.ApplicationContext,
                            name: discord.Option(str, description="登録名（同名なら上書き）", min_length=1, max_length=60),
                            event_id: discord.Option(str, description="元イベントID（省略するとBot設定の初期編成）") = None):
        state = await state_for(ctx)
        if state is None:
            return
        try:
            if event_id is not None:
                event = find_event(state, event_id)
                async with event.lock:
                    async with event.interaction_lock:
                        template = FormationTemplate(name, {role.id: info.count for role, info in event.roles(state).items()},
                                                     event.definition.light_party_limit)
                        app.formation_templates.save(state.GUILD.id, template)
            else:
                template = FormationTemplate(name, {role.id: info.count for role, info in state.ROLES.items()})
                app.formation_templates.save(state.GUILD.id, template)
            await ctx.respond(f"編成テンプレート「{name.strip()}」を保存しました。", ephemeral=True,
                              allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)
        except OSError:
            logging.exception('Could not save formation template')
            await event_error(ctx, "テンプレートを保存できませんでした。既存の登録内容は変更していません")

    @template_group.command(name="list", description="登録済み編成テンプレートの一覧")
    async def templates(ctx: discord.ApplicationContext, page: int = 1):
        state = await state_for(ctx)
        if state is None:
            return
        try:
            names = app.formation_templates.names(state.GUILD.id)
            pages = max(1, (len(names) + 2) // 3)
            if not 1 <= page <= pages:
                raise ValueError(f"ページは1〜{pages}を指定してください")
            lines = [f"編成テンプレート {page}/{pages}ページ"]
            for name in names[(page - 1) * 3:page * 3]:
                template = app.formation_templates.get(state.GUILD.id, name)
                roles = ((state.formation_role_label(state.GUILD.get_role(role_id)), count)
                         for role_id, count in template.formation.items())
                lines.append(f"{name} / 小規模定員 {template.light_party_limit}人\n{formation_summary(roles)}")
            await ctx.respond(**message_box("\n".join(lines) if names else "編成テンプレートはありません"), ephemeral=True,
                              allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)
        except OSError:
            logging.exception('Could not read formation templates')
            await event_error(ctx, "テンプレートを読み込めませんでした")

    @template_group.command(name="delete", description="編成テンプレートを削除（作成済みイベントは保持）")
    async def delete_template(ctx: discord.ApplicationContext,
                              name: discord.Option(str, autocomplete=template_choices, max_length=60)):
        state = await state_for(ctx)
        if state is None:
            return
        try:
            if state.auto_settings and state.auto_settings.template == name.strip():
                raise ValueError('自動スケジュールで使用中です。/f-auto-schedule settings でテンプレートの指定を解除してください')
            app.formation_templates.delete(state.GUILD.id, name)
            await ctx.respond(f"編成テンプレート「{name.strip()}」を削除しました。", ephemeral=True,
                              allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)
        except OSError:
            logging.exception('Could not delete formation template')
            await event_error(ctx, "テンプレートを削除できませんでした。登録内容は変更していません")

    admin_group = client.create_group(
        ADMIN_SETTINGS_COMMAND, "パーティBotのサーバー設定とコマンド権限（管理者専用）",
        contexts={discord.InteractionContextType.guild},
        default_member_permissions=discord.Permissions(administrator=True),
    )

    @admin_group.command(name="server", description="パーティBotのサーバー設定画面を開く")
    async def admin_settings(ctx: discord.ApplicationContext):
        state = await state_for(ctx)
        if state is None:
            return
        if not ctx.author.guild_permissions.administrator:
            await event_error(ctx, "サーバー設定には管理者権限が必要です")
            return
        view = AdminSettingsView(app, state, ctx.author.id, validate_channel_setting)
        await ctx.respond(**view.payload(), view=view, ephemeral=True)

    @client.slash_command(name="f-rounds", description="感想スレッドと投稿に周回数を登録・修正")
    async def rounds(ctx: discord.ApplicationContext,
                     count: discord.Option(int, description="周回数", min_value=0)):
        state = await state_for(ctx)
        if state is None:
            return
        channel = ctx.channel
        thread_id = channel.id if isinstance(channel, discord.Thread) else None
        event = next((event for event in state.events if thread_id in event.feedback_threads), None)
        if event is None:
            await event_error(ctx, "このコマンドはBotが作成した感想スレッドで実行してください")
            return
        if count < 0:
            await event_error(ctx, "周回数は0以上で指定してください")
            return
        await ctx.defer(ephemeral=True)
        renamed = False
        try:
            async with event.interaction_lock:
                title = feedback_thread_title(event, event.feedback_threads[thread_id], count)
                await channel.edit(name=title)
                renamed = True
                parent = channel.parent or await state.GUILD.fetch_channel(channel.parent_id)
                if isinstance(parent, discord.TextChannel):
                    # A public thread created from a message has the same ID as its starter.
                    starter = parent.get_partial_message(thread_id)
                    await starter.edit(content=feedback_post_content(title),
                                       allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logging.exception("Could not update feedback thread or post %s", channel.id)
            if renamed:
                await event_error(ctx, "スレッド名は更新しましたが、元の投稿を更新できませんでした。再実行してください")
            else:
                await event_error(ctx, "感想スレッドのタイトルを更新できませんでした")
            return
        await ctx.respond(f"周回数を {count} 周に更新しました", ephemeral=True)

    def ensure_current_event(state, event):
        if not any(item is event for item in state.events):
            raise ValueError("イベントが見つかりません。/f-events list で開き直してください")

    def event_editable(event):
        return not (event.completed or event.processed_phases or event.recruiting_message or event.parties is not None
                    or event.failed_phase or now_jst() >= event.recruit_at)

    async def authorize_event_action(interaction, action):
        try:
            allowed = app.command_roles.allows(interaction.guild.id, f"{EVENTS_COMMAND} {action}",
                                               interaction.user, EVENT_PERMISSIONS)
        except (OSError, ValueError):
            logging.exception("Could not read event action permissions")
            await interaction.response.send_message("操作権限を読み込めませんでした", ephemeral=True)
            return False
        if not allowed:
            await interaction.response.send_message("このイベント操作の利用権限がありません", ephemeral=True)
        return allowed

    def save_edited_definition(event, definition):
        original, override = event.definition, event.schedule_override
        event.definition = definition
        event.schedule_override = event.scheduled or override
        try:
            app.save_events()
        except Exception:
            event.definition, event.schedule_override = original, override
            raise

    def event_editor(state, event, user_id):
        if not event_editable(event):
            raise ValueError("編集できるのは募集開始前のイベントです")

        async def authorize(interaction):
            return await authorize_event_action(interaction, "edit")

        async def save(draft):
            async with event.lock, event.interaction_lock:
                ensure_current_event(state, event)
                if not event_editable(event):
                    raise ValueError("編集できるのは募集開始前のイベントです")
                selected_channel = state.GUILD.get_channel(draft.channel_id) if draft.channel_id else None
                if draft.channel_id and selected_channel is None:
                    raise ValueError("投稿先が見つかりません")
                validate_event(state, draft, selected_channel)
                save_edited_definition(event, replace(draft, formation=dict(draft.formation)))
            return event

        draft = replace(event.definition, formation={r.id: info.count for r, info in event.roles(state).items()})
        return EventSetupView(app, state, user_id, draft, validate_event, save, event=event, authorize=authorize)

    async def change_event_role(state, event, role, count):
        if role.guild.id != state.GUILD.id or role.is_default() or role.managed:
            raise ValueError("同じサーバーの編成用ロールを指定してください")
        if not 0 <= count <= 99:
            raise ValueError("人数は0〜99を指定してください")
        try:
            async with event.lock, event.interaction_lock:
                ensure_current_event(state, event)
                if not event_editable(event):
                    raise ValueError("編成を変更できるのは募集開始前のイベントです")
                if count and state.GUILD.get_role(role.id) is None:
                    raise ValueError("指定したロールが見つかりません")
                formation = {r.id: info.count for r, info in event.roles(state).items()}
                if count:
                    formation[role.id] = count
                else:
                    formation.pop(role.id, None)
                if not formation:
                    raise ValueError("編成ロールを最低1つ設定してください")
                save_edited_definition(event, replace(event.definition, formation=formation))
        except OSError as error:
            logging.exception("Could not save formation")
            raise ValueError("編成を保存できなかったため変更を戻しました") from error
        label = state.formation_role_label(role)
        return f"`{event.event_id[:8]}` の {label} を {count}人に設定・保存しました。"

    async def stop_event(state, event):
        async with event.lock, event.interaction_lock:
            ensure_current_event(state, event)
            if event.completed:
                raise ValueError("このイベントはすでに終了または取消済みです")
            event.completed = event.cancelled = True
            try:
                app.save_events()
            except Exception as error:
                event.completed = event.cancelled = False
                if isinstance(error, OSError):
                    logging.exception("Could not save event cancellation")
                    raise ValueError("取消を保存できませんでした。保存先を確認してください") from error
                raise
            messages = [event.formation_message]
            for party in event.parties or []:
                messages.extend([getattr(party, 'threadControlMessage', None), *party.joins])
            failures = 0
            if event.recruiting_message:
                try:
                    await event.recruiting_message.edit(**message_box(f"【取消済み】{event.title}", event=event), view=None,
                                                        allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    failures += 1
            for message in messages:
                if message:
                    try:
                        await message.edit(view=None)
                    except discord.HTTPException:
                        failures += 1
        suffix = " 一部の投稿を更新できませんでしたが、イベントは停止しました。" if failures else ""
        return f"`{event.event_id[:8]}` {event.title} を取り消しました。" + suffix

    @events.command(name="list", description="イベントを一覧表示し、詳細編集・ロール変更・取消を操作")
    async def list_events(ctx: discord.ApplicationContext, page: int = 1, include_finished: bool = False):
        state = await state_for(ctx)
        if state is None:
            return
        items = sorted((event for event in state.events if event.persistent
                        and (include_finished or not event.completed)), key=lambda event: (event.starts_at, event.event_id))

        async def open_event(interaction, event):
            if not await authorize_event_action(interaction, "list"):
                return
            try:
                ensure_current_event(state, event)
            except ValueError as error:
                await interaction.response.send_message(str(error), ephemeral=True)
                return
            view = EventActionsView(
                state, event, interaction.user.id, editable=event_editable(event), authorize=authorize_event_action,
                editor=lambda: event_editor(state, event, interaction.user.id),
                save_role=lambda role, count: change_event_role(state, event, role, count),
                cancel_event=lambda: stop_event(state, event),
            )
            await interaction.response.send_message(**view.payload(), view=view, ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())

        try:
            view = EventListView(state, items, page, user_id=ctx.author.id, open_event=open_event)
        except ValueError as error:
            await event_error(ctx, error)
            return
        await ctx.respond(**view.payload(), ephemeral=True)

    @events.command(name="edit", description="募集開始前のイベントを編集して保存")
    async def edit_event(
        ctx: discord.ApplicationContext, event_id: str,
        title: discord.Option(str, description="新しいイベント名", min_length=1, max_length=100) = None,
        starts_at: discord.Option(str, description="新しい開催日時（日本時間）: YYYY-MM-DD HH:MM") = None,
        recruitment_text: discord.Option(str, description="募集文（-で既定の募集文に戻す）", max_length=1500) = None,
        channel: Union[discord.TextChannel, discord.CategoryChannel] = None,
        formation_before: discord.Option(int, description="開始何分前に編成するか（既定10、0で開始時）", min_value=0, max_value=525600) = None,
        recruit_before: discord.Option(int, description="開始何分前に募集するか", min_value=1, max_value=525600) = None,
        remind_before: discord.Option(int, description="開始何分前にリマインドするか（0で通知を解除）", min_value=0, max_value=525600) = None,
        end_after: discord.Option(int, description="開始何分後に終了するか", min_value=1, max_value=525600) = None,
        light_party_limit: discord.Option(int, description="小規模パーティ1組の定員（ゲストを含む）", min_value=1, max_value=99) = None,
        create_feedback_threads: discord.Option(bool, description="終了時に報告スレッドを作成するか") = None,
    ):
        state = await state_for(ctx)
        if state is None:
            return
        try:
            event = find_event(state, event_id)
            updates = dict(formation_before=formation_before, recruit_before=recruit_before,
                           remind_before=remind_before, end_after=end_after, light_party_limit=light_party_limit,
                           create_feedback_threads=create_feedback_threads)
            if all(value is None for value in (title, starts_at, recruitment_text, channel, *updates.values())):
                view = event_editor(state, event, ctx.author.id)
                await ctx.respond(**view.payload(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                return
            async with event.lock, event.interaction_lock:
                ensure_current_event(state, event)
                if not event_editable(event):
                    raise ValueError("編集できるのは募集開始前のイベントです。進行中イベントは /f-events cancel で取り消せます")
                definition = replace(event.definition)
                definition.update(title=title, starts_at=parse_time(starts_at) if starts_at is not None else None,
                                  recruitment_text="" if recruitment_text == "-" else recruitment_text, **updates)
                if channel is not None:
                    definition.channel_id = channel.id
                validate_event(state, definition, channel)
                save_edited_definition(event, definition)
            await ctx.respond(f"`{event.event_id[:8]}` {event.title} を更新・保存しました。", ephemeral=True,
                              allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)
        except OSError:
            logging.exception('Could not save edited event')
            await event_error(ctx, "保存に失敗したため変更を戻しました。保存先を確認してください")

    @events.command(name="role", description="募集開始前のイベントの編成ロールと人数を設定")
    async def event_role(ctx: discord.ApplicationContext, event_id: str, role: discord.Role,
                         count: discord.Option(int, description="編成人数（0でこのロールを除外）", min_value=0, max_value=99)):
        state = await state_for(ctx)
        if state is None:
            return
        try:
            event = find_event(state, event_id)
            message = await change_event_role(state, event, role, count)
            await ctx.respond(message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)

    @events.command(name="cancel", description="イベントを取り消して募集・編成を停止")
    async def cancel_event(ctx: discord.ApplicationContext, event_id: str):
        state = await state_for(ctx)
        if state is None:
            return
        try:
            event = find_event(state, event_id)
            await ctx.defer(ephemeral=True)
            message = await stop_event(state, event)
            await ctx.respond(message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)

    bot_group = client.create_group(BOT_COMMAND, "パーティBotの運用",
                                     default_member_permissions=discord.Permissions(manage_guild=True))

    @bot_group.command(name="sync", description="Discordのイベント一覧を再取得して募集予定と照合")
    async def discord_event_sync(ctx: discord.ApplicationContext):
        state = await state_for(ctx)
        if state is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            app.enroll_existing_discord_events(state)
        except OSError:
            logging.exception("Could not save existing recruitment events for Discord sync")
            await event_error(ctx, "募集予定の保存に失敗したため、強制同期を中止しました。")
            return
        result = await app.schedulers[state.GUILD.id].discord_events.force_sync()
        counts = (f"同期対象 {result.targets}件 / 作成 {result.created}件 / "
                  f"更新 {result.updated}件 / 削除 {result.deleted}件")
        if result.complete:
            await ctx.respond(f"Discordイベントの強制同期が完了しました。\n{counts}", ephemeral=True)
        else:
            lines = ["Discordイベントの同期を完了できませんでした。", counts]
            if result.permission_denied:
                lines.append("Discordから権限不足が返されました。Botの「イベントの作成」権限を確認してください。")
            if result.waiting_for_capacity:
                lines.append(f"Discordサーバーのイベント枠が満杯のため、{result.waiting_for_capacity}件が登録待ちです。")
            if result.api_error:
                lines.append("Discord APIとの通信または予定の更新に失敗しました。詳細はBotのログに記録しました。")
            lines.append("未反映分は定期処理で再試行します。")
            await event_error(ctx, "\n".join(lines))

    @schedule.command(name="refresh", description="時刻表を再取得し、募集開始前の自動募集インスタンスに最新設定を反映")
    @discord.default_permissions(manage_guild=True)
    async def timetable(ctx: discord.ApplicationContext):
        state = await state_for(ctx)
        if state is None:
            return
        await ctx.defer(ephemeral=True)
        app.schedule_loaded_at = None
        try:
            await app.schedulers[state.GUILD.id].refresh()
        except Exception:
            logging.exception('Could not refresh automatic recruitment instances')
            await event_error(ctx, "募集情報の更新に失敗しました。しばらくしてから /f-auto-schedule refresh を再実行してください")
            return
        lines = [f"{e.starts_at:%m/%d %H:%M} {e.title}" for e in state.events if not e.completed][:25]
        await ctx.respond(**message_box("開催予定・募集インスタンス情報を更新しました\n" + ("\n".join(lines) or "対象の予定はありません")),
                          ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @bot_group.command(name="reload", description="進行中イベントを保持してサーバー設定を再取得")
    async def fetch(ctx: discord.ApplicationContext):
        if await state_for(ctx) is None:
            return
        await ctx.defer(ephemeral=True)
        await app.fetch()
        await ctx.respond("サーバー設定を再取得しました")

    @bot_group.command(name="restart", description="終了待ち・即時・安定版を選んでパーティBotを再起動")
    async def restart(ctx: discord.ApplicationContext):
        state = await state_for(ctx)
        if state is None:
            return
        await ctx.respond("再起動方法を選択してください。即時・安定版は進行中のイベントの終了を待ちません。"
                          "安定版再起動はmainブランチへ切り替えます。",
                          view=RebootView(context=app.view_context(state), user_id=ctx.author.id,
                                          guild_id=ctx.guild.id), ephemeral=True)

    @bot_group.command(name="stop", description="パーティBotを停止")
    async def stop(ctx: discord.ApplicationContext):
        if await state_for(ctx) is None:
            return
        await ctx.respond("パーティBotを停止します")
        await post_command_log(ctx)
        app.loop.cancel()
        await client.close()

    @client.slash_command(name="f-rand", description="整数の乱数を生成")
    async def rand(ctx: discord.ApplicationContext, min: int, max: int):
        from random import randint
        if min > max:
            await respond_command_error(ctx, "最小値は最大値以下にしてください")
            return
        await ctx.respond(f"{min}-{max} > {randint(min, max)}")

    export = client.create_group(EXPORT_COMMAND, "参加履歴・表示名・ロールをCSVで出力",
                                 default_member_permissions=discord.Permissions(manage_guild=True))

    @export.command(name="history", description="参加履歴をCSVで取得")
    async def participant_data(ctx: discord.ApplicationContext):
        state = await state_for(ctx)
        if state is None:
            return
        path = app.data_dir / "reactionLog" / f"{state.GUILD.name}.csv"
        if not path.exists():
            await ctx.respond("参加履歴はまだありません", ephemeral=True)
            return
        await ctx.respond("年-月-日-時,ユーザーID,希望（l:ライト / h:高速）", file=discord.File(path), ephemeral=True)

    async def export_members(ctx, *, roles=False):
        state = await state_for(ctx)
        if state is None:
            return
        await ctx.defer(ephemeral=True)
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        target_roles = [r for r in [state.LIGHT_PARTY_ROLE, *state.ROLES] if r is not None]
        writer.writerow(["ユーザーID", "ユーザー名", "表示名"] + ([r.name for r in target_roles] if roles else ["加入時期"]))
        async for member in ctx.guild.fetch_members():
            if member.bot:
                continue
            values = [r.name if r in member.roles else "" for r in target_roles] if roles else [str(member.joined_at)]
            writer.writerow([member.id, member.name, member.display_name, *values])
        data = io.BytesIO(output.getvalue().encode("utf-8-sig"))
        await ctx.respond(file=discord.File(data, filename="participant_roles.csv" if roles else "participant_names.csv"), ephemeral=True)

    @export.command(name="names", description="ユーザーIDと表示名をCSVで取得")
    async def participant_name(ctx: discord.ApplicationContext):
        await export_members(ctx)

    @export.command(name="roles", description="ライトパーティ・編成ロールの保有状況をCSVで取得")
    async def participant_role(ctx: discord.ApplicationContext):
        await export_members(ctx, roles=True)

    return admin_group
