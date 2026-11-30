"""リマインダー: /リマインド、/リマインド一覧、/リマインド取消。"""
from __future__ import annotations

import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from core import OpsBot

MAX_SECONDS = 30 * 86400  # 最長30日
MIN_SECONDS = 10

_UNITS = {"秒": 1, "s": 1, "分": 60, "m": 60, "時間": 3600, "h": 3600, "日": 86400, "d": 86400}
_DURATION_RE = re.compile(r"^\s*(\d+)\s*(秒|分|時間|日|s|m|h|d)?\s*$")


def parse_duration(text: str) -> int | None:
    """'10分' '2時間' '1d' '30' などを秒数に変換。単位省略時は分。解析できなければ None。"""
    match = _DURATION_RE.match(text)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2) or "分"
    seconds = amount * _UNITS[unit]
    if not MIN_SECONDS <= seconds <= MAX_SECONDS:
        return None
    return seconds


def format_remaining(due_at: float) -> str:
    return f"<t:{int(due_at)}:R>"


class RemindersCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot

    @app_commands.command(name="リマインド", description="指定した時間の後に通知します")
    @app_commands.describe(時間="例: 10分 / 2時間 / 1日（単位なしは分）", 内容="通知する内容")
    @app_commands.guild_only()
    async def remind(
        self,
        interaction: discord.Interaction,
        時間: app_commands.Range[str, 1, 12],
        内容: app_commands.Range[str, 1, 300],
    ) -> None:
        seconds = parse_duration(時間)
        if seconds is None:
            await interaction.response.send_message(
                "時間の形式が正しくありません。例: `10分` `2時間` `1日`（10秒〜30日）",
                ephemeral=True,
            )
            return

        assert interaction.guild_id is not None
        due_at = time.time() + seconds
        reminder_id = self.bot.store.add_reminder(
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id or 0,
            user_id=interaction.user.id,
            message=内容,
            due_at=due_at,
        )
        self.bot.scheduler.schedule(reminder_id, due_at)
        await interaction.response.send_message(
            f"⏰ 予約しました（#{reminder_id}）。{format_remaining(due_at)} にお知らせします。",
            ephemeral=True,
        )

    @app_commands.command(name="リマインド一覧", description="自分の待機中リマインダーを表示します")
    @app_commands.guild_only()
    async def list_mine(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        rows = self.bot.store.user_pending_reminders(interaction.guild_id, interaction.user.id)
        if not rows:
            await interaction.response.send_message("待機中のリマインダーはありません。", ephemeral=True)
            return
        lines = [f"`#{r['id']}` {format_remaining(r['due_at'])} — {r['message']}" for r in rows]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(name="リマインド取消", description="待機中のリマインダーを取り消します")
    @app_commands.describe(番号="一覧に表示される番号（#以降の数字）")
    @app_commands.guild_only()
    async def cancel(self, interaction: discord.Interaction, 番号: int) -> None:
        ok = self.bot.store.cancel_reminder(番号, interaction.user.id)
        msg = "取り消しました。" if ok else "取り消せませんでした（番号が違うか、既に送信済みです）。"
        await interaction.response.send_message(msg, ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(RemindersCog(bot))
