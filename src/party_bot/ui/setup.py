"""Private, user-owned dialogs for event and automatic schedule settings."""
from dataclasses import replace
from datetime import datetime
import logging
import discord
from bot_common.messages import DEFAULT_COLOR, message_box
from ..services.auto_schedule import MAX_REFRESH_HOURS
from ..support_utils import formation_summary


class SetupModal(discord.ui.Modal):
    def __init__(self, owner, title, fields, apply):
        super().__init__(title=title, timeout=600)
        self.owner, self.apply = owner, apply
        for label, value, required, multiline in fields:
            self.add_item(discord.ui.InputText(label=label, value=str(value) if value is not None else '',
                          required=required, max_length=1500 if multiline else 100,
                          style=discord.InputTextStyle.long if multiline else discord.InputTextStyle.short))

    async def callback(self, interaction):
        if not await self.owner.interaction_check(interaction):
            return
        try:
            self.apply([item.value or '' for item in self.children])
            await interaction.response.edit_message(**self.owner.payload(), view=self.owner)
        except (ValueError, OSError) as error:
            await interaction.response.send_message(str(error), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class SetupView(discord.ui.View):
    def __init__(self, user_id, guild_id):
        super().__init__(timeout=600, disable_on_timeout=True)
        self.user_id, self.guild_id, self.finished = user_id, guild_id, False
        self.saving = False
        self.color = DEFAULT_COLOR

    def payload(self):
        return message_box(self.render(), color=self.color)

    async def interaction_check(self, interaction):
        if self.saving:
            await interaction.response.send_message('保存中です。しばらくお待ちください', ephemeral=True)
            return False
        if (self.finished or self.is_finished() or interaction.guild is None or interaction.guild.id != self.guild_id
                or interaction.user.id != self.user_id):
            await interaction.response.send_message('この設定画面は開始したユーザーだけが操作できます', ephemeral=True)
            return False
        return True

    async def persist(self, interaction, save):
        if not await self.interaction_check(interaction):
            return
        if self.saving:
            await interaction.response.send_message('保存中です。しばらくお待ちください', ephemeral=True)
            return
        self.saving = True
        await interaction.response.defer()
        try:
            message = await save()
        except (ValueError, OSError) as error:
            logging.warning('Setup save failed: %s', error)
            self.saving = False
            await interaction.followup.send(str(error), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        self.finished = True
        self.stop()
        await interaction.edit_original_response(**message_box(message, color=self.color), view=None, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label='中止', style=discord.ButtonStyle.gray, row=4)
    async def cancel(self, button, interaction):
        if not await self.interaction_check(interaction):
            return
        self.finished = True
        self.stop()
        await interaction.response.edit_message(**message_box('設定を中止しました。', color=self.color), view=None)


class EventSetupView(SetupView):
    def __init__(self, app, state, user_id, definition, validate, save, *, event=None, authorize=None):
        super().__init__(user_id, state.GUILD.id)
        self.app, self.state, self.definition = app, state, replace(definition, formation=dict(definition.formation or {}))
        self.validate, self.save = validate, save
        self.authorize = authorize
        self.color = event.color if event is not None else DEFAULT_COLOR
        self.template_page = 0
        self._template_select = discord.ui.Select(placeholder='編成テンプレートを選ぶ', row=1)
        self._template_select.callback = self.choose_template
        self.add_item(self._template_select)
        self.update_templates()
        channels = discord.ui.Select(select_type=discord.ComponentType.channel_select, placeholder='投稿先（空欄でBot設定）',
                                     min_values=0, channel_types=[discord.ChannelType.text, discord.ChannelType.category], row=2)
        channels.callback = self.choose_channel
        self.add_item(channels)
        self._channels = channels
        roles = discord.ui.Select(select_type=discord.ComponentType.role_select, placeholder='編成するロールを選んで人数を設定', row=3)
        roles.callback = self.choose_role
        self.add_item(roles)
        self._roles = roles

    async def interaction_check(self, interaction):
        return await super().interaction_check(interaction) and (
            self.authorize is None or await self.authorize(interaction)
        )

    def update_templates(self):
        names = self.app.formation_templates.names(self.guild_id)
        pages = max(1, (len(names) + 23) // 24)
        self.template_page %= pages
        self._template_select.options = [discord.SelectOption(label='Bot設定の初期編成に戻す', value='default')]
        self._template_select.options += [discord.SelectOption(label=name, value='name:' + name)
                                         for name in names[self.template_page * 24:(self.template_page + 1) * 24]]

    def render(self):
        d = self.definition
        roles = ((self.state.formation_role_label(self.state.GUILD.get_role(role_id)), count)
                 for role_id, count in (d.formation or {}).items())
        start = d.starts_at.strftime('%Y-%m-%d %H:%M') if d.starts_at else '未設定（基本設定から入力）'
        feedback = '作成する' if d.create_feedback_threads else '作成しない'
        return (f'イベント設定（保存するまで反映されません）\n名前: {d.title or "未設定"}\n開始: {start}（日本時間）\n'
                f'編成時刻: 開始{d.formation_before}分前 / 募集: {d.recruit_before}分前 / リマインド: {str(d.remind_before)+"分前" if d.remind_before else "なし"} / 終了: {d.end_after}分後\n'
                f'投稿先: <#{d.channel_id or self.state.PARTY_CH.id}> / 小規模定員: {d.light_party_limit}人 / 報告スレッド: {feedback}\n'
                f'編成: {formation_summary(roles)}\n募集文: {d.recruitment_text[:200] or "Bot設定を使用"}')

    def apply_draft(self, definition):
        if definition.starts_at is not None:
            self.validate(self.state, definition)
        self.definition = definition

    @discord.ui.button(label='基本設定', style=discord.ButtonStyle.primary, row=0)
    async def basic(self, button, interaction):
        d = self.definition
        def apply(values):
            title, starts_at, recruit, remind, end = values
            self.apply_draft(replace(self.definition, title=title.strip(), starts_at=datetime.strptime(starts_at, '%Y-%m-%d %H:%M'),
                                     recruit_before=int(recruit), remind_before=int(remind) or None, end_after=int(end)))
        await interaction.response.send_modal(SetupModal(self, 'イベントの基本設定', [
            ('イベント名', d.title, True, False), ('開始日時 YYYY-MM-DD HH:MM（日本時間）', d.starts_at.strftime('%Y-%m-%d %H:%M') if d.starts_at else '', True, False),
            ('開始何分前に募集するか', d.recruit_before, True, False), ('開始何分前に通知するか（0でなし）', d.remind_before or 0, True, False),
            ('開始何分後に終了するか', d.end_after, True, False)], apply))

    @discord.ui.button(label='編成時刻', style=discord.ButtonStyle.gray, row=0)
    async def formation_timing(self, button, interaction):
        def apply(values):
            value = int(values[0])
            if not 0 <= value <= 525600:
                raise ValueError('編成は開始0〜525600分前で指定してください')
            self.apply_draft(replace(self.definition, formation_before=value))
        await interaction.response.send_modal(SetupModal(self, '編成時刻の設定', [
            ('開始何分前に編成するか（0で開始時）', self.definition.formation_before, True, False)], apply))

    @discord.ui.button(label='募集文・小規模定員', style=discord.ButtonStyle.gray, row=0)
    async def details(self, button, interaction):
        def apply(values):
            count = int(values[1])
            if not 1 <= count <= 99:
                raise ValueError('定員は1〜99人で指定してください')
            self.apply_draft(replace(self.definition, recruitment_text=values[0], light_party_limit=count))
        await interaction.response.send_modal(SetupModal(self, '募集文と定員', [
            ('募集文（空欄でBot設定を使用）', self.definition.recruitment_text, False, True),
            ('小規模パーティの定員', self.definition.light_party_limit, True, False)], apply))

    @discord.ui.button(label='テンプレート次ページ', style=discord.ButtonStyle.gray, row=0)
    async def next_templates(self, button, interaction):
        self.template_page += 1
        self.update_templates()
        await interaction.response.edit_message(view=self)

    async def choose_template(self, interaction):
        try:
            value = self._template_select.values[0]
            if value == 'default':
                formation = {r.id: info.count for r, info in self.state.ROLES.items()}
                limit = 4
            else:
                template = self.app.formation_templates.get(self.guild_id, value[5:])
                formation, limit = dict(template.formation), template.light_party_limit
            if any(self.state.GUILD.get_role(role_id) is None for role_id in formation):
                raise ValueError('削除済みロールがあります。テンプレートを更新してください')
            self.apply_draft(replace(self.definition, formation=formation, light_party_limit=limit))
            await interaction.response.edit_message(**self.payload(), view=self)
        except (ValueError, OSError) as error:
            await interaction.response.send_message(str(error), ephemeral=True)

    async def choose_channel(self, interaction):
        channel_id = self._channels.values[0].id if self._channels.values else None
        self.definition = replace(self.definition, channel_id=channel_id)
        await interaction.response.edit_message(**self.payload(), view=self)

    async def choose_role(self, interaction):
        role = self._roles.values[0]
        role = self.state.GUILD.get_role(role.id)
        if role is None or role.managed or role.is_default():
            await interaction.response.send_message('編成用のロールを選択してください', ephemeral=True)
            return
        def apply(values):
            count = int(values[0])
            if not 0 <= count <= 99:
                raise ValueError('人数は0〜99人で指定してください')
            formation = dict(self.definition.formation or {})
            if count:
                formation[role.id] = count
            else:
                formation.pop(role.id, None)
            if not formation:
                raise ValueError('編成ロールを最低1つ設定してください')
            self.apply_draft(replace(self.definition, formation=formation))
        await interaction.response.send_modal(SetupModal(self, role.name[:40] + ' の人数', [
            ('編成人数（0で除外）', (self.definition.formation or {}).get(role.id, 1), True, False)], apply))

    @discord.ui.button(label='報告スレッド切替', style=discord.ButtonStyle.gray, row=0)
    async def toggle_feedback_threads(self, button, interaction):
        self.definition = replace(self.definition, create_feedback_threads=not self.definition.create_feedback_threads)
        await interaction.response.edit_message(**self.payload(), view=self)

    @discord.ui.button(label='この内容で保存', style=discord.ButtonStyle.success, row=4)
    async def commit(self, button, interaction):
        async def save():
            event = await self.save(self.definition)
            self.color = event.color
            return f'`{event.event_id[:8]}` {event.title} を保存しました。'
        await self.persist(interaction, save)


class AutoSetupView(SetupView):
    def __init__(self, state, user_id, settings, save):
        super().__init__(user_id, state.GUILD.id)
        self.settings, self.save = replace(settings, force_ids=list(settings.force_ids)), save
        self.load_error = getattr(state, 'auto_error', None)

    def render(self):
        s = self.settings
        feedback = '作成する' if s.create_feedback_threads else '作成しない'
        return (f'自動スケジュール設定（保存するまで反映されません）\n状態: {"有効" if s.enabled else "無効"}\n'
                f'兵団ID: {", ".join(map(str,s.force_ids)) or "未選択"}（0は全兵団枠）\n取得間隔: {s.refresh_hours}時間\n'
                f'編成時刻（手動作成の既定値）: 開始{s.formation_before}分前 / 募集: {s.recruit_before}分前 / リマインド: {str(s.remind_before)+"分前" if s.remind_before else "なし"} / 終了: {s.end_after}分後\n'
                f'テンプレート: {s.template or "Bot設定"} / 小規模定員: {s.light_party_limit or "テンプレートまたは既定"}\n'
                f'報告スレッドの既定値: {feedback}（自動・手動）'
                + (f'\n取得停止理由: {self.load_error}' if self.load_error else ''))

    @discord.ui.button(label='兵団・取得間隔', style=discord.ButtonStyle.primary, row=0)
    async def forces(self, button, interaction):
        def apply(values):
            ids = [int(v.strip()) for v in values[0].replace('，', ',').split(',') if v.strip()]
            updated = replace(self.settings, force_ids=sorted(set(ids)), refresh_hours=int(values[1]))
            updated.validate()
            self.settings = updated
        await interaction.response.send_modal(SetupModal(self, '自動募集の対象', [
            ('兵団ID（カンマ区切り、空欄で対象なし）', ','.join(map(str,self.settings.force_ids)), False, False),
            (f'取得間隔（1〜{MAX_REFRESH_HOURS}時間）', self.settings.refresh_hours, True, False)], apply))

    @discord.ui.button(label='進行・編成設定', style=discord.ButtonStyle.gray, row=0)
    async def timing(self, button, interaction):
        def apply(values):
            updated = replace(self.settings, recruit_before=int(values[0]), remind_before=int(values[1]), end_after=int(values[2]),
                              template=values[3].strip() or None, light_party_limit=int(values[4]) if values[4].strip() else None)
            updated.validate()
            self.settings = updated
        s = self.settings
        await interaction.response.send_modal(SetupModal(self, '自動イベントの設定', [
            ('開始何分前に募集するか', s.recruit_before, True, False), ('開始何分前に通知するか（0でなし）', s.remind_before, True, False),
            ('開始何分後に終了するか', s.end_after, True, False), ('編成テンプレート名（空欄でBot設定）', s.template or '', False, False),
            ('小規模定員（空欄でテンプレート・既定値）', s.light_party_limit, False, False)], apply))

    @discord.ui.button(label='編成時刻', style=discord.ButtonStyle.gray, row=0)
    async def formation_timing(self, button, interaction):
        def apply(values):
            updated = replace(self.settings, formation_before=int(values[0]))
            updated.validate()
            self.settings = updated
        await interaction.response.send_modal(SetupModal(self, '自動イベントの編成時刻', [
            ('開始何分前に編成するか（0で開始時）', self.settings.formation_before, True, False)], apply))

    @discord.ui.button(label='有効／無効を切替', style=discord.ButtonStyle.gray, row=0)
    async def toggle(self, button, interaction):
        self.settings = replace(self.settings, enabled=not self.settings.enabled)
        await interaction.response.edit_message(**self.payload(), view=self)

    @discord.ui.button(label='報告スレッドの既定値を切替', style=discord.ButtonStyle.gray, row=0)
    async def toggle_feedback_threads(self, button, interaction):
        self.settings = replace(self.settings, create_feedback_threads=not self.settings.create_feedback_threads)
        await interaction.response.edit_message(**self.payload(), view=self)

    @discord.ui.button(label='この内容で保存', style=discord.ButtonStyle.success, row=4)
    async def commit(self, button, interaction):
        async def save():
            self.save(self.settings)
            self.load_error = None
            return self.render().replace('（保存するまで反映されません）', '（保存済み）')
        await self.persist(interaction, save)
