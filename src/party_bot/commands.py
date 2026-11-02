"""Party and scheduling commands. Role management belongs to role_bot."""
from datetime import timedelta
import csv
import io

import discord
from .events.definition import EventDefinition
from .services.defense_schedule import now_jst
from .services.settings import force_label


def register_slash_commands(client, app):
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
        lines = ["0 = 全兵団。/f-force で自動募集の対象を追加・解除できます。"]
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

    @client.slash_command(name="f-formation", description="指定兵団の募集テストを追加（31分後に開催）")
    @discord.default_permissions(manage_guild=True)
    async def formation(ctx: discord.ApplicationContext, force_id: int = 0):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        if force_id < 0:
            await ctx.respond("兵団IDは0以上で指定してください", ephemeral=True)
            return
        target = None if force_id == 0 else force_id
        starts_at = now_jst().replace(second=0, microsecond=0) + timedelta(minutes=31)
        event = state.add_event(EventDefinition(title=f"動作テスト：{force_label(target)}", starts_at=starts_at, force_id=target))
        await ctx.respond(f"{event.title} を {starts_at:%H:%M} に追加しました。テスト参加は任意です。")

    @client.slash_command(name="f-timetable", description="選択中の兵団の開催予定を更新")
    @discord.default_permissions(manage_guild=True)
    async def timetable(ctx: discord.ApplicationContext):
        state = await state_for(ctx, operator=True)
        if state is None:
            return
        await ctx.defer(ephemeral=True)
        app.schedule_loaded_at = None
        await app.schedulers[state.GUILD.id].refresh()
        lines = [f"{e.starts_at:%m/%d %H:%M} {e.title}" for e in state.events[:25]]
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
