"""ロール付与パネル BOT の土台（BOT本体とデータ保存）。

音楽BOT・読み上げBOTとは別アプリとして動く単体BOT。
トークンは環境変数 ROLE_DISCORD_TOKEN。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import discord
from discord.ext import commands

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"

DEFAULT_GUILD_CONFIG: dict = {
    "roles": [],               # 付与可能ロールIDのリスト（最大25）
    "panel_channel": 0,        # ロール付与パネルの設置チャンネルID
    "panel_message": 0,        # ロール付与パネルのメッセージID
    "color_roles": [],         # カラーロールIDのリスト（色は1つだけ適用）
    "color_panel_channel": 0,  # カラーパネルの設置チャンネルID
    "color_panel_message": 0,  # カラーパネルのメッセージID
}

_data: dict = {"guilds": {}}


def load_data() -> dict:
    global _data
    try:
        raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("guilds"), dict):
            _data["guilds"] = raw["guilds"]
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"⚠️ data.json の読み込みに失敗（初期状態で開始）: {e}")
    return _data


def save_data() -> None:
    try:
        tmp = DATA_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_data, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, DATA_FILE)
    except Exception as e:
        print(f"⚠️ data.json の保存に失敗: {e}")


def data() -> dict:
    return _data


def guild_config(guild_id: int) -> dict:
    key = str(guild_id)
    cfg = _data["guilds"].get(key)
    if cfg is None:
        cfg = dict(DEFAULT_GUILD_CONFIG)
        cfg["roles"] = []
        _data["guilds"][key] = cfg
        save_data()
    else:
        for k, v in DEFAULT_GUILD_CONFIG.items():
            cfg.setdefault(k, list(v) if isinstance(v, list) else v)
    return cfg


def set_guild_config(guild_id: int, **kwargs) -> dict:
    cfg = guild_config(guild_id)
    cfg.update(kwargs)
    save_data()
    return cfg


load_data()


class RoleBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()  # voice_states を含む（特権不要）
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        from panel import ColorPanelView, RolePanelView, setup
        # 再起動後もパネルのセレクトが効くよう、永続ビューを登録する
        self.add_view(RolePanelView(self))
        self.add_view(ColorPanelView(self))
        setup(self)
        synced = await self.tree.sync()
        print(f"🔁 スラッシュコマンドを同期しました: {len(synced)}件")

    async def on_ready(self) -> None:
        print(f"✅ ログイン: {self.user} (ID: {self.user.id})")
        try:
            from panel import redraw_all_panels
            await redraw_all_panels(self)
        except Exception as e:
            print(f"⚠️ パネル再描画でエラー: {e}")
