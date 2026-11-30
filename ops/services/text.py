"""本文のチェック（連投・同一文の連投・NGワード）。Discord には依存しない。"""
from __future__ import annotations

import re
from collections import deque


class SpamDetector:
    """一定時間内の投稿数、または同じ内容の繰り返しを検出する。
    ユーザーごとに直近の時刻だけ持つので、メモリ使用量は小さい。"""

    def __init__(self, count: int, seconds: float, repeat_count: int = 3) -> None:
        self.count = count
        self.seconds = seconds
        self.repeat_count = repeat_count
        self._times: dict[tuple[int, int], deque[float]] = {}
        self._texts: dict[tuple[int, int], deque[tuple[float, str]]] = {}

    def check(self, guild_id: int, user_id: int, content: str, now: float) -> str | None:
        key = (guild_id, user_id)
        times = self._times.setdefault(key, deque())
        times.append(now)
        while times and now - times[0] > self.seconds:
            times.popleft()

        texts = self._texts.setdefault(key, deque(maxlen=10))
        texts.append((now, content))
        recent_same = sum(1 for t, c in texts if now - t <= self.seconds * 3 and c == content)

        if len(times) >= self.count:
            times.clear()
            return "連投"
        if content and recent_same >= self.repeat_count:
            texts.clear()
            return "同じ内容の繰り返し"
        return None

    def forget(self, guild_id: int, user_id: int) -> None:
        self._times.pop((guild_id, user_id), None)
        self._texts.pop((guild_id, user_id), None)


class NGFilter:
    def __init__(self, words: list[str], regex: bool = False) -> None:
        self._patterns: list[re.Pattern[str]] = []
        for word in words:
            if not word.strip():
                continue
            if regex:
                try:
                    self._patterns.append(re.compile(word, re.IGNORECASE))
                    continue
                except re.error:
                    pass  # 正規表現として不正なら文字列として扱う
            self._patterns.append(re.compile(re.escape(word), re.IGNORECASE))

    def find(self, text: str) -> str | None:
        for pattern in self._patterns:
            if pattern.search(text):
                return pattern.pattern
        return None
