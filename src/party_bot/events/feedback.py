"""Discord feedback threads created when a party event ends."""

import re

import discord

from bot_common.messages import message_box
from ..parties.models import LightParty
from ..services.settings import MAX_FEEDBACK_MESSAGE_LENGTH, ChannelSetting
from ..support_utils import markdownEsc


async def read_feedback_message(guild, link):
    match = re.fullmatch(
        r"https://(?:(?:www|ptb|canary)\.)?discord(?:app)?\.com/channels/"
        r"([0-9]{1,20})/([0-9]{1,20})/([0-9]{1,20})/?",
        link.strip().removeprefix("<").removesuffix(">"),
    )
    if match is None or int(match[1]) != guild.id:
        raise ValueError("同じサーバー内のDiscord投稿リンクを指定してください")
    channel_id, message_id = int(match[2]), int(match[3])
    try:
        channel = guild.get_channel_or_thread(channel_id) or await guild.fetch_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError("メッセージの投稿リンクを指定してください")
        message = await channel.fetch_message(message_id)
    except (discord.HTTPException, discord.InvalidData) as error:
        raise ValueError("投稿を読み込めませんでした。リンクとBotの閲覧・履歴閲覧権限を確認してください") from error
    if not message.content.strip():
        raise ValueError("本文のある投稿を指定してください")
    if len(message.content) > MAX_FEEDBACK_MESSAGE_LENGTH:
        raise ValueError(f"案内文に使う投稿の本文は{MAX_FEEDBACK_MESSAGE_LENGTH}文字以内にしてください")
    return message.content


def _feedback_party_name(party_numbers):
    if isinstance(party_numbers, int):
        return f"パーティ{party_numbers}"
    first, second = party_numbers
    return f"パーティ{first}・{second}（同盟）"


def feedback_thread_title(event, party_numbers, count=None):
    prefix = f"{event.starts_at:%Y/%m/%d %H:%M} "
    suffix = f" {_feedback_party_name(party_numbers)}"
    if count is not None:
        suffix += f"｜{count}周"
    title = " ".join(event.title.split())[:100 - len(prefix) - len(suffix)].rstrip()
    return f"{prefix}{title}{suffix}"


def feedback_post_content(title):
    return f"**{markdownEsc(title)}**"


def feedback_forum_tag(channel, tag_id):
    if tag_id is None:
        if channel.flags.require_tag:
            raise ValueError("タグ必須の感想フォーラムではタグを指定してください")
        return None
    tag = channel.get_tag(tag_id)
    if tag is None:
        raise ValueError("指定されたタグが感想フォーラムに見つかりません")
    return tag


def validate_feedback_destination(guild, channel, tag_query):
    if (not isinstance(channel, (discord.TextChannel, discord.ForumChannel))
            or channel.guild.id != guild.GUILD.id):
        raise ValueError("同じサーバーのテキストまたはフォーラムチャンネルを指定してください")
    if channel.id == getattr(guild.PARTY_CH, "id", None):
        raise ValueError("募集先とは別のチャンネルを指定してください")
    permissions = channel.permissions_for(guild.GUILD.me)
    if not (permissions.view_channel and permissions.send_messages and permissions.send_messages_in_threads):
        raise ValueError("投稿先でBotにチャンネルの閲覧・投稿・スレッド内投稿の権限が必要です")
    if not permissions.embed_links:
        raise ValueError("感想の投稿先でBotに埋め込みリンクの権限が必要です")
    if isinstance(channel, discord.TextChannel):
        if not permissions.create_public_threads:
            raise ValueError("テキストチャンネルでBotに公開スレッドの作成権限が必要です")
        if tag_query is not None:
            raise ValueError("タグはフォーラムチャンネルで指定できます")
        return ChannelSetting(channel.id)

    tag_id = None
    if tag_query is not None:
        query = tag_query.strip().casefold()
        matches = [tag for tag in channel.available_tags if str(tag.id) == query or tag.name.casefold() == query]
        if len(matches) != 1:
            raise ValueError("指定したフォーラムのタグを候補から選択してください")
        tag_id = matches[0].id
    tag = feedback_forum_tag(channel, tag_id)
    if tag is not None and tag.moderated and not permissions.manage_threads:
        raise ValueError("このタグを付けるにはBotにスレッドの管理権限が必要です")
    return ChannelSetting(channel.id, tag_id)


def _feedback_roster_parts(content):
    limit = 4096  # Discord embed description limit.
    while len(content) > limit:
        end = content.rfind("\n", 0, limit + 1)
        if end <= 0:
            end = limit
        yield content[:end]
        content = content[end:].lstrip("\n")
    if content:
        yield content


def _feedback_groups(parties):
    remaining = set(parties)
    for party in parties:
        if party not in remaining:
            continue
        remaining.remove(party)
        partner = party.alliance if isinstance(party, LightParty) else None
        if isinstance(partner, LightParty) and partner in remaining and partner.alliance is party:
            remaining.remove(partner)
            yield tuple(sorted((party, partner), key=lambda member: member.number))
        else:
            yield (party,)


async def post_party_feedback(guild, event):
    settings = guild.channel_settings.get("party-feedback")
    if settings is None or settings.channel_id is None:
        return
    parties = event.parties or []
    if not any(party.thread is not None for party in parties):
        return
    channel = guild.GUILD.get_channel(settings.channel_id)
    forum = isinstance(channel, discord.ForumChannel)
    if not forum and not isinstance(channel, discord.TextChannel):
        raise ValueError("感想の投稿先には同じサーバーのテキストまたはフォーラムチャンネルを指定してください")
    tag = feedback_forum_tag(channel, settings.tag_id) if forum else None
    try:
        roles = event.roles(guild)
    except ValueError:
        roles = guild.ROLES

    failures = []
    mentions = discord.AllowedMentions.none()
    feedback_message = guild.feedback_message
    for group in _feedback_groups(parties):
        linked_parties = [party for party in group if party.thread is not None]
        if not linked_parties:
            continue
        allied = len(group) == 2
        party_numbers = (group[0].number, group[1].number) if allied else group[0].number
        party_name = _feedback_party_name(party_numbers)
        if any(party.thread.parent_id == channel.id for party in linked_parties):
            failures.append(f"{party_name}（感想の投稿先とパーティスレッドの親チャンネルが同じです）")
            continue
        title = feedback_thread_title(event, party_numbers)
        links = []
        for party in linked_parties:
            label = f"パーティ{party.number}のスレッド" if allied else "パーティスレッド"
            links.append(f"[{label}]({party.thread.jump_url})")
        links_text = "\n".join(links)
        guide = f"{feedback_message}\n周回数の登録・修正は `/f-rounds count:周回数` を使用してください。"
        guide_text = f"{links_text}\n{guide}"
        roster = "\n\n".join(party.getPartyMessage(roles) for party in group)
        parts = _feedback_roster_parts(roster)
        first_message = message_box(next(parts), event=event)
        first_message["content"] = "## 終了時のパーティ編成"
        try:
            if forum:
                thread = await channel.create_thread(name=title, **first_message,
                                                     applied_tags=[tag] if tag else [], allowed_mentions=mentions)
            else:
                starter = await channel.send(feedback_post_content(title), allowed_mentions=mentions)
                thread = await starter.create_thread(name=title)
            event.feedback_threads[thread.id] = party_numbers
            event.checkpoint()
            if not forum:
                await thread.send(**first_message, allowed_mentions=mentions)
            for part in parts:
                await thread.send(**message_box(part, event=event), allowed_mentions=mentions)
            if len(guide_text) <= 2000:
                await thread.send(guide_text, allowed_mentions=mentions)
            else:
                guide_message = message_box(guide, event=event)
                guide_message["content"] = links_text
                await thread.send(**guide_message, allowed_mentions=mentions)
        except discord.HTTPException as error:
            failures.append(f"{party_name}（{error}）")
            continue
        for party in linked_parties:
            try:
                await party.thread.send(f"[周回の感想スレッド]({thread.jump_url})", allowed_mentions=mentions)
            except discord.HTTPException as error:
                failures.append(f"パーティ{party.number}（{error}）")
    if failures:
        raise RuntimeError("感想スレッドの作成・リンクに失敗しました: " + "、".join(failures))
