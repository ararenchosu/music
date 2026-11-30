"""データ保存（SQLite・標準ライブラリのみ）。

- サーバー設定はメモリにキャッシュし、変更時だけ書き込む（DBアクセスを最小化）。
- 統計の集計はメモリで積み上げ、定期的に add_counts() でまとめて書く（書き込み回数を抑える）。
- すべて単一のイベントループ上から呼ぶ前提。
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

from config import default_config

SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_config (
    guild_id INTEGER PRIMARY KEY,
    data     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT    NOT NULL,
    guild_id    INTEGER NOT NULL DEFAULT 0,
    due_at      REAL    NOT NULL,
    interval_s  INTEGER NOT NULL DEFAULT 0,   -- 0 なら一回きり
    payload     TEXT    NOT NULL DEFAULT '{}',
    status      INTEGER NOT NULL DEFAULT 0    -- 0: 待機 / 1: 完了 / 2: 取消
);
CREATE INDEX IF NOT EXISTS idx_jobs_pending ON jobs (status, due_at);

CREATE TABLE IF NOT EXISTS mod_actions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    action       TEXT    NOT NULL,            -- warn / timeout / kick / ban / spam / ng
    reason       TEXT    NOT NULL DEFAULT '',
    created_at   REAL    NOT NULL,
    active       INTEGER NOT NULL DEFAULT 1   -- 警告の取消し用
);
CREATE INDEX IF NOT EXISTS idx_mod_user ON mod_actions (guild_id, user_id, created_at);

CREATE TABLE IF NOT EXISTS tickets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    thread_id   INTEGER NOT NULL UNIQUE,
    opener_id   INTEGER NOT NULL,
    category    TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    assignee_id INTEGER NOT NULL DEFAULT 0,
    status      TEXT    NOT NULL DEFAULT 'open',   -- open / working / closed
    created_at  REAL    NOT NULL,
    notified    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    channel_id  INTEGER NOT NULL,
    message_id  INTEGER NOT NULL DEFAULT 0,
    title       TEXT    NOT NULL,
    description TEXT    NOT NULL DEFAULT '',
    starts_at   REAL    NOT NULL,
    creator_id  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS event_rsvp (
    event_id INTEGER NOT NULL,
    user_id  INTEGER NOT NULL,
    PRIMARY KEY (event_id, user_id)
);

CREATE TABLE IF NOT EXISTS sched_polls (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL DEFAULT 0,
    title      TEXT    NOT NULL,
    closes_at  REAL    NOT NULL,
    creator_id INTEGER NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS sched_candidates (
    poll_id INTEGER NOT NULL,
    idx     INTEGER NOT NULL,
    label   TEXT    NOT NULL,
    PRIMARY KEY (poll_id, idx)
);
CREATE TABLE IF NOT EXISTS sched_votes (
    poll_id INTEGER NOT NULL,
    idx     INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (poll_id, idx, user_id)
);

CREATE TABLE IF NOT EXISTS polls (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL DEFAULT 0,
    question   TEXT    NOT NULL,
    options    TEXT    NOT NULL,            -- JSON の配列
    multi      INTEGER NOT NULL DEFAULT 0,
    anonymous  INTEGER NOT NULL DEFAULT 1,
    closes_at  REAL,
    creator_id INTEGER NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS poll_votes (
    poll_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    choices TEXT    NOT NULL,              -- JSON の配列（選択肢の番号）
    PRIMARY KEY (poll_id, user_id)
);

-- フィードは URL 単位で1つだけ持つ（複数サーバーが同じURLを使っても取得は1回）
CREATE TABLE IF NOT EXISTS feeds (
    url           TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    etag          TEXT NOT NULL DEFAULT '',
    last_modified TEXT NOT NULL DEFAULT '',
    next_check    REAL NOT NULL DEFAULT 0,
    seen          TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS feed_subs (
    guild_id   INTEGER NOT NULL,
    url        TEXT    NOT NULL,
    channel_id INTEGER NOT NULL,
    label      TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (guild_id, url)
);

CREATE TABLE IF NOT EXISTS msg_counts (
    guild_id INTEGER NOT NULL,
    day      TEXT    NOT NULL,             -- JST の YYYY-MM-DD
    user_id  INTEGER NOT NULL,
    count    INTEGER NOT NULL,
    PRIMARY KEY (guild_id, day, user_id)
);
CREATE TABLE IF NOT EXISTS hour_counts (
    guild_id INTEGER NOT NULL,
    day      TEXT    NOT NULL,
    hour     INTEGER NOT NULL,
    count    INTEGER NOT NULL,
    PRIMARY KEY (guild_id, day, hour)
);
CREATE TABLE IF NOT EXISTS voice_time (
    guild_id INTEGER NOT NULL,
    day      TEXT    NOT NULL,
    user_id  INTEGER NOT NULL,
    seconds  INTEGER NOT NULL,
    PRIMARY KEY (guild_id, day, user_id)
);

CREATE TABLE IF NOT EXISTS levels (
    guild_id INTEGER NOT NULL,
    user_id  INTEGER NOT NULL,
    xp       INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS webhooks (
    token      TEXT PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    name       TEXT NOT NULL
);
"""

JOB_PENDING = 0
JOB_DONE = 1
JOB_CANCELLED = 2


def _merge(default: dict, stored: dict) -> dict:
    """default を土台に stored を再帰的に上書きする（新しい既定値が自動で補完される）。"""
    result = json.loads(json.dumps(default))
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
        self._merged: dict[int, dict] = {}

    def close(self) -> None:
        self._db.close()

    # ---------- 共通 ----------

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return self._db.execute(sql, args).fetchall()

    def _write(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._db:
            return self._db.execute(sql, args)

    # ---------- サーバー設定 ----------

    def get_config(self, guild_id: int) -> dict:
        """設定のコピーを返す。変更したら set_config で保存する。"""
        stored = self._cache.get(guild_id)
        if stored is None:
            row = self._one("SELECT data FROM guild_config WHERE guild_id = ?", (guild_id,))
            stored = json.loads(row["data"]) if row else {}
            self._cache[guild_id] = stored
        return _merge(default_config(), stored)

    def peek_config(self, guild_id: int) -> dict:
        """読み取り専用の高速経路（メッセージ受信など頻繁な処理向け）。
        返される dict は共有されているので、絶対に変更しないこと。変更は get_config を使う。"""
        merged = self._merged.get(guild_id)
        if merged is None:
            merged = self.get_config(guild_id)
            self._merged[guild_id] = merged
        return merged

    def set_config(self, guild_id: int, config: dict) -> None:
        data = json.dumps(config, ensure_ascii=False)
        self._write(
            "INSERT INTO guild_config (guild_id, data) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET data = excluded.data",
            (guild_id, data),
        )
        self._cache[guild_id] = json.loads(data)
        self._merged.pop(guild_id, None)

    def all_guild_ids_with_config(self) -> list[int]:
        return [int(r["guild_id"]) for r in self._all("SELECT guild_id FROM guild_config")]

    # ---------- ジョブ（リマインダー・定期投稿・期限切れなど） ----------

    def add_job(self, kind: str, guild_id: int, due_at: float, payload: dict, interval_s: int = 0) -> int:
        cur = self._write(
            "INSERT INTO jobs (kind, guild_id, due_at, interval_s, payload) VALUES (?, ?, ?, ?, ?)",
            (kind, guild_id, due_at, interval_s, json.dumps(payload, ensure_ascii=False)),
        )
        return int(cur.lastrowid)

    def get_job(self, job_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM jobs WHERE id = ?", (job_id,))

    def pending_jobs(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM jobs WHERE status = ? ORDER BY due_at", (JOB_PENDING,))

    def set_job_due(self, job_id: int, due_at: float) -> None:
        self._write("UPDATE jobs SET due_at = ? WHERE id = ?", (due_at, job_id))

    def set_job_status(self, job_id: int, status: int) -> None:
        self._write("UPDATE jobs SET status = ? WHERE id = ?", (status, job_id))

    def cancel_job(self, job_id: int, guild_id: int | None = None) -> bool:
        if guild_id is None:
            cur = self._write(
                "UPDATE jobs SET status = ? WHERE id = ? AND status = ?",
                (JOB_CANCELLED, job_id, JOB_PENDING),
            )
        else:
            cur = self._write(
                "UPDATE jobs SET status = ? WHERE id = ? AND guild_id = ? AND status = ?",
                (JOB_CANCELLED, job_id, guild_id, JOB_PENDING),
            )
        return cur.rowcount == 1

    def user_reminders(self, guild_id: int, user_id: int) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM jobs WHERE kind = 'reminder' AND guild_id = ? AND status = ? "
            "AND json_extract(payload, '$.user_id') = ? ORDER BY due_at LIMIT 20",
            (guild_id, JOB_PENDING, user_id),
        )

    def guild_jobs(self, guild_id: int, kind: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM jobs WHERE kind = ? AND guild_id = ? AND status = ? ORDER BY due_at",
            (kind, guild_id, JOB_PENDING),
        )

    def purge_finished_jobs(self, older_than_days: int = 7) -> int:
        cutoff = time.time() - older_than_days * 86400
        cur = self._write(
            "DELETE FROM jobs WHERE status != ? AND due_at < ?", (JOB_PENDING, cutoff)
        )
        return cur.rowcount

    # ---------- モデレーション ----------

    def add_mod_action(self, guild_id: int, user_id: int, moderator_id: int,
                       action: str, reason: str = "") -> int:
        cur = self._write(
            "INSERT INTO mod_actions (guild_id, user_id, moderator_id, action, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (guild_id, user_id, moderator_id, action, reason, time.time()),
        )
        return int(cur.lastrowid)

    def active_warning_count(self, guild_id: int, user_id: int) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM mod_actions WHERE guild_id = ? AND user_id = ? "
            "AND action = 'warn' AND active = 1",
            (guild_id, user_id),
        )
        return int(row["n"]) if row else 0

    def user_history(self, guild_id: int, user_id: int, limit: int = 20) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM mod_actions WHERE guild_id = ? AND user_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (guild_id, user_id, limit),
        )

    def revoke_warning(self, guild_id: int, action_id: int) -> bool:
        cur = self._write(
            "UPDATE mod_actions SET active = 0 WHERE id = ? AND guild_id = ? "
            "AND action = 'warn' AND active = 1",
            (action_id, guild_id),
        )
        return cur.rowcount == 1

    # ---------- チケット ----------

    def create_ticket(self, guild_id: int, thread_id: int, opener_id: int,
                      category: str, title: str) -> int:
        cur = self._write(
            "INSERT INTO tickets (guild_id, thread_id, opener_id, category, title, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (guild_id, thread_id, opener_id, category, title, time.time()),
        )
        return int(cur.lastrowid)

    def get_ticket_by_thread(self, thread_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM tickets WHERE thread_id = ?", (thread_id,))

    def update_ticket(self, thread_id: int, **fields: Any) -> None:
        allowed = {"assignee_id", "status", "notified"}
        sets = ", ".join(f"{k} = ?" for k in fields if k in allowed)
        if not sets:
            return
        values = [v for k, v in fields.items() if k in allowed]
        self._write(f"UPDATE tickets SET {sets} WHERE thread_id = ?", (*values, thread_id))

    def open_tickets(self, guild_id: int) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM tickets WHERE guild_id = ? AND status != 'closed' ORDER BY id",
            (guild_id,),
        )

    # ---------- イベント・日程調整 ----------

    def create_event(self, guild_id: int, channel_id: int, title: str, description: str,
                     starts_at: float, creator_id: int) -> int:
        cur = self._write(
            "INSERT INTO events (guild_id, channel_id, title, description, starts_at, creator_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, title, description, starts_at, creator_id),
        )
        return int(cur.lastrowid)

    def set_event_message(self, event_id: int, message_id: int) -> None:
        self._write("UPDATE events SET message_id = ? WHERE id = ?", (message_id, event_id))

    def get_event(self, event_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM events WHERE id = ?", (event_id,))

    def toggle_rsvp(self, event_id: int, user_id: int) -> bool:
        """参加を切り替える。参加になったら True。"""
        row = self._one("SELECT 1 FROM event_rsvp WHERE event_id = ? AND user_id = ?", (event_id, user_id))
        if row:
            self._write("DELETE FROM event_rsvp WHERE event_id = ? AND user_id = ?", (event_id, user_id))
            return False
        self._write("INSERT INTO event_rsvp (event_id, user_id) VALUES (?, ?)", (event_id, user_id))
        return True

    def rsvp_count(self, event_id: int) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM event_rsvp WHERE event_id = ?", (event_id,))
        return int(row["n"]) if row else 0

    def rsvp_users(self, event_id: int) -> list[int]:
        return [int(r["user_id"]) for r in self._all(
            "SELECT user_id FROM event_rsvp WHERE event_id = ?", (event_id,))]

    def create_sched_poll(self, guild_id: int, channel_id: int, title: str,
                          labels: list[str], closes_at: float, creator_id: int) -> int:
        with self._db:
            cur = self._db.execute(
                "INSERT INTO sched_polls (guild_id, channel_id, title, closes_at, creator_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (guild_id, channel_id, title, closes_at, creator_id),
            )
            poll_id = int(cur.lastrowid)
            self._db.executemany(
                "INSERT INTO sched_candidates (poll_id, idx, label) VALUES (?, ?, ?)",
                [(poll_id, i, label) for i, label in enumerate(labels)],
            )
        return poll_id

    def get_sched_poll(self, poll_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM sched_polls WHERE id = ?", (poll_id,))

    def sched_candidates(self, poll_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM sched_candidates WHERE poll_id = ? ORDER BY idx", (poll_id,))

    def set_sched_poll_message(self, poll_id: int, message_id: int) -> None:
        self._write("UPDATE sched_polls SET message_id = ? WHERE id = ?", (message_id, poll_id))

    def toggle_sched_vote(self, poll_id: int, idx: int, user_id: int) -> bool:
        row = self._one(
            "SELECT 1 FROM sched_votes WHERE poll_id = ? AND idx = ? AND user_id = ?",
            (poll_id, idx, user_id),
        )
        if row:
            self._write("DELETE FROM sched_votes WHERE poll_id = ? AND idx = ? AND user_id = ?",
                        (poll_id, idx, user_id))
            return False
        self._write("INSERT INTO sched_votes (poll_id, idx, user_id) VALUES (?, ?, ?)",
                    (poll_id, idx, user_id))
        return True

    def sched_vote_counts(self, poll_id: int) -> dict[int, int]:
        rows = self._all(
            "SELECT idx, COUNT(*) AS n FROM sched_votes WHERE poll_id = ? GROUP BY idx", (poll_id,))
        return {int(r["idx"]): int(r["n"]) for r in rows}

    def close_sched_poll(self, poll_id: int) -> None:
        self._write("UPDATE sched_polls SET status = 'closed' WHERE id = ?", (poll_id,))

    # ---------- 投票 ----------

    def create_poll(self, guild_id: int, channel_id: int, question: str, options: list[str],
                    multi: bool, anonymous: bool, closes_at: float | None, creator_id: int) -> int:
        cur = self._write(
            "INSERT INTO polls (guild_id, channel_id, question, options, multi, anonymous, closes_at, creator_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, question, json.dumps(options, ensure_ascii=False),
             int(multi), int(anonymous), closes_at, creator_id),
        )
        return int(cur.lastrowid)

    def get_poll(self, poll_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM polls WHERE id = ?", (poll_id,))

    def set_poll_message(self, poll_id: int, message_id: int) -> None:
        self._write("UPDATE polls SET message_id = ? WHERE id = ?", (message_id, poll_id))

    def set_poll_vote(self, poll_id: int, user_id: int, choices: list[int]) -> None:
        self._write(
            "INSERT INTO poll_votes (poll_id, user_id, choices) VALUES (?, ?, ?) "
            "ON CONFLICT(poll_id, user_id) DO UPDATE SET choices = excluded.choices",
            (poll_id, user_id, json.dumps(choices)),
        )

    def poll_votes(self, poll_id: int) -> dict[int, list[int]]:
        return {int(r["user_id"]): json.loads(r["choices"]) for r in self._all(
            "SELECT user_id, choices FROM poll_votes WHERE poll_id = ?", (poll_id,))}

    def close_poll(self, poll_id: int) -> None:
        self._write("UPDATE polls SET status = 'closed' WHERE id = ?", (poll_id,))

    # ---------- フィード ----------

    def ensure_feed(self, url: str, kind: str) -> None:
        self._write("INSERT OR IGNORE INTO feeds (url, kind) VALUES (?, ?)", (url, kind))

    def get_feed(self, url: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM feeds WHERE url = ?", (url,))

    def due_feeds(self, now: float, limit: int = 20) -> list[sqlite3.Row]:
        return self._all(
            "SELECT f.* FROM feeds f WHERE f.next_check <= ? AND EXISTS "
            "(SELECT 1 FROM feed_subs s WHERE s.url = f.url) ORDER BY f.next_check LIMIT ?",
            (now, limit),
        )

    def update_feed(self, url: str, *, etag: str, last_modified: str,
                    next_check: float, seen: list[str]) -> None:
        self._write(
            "UPDATE feeds SET etag = ?, last_modified = ?, next_check = ?, seen = ? WHERE url = ?",
            (etag, last_modified, next_check, json.dumps(seen[-200:]), url),
        )

    def feed_seen(self, row: sqlite3.Row) -> list[str]:
        return list(json.loads(row["seen"]))

    def add_feed_sub(self, guild_id: int, url: str, channel_id: int, label: str) -> None:
        self._write(
            "INSERT INTO feed_subs (guild_id, url, channel_id, label) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(guild_id, url) DO UPDATE SET channel_id = excluded.channel_id, label = excluded.label",
            (guild_id, url, channel_id, label),
        )

    def remove_feed_sub(self, guild_id: int, url: str) -> bool:
        cur = self._write("DELETE FROM feed_subs WHERE guild_id = ? AND url = ?", (guild_id, url))
        return cur.rowcount == 1

    def feed_subs_for_url(self, url: str) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM feed_subs WHERE url = ?", (url,))

    def guild_feed_subs(self, guild_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM feed_subs WHERE guild_id = ? ORDER BY label", (guild_id,))

    # ---------- 統計 ----------

    def add_counts(self, msgs: Iterable[tuple[int, str, int, int]],
                   hours: Iterable[tuple[int, str, int, int]],
                   voice: Iterable[tuple[int, str, int, int]]) -> None:
        """メモリで集計した値をまとめて加算する。"""
        with self._db:
            self._db.executemany(
                "INSERT INTO msg_counts (guild_id, day, user_id, count) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(guild_id, day, user_id) DO UPDATE SET count = count + excluded.count",
                list(msgs),
            )
            self._db.executemany(
                "INSERT INTO hour_counts (guild_id, day, hour, count) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(guild_id, day, hour) DO UPDATE SET count = count + excluded.count",
                list(hours),
            )
            self._db.executemany(
                "INSERT INTO voice_time (guild_id, day, user_id, seconds) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(guild_id, day, user_id) DO UPDATE SET seconds = seconds + excluded.seconds",
                list(voice),
            )

    def messages_since(self, guild_id: int, day_from: str) -> int:
        row = self._one(
            "SELECT COALESCE(SUM(count), 0) AS n FROM msg_counts WHERE guild_id = ? AND day >= ?",
            (guild_id, day_from))
        return int(row["n"]) if row else 0

    def top_message_users(self, guild_id: int, day_from: str, limit: int = 5) -> list[tuple[int, int]]:
        return [(int(r["user_id"]), int(r["n"])) for r in self._all(
            "SELECT user_id, SUM(count) AS n FROM msg_counts WHERE guild_id = ? AND day >= ? "
            "GROUP BY user_id ORDER BY n DESC LIMIT ?", (guild_id, day_from, limit))]

    def top_voice_users(self, guild_id: int, day_from: str, limit: int = 5) -> list[tuple[int, int]]:
        return [(int(r["user_id"]), int(r["n"])) for r in self._all(
            "SELECT user_id, SUM(seconds) AS n FROM voice_time WHERE guild_id = ? AND day >= ? "
            "GROUP BY user_id ORDER BY n DESC LIMIT ?", (guild_id, day_from, limit))]

    def hour_grid(self, guild_id: int, day_from: str) -> list[list[int]]:
        """行=曜日（0=月）、列=時間（0-23）。日付から曜日を計算して集計する。"""
        grid = [[0] * 24 for _ in range(7)]
        rows = self._all(
            "SELECT day, hour, count FROM hour_counts WHERE guild_id = ? AND day >= ?",
            (guild_id, day_from))
        from services.timeutil import weekday_of_day
        for r in rows:
            grid[weekday_of_day(r["day"])][int(r["hour"])] += int(r["count"])
        return grid

    # ---------- レベル ----------

    def add_xp(self, guild_id: int, user_id: int, amount: int) -> tuple[int, int]:
        """XP を加算し、(加算前のXP, 加算後のXP) を返す。"""
        row = self._one("SELECT xp FROM levels WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
        before = int(row["xp"]) if row else 0
        after = before + amount
        self._write(
            "INSERT INTO levels (guild_id, user_id, xp) VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET xp = excluded.xp",
            (guild_id, user_id, after),
        )
        return before, after

    def get_xp(self, guild_id: int, user_id: int) -> int:
        row = self._one("SELECT xp FROM levels WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
        return int(row["xp"]) if row else 0

    def level_ranking(self, guild_id: int, limit: int = 10) -> list[tuple[int, int]]:
        return [(int(r["user_id"]), int(r["xp"])) for r in self._all(
            "SELECT user_id, xp FROM levels WHERE guild_id = ? ORDER BY xp DESC LIMIT ?",
            (guild_id, limit))]

    # ---------- Webhook（外部からの投稿受付） ----------

    def add_webhook(self, token: str, guild_id: int, channel_id: int, name: str) -> None:
        self._write("INSERT INTO webhooks (token, guild_id, channel_id, name) VALUES (?, ?, ?, ?)",
                    (token, guild_id, channel_id, name))

    def get_webhook(self, token: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM webhooks WHERE token = ?", (token,))

    def guild_webhooks(self, guild_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM webhooks WHERE guild_id = ?", (guild_id,))

    def remove_webhook(self, token: str, guild_id: int) -> bool:
        cur = self._write("DELETE FROM webhooks WHERE token = ? AND guild_id = ?", (token, guild_id))
        return cur.rowcount == 1
