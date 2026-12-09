# -*- coding: utf-8 -*-
"""
invite.py — 導入リンクembed（自動更新）

/導入リンク（製作者専用）で投稿したembedを store に記録しておき、
サーバー数の増減やサポートリンクの変更に合わせて BOT が書き換える。
追跡できるのは最後に投稿した1件だけ。
"""

import discord

import store

INVITE_PERMISSIONS = 3492864


def invite_url(client_id: int) -> str:
    return (f"https://discord.com/oauth2/authorize?client_id={client_id}"
            f"&permissions={INVITE_PERMISSIONS}"
            "&scope=bot%20applications.commands")


def build_invite_embed(bot) -> discord.Embed:
    url = invite_url(bot.user.id)
    embed = discord.Embed(
        title="🔗 BOT導入リンク", color=discord.Color.blurple(),
        description=("このリンクからBOTをサーバーに導入できます。\n"
                     f"[導入リンクを開く]({url})"))
    embed.add_field(name="導入リンク（コピー用）", value=f"`{url}`",
                    inline=False)
    embed.add_field(name="現在の導入サーバー数",
                    value=f"{len(bot.guilds)} 件", inline=False)
    support = store.get_support_invite_url()
    if support:
        embed.add_field(name="サポートサーバー",
                        value=f"[サポートサーバー]({support})", inline=False)
    return embed


async def refresh_invite_embed(bot) -> None:
    """記録済みの導入リンクembedを最新の内容に書き換える。

    メッセージやチャンネルが消えていたら記録を消して終わる。
    失敗しても呼び出し元の処理は止めない。
    """
    loc = store.get_invite_message()
    if not loc:
        return
    try:
        channel = bot.get_channel(loc["channel_id"])
        if channel is None:
            channel = await bot.fetch_channel(loc["channel_id"])
        message = await channel.fetch_message(loc["message_id"])
        await message.edit(embed=build_invite_embed(bot))
    except (discord.NotFound, discord.Forbidden):
        store.clear_invite_message()
    except Exception as e:
        print(f"⚠️ 導入リンクembedの更新に失敗: {e}")
