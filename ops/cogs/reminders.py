"""リマインダー（一回・繰り返し）と定期投稿（毎日・毎週の決まった時刻に投稿）。"""
from __future__ import annotations

import json
import time
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from services.timeutil import JST, discord_ts, next_daily_at, next_weekly_at, parse_duration, parse_hhmm

if TYPE_CHECKING:
    from core import OpsBot

DAY = 86400
WEEK = 7 * DAY
WEEKDAY_NAMES = ["月", "火", "水", "木", "金", "土", "日"]


class RemindersCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self.bot.scheduler.register("reminder", self._on_reminder)
        self.bot.scheduler.register("post", self._on_post)

    # ---------- ジョブの実行 ----------

    async def _on_reminder(self, job: dict) -> None:
        channel = self.bot.get_channel(job["channel_id"])
        if not isinstance(channel, discord.abc.Messageable):
            return
        try:
            await channel.send(
                f"⏰ <@{job['user_id']}> リマインダー: {job['message']}",
                allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
            )
        except discord.HTTPException:
            pass

    async def _on_post(self, job: dict) -> None:
        channel = self.bot.get_channel(job["channel_id"])
        if not isinstance(channel, discord.abc.Messageable):
            return
        try:
            await channel.send(job["text"][:2000], allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    # ---------- リマインダー ----------

    @app_commands.command(name="リマインド", description="指定した時間の後に通知します（繰り返しも可）")
    @app_commands.describe(時間="例: 10分 / 2時間 / 1日（単位なしは分）", 内容="通知する内容",
                           繰り返し="一回だけ、または一定間隔で繰り返す")
    @app_commands.choices(繰り返し=[
        app_commands.Choice(name="一回だけ", value="once"),
        app_commands.Choice(name="毎日", value="daily"),
        app_commands.Choice(name="毎週", value="weekly"),
    ])
    @app_commands.guild_only()
    async def remind(self, interaction: discord.Interaction, 時間: app_commands.Range[str, 1, 12],
                     内容: app_commands.Range[str, 1, 300],
                     繰り返し: app_commands.Choice[str] | None = None) -> None:
        seconds = parse_duration(時間)
        if seconds is None:
            await interaction.response.send_message(
                "時間の形式が正しくありません。例: `10分` `2時間` `1日`（10秒〜30日）", ephemeral=True)
            return
        repeat = 繰り返し.value if 繰り返し else "once"
        interval = {"once": 0, "daily": DAY, "weekly": WEEK}[repeat]
        if interval and seconds < 60 * 60:
            await interaction.response.send_message("繰り返しは1時間以上の間隔で指定してください。", ephemeral=True)
            return

        assert interaction.guild_id is not None and interaction.channel_id is not None
        due = time.time() + seconds
        job_id = self.bot.scheduler.add(
            "reminder", interaction.guild_id, due,
            {"channel_id": interaction.channel_id, "user_id": interaction.user.id, "message": 内容},
            interval_s=interval,
        )
        suffix = {"once": "", "daily": "（毎日）", "weekly": "（毎週）"}[repeat]
        await interaction.response.send_message(
            f"⏰ 予約しました（#{job_id}）{suffix}。{discord_ts(due, 'R')} にお知らせします。", ephemeral=True)

    @app_commands.command(name="リマインド一覧", description="自分の待機中リマインダーを表示します")
    @app_commands.guild_only()
    async def list_mine(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        rows = self.bot.store.user_reminders(interaction.guild_id, interaction.user.id)
        if not rows:
            await interaction.response.send_message("待機中のリマインダーはありません。", ephemeral=True)
            return
        lines = []
        for r in rows:
            payload = json.loads(r["payload"])
            rep = " 🔁" if r["interval_s"] else ""
            lines.append(f"`#{r['id']}` {discord_ts(r['due_at'], 'R')}{rep} — {payload['message']}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(name="リマインド取消", description="待機中のリマインダーを取り消します")
    @app_commands.describe(番号="一覧に表示される番号（#以降の数字）")
    @app_commands.guild_only()
    async def cancel(self, interaction: discord.Interaction, 番号: int) -> None:
        assert interaction.guild_id is not None
        row = self.bot.store.get_job(番号)
        if row is None or row["kind"] != "reminder" or row["guild_id"] != interaction.guild_id:
            await interaction.response.send_message("その番号のリマインダーはありません。", ephemeral=True)
            return
        if json.loads(row["payload"]).get("user_id") != interaction.user.id:
            await interaction.response.send_message("自分のリマインダーだけ取り消せます。", ephemeral=True)
            return
        ok = self.bot.scheduler.cancel(番号, interaction.guild_id)
        await interaction.response.send_message(
            "取り消しました。" if ok else "既に送信済み・取消済みです。", ephemeral=True)

    # ---------- 定期投稿 ----------

    定期投稿 = app_commands.Group(
        name="定期投稿",
        description="決まった時刻に自動で投稿（管理者向け）",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @定期投稿.command(name="追加", description="毎日または毎週、決まった時刻に投稿します（日本時間）")
    @app_commands.describe(
        時刻="HH:MM（日本時間。例 09:00）",
        頻度="毎日か毎週か（毎週は今日と同じ曜日）",
        内容="投稿する本文",
        チャンネル="投稿先（未指定なら今のチャンネル）",
    )
    @app_commands.choices(頻度=[app_commands.Choice(name="毎日", value="daily"),
                              app_commands.Choice(name="毎週", value="weekly")])
    @app_commands.checks.has_permissions(manage_guild=True)
    async def post_add(self, interaction: discord.Interaction, 時刻: str, 頻度: app_commands.Choice[str],
                       内容: app_commands.Range[str, 1, 1500],
                       チャンネル: discord.TextChannel | None = None) -> None:
        hhmm = parse_hhmm(時刻)
        if hhmm is None:
            await interaction.response.send_message("時刻は HH:MM 形式で指定してください（例 09:00）。", ephemeral=True)
            return
        assert interaction.guild_id is not None
        channel = チャンネル or interaction.channel
        if channel is None or not hasattr(channel, "send"):
            await interaction.response.send_message("投稿先を指定してください。", ephemeral=True)
            return
        now = time.time()
        if 頻度.value == "daily":
            due, interval = next_daily_at(*hhmm, now), DAY
        else:
            weekday = datetime.fromtimestamp(now, JST).weekday()
            due, interval = next_weekly_at(weekday, *hhmm, now), WEEK
        job_id = self.bot.scheduler.add(
            "post", interaction.guild_id, due,
            {"channel_id": channel.id, "text": 内容}, interval_s=interval,
        )
        await interaction.response.send_message(
            f"定期投稿を登録しました（#{job_id} / 次回 {discord_ts(due, 'F')}）。", ephemeral=True)

    @定期投稿.command(name="一覧", description="登録済みの定期投稿を表示します")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def post_list(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        rows = self.bot.store.guild_jobs(interaction.guild_id, "post")
        if not rows:
            await interaction.response.send_message("定期投稿はありません。", ephemeral=True)
            return
        lines = []
        for r in rows:
            p = json.loads(r["payload"])
            freq = "毎週" if int(r["interval_s"]) == WEEK else "毎日"
            lines.append(f"`#{r['id']}` {freq} {discord_ts(r['due_at'], 't')} <#{p['channel_id']}> — {p['text'][:40]}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @定期投稿.command(name="削除", description="定期投稿を番号で止めます")
    @app_commands.describe(番号="一覧に表示される番号")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def post_remove(self, interaction: discord.Interaction, 番号: int) -> None:
        assert interaction.guild_id is not None
        ok = self.bot.scheduler.cancel(番号, interaction.guild_id)
        await interaction.response.send_message("停止しました。" if ok else "その番号の定期投稿はありません。", ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(RemindersCog(bot))

