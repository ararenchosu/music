"""リマインダー用スケジューラ。

- 期限付きの予定を1つのヒープで管理し、動かすタスクは1本だけ（大量の予定でも負荷が増えない）。
- 新しい予定が入ったら Event で起こして、次の期限を計算し直す。
- 起動時は DB の待機中の予定を読み込むので、再起動しても予定は失われない。
"""
from __future__ import annotations

import asyncio
import heapq
import logging
import time
from typing import TYPE_CHECKING

import discord

from store import STATUS_PENDING, STATUS_SENT, Store

if TYPE_CHECKING:
    from core import OpsBot

log = logging.getLogger(__name__)

MAX_SLEEP_SECONDS = 3600  # 長すぎる待機を避けるための上限（起きたら再計算する）


class ReminderScheduler:
    def __init__(self, bot: OpsBot, store: Store) -> None:
        self._bot = bot
        self._store = store
        self._heap: list[tuple[float, int]] = []  # (due_at, reminder_id)
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        for row in self._store.pending_reminders():
            heapq.heappush(self._heap, (float(row["due_at"]), int(row["id"])))
        self._task = asyncio.create_task(self._run(), name="ops-reminder-scheduler")
        log.info("リマインダー読込: %d 件", len(self._heap))

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def schedule(self, reminder_id: int, due_at: float) -> None:
        heapq.heappush(self._heap, (due_at, reminder_id))
        self._wake.set()

    async def _run(self) -> None:
        while True:
            if not self._heap:
                self._wake.clear()
                await self._wake.wait()
                continue

            due_at, _ = self._heap[0]
            delay = due_at - time.time()
            if delay > 0:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=min(delay, MAX_SLEEP_SECONDS))
                except asyncio.TimeoutError:
                    pass
                continue

            _, reminder_id = heapq.heappop(self._heap)
            try:
                await self._fire(reminder_id)
            except Exception:
                log.exception("リマインダー送信中にエラー (id=%s)", reminder_id)

    async def _fire(self, reminder_id: int) -> None:
        row = self._store.get_reminder(reminder_id)
        if row is None or row["status"] != STATUS_PENDING:
            return  # 取消済みなど。ヒープに残っていても何もしない

        # 先に状態を更新してから送る。送信に失敗しても二重送信はしない方針。
        self._store.set_reminder_status(reminder_id, STATUS_SENT)

        channel = self._bot.get_channel(row["channel_id"])
        if channel is None:
            try:
                channel = await self._bot.fetch_channel(row["channel_id"])
            except discord.HTTPException:
                log.warning("リマインダーの送信先が見つかりません (id=%s)", reminder_id)
                return
        if not isinstance(channel, discord.abc.Messageable):
            return

        try:
            await channel.send(
                f"⏰ <@{row['user_id']}> リマインダー: {row['message']}",
                allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
            )
        except discord.HTTPException:
            log.warning("リマインダーの送信に失敗 (id=%s)", reminder_id, exc_info=True)
