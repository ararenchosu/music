"""設定の既定値・機能の一覧・プリセット・コマンドと機能の対応。

新しい設定項目は DEFAULT_GUILD_CONFIG に足すだけで、既存データには既定値が自動で補完される。
"""
from __future__ import annotations

import copy
from typing import Any

# 機能の一覧（キー, 表示名, 既定で有効か）
FEATURES: dict[str, tuple[str, bool]] = {
    "welcome": ("ウェルカム・ルール・自己紹介", False),
    "roles": ("ロール管理", True),
    "moderation": ("モデレーション", False),
    "tickets": ("チケット", False),
    "reminders": ("リマインダー・定期投稿", True),
    "events": ("イベント・日程調整", True),
    "polls": ("投票", True),
    "feeds": ("通知（YouTube/RSS/GitHub）・連携", False),
    "stats": ("統計・レポート", True),
    "levels": ("レベル", True),
}

# トップレベルのコマンド名 → 機能キー（無効な機能のコマンドは実行させない）
COMMAND_FEATURES: dict[str, str] = {
    "ルール": "welcome",
    "ロール": "roles",
    "ロール一括": "roles",
    "期間ロール": "roles",
    "警告": "moderation",
    "履歴": "moderation",
    "モデ": "moderation",
    "チケット": "tickets",
    "リマインド": "reminders",
    "リマインド一覧": "reminders",
    "リマインド取消": "reminders",
    "定期投稿": "reminders",
    "イベント": "events",
    "日程調整": "events",
    "投票": "polls",
    "通知": "feeds",
    "連携": "feeds",
    "統計": "stats",
    "レベル": "levels",
    "レベル報酬": "levels",
    "レベルランキング": "levels",
}

DEFAULT_GUILD_CONFIG: dict[str, Any] = {
    "language": "ja",
    "features": {key: enabled for key, (_, enabled) in FEATURES.items()},
    "log_channel_id": 0,
    "welcome": {
        "channel_id": 0,
        "message": "ようこそ、{user} さん！ {server} へ。",
        "verify_role_id": 0,        # ルール同意で付与するロール
        "rules_text": "",
        "intro_channel_id": 0,      # 自己紹介の投稿先（0なら自己紹介フォームを出さない）
        "nag_hours": 24,            # 参加からこの時間たっても未同意なら通知
    },
    "roles": {
        "role_ids": [],             # ロール取得パネルに載せるロール（最大25）
        "groups": [],               # 排他ロールグループ（例: [[111, 222], [333, 444]]）
    },
    "moderation": {
        "exempt_role_ids": [],
        "ng_words": [],
        "ng_regex": False,
        "spam_count": 5,            # spam_seconds 秒の間に spam_count 件以上で連投扱い
        "spam_seconds": 5,
        "spam_timeout_minutes": 5,
        # 警告の累積数がこの数になったら自動で処罰（timeout / kick / ban）
        "punishments": [
            {"warnings": 3, "action": "timeout", "minutes": 60},
            {"warnings": 5, "action": "kick"},
        ],
    },
    "tickets": {
        "categories": [],           # [{"id": "8桁の英数字", "label": "表示名"}]
        "staff_role_id": 0,
        "stale_days": 3,
    },
    "stats": {
        "weekly_report_channel_id": 0,
    },
    "levels": {
        "rewards": {},              # {"レベル": ロールID}
    },
}

# セットアップ用のプリセット。features のみを上書きする。
PRESETS: dict[str, dict[str, Any]] = {
    "small": {
        "label": "小規模（運営の手間を減らす）",
        "features": {"welcome": True, "roles": True, "reminders": True, "polls": True,
                     "events": True, "stats": True, "levels": False,
                     "moderation": False, "tickets": False, "feeds": False},
    },
    "large": {
        "label": "大規模（モデレーション・チケットも有効）",
        "features": {"welcome": True, "roles": True, "reminders": True, "polls": True,
                     "events": True, "stats": True, "levels": True,
                     "moderation": True, "tickets": True, "feeds": True},
    },
}


def default_config() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_GUILD_CONFIG)
