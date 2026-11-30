"""データ保存（SQLite・標準ライブラリのみ）。

- サーバー設定は読み込み後にメモリへキャッシュし、変更時だけ書き込む（DBアクセスを最小化）。
- 書き込みは1トランザクションずつ。単一プロセス・イベントループ上からのみ呼ぶ前提。
"""
from __future__ import annotations

import copy
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_config (
    guild_id INTEGER PRIMARY KEY,
    data     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reminders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    message    TEXT    NOT NULL,
    due_at     REAL    NOT NULL,
    status     INTEGER NOT NULL DEFAULT 0   -- 0: 待機中 / 1: 送信済み / 2: 取消
);
CREATE INDEX IF NOT EXISTS idx_reminders_pending ON reminders (status, due_at);
CREATE INDEX IF NOT EXISTS idx_reminders_user ON reminders (guild_id, user_id, status);
"""

# 新しい設定項目を追加するときは、ここにデフォルト値を足すだけで既存データに自動で補完される。
DEFAULT_GUILD_CONFIG: dict[str, Any] = {
    "welcome": {
        "enabled": False,
        "channel_id": 0,
        "message": "ようこそ、{user} さん！ {server} へ。",
    },
    "roles": {
        "role_ids": [],          # ロール取得パネルで使うロールID（最大25）
    },
}

STATUS_PENDING = 0
STATUS_SENT = 1
STATUS_CANCELLED = 2


def _merge(default: dict, stored: dict) -> dict:
    """default を土台に stored を再帰的に上書きする。"""
    result = copy.deepcopy(default)
    for key, value in stored.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)
        self._cache: dict[int, dict] = {}

    def close(self) -> None:
        self._db.close()

    # ---------- サーバー設定 ----------

    def get_config(self, guild_id: int) -> dict:
        """設定のコピーを返す（呼び出し側で変更しても、保存するまでは反映されない）。"""
        stored = self._cache.get(guild_id)
        if stored is None:
            row = self._db.execute(
                "SELECT data FROM guild_config WHERE guild_id = ?", (guild_id,)
            ).fetchone()
            stored = json.loads(row["data"]) if row else {}
            self._cache[guild_id] = stored
        return _merge(DEFAULT_GUILD_CONFIG, stored)

    def set_config(self, guild_id: int, config: dict) -> None:
        data = json.dumps(config, ensure_ascii=False)
        with self._db:
            self._db.execute(
                "INSERT INTO guild_config (guild_id, data) VALUES (?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET data = excluded.data",
                (guild_id, data),
            )
        self._cache[guild_id] = json.loads(data)

    # ---------- リマインダー ----------

    def add_reminder(
        self, guild_id: int, channel_id: int, user_id: int, message: str, due_at: float
    ) -> int:
        with self._db:
            cur = self._db.execute(
                "INSERT INTO reminders (guild_id, channel_id, user_id, message, due_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (guild_id, channel_id, user_id, message, due_at),
            )
        return int(cur.lastrowid)

    def get_reminder(self, reminder_id: int) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT * FROM reminders WHERE id = ?", (reminder_id,)
        ).fetchone()

    def pending_reminders(self) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT * FROM reminders WHERE status = ? ORDER BY due_at",
            (STATUS_PENDING,),
        ).fetchall()

    def user_pending_reminders(self, guild_id: int, user_id: int) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT * FROM reminders WHERE guild_id = ? AND user_id = ? AND status = ? "
            "ORDER BY due_at LIMIT 20",
            (guild_id, user_id, STATUS_PENDING),
        ).fetchall()

    def set_reminder_status(self, reminder_id: int, status: int) -> None:
        with self._db:
            self._db.execute(
                "UPDATE reminders SET status = ? WHERE id = ?", (status, reminder_id)
            )

    def cancel_reminder(self, reminder_id: int, user_id: int) -> bool:
        """本人の待機中リマインダーだけ取り消せる。成功なら True。"""
        with self._db:
            cur = self._db.execute(
                "UPDATE reminders SET status = ? WHERE id = ? AND user_id = ? AND status = ?",
                (STATUS_CANCELLED, reminder_id, user_id, STATUS_PENDING),
            )
        return cur.rowcount == 1

    def purge_finished_reminders(self, older_than_days: int = 7) -> int:
        """送信済み・取消済みの古い行を削除して DB を肥大化させない。"""
        cutoff = time.time() - older_than_days * 86400
        with self._db:
            cur = self._db.execute(
                "DELETE FROM reminders WHERE status != ? AND due_at < ?",
                (STATUS_PENDING, cutoff),
            )
        return cur.rowcount
