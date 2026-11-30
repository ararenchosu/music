"""イベント告知（参加ボタン）と日程調整（候補日の投票）。"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from services.timeutil import discord_ts, parse_datetime_jst
from services.tally import best_indexes

if TYPE_CHECKING:
    from core import OpsBot

MAX_CANDIDATES = 20
MAX_SCHED_MINUTES = 60 * 24 * 30


# ---------- イベント ----------

def build_event_embed(store, event) -> discord.Embed:  # type: ignore[no-untyped-def]
    rsvp = store.rsvp_users(event["id"])
    embed = discord.Embed(
        title=f"📅 {event['title']}",
        description=event["description"] or "",
        colour=discord.Colour.green(),
    )
    embed.add_field(name="開始", value=discord_ts(event["starts_at"], "F"), inline=False)
    mentions = " ".join(f"<@{uid}>" for uid in rsvp[:30])
    if len(rsvp) > 30:
        mentions += f" ほか {len(rsvp) - 30} 人"
    embed.add_field(name=f"参加 {len(rsvp)} 人", value=mentions or "まだいません", inline=False)
    embed.set_footer(text="下のボタンで参加・取消しができます")
    return embed


class EventJoinButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ops:event:(?P<eid>[0-9]+)",
):
    def __init__(self, event_id: int) -> None:
        super().__init__(
            discord.ui.Button(label="参加 / 取消", style=discord.ButtonStyle.success, emoji="🙋",
                              custom_id=f"ops:event:{event_id}")
        )
        self.event_id = event_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):  # type: ignore[no-untyped-def]
        return cls(int(match["eid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: OpsBot = interaction.client  # type: ignore[assignment]
        event = bot.store.get_event(self.event_id)
        if event is None:
            await interaction.response.send_message("このイベントは見つかりません。", ephemeral=True)
            return
        if event["starts_at"] < time.time():
            await interaction.response.send_message("このイベントは開始済みです。", ephemeral=True)
            return
        joined = bot.store.toggle_rsvp(self.event_id, interaction.user.id)
        embed = build_event_embed(bot.store, event)
        await interaction.response.edit_message(embed=embed)
        if not joined:
            await interaction.followup.send("参加を取り消しました。", ephemeral=True)


# ---------- 日程調整 ----------

def build_sched_embed(store, poll) -> discord.Embed:  # type: ignore[no-untyped-def]
    candidates = store.sched_candidates(poll["id"])
    counts = store.sched_vote_counts(poll["id"])
    values = [counts.get(int(c["idx"]), 0) for c in candidates]
    best = set(best_indexes(values))
    lines = []
    for c, n in zip(candidates, values):
        mark = "⭐ " if int(c["idx"]) in best and n > 0 else ""
        lines.append(f"{mark}{c['label']} — **{n} 票**")
    embed = discord.Embed(
        title=f"🗓 日程調整: {poll['title']}",
        description="\n".join(lines),
        colour=discord.Colour.blurple(),
    )
    if poll["status"] == "open":
        embed.set_footer(text=f"締切 {discord_ts(poll['closes_at'], 'R')} ・ 都合のよい日時を押してください（再度押すと取消）")
    else:
        embed.set_footer(text="締め切りました")
    return embed


class SchedVoteButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ops:sched:(?P<pid>[0-9]+):(?P<idx>[0-9]+)",
):
    def __init__(self, poll_id: int, idx: int, label: str = "候補") -> None:
        super().__init__(
            discord.ui.Button(label=label[:80], style=discord.ButtonStyle.secondary, emoji="🗓",
                              custom_id=f"ops:sched:{poll_id}:{idx}")
        )
        self.poll_id = poll_id
        self.idx = idx

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):  # type: ignore[no-untyped-def]
        return cls(int(match["pid"]), int(match["idx"]), label=item.label or "候補")

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: OpsBot = interaction.client  # type: ignore[assignment]
        poll = bot.store.get_sched_poll(self.poll_id)
        if poll is None or poll["status"] != "open":
            await interaction.response.send_message("この日程調整は締め切られています。", ephemeral=True)
            return
        bot.store.toggle_sched_vote(self.poll_id, self.idx, interaction.user.id)
        await interaction.response.edit_message(embed=build_sched_embed(bot.store, poll))


class EventsCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self.bot.scheduler.register("event_start", self._on_event_start)
        self.bot.scheduler.register("sched_close", self._on_sched_close)

    async def _on_event_start(self, job: dict) -> None:
        event = self.bot.store.get_event(job["event_id"])
        if event is None:
            return
        channel = self.bot.get_channel(event["channel_id"])
        if isinstance(channel, discord.abc.Messageable):
            count = self.bot.store.rsvp_count(event["id"])
            await channel.send(f"🎉 **{event['title']}** の開始時刻です（参加 {count} 人）。")

    async def _on_sched_close(self, job: dict) -> None:
        poll = self.bot.store.get_sched_poll(job["poll_id"])
        if poll is None or poll["status"] != "open":
            return
        self.bot.store.close_sched_poll(poll["id"])
        poll = self.bot.store.get_sched_poll(poll["id"])
        channel = self.bot.get_channel(poll["channel_id"])
        if isinstance(channel, discord.abc.Messageable) and poll["message_id"]:
            try:
                msg = await channel.fetch_message(poll["message_id"])
                await msg.edit(embed=build_sched_embed(self.bot.store, poll), view=None)
            except discord.HTTPException:
                pass

    # ---------- イベント ----------

    イベント = app_commands.Group(
        name="イベント",
        description="参加ボタン付きのイベント告知",
        guild_only=True,
    )

    @イベント.command(name="作成", description="参加ボタン付きのイベントを投稿します")
    @app_commands.describe(タイトル="イベント名", 日時="開始日時（日本時間 例 2026-12-01 20:00 / 12-01 20:00）",
                           説明="詳細（任意）")
    @app_commands.checks.has_permissions(manage_events=True)
    async def create(self, interaction: discord.Interaction, タイトル: app_commands.Range[str, 1, 100],
                     日時: str, 説明: app_commands.Range[str, 0, 500] = "") -> None:
        starts = parse_datetime_jst(日時)
        if starts is None or starts < time.time():
            await interaction.response.send_message("日時の形式が正しくないか、過去の日時です。例: `2026-12-01 20:00`", ephemeral=True)
            return
        channel = interaction.channel
        assert interaction.guild_id is not None and channel is not None
        if not isinstance(channel, discord.abc.Messageable):
            return
        event_id = self.bot.store.create_event(interaction.guild_id, channel.id, タイトル, 説明, starts, interaction.user.id)
        event = self.bot.store.get_event(event_id)
        view = discord.ui.View(timeout=None)
        view.add_item(EventJoinButton(event_id))
        msg = await channel.send(embed=build_event_embed(self.bot.store, event), view=view)
        self.bot.store.set_event_message(event_id, msg.id)
        self.bot.scheduler.add("event_start", interaction.guild_id, starts, {"event_id": event_id})
        await interaction.response.send_message("イベントを投稿しました。", ephemeral=True)

    # ---------- 日程調整 ----------

    日程調整 = app_commands.Group(
        name="日程調整",
        description="候補日を出して都合を集める",
        guild_only=True,
    )

    @日程調整.command(name="作成", description="候補日を並べて都合のよい日を集めます")
    @app_commands.describe(タイトル="何の日程か", 候補="候補日時をカンマ区切り（例 12-05 20:00, 12-06 21:00）",
                           締切分="締切までの分数（既定 1440 = 24時間）")
    @app_commands.checks.has_permissions(manage_events=True)
    async def sched_create(self, interaction: discord.Interaction, タイトル: app_commands.Range[str, 1, 100],
                           候補: app_commands.Range[str, 1, 500],
                           締切分: app_commands.Range[int, 10, MAX_SCHED_MINUTES] = 1440) -> None:
        now = time.time()
        labels: list[str] = []
        for raw in 候補.split(","):
            raw = raw.strip()
            if not raw:
                continue
            ts = parse_datetime_jst(raw, now)
            if ts is None:
                await interaction.response.send_message(f"候補の形式が正しくありません: `{raw}`", ephemeral=True)
                return
            labels.append(raw)
        if not 2 <= len(labels) <= MAX_CANDIDATES:
            await interaction.response.send_message(f"候補は2〜{MAX_CANDIDATES}件で指定してください。", ephemeral=True)
            return
        channel = interaction.channel
        assert interaction.guild_id is not None and channel is not None
        if not isinstance(channel, discord.abc.Messageable):
            return
        closes = now + 締切分 * 60
        poll_id = self.bot.store.create_sched_poll(interaction.guild_id, channel.id, タイトル, labels, closes, interaction.user.id)
        poll = self.bot.store.get_sched_poll(poll_id)

        view = discord.ui.View(timeout=None)
        for idx, label in enumerate(labels):
            view.add_item(SchedVoteButton(poll_id, idx, label=label))
        msg = await channel.send(embed=build_sched_embed(self.bot.store, poll), view=view)
        self.bot.store.set_sched_poll_message(poll_id, msg.id)
        self.bot.scheduler.add("sched_close", interaction.guild_id, closes, {"poll_id": poll_id})
        await interaction.response.send_message("日程調整を投稿しました。", ephemeral=True)

    @日程調整.command(name="締切", description="日程調整を今すぐ締め切ります")
    @app_commands.describe(番号="投稿時に表示された番号（#の数字）")
    @app_commands.checks.has_permissions(manage_events=True)
    async def sched_close_now(self, interaction: discord.Interaction, 番号: int) -> None:
        poll = self.bot.store.get_sched_poll(番号)
        if poll is None or poll["guild_id"] != interaction.guild_id or poll["status"] != "open":
            await interaction.response.send_message("締め切れる日程調整が見つかりません。", ephemeral=True)
            return
        await self._on_sched_close({"poll_id": 番号})
        await interaction.response.send_message("締め切りました。", ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(EventsCog(bot))
