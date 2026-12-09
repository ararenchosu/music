# -*- coding: utf-8 -*-
"""
welcome.py — 参加時の案内

BOTが新しいサーバーに参加した時（on_guild_join）に1回だけ送る案内。
送り先は system_channel（送信可なら）、なければ送信できる最初の
テキストチャンネル。送れなければログだけ残して続行する。
サポートリンクは store の "support_invite_url"（未設定なら ""）を使い、
未設定の時はお問い合わせの行を出さない。
"""

import discord

import store

WELCOME_COLOR = 0x1DB954


def build_welcome_embed() -> discord.Embed:
    """参加時の案内emb。サポートリンクが未設定ならその行は出さない。"""
    embed = discord.Embed(
        title="🎵 音楽BOTが参加しました！", color=WELCOME_COLOR,
        description="YouTube / Spotify / SoundCloud の曲をVCで再生できるBOTです。")
    embed.add_field(
        name="はじめ方",
        value=("① 管理者が `/パネル設置` でパネルを設置\n"
               "② VCに入る\n"
               "③ パネルの「🔍 曲を検索」か `/再生` で曲を再生"),
        inline=False)
    embed.add_field(
        name="できること",
        value=("・プレイリスト再生（YouTube / Spotify / SoundCloud）\n"
               "・キュー / ループ / シャッフル / 音量 0〜200%\n"
               "・お気に入りとマイリスト（ユーザーごと）\n"
               "・歌詞表示\n"
               "・関連曲の自動再生（オートプレイ）\n"
               "・チャットに曲名を書くだけのリクエスト受付"),
        inline=False)
    embed.add_field(
        name="主なコマンド",
        value=("`/再生` 曲を再生・キュー追加\n"
               "`/パネル設置`（管理者）\n"
               "`/使い方パネル設置`（管理者）\n"
               "`/リクエストパネル設置`（管理者）\n"
               "`/設定`（管理者）\n"
               "`/ヘルプ`"),
        inline=False)
    url = store.get_support_invite_url()
    if url:
        embed.add_field(
            name="お問い合わせ",
            value=f"お問い合わせはこちら → [サポートサーバー]({url})",
            inline=False)
        embed.add_field(
            name="📜 利用規約・プライバシーポリシー",
            value=(f"利用規約とプライバシーポリシーは `/利用規約` `/プライバシーポリシー` コマンド、"
                   f"または [サポートサーバー]({url}) で確認できます。\n"
                   "本BOTを利用した時点で、利用規約に同意したものとみなします。"),
            inline=False)
    else:
        embed.add_field(
            name="📜 利用規約・プライバシーポリシー",
            value="本BOTを利用した時点で、利用規約に同意したものとみなします。",
            inline=False)
    return embed


def find_welcome_channel(guild: discord.Guild):
    """案内の送り先。system_channel（送信可）→ 送信できる最初のテキストチャンネル。"""
    me = guild.me
    if me is None:
        return None

    def _sendable(channel) -> bool:
        try:
            return (isinstance(channel, discord.TextChannel)
                    and channel.permissions_for(me).send_messages)
        except Exception:
            return False

    system = guild.system_channel
    if system is not None and _sendable(system):
        return system
    for channel in guild.text_channels:
        if _sendable(channel):
            return channel
    return None


async def send_welcome(guild: discord.Guild) -> bool:
    """参加時の案内を1回送る。送れなければログを残して False を返す。"""
    channel = find_welcome_channel(guild)
    if channel is None:
        print(f"⚠️ 参加時の案内を送れませんでした"
              f"（送信できるチャンネルがありません）: {guild.name} ({guild.id})")
        return False
    try:
        await channel.send(embed=build_welcome_embed())
        return True
    except Exception as e:
        print(f"⚠️ 参加時の案内送信に失敗: {guild.name} ({guild.id}): {e}")
        return False
