# -*- coding: utf-8 -*-
"""
player.py — 再生エンジン

- サーバーごとの再生状態 GuildPlayer（キュー / ループ / 音量 / フィルター）
- 再生・次曲送り・自動退出（無再生時 / BOTだけ残った時。常駐モードで無効化）
- 音量は PCMVolumeTransformer、フィルターは FFmpeg の -af で適用
  （フィルター変更は再生中の曲には遡らず、次曲から適用される）
"""

import asyncio
import random
import re
import time
import urllib.parse
from typing import Optional

import discord
from discord.ext import commands

import store
from core import Track, BASE_DIR, brand_emoji
from sources import (build_audio_source, build_audio_source_from_stream,
                     resolve_stream_url, resolve_query, is_playlist_query,
                     get_spotify_collection, search_with_fallback,
                     fetch_related_tracks, fetch_search_tracks)


async def _redraw(bot, player: "GuildPlayer"):
    """パネル再描画（panel.py との循環import回避のため遅延import）。"""
    from panel import redraw_panel
    await redraw_panel(bot, player)


async def _repost(bot, player: "GuildPlayer"):
    """パネル再設置（panel.py との循環import回避のため遅延import）。"""
    from panel import repost_panel
    await repost_panel(bot, player)


def _send_kwargs(player: "GuildPlayer") -> dict:
    """お知らせ送信用の追加引数。サイレント設定ONなら通知を鳴らさない。"""
    cfg = store.guild_config(player.guild_id)
    if cfg.get("silent_notify"):
        return {"flags": discord.MessageFlags(suppress_notifications=True)}
    return {}


async def _update_sub(bot, player: "GuildPlayer", force: bool = False):
    from panel import update_sub_panel
    await update_sub_panel(bot, player, force=force)


async def _update_lyrics(bot, player: "GuildPlayer"):
    from panel import update_lyrics_panel
    await update_lyrics_panel(bot, player)


async def _update_stats(bot, player: "GuildPlayer"):
    from panel import update_stats_panel
    await update_stats_panel(bot, player)


class GuildPlayer:
    def __init__(self, guild_id: int):
        self.guild_id = guild_id
        self.queue: list[Track] = []
        self.current: Optional[Track] = None
        self.voice: Optional[discord.VoiceClient] = None
        self.loop_mode = "off"            # off / track / queue
        self.filter_key = "none"
        cfg = store.guild_config(guild_id)
        self.volume = int(cfg.get("default_volume", 100))  # 0-200 (%)
        self.session = 0
        self.lock = asyncio.Lock()
        self.idle_task: Optional[asyncio.Task] = None
        self.alone_task: Optional[asyncio.Task] = None
        self.text_channel_id: Optional[int] = None  # 再生開始通知の送り先
        self.session_started_at: float = 0.0  # 再生セッション開始（同時再生の枠管理用）
        # 再生進捗（サブパネル用）: monotonic ベースで一時停止時間を差し引く
        self.started_at: float = 0.0
        self.paused_since: Optional[float] = None
        self.paused_total: float = 0.0
        # 先読み（次の曲のストリームURLキャッシュ）とオートプレイの重複防止
        self.prefetch: dict[str, tuple[str, float]] = {}
        self.prefetch_pending: set[str] = set()
        self.played_urls: set[str] = set()
        self.sub_sig: str = ""  # サブパネルの最終表示署名（無駄な編集を避ける）
        self.stats_sig: str = ""  # 統計パネルの最終表示署名（同上）
        # VC落ち対策: 最終接続先 / 再接続タスク / 意図的な切断フラグ
        self.last_voice_channel_id: Optional[int] = None
        self.rejoin_task: Optional[asyncio.Task] = None
        self.stopping: bool = False
        # VC落ちレジューム: 落ちた曲のURLと再開位置（秒）。再接続後は最初からでなく落ちた位置から再生する
        self.resume_url: str = ""
        self.resume_pos: float = 0.0
        # 再生中お知らせのメッセージと対象曲（曲が終わったら「再生終了」に書き換える）
        self.announce_msg = None
        self.announce_track: Optional[Track] = None
        # 回線落ち対策: 送信/書き換えに失敗したお知らせの保留分（復旧後に反映する）
        self.pending_finish: list[dict] = []    # {channel_id, message_id, track}
        self.pending_announce: Optional[Track] = None  # 送信失敗した再生中お知らせ
        self.pending_notices: list[dict] = []   # {channel_id, label, tracks, queue_len}
        # 403等でストリームが即死した曲の再試行管理
        self.skip_requested: bool = False       # 意図的なスキップ/割り込み（再試行しない）
        self.retry_url: str = ""                # 再試行済みの曲URL（無限再試行防止）
        self.force_fresh_url: str = ""          # 先読みキャッシュを使わずURLを取り直す曲
        # 読み上げ連携ダッキング中か
        self.ducked: bool = False
        # オートプレイ種曲プール: 候補曲リスト / 構築時の種曲署名 / 補充中フラグ
        self.seed_pool: list[Track] = []
        self.seed_pool_key: str = ""
        self.refilling: bool = False
        # 再生カウントと、オートプレイで追加した曲のクールダウン記録 {URL: 追加時の再生数}
        self.play_count: int = 0
        self.autoplay_mark: dict[str, int] = {}

    # ---- キュー操作
    def enqueue(self, track: Track) -> int:
        self.queue.append(track)
        # 再生中の裏で次の曲を先読みしておく（失敗しても無視）
        try:
            schedule_prefetch(self)
        except Exception:
            pass
        return len(self.queue)

    def shuffle_queue(self) -> None:
        random.shuffle(self.queue)

    def remove_at(self, index: int) -> Optional[Track]:
        if 0 <= index < len(self.queue):
            return self.queue.pop(index)
        return None

    def remove_many(self, indices) -> list:
        """複数の位置をまとめて削除し、元の並び順で削除した曲を返す。"""
        targets = sorted({i for i in indices if 0 <= i < len(self.queue)})
        removed = [self.queue[i] for i in targets]
        for i in reversed(targets):
            self.queue.pop(i)
        return removed

    def clear_queue(self) -> int:
        n = len(self.queue)
        self.queue.clear()
        return n

    # ---- タイマー
    def cancel_timers(self):
        for attr in ("idle_task", "alone_task"):
            task = getattr(self, attr)
            if task and not task.done():
                task.cancel()
            setattr(self, attr, None)

    def cancel_idle(self):
        if self.idle_task and not self.idle_task.done():
            self.idle_task.cancel()
        self.idle_task = None


# ---------------------------------------------------------------- 再生進捗・一時停止
def elapsed_seconds(player: GuildPlayer) -> float:
    """現在曲の再生経過秒数（一時停止中の時間は数えない）。"""
    if player.current is None or not player.started_at:
        return 0.0
    now = time.monotonic()
    elapsed = now - player.started_at - player.paused_total
    if player.paused_since is not None:
        elapsed -= now - player.paused_since
    return max(0.0, elapsed)


def progress_bar(player: GuildPlayer, blocks: int = 15) -> str:
    """進捗バー文字列。長さ不明（ライブ等）は空バー。"""
    cur = player.current
    if cur is None or not cur.duration:
        return "▱" * blocks
    ratio = min(1.0, elapsed_seconds(player) / cur.duration)
    filled = int(ratio * blocks)
    return "▰" * filled + "▱" * (blocks - filled)


def format_seconds(sec: float) -> str:
    sec = int(max(0, sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def pause_playback(player: GuildPlayer) -> bool:
    if player.voice and player.voice.is_playing():
        player.voice.pause()
        player.paused_since = time.monotonic()
        return True
    return False


def resume_playback(player: GuildPlayer) -> bool:
    if player.voice and player.voice.is_paused():
        if player.paused_since is not None:
            player.paused_total += time.monotonic() - player.paused_since
            player.paused_since = None
        player.voice.resume()
        return True
    return False


# ---------------------------------------------------------------- 先読み（次の曲）
PREFETCH_TTL = 3600.0  # 先読みしたストリームURLの有効期限（秒）


async def _prefetch_one(player: GuildPlayer, track: Track):
    url = track.webpage_url
    try:
        stream = await resolve_stream_url(url)
        player.prefetch[url] = (stream, time.monotonic())
    except Exception:
        pass
    finally:
        player.prefetch_pending.discard(url)


def schedule_prefetch(player: GuildPlayer):
    """キューの先頭曲のストリームURLを裏で先読みする（曲間無音の短縮）。"""
    if not player.queue:
        return
    nxt = player.queue[0]
    url = nxt.webpage_url
    if not url or url in player.prefetch or url in player.prefetch_pending:
        return
    player.prefetch_pending.add(url)
    coro = _prefetch_one(player, nxt)
    try:
        asyncio.create_task(coro)
    except RuntimeError:
        coro.close()
        player.prefetch_pending.discard(url)


AUTOPLAY_BATCH = 20        # 1回の補充で追加する曲数
AUTOPLAY_LOW = 5           # キュー残りがこの数以下になったら補充する
AUTOPLAY_COOLDOWN = 50     # オートプレイ追加曲が再び流れるまでの再生曲数


def effective_seeds(cfg: dict) -> list[str]:
    """有効な種曲リスト（新リスト＋旧単一設定の互換マージ）。"""
    seeds = [s for s in (cfg.get("autoplay_seeds") or []) if str(s).strip()]
    old = (cfg.get("autoplay_seed") or "").strip()
    if old and old not in seeds:
        seeds.append(old)
    return seeds


async def _build_seed_pool(player: GuildPlayer, cfg: dict) -> list[Track]:
    """全種曲から候補曲プールを構築する（種曲が変わった時だけ作り直す）。"""
    seeds = effective_seeds(cfg)
    key = "\n".join(seeds)
    if player.seed_pool and player.seed_pool_key == key:
        return player.seed_pool
    pool: list[Track] = []
    seen: set[str] = set()

    def _add(tracks):
        for t in tracks:
            if t.webpage_url and t.webpage_url not in seen:
                seen.add(t.webpage_url)
                pool.append(t)

    for seed in seeds:
        try:
            coll = await get_spotify_collection(seed)
            if coll is not None:
                _, queries = coll
                got = 0
                for q in queries:
                    if got >= 40:
                        break
                    try:
                        t, _ = await search_with_fallback(q, "オートプレイ")
                        t.source = "spotify"
                        _add([t])
                        got += 1
                    except Exception:
                        continue
            elif seed.startswith(("http://", "https://")):
                tracks, _ = await resolve_query(seed, "オートプレイ")
                _add(tracks)
            else:
                _add(await fetch_search_tracks(seed, "オートプレイ", limit=25))
        except Exception:
            continue
        if len(pool) >= 300:
            break
    player.seed_pool = pool
    player.seed_pool_key = key
    return pool


def _artist_key(track: Track) -> str:
    """タイトルから歌手名キーを推定する（「歌手 - 曲名」形式のみ・取れなければ空）。"""
    title = track.title or ""
    artist = ""
    for sep in (" - ", " – "):
        if sep in title:
            artist = title.split(sep, 1)[0]
            break
    if not artist:
        return ""
    artist = re.sub(r"[（(【\[][^）)】\]]*[）)】\]]", "", artist)
    return re.sub(r"\s+", " ", artist).strip().lower()


def _pick_no_repeat(player: GuildPlayer, candidates: list,
                    limit: int) -> list:
    """同じ歌手が2曲連続にならない順に最大 limit 曲選ぶ。

    直前はキューの最後尾（無ければ再生中）の曲と比べる。
    候補がその歌手しかいない等で足りない時は、埋めるために被りも許す。
    """
    prev = ""
    if player.queue:
        prev = _artist_key(player.queue[-1])
    elif player.current:
        prev = _artist_key(player.current)
    picked: list = []
    skipped: list = []
    for t in candidates:
        if len(picked) >= limit:
            break
        key = _artist_key(t)
        if key and prev and key == prev:
            skipped.append(t)
            continue
        picked.append(t)
        if key:
            prev = key
    for t in skipped:
        if len(picked) >= limit:
            break
        picked.append(t)
    return picked


def _autoplay_eligible(player: GuildPlayer, track: Track) -> bool:
    """オートプレイでその曲を今追加してよいか（長さ・クールダウン判定）。"""
    if track.duration and track.duration >= 600:
        return False  # 10分以上の曲はオートプレイに追加しない
    url = track.webpage_url
    if player.current and player.current.webpage_url == url:
        return False
    if any(t.webpage_url == url for t in player.queue):
        return False
    mark = player.autoplay_mark.get(url)
    if mark is not None and player.play_count - mark < AUTOPLAY_COOLDOWN:
        return False
    return True


async def _autoplay_refill(bot: commands.Bot, player: GuildPlayer,
                             notify: bool = True) -> int:
    """オートプレイ補充。追加した曲数を返す。

    種曲あり: プールからシャッフルして20曲（クールダウン中の曲は除外）。
    種曲なし: 最後に再生した曲の関連曲を10曲（従来動作）。
    """
    if player.refilling:
        return 0
    cfg = store.guild_config(player.guild_id)
    seeds = effective_seeds(cfg)
    player.refilling = True
    added = 0
    added_tracks: list[Track] = []
    try:
        if seeds:
            pool = await _build_seed_pool(player, cfg)
            candidates = [t for t in pool if _autoplay_eligible(player, t)]
            random.shuffle(candidates)
            for t in _pick_no_repeat(player, candidates, AUTOPLAY_BATCH):
                player.enqueue(t)
                player.autoplay_mark[t.webpage_url] = player.play_count
                added += 1
                added_tracks.append(t)
            label = "種曲"
        else:
            if player.current is None:
                return 0
            seed = player.current
            related = []
            try:
                related = await fetch_related_tracks(
                    seed, seed.requester, player.played_urls, limit=10)
            except Exception:
                related = []
            if not related:
                player.played_urls = {seed.webpage_url}
                try:
                    related = await fetch_related_tracks(
                        seed, seed.requester, player.played_urls, limit=10)
                except Exception:
                    related = []
            eligible = [t for t in related
                        if _autoplay_eligible(player, t)]
            for t in _pick_no_repeat(player, eligible, len(eligible)):
                player.enqueue(t)
                player.autoplay_mark[t.webpage_url] = player.play_count
                added += 1
                added_tracks.append(t)
            label = f"「{seed.title}」の関連曲"
        if added and notify and player.text_channel_id:
            channel = bot.get_channel(player.text_channel_id)
            sent = False
            if channel is not None:
                try:
                    await channel.send(
                        view=autoplay_view(label, added_tracks,
                                           len(player.queue)),
                        **_send_kwargs(player))
                    sent = True
                except Exception:
                    pass
            if not sent:
                # 回線落ち等: 捨てずに保留し、復旧後に送る
                player.pending_notices.append({
                    "channel_id": player.text_channel_id, "label": label,
                    "tracks": [_track_payload(t) for t in added_tracks],
                    "queue_len": len(player.queue), "attempts": 0})
        return added
    finally:
        player.refilling = False


async def _autoplay_refill_bg(bot: commands.Bot, player: GuildPlayer):
    """残り曲数が少なくなった時の背景補充（再生は止めない）。"""
    try:
        await _autoplay_refill(bot, player)
        await _redraw(bot, player)
    except Exception as e:
        print(f"⚠️ オートプレイ補充に失敗: {e}")


PLAYERS: dict[int, GuildPlayer] = {}


def get_player(guild_id: int) -> GuildPlayer:
    if guild_id not in PLAYERS:
        PLAYERS[guild_id] = GuildPlayer(guild_id)
    return PLAYERS[guild_id]


# ---------------------------------------------------------------- 読み上げ連携ダッキング
# 読み上げBOTが発話中、共有ファイル tts_duck.json の {"until": 時刻} が
# 未来を指す。配置の違い（単体 / 2in1 / リポジトリ構成）を吸収するため
# 自フォルダと親フォルダの両方を見る。
DUCK_LEVEL = 0.25            # ダッキング中の音量倍率（元の25%）
_DUCK_FILES = [BASE_DIR / "tts_duck.json", BASE_DIR.parent / "tts_duck.json"]
_duck_task: Optional[asyncio.Task] = None


def _duck_active() -> bool:
    import json as _json
    now = time.time()
    for path in _DUCK_FILES:
        try:
            if path.exists():
                data = _json.loads(path.read_text(encoding="utf-8"))
                if float(data.get("until", 0)) > now:
                    return True
        except Exception:
            continue
    return False


def _eff_volume(player: GuildPlayer) -> float:
    """ダッキングを反映した実効音量（0.0〜2.0）。"""
    v = player.volume / 100.0
    return v * DUCK_LEVEL if player.ducked else v


def _apply_volume(player: GuildPlayer):
    if player.voice and player.voice.source is not None:
        try:
            player.voice.source.volume = _eff_volume(player)
        except Exception:
            pass


async def _duck_watcher(bot: commands.Bot):
    """1秒ごとに読み上げ状態を見て、再生中の音量を出し入れする。"""
    while True:
        try:
            active = _duck_active()
            for player in list(PLAYERS.values()):
                if not player.voice or not player.voice.is_connected():
                    if player.ducked:
                        player.ducked = False
                    continue
                cfg = store.guild_config(player.guild_id)
                want = active and bool(cfg.get("ducking", True))
                if want != player.ducked:
                    player.ducked = want
                    _apply_volume(player)
        except Exception:
            pass
        await asyncio.sleep(1)


def start_duck_watcher(bot: commands.Bot):
    global _duck_task
    if _duck_task is None or _duck_task.done():
        _duck_task = asyncio.create_task(_duck_watcher(bot))



# ---------------------------------------------------------------- 再生中お知らせ
def _track_links(track: Track) -> tuple[str, str]:
    """(YouTubeリンク, Spotifyリンク)。直接リンクが無ければ検索リンクにする。"""
    if "youtube.com" in track.webpage_url or "youtu.be" in track.webpage_url:
        yt = track.webpage_url
    else:
        yt = ("https://www.youtube.com/results?search_query="
              + urllib.parse.quote(track.title))
    if track.origin_url and "spotify.com" in track.origin_url:
        sp = track.origin_url
    else:
        sp = "https://open.spotify.com/search/" + urllib.parse.quote(
            track.title)
    return yt, sp


def now_playing_view(player: "GuildPlayer", track: Track,
                     finished: bool = False) -> discord.ui.LayoutView:
    """再生中お知らせ（Components V2。サムネ・長さ・YouTube/Spotifyリンク・次の曲）。

    finished=True では「再生終了」表示（グレー・次の曲表示なし）にする。
    """
    esc = discord.utils.escape_markdown
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(
        accent_colour=0x95A5A6 if finished else 0x1DB954)
    head = "⏹ 再生終了" if finished else "🎵 再生中"
    yt_url, sp_url = _track_links(track)
    body = (f"## {head}\n**{esc(track.title)}**\n\n"
            f"長さ: {track.duration_text()}　"
            f"{brand_emoji('youtube')} [YouTubeで開く]({yt_url})　"
            f"{brand_emoji('spotify')} [Spotifyで開く]({sp_url})")
    if player.queue and not finished:
        nxt = player.queue[0].title
        if len(nxt) > 60:
            nxt = nxt[:57] + "…"
        body += f"\n-# 次の曲: {esc(nxt)} • キュー残り {len(player.queue)}曲"
    if track.thumbnail:
        container.add_item(discord.ui.Section(
            discord.ui.TextDisplay(body),
            accessory=discord.ui.Thumbnail(track.thumbnail)))
    else:
        container.add_item(discord.ui.TextDisplay(body))
    view.add_item(container)
    return view


async def _finish_announce(player: "GuildPlayer") -> None:
    """前の曲の「再生中」お知らせを「再生終了」に書き換える。

    回線落ち等で書き換えに失敗した場合は捨てずに保留し、
    flush_pending_announces が復旧後に反映する（古い「再生中」を残さない）。
    """
    msg, track = player.announce_msg, player.announce_track
    player.announce_msg = None
    player.announce_track = None
    if (player.pending_announce is not None and track is not None
            and player.pending_announce.webpage_url == track.webpage_url):
        player.pending_announce = None
    if msg is None or track is None:
        return
    try:
        await msg.edit(view=now_playing_view(player, track, finished=True))
    except (discord.NotFound, discord.Forbidden):
        pass  # 削除済み/権限なしは諦める
    except Exception:
        player.pending_finish.append({
            "channel_id": msg.channel.id, "message_id": msg.id,
            "track": _track_payload(track), "attempts": 0})
    snapshot_session(player)


def autoplay_view(label: str, tracks: list, queue_len: int) -> discord.ui.LayoutView:
    """オートプレイ補充のお知らせ（Components V2。追加した曲のリストつき）。"""
    esc = discord.utils.escape_markdown
    lines = []
    for i, t in enumerate(tracks[:10]):
        title = t.title
        if len(title) > 60:
            title = title[:57] + "…"
        lines.append(f"{i + 1}. {esc(title)}")
    if len(tracks) > 10:
        lines.append(f"…ほか{len(tracks) - 10}曲")
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_colour=0x1DB954)
    container.add_item(discord.ui.TextDisplay(
        f"## 📻 オートプレイ\n{esc(label)}から{len(tracks)}曲追加しました\n"
        + "\n".join(lines)
        + f"\n-# キュー残り {queue_len}曲"))
    view.add_item(container)
    return view

async def flush_pending_announces(bot: commands.Bot, player: "GuildPlayer") -> None:
    """回線落ちで失敗したお知らせの書き換え/送信を、復旧後に反映する。

    セッション保存ループ（10秒ごと）と再接続時（on_resumed）に呼ばれる。
    30回失敗したら諦める（チャンネル削除等で永久に残らないように）。
    """
    # --- 「再生終了」への書き換え
    if player.pending_finish:
        rest = []
        for item in player.pending_finish:
            channel = bot.get_channel(item["channel_id"])
            done = False
            if channel is not None:
                track = Track.from_dict(
                    item["track"],
                    requester=item["track"].get("requester", ""))
                try:
                    msg = channel.get_partial_message(item["message_id"])
                    await msg.edit(
                        view=now_playing_view(player, track, finished=True))
                    done = True
                except (discord.NotFound, discord.Forbidden):
                    done = True
                except Exception:
                    pass
            if not done:
                item["attempts"] = int(item.get("attempts", 0)) + 1
                if item["attempts"] <= 30:
                    rest.append(item)
        if len(rest) != len(player.pending_finish):
            player.pending_finish = rest
            snapshot_session(player)
    # --- 「再生中」お知らせの送信（まだその曲が再生中の時だけ）
    track = player.pending_announce
    if track is not None:
        if (player.current is None
                or player.current.webpage_url != track.webpage_url
                or player.announce_msg is not None):
            player.pending_announce = None
        elif player.text_channel_id:
            channel = bot.get_channel(player.text_channel_id)
            if channel is not None:
                try:
                    player.announce_msg = await channel.send(
                        view=now_playing_view(player, track),
                        **_send_kwargs(player))
                    player.announce_track = track
                    player.pending_announce = None
                    cfg = store.guild_config(player.guild_id)
                    if cfg.get("repost_panel", True):
                        await _repost(bot, player)
                    snapshot_session(player)
                except Exception:
                    pass  # 次のflushで再試行
    # --- オートプレイ補充などの単発お知らせ
    if player.pending_notices:
        rest = []
        for item in player.pending_notices:
            channel = bot.get_channel(item["channel_id"])
            done = False
            if channel is not None:
                tracks = [Track.from_dict(
                    d, requester=d.get("requester", ""))
                    for d in item["tracks"]]
                try:
                    await channel.send(
                        view=autoplay_view(item["label"], tracks,
                                           item["queue_len"]),
                        **_send_kwargs(player))
                    done = True
                except (discord.NotFound, discord.Forbidden):
                    done = True
                except Exception:
                    pass
            if not done:
                item["attempts"] = int(item.get("attempts", 0)) + 1
                if item["attempts"] <= 30:
                    rest.append(item)
        player.pending_notices = rest


# ---------------------------------------------------------------- 曲名アナウンス連携
# 曲が始まったら共有ファイルに「次はこの曲」と書いておき、
# 読み上げBOTがそれを拾ってVCで読み上げる。
_ANNOUNCE_FILES = [BASE_DIR / "tts_announce.json",
                   BASE_DIR.parent / "tts_announce.json"]


def _write_announce(player: GuildPlayer, track: Track):
    import json as _json
    title = (track.title or "").strip()
    if len(title) > 80:
        title = title[:80]
    cfg = store.guild_config(player.guild_id)
    template = cfg.get("announce_text") or "次は、{title} です"
    text = template.replace("{title}", title)
    if "{title}" not in template:
        text = f"{template} {title}"
    payload = {
        "id": f"{player.guild_id}-{player.play_count}-{int(time.time())}",
        "guild_id": player.guild_id,
        "text": text,
        "ts": time.time(),
    }
    written: set[str] = set()
    for path in _ANNOUNCE_FILES:
        key = str(path)
        if key in written:
            continue
        written.add(key)
        try:
            path.write_text(_json.dumps(payload, ensure_ascii=False),
                            encoding="utf-8")
        except Exception:
            pass


# ---------------------------------------------------------------- DAVE暗号化の準備待ち
def _can_encrypt(vc) -> bool:
    state = getattr(vc, "_connection", None) if vc else None
    return bool(getattr(state, "can_encrypt", False)) if state is not None else False


async def _wait_encrypt_ready(vc, timeout: float = 10.0) -> bool:
    """DAVEセッションの暗号化準備（MLSハンドシェイク完了）を待つ。

    準備ができる前に再生を始めると、暗号化されていないフレームが
    全クライアントに黙って捨てられ「再生中なのに無音」になる。
    """
    waited = 0.0
    while waited < timeout:
        if _can_encrypt(vc):
            return True
        await asyncio.sleep(0.5)
        waited += 0.5
    ok = _can_encrypt(vc)
    print(f"🔐 DAVE暗号化準備: {'OK' if ok else 'タイムアウト（暗号化可にならなかった）'}")
    return ok


# ---------------------------------------------------------------- VC接続
def can_remote_play(member) -> bool:
    """VCに入っていなくても曲を流せるか（管理者 or DJロール所持者）。

    BOTが既にVCへ接続中の時だけ意味を持つ（ensure_voice 参照）。
    DJロール未設定の場合は管理者のみ。
    """
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and perms.administrator:
        return True
    guild = getattr(member, "guild", None)
    if guild is None:
        return False
    cfg = store.guild_config(guild.id)
    role_id = cfg.get("dj_role_id")
    if not role_id:
        return False
    return any(r.id == int(role_id) for r in getattr(member, "roles", []))


async def ensure_voice(player: GuildPlayer, member: discord.Member) -> discord.VoiceClient:
    # 同時再生の枠管理: 新しいセッションを始める時だけ上限とクールダウンを判定
    if not player.session_started_at:
        from slots import check_start_allowed
        check_start_allowed(player.guild_id)
    if member.voice is None or member.voice.channel is None:
        # VC未参加でも、管理者/DJロール所持者はBOTの接続先へそのまま流せる
        if (player.voice is not None and player.voice.is_connected()
                and can_remote_play(member)):
            player.stopping = False
            return player.voice
        raise commands.CommandError("先にボイスチャンネルへ入ってください。")
    channel = member.voice.channel
    player.stopping = False
    player.last_voice_channel_id = channel.id
    try:
        store.set_guild_config(player.guild_id, last_vc_id=channel.id)
    except Exception:
        pass
    if player.voice and player.voice.is_connected():
        if player.voice.channel.id != channel.id:
            await player.voice.move_to(channel)
            await _wait_encrypt_ready(player.voice)
    else:
        player.voice = await channel.connect(self_deaf=True)
        await _wait_encrypt_ready(player.voice)
    return player.voice


# ---------------------------------------------------------------- 再生
async def play_next(bot: commands.Bot, player: GuildPlayer):
    # 再生開始の全行程をロックする。ロックが無いと、逐次追加タスクと
    # 曲終了コールバックが同時にここへ入って二重に voice.play() を呼び、
    # 'Already playing audio.' で落ちる（2026-11-27 実発生）。
    async with player.lock:
        if player.voice is None or not player.voice.is_connected():
            player.current = None
            return
        if player.voice.is_playing() or player.voice.is_paused():
            return  # 既に再生中なら二重起動しない
        cfg = store.guild_config(player.guild_id)
        # --- オートプレイ: キューが尽きたら補充して流し続ける
        if not player.queue and cfg.get("autoplay") and player.current is not None:
            await _autoplay_refill(bot, player)
        track = None
        while player.queue:
            track = player.queue.pop(0)
            player.current = track
            seek = 0.0
            if player.resume_url == track.webpage_url and player.resume_pos >= 5:
                seek = player.resume_pos
            player.resume_url = ""
            player.resume_pos = 0.0
            try:
                cached = player.prefetch.get(track.webpage_url)
                if player.force_fresh_url == track.webpage_url:
                    cached = None  # 即死した曲の再試行: URLを取り直す
                    player.force_fresh_url = ""
                if cached and time.monotonic() - cached[1] < PREFETCH_TTL:
                    raw = build_audio_source_from_stream(cached[0], player.filter_key, seek=seek)
                else:
                    raw = await build_audio_source(track.webpage_url, player.filter_key, seek=seek)
            except Exception as e:
                print(f"⚠️ 再生ソース生成に失敗 ({track.title}): {e}")
                player.current = None
                track = None
                continue
            break
        if track is None:
            player.current = None
            player.started_at = 0.0
            player.session_started_at = 0.0  # 再生セッション終了（枠を解放）
            player.paused_since = None
            player.paused_total = 0.0
            await _finish_announce(player)
            schedule_idle_disconnect(bot, player)
            await _redraw(bot, player)
            await _update_sub(bot, player, force=True)
            return
        if player.voice is None or not player.voice.is_connected():
            # ソース生成中にVCから落ちた: 曲を捨てずにキューの先頭へ戻す
            player.current = None
            player.queue.insert(0, track)
            return
        if not _can_encrypt(player.voice):
            await _wait_encrypt_ready(player.voice, timeout=5.0)
        source = discord.PCMVolumeTransformer(raw, volume=_eff_volume(player))

        def _after(err, _bot=bot, _player=player):
            if err:
                print(f"⚠️ 再生エラー: {err}")
            asyncio.run_coroutine_threadsafe(advance(_bot, _player), _bot.loop)

        try:
            player.voice.play(source, after=_after)
        except discord.ClientException as e:
            # 万一競合したら曲をキューの先頭へ戻して何もなかったことにする
            print(f"⚠️ 再生開始が競合しました（{e}）。曲をキューへ戻します。")
            player.current = None
            player.queue.insert(0, track)
            return
        # 再生開始: 進捗計測と先読みを開始し、サブ/歌詞パネルを更新する
        # レジューム再生の時は、経過時間が再開位置から続くように開始時刻をずらす
        player.started_at = time.monotonic() - seek
        if not player.session_started_at:
            player.session_started_at = time.monotonic()  # セッション開始（枠を占有）
        player.paused_since = None
        player.paused_total = 0.0
        player.played_urls.add(track.webpage_url)
        player.play_count += 1
        schedule_prefetch(player)
        # オートプレイ: 残りが少なくなったら裏で補充しておく
        if cfg.get("autoplay") and len(player.queue) <= AUTOPLAY_LOW \
                and not player.refilling:
            asyncio.create_task(_autoplay_refill_bg(bot, player))
        # 曲名アナウンス: 読み上げBOTへ「次はこの曲」と伝える
        if cfg.get("announce_tts", True):
            _write_announce(player, track)
        store.push_history(player.guild_id, track.to_dict())
        store.record_play(player.guild_id, track)
        snapshot_session(player)
        await _finish_announce(player)
        announced = False
        if cfg.get("announce", True) and player.text_channel_id:
            channel = bot.get_channel(player.text_channel_id)
            if channel is not None:
                try:
                    player.announce_msg = await channel.send(view=now_playing_view(player, track), **_send_kwargs(player))
                    player.announce_track = track
                    announced = True
                except Exception:
                    # 回線落ち等: 捨てずに保留し、復旧後に送る
                    player.pending_announce = track
            else:
                player.pending_announce = track
            snapshot_session(player)
        if announced and cfg.get("repost_panel", True):
            # お知らせの直後にパネルを一番下へ置き直す（流れて埋もれないように）
            await _repost(bot, player)
        else:
            await _redraw(bot, player)
        await _update_sub(bot, player, force=True)
        await _update_lyrics(bot, player)
        await _update_stats(bot, player)


async def advance(bot: commands.Bot, player: GuildPlayer):
    finished = player.current
    # 403等でストリームが即死した疑い: 開始直後（6秒未満）に終わったら
    # URLを取り直して1回だけ再試行する（意図的なスキップ時はしない）
    if (finished is not None and not player.skip_requested
            and not player.stopping and player.loop_mode == "off"
            and finished.duration and finished.duration > 20
            and player.started_at
            and time.monotonic() - player.started_at
            - player.paused_total < 6
            and player.retry_url != finished.webpage_url
            and player.voice is not None and player.voice.is_connected()):
        player.retry_url = finished.webpage_url
        player.force_fresh_url = finished.webpage_url
        player.prefetch.pop(finished.webpage_url, None)
        player.queue.insert(0, finished)
        print(f"🔁 ストリーム即死の疑い、URLを取り直して再試行: {finished.title}")
        await play_next(bot, player)
        return
    player.skip_requested = False
    if finished is not None and player.retry_url == finished.webpage_url:
        player.retry_url = ""
    if finished and player.loop_mode == "track":
        player.queue.insert(0, finished)
    elif finished and player.loop_mode == "queue":
        player.queue.append(finished)
    await play_next(bot, player)


async def start_if_idle(bot: commands.Bot, player: GuildPlayer):
    """止まっていれば再生を開始し、アイドルタイマーを解除する。"""
    player.cancel_idle()
    if player.voice and player.voice.is_connected() \
            and not player.voice.is_playing() and not player.voice.is_paused() \
            and not player.lock.locked():
        await play_next(bot, player)


# ---------------------------------------------------------------- 音量 / フィルター
def set_volume(player: GuildPlayer, percent: int) -> int:
    """音量を 0-200 に丸めて設定。再生中なら即反映する。"""
    percent = max(0, min(200, int(percent)))
    player.volume = percent
    _apply_volume(player)
    return percent


def cycle_loop(player: GuildPlayer) -> str:
    order = ["off", "track", "queue"]
    player.loop_mode = order[(order.index(player.loop_mode) + 1) % len(order)]
    return player.loop_mode


LOOP_TEXT = {"off": "オフ", "track": "この曲をループ", "queue": "キュー全体をループ"}


# ---------------------------------------------------------------- 切断 / 自動退出
async def disconnect_player(bot: commands.Bot, player: GuildPlayer):
    player.stopping = True  # 意図的な切断（VC落ち自動復帰の対象外）
    if player.rejoin_task and not player.rejoin_task.done():
        player.rejoin_task.cancel()
    player.rejoin_task = None
    player.session += 1
    player.cancel_timers()
    await _finish_announce(player)
    player.pending_announce = None
    player.pending_notices = []
    player.skip_requested = False
    player.retry_url = ""
    player.force_fresh_url = ""
    player.queue.clear()
    player.current = None
    store.clear_session(player.guild_id)  # 意図的な停止では復元しない
    player.started_at = 0.0
    player.session_started_at = 0.0
    player.paused_since = None
    player.paused_total = 0.0
    player.resume_url = ""
    player.resume_pos = 0.0
    player.prefetch.clear()
    player.played_urls.clear()
    player.seed_pool = []
    player.seed_pool_key = ""
    player.autoplay_mark.clear()
    player.play_count = 0
    if player.voice and player.voice.is_connected():
        await player.voice.disconnect(force=True)
    player.voice = None
    await _redraw(bot, player)
    await _update_sub(bot, player, force=True)
    await _update_lyrics(bot, player)


# ---------------------------------------------------------------- VC落ち対策（自動復帰）
async def _clear_stale_voice(guild, player: GuildPlayer) -> None:
    """guild 側に残った死んだボイスクライアントを掃除する。

    落ち方が中途半端だと guild.voice_client に接続できていない
    クライアントが残り続け、connect() が "Already connected to a
    voice channel." で失敗し続ける（2026-12-01 実発生）。
    """
    targets = []
    for vc in (guild.voice_client, player.voice):
        if vc is not None and vc not in targets:
            targets.append(vc)
    for vc in targets:
        try:
            await vc.disconnect(force=True)
        except Exception:
            pass
    player.voice = None
    if guild.voice_client is not None:
        # force 切断でも登録が残る場合は、ボイス状態を直接クリアする
        try:
            await guild.change_voice_state(channel=None)
        except Exception:
            pass
        await asyncio.sleep(1)


async def _rejoin_job(bot: commands.Bot, player: GuildPlayer):
    """落ちたVCへ自動で戻り、再生を再開する。最大約10分リトライする。"""
    await asyncio.sleep(3)
    for _ in range(40):
        if player.stopping:
            return
        cfg = store.guild_config(player.guild_id)
        if not cfg.get("stay_247"):
            return
        if player.voice and player.voice.is_connected():
            return
        guild = bot.get_guild(player.guild_id)
        if guild is None:
            return
        channel_id = player.last_voice_channel_id or cfg.get("last_vc_id")
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        await _clear_stale_voice(guild, player)
        try:
            player.voice = await channel.connect(self_deaf=True)
            await _wait_encrypt_ready(player.voice)
            print(f"🔁 VCへ自動再接続しました (guild {player.guild_id})")
            if player.text_channel_id:
                tc = bot.get_channel(player.text_channel_id)
                if tc is not None:
                    try:
                        await tc.send("🔁 VCから落ちたので、自動で再接続しました", **_send_kwargs(player))
                    except Exception:
                        pass
            await start_if_idle(bot, player)
            return
        except Exception as e:
            print(f"⚠️ VC再接続に失敗（リトライします）: {e}")
            player.voice = None
            await asyncio.sleep(15)
    # 約10分リトライしても戻れなかった: 「再生中」が残らないよう終了表示にする
    await _finish_announce(player)


def handle_bot_voice_drop(bot: commands.Bot, player: GuildPlayer):
    """BOT自身が意図せずVCから落ちた時の処理（常駐ON時のみ自動復帰）。"""
    if player.stopping:
        return
    cfg = store.guild_config(player.guild_id)
    # 中断された曲はキューの先頭へ戻し、再接続後は落ちた位置から再開する
    if player.current is not None:
        pos = elapsed_seconds(player)
        dur = player.current.duration or 0
        if pos >= 5 and (not dur or pos < dur - 5):
            # 切断検知の遅れぶんを少し巻き戻して再開位置にする
            player.resume_url = player.current.webpage_url
            player.resume_pos = max(0.0, pos - 2)
        else:
            player.resume_url = ""
            player.resume_pos = 0.0
        player.queue.insert(0, player.current)
        player.current = None
    player.started_at = 0.0
    player.paused_since = None
    player.paused_total = 0.0
    player.voice = None
    if not cfg.get("stay_247"):
        # 常駐OFF: 「再生中」が残らないよう終了表示に書き換える
        # （回線落ちで失敗しても保留され、復旧後に反映される）
        asyncio.create_task(_finish_announce(player))
        return
    if player.rejoin_task is None or player.rejoin_task.done():
        player.rejoin_task = asyncio.create_task(_rejoin_job(bot, player))


# ---------------------------------------------------------------- セッション復元（再起動対策）
_session_sigs: dict[int, tuple] = {}


def _track_payload(track: Track) -> dict:
    d = track.to_dict()
    d["requester"] = track.requester
    return d


def snapshot_session(player: GuildPlayer) -> None:
    """再起動時に復元できるよう、再生中の曲とキューを保存する。

    内容が変わっていない場合は保存しない（定期保存のコスト回避）。
    """
    try:
        announce = None
        if (player.announce_msg is not None
                and player.announce_track is not None):
            announce = {
                "channel_id": player.announce_msg.channel.id,
                "message_id": player.announce_msg.id,
                "track": _track_payload(player.announce_track),
            }
        sig = (player.current.webpage_url if player.current else "",
               tuple(t.webpage_url for t in player.queue),
               announce["message_id"] if announce else 0,
               tuple(i["message_id"] for i in player.pending_finish))
        if _session_sigs.get(player.guild_id) == sig:
            return
        _session_sigs[player.guild_id] = sig
        if (player.current is None and not player.queue
                and not player.pending_finish):
            store.clear_session(player.guild_id)
            return
        store.save_session(player.guild_id, {
            "current": _track_payload(player.current)
                       if player.current else None,
            "queue": [_track_payload(t) for t in player.queue[:500]],
            "announce": announce,
            "pending_finish": player.pending_finish,
        })
    except Exception:
        pass


_session_task: asyncio.Task | None = None


def start_session_saver(bot) -> None:
    global _session_task
    if _session_task is None or _session_task.done():
        _session_task = asyncio.create_task(_session_saver_loop(bot))


async def _session_saver_loop(bot) -> None:
    await bot.wait_until_ready()
    while True:
        try:
            for player in list(PLAYERS.values()):
                snapshot_session(player)
                await flush_pending_announces(bot, player)
        except Exception:
            pass
        await asyncio.sleep(10)


async def restore_sessions(bot: commands.Bot) -> None:
    """起動時: 保存されたセッション（再生中だった曲＋キュー）を復元する。

    再生中だった曲はキューの先頭に戻し、最初から再生し直す。
    常駐サーバーのVC復帰と再生再開は restore_stay_sessions 側が行う。
    """
    for gid, sess in list(store.data().get("sessions", {}).items()):
        if not isinstance(sess, dict):
            continue
        guild_id = int(gid)
        if bot.get_guild(guild_id) is None:
            continue
        player = get_player(guild_id)
        # 前回の「再生中」お知らせは再生が終わっているので、
        # 「再生終了」への書き換え保留として引き継ぐ（再起動で残らないように）
        known = {i["message_id"] for i in player.pending_finish}
        for item in sess.get("pending_finish") or []:
            if isinstance(item, dict) and item.get("message_id") \
                    and item["message_id"] not in known:
                player.pending_finish.append(item)
                known.add(item["message_id"])
        ann = sess.get("announce")
        if isinstance(ann, dict) and ann.get("message_id") \
                and ann["message_id"] not in known \
                and (player.announce_msg is None
                     or player.announce_msg.id != ann["message_id"]):
            player.pending_finish.append({
                "channel_id": ann.get("channel_id"),
                "message_id": ann["message_id"],
                "track": ann.get("track") or {}, "attempts": 0})
        if player.current is not None or player.queue:
            continue
        restored = 0
        cur = sess.get("current")
        if isinstance(cur, dict) and cur.get("webpage_url"):
            player.enqueue(Track.from_dict(
                cur, requester=cur.get("requester", "")))
            restored += 1
        for d in sess.get("queue") or []:
            if isinstance(d, dict) and d.get("webpage_url"):
                player.enqueue(Track.from_dict(
                    d, requester=d.get("requester", "")))
                restored += 1
        if restored:
            print(f"🔁 セッション復元: {restored}曲をキューに戻しました "
                  f"(guild {guild_id})")


async def restore_stay_sessions(bot: commands.Bot):
    """起動時: 常駐ONのサーバーは前回のVCへ自動で戻る。

    オートプレイもONなら、最後に再生した曲の関連曲から垂れ流しを再開する。
    """
    for gid, cfg in list(store.data()["guilds"].items()):
        if not cfg.get("stay_247") or not cfg.get("last_vc_id"):
            continue
        guild_id = int(gid)
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue
        channel = guild.get_channel(int(cfg["last_vc_id"]))
        if channel is None:
            continue
        player = get_player(guild_id)
        if player.voice and player.voice.is_connected():
            continue  # 既に接続中なら何もしない（再接続時の二重接続防止）
        player.last_voice_channel_id = channel.id
        player.text_channel_id = None
        # パネル設置チャンネルを通知先として使う（あれば）
        for kind in ("panels", "sub_panels", "lyrics_panels"):
            loc = store.panel_loc(kind, guild_id)
            if loc:
                player.text_channel_id = loc["channel"]
                break
        try:
            player.voice = await channel.connect(self_deaf=True)
            await _wait_encrypt_ready(player.voice)
            print(f"🔁 起動時: 常駐VCへ復帰しました (guild {guild_id})")
        except Exception as e:
            print(f"⚠️ 起動時のVC復帰に失敗 (guild {guild_id}): {e}")
            player.voice = None
            continue
        if cfg.get("autoplay") and not player.queue:
            resumed = 0
            if effective_seeds(cfg):
                resumed = await _autoplay_refill(bot, player, notify=False)
            else:
                hist = store.history(guild_id, 1)
                if hist:
                    seed = Track.from_dict(hist[0], requester="オートプレイ")
                    try:
                        related = await fetch_related_tracks(
                            seed, "オートプレイ", set(), limit=10)
                    except Exception:
                        related = []
                    for t in related:
                        player.enqueue(t)
                    resumed = len(related)
            if resumed and player.text_channel_id:
                tc = bot.get_channel(player.text_channel_id)
                if tc is not None:
                    try:
                        await tc.send(
                            f"📻 再起動から復帰: {resumed}曲で垂れ流しを再開します",
                            **_send_kwargs(player))
                    except Exception:
                        pass
        await start_if_idle(bot, player)


def schedule_idle_disconnect(bot: commands.Bot, player: GuildPlayer):
    cfg = store.guild_config(player.guild_id)
    if cfg.get("stay_247"):
        return
    player.cancel_idle()
    seconds = int(cfg.get("idle_seconds", 180))

    async def _job():
        try:
            await asyncio.sleep(seconds)
            if player.voice and player.voice.is_connected() \
                    and not player.voice.is_playing() and not player.voice.is_paused():
                await disconnect_player(bot, player)
        except asyncio.CancelledError:
            pass

    player.idle_task = asyncio.create_task(_job())


def schedule_alone_disconnect(bot: commands.Bot, player: GuildPlayer):
    cfg = store.guild_config(player.guild_id)
    if cfg.get("stay_247"):
        return
    if player.alone_task and not player.alone_task.done():
        return
    seconds = int(cfg.get("alone_seconds", 60))

    async def _job():
        try:
            await asyncio.sleep(seconds)
            await disconnect_player(bot, player)
        except asyncio.CancelledError:
            pass

    player.alone_task = asyncio.create_task(_job())


def cancel_alone_disconnect(player: GuildPlayer):
    if player.alone_task and not player.alone_task.done():
        player.alone_task.cancel()
    player.alone_task = None


# ---------------------------------------------------------------- キュー追加
async def resolve_only(query: str, requester: str,
                       progress=None) -> tuple[list[Track], str]:
    """入力を曲リストへ解決だけする（キューへは入れない）。

    プレイリストのシャッフル確認など、追加前にユーザーへ聞きたい時に使う。
    """
    return await resolve_query(query, requester, progress=progress)


async def enqueue_query_list(bot: commands.Bot, player: GuildPlayer,
                             queries: list[str], requester: str,
                             label: str, source: str = "spotify") -> str:
    """検索語リストをシャッフルし、1曲ずつ解決してキューへ逐次追加する。

    最初の曲が入り次第すぐ再生を始め、残りはバックグラウンドで追加する。
    追加し終わったら完了メッセージを出す。開始時の案内文を返す。
    """
    queries = list(queries)
    random.shuffle(queries)
    session = player.session

    async def fill_rest():
        added = 0
        for q in queries:
            if player.session != session:
                return  # /停止 などで中断
            try:
                track, _ = await search_with_fallback(q, requester)
                track.source = source
            except Exception:
                continue
            player.enqueue(track)
            added += 1
            try:
                await start_if_idle(bot, player)
            except Exception as e:
                # 1回の再生開始失敗で残り全曲の追加が止まらないようにする
                print(f"⚠️ 逐次追加中の再生開始に失敗（続行します）: {e}")
            if added % 10 == 0:
                await _redraw(bot, player)
        if player.session != session:
            return
        await _redraw(bot, player)
        if player.text_channel_id:
            channel = bot.get_channel(player.text_channel_id)
            if channel is not None:
                try:
                    await channel.send(
                        f"✅ {label}の全{added}曲を追加しました（シャッフル済み）",
                        **_send_kwargs(player))
                except Exception:
                    pass

    asyncio.create_task(fill_rest())
    return (f"📚 {label}（{len(queries)}曲）をシャッフルして"
            "1曲ずつ追加しています。最初の曲から再生します。")


async def add_query(bot: commands.Bot, player: GuildPlayer, query: str,
                    requester: str, text_channel_id: Optional[int] = None,
                    progress=None) -> tuple[list[Track], str]:
    """入力を解決してキューへ追加し、止まっていれば再生を始める。

    プレイリストの扱い（高速化仕様）:
    - プレイリストは確認なしで自動シャッフルする。
    - Spotifyプレイリスト/アルバムは、全曲解決を待たずに
      「1曲ずつ解決してキューへ追加」をバックグラウンドで行い、
      最初の曲が入り次第すぐ再生を始める。
    - YouTubeプレイリスト / SoundCloudセットは一覧取得が1回で済むため、
      シャッフルして一括追加する。
    """
    if text_channel_id:
        player.text_channel_id = text_channel_id

    # --- Spotify プレイリスト / アルバム: 逐次追加（バックグラウンド）
    coll = await get_spotify_collection(query)
    if coll is not None:
        name, queries = coll
        if not queries:
            raise commands.CommandError("Spotifyプレイリストの読み取りに失敗しました。")
        label = f"Spotifyプレイリスト「{name}」" if name else "Spotifyプレイリスト"
        note = await enqueue_query_list(bot, player, queries, requester,
                                        label, source="spotify")
        return [], note

    # --- YouTubeプレイリスト / SoundCloudセット: シャッフルして一括追加
    if is_playlist_query(query):
        tracks, note = await resolve_query(query, requester, progress=progress)
        if len(tracks) > 1:
            random.shuffle(tracks)
            note += "\n（プレイリストをシャッフルして追加しました）"
        for t in tracks:
            player.enqueue(t)
        await start_if_idle(bot, player)
        await _redraw(bot, player)
        return tracks, note

    # --- 通常（単曲 / 検索）
    tracks, note = await resolve_query(query, requester, progress=progress)
    for t in tracks:
        player.enqueue(t)
    await start_if_idle(bot, player)
    await _redraw(bot, player)
    return tracks, note


def insert_next(player: GuildPlayer, tracks: list[Track]) -> None:
    """曲をキューの先頭へ割り込ませる（順番は維持）。"""
    for t in reversed(list(tracks)):
        player.queue.insert(0, t)
    try:
        schedule_prefetch(player)
    except Exception:
        pass
    snapshot_session(player)


async def add_query_priority(bot: commands.Bot, player: GuildPlayer, query: str,
                             requester: str,
                             text_channel_id: Optional[int] = None) -> tuple[list[Track], str]:
    """割り込み予約: 解決した曲をキューの先頭へ入れ、現在の曲の次に再生する。

    Spotifyプレイリスト/アルバムは通常追加と同じく1曲ずつ解決するが、
    追加先がキューの先頭ブロックになる（順番を保って割り込む）。
    """
    if text_channel_id:
        player.text_channel_id = text_channel_id

    coll = await get_spotify_collection(query)
    if coll is not None:
        name, queries = coll
        if not queries:
            raise commands.CommandError("Spotifyプレイリストの読み取りに失敗しました。")
        random.shuffle(queries)
        label = f"「{name}」" if name else ""
        session = player.session
        state = {"idx": 0, "added": 0}

        async def fill_priority():
            for q in queries:
                if player.session != session:
                    return
                try:
                    track, _ = await search_with_fallback(q, requester)
                    track.source = "spotify"
                except Exception:
                    continue
                player.queue.insert(state["idx"], track)
                state["idx"] += 1
                state["added"] += 1
                try:
                    schedule_prefetch(player)
                except Exception:
                    pass
                try:
                    await start_if_idle(bot, player)
                except Exception as e:
                    print(f"⚠️ 割り込み追加中の再生開始に失敗（続行します）: {e}")
                if state["added"] % 10 == 0:
                    await _redraw(bot, player)
            if player.session != session:
                return
            await _redraw(bot, player)
            if player.text_channel_id:
                channel = bot.get_channel(player.text_channel_id)
                if channel is not None:
                    try:
                        await channel.send(
                            f"⏭️ 割り込み予約: Spotifyプレイリスト{label}の全{state['added']}曲を先頭に追加しました",
                            **_send_kwargs(player))
                    except Exception:
                        pass

        asyncio.create_task(fill_priority())
        return [], (f"⏭️ 割り込み予約: Spotifyプレイリスト{label}（{len(queries)}曲）をシャッフルして"
                    "キューの先頭へ1曲ずつ入れています。現在の曲の次から再生します。")

    tracks, note = await resolve_query(query, requester)
    if is_playlist_query(query) and len(tracks) > 1:
        random.shuffle(tracks)
        note += "\n（プレイリストをシャッフルしました）"
    insert_next(player, tracks)
    await start_if_idle(bot, player)
    await _redraw(bot, player)
    return tracks, note


async def add_tracks(bot: commands.Bot, player: GuildPlayer, tracks: list[Track],
                     text_channel_id: Optional[int] = None,
                     shuffle: bool = False) -> None:
    """既に Track 化された曲（お気に入り/マイリスト等）を追加する。"""
    if text_channel_id:
        player.text_channel_id = text_channel_id
    tracks = list(tracks)
    if shuffle and len(tracks) > 1:
        random.shuffle(tracks)
    for t in tracks:
        player.enqueue(t)
    snapshot_session(player)
    await start_if_idle(bot, player)
    await _redraw(bot, player)


# ---------------------------------------------------------------- DJロール判定
def can_control_member(member) -> bool:
    """DJロール設定時: 管理者 or DJロール所持者のみ操作可。未設定なら全員可。"""
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator:
        return True
    cfg = store.guild_config(member.guild.id)
    role_id = cfg.get("dj_role_id")
    if not role_id:
        return True
    return any(r.id == int(role_id) for r in member.roles)


def can_control(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        return False
    return can_control_member(interaction.user)


# 全員に触られると困る設定（設定変更ロール or 管理者のみ変更可）
DANGEROUS_SETTING_KEYS = {
    "dj_role_id", "settings_role_id", "stay_247",
    "idle_seconds", "alone_seconds", "autoplay_seeds", "announce_text",
}


def can_change_setting(interaction: discord.Interaction, key: str) -> bool:
    """設定項目を変更できるか。

    危険な設定: 管理者は常時可。それ以外は設定変更ロール所持者のみ
    （ロール未設定なら管理者のみ）。それ以外の設定は通常の操作権限に従う。
    """
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return False
    if interaction.user.guild_permissions.administrator:
        return True
    if key in DANGEROUS_SETTING_KEYS:
        cfg = store.guild_config(interaction.guild.id)
        role_id = cfg.get("settings_role_id")
        if not role_id:
            return False
        return any(r.id == int(role_id) for r in interaction.user.roles)
    return can_control(interaction)
