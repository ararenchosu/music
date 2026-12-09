# -*- coding: utf-8 -*-
"""
store.py — 永続化（data.json）

保存するもの:
- guilds:    サーバーごとの設定（DJロール / デフォルト音量 / 自動退出秒数 /
             常駐モード / 再生開始のお知らせ）
- panels:    常設パネルの設置場所（guild_id -> {channel, message}）
- favorites: ユーザーごとのお気に入り曲リスト
- mylists:   ユーザーごとのマイリスト（名前 -> 曲リスト）
- history:   サーバーごとの再生履歴（直近分のみ）

書き込みは「全部を1回で書く」単純な方式。スマホ運用の小規模BOT前提で、
競合よりも壊れにくさを優先する（書き込み途中の破損に備えて一時ファイル経由＋
前回の内容を data.json.bak に残し、読み込みに失敗したらそこから復旧する）。
"""

import json
import os
import shutil
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"
BACKUP_FILE = BASE_DIR / "data.json.bak"  # 前回保存した内容（復旧用）

DEFAULT_GUILD_CONFIG = {
    "dj_role_id": None,        # DJロールID（未設定なら全員操作可）
    "default_volume": 100,     # 0-200
    "idle_seconds": 180,       # 無再生が続いたら退出するまでの秒数
    "alone_seconds": 60,       # BOTだけがVCに残ったら退出するまでの秒数
    "stay_247": False,         # 24時間常駐モード（自動退出を無効化）
    "announce": True,          # 再生開始通知を出すか
    "ducking": True,           # 読み上げBOTの発話中は音楽を自動で小さくする
    "announce_tts": True,      # 曲の開始を読み上げBOTに読み上げてもらう
    "announce_text": "次は、{title} です",  # 曲名アナウンスの文章（{title}が曲名）
    "settings_role_id": None,  # 設定変更ロール（危険な設定の変更に必要。None=管理者のみ）
    "ai_request_channel_id": 0,  # AIリクエスト受付チャンネル（0=未設定）
    "ai_guide_message_id": 0,    # AIリクエスト案内embのメッセージID
    "repost_panel": True,      # 再生開始通知の直後にパネルを一番下へ再設置するか
    "autoplay": False,         # キューが尽きたら関連曲を自動で流し続けるか
    "last_vc_id": None,        # 最後に接続していたVC（常駐時の自動復帰先）
    "silent_notify": False,    # BOTのお知らせを通知なし（サイレント）で送るか
    "autoplay_seed": "",       # 旧・単一種曲（互換用。通常は autoplay_seeds を使う）
    "autoplay_seeds": [],      # オートプレイの種曲リスト（複数可）
}

HISTORY_LIMIT = 50

_data: dict = {
    "guilds": {},
    "panels": {},        # メインパネル
    "sub_panels": {},    # サブパネル（再生中の曲情報）
    "lyrics_panels": {},  # 歌詞パネル
    "stats_panels": {},  # 統計パネル
    "help_panels": {},  # 使い方パネル
    "favorites": {},
    "mylists": {},
    "history": {},
    "sessions": {},   # 再起動復元用（再生中の曲＋キュー）
    "stats": {},      # 再生統計（全期間・サーバーごと）
    "blacklist": {"guilds": {}, "users": {}},  # 利用停止（オーナー専用）
    "pending_purge": {},   # 退出したサーバー {guild_id: 退出時刻}（24時間後に自動削除）
    "support_invite_url": "https://discord.gg/ZHt5kCdvFM",  # サポートサーバーの招待リンク（""=未設定）
    "invite_message": {},   # 自動更新する導入リンクembed {channel_id, message_id}
    "play_cooldowns": {},   # 同時再生の強制終了クールダウン {guild_id: 終了時刻}
    "queue_status_message": {},   # 自動更新する /キュー状況 embed {channel_id, message_id}
    "endless": {},         # エンドレス再生のプール {guild_id: {"tracks": [...]}}
    "endless_panels": {},  # エンドレス再生パネルの場所
}

PANEL_KINDS = ("panels", "sub_panels", "lyrics_panels", "stats_panels")


def _merge(raw) -> bool:
    """読み込んだ dict を _data に取り込む。dict でなければ False。"""
    if not isinstance(raw, dict):
        return False
    for key in _data:
        if isinstance(raw.get(key), dict):
            _data[key] = raw[key]
    if isinstance(raw.get("support_invite_url"), str):
        _data["support_invite_url"] = raw["support_invite_url"]
    return True


def load_data() -> dict:
    """data.json を読む。無ければデフォルト構造で開始する。

    本体が壊れていたら data.json.bak（前回の保存内容）から復旧する。
    """
    global _data
    try:
        raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if _merge(raw):
            return _data
        raise ValueError("data.json の形式が不正です")
    except FileNotFoundError:
        return _data
    except Exception as e:
        print(f"⚠️ data.json の読み込みに失敗: {e}")
    try:
        raw = json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
        if _merge(raw):
            print("♻️ data.json.bak からデータを復旧しました")
            return _data
    except Exception:
        pass
    print("⚠️ バックアップからも復旧できませんでした（初期状態で開始）")
    return _data


def save_data() -> None:
    """一時ファイルへ書いてから置き換える（途中で落ちても本体を壊さない）。

    置き換える前に、現在の本体を data.json.bak へ退避する
    （次に本体が壊れて読めなくなっても、前回の内容から復旧できる）。
    """
    try:
        if DATA_FILE.exists():
            try:
                shutil.copyfile(DATA_FILE, BACKUP_FILE)
            except Exception:
                pass  # バックアップ失敗で保存自体は止めない
        tmp = DATA_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, DATA_FILE)
    except Exception as e:
        print(f"⚠️ data.json の保存に失敗: {e}")


def data() -> dict:
    return _data


# ---------------------------------------------------------------- サポートリンク
def get_support_invite_url() -> str:
    """サポートサーバーの招待リンク（未設定なら ""）。"""
    url = _data.get("support_invite_url")
    return url if isinstance(url, str) else ""


def set_support_invite_url(url: str) -> str:
    """サポートサーバーの招待リンクを設定する（"" で解除）。"""
    _data["support_invite_url"] = (url or "").strip()
    save_data()
    return _data["support_invite_url"]


# ---------------------------------------------------------------- 導入リンクembed
def set_invite_message(channel_id: int, message_id: int) -> None:
    """自動更新の対象にする導入リンクembedを記録する（最後に投稿した1件）。"""
    _data["invite_message"] = {"channel_id": int(channel_id),
                                "message_id": int(message_id)}
    save_data()


def get_invite_message() -> dict | None:
    """記録済みの導入リンクembedの場所。無ければ None。"""
    loc = _data.get("invite_message")
    if (isinstance(loc, dict) and loc.get("channel_id")
            and loc.get("message_id")):
        return loc
    return None


def clear_invite_message() -> None:
    """導入リンクembedの記録を消す（メッセージが消えた時など）。"""
    if _data.get("invite_message"):
        _data["invite_message"] = {}
        save_data()


# ---------------------------------------------------------------- サーバー設定
def guild_config(guild_id: int) -> dict:
    """サーバー設定を返す（無ければデフォルトで作る）。"""
    key = str(guild_id)
    cfg = _data["guilds"].get(key)
    if cfg is None:
        cfg = dict(DEFAULT_GUILD_CONFIG)
        _data["guilds"][key] = cfg
        save_data()
    else:
        # 旧データに項目が足りない場合はデフォルトで補う
        for k, v in DEFAULT_GUILD_CONFIG.items():
            cfg.setdefault(k, v)
    # リスト型デフォルトの共有を防ぐ（サーバー間で同じリストを掴まない）
    if cfg.get("autoplay_seeds") is DEFAULT_GUILD_CONFIG["autoplay_seeds"]:
        cfg["autoplay_seeds"] = []
    return cfg


def set_guild_config(guild_id: int, **kwargs) -> dict:
    cfg = guild_config(guild_id)
    cfg.update(kwargs)
    save_data()
    return cfg


# ---------------------------------------------------------------- セッション保存（再起動時のキュー復元）
def save_session(guild_id: int, payload: dict) -> None:
    """再起動復元用に、再生中の曲とキューを保存する。"""
    _kind_map("sessions")[str(guild_id)] = payload
    save_data()


def load_session(guild_id: int) -> dict | None:
    sess = _kind_map("sessions").get(str(guild_id))
    return sess if isinstance(sess, dict) else None


def clear_session(guild_id: int) -> None:
    sessions = _kind_map("sessions")
    if str(guild_id) in sessions:
        del sessions[str(guild_id)]
        save_data()

# ---------------------------------------------------------------- パネル設置場所
def _kind_map(kind: str) -> dict:
    """パネル種別ごとの辞書を返す（未知の種別は自動で作る）。"""
    if not isinstance(_data.get(kind), dict):
        _data[kind] = {}
    return _data[kind]


def save_panel_loc(kind: str, guild_id: int, channel_id: int, message_id: int) -> None:
    """kind: panels / sub_panels / lyrics_panels / lyrics_search_panels"""
    _kind_map(kind)[str(guild_id)] = {"channel": channel_id, "message": message_id}
    save_data()


def panel_loc(kind: str, guild_id: int) -> dict | None:
    return _kind_map(kind).get(str(guild_id))


def all_panel_locs(kind: str) -> dict:
    return dict(_kind_map(kind))


def drop_panel_loc(kind: str, guild_id: int) -> None:
    _kind_map(kind).pop(str(guild_id), None)
    save_data()


def save_panel(guild_id: int, channel_id: int, message_id: int) -> None:
    save_panel_loc("panels", guild_id, channel_id, message_id)


def panel_locations() -> dict:
    return all_panel_locs("panels")


def drop_panel(guild_id: int) -> None:
    drop_panel_loc("panels", guild_id)


# ---------------------------------------------------------------- お気に入り
def favorites(user_id: int) -> list:
    return _data["favorites"].setdefault(str(user_id), [])


def add_favorite(user_id: int, track_dict: dict) -> bool:
    """追加したら True、既に同じURLがあれば False。"""
    favs = favorites(user_id)
    if any(f.get("webpage_url") == track_dict.get("webpage_url") for f in favs):
        return False
    favs.append(track_dict)
    save_data()
    return True


def remove_favorite(user_id: int, index: int) -> dict | None:
    favs = favorites(user_id)
    if 0 <= index < len(favs):
        removed = favs.pop(index)
        save_data()
        return removed
    return None


# ---------------------------------------------------------------- マイリスト
def mylists(user_id: int) -> dict:
    return _data["mylists"].setdefault(str(user_id), {})


def create_mylist(user_id: int, name: str) -> bool:
    lists = mylists(user_id)
    if name in lists:
        return False
    lists[name] = []
    save_data()
    return True


def delete_mylist(user_id: int, name: str) -> bool:
    lists = mylists(user_id)
    if name not in lists:
        return False
    del lists[name]
    save_data()
    return True


def add_to_mylist(user_id: int, name: str, track_dict: dict) -> bool:
    lists = mylists(user_id)
    if name not in lists:
        return False
    lists[name].append(track_dict)
    save_data()
    return True


def import_to_mylist(user_id: int, name: str, track_dicts: list) -> int:
    """プレイリスト一括取込。リストが無ければ作り、URL重複を除いて追加する。

    戻り値: 実際に追加できた曲数。
    """
    lists = mylists(user_id)
    lst = lists.setdefault(name, [])
    seen = {(t.get("webpage_url") or "") for t in lst}
    added = 0
    for td in track_dicts:
        url = td.get("webpage_url") or ""
        if url and url in seen:
            continue
        if url:
            seen.add(url)
        lst.append(td)
        added += 1
    save_data()
    return added


def remove_from_mylist(user_id: int, name: str, index: int) -> dict | None:
    lists = mylists(user_id)
    tracks = lists.get(name)
    if tracks is None or not (0 <= index < len(tracks)):
        return None
    removed = tracks.pop(index)
    save_data()
    return removed


# ---------------------------------------------------------------- 再生履歴
def push_history(guild_id: int, track_dict: dict) -> None:
    hist = _data["history"].setdefault(str(guild_id), [])
    hist.insert(0, track_dict)
    del hist[HISTORY_LIMIT:]
    save_data()


def history(guild_id: int, limit: int = 10) -> list:
    return list(_data["history"].get(str(guild_id), []))[:limit]


# ---------------------------------------------------------------- 再生統計（全期間）
def _empty_stats() -> dict:
    return {"total_plays": 0, "total_seconds": 0, "tracks": {}, "users": {}}


def record_play(guild_id: int, track) -> None:
    """曲の再生開始を統計に記録する（全期間・サーバーごと）。"""
    st = _data["stats"].setdefault(str(guild_id), _empty_stats())
    st["total_plays"] = int(st.get("total_plays", 0)) + 1
    dur = int(getattr(track, "duration", None) or 0)
    st["total_seconds"] = int(st.get("total_seconds", 0)) + dur
    tracks = st.setdefault("tracks", {})
    key = getattr(track, "webpage_url", "") or getattr(track, "title", "")
    rec = tracks.setdefault(key, {"title": getattr(track, "title", ""), "count": 0,
                                  "duration": dur,
                                  "thumbnail": getattr(track, "thumbnail", None),
                                  "origin_url": getattr(track, "origin_url", ""),
                                  "source": getattr(track, "source", "youtube"),
                                  "uploader": "", "last_played": 0})
    rec["count"] = int(rec.get("count", 0)) + 1
    if getattr(track, "title", ""):
        rec["title"] = track.title
    if dur:
        rec["duration"] = dur
    if getattr(track, "thumbnail", None):
        rec["thumbnail"] = track.thumbnail
    if getattr(track, "origin_url", ""):
        rec["origin_url"] = track.origin_url
    if getattr(track, "uploader", ""):
        rec["uploader"] = track.uploader
    rec["last_played"] = int(time.time())
    users = st.setdefault("users", {})
    name = getattr(track, "requester", "") or ""
    if name:
        users[name] = int(users.get(name, 0)) + 1
    save_data()


def get_stats(guild_id: int) -> dict:
    st = _data["stats"].get(str(guild_id))
    return st if isinstance(st, dict) else _empty_stats()


def top_tracks(guild_id: int, limit: int = 25) -> list:
    """[(URLキー, 記録dict), ...] を再生回数の多い順に返す。"""
    tracks = get_stats(guild_id).get("tracks", {})
    items = sorted(tracks.items(),
                   key=lambda kv: (-int(kv[1].get("count", 0)),
                                   -int(kv[1].get("last_played", 0))))
    return items[:limit]


def top_users(guild_id: int, limit: int = 5) -> list:
    """[(表示名, リクエスト曲数), ...] を曲数の多い順に返す。"""
    users = get_stats(guild_id).get("users", {})
    return sorted(users.items(), key=lambda kv: -int(kv[1]))[:limit]


# ------------------------------------------------------------ 退出時の自動削除
PURGE_DELAY_SECONDS = 24 * 3600  # 退出から24時間後にサーバーデータを自動削除
GUILD_DATA_KEYS = ("guilds", "panels", "sub_panels", "lyrics_panels",
                   "stats_panels", "help_panels", "history", "sessions",
                   "stats", "endless", "endless_panels")


def mark_guild_left(guild_id: int) -> None:
    """サーバー退出を記録する。24時間後に purge_due_guilds がデータを消す。"""
    _data["pending_purge"][str(guild_id)] = time.time()
    save_data()


def cancel_guild_left(guild_id: int) -> None:
    """再参加したら削除予定を取り消す。"""
    if _data["pending_purge"].pop(str(guild_id), None) is not None:
        save_data()


def purge_guild_data(guild_id: int) -> None:
    """そのサーバーのデータだけを消す。

    ユーザー単位のデータ（お気に入り・マイリスト）とブラックリストは
    サーバーをまたぐ／再参加後も効かせる必要があるため残す。
    """
    key = str(guild_id)
    for kind in GUILD_DATA_KEYS:
        if isinstance(_data.get(kind), dict):
            _data[kind].pop(key, None)
    _data["pending_purge"].pop(key, None)


def purge_due_guilds(now: float | None = None) -> list:
    """退出から24時間を超えたサーバーのデータを削除し、そのID一覧を返す。"""
    now = time.time() if now is None else now
    due = [gid for gid, ts in list(_data["pending_purge"].items())
           if isinstance(ts, (int, float))
           and now - ts >= PURGE_DELAY_SECONDS]
    for gid in due:
        purge_guild_data(int(gid))
    if due:
        save_data()
    return due


# ------------------------------------------------------------ 再生クールダウン
def set_play_cooldown(guild_id: int, seconds: float) -> None:
    """同時再生の強制終了後、そのサーバーを seconds 秒使えなくする。"""
    _data["play_cooldowns"][str(guild_id)] = time.time() + seconds
    save_data()


def play_cooldown_remaining(guild_id: int, now: float | None = None) -> float:
    """クールダウンの残り秒数（無ければ 0）。切れていたら掃除する。"""
    now = time.time() if now is None else now
    until = _data["play_cooldowns"].get(str(guild_id))
    if not isinstance(until, (int, float)):
        return 0.0
    remain = until - now
    if remain <= 0:
        _data["play_cooldowns"].pop(str(guild_id), None)
        save_data()
        return 0.0
    return remain


def all_play_cooldowns(now: float | None = None) -> dict:
    """クールダウン中の {guild_id(str): 残り秒数}。切れた分は掃除する。"""
    now = time.time() if now is None else now
    result = {}
    changed = False
    for gid, until in list(_data["play_cooldowns"].items()):
        if isinstance(until, (int, float)) and until - now > 0:
            result[gid] = until - now
        else:
            _data["play_cooldowns"].pop(gid, None)
            changed = True
    if changed:
        save_data()
    return result


# ------------------------------------------------------------ キュー状況embed
def set_queue_status_message(channel_id: int, message_id: int) -> None:
    """自動更新の対象にする /キュー状況 embedを記録する（最後に投稿した1件）。"""
    _data["queue_status_message"] = {"channel_id": int(channel_id),
                                     "message_id": int(message_id)}
    save_data()


def get_queue_status_message() -> dict | None:
    """記録済みの /キュー状況 embedの場所。無ければ None。"""
    loc = _data.get("queue_status_message")
    if (isinstance(loc, dict) and loc.get("channel_id")
            and loc.get("message_id")):
        return loc
    return None


def clear_queue_status_message() -> None:
    """ /キュー状況 embedの記録を消す（メッセージが消えた時など）。"""
    if _data.get("queue_status_message"):
        _data["queue_status_message"] = {}
        save_data()


# ------------------------------------------------------------ エンドレス再生
def set_endless(guild_id: int, tracks: list) -> None:
    """エンドレス再生のプール（曲dictのリスト）を保存する（再起動後も継続）。"""
    _data["endless"][str(guild_id)] = {"tracks": tracks}
    save_data()


def get_endless(guild_id: int) -> dict | None:
    data = _data["endless"].get(str(guild_id))
    return data if isinstance(data, dict) else None


def clear_endless(guild_id: int) -> None:
    if _data["endless"].pop(str(guild_id), None) is not None:
        save_data()


def all_endless() -> dict:
    return dict(_data["endless"])
