"""Private controls for editing a selected event."""
import discord

from .setup import SetupView


class EventRoleModal(discord.ui.Modal):
    def __init__(self, view, role, count):
        super().__init__(title=f'{role.name[:35]} の編成人数', timeout=600)
        self.view, self.role = view, role
        self.count = discord.ui.InputText(label='人数（0で除外）', value=str(count), max_length=2)
        self.add_item(self.count)

    async def callback(self, interaction):
        if not await self.view.interaction_check(interaction) or not await self.view.authorize(interaction, 'role'):
            return
        try:
            count = int(self.count.value)
        except ValueError:
            await interaction.response.send_message('人数は0〜99の整数で指定してください', ephemeral=True)
            return
        await self.view.persist(interaction, lambda: self.view.save_role(self.role, count))


class EventActionsView(SetupView):
    def __init__(self, state, event, user_id, *, editable, authorize, editor, save_role, cancel_event):
        super().__init__(user_id, state.GUILD.id)
        self.state, self.event, self.color = state, event, event.color
        self.authorize, self.editor, self.save_role, self.cancel_event = authorize, editor, save_role, cancel_event
        self.edit_details.disabled = not editable
        self.request_cancel.disabled = event.completed
        self.remove_item(self.confirm_cancel)

        roles = discord.ui.Select(select_type=discord.ComponentType.role_select, row=1, disabled=not editable,
                                  placeholder='編成ロールを選んで人数を変更')
        roles.callback = self.choose_role
        self.roles = roles
        self.add_item(roles)

    def render(self):
        event = self.event
        detail = f'`{event.event_id[:8]}` {event.title}\n{event.starts_at:%Y-%m-%d %H:%M}（日本時間）'
        if self.confirm_cancel in self.children:
            detail += '\nこのイベントを取り消すと、募集と編成が停止します。'
        return detail

    @discord.ui.button(label='詳細編集', style=discord.ButtonStyle.primary, row=0)
    async def edit_details(self, button, interaction):
        if not await self.authorize(interaction, 'edit'):
            return
        try:
            view = self.editor()
        except (ValueError, OSError) as error:
            await interaction.response.send_message(str(error), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        await interaction.response.edit_message(**view.payload(), view=view, allowed_mentions=discord.AllowedMentions.none())
        self.stop()

    async def choose_role(self, interaction):
        if not await self.authorize(interaction, 'role'):
            return
        roles = self.roles.values
        role = self.state.GUILD.get_role(roles[0].id) if roles else None
        if role is None or role.managed or role.is_default():
            await interaction.response.send_message('編成用のロールを選択してください', ephemeral=True)
            return
        try:
            info = self.event.roles(self.state).get(role)
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        await interaction.response.send_modal(EventRoleModal(self, role, info.count if info else 1))

    @discord.ui.button(label='イベントを取り消す', style=discord.ButtonStyle.secondary, row=0)
    async def request_cancel(self, button, interaction):
        if not await self.authorize(interaction, 'cancel'):
            return
        if button not in self.children:
            await interaction.response.defer()
            return
        self.remove_item(button)
        self.add_item(self.confirm_cancel)
        try:
            await interaction.response.edit_message(**self.payload(), view=self,
                                                     allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            self.remove_item(self.confirm_cancel)
            self.add_item(button)
            raise

    @discord.ui.button(label='取消を確定', style=discord.ButtonStyle.danger, row=0)
    async def confirm_cancel(self, button, interaction):
        if not await self.authorize(interaction, 'cancel'):
            return
        await self.persist(interaction, self.cancel_event)
