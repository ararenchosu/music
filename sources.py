# -*- coding: utf-8 -*-
"""
sources.py — 音源の解決（yt-dlp）

対応:
- YouTube: 検索 / 動画URL / プレイリストURL
- SoundCloud: 検索 / URL
- Spotify: spotify.py で検索語に変換してから下記で解決

フォールバック設計:
- YouTube の検索・取得が失敗したら、同じ検索語で SoundCloud を検索し直す。
  無料ホストでは YouTube 側のIPブロックが起きやすいため、その場合でも
  SoundCloud の曲なら再生を続けられるようにするための保険。
  （URLを直接指定された場合はそのURLを尊重し、フォールバックしない）
"""

import asyncio
import re
from typing import Optional

import discord
import yt_dlp

import spotify as spotify_mod
from core import (Track, build_ydl_opts, make_track,
                  FFMPEG, FFMPEG_BEFORE_OPTS, FILTERS)

BUILD_TAG = "super-music-20261127"


# ---------------------------------------------------------------- yt-dlp 実行
async def _extract(query: str, opts: dict) -> dict:
    loop = asyncio.get_running_loop()

    def _run():
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(query, download=False)

    return await loop.run_in_executor(None, _run)


async def ytdl_extract(query: str, *, flat: bool = False,
                       any_format: bool = False,
                       source: str = "youtube") -> dict:
    opts = build_ydl_opts(flat=flat, no_format=any_format, source=source)
    try:
        return await _extract(query, opts)
    except Exception as e:
        # フォーマット指定が合わない場合は緩めて1回だけ再試行
        if "format is not available" in str(e).lower() and not flat and not any_format:
            loose = build_ydl_opts(flat=flat, source=source)
            loose["format"] = "bestaudio/best/worst"
            return await _extract(query, loose)
        raise


def _first_entry(info: dict) -> dict:
    if "entries" in info and info["entries"]:
        return info["entries"][0]
    return info


async def get_spotify_collection(query: str):
    """Spotifyプレイリスト/アルバムなら (名前, [検索語...])、違うなら None を返す。

    曲の解決はしない（検索語リストだけ返す）ので高速。
    1曲ずつの解決は player 側のバックグラウンド処理で行う。
    """
    if not spotify_mod.COLLECTION_RE.search(query):
        return None
    name, queries = await spotify_mod.resolve_collection_queries(query)
    return name, queries


def is_playlist_query(query: str) -> bool:
    """入力がプレイリスト系リンクかどうか（シャッフル確認の表示判定用）。"""
    q = query.strip()
    if spotify_mod.COLLECTION_RE.search(q):
        return True
    if q.startswith(("http://", "https://")):
        if "youtube.com" in q and "list=" in q:
            return True
        if "soundcloud.com" in q and "/sets/" in q:
            return True
    return False


# ---------------------------------------------------------------- 単曲の解決
async def search_youtube(query: str, requester: str) -> Track:
    info = await ytdl_extract(f"ytsearch1:{query}")
    track = make_track(_first_entry(info), requester, source="youtube")
    if not track.webpage_url:
        raise RuntimeError("YouTubeで曲が見つかりませんでした")
    return track


_AI_BAD_WORDS = ("歌ってみた", "弾いてみた", "踊ってみた", "カラオケ", "karaoke",
                 "オルゴール", "nightcore", "slowed", "替え歌", "メドレー",
                 "作業用", "リアクション", "reaction", "cover", "カバー")


def _ai_entry_score(entry: dict, artist: str, title: str) -> int:
    """AI選曲の候補スコア。本家・公式らしいものが高くなる。"""
    t = entry.get("title") or ""
    tl = t.lower()
    ch = entry.get("channel") or entry.get("uploader") or ""
    chl = ch.lower()
    dur = entry.get("duration") or 0

    def norm(s: str) -> str:
        return s.lower().replace(" ", "").replace("　", "")

    score = 0
    if title and norm(title) in norm(t):
        score += 50
    if artist:
        if norm(artist) in norm(t):
            score += 20
        if norm(artist) in norm(ch):
            score += 25
    if "- topic" in chl or "公式" in ch or "official" in chl:
        score += 20
    if "official" in tl or "公式" in t or "music video" in tl:
        score += 8
    for w in _AI_BAD_WORDS:
        if w in tl:
            score -= 40
    if dur:
        if dur < 60:
            score -= 30
        elif dur > 900:
            score -= 30
    return score


async def search_youtube_best(artist: str, title: str,
                              requester: str) -> Track:
    """AI選曲用: YouTubeを直接検索し、候補10件から本家らしい1件を選ぶ。

    ytsearch1 の先頭は歌ってみた・カラオケ等が混ざりやすいので、
    タイトル一致・公式チャンネル等でスコアリングして選ぶ。
    """
    query = f"{artist} {title}".strip()
    info = await ytdl_extract(f"ytsearch10:{query}", flat=True)
    entries = [e for e in (info.get("entries") or []) if e and e.get("id")]
    if not entries:
        raise RuntimeError("YouTubeで曲が見つかりませんでした")
    best = max(entries, key=lambda e: _ai_entry_score(e, artist, title))
    url = f"https://www.youtube.com/watch?v={best['id']}"
    return await extract_url(url, requester)


async def search_soundcloud(query: str, requester: str) -> Track:
    info = await ytdl_extract(f"scsearch1:{query}", source="soundcloud")
    track = make_track(_first_entry(info), requester, source="soundcloud")
    if not track.webpage_url:
        raise RuntimeError("SoundCloudで曲が見つかりませんでした")
    return track


async def search_with_fallback(query: str, requester: str) -> tuple[Track, str]:
    """検索語 -> 曲。YouTube失敗時は SoundCloud へ自動フォールバックする。

    戻り値: (Track, 補足メッセージ)
    """
    try:
        return await search_youtube(query, requester), ""
    except Exception:
        track = await search_soundcloud(query, requester)
        return track, "（YouTubeで取得できなかったため SoundCloud から再生します）"


async def extract_url(url: str, requester: str) -> Track:
    source = "soundcloud" if "soundcloud.com" in url else "youtube"
    info = await ytdl_extract(url, source=source)
    track = make_track(_first_entry(info), requester, source=source)
    if not track.webpage_url:
        raise RuntimeError("曲の情報を取得できませんでした")
    return track


# ---------------------------------------------------------------- 入力全体の解決
async def resolve_query(query: str, requester: str,
                        progress=None) -> tuple[list[Track], str]:
    """ユーザー入力（検索語 / 各種URL / Spotifyリンク）を曲リストへ解決する。

    progress: async callable(done, total) — プレイリスト追加の進捗通知用（任意）
    戻り値: (追加する曲リスト, 補足メッセージ)
    Spotifyコレクションは「最初の1曲を即返し、残りは呼び出し側で背景追加」ではなく、
    ここで全曲を順に解決して返す（進捗は progress で通知）。
    """
    query = query.strip()
    note = ""

    # --- Spotify 曲リンク
    if spotify_mod.TRACK_RE.search(query):
        search_text = await spotify_mod.resolve_track_query(query)
        if not search_text:
            raise RuntimeError("Spotifyリンクの読み取りに失敗しました")
        track, fb = await search_with_fallback(search_text, requester)
        track.source = "spotify"
        track.origin_url = query
        return [track], ("Spotifyリンクから検索しました。" + fb)

    # --- Spotify プレイリスト / アルバム
    if spotify_mod.COLLECTION_RE.search(query):
        name, queries = await spotify_mod.resolve_collection_queries(query)
        if not queries:
            raise RuntimeError("Spotifyプレイリストの読み取りに失敗しました")
        label = f"「{name}」" if name else ""
        tracks: list[Track] = []
        for i, q in enumerate(queries):
            try:
                track, _ = await search_with_fallback(q, requester)
                track.source = "spotify"
                tracks.append(track)
            except Exception:
                pass
            if progress:
                await progress(i + 1, len(queries))
        if not tracks:
            raise RuntimeError("プレイリストの曲が1曲も見つかりませんでした")
        return tracks, f"Spotify{label}から{len(tracks)}曲を追加しました。"

    # --- URL
    if query.startswith(("http://", "https://")):
        # YouTubeプレイリスト
        if "youtube.com" in query and "list=" in query:
            info = await ytdl_extract(query, flat=True)
            tracks = []
            for entry in (info.get("entries") or []):
                if entry and entry.get("id"):
                    t = make_track(entry, requester, source="youtube")
                    if t.webpage_url:
                        tracks.append(t)
            if not tracks:
                raise RuntimeError("プレイリストが空か読み取れませんでした")
            return tracks, f"YouTubeプレイリストから{len(tracks)}曲を追加しました。"
        # SoundCloud セット（プレイリスト）
        if "soundcloud.com" in query and "/sets/" in query:
            info = await ytdl_extract(query, flat=True, source="soundcloud")
            tracks = []
            for entry in (info.get("entries") or []):
                if entry and entry.get("id"):
                    t = make_track(entry, requester, source="soundcloud")
                    t.webpage_url = entry.get("url") or t.webpage_url
                    if t.webpage_url:
                        tracks.append(t)
            if tracks:
                return tracks, f"SoundCloudセットから{len(tracks)}曲を追加しました。"
        track = await extract_url(query, requester)
        return [track], note

    # --- 検索語（YouTube -> SoundCloud フォールバック）
    track, fb = await search_with_fallback(query, requester)
    return [track], fb


# ---------------------------------------------------------------- 再生ソース生成
async def resolve_stream_url(webpage_url: str) -> str:
    """再生直前にストリームURLを取り直す（待機中のURL失効を避ける）。"""
    source = "soundcloud" if "soundcloud.com" in webpage_url else "youtube"
    info = await ytdl_extract(webpage_url, source=source)
    url = info.get("url")
    if not url:
        raise RuntimeError("ストリームURLを取得できませんでした")
    return url


def build_audio_source_from_stream(stream: str, filter_key: str = "none",
                                   seek: float = 0.0) -> discord.AudioSource:
    """既に取得済みのストリームURLから再生ソースを作る（先読み用）。

    seek > 0 の時は入力シークでその位置から再生する（VC落ち後のレジューム用）。
    """
    options = "-vn"
    af = FILTERS.get(filter_key, FILTERS["none"])["af"]
    if af:
        options = f"-vn -af {af}"
    before = FFMPEG_BEFORE_OPTS
    if seek and seek > 0:
        before = f"-ss {seek:.1f} {before}"
    return discord.FFmpegPCMAudio(
        stream, executable=FFMPEG,
        before_options=before, options=options)


async def build_audio_source(webpage_url: str, filter_key: str = "none",
                             seek: float = 0.0) -> discord.AudioSource:
    """ストリームURL + FFmpegフィルターから再生ソースを作る（音量は付けない）。

    音量は player 側で PCMVolumeTransformer を被せて制御する。
    """
    stream = await resolve_stream_url(webpage_url)
    return build_audio_source_from_stream(stream, filter_key, seek=seek)


async def fetch_search_tracks(query: str, requester: str, limit: int = 25) -> list[Track]:
    """検索語の上位結果を複数曲返す（種曲プール用）。"""
    try:
        info = await ytdl_extract(f"ytsearch{limit}:{query}", flat=True)
    except Exception:
        return []
    out: list[Track] = []
    for entry in (info.get("entries") or []):
        if entry and entry.get("id"):
            t = make_track(entry, requester, source="youtube")
            if t.webpage_url:
                out.append(t)
    return out


# ---------------------------------------------------------------- 関連曲（オートプレイ用）
def _youtube_video_id(url: str) -> str:
    from urllib.parse import urlparse, parse_qs
    try:
        q = parse_qs(urlparse(url).query)
        if q.get("v"):
            return q["v"][0]
        parts = [p for p in urlparse(url).path.split("/") if p]
        if parts:
            return parts[-1]
    except Exception:
        pass
    return ""


async def fetch_related_tracks(track: Track, requester: str,
                               exclude_urls: set, limit: int = 10) -> list[Track]:
    """YouTubeミックス（RDリスト）から関連曲を取得する。

    再生済み（exclude_urls）と重複は除き、最大 limit 曲まで返す。
    SoundCloud曲など YouTube でない曲は空リスト。
    """
    vid = _youtube_video_id(track.webpage_url)
    if not vid:
        return []
    mix_url = f"https://www.youtube.com/watch?v={vid}&list=RD{vid}"
    try:
        info = await ytdl_extract(mix_url, flat=True)
    except Exception:
        return []
    out: list[Track] = []
    seen = set(exclude_urls)
    for entry in (info.get("entries") or []):
        if not entry or not entry.get("id"):
            continue
        t = make_track(entry, requester, source="youtube")
        if not t.webpage_url or t.webpage_url in seen:
            continue
        seen.add(t.webpage_url)
        out.append(t)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- 診断用
async def extract_raw_youtube(url: str) -> dict:
    """フォーマット選択を介さず生の動画情報を取る（/診断 用）。"""
    loop = asyncio.get_running_loop()
    opts = build_ydl_opts(no_format=True)

    def _run():
        with yt_dlp.YoutubeDL(opts) as ydl:
            ie = ydl.get_info_extractor("Youtube")
            return ie.extract(url)

    return await loop.run_in_executor(None, _run)


def summarize_formats(formats: list) -> dict:
    audio_only = [f for f in formats
                  if f.get("acodec") not in (None, "none")
                  and f.get("vcodec") in (None, "none")]
    playable = [f for f in formats if f.get("acodec") not in (None, "none")]
    storyboards = [f for f in formats
                   if str(f.get("format_id", "")).startswith("sb")
                   or f.get("ext") == "mhtml"]
    return {"total": len(formats), "audio_only": len(audio_only),
            "playable": len(playable), "storyboards": len(storyboards)}


async def check_soundcloud() -> tuple[bool, str]:
    """/診断 用: SoundCloud 検索が通るか軽く確認する。"""
    try:
        info = await ytdl_extract("scsearch1:lofi", source="soundcloud")
        entry = _first_entry(info)
        if entry and entry.get("title"):
            return True, f"検索OK（例: {entry['title'][:40]}）"
        return False, "検索結果が空でした"
    except Exception as e:
        return False, f"検索失敗: {str(e)[:120]}"


# ---------------------------------------------------------------- プレイリストファイル取込
def parse_playlist_file(text: str) -> list[str]:
    """プレイリスト書き出しファイル（CSV / テキスト）から検索語リストを作る。

    - Exportify の CSV: "Track Name" と "Artist Name(s)" 列を使う
    - それ以外: 1行1曲のテキストとして各行をそのまま検索語にする
    """
    text = (text or "").lstrip("\ufeff")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    queries: list[str] = []
    if "," in lines[0] and "Track Name" in lines[0]:
        import csv
        import io
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            title = (row.get("Track Name") or "").strip()
            artist = (row.get("Artist Name(s)") or "").strip()
            if title:
                queries.append(f"{artist} {title}".strip())
        return queries[:5000]
    for ln in lines:
        ln = ln.strip().lstrip("-・*").strip()
        ln = re.sub(r"^\d+\s*[.)、.]\s*", "", ln)  # 先頭の番号を外す
        if ln and not ln.startswith("#"):
            queries.append(ln)
    return queries[:5000]
