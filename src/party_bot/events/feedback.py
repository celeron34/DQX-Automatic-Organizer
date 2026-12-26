"""Discord feedback threads created when a party event ends."""

import discord

from ..support_utils import markdownEsc


def feedback_thread_title(event, party_number, count=None):
    prefix = f"{event.starts_at:%Y/%m/%d %H:%M} "
    suffix = f" パーティ{party_number}"
    if count is not None:
        suffix += f"｜{count}周"
    title = " ".join(event.title.split())[:100 - len(prefix) - len(suffix)].rstrip()
    return f"{prefix}{title}{suffix}"


async def post_party_feedback(guild, event):
    if guild.feedback_channel_id is None:
        return
    parties = [party for party in event.parties or [] if party.thread is not None]
    if not parties:
        return
    channel = guild.GUILD.get_channel(guild.feedback_channel_id)
    forum = isinstance(channel, discord.ForumChannel)
    if not forum and not isinstance(channel, discord.TextChannel):
        raise ValueError("channels.party-feedback に同じサーバーのテキストまたはフォーラムチャンネルを指定してください")
    tags = []
    if forum and guild.feedback_tag_id is not None:
        tag = channel.get_tag(guild.feedback_tag_id)
        if tag is None:
            raise ValueError("party_feedback_tag_id のタグが感想フォーラムに見つかりません")
        tags.append(tag)
    if forum and channel.flags.require_tag and not tags:
        raise ValueError("タグ必須の感想フォーラムでは party_feedback_tag_id を指定してください")

    failures = []
    mentions = discord.AllowedMentions.none()
    for party in parties:
        if party.thread.parent_id == channel.id:
            failures.append(f"パーティ{party.number}（感想の投稿先とパーティスレッドの親チャンネルが同じです）")
            continue
        title = feedback_thread_title(event, party.number)
        content = (f"[パーティスレッド]({party.thread.jump_url})\n"
                   "周回の感想を、このスレッドに投稿してください。\n"
                   "周回数の登録・修正は `/f-rounds count:周回数` を使用してください。")
        try:
            if forum:
                thread = await channel.create_thread(name=title, content=content, applied_tags=tags,
                                                     allowed_mentions=mentions)
            else:
                starter = await channel.send(f"**{markdownEsc(title)}**", allowed_mentions=mentions)
                thread = await starter.create_thread(name=title)
            event.feedback_threads[thread.id] = party.number
            event.checkpoint()
            if not forum:
                await thread.send(content, allowed_mentions=mentions)
            await party.thread.send(f"[周回の感想スレッド]({thread.jump_url})", allowed_mentions=mentions)
        except discord.HTTPException as error:
            failures.append(f"パーティ{party.number}（{error}）")
    if failures:
        raise RuntimeError("感想スレッドの作成・リンクに失敗しました: " + "、".join(failures))
