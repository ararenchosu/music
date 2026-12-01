# -*- coding: utf-8 -*-
"""情報BOTの土台（BOT本体・データ保存・パネル/ログの共通基盤）。

音楽BOT・読み上げBOT・ロールBOTとは別アプリとして動く単体BOT。
トークンは環境変数 INFO_DISCORD_TOKEN。
天気・地震・ニュースなど外部APIを使う情報機能を11個まとめたもの。
各機能は「説明パネル（常設）＋ログ送信」で統一し、ログがパネルを
埋もれさせないよう、送信直後に説明パネルを最下部へ再設置する。
"""
from __future__ import annotations

import asyncio
import json
import os
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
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

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"
JST = timezone(timedelta(hours=9))


def now_jst() -> datetime:
    return datetime.now(JST)


# ---------------------------------------------------------------- データ保存
_data: dict = {"guilds": {}, "monitors": {"quake_ids": [], "tsunami_ids": []}}

# 天気・警報で使う地域の初期値（ユーザーの地元）
DEFAULT_AREA = {"place": "加古川", "lat": 34.7566, "lon": 134.8412,
                "admin1": "兵庫県", "office": "280000"}

FEATURE_DEFAULT = {"panel_channel": 0, "panel_message": 0, "log_channel": 0,
                   "settings": {}}


def load_data() -> dict:
    global _data
    try:
        raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if isinstance(raw.get("guilds"), dict):
                _data["guilds"] = raw["guilds"]
            if isinstance(raw.get("monitors"), dict):
                _data["monitors"].update(raw["monitors"])
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"⚠️ data.json の読み込みに失敗（初期状態で開始）: {e}")
    return _data


def save_data() -> None:
    try:
        tmp = DATA_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_data, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, DATA_FILE)
    except Exception as e:
        print(f"⚠️ data.json の保存に失敗: {e}")


def data() -> dict:
    return _data


def guild_config(guild_id: int) -> dict:
    key = str(guild_id)
    cfg = _data["guilds"].get(key)
    if cfg is None:
        cfg = {"features": {}, "area": dict(DEFAULT_AREA)}
        _data["guilds"][key] = cfg
        save_data()
    cfg.setdefault("features", {})
    cfg.setdefault("area", dict(DEFAULT_AREA))
    return cfg


def feature_cfg(guild_id: int, key: str) -> dict:
    cfg = guild_config(guild_id)
    feat = cfg["features"].get(key)
    if feat is None:
        feat = dict(FEATURE_DEFAULT)
        feat["settings"] = {}
        cfg["features"][key] = feat
        save_data()
    feat.setdefault("settings", {})
    return feat


load_data()


# ---------------------------------------------------------------- HTTP
_session: aiohttp.ClientSession | None = None
_UA = {"User-Agent": "InfoBot/1.0 (Discord bot; personal use)"}


def _http() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(headers=_UA)
    return _session


async def fetch_json(url: str, *, params: dict | None = None,
                     json_body: dict | None = None,
                     headers: dict | None = None, timeout: int = 25):
    async with _http().request(
            "POST" if json_body is not None else "GET", url,
            params=params, json=json_body, headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
        resp.raise_for_status()
        return await resp.json()


async def fetch_text(url: str, *, timeout: int = 25) -> str:
    async with _http().get(
            url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
        resp.raise_for_status()
        return await resp.text()


# ---------------------------------------------------------------- パネル/ログ
def explain_embed(bot, guild_id: int, key: str) -> discord.Embed:
    import features
    meta = features.FEATURES[key]
    cfg = feature_cfg(guild_id, key)
    embed = discord.Embed(title=f"{meta['emoji']} {meta['name']}",
                          description=meta["explain"], color=meta["color"])
    log_ch = f"<#{cfg['log_channel']}>" if cfg["log_channel"] else "未設定"
    embed.add_field(name="ログ送信先", value=log_ch, inline=True)
    desc = meta.get("settings_desc")
    if desc:
        result = desc(guild_id, cfg)
        pairs = result if isinstance(result, list) else [result]
        for label, value in pairs:
            embed.add_field(name=label, value=value, inline=True)
    embed.set_footer(text="下のメニューから使えます。ログが流れるとこの説明が最下部へ戻ります")
    return embed


async def post_panel(bot, guild_id: int, key: str):
    """説明パネルを設置（旧パネルがあれば消してから新しく出す）。"""
    import features
    cfg = feature_cfg(guild_id, key)
    channel = bot.get_channel(cfg["panel_channel"])
    if channel is None:
        return None
    if cfg["panel_message"]:
        try:
            old = await channel.fetch_message(cfg["panel_message"])
            await old.delete()
        except Exception:
            pass
    view = features.FEATURES[key]["view_class"](bot, key)
    msg = await channel.send(embed=explain_embed(bot, guild_id, key),
                             view=view)
    cfg["panel_message"] = msg.id
    save_data()
    return msg


_repost_tasks: dict[tuple[int, str], asyncio.Task] = {}


def schedule_panel_repost(bot, guild_id: int, key: str) -> None:
    """埋もれ防止: ログ送信直後に説明パネルを最下部へ再設置する（重複予約はしない）。"""
    k = (guild_id, key)
    task = _repost_tasks.get(k)
    if task is not None and not task.done():
        return

    async def _job():
        try:
            cfg = feature_cfg(guild_id, key)
            if cfg["panel_channel"] and cfg["panel_message"]:
                await post_panel(bot, guild_id, key)
        except Exception:
            pass
        finally:
            _repost_tasks.pop(k, None)

    _repost_tasks[k] = asyncio.create_task(_job())


async def send_log(bot, guild_id: int, key: str, embed: discord.Embed,
                   view: discord.ui.View | None = None,
                   repost: bool = True):
    """機能の出力/記録をログチャンネルへ送る。パネルと同chなら再設置する。

    repost=False の送信では再設置しない（クイズの出題用:
    答え合わせが終わってから再設置する）。
    """
    cfg = feature_cfg(guild_id, key)
    if not cfg["log_channel"]:
        return None
    channel = bot.get_channel(cfg["log_channel"])
    if channel is None:
        try:
            channel = await bot.fetch_channel(cfg["log_channel"])
        except Exception:
            return None
    try:
        msg = await channel.send(embed=embed, view=view) if view is not None \
            else await channel.send(embed=embed)
    except Exception:
        return None
    if repost and cfg["panel_channel"] == cfg["log_channel"] \
            and cfg["panel_message"]:
        schedule_panel_repost(bot, guild_id, key)
    return msg


async def redraw_all_panels(bot) -> None:
    """起動時: 設置済みパネルの見た目を最新化する（編集できなければそのまま）。"""
    import features
    for gid_s, gcfg in list(data()["guilds"].items()):
        gid = int(gid_s)
        for key, cfg in list(gcfg.get("features", {}).items()):
            if key not in features.FEATURES:
                continue
            if not cfg.get("panel_channel") or not cfg.get("panel_message"):
                continue
            channel = bot.get_channel(cfg["panel_channel"])
            if channel is None:
                continue
            try:
                msg = await channel.fetch_message(cfg["panel_message"])
                view = features.FEATURES[key]["view_class"](bot, key)
                await msg.edit(embed=explain_embed(bot, gid, key), view=view)
            except discord.NotFound:
                cfg["panel_message"] = 0
                save_data()
            except Exception:
                pass


# ---------------------------------------------------------------- BOT本体
class InfoBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()  # 特権インテント不要
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        import features
        features.register(self)
        synced = await self.tree.sync()
        print(f"🔁 スラッシュコマンドを同期しました: {len(synced)}件")

    async def on_ready(self) -> None:
        print(f"✅ ログイン: {self.user} (ID: {self.user.id})")
        try:
            await redraw_all_panels(self)
        except Exception as e:
            print(f"⚠️ パネル再描画でエラー: {e}")
