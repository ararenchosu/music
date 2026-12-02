# -*- coding: utf-8 -*-
"""
resident.py — VC常駐ロジック v2

- 誰かがVCにいる間だけBOTが常駐し、全員いなくなったら退出する
- 対象VCは「自動（人がいるVC）」か「固定VC」を設定で切り替え
- 入退室あいさつ（読み上げキュー経由）
- v2の変更: 接続失敗のログを「タイムアウト」と「その他」で分けた。
  接続の合図は通るのに音声が届かないホスト問題と、コードの問題を
  ログだけで切り分けられるようにするため。
  self_deaf は False のまま（スピーカーミュート表示にしない）。
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord

from core import bot, store, ALONE_LEAVE_SEC, DEFAULT_VOICE
from speech import get_session, enqueue


def _humans(channel: discord.VoiceChannel) -> list:
    return [m for m in channel.members if not m.bot]


def target_channel(guild: discord.Guild, session) -> Optional[discord.VoiceChannel]:
    """今BOTがいるべきVCを返す（誰もいなければ None）。

    常駐モード（stay_247）の時は人がいなくても対象VCを返し続ける:
    固定VC > 今いるVC > 最後にいたVC（再起動後の復帰先）。
    手動退出（manual_left）中は None。
    """
    cfg = store.cfg(guild.id)
    if session.manual_left:
        return None
    stay = bool(cfg.get("stay_247"))
    fixed_id = cfg.get("target_vc_id")
    if fixed_id:
        ch = guild.get_channel(fixed_id)
        if ch is not None and (_humans(ch) or stay):
            return ch
        return None
    # 自動: 今いるVCにまだ人がいれば維持、いなければ一番人数が多いVCへ
    if session.connected() and session.voice.channel is not None:
        if _humans(session.voice.channel) or stay:
            return session.voice.channel
    best = None
    for ch in guild.voice_channels:
        n = len(_humans(ch))
        if n and (best is None or n > len(_humans(best))):
            best = ch
    if best is not None:
        return best
    if stay:
        last_id = cfg.get("last_vc_id")
        if last_id:
            ch = guild.get_channel(last_id)
            if ch is not None:
                return ch
    return None


def _remember_vc(guild: discord.Guild, channel: discord.VoiceChannel):
    """最後に接続したVCを覚える（常駐モードの復帰先）。"""
    cfg = store.cfg(guild.id)
    if cfg.get("last_vc_id") != channel.id:
        cfg["last_vc_id"] = channel.id
        store.save()


async def _clear_stale_voice(guild: discord.Guild, session):
    """guild 側に残った死んだボイスクライアントを掃除する。

    落ち方が中途半端だと guild.voice_client に接続できていない
    クライアントが残り続け、connect() が "Already connected to a
    voice channel." で失敗し続ける（音楽BOTで 2026-12-01 に発生した
    のと同じ現象。読み上げBOT側にも同じ対策を入れる）。
    """
    targets = []
    for vc in (guild.voice_client, session.voice):
        if vc is not None and vc not in targets and not vc.is_connected():
            targets.append(vc)
    for vc in targets:
        try:
            await vc.disconnect(force=True)
        except Exception:
            pass
    if session.voice is not None and not session.voice.is_connected():
        session.voice = None
    if guild.voice_client is not None and not guild.voice_client.is_connected():
        # force 切断でも登録が残る場合は、ボイス状態を直接クリアする
        try:
            await guild.change_voice_state(channel=None)
        except Exception:
            pass
        await asyncio.sleep(1)


async def _connect(session, channel: discord.VoiceChannel):
    """VC接続。タイムアウトは専用ログにする。"""
    try:
        await _clear_stale_voice(channel.guild, session)
        session.voice = await channel.connect(self_deaf=False)
        _remember_vc(channel.guild, channel)
    except asyncio.TimeoutError:
        print(f"⚠️ VC接続タイムアウト ({channel.guild.id}): 接続の合図は通ったが音声接続が30秒で切れた")
        session.voice = None
        raise
    except Exception as e:
        print(f"⚠️ VC接続に失敗 ({channel.guild.id}): {e}")
        session.voice = None
        raise


async def evaluate(guild: discord.Guild):
    """VCの状況に合わせて 接続 / 移動 / 退出予約 を行う。"""
    session = get_session(guild.id)
    target = target_channel(guild, session)
    if target is None:
        if session.connected():
            _schedule_leave(guild, session)
        return
    _cancel_leave(session)
    try:
        if not session.connected():
            await _connect(session, target)
        elif session.voice.channel.id != target.id:
            await session.voice.move_to(target)
            _remember_vc(guild, target)
    except Exception:
        pass  # 詳細は _connect がログ済み


def _cancel_leave(session):
    if session.alone_task and not session.alone_task.done():
        session.alone_task.cancel()
    session.alone_task = None


def _schedule_leave(guild: discord.Guild, session):
    if store.cfg(guild.id).get("stay_247"):
        return  # 常駐モードでは退出しない
    if session.alone_task and not session.alone_task.done():
        return

    async def _job():
        try:
            await asyncio.sleep(ALONE_LEAVE_SEC)
            if target_channel(guild, session) is None and session.connected():
                await leave(guild)
        except asyncio.CancelledError:
            pass

    session.alone_task = asyncio.create_task(_job())


async def leave(guild: discord.Guild):
    session = get_session(guild.id)
    session.manual_left = True   # 手動退出: 自動では戻らない（入室操作で解除）
    _cancel_leave(session)
    _cancel_rejoin(session)
    if session.voice and session.voice.is_connected():
        await session.voice.disconnect(force=True)
    session.voice = None


def _cancel_rejoin(session):
    if session.rejoin_task and not session.rejoin_task.done():
        session.rejoin_task.cancel()
    session.rejoin_task = None


def _schedule_rejoin(guild: discord.Guild, session):
    """想定外の切断からの自動復帰（常駐モードのみ、約10分間リトライ）。"""
    if session.rejoin_task and not session.rejoin_task.done():
        return

    async def _job():
        try:
            for _ in range(75):
                await asyncio.sleep(8)
                if session.manual_left or session.connected():
                    return
                if not store.cfg(guild.id).get("stay_247"):
                    return
                target = target_channel(guild, session)
                if target is None:
                    continue
                try:
                    await _connect(session, target)
                    print(f"🔁 読み上げBOT: VCへ自動復帰しました ({guild.id})")
                    return
                except Exception:
                    continue
        except asyncio.CancelledError:
            pass

    session.rejoin_task = asyncio.create_task(_job())


async def manual_join(guild: discord.Guild, member: discord.Member):
    """手動入室: 押した人のVCを優先し、無ければ通常の対象VCへ。

    BOT先行テスト用: 固定VCが指定されていれば、誰もいなくても
    そのVCに入れる（従来は誰もいないと「入室先がありません」で失敗した）。
    空のVCに入ったBOTは、誰かが入るまで evaluate が走らないので
    15秒の自動退出は始まらない。
    """
    session = get_session(guild.id)
    session.manual_left = False
    _cancel_leave(session)
    _cancel_rejoin(session)
    channel = None
    if member.voice and member.voice.channel:
        channel = member.voice.channel
    else:
        channel = target_channel(guild, session)
        if channel is None:
            fixed_id = store.cfg(guild.id).get("target_vc_id")
            if fixed_id:
                channel = guild.get_channel(fixed_id)
    if channel is None:
        raise discord.DiscordException("入室先のVCがありません（誰もVCにいません）")
    if not session.connected():
        await _connect(session, channel)
    elif session.voice.channel.id != channel.id:
        await session.voice.move_to(channel)
        _remember_vc(guild, channel)
    return channel


@bot.listen("on_ready")
async def _evaluate_all_on_ready():
    for guild in bot.guilds:
        await evaluate(guild)


JST = timezone(timedelta(hours=9), "JST")


def vc_notify_embed(member, before, after, hhmm):
    """VC入退出通知の embed を作る。移動は移動先への参加として扱う。"""
    if after.channel is not None:
        embed = discord.Embed(
            title="🟢 VC参加",
            description=(f"{member.mention} がVC {after.channel.mention} "
                         "に参加しました"),
            color=0x2ECC71)
    else:
        embed = discord.Embed(
            title="🔴 VC退出",
            description=(f"{member.mention} がVC {before.channel.mention} "
                         "から退出しました"),
            color=0xE74C3C)
    try:
        embed.set_thumbnail(url=member.display_avatar.url)
    except Exception:
        pass
    embed.set_footer(text=f"{hhmm} JST")
    return embed


async def _post_vc_notify(member, before, after, cfg):
    """VC入退出を embed で通知する（設定ONの時だけ）。

    送り先は /vc入退出チャンネル設定 で指定したチャンネル、
    未設定なら読み上げチャンネル。対象はサーバー内の全VC。
    """
    if not cfg.get("vc_notify"):
        return
    ch_id = cfg.get("vc_notify_channel_id") or cfg.get("read_channel_id")
    if not ch_id:
        return
    channel = member.guild.get_channel(int(ch_id))
    if channel is None:
        return
    hhmm = datetime.now(JST).strftime("%H:%M")
    try:
        await channel.send(embed=vc_notify_embed(member, before, after, hhmm))
    except Exception:
        pass


@bot.event
async def on_voice_state_update(member: discord.Member, before, after):
    guild = member.guild
    session = get_session(guild.id)
    cfg = store.cfg(guild.id)

    # BOT自身が想定外に切断されたら、常駐モードなら自動復帰を予約する
    if member.id == getattr(bot.user, "id", None):
        if before.channel is not None and after.channel is None:
            if session.voice is not None and not session.voice.is_connected():
                session.voice = None
            if cfg.get("stay_247") and not session.manual_left:
                _schedule_rejoin(guild, session)
        return

    # 人がVCに入ってきたら手動退出フラグを解除する（従来通り、退出は次の入室まで）
    if not member.bot and after.channel is not None \
            and (before.channel is None or before.channel.id != after.channel.id):
        session.manual_left = False

    # VC入退出のテキスト通知（全VC対象）
    if not member.bot and before.channel != after.channel:
        await _post_vc_notify(member, before, after, cfg)

    # あいさつ（BOTが既にいるVCへの出入りだけ）
    if not member.bot and cfg.get("greetings", True) and session.connected():
        bot_channel = session.voice.channel
        joined = (after.channel is not None and after.channel.id == bot_channel.id
                  and (before.channel is None or before.channel.id != bot_channel.id))
        left = (before.channel is not None and before.channel.id == bot_channel.id
                and (after.channel is None or after.channel.id != bot_channel.id))
        if joined:
            tmpl = cfg.get("greet_join_text") or "{name}さんが入りました"
            await enqueue(session, tmpl.replace("{name}", member.display_name),
                          cfg.get("default_voice", DEFAULT_VOICE), cfg.get("rate", "+0%"))
        elif left:
            tmpl = cfg.get("greet_leave_text") or "{name}さんが退出しました"
            await enqueue(session, tmpl.replace("{name}", member.display_name),
                          cfg.get("default_voice", DEFAULT_VOICE), cfg.get("rate", "+0%"))

    if not member.bot:
        await evaluate(guild)
