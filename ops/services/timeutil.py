"""時間の解析と表示（日本時間 JST 基準、タイムゾーンの外部データ不要）。"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))

_UNITS = {"秒": 1, "s": 1, "分": 60, "m": 60, "時間": 3600, "h": 3600, "日": 86400, "d": 86400}
_DURATION_RE = re.compile(r"^\s*(\d+)\s*(秒|分|時間|日|s|m|h|d)?\s*$")
_DATETIME_RE = re.compile(
    r"^\s*(?:(\d{4})-)?(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})\s*$"
)
_TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")


def parse_duration(text: str, min_s: int = 10, max_s: int = 30 * 86400) -> int | None:
    """'10分' '2時間' '1d' '30'（単位省略は分）を秒数にする。範囲外・不正は None。"""
    match = _DURATION_RE.match(text)
    if not match:
        return None
    seconds = int(match.group(1)) * _UNITS[match.group(2) or "分"]
    return seconds if min_s <= seconds <= max_s else None


def parse_datetime_jst(text: str, now: float | None = None) -> float | None:
    """'2026-12-01 20:00' '12-01 20:00' を JST として解釈し、エポック秒を返す。
    年を省略し、その日付がもう過ぎていれば翌年にする。"""
    match = _DATETIME_RE.match(text)
    if not match:
        return None
    year_s, month, day, hour, minute = match.groups()
    now_dt = datetime.fromtimestamp(now or time.time(), JST)
    year = int(year_s) if year_s else now_dt.year
    try:
        dt = datetime(year, int(month), int(day), int(hour), int(minute), tzinfo=JST)
    except ValueError:
        return None
    if year_s is None and dt < now_dt:
        try:
            dt = dt.replace(year=year + 1)
        except ValueError:
            return None
    return dt.timestamp()


def parse_hhmm(text: str) -> tuple[int, int] | None:
    match = _TIME_RE.match(text)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def next_daily_at(hour: int, minute: int, now: float | None = None) -> float:
    """次に訪れる JST の hour:minute（今日すでに過ぎていれば明日）。"""
    now_dt = datetime.fromtimestamp(now or time.time(), JST)
    target = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now_dt:
        target += timedelta(days=1)
    return target.timestamp()


def next_weekly_at(weekday: int, hour: int, minute: int, now: float | None = None) -> float:
    """次の指定曜日（0=月）の JST hour:minute。"""
    now_dt = datetime.fromtimestamp(now or time.time(), JST)
    target = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    target += timedelta(days=(weekday - now_dt.weekday()) % 7)
    if target <= now_dt:
        target += timedelta(days=7)
    return target.timestamp()


def jst_day(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), JST).strftime("%Y-%m-%d")


def jst_day_hour(ts: float | None = None) -> tuple[str, int]:
    dt = datetime.fromtimestamp(ts or time.time(), JST)
    return dt.strftime("%Y-%m-%d"), dt.hour


def days_ago(days: int, ts: float | None = None) -> str:
    base = datetime.fromtimestamp(ts or time.time(), JST)
    return (base - timedelta(days=days)).strftime("%Y-%m-%d")


def weekday_of_day(day: str) -> int:
    """'YYYY-MM-DD' → 曜日（0=月）。"""
    return datetime.strptime(day, "%Y-%m-%d").weekday()


def discord_ts(ts: float, style: str = "F") -> str:
    """Discord のタイムスタンプ表記。F=日時 R=相対時間。"""
    return f"<t:{int(ts)}:{style}>"
