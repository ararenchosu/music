"""統計：発言数・時間帯・VC滞在時間・ヒートマップ・週次レポート。

書き込みを減らすため、集計はメモリに積み上げて 30 秒ごとに一括保存する。
"""
from __future__ import annotations

import io
import time
from collections import Counter
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from services.heatmap import render_heatmap
from services.timeutil import days_ago, discord_ts, jst_day, jst_day_hour, next_weekly_at

if TYPE_CHECKING:
    from core import OpsBot

FLUSH_SECONDS = 30
WEEK = 7 * 86400


class StatsCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self._msgs: Counter[tuple[int, str, int]] = Counter()
        self._hours: Counter[tuple[int, str, int]] = Counter()
        self._voice_started: dict[tuple[int, int], float] = {}
        self._voice_secs: Counter[tuple[int, str, int]] = Counter()
        self.bot.scheduler.register("weekly_report", self._on_weekly)

    async def cog_load(self) -> None:
        self._flush.start()

    async def cog_unload(self) -> None:
        self._flush.cancel()
        self.flush()

    # ---------- 計測 ----------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        if not self.bot.feature_enabled(message.guild.id, "stats"):
            return
        day, hour = jst_day_hour(message.created_at.timestamp())
        self._msgs[(message.guild.id, day, message.author.id)] += 1
        self._hours[(message.guild.id, day, hour)] += 1

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState) -> None:
        if member.bot or member.guild is None:
            return
        if not self.bot.feature_enabled(member.guild.id, "stats"):
            return
        key = (member.guild.id, member.id)
        now = time.time()
        joined = before.channel is None and after.channel is not None
        left = before.channel is not None and after.channel is None
        if joined:
            self._voice_started[key] = now
        elif left and key in self._voice_started:
            secs = now - self._voice_started.pop(key)
            self._voice_secs[(member.guild.id, jst_day(now), member.id)] += int(secs)

    def flush(self) -> None:
        if not (self._msgs or self._hours or self._voice_secs):
            return
        msgs = [(g, d, u, n) for (g, d, u), n in self._msgs.items()]
        hours = [(g, d, h, n) for (g, d, h), n in self._hours.items()]
        voice = [(g, d, u, n) for (g, d, u), n in self._voice_secs.items()]
        self.bot.store.add_counts(msgs, hours, voice)
        self._msgs.clear()
        self._hours.clear()
        self._voice_secs.clear()

    @tasks.loop(seconds=FLUSH_SECONDS)
    async def _flush(self) -> None:
        self.flush()

    # ---------- 週次レポート ----------

    async def _on_weekly(self, job: dict) -> None:
        self.flush()
        guild = self.bot.get_guild(job["guild_id"])
        channel = self.bot.get_channel(job["channel_id"])
        if guild is None or not isinstance(channel, discord.abc.Messageable):
            return
        embed, file = self._build_report(guild, days=7)
        await channel.send(embed=embed, file=file, allowed_mentions=discord.AllowedMentions.none())

    def _build_report(self, guild: discord.Guild, days: int) -> tuple[discord.Embed, discord.File]:
        store = self.bot.store
        day_from = days_ago(days - 1)
        total = store.messages_since(guild.id, day_from)
        top = store.top_message_users(guild.id, day_from, 5)
        voice = store.top_voice_users(guild.id, day_from, 3)
        embed = discord.Embed(title=f"📊 週次レポート（直近{days}日）", colour=discord.Colour.blurple())
        embed.add_field(name="発言数", value=f"{total:,} 件")
        if top:
            embed.add_field(name="発言の多い人", value="\n".join(f"{i}. <@{u}> {n:,}件" for i, (u, n) in enumerate(top, 1)), inline=False)
        if voice:
            embed.add_field(name="VC 滞在時間", value="\n".join(f"{i}. <@{u}> {s // 60}分" for i, (u, s) in enumerate(voice, 1)), inline=False)
        png = render_heatmap(store.hour_grid(guild.id, days_ago(27)), "時間帯別の発言（直近4週間）")
        embed.set_image(url="attachment://heatmap.png")
        return embed, discord.File(io.BytesIO(png), filename="heatmap.png")

    統計 = app_commands.Group(name="統計", description="サーバーの統計", guild_only=True)

    @統計.command(name="サーバー", description="直近の発言数と発言の多い人を表示します")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def summary(self, interaction: discord.Interaction) -> None:
        self.flush()
        guild = interaction.guild
        assert guild is not None
        embed, file = self._build_report(guild, days=7)
        await interaction.response.send_message(embed=embed, file=file, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @統計.command(name="ヒートマップ", description="時間帯別の発言量を画像で表示します")
    @app_commands.checks.cooldown(1, 60.0, key=lambda i: (i.guild_id, i.user.id))
    async def heatmap(self, interaction: discord.Interaction) -> None:
        self.flush()
        assert interaction.guild is not None
        grid = self.bot.store.hour_grid(interaction.guild.id, days_ago(27))
        png = render_heatmap(grid, "時間帯別の発言（直近4週間）")
        await interaction.response.send_message(
            file=discord.File(io.BytesIO(png), filename="heatmap.png"), ephemeral=True)

    @統計.command(name="vc", description="直近7日のVC滞在時間ランキングを表示します")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice(self, interaction: discord.Interaction) -> None:
        self.flush()
        assert interaction.guild is not None
        rows = self.bot.store.top_voice_users(interaction.guild.id, days_ago(6), 10)
        if not rows:
            await interaction.response.send_message("まだデータがありません。", ephemeral=True)
            return
        lines = [f"{i}. <@{u}> — {s // 3600}時間{(s % 3600) // 60}分" for i, (u, s) in enumerate(rows, 1)]
        await interaction.response.send_message("\n".join(lines), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @統計.command(name="週次", description="毎週月曜9時（日本時間）にレポートを投稿します。チャンネル未指定で停止")
    @app_commands.describe(チャンネル="投稿先（未指定で停止）")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def weekly(self, interaction: discord.Interaction, チャンネル: discord.TextChannel | None = None) -> None:
        assert interaction.guild is not None
        cfg = self.bot.store.get_config(interaction.guild.id)
        # 既存の週次ジョブは一旦すべて取り消す
        for row in self.bot.store.guild_jobs(interaction.guild.id, "weekly_report"):
            self.bot.scheduler.cancel(int(row["id"]), interaction.guild.id)
        cfg["stats"]["weekly_report_channel_id"] = チャンネル.id if チャンネル else 0
        self.bot.store.set_config(interaction.guild.id, cfg)
        if チャンネル is None:
            await interaction.response.send_message("週次レポートを停止しました。", ephemeral=True)
            return
        due = next_weekly_at(0, 9, 0)  # 0 = 月曜
        self.bot.scheduler.add("weekly_report", interaction.guild.id, due,
                               {"channel_id": チャンネル.id}, interval_s=WEEK)
        await interaction.response.send_message(
            f"毎週月曜 9:00（日本時間）に {チャンネル.mention} へ投稿します。次回: {discord_ts(due, 'F')}", ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(StatsCog(bot))

