"""Role settings UI owned exclusively by the role management bot."""

from __future__ import annotations

import asyncio
import discord


class RoleManageView(discord.ui.View):
    """Persistent buttons for the configured, self-service roles only."""

    def __init__(self, roles: dict[str, dict]):
        if len(roles) > 23:
            raise ValueError("At most 23 self-service roles can be configured")
        super().__init__(timeout=None)
        self.roles = roles
        self.roleEmoji = {info['role']: info['emoji'] for info in roles.values()}
        self._lock = asyncio.Lock()
        for label, info in roles.items():
            role, emoji = info['role'], info['emoji']
            button = discord.ui.Button(
                label=label, emoji=emoji, style=discord.ButtonStyle.blurple,
                custom_id=f'role-toggle:{role.id}',
            )

            async def callback(interaction, role=role, label=label):
                await interaction.response.defer(ephemeral=True)
                async with self._lock:
                    if role in interaction.user.roles:
                        await interaction.user.remove_roles(role)
                        action = '削除'
                    else:
                        await interaction.user.add_roles(role)
                        action = '追加'
                await interaction.followup.send(
                    f'[{self.roleEmoji[role]}{label}] を{action}', ephemeral=True,
                )

            button.callback = callback
            self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            await interaction.response.send_message('サーバー内で操作してください', ephemeral=True)
            return False
        return True

    @discord.ui.button(label='ロール確認', style=discord.ButtonStyle.gray,
                       custom_id='role-check-configured')
    async def check_roles(self, button, interaction):
        lines = [f"{'✅' if info['role'] in interaction.user.roles else '❌'} {label}："
                 f"{'あり' if info['role'] in interaction.user.roles else 'なし'}"
                 for label, info in self.roles.items()]
        await interaction.response.send_message(
            embed=discord.Embed(title='ロールの確認',
                                description='\n'.join(lines) or 'ロールが設定されていません'),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label='オールクリア', style=discord.ButtonStyle.red,
                       custom_id='role-clear-configured')
    async def all_clear(self, button, interaction):
        await interaction.response.defer(ephemeral=True)
        async with self._lock:
            roles = [role for role in self.roleEmoji if role in interaction.user.roles]
            if roles:
                await interaction.user.remove_roles(*roles)
        await interaction.followup.send('設定対象のロールを全て削除しました', ephemeral=True)
