"""総合運営BOT の本体。

既存の音楽BOT・読み上げBOT・ロールBOT とは別アプリ・別トークンで動く単体BOT。
トークンは環境変数 OPS_DISCORD_TOKEN。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from roles import RoleToggleButton
from scheduler import ReminderScheduler
from store import Store

log = logging.getLogger("ops")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

COGS = (
    "cogs.settings",
    "cogs.welcome",
    "cogs.roles",
    "cogs.reminders",
)


class OpsBot(commands.AutoShardedBot):
    def __init__(self) -> None:
        # 必要最小限のインテントだけを使う（メッセージ内容は読まない）
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True  # 参加検知に必要（開発者ポータルで有効化が必要）

        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            # メンバーのキャッシュを持たない。省メモリ・低負荷。
            member_cache_flags=discord.MemberCacheFlags.none(),
            help_command=None,
        )
        self.store = Store(DATA_DIR / "ops.db")
        self.scheduler = ReminderScheduler(self, self.store)

        @self.tree.error
        async def _on_app_command_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ) -> None:
            if isinstance(error, app_commands.MissingPermissions):
                msg = "この操作には管理者権限（サーバー管理）が必要です。"
            else:
                log.exception("コマンドエラー: %s", error, exc_info=error)
                msg = "エラーが発生しました。時間をおいて再度お試しください。"
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except discord.HTTPException:
                pass

    async def setup_hook(self) -> None:
        # 再起動後もパネルのボタンが動くように、動的ボタンを登録する
        self.add_dynamic_items(RoleToggleButton)

        for cog in COGS:
            await self.load_extension(cog)

        # 開発用ギルドが指定されていれば即時反映、なければグローバル同期（反映に最大1時間）
        dev_guild_id = os.getenv("OPS_DEV_GUILD_ID")
        if dev_guild_id:
            guild = discord.Object(id=int(dev_guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

        self.scheduler.start()

    async def on_ready(self) -> None:
        log.info("起動完了: %s（サーバー数: %d）", self.user, len(self.guilds))

    async def close(self) -> None:
        self.scheduler.stop()
        self.store.close()
        await super().close()
