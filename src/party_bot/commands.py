"""Party and scheduling commands. Role management belongs to role_bot."""
from datetime import datetime, timedelta
from dataclasses import replace
import csv
import io
import logging

import discord
from .events.definition import EventDefinition
from .services.defense_schedule import now_jst
from .services.settings import force_label


def register_slash_commands(client, app):
    def parse_time(value):
        try:
            return datetime.strptime(value, "%Y-%m-%d %H:%M")
        except ValueError:
            raise ValueError("日時は YYYY-MM-DD HH:MM 形式の日本時間で入力してください") from None

    def validate_event(state, definition, channel=None):
        if not definition.title.strip() or len(definition.title) > 100:
            raise ValueError("イベント名は1〜100文字で入力してください")
        if definition.starts_at <= now_jst():
            raise ValueError("開催日時は現在より未来を指定してください（日本時間）")
        if definition.ends_at is not None and definition.ends_at <= definition.starts_at:
            raise ValueError("終了日時は開催日時より後を指定してください")
        if len(definition.recruitment_text) > 1500:
            raise ValueError("募集文は1500文字以内で入力してください")
        if channel is not None:
            if channel.guild.id != state.GUILD.id:
                raise ValueError("投稿先は同じサーバーのテキストチャンネルを指定してください")
            permissions = channel.permissions_for(channel.guild.me)
            required = ("view_channel", "send_messages", "read_message_history", "add_reactions",
                        "create_public_threads", "send_messages_in_threads")
            if not all(getattr(permissions, name) for name in required):
                raise ValueError("投稿先でBotに閲覧・投稿・履歴閲覧・リアクション追加・公開スレッド作成・スレッド投稿の権限が必要です")

    def find_event(state, event_id):
        matches = [event for event in state.events if event.persistent and event.event_id.startswith(event_id)]
        if len(matches) != 1 or not event_id:
            raise ValueError("イベントIDが見つからないか一意ではありません。/f-events で確認してください")
        return matches[0]

    async def event_error(ctx, error):
        await ctx.respond(str(error), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def state_for(ctx, *, operator=False):
        if ctx.guild is None:
            await ctx.respond("設定済みのサーバー内で実行してください", ephemeral=True)
            return None
        if operator and not ctx.author.guild_permissions.manage_guild:
            await ctx.respond("サーバー管理権限が必要です", ephemeral=True)
            return None
        try:
            return app.state_for(ctx)
        except ValueError as error:
            await ctx.respond(str(error), ephemeral=True)
            return None

    @client.slash_command(name="f-forces", description="兵団ID・開催予定・自動募集の選択状態を表示")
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
        hint = "IDs.json の force_ids で対象を設定します。" if state.force_ids_from_config else "/f-force で自動募集の対象を追加・解除できます。"
        lines = ["0 = 全兵団。" + hint]
        for force_id, starts_at in upcoming.items():
            selected = "選択中" if force_id in state.selected_force_ids else "未選択"
            lines.append(f"{0 if force_id is None else force_id}: {force_label(force_id)} / {starts_at:%m/%d %H:%M} / {selected}")
        await ctx.respond("\n".join(lines)[:1900])

    @client.slash_command(name="f-force", description="自動募集する兵団を追加・解除（0は全兵団）")
    @discord.default_permissions(manage_guild=True)
    async def select_force(ctx: discord.ApplicationContext, force_id: int = 0, enabled: bool = True):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        if state.force_ids_from_config:
            await event_error(ctx, "兵団IDはIDs.jsonの force_ids で指定されています。設定を編集して /f-fetch で再読み込みしてください")
            return
        if force_id < 0:
            await ctx.respond("兵団IDは0以上で指定してください", ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        target = None if force_id == 0 else force_id
        entries = await app.get_schedule()
        available = {None if entry.is_all_forces else entry.force_id for entry in entries}
        if enabled and target not in available:
            await ctx.respond("現在の時刻表にない兵団です。/f-forces で確認してください")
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
        await ctx.respond(f"{force_label(target)} の自動募集を" + ("有効にしました" if enabled else "解除しました") + "。進行中のイベントは保持します。")

    @client.slash_command(name="f-formation", description="イベント名と開催日時を指定して募集・編成イベントを作成")
    @discord.default_permissions(manage_guild=True)
    async def formation(
        ctx: discord.ApplicationContext,
        title: discord.Option(str, description="イベント名", min_length=1, max_length=100),
        starts_at: discord.Option(str, description="開催日時（日本時間）: YYYY-MM-DD HH:MM"),
        recruitment_text: discord.Option(str, description="募集文（省略するとBot設定の募集文）", max_length=1500) = "",
        channel: discord.TextChannel = None,
        ends_at: discord.Option(str, description="終了日時（日本時間）: YYYY-MM-DD HH:MM、省略すると開始1時間後") = None,
    ):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        try:
            definition = EventDefinition(
                title=title.strip(), starts_at=parse_time(starts_at),
                recruitment_text=recruitment_text, channel_id=channel.id if channel else None,
                ends_at=parse_time(ends_at) if ends_at else None,
                formation={role.id: info.count for role, info in state.ROLES.items()})
            validate_event(state, definition, channel)
            event = app.create_event(state, definition)
        except ValueError as error:
            await event_error(ctx, error)
            return
        except OSError:
            logging.exception('Could not save created event')
            await event_error(ctx, "イベントを保存できませんでした。保存先を確認してください")
            return
        await ctx.respond(f"`{event.event_id[:8]}` {event.title} を {event.starts_at:%Y-%m-%d %H:%M}（日本時間）に作成・保存しました。"
                          "開始30分前から募集、10分前に編成します。募集開始時刻を過ぎている場合は次の定期処理で募集を開始します。",
                          ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @client.slash_command(name="f-events", description="イベントのID・開催日時・投稿先・編成・状態を一覧表示")
    @discord.default_permissions(manage_guild=True)
    async def events(ctx: discord.ApplicationContext, page: int = 1, include_finished: bool = False):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        items = sorted((event for event in state.events if event.persistent
                        and (include_finished or not event.completed)), key=lambda event: (event.starts_at, event.event_id))
        page_size = 3
        pages = max(1, (len(items) + page_size - 1) // page_size)
        if not 1 <= page <= pages:
            await event_error(ctx, f"ページは1〜{pages}を指定してください")
            return
        lines = [f"イベント {page}/{pages}ページ（日本時間）"]
        for event in items[(page - 1) * page_size:page * page_size]:
            status = ("取消済み" if event.cancelled else "終了" if event.completed else
                      "停止中" if event.failed_phase else "進行中" if event.is_live else "予定")
            channel_id = (event.definition.channel_id
                          or getattr(getattr(event.recruiting_message, "channel", None), "id", None)
                          or state.PARTY_CH.id)
            kind = "自動" if event.scheduled else "手動"
            lines.append(f"`{event.event_id[:8]}` {event.title} [{kind}・{status}]\n"
                         f"{event.starts_at:%Y-%m-%d %H:%M} 〜 {event.ends_at:%Y-%m-%d %H:%M} / <#{channel_id}>")
            try:
                formation = event.roles(state)
                lines.append("編成: " + ", ".join(f"{info.name}×{info.count}" for info in formation.values())[:250])
            except ValueError:
                lines.append("編成: 設定したロールが見つかりません")
            if event.error:
                lines.append(f"理由: {event.error[:150]}")
        await ctx.respond("\n".join(lines) if items else "イベントはありません", ephemeral=True,
                          allowed_mentions=discord.AllowedMentions.none())

    @client.slash_command(name="f-event-edit", description="募集開始前のイベントを編集して保存")
    @discord.default_permissions(manage_guild=True)
    async def edit_event(
        ctx: discord.ApplicationContext, event_id: str,
        title: discord.Option(str, description="新しいイベント名", min_length=1, max_length=100) = None,
        starts_at: discord.Option(str, description="新しい開催日時（日本時間）: YYYY-MM-DD HH:MM") = None,
        recruitment_text: discord.Option(str, description="募集文（-で既定の募集文に戻す）", max_length=1500) = None,
        channel: discord.TextChannel = None,
        ends_at: discord.Option(str, description="終了日時（日本時間）: YYYY-MM-DD HH:MM、-で開始1時間後") = None,
    ):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        try:
            event = find_event(state, event_id)
            async with event.lock:
                async with event.interaction_lock:
                    if (event.completed or event.processed_phases or event.recruiting_message
                            or event.parties is not None or event.failed_phase
                            or now_jst() >= event.starts_at - timedelta(minutes=30)):
                        raise ValueError("編集できるのは募集開始前のイベントです。進行中イベントは /f-event-cancel で取り消せます")
                    if all(value is None for value in (title, starts_at, recruitment_text, channel, ends_at)):
                        raise ValueError("変更する項目を指定してください")
                    definition = replace(event.definition)
                    if title is not None:
                        definition.title = title.strip()
                    if starts_at is not None:
                        definition.starts_at = parse_time(starts_at)
                    if recruitment_text is not None:
                        definition.recruitment_text = "" if recruitment_text == "-" else recruitment_text
                    if channel is not None:
                        definition.channel_id = channel.id
                    if ends_at is not None:
                        definition.ends_at = None if ends_at == "-" else parse_time(ends_at)
                    validate_event(state, definition, channel)
                    original = event.definition
                    was_override = event.schedule_override
                    event.definition = definition
                    event.schedule_override = event.scheduled or was_override
                    try:
                        app.save_events()
                    except Exception:
                        event.definition = original
                        event.schedule_override = was_override
                        raise
            await ctx.respond(f"`{event.event_id[:8]}` {event.title} を更新・保存しました。", ephemeral=True,
                              allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)
        except OSError:
            logging.exception('Could not save edited event')
            await event_error(ctx, "保存に失敗したため変更を戻しました。保存先を確認してください")

    @client.slash_command(name="f-event-role", description="募集開始前のイベントの編成ロールと人数を設定")
    @discord.default_permissions(manage_guild=True)
    async def event_role(ctx: discord.ApplicationContext, event_id: str, role: discord.Role,
                         count: discord.Option(int, description="編成人数（0でこのロールを除外）", min_value=0, max_value=99)):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        try:
            event = find_event(state, event_id)
            if role.guild.id != state.GUILD.id or role.is_default() or role.managed:
                raise ValueError("同じサーバーの編成用ロールを指定してください")
            if not 0 <= count <= 99:
                raise ValueError("人数は0〜99を指定してください")
            async with event.lock:
                async with event.interaction_lock:
                    if (event.completed or event.processed_phases or event.recruiting_message
                            or event.parties is not None or event.failed_phase
                            or now_jst() >= event.starts_at - timedelta(minutes=30)):
                        raise ValueError("編成を変更できるのは募集開始前のイベントです")
                    formation = {r.id: info.count for r, info in event.roles(state).items()}
                    if count:
                        formation[role.id] = count
                    else:
                        formation.pop(role.id, None)
                    if not formation:
                        raise ValueError("編成ロールを最低1つ設定してください")
                    previous = event.definition.formation
                    was_override = event.schedule_override
                    event.definition.formation = formation
                    event.schedule_override = event.scheduled or was_override
                    try:
                        app.save_events()
                    except Exception:
                        event.definition.formation = previous
                        event.schedule_override = was_override
                        raise
            await ctx.respond(f"`{event.event_id[:8]}` の {role.name} を {count}人に設定・保存しました。",
                              ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)
        except OSError:
            logging.exception('Could not save formation')
            await event_error(ctx, "編成を保存できなかったため変更を戻しました")

    @client.slash_command(name="f-event-cancel", description="イベントを取り消して募集・編成を停止")
    @discord.default_permissions(manage_guild=True)
    async def cancel_event(ctx: discord.ApplicationContext, event_id: str):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        try:
            event = find_event(state, event_id)
            if event.completed:
                raise ValueError("このイベントはすでに終了または取消済みです")
            await ctx.defer(ephemeral=True)
            async with event.lock:
                async with event.interaction_lock:
                    if event.completed:
                        await event_error(ctx, "このイベントはすでに終了または取消済みです")
                        return
                    event.completed = event.cancelled = True
                    try:
                        app.save_events()
                    except Exception:
                        event.completed = event.cancelled = False
                        raise
                    messages = [event.formation_message]
                    for party in event.parties or []:
                        messages.extend([getattr(party, 'threadControlMessage', None), *party.joins])
                    failures = 0
                    if event.recruiting_message:
                        try:
                            await event.recruiting_message.edit(content=f"【取消済み】{event.title}", view=None,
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
            await ctx.respond(f"`{event.event_id[:8]}` {event.title} を取り消しました。" + suffix,
                              ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await event_error(ctx, error)
        except OSError:
            logging.exception('Could not save event cancellation')
            await event_error(ctx, "取消を保存できなかったため、イベントは停止していません。保存先を確認してください")

    @client.slash_command(name="f-timetable", description="選択中の兵団の開催予定を更新")
    @discord.default_permissions(manage_guild=True)
    async def timetable(ctx: discord.ApplicationContext):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        await ctx.defer(ephemeral=True)
        app.schedule_loaded_at = None
        await app.schedulers[state.GUILD.id].refresh()
        lines = [f"{e.starts_at:%m/%d %H:%M} {e.title}" for e in state.events if not e.completed][:25]
        await ctx.respond("開催予定を更新しました\n" + ("\n".join(lines) or "対象の予定はありません"))

    @client.slash_command(name="f-restart", description="全イベント終了後にパーティBotを再起動")
    @discord.default_permissions(manage_guild=True)
    async def restart(ctx: discord.ApplicationContext):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        await app.reboot(ctx)

    @client.slash_command(name="f-stop", description="パーティBotを停止")
    @discord.default_permissions(manage_guild=True)
    async def stop(ctx: discord.ApplicationContext):
        if await state_for(ctx, operator=True) is None:
            return
        await ctx.respond("パーティBotを停止します")
        app.loop.cancel()
        await client.close()

    @client.slash_command(name="f-rand", description="整数の乱数を生成")
    async def rand(ctx: discord.ApplicationContext, min: int, max: int):
        from random import randint
        if min > max:
            await ctx.respond("最小値は最大値以下にしてください", ephemeral=True)
            return
        await ctx.respond(f"{min}-{max} > {randint(min, max)}")

    @client.slash_command(name="f-fetch", description="進行中イベントを保持してサーバー設定を再取得")
    @discord.default_permissions(manage_guild=True)
    async def fetch(ctx: discord.ApplicationContext):
        if await state_for(ctx, operator=True) is None:
            return
        await ctx.defer(ephemeral=True)
        await app.fetch()
        await ctx.respond("サーバー設定を再取得しました")

    @client.slash_command(name="f-get-participant-data", description="参加履歴をCSVで取得")
    @discord.default_permissions(manage_guild=True)
    async def participant_data(ctx: discord.ApplicationContext):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        path = app.data_dir / "reactionLog" / f"{state.GUILD.name}.csv"
        if not path.exists():
            await ctx.respond("参加履歴はまだありません", ephemeral=True)
            return
        await ctx.respond("年-月-日-時,ユーザーID,希望（l:ライト / h:高速）", file=discord.File(path), ephemeral=True)

    async def export_members(ctx, *, roles=False):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        await ctx.defer(ephemeral=True)
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        target_roles = [r for r in [state.LITE_PARTY_ROLE, *state.ROLES] if r is not None]
        writer.writerow(["ユーザーID", "ユーザー名", "表示名"] + ([r.name for r in target_roles] if roles else ["加入時期"]))
        async for member in ctx.guild.fetch_members():
            if member.bot:
                continue
            values = [r.name if r in member.roles else "" for r in target_roles] if roles else [str(member.joined_at)]
            writer.writerow([member.id, member.name, member.display_name, *values])
        data = io.BytesIO(output.getvalue().encode("utf-8-sig"))
        await ctx.respond(file=discord.File(data, filename="participant_roles.csv" if roles else "participant_names.csv"), ephemeral=True)

    @client.slash_command(name="f-get-participant-name", description="ユーザーIDと表示名をCSVで取得")
    @discord.default_permissions(manage_guild=True)
    async def participant_name(ctx: discord.ApplicationContext):
        await export_members(ctx)

    @client.slash_command(name="f-get-participant-role", description="ユーザーIDと現在のロールをCSVで取得")
    @discord.default_permissions(manage_guild=True)
    async def participant_role(ctx: discord.ApplicationContext):
        await export_members(ctx, roles=True)
