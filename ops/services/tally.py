"""投票の集計。"""
from __future__ import annotations


def tally_choices(option_count: int, votes: dict[int, list[int]]) -> list[int]:
    """選択肢ごとの票数（各ユーザーの選択は重複を除いて数える）。"""
    counts = [0] * option_count
    for choices in votes.values():
        for choice in set(choices):
            if 0 <= choice < option_count:
                counts[choice] += 1
    return counts


def best_indexes(counts: list[int]) -> list[int]:
    """最多票の番号（同数なら複数）。票が一つもなければ空。"""
    if not counts or max(counts) == 0:
        return []
    top = max(counts)
    return [i for i, c in enumerate(counts) if c == top]
