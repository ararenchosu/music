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

# ===== スマホ表示パッチ（接続種別をモバイルに寄せる） =====
# 接続時の自己申告（identify の properties）を Discord iOS に書き換えて、
# メンバーリストのオンライン表示をスマホ型アイコンにする。
# 公式のステータス設定ではなく接続プロパティの書き換えのため、
# Discord 側の仕様変更で効かなくなる場合がある。
def _apply_mobile_status_patch() -> None:
    try:
        import discord.gateway as _gw
    except Exception:
        return
    _classes = []
    for _name in ("DiscordWebSocket", "DiscordClientWebSocket",
                  "DiscordShardWebSocket"):
        _found = getattr(_gw, _name, None)
        if _found is not None and _found not in _classes:
            _classes.append(_found)
    for cls in _classes:
        if getattr(cls, "_mobile_status_patched", False):
            continue
        _orig_send = cls.send_as_json

        async def _patched_send(self, data, _orig=_orig_send):
            try:
                if isinstance(data, dict) and data.get("op") == 2:
                    props = (data.get("d") or {}).get("properties")
                    if isinstance(props, dict):
                        props["os"] = "iOS"
                        props["browser"] = "Discord iOS"
                        props["device"] = "Discord iOS"
            except Exception:
                pass
            return await _orig(self, data)

        cls.send_as_json = _patched_send
        cls._mobile_status_patched = True


_apply_mobile_status_patch()


BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"

DEFAULT_GUILD_CONFIG: dict = {
    "roles": [],               # 付与可能ロールIDのリスト（最大25）
    "panel_channel": 0,        # ロール付与パネルの設置チャンネルID
    "panel_message": 0,        # ロール付与パネルのメッセージID
    "color_roles": [],         # カラーロールIDのリスト（色は1つだけ適用）
    "color_panel_channel": 0,  # カラーパネルの設置チャンネルID
    "color_panel_message": 0,  # カラーパネルのメッセージID
    "dist_items": [],          # 配布物のリスト（dict: id/name/desc/file/original/size）
    "dist_panel_channel": 0,   # 配布パネルの設置チャンネルID
    "dist_panel_message": 0,   # 配布パネルのメッセージID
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
        cfg = {k: (list(v) if isinstance(v, list) else v)
               for k, v in DEFAULT_GUILD_CONFIG.items()}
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
        from panel import (ColorPanelView, DistPanelView, RolePanelView,
                           setup)
        # 再起動後もパネルのセレクトが効くよう、永続ビューを登録する
        self.add_view(RolePanelView(self))
        self.add_view(ColorPanelView(self))
        self.add_view(DistPanelView(self))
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
