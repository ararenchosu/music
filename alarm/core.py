# -*- coding: utf-8 -*-
"""アラームBOT の土台（BOT本体・データ保存・アラーム計算・スケジューラ・発火処理）。

音楽BOTなどとは別アプリとして動く単体BOT。
トークンは環境変数 ALARM_DISCORD_TOKEN。

低遅延の工夫:
- 監視はポーリングではなく「次のアラーム時刻まで sleep」する方式（発火の誤差を最小化）
- 音源のストリームURLは発火30秒前に先読み解決してキャッシュ
- 常駐モード（VCに居座る）なら接続済みのため、発火とほぼ同時に再生開始
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import struct
import time
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord.ext import commands

# ===== スマホ表示パッチ（接続種別をモバイルに寄せる） =====
def _apply_mobile_status_patch() -> None:
    try:
        import discord.gateway as _gw
    except Exception:
        return
    _classes = []
    for _name in ("DiscordWebSocket", "DiscordClientWebSocket",
                  "DiscordShardWebSocket"):
        _found = getattr(_gw, _name, None)
        if _found is not None and _found not in _classes:
            _classes.append(_found)
    for cls in _classes:
        if getattr(cls, "_mobile_status_patched", False):
            continue
        _orig_send = cls.send_as_json

        async def _patched_send(self, data, _orig=_orig_send):
            try:
                if isinstance(data, dict) and data.get("op") == 2:
                    props = (data.get("d") or {}).get("properties")
                    if isinstance(props, dict):
                        props["os"] = "iOS"
                        props["browser"] = "Discord iOS"
                        props["device"] = "Discord iOS"
            except Exception:
                pass
            return await _orig(self, data)

        cls.send_as_json = _patched_send
        cls._mobile_status_patched = True


_apply_mobile_status_patch()

JST = timezone(timedelta(hours=9))
BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"
BEEP_FILE = BASE_DIR / "alarm_beep.wav"

try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG = "ffmpeg"

REPEAT_LABELS = {"once": "1回だけ", "daily": "毎日",
                 "weekday": "平日のみ", "weekend": "土日のみ"}
WEEKDAY_JA = "月火水木金土日"
MAX_ALARMS = 10

DEFAULT_GUILD_CONFIG: dict = {
    "panel_channel": 0,   # 時計パネルの設置チャンネルID
    "panel_message": 0,   # 時計パネルのメッセージID
    "default_sound": "",  # デフォルトのアラーム音（曲名/URL。空=内蔵ビープ音）
    "volume": 100,        # アラーム音量（%）
    "stay_vc_id": 0,      # 常駐VCのID（0=常駐しない）
    "alarms": [],         # {id,time,name,repeat,sound,vc_id,creator_id,enabled}
}

_data: dict = {"guilds": {}}


def load_data() -> dict:
    global _data
    for path in (DATA_FILE, DATA_FILE.with_suffix(".json.bak")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("guilds"), dict):
                _data["guilds"] = raw["guilds"]
                return _data
        except FileNotFoundError:
            continue
        except Exception as e:
            print(f"⚠️ {path.name} の読み込みに失敗: {e}")
    return _data


def save_data() -> None:
    try:
        if DATA_FILE.exists():
            shutil.copyfile(DATA_FILE, DATA_FILE.with_suffix(".json.bak"))
        tmp = DATA_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_data, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, DATA_FILE)
    except Exception as e:
        print(f"⚠️ data.json の保存に失敗: {e}")


def guild_config(guild_id: int) -> dict:
    key = str(guild_id)
    cfg = _data["guilds"].get(key)
    if cfg is None:
        cfg = {k: (list(v) if isinstance(v, list) else v)
               for k, v in DEFAULT_GUILD_CONFIG.items()}
        _data["guilds"][key] = cfg
        save_data()
    else:
        for k, v in DEFAULT_GUILD_CONFIG.items():
            cfg.setdefault(k, list(v) if isinstance(v, list) else v)
    return cfg


def set_guild_config(guild_id: int, **kwargs) -> dict:
    cfg = guild_config(guild_id)
    cfg.update(kwargs)
    save_data()
    return cfg


def all_guild_ids() -> list:
    return [int(g) for g in _data["guilds"].keys()]


# ---------------------------------------------------------------- アラーム計算
def now_jst() -> datetime:
    return datetime.now(JST)


def parse_hhmm(text: str):
    """「7:00」「07:00」「7時」「700」などを (時, 分) にする。失敗したら None。"""
    t = (text or "").strip().replace("：", ":").replace("時", ":").replace("分", "")
    try:
        if ":" in t:
            h, m = t.split(":", 1)
            hh, mm = int(h), int(m or 0)
        else:
            v = int(t)
            if v >= 100:
                hh, mm = divmod(v, 100)
            else:
                hh, mm = v, 0
    except (TypeError, ValueError):
        return None
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


def next_fire(alarm: dict, now: datetime):
    """アラームの次回発火時刻（JST）。発火予定が無ければ None。"""
    if not alarm.get("enabled", True):
        return None
    parsed = parse_hhmm(str(alarm.get("time", "")))
    if parsed is None:
        return None
    hh, mm = parsed
    base = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    repeat = alarm.get("repeat", "once")
    if repeat == "once":
        # 1回だけは今日のその時刻のみ。過ぎていたら期限切れ
        return base if base > now else None
    for add in range(0, 8):
        cand = base + timedelta(days=add)
        if cand <= now:
            continue
        wd = cand.weekday()
        if repeat == "weekday" and wd >= 5:
            continue
        if repeat == "weekend" and wd < 5:
            continue
        return cand
    return None


def guild_alarms(guild_id: int) -> list:
    return guild_config(guild_id).setdefault("alarms", [])


def add_alarm(guild_id: int, **fields) -> dict:
    cfg = guild_config(guild_id)
    alarms = cfg.setdefault("alarms", [])
    alarm = {"id": int(time.time() * 1000), "time": "", "name": "",
             "repeat": "once", "sound": "", "vc_id": 0, "creator_id": 0,
             "enabled": True}
    alarm.update(fields)
    alarms.append(alarm)
    save_data()
    notify_alarms_changed()
    return alarm


def remove_alarm(guild_id: int, alarm_id: int) -> bool:
    alarms = guild_alarms(guild_id)
    for i, a in enumerate(alarms):
        if a.get("id") == alarm_id:
            alarms.pop(i)
            save_data()
            notify_alarms_changed()
            return True
    return False


def get_alarm(guild_id: int, alarm_id: int):
    for a in guild_alarms(guild_id):
        if a.get("id") == alarm_id:
            return a
    return None


def next_alarm_for_guild(guild_id: int, now: datetime):
    """(アラーム, 発火時刻) のうち一番近いもの。無ければ (None, None)。"""
    best, best_dt = None, None
    for a in guild_alarms(guild_id):
        dt = next_fire(a, now)
        if dt is not None and (best_dt is None or dt < best_dt):
            best, best_dt = a, dt
    return best, best_dt


# ---------------------------------------------------------------- 音源
_stream_cache: dict = {}  # query/url -> (stream_url, 有効期限epoch)


async def resolve_stream(query: str):
    """曲名/URL から再生用ストリームURLを解決する（30分キャッシュ）。"""
    now = time.time()
    hit = _stream_cache.get(query)
    if hit and hit[1] > now:
        return hit[0]
    try:
        import yt_dlp
    except Exception:
        return None

    def _extract():
        opts = {"format": "bestaudio/best", "noplaylist": True, "quiet": True,
                "no_warnings": True, "skip_download": True}
        target = query if query.startswith("http") else f"ytsearch1:{query}"
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target, download=False)
        if info and "entries" in info:
            entries = [e for e in info["entries"] if e]
            info = entries[0] if entries else None
        return (info or {}).get("url")

    try:
        url = await asyncio.get_event_loop().run_in_executor(None, _extract)
    except Exception as e:
        print(f"⚠️ アラーム音の解決に失敗: {e}")
        return None
    if url:
        _stream_cache[query] = (url, now + 1800)
    return url


def ensure_beep_file() -> Path:
    """内蔵ビープ音（880Hzのピッピッ音・約12秒）を生成する。"""
    if BEEP_FILE.exists():
        return BEEP_FILE
    rate = 48000
    frames = bytearray()
    total_beeps = 8
    for b in range(total_beeps):
        for i in range(int(rate * 0.35)):  # 音が鳴る部分
            t = i / rate
            env = min(1.0, i / (rate * 0.02), (rate * 0.35 - i) / (rate * 0.02))
            v = int(12000 * env * math.sin(2 * math.pi * 880 * t))
            frames += struct.pack("<h", v)
        for i in range(int(rate * 0.65)):  # 無音部分
            frames += struct.pack("<h", 0)
    with wave.open(str(BEEP_FILE), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return BEEP_FILE


# ---------------------------------------------------------------- スケジューラと発火
_scheduler_event = asyncio.Event()
_ringing: dict = {}  # guild_id -> {"alarm_id": int, "voice": VoiceClient}
_loops_started = False


def notify_alarms_changed() -> None:
    _scheduler_event.set()


async def _sleep_until(target: datetime) -> bool:
    """target まで寝る。アラーム変更で起こされたら True を返す。"""
    delay = (target - now_jst()).total_seconds()
    if delay <= 0:
        return False
    try:
        await asyncio.wait_for(_scheduler_event.wait(), timeout=delay)
        return True
    except asyncio.TimeoutError:
        return False


def _cleanup_expired_once() -> None:
    """時刻を過ぎた「1回だけ」アラームを無効化する（BOT停止中に過ぎた分）。"""
    now = now_jst()
    changed = False
    for gid in all_guild_ids():
        for a in guild_alarms(gid):
            if a.get("repeat") == "once" and a.get("enabled", True) \
                    and next_fire(a, now) is None:
                a["enabled"] = False
                changed = True
    if changed:
        save_data()


async def scheduler_loop(bot: commands.Bot) -> None:
    while True:
        try:
            _scheduler_event.clear()
            _cleanup_expired_once()
            now = now_jst()
            nearest = None  # (発火時刻, guild_id, アラーム)
            for gid in all_guild_ids():
                a, dt = next_alarm_for_guild(gid, now)
                if a is not None and (nearest is None or dt < nearest[0]):
                    nearest = (dt, gid, a)
            if nearest is None:
                await _sleep_until(now + timedelta(hours=1))
                continue
            fire_dt, gid, alarm = nearest
            # 発火30秒前に音源を先読み解決しておく
            if await _sleep_until(fire_dt - timedelta(seconds=30)):
                continue
            if now_jst() < fire_dt:
                query = alarm.get("sound") or guild_config(gid).get("default_sound")
                if query:
                    await resolve_stream(query)
                if await _sleep_until(fire_dt):
                    continue
            await fire_alarm(bot, gid, alarm)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"⚠️ スケジューラでエラー: {e}")
            await asyncio.sleep(5)


async def fire_alarm(bot: commands.Bot, guild_id: int, alarm: dict) -> None:
    """アラームを発火する: VCで音を鳴らす（無理ならパネルチャンネルへ通知）。"""
    from panel import update_clock_panel
    guild = bot.get_guild(guild_id)
    if guild is None:
        return
    cfg = guild_config(guild_id)
    label = alarm.get("name") or "アラーム"
    if alarm.get("repeat") == "once":
        remove_alarm(guild_id, alarm.get("id"))
    # 参加先VCの決定: 作成者が今いるVC → アラーム保存VC → 常駐VC
    target = None
    creator = guild.get_member(int(alarm.get("creator_id") or 0))
    if creator is not None and creator.voice and creator.voice.channel:
        target = creator.voice.channel
    if target is None and alarm.get("vc_id"):
        ch = guild.get_channel(int(alarm["vc_id"]))
        if isinstance(ch, discord.VoiceChannel):
            target = ch
    if target is None and cfg.get("stay_vc_id"):
        ch = guild.get_channel(int(cfg["stay_vc_id"]))
        if isinstance(ch, discord.VoiceChannel):
            target = ch
    panel_ch = guild.get_channel(int(cfg.get("panel_channel") or 0))
    if target is None:
        if panel_ch is not None:
            try:
                await panel_ch.send(
                    f"⏰ **{alarm.get('time')} {label}** の時間になりました"
                    "（参加先のVCが分からなかったため、音は鳴らせませんでした）")
            except Exception:
                pass
        await update_clock_panel(bot, guild_id)
        return
    try:
        vc = guild.voice_client
        if vc is not None and vc.channel != target:
            await vc.move_to(target)
        if vc is None:
            vc = await target.connect()
    except Exception as e:
        print(f"⚠️ アラーム発火時のVC接続に失敗: {e}")
        await update_clock_panel(bot, guild_id)
        return
    # 音源の用意（指定音 → 解決済みURL / 内蔵ビープ）
    query = alarm.get("sound") or cfg.get("default_sound")
    source = None
    if query:
        url = await resolve_stream(query)
        if url:
            source = discord.FFmpegPCMAudio(
                url, executable=FFMPEG,
                before_options="-reconnect 1 -reconnect_streamed 1 "
                               "-reconnect_delay_max 5",
                options="-vn")
    if source is None:
        source = discord.FFmpegPCMAudio(str(ensure_beep_file()),
                                        executable=FFMPEG)
    volume = max(0.0, min(2.0, int(cfg.get("volume", 100)) / 100))
    try:
        if vc.is_playing():
            vc.stop()
        vc.play(discord.PCMVolumeTransformer(source, volume=volume))
        _ringing[guild_id] = {"alarm_id": alarm.get("id"), "voice": vc}
        if panel_ch is not None:
            try:
                await panel_ch.send(
                    f"⏰ **{alarm.get('time')} {label}** の時間になりました！")
            except Exception:
                pass
        asyncio.create_task(_after_ring(bot, guild_id, vc))
    except Exception as e:
        print(f"⚠️ アラーム音の再生に失敗: {e}")
    await update_clock_panel(bot, guild_id)


async def _after_ring(bot: commands.Bot, guild_id: int, vc) -> None:
    """再生が終わったら後片付け（常駐でなければ退出）。"""
    try:
        while vc.is_connected() and (vc.is_playing() or vc.is_paused()):
            await asyncio.sleep(1)
    except Exception:
        pass
    state = _ringing.get(guild_id)
    if state is not None and state.get("voice") is vc:
        _ringing.pop(guild_id, None)
    cfg = guild_config(guild_id)
    if not cfg.get("stay_vc_id"):
        try:
            if vc.is_connected():
                await vc.disconnect()
        except Exception:
            pass
    from panel import update_clock_panel
    await update_clock_panel(bot, guild_id)


async def stop_alarm(bot: commands.Bot, guild_id: int) -> bool:
    """鳴動中のアラームを止める。止めたら True。"""
    guild = bot.get_guild(guild_id)
    if guild is None or guild.voice_client is None:
        _ringing.pop(guild_id, None)
        return False
    vc = guild.voice_client
    was = vc.is_playing() or guild_id in _ringing
    if vc.is_playing():
        vc.stop()
    _ringing.pop(guild_id, None)
    if not guild_config(guild_id).get("stay_vc_id"):
        try:
            await vc.disconnect()
        except Exception:
            pass
    return was


def is_ringing(guild_id: int) -> bool:
    return guild_id in _ringing


# ---------------------------------------------------------------- 時計パネルの定期更新
async def clock_loop(bot: commands.Bot) -> None:
    from panel import update_clock_panel
    while True:
        try:
            now = now_jst()
            wait = 60 - now.second + 0.3
            await asyncio.sleep(wait)
            for gid in all_guild_ids():
                cfg = guild_config(gid)
                if cfg.get("panel_channel"):
                    await update_clock_panel(bot, gid)
                # 常駐VCが設定されているのに未接続なら繋ぎ直す
                stay = int(cfg.get("stay_vc_id") or 0)
                if stay:
                    guild = bot.get_guild(gid)
                    if guild is not None and guild.voice_client is None:
                        ch = guild.get_channel(stay)
                        if isinstance(ch, discord.VoiceChannel):
                            try:
                                await ch.connect()
                            except Exception:
                                pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"⚠️ 時計ループでエラー: {e}")
            await asyncio.sleep(10)


def start_loops(bot: commands.Bot) -> None:
    global _loops_started
    if _loops_started:
        return
    _loops_started = True
    asyncio.create_task(scheduler_loop(bot))
    asyncio.create_task(clock_loop(bot))


load_data()


class AlarmBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()  # voice_states を含む（特権不要）
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        from panel import ClockPanelView, setup
        self.add_view(ClockPanelView(self))
        setup(self)
        synced = await self.tree.sync()
        print(f"🔁 スラッシュコマンドを同期しました: {len(synced)}件")

    async def on_ready(self) -> None:
        print(f"✅ ログイン: {self.user} (ID: {self.user.id})")
        ensure_beep_file()
        start_loops(self)
        try:
            from panel import redraw_all_panels
            await redraw_all_panels(self)
        except Exception as e:
            print(f"⚠️ パネル再描画でエラー: {e}")
