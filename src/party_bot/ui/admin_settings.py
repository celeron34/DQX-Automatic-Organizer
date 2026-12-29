"""Private editor for the party bot's administrator-only settings."""
import logging

import discord

from bot_common.messages import message_box
from ..events.feedback import read_feedback_message
from ..services.settings import (
    DEFAULT_FEEDBACK_MESSAGE, PARTY_CHANNEL_SETTINGS, RECRUITMENT_EMOJIS,
    RECRUITMENT_ROLES, RECRUITMENT_SETTINGS,
)
from ..support_utils import markdownEsc
from .setup import SetupModal


FEEDBACK_MESSAGE = "feedback-message"
SETTING_LABELS = {
    **{key: f"投稿先・{label}" for key, (label, _) in PARTY_CHANNEL_SETTINGS.items()},
    **{key: label for key, (label, _) in RECRUITMENT_SETTINGS.items()},
    FEEDBACK_MESSAGE: "報告スレッドの案内文",
}


class FeedbackLinkModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="投稿から案内文を取り込む", timeout=600)
        self.view = view
        self.link = discord.ui.InputText(label="同じサーバー内のDiscord投稿リンク", max_length=150)
        self.add_item(self.link)

    async def callback(self, interaction):
        view = self.view
        if not await view.interaction_check(interaction):
            return
        view.saving = True
        try:
            await interaction.response.defer()
            text = await read_feedback_message(view.state.GUILD, self.link.value)
            view.save_feedback(text)
            await interaction.edit_original_response(**view.payload(), view=view)
        except ValueError as error:
            await interaction.followup.send(str(error), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        finally:
            view.saving = False


class AdminSettingsView(discord.ui.View):
    def __init__(self, app, state, user_id, validate_channel):
        super().__init__(timeout=600, disable_on_timeout=True)
        self.app, self.state, self.user_id = app, state, user_id
        self.validate_channel = validate_channel
        self.target = None
        self.forum_id = None
        self.status = None
        self.saving = False
        self.build_items()

    async def interaction_check(self, interaction):
        if (self.is_finished() or interaction.guild_id != self.state.GUILD.id
                or interaction.user.id != self.user_id
                or not interaction.user.guild_permissions.administrator):
            await interaction.response.send_message("この画面は開いた管理者だけが操作できます", ephemeral=True)
            return False
        if self.saving:
            await interaction.response.send_message("案内文を保存中です", ephemeral=True)
            return False
        return True

    def payload(self):
        lines = ["**パーティBotの管理者設定**"]
        if self.status:
            lines.append(self.status)
        if self.target == FEEDBACK_MESSAGE:
            lines.extend(["**現在の案内文**", self.state.feedback_message])
        else:
            lines.append("**投稿先**")
            for key, (label, _) in PARTY_CHANNEL_SETTINGS.items():
                setting = self.state.channel_settings[key]
                display = f"<#{setting.channel_id}>" if setting.channel_id else "未設定"
                if setting.tag_id is not None:
                    channel = self.state.GUILD.get_channel(setting.channel_id)
                    tag = channel.get_tag(setting.tag_id) if isinstance(channel, discord.ForumChannel) else None
                    name = markdownEsc(tag.name) if tag is not None else str(setting.tag_id)
                    display += f"（タグ「{name}」）"
                lines.append(f"{label}　{display}")
            lines.append("\n**募集ロール・絵文字**")
            for key, (label, attribute) in RECRUITMENT_SETTINGS.items():
                value = getattr(self.state, attribute)
                value_id = self.state.recruitment_settings[key]
                if value is None:
                    display = f"ID {value_id}（利用不可）" if value_id else "未設定"
                else:
                    display = f"<@&{value_id}>" if key in RECRUITMENT_ROLES else str(value)
                lines.append(f"{label}　{display}")
            if self.forum_id is not None:
                lines.append(f"\n<#{self.forum_id}> に付けるタグを選んでください。")
        return {**message_box("\n".join(lines)), "allowed_mentions": discord.AllowedMentions.none()}

    def build_items(self):
        self.clear_items()
        self.add_select(self.choose_target, row=0, placeholder="変更する項目を選ぶ", options=[
            discord.SelectOption(label=label, value=key, default=key == self.target)
            for key, label in SETTING_LABELS.items()
        ])
        if self.target in PARTY_CHANNEL_SETTINGS:
            channel_types = [discord.ChannelType.text]
            if self.target == "party":
                channel_types.append(discord.ChannelType.category)
            elif self.target == "party-feedback":
                channel_types.append(discord.ChannelType.forum)
            self.add_select(self.choose_channel, row=1, placeholder="投稿先を選んで保存",
                            select_type=discord.ComponentType.channel_select, channel_types=channel_types)
            forum = self.state.GUILD.get_channel(self.forum_id) if self.forum_id is not None else None
            if isinstance(forum, discord.ForumChannel):
                self.add_select(self.choose_tag, row=2, placeholder="タグを選んで保存", options=[
                    discord.SelectOption(label=tag.name, value=str(tag.id)) for tag in forum.available_tags
                ])
                if not forum.flags.require_tag:
                    self.add_button("タグなしで保存", self.save_untagged)
        elif self.target in RECRUITMENT_ROLES:
            self.add_select(self.choose_role, row=1, placeholder="ロールを選んで保存",
                            select_type=discord.ComponentType.role_select)
        elif self.target in RECRUITMENT_EMOJIS:
            emoji_options = [
                discord.SelectOption(label=emoji.name, value=str(emoji.id), emoji=str(emoji))
                for emoji in self.state.GUILD.emojis if emoji.is_usable()
            ][:25]
            if emoji_options:
                self.add_select(self.choose_emoji, row=1, placeholder="絵文字を選んで保存", options=emoji_options)
            self.add_button("名前・IDで絵文字を指定", self.open_emoji_modal)
        elif self.target == FEEDBACK_MESSAGE:
            self.add_button("投稿リンクから取り込む", self.open_feedback_modal)
            self.add_button("既定の案内文に戻す", self.reset_feedback)

    def add_select(self, choose, **kwargs):
        select = discord.ui.Select(**kwargs)

        async def callback(interaction):
            try:
                if select not in self.children:
                    raise ValueError("現在の設定項目から選び直してください")
                values = select.values
                if not values:
                    raise ValueError("候補から選び直してください")
                await choose(interaction, values[0])
            except ValueError as error:
                await interaction.response.send_message(str(error), ephemeral=True)

        select.callback = callback
        self.add_item(select)

    def add_button(self, label, action):
        button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, row=3)

        async def callback(interaction):
            try:
                if button not in self.children:
                    raise ValueError("現在の設定項目から選び直してください")
                await action(interaction)
            except ValueError as error:
                await interaction.response.send_message(str(error), ephemeral=True)

        button.callback = callback
        self.add_item(button)

    def save(self, store, *args):
        try:
            store.save(self.state.GUILD.id, *args)
        except (OSError, ValueError) as error:
            logging.exception("Could not save administrator settings")
            raise ValueError("設定を保存できませんでした") from error

    async def choose_target(self, interaction, target):
        self.target, self.forum_id, self.status = target, None, None
        self.build_items()
        await interaction.response.edit_message(**self.payload(), view=self)

    async def choose_channel(self, interaction, selected):
        channel = self.state.GUILD.get_channel(selected.id)
        if self.target == "party-feedback" and isinstance(channel, discord.ForumChannel) and channel.available_tags:
            self.forum_id, self.status = channel.id, None
            self.build_items()
        else:
            self.save_channel(channel)
        await interaction.response.edit_message(**self.payload(), view=self)

    def save_channel(self, channel, tag=None):
        setting = self.validate_channel(self.state, self.target, channel, tag)
        self.save(self.app.channel_settings_store, self.target, setting)
        self.state.set_channel(self.target, setting, channel)
        self.forum_id, self.status = None, "投稿先を更新しました。"
        self.build_items()

    async def choose_tag(self, interaction, tag):
        self.save_channel(self.state.GUILD.get_channel(self.forum_id), tag)
        await interaction.response.edit_message(**self.payload(), view=self)

    async def save_untagged(self, interaction):
        self.save_channel(self.state.GUILD.get_channel(self.forum_id))
        await interaction.response.edit_message(**self.payload(), view=self)

    async def choose_role(self, interaction, selected):
        role = self.state.GUILD.get_role(selected.id)
        if role is None:
            raise ValueError("同じサーバーのロールを選択してください")
        self.save_recruitment(self.target, role)
        await interaction.response.edit_message(**self.payload(), view=self)

    def save_recruitment(self, target, value):
        self.save(self.app.recruitment_settings_store, target, value.id)
        self.state.set_recruitment_setting(target, value.id, value)
        self.status = "募集設定を更新しました。"

    def save_emoji(self, target, query):
        query = query.strip()
        emoji_id = int(query) if query.isascii() and query.isdecimal() else discord.PartialEmoji.from_str(query).id
        emojis = self.state.GUILD.emojis
        value = (discord.utils.get(emojis, id=emoji_id) if emoji_id is not None
                 else discord.utils.get(emojis, name=query.strip(":")))
        if value is None or not value.is_usable():
            raise ValueError("Botが利用できる同じサーバーのカスタム絵文字を選択してください")
        self.save_recruitment(target, value)

    async def choose_emoji(self, interaction, query):
        self.save_emoji(self.target, query)
        await interaction.response.edit_message(**self.payload(), view=self)

    async def open_emoji_modal(self, interaction):
        target = self.target
        await interaction.response.send_modal(SetupModal(
            self, SETTING_LABELS[target], [("絵文字の名前・ID・カスタム絵文字", None, True, False)],
            lambda values: self.save_emoji(target, values[0]),
        ))

    async def open_feedback_modal(self, interaction):
        await interaction.response.send_modal(FeedbackLinkModal(self))

    def save_feedback(self, text):
        self.save(self.app.feedback_message_store, text)
        self.state.feedback_message = text if text is not None else DEFAULT_FEEDBACK_MESSAGE
        self.status = "案内文を既定に戻しました。" if text is None else "案内文を保存しました。"

    async def reset_feedback(self, interaction):
        self.save_feedback(None)
        await interaction.response.edit_message(**self.payload(), view=self)
