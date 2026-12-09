# -*- coding: utf-8 -*-
"""
slots.py — 同時再生の枠管理（上限・2時間ルール・クールダウン）

- 同時再生は最大 MAX_SLOTS 件（永久サーバーは数えない・常に対象外）。
- 満員の間は新しい再生を開始できない（ensure_voice の入口で弾く）。
- 満員の状態で、再生開始から SESSION_LIMIT を超えたサーバーは
  監視ループが停止＋VC退出させ、COOLDOWN の間使えなくする。
- /キュー状況 で枠の使用状況を embed 表示する。
"""

import time

import discord
from discord.ext import commands

import store

PERMANENT_GUILD_ID = 1542788841465978880
MAX_SLOTS = 10
SESSION_LIMIT_SECONDS = 2 * 3600
COOLDOWN_SECONDS = 30 * 60

_SEPARATOR = "━━━━━━━━━━━━━━━━━━━━"


def is_permanent(guild_id: int) -> bool:
    return int(guild_id) == PERMANENT_GUILD_ID


def fmt_hms(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def fmt_ms(seconds: float) -> str:
    seconds = max(0, int(seconds))
    m, s = divmod(seconds, 60)
    return f"{m}:{s:02d}"


def _players():
    from player import PLAYERS
    return PLAYERS.values()


def session_elapsed(player) -> float:
    if not player.session_started_at:
        return 0.0
    return time.monotonic() - player.session_started_at


def active_sessions() -> list:
    """再生セッション中のプレイヤー（永久サーバーを除く、開始順）。"""
    result = [p for p in _players()
              if p.session_started_at and not is_permanent(p.guild_id)]
    result.sort(key=lambda p: p.session_started_at)
    return result


def permanent_player():
    for p in _players():
        if is_permanent(p.guild_id):
            return p if p.session_started_at else None
    return None


def check_start_allowed(guild_id: int) -> None:
    """新しい再生セッションを始めてよいか。ダメなら CommandError を投げる。

    ensure_voice の入口（セッション未開始の時だけ）から呼ばれる。
    """
    if is_permanent(guild_id):
        return
    remain = store.play_cooldown_remaining(guild_id)
    if remain > 0:
        raise commands.CommandError(
            f"クールダウン中です。あと {fmt_ms(remain)} で使用できます")
    if len(active_sessions()) >= MAX_SLOTS:
        raise commands.CommandError(
            f"ただいま{MAX_SLOTS}サーバーで再生中のため、空くまでお待ちください"
            "（/キュー状況 で確認できます）")


async def force_stop(bot, player) -> None:
    """2時間上限に達したサーバーを停止＋退出させ、クールダウンに入れる。"""
    from player import disconnect_player
    channel = None
    if player.text_channel_id:
        channel = bot.get_channel(player.text_channel_id)
    await disconnect_player(bot, player)
    store.set_play_cooldown(player.guild_id, COOLDOWN_SECONDS)
    print(f"⏰ 同時再生の上限により強制終了: guild={player.guild_id}")
    if channel is not None:
        try:
            await channel.send(
                "⏰ 混雑のため、2時間の上限で再生を終了しました。\n"
                "このサーバーは30分間使用できません"
                "（/キュー状況 で全体の状況が見れます）")
        except Exception:
            pass


async def enforce_limits(bot) -> None:
    """監視ループ用: 満員時に2時間を超えたセッションを終了させる。"""
    sessions = active_sessions()
    if len(sessions) < MAX_SLOTS:
        return
    for player in sessions:
        if session_elapsed(player) >= SESSION_LIMIT_SECONDS:
            try:
                await force_stop(bot, player)
            except Exception as e:
                print(f"⚠️ 強制終了に失敗 (guild={player.guild_id}): {e}")


async def refresh_status_embed(bot) -> None:
    """記録済みの /キュー状況 embedを最新の内容に書き換える（1分ごと）。

    メッセージやチャンネルが消えていたら記録を消して終わる。
    """
    loc = store.get_queue_status_message()
    if not loc:
        return
    try:
        channel = bot.get_channel(loc["channel_id"])
        if channel is None:
            channel = await bot.fetch_channel(loc["channel_id"])
        message = await channel.fetch_message(loc["message_id"])
        await message.edit(embed=build_status_embed(bot))
    except (discord.NotFound, discord.Forbidden):
        store.clear_queue_status_message()
    except Exception as e:
        print(f"⚠️ キュー状況embedの更新に失敗: {e}")


def _guild_name(bot, guild_id: int) -> str:
    guild = bot.get_guild(int(guild_id))
    if guild is not None and guild.name:
        return guild.name
    return f"ID:{guild_id}"


def _short(name: str, limit: int = 24) -> str:
    return name if len(name) <= limit else name[:limit - 1] + "…"


def build_status_embed(bot) -> discord.Embed:
    sessions = active_sessions()
    n = len(sessions)
    if n >= MAX_SLOTS:
        head = f"枠：{n} / {MAX_SLOTS} 使用中（満員）"
    else:
        head = f"枠：{n} / {MAX_SLOTS} 使用中（あと{MAX_SLOTS - n}件）"
    lines = [head, _SEPARATOR, "👑 永久サーバー"]
    perm = permanent_player()
    perm_name = _short(_guild_name(bot, PERMANENT_GUILD_ID))
    if perm is not None:
        lines.append(f"👑┊{perm_name}┊{fmt_hms(session_elapsed(perm))}┊")
    else:
        lines.append(f"👑┊{perm_name}┊-┊")
    lines.append(_SEPARATOR)
    lines.append("再生中")
    rows = []
    for i in range(MAX_SLOTS):
        if i < n:
            p = sessions[i]
            rows.append(
                f"{i + 1}┊{_short(_guild_name(bot, p.guild_id))}"
                f"┊{fmt_hms(session_elapsed(p))}┊")
        else:
            rows.append(f"{i + 1}┊空き┊-┊")
    lines.append("```\n" + "\n".join(rows) + "\n```")
    lines.append(_SEPARATOR)
    lines.append("クールダウン中")
    cooldowns = store.all_play_cooldowns()
    if cooldowns:
        for gid, remain in sorted(cooldowns.items(), key=lambda kv: -kv[1]):
            lines.append(
                f"・{_short(_guild_name(bot, int(gid)))}"
                f" — あと {fmt_ms(remain)} で使用可能")
    else:
        lines.append("・なし")
    return discord.Embed(
        title="🎧 同時再生の状況", color=discord.Color.blurple(),
        description="\n".join(lines))
