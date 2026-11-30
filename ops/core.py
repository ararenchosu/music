"""総合運営BOT の本体。

既存の音楽BOT・読み上げBOT・ロールBOT とは別アプリ・別トークンで動く単体BOT。
トークンは環境変数 OPS_DISCORD_TOKEN。
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from config import COMMAND_FEATURES
from scheduler import JobScheduler
from store import Store

log = logging.getLogger("ops")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

COGS = (
    "cogs.settings",
    "cogs.welcome",
    "cogs.roles",
    "cogs.moderation",
    "cogs.tickets",
    "cogs.reminders",
    "cogs.events",
    "cogs.polls",
    "cogs.feeds",
    "cogs.stats",
    "cogs.levels",
)


class OpsTree(app_commands.CommandTree):
    """無効化された機能のコマンドを実行させない。"""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is None or interaction.command is None:
            return True
        command: Any = interaction.command
        while getattr(command, "parent", None) is not None:
            command = command.parent
        feature = COMMAND_FEATURES.get(command.name)
        if feature is None:
            return True
        bot: OpsBot = interaction.client  # type: ignore[assignment]
        if bot.feature_enabled(interaction.guild_id, feature):
            return True
        await interaction.response.send_message(
            "この機能はこのサーバーで無効になっています（`/設定 機能` で有効にできます）。",
            ephemeral=True,
        )
        return False


class OpsBot(commands.AutoShardedBot):
    def __init__(self) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True          # 参加検知・ロール操作（特権）
        intents.message_content = True  # NGワード・同一文の連投検知（特権）
        intents.guild_messages = True   # 統計・レベル・連投検知
        intents.voice_states = True     # VC滞在時間

        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            member_cache_flags=discord.MemberCacheFlags.none(),  # 省メモリ
            help_command=None,
            tree_cls=OpsTree,
        )
        self.store = Store(DATA_DIR / "ops.db")
        self.scheduler = JobScheduler(self.store)
        self.started_at = discord.utils.utcnow()

        @self.tree.error
        async def _on_app_command_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ) -> None:
            if isinstance(error, app_commands.MissingPermissions):
                msg = "この操作には権限が必要です。"
            elif isinstance(error, app_commands.CheckFailure):
                msg = "この操作は実行できません。"
            elif isinstance(error, app_commands.CommandOnCooldown):
                msg = f"クールダウン中です。{error.retry_after:.0f} 秒後に再度お試しください。"
            else:
                log.exception("コマンドエラー", exc_info=error)
                msg = "エラーが発生しました。時間をおいて再度お試しください。"
                if interaction.guild_id:
                    await self.audit(interaction.guild_id, f"⚠️ コマンドエラー: `{error}`")
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except discord.HTTPException:
                pass

    # ---------- 共通ヘルパー ----------

    def web_base_url(self) -> str | None:
        """外部公開URL（OPS_PUBLIC_URL）。未設定なら None。"""
        url = os.getenv("OPS_PUBLIC_URL", "").strip().rstrip("/")
        return url or None

    def feature_enabled(self, guild_id: int, feature: str) -> bool:
        return bool(self.store.peek_config(guild_id)["features"].get(feature, False))

    async def audit(self, guild_id: int, text: str) -> None:
        """運営ログチャンネルへ送る。未設定なら何もしない。"""
        channel_id = self.store.get_config(guild_id)["log_channel_id"]
        if not channel_id:
            return
        channel = self.get_channel(channel_id)
        if isinstance(channel, discord.abc.Messageable):
            try:
                await channel.send(
                    text[:1900],
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                log.warning("運営ログの送信に失敗 (guild=%s)", guild_id, exc_info=True)

    # ---------- 起動 ----------

    async def setup_hook(self) -> None:
        # 再起動後も押せるように、動的ボタン・セレクトを登録する
        from cogs.events import EventJoinButton, SchedVoteButton
        from cogs.polls import PollSelect
        from cogs.tickets import TicketCloseButton, TicketOpenButton
        from cogs.welcome import AgreeButton
        from roles import RoleToggleButton

        self.add_dynamic_items(
            RoleToggleButton, AgreeButton, TicketOpenButton, TicketCloseButton,
            PollSelect, EventJoinButton, SchedVoteButton,
        )

        for cog in COGS:
            await self.load_extension(cog)

        dev_guild_id = os.getenv("OPS_DEV_GUILD_ID")
        if dev_guild_id:
            guild = discord.Object(id=int(dev_guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

        self.scheduler.start()

        from web import start_web_server
        self._web_runner = await start_web_server(self)
        self._purge_task = asyncio.create_task(self._purge_loop(), name="ops-purge")

    async def _purge_loop(self) -> None:
        """送信済み・取消済みの古いジョブを、1日に1回まとめて削除する。"""
        while True:
            await asyncio.sleep(86400)
            try:
                removed = self.store.purge_finished_jobs(7)
                if removed:
                    log.info("古いジョブを %d 件削除しました", removed)
            except Exception:
                log.exception("ジョブの掃除に失敗")

    async def on_ready(self) -> None:
        log.info("起動完了: %s（サーバー数: %d）", self.user, len(self.guilds))

    async def close(self) -> None:
        purge = getattr(self, "_purge_task", None)
        if purge is not None:
            purge.cancel()
        self.scheduler.stop()
        runner = getattr(self, "_web_runner", None)
        if runner is not None:
            await runner.cleanup()
        self.store.close()
        await super().close()
