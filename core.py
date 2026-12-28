# -*- coding: utf-8 -*-
"""
core.py — 超高機能音楽BOT の共通基盤（新規設計）

- トークンは環境変数 MUSIC_DISCORD_TOKEN（.env 対応）
- FFmpeg の解決、YouTube クッキーの準備、yt-dlp オプション生成
- 曲データ Track、フィルター定義、BOT 本体
"""

import asyncio
import base64
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

# VC切断→自動再接続のたびに discord.py が出す大量のログ（INFO/ERROR）を止める。
# 切断と復帰は BOT 本体の print で分かるので、実害はない。
logging.getLogger("discord.voice_state").setLevel(logging.CRITICAL)


def install_quiet_exception_handler(loop: asyncio.AbstractEventLoop) -> None:
    """VCポーラーのタスク例外表示を止める。

    切断の瞬間に再接続が失敗すると、誰も受け取らなかったタスク例外として
    asyncio が丸ごと表示する（Task exception was never retrieved）。
    これは上のロガー抑制では止まらないので、既知のパターンだけ握りつぶす。
    それ以外の例外は通常通り表示する。
    """
    default_handler = loop.get_exception_handler()

    def _handler(loop_, context):
        task = context.get("task") or context.get("future")
        name = task.get_name() if task is not None else ""
        exc = context.get("exception")
        if name == "Voice websocket poller" and exc is not None \
                and (type(exc).__name__ == "ConnectionClosed"
                     or isinstance(exc, ConnectionError)):
            return
        if default_handler is not None:
            default_handler(loop_, context)
        else:
            loop_.default_exception_handler(context)

    loop.set_exception_handler(_handler)

# ===== スマホ表示パッチ（接続種別をモバイルに寄せる） =====
# 接続時の自己申告（identify の properties）を Discord iOS に書き換えて、
# メンバーリストのオンライン表示をスマホ型アイコンにする。
# 公式のステータス設定ではなく接続プロパティの書き換えのため、
# Discord 側の仕様変更で効かなくなる場合がある。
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
load_dotenv(BASE_DIR / ".env")

TOKEN = os.getenv("MUSIC_DISCORD_TOKEN", "").strip()

MAX_QUEUE_SHOW = 10

# ---------------------------------------------------------------- フィルター
# FFmpeg の -af に渡すプリセット。スロー+リバーブは aecho で近似する。
FILTERS: dict[str, dict] = {
    "none":       {"label": "なし",           "af": ""},
    "bassboost":  {"label": "低音ブースト",   "af": "bass=g=15:f=110:w=0.3"},
    "nightcore":  {"label": "ナイトコア",     "af": "asetrate=44100*1.25,aresample=44100"},
    "slowreverb": {"label": "スロー+リバーブ", "af": "atempo=0.85,aecho=0.8:0.88:60:0.35"},
}
FILTER_ORDER = ["none", "bassboost", "nightcore", "slowreverb"]


def filter_label(key: str) -> str:
    return FILTERS.get(key, FILTERS["none"])["label"]


# ---------------------------------------------------------------- FFmpeg 解決
def resolve_ffmpeg() -> str:
    """システムの ffmpeg → imageio-ffmpeg 同梱バイナリ の順で探す。"""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import importlib.util
        spec = importlib.util.find_spec("imageio_ffmpeg")
        if spec and spec.submodule_search_locations:
            binaries = Path(list(spec.submodule_search_locations)[0]) / "binaries"
            for cand in sorted(binaries.glob("ffmpeg-*")):
                try:
                    os.chmod(cand, 0o755)
                except Exception:
                    pass
                return str(cand)
    except Exception:
        pass
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


FFMPEG = resolve_ffmpeg()
FFMPEG_BEFORE_OPTS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"

# ---------------------------------------------------------------- libopus
def load_opus() -> bool:
    """音声エンコードに必須の libopus を明示的に読み込む。

    Termux 等では標準の探索で見つからないことがあるため、候補パスを順に試す。
    これが未ロードだと「再生処理は進むのに誰にも音が聞こえない」状態になる。
    """
    try:
        import discord.opus
        if discord.opus.is_loaded():
            return True
        candidates = [
            "libopus.so.0", "libopus.so", "libopus-0.so", "opus",
            "/data/data/com.termux/files/usr/lib/libopus.so",
            "/data/data/com.termux/files/usr/lib/libopus.so.0",
        ]
        prefix = os.getenv("PREFIX", "").strip()
        if prefix:
            candidates += [os.path.join(prefix, "lib", "libopus.so"),
                           os.path.join(prefix, "lib", "libopus.so.0")]
        for name in candidates:
            try:
                discord.opus.load_opus(name)
                if discord.opus.is_loaded():
                    print(f"🎧 libopus: ロード成功 ({name})")
                    return True
            except Exception:
                continue
    except Exception as e:
        print(f"🎧 libopus: ロード失敗: {e}")
    print("🎧 libopus: ⚠️ 未ロード（音が出ない原因になります。"
          "Termuxでは pkg install libopus を確認してください）")
    return False


OPUS_LOADED = load_opus()

# ---------------------------------------------------------------- クッキー
def prepare_cookie_file() -> Optional[str]:
    """優先順位: 同フォルダの cookies.txt / YT_COOKIES_FILE / YT_COOKIES_B64。"""
    local = BASE_DIR / "cookies.txt"
    if local.exists() and local.stat().st_size > 0:
        return str(local)
    plain = os.getenv("YT_COOKIES_FILE", "").strip()
    if plain and Path(plain).exists():
        return plain
    b64 = os.getenv("YT_COOKIES_B64", "").strip()
    if not b64:
        return None
    try:
        raw = base64.b64decode(b64)
        path = Path(tempfile.gettempdir()) / "yt_cookies_super.txt"
        path.write_bytes(raw)
        return str(path)
    except Exception as e:
        print(f"⚠️ YT_COOKIES_B64 のデコードに失敗: {e}")
        return None


COOKIE_FILE = prepare_cookie_file()


def build_ydl_opts(*, flat: bool = False, no_format: bool = False,
                   source: str = "youtube") -> dict:
    """yt-dlp オプション。source='soundcloud' の時はクッキーを付けない。"""
    opts = {
        "format": "bestaudio[ext=webm]/bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 3,
    }
    if no_format:
        opts.pop("format", None)
    if flat:
        opts["extract_flat"] = "in_playlist"
        opts["noplaylist"] = False
    if source == "youtube" and COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    return opts


# ---------------------------------------------------------------- ブランド絵文字
# 再生中お知らせのリンク欄で使う YouTube / Spotify のアイコン。
# アプリ絵文字として初回起動時に自動登録する（全サーバーで使える）。
_YOUTUBE_ICON_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAQAAAAEACAYAAABccqhmAAAEeklEQVR4nO3cW24bSRBE0ebA+98y"
    "58eAYZmQ+lGPrIpzFiDxJy6zSUHHAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAFt6zX4Bn7yP4z37NUAPr2KbK/FiDJ5Us4Mw7ZcbPfxtRgyG/kKjh3NGxeC/Eb/kOIwf"
    "rhi1l+6VMXx4puc10PUCMH54rueOupTF8KGP1tdA8wvA+KGf1vtqGgDjh/5a7qxZAIwfxmm1tyYB"
    "MH4Yr8XuHgfA+GGep/t7FADjh/me7HDYXwIC9dwOgHd/qOPuHm8FwPihnju79AgAwS4HwLs/1HV1"
    "n5cCYPxQ35WdegSAYAIAwU4HwPkP6zi7VxcABBMACHYqAM5/WM+Z3boAIJgAQDABgGA/BsDzP6zr"
    "p/26ACCYAEAwAYBgAgDBBACCCQAEEwAIJgAQTAAgmABAMAGAYAIAwQQAggkABBMACCYAEEwAIJgA"
    "VPf2D5noRwBW8H4LAV0IwEqEgMYEYEVCQCMCsDIR4CEBWJ1rgAcEYBdCwA0CsBsh4AIB2JUQcIIA"
    "7E4I+IYApBABPhCAJK4BvhCARELAbwKQTAjiCQBCEEwA+EMI4ggA/xKBGALAZ66BCALA94RgawLA"
    "OUKwJQHgGiHYigBwjxBsQQB4RgiWJgC0IQJLEgDacQ0sRwBoTwiWIQD0IwTlCQD9CUFZAsA4QlCO"
    "ADCeCJQhAMzhGihBAJhLCKYSAGoQgikEgFqEYCgBoCYhGEIAqE0EuhIA6nMNdCMArEMImhMA1iME"
    "zfya/QLgstdr9ivYhgCwDsNvTgCoz/C78RkAtRl/Vy4AajL8IQSAWgx/KAGgBsOfQgCYy/CnEgDm"
    "MPwSfAvAeMZfhguAcQy/HAGgP8MvSwDox/DLEwDaM/xlCADtGP5yfAtAG8a/JBcAzxj+0gSAewx/"
    "CwLANYa/FQHgHMPfkgDwPcPfmgDwmeFH8DUg/zL+GC4A/jD8OAKA4QcTgGSGH08AEhk+vwlAEsPn"
    "C98CpDB+PnAB7M7w+YYA7MrwOUEAdmP4XCAAuzB8bhCA1Rk+D/gWYGXGz0MugBUZPo0IwEoMn8YE"
    "YAWGTyc+A6jO+OlIACCYAEAwAYBgAgDBBACCCQAEEwAIJgAQTAAgmABAMAGAYAIAwQQAggkABBMA"
    "CCYAEEwAINiPAXgdh39JA4v6ab8uAAgmABBMACDYqQD4HADWc2a3LgAIJgAQ7HQAPAbAOs7u1QUA"
    "wQQAgl0KgMcAqO/KTi9fACIAdV3dp0cACHYrAK4AqOfOLm9fACIAddzdo0cACPYoAK4AmO/JDh9f"
    "ACIA8zzdX5NHABGA8VrsrtlnACIA47TaW9MPAUUA+mu5s+bfAogA9NN6X13H+j6Od8+fDyl6vbF2"
    "/TsA1wA813NHwwbqGoBrRryBDvtLQNcAnDdqL9NG6SKAv814kyzxriwGpJp9GZcIwFeCwK5mDx4A"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAALL8D3KA4UwIq+i8AAAAAElF"
    "TkSuQmCC"
)
_SPOTIFY_ICON_B64 = (
    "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"
    "AAAAAElFTkSuQmCC"
)
_BRAND_EMOJIS: dict[str, str] = {}


def brand_emoji(name: str) -> str:
    """登録済みなら <:name:id>、未登録なら空文字を返す。"""
    return _BRAND_EMOJIS.get(name, "")


async def ensure_brand_emojis(bot) -> None:
    """YouTube/Spotify のアイコンをアプリ絵文字に登録する。

    初回のみ作成し、2回目以降は登録済みのものを引くだけ。
    失敗しても致命的ではないので、そのまま続行する（アイコンなし表示になる）。
    """
    if _BRAND_EMOJIS:
        return
    icons: dict[str, bytes] = {}
    for name, b64 in (("youtube", _YOUTUBE_ICON_B64),
                      ("spotify", _SPOTIFY_ICON_B64)):
        try:
            icons[name] = base64.b64decode(b64)
        except Exception:
            pass
    if not icons:
        return
    try:
        existing = {e.name: e for e in await bot.fetch_application_emojis()}
    except Exception:
        return
    for name, png in icons.items():
        emoji = existing.get(name)
        if emoji is None:
            try:
                emoji = await bot.create_application_emoji(
                    name=name, image=png)
            except Exception as e:
                print(f"⚠️ アプリ絵文字 {name} の登録に失敗: {e}")
                continue
        _BRAND_EMOJIS[name] = f"<:{emoji.name}:{emoji.id}>"
    if _BRAND_EMOJIS:
        print(f"🏷️ ブランド絵文字: {', '.join(sorted(_BRAND_EMOJIS))}")

# ---------------------------------------------------------------- 曲データ
@dataclass
class Track:
    title: str
    webpage_url: str
    duration: Optional[int] = None
    requester: str = ""
    source: str = "youtube"   # youtube / soundcloud / spotify(解決元)
    thumbnail: Optional[str] = None   # サムネイル画像URL（サブパネル表示用）
    origin_url: str = ""              # 入力元のURL（Spotify曲リンク等）
    uploader: str = ""                # アップロード者/チャンネル名（取れた場合のみ）

    def duration_text(self) -> str:
        if not self.duration:
            return "--:--"
        m, s = divmod(int(self.duration), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    def to_dict(self) -> dict:
        return {"title": self.title, "webpage_url": self.webpage_url,
                "duration": self.duration, "source": self.source,
                "thumbnail": self.thumbnail, "origin_url": self.origin_url,
                "uploader": self.uploader}

    @staticmethod
    def from_dict(d: dict, requester: str = "") -> "Track":
        return Track(title=d.get("title") or "（タイトル不明）",
                     webpage_url=d.get("webpage_url") or "",
                     duration=d.get("duration"),
                     requester=requester,
                     source=d.get("source") or "youtube",
                     thumbnail=d.get("thumbnail"),
                     origin_url=d.get("origin_url") or "",
                     uploader=d.get("uploader") or "")


def make_track(info: dict, requester: str, source: str = "youtube") -> Track:
    vid = info.get("id")
    url = info.get("webpage_url") or ""
    if not url and vid and source == "youtube":
        url = f"https://www.youtube.com/watch?v={vid}"
    thumb = info.get("thumbnail")
    if not thumb and info.get("thumbnails"):
        try:
            thumb = info["thumbnails"][-1].get("url")
        except Exception:
            thumb = None
    if not thumb and vid and source == "youtube":
        thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    return Track(title=info.get("title") or "（タイトル不明）",
                 webpage_url=url,
                 duration=info.get("duration"),
                 requester=requester,
                 source=source,
                 thumbnail=thumb,
                 uploader=info.get("channel") or info.get("uploader")
                 or info.get("artist") or "")


# ---------------------------------------------------------------- BOT 本体
class SuperMusicBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.voice_states = True
        intents.message_content = True  # AIリクエスト受付チャンネルの文章読み取り用
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        install_quiet_exception_handler(asyncio.get_running_loop())
        # import はここで遅延（panel -> player -> core の循環を避ける）
        import store
        from panel import (MusicPanelView, SubPanelView, LyricsPanelView,
                           LyricsSearchPanelView, StatsPanelView,
                           HelpPanelView)
        from airequest import AiRequestPanelView, AiGuideView
        store.load_data()
        # 利用停止の実施: 全スラッシュコマンド共通のチェック。
        # オーナーは常に通り、/ブラックリスト自体もここで通る。
        from blacklist import check_interaction_allowed

        async def _tree_interaction_check(interaction):
            return await check_interaction_allowed(interaction)

        self.tree.interaction_check = _tree_interaction_check
        self.add_view(MusicPanelView(self))
        self.add_view(SubPanelView(self))
        self.add_view(LyricsPanelView(self))
        self.add_view(LyricsSearchPanelView(self))
        self.add_view(StatsPanelView(self))
        self.add_view(HelpPanelView(self))
        self.add_view(AiRequestPanelView(self))
        self.add_view(AiGuideView(self))
        await self.tree.sync()

    async def on_resumed(self):
        # 回線復旧時: 失敗していたお知らせの書き換え/送信を反映する
        try:
            from player import PLAYERS, flush_pending_announces
            for player in list(PLAYERS.values()):
                await flush_pending_announces(self, player)
        except Exception:
            pass

    async def on_ready(self):
        print(f"✅ ログインしました: {self.user} (ID: {self.user.id})")
        print(f"🎬 FFmpeg: {FFMPEG}")
        print(f"🎧 libopus: {'OK' if OPUS_LOADED else 'NG（未ロード）'}")
        print(f"🍪 クッキー: {'使用中' if COOKIE_FILE else 'なし'}")
        try:
            await ensure_brand_emojis(self)
        except Exception:
            pass
        await self.update_presence()
        # 設置済みパネルを最新の見た目に自動再描画する
        from panel import redraw_all_panels
        await redraw_all_panels(self)
        # 導入リンクembedのサーバー数を最新に直す
        try:
            from invite import refresh_invite_embed
            await refresh_invite_embed(self)
        except Exception:
            pass
        # 前回のキューと再生中だった曲を復元する（再起動対策）
        try:
            from player import restore_sessions, start_session_saver
            await restore_sessions(self)
            start_session_saver(self)
        except Exception as e:
            print(f"⚠️ セッション復元でエラー: {e}")
        # 常駐ONのサーバーは前回のVCへ自動復帰する（垂れ流し継続）
        try:
            from player import restore_stay_sessions
            await restore_stay_sessions(self)
        except Exception as e:
            print(f"⚠️ 常駐VC復帰でエラー: {e}")
        # 読み上げ連携ダッキングの監視を開始
        try:
            from player import start_duck_watcher
            start_duck_watcher(self)
        except Exception:
            pass
        # 退出サーバーのデータ自動削除（24時間経過後・1時間ごと）
        try:
            if not self._purge_loop.is_running():
                self._purge_loop.start()
        except Exception:
            pass
        # 同時再生の枠管理（1分ごと）
        try:
            if not self._slots_loop.is_running():
                self._slots_loop.start()
        except Exception:
            pass

    async def on_guild_join(self, guild: discord.Guild):
        """参加時の処理。ブロック中のサーバーなら即退出、そうでなければ案内を1回送る。"""
        try:
            import store as _store
            _store.cancel_guild_left(guild.id)  # 再参加なら自動削除を取り消す
        except Exception:
            pass
        try:
            from blacklist import is_blocked_guild
            if is_blocked_guild(guild.id):
                print(f"⛔ ブロック中のサーバーに参加したため退出します: "
                      f"{guild.name} ({guild.id})")
                try:
                    await guild.leave()
                except Exception as e:
                    print(f"⚠️ ブロック中サーバーからの退出に失敗: {e}")
                return
        except Exception as e:
            print(f"⚠️ 参加時ブロック判定でエラー: {e}")
        try:
            from welcome import send_welcome
            await send_welcome(guild)
        except Exception as e:
            print(f"⚠️ 参加時の案内送信でエラー: {e}")
        try:
            from invite import refresh_invite_embed
            await refresh_invite_embed(self)
        except Exception:
            pass
        await self.update_presence()

    async def update_presence(self):
        """アクティビティ表示を最新にする（導入サーバー数つき）。"""
        try:
            await self.change_presence(
                activity=discord.Activity(
                    type=discord.ActivityType.listening,
                    name=(f"/再生 で音楽再生"
                          f"｜{len(self.guilds)}件のサーバーで稼働中")))
        except Exception:
            pass

    async def on_guild_remove(self, guild: discord.Guild):
        """退出の記録。24時間後にそのサーバーのデータを自動削除する。"""
        try:
            import store as _store
            _store.mark_guild_left(guild.id)
            print(f"👋 サーバーから退出しました"
                  f"（24時間後にデータを自動削除）: {guild.name} ({guild.id})")
        except Exception as e:
            print(f"⚠️ 退出の記録でエラー: {e}")
        try:
            from invite import refresh_invite_embed
            await refresh_invite_embed(self)
        except Exception:
            pass
        await self.update_presence()

    @tasks.loop(minutes=1)
    async def _slots_loop(self):
        """同時再生の枠管理と /キュー状況 embedの自動更新（1分ごと）。"""
        try:
            from slots import enforce_limits, refresh_status_embed
            await enforce_limits(self)
            await refresh_status_embed(self)
        except Exception as e:
            print(f"⚠️ 同時再生の枠管理でエラー: {e}")

    @tasks.loop(hours=1)
    async def _purge_loop(self):
        """退出から24時間を超えたサーバーのデータを自動削除する（1時間ごと）。"""
        try:
            import store as _store
            for gid in _store.purge_due_guilds():
                print(f"🗑 退出から24時間経過のためサーバーデータを削除しました: {gid}")
        except Exception as e:
            print(f"⚠️ データ自動削除でエラー: {e}")
        await self.update_presence()

    async def on_message(self, message):
        await self.process_commands(message)
        # AIリクエスト受付チャンネルに書かれた文章を選曲リクエストとして処理
        # （利用停止のチェックは handle_request_message の先頭で行う）
        try:
            from airequest import handle_request_message
            await handle_request_message(self, message)
        except Exception:
            pass


bot = SuperMusicBot()
