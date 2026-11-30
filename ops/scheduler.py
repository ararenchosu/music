"""ジョブ・スケジューラ（リマインダー、定期投稿、期限切れ処理などを共通で扱う）。

- 期限付きのジョブを1つのヒープで管理し、動かすタスクは1本だけ。予定の数に関係なく負荷は一定。
- ジョブは DB に保存されるので、再起動しても失われない。起動時に待機中のものを読み直す。
- kind（種類）ごとにハンドラを登録する。ハンドラがない kind は実行せず、DB に残す。
- interval_s > 0 のジョブは、実行後に次の期限へ自動で繰り返す（期限が大きく過ぎていても一度だけ実行）。
"""
from __future__ import annotations

import asyncio
import heapq
import json
import logging
import math
import time
from typing import Any, Awaitable, Callable

from store import JOB_DONE, JOB_PENDING, Store

log = logging.getLogger("ops.scheduler")

MAX_SLEEP_SECONDS = 3600  # 長すぎる待機を避けるため、起きたら期限を計算し直す

JobHandler = Callable[[dict[str, Any]], Awaitable[None]]


class JobScheduler:
    def __init__(self, store: Store) -> None:
        self._store = store
        self._handlers: dict[str, JobHandler] = {}
        self._heap: list[tuple[float, int]] = []  # (due_at, job_id)
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    def register(self, kind: str, handler: JobHandler) -> None:
        self._handlers[kind] = handler

    def start(self) -> None:
        pending = self._store.pending_jobs()
        for row in pending:
            if row["kind"] in self._handlers:
                heapq.heappush(self._heap, (float(row["due_at"]), int(row["id"])))
        self._task = asyncio.create_task(self._run(), name="ops-job-scheduler")
        log.info("待機中のジョブ: %d 件", len(self._heap))

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def add(self, kind: str, guild_id: int, due_at: float, payload: dict[str, Any],
            interval_s: int = 0) -> int:
        job_id = self._store.add_job(kind, guild_id, due_at, payload, interval_s)
        heapq.heappush(self._heap, (due_at, job_id))
        self._wake.set()
        return job_id

    def cancel(self, job_id: int, guild_id: int | None = None) -> bool:
        return self._store.cancel_job(job_id, guild_id)

    async def _run(self) -> None:
        while True:
            if not self._heap:
                self._wake.clear()
                await self._wake.wait()
                continue

            due_at, job_id = self._heap[0]
            delay = due_at - time.time()
            if delay > 0:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=min(delay, MAX_SLEEP_SECONDS))
                except asyncio.TimeoutError:
                    pass
                continue

            heapq.heappop(self._heap)
            try:
                await self._execute(job_id)
            except Exception:
                log.exception("ジョブの実行中にエラー (id=%s)", job_id)

    async def _execute(self, job_id: int) -> None:
        row = self._store.get_job(job_id)
        if row is None or row["status"] != JOB_PENDING:
            return  # 取消済みなど

        handler = self._handlers.get(row["kind"])
        if handler is None:
            log.warning("未登録のジョブ種類のため保留 (kind=%s id=%s)", row["kind"], job_id)
            return

        interval = int(row["interval_s"])
        if interval > 0:
            # 大きく遅れた場合も、期限を未来側へ揃えて一度だけ実行する
            now = time.time()
            due = float(row["due_at"])
            steps = max(1, math.ceil((now - due) / interval) if now > due else 1)
            next_due = due + steps * interval
            self._store.set_job_due(job_id, next_due)
            heapq.heappush(self._heap, (next_due, job_id))
        else:
            # 先に完了にする。送信に失敗しても二重実行はしない。
            self._store.set_job_status(job_id, JOB_DONE)

        payload = json.loads(row["payload"])
        ctx = {"id": job_id, "kind": row["kind"], "guild_id": int(row["guild_id"]), **payload}
        await handler(ctx)

    @property
    def queued(self) -> int:
        return len(self._heap)

