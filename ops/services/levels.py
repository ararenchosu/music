"""レベル計算。"""
from __future__ import annotations

import math


def level_of(xp: int) -> int:
    """XP からレベルを求める。レベル n に必要な XP は 100 * n^2。"""
    return int(math.floor(math.sqrt(max(xp, 0) / 100)))


def xp_for_level(level: int) -> int:
    return 100 * level * level
