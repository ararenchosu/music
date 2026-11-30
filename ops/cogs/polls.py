"""投票：単一・複数選択、匿名/記名、締切つき。セレクトメニューで投票する。"""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from services.tally import best_indexes, tally_choices
from services.timeutil import discord_ts

if TYPE_CHECKING:
    from core import OpsBot

MAX_OPTIONS = 10
MAX_POLL_MINUTES = 60 * 24 * 30


def build_poll_embed(store, poll) -> discord.Embed:  # type: ignore[no-untyped-def]  # noqa: ANN001
    options: list[str] = json.loads(poll["options"])
    votes = store.poll_votes(poll["id"])
    counts = tally_choices(len(options), votes)
    total = len(votes)
    best = set(best_indexes(counts)) if poll["status"] == "closed" else set()
    lines = []
    for i, (opt, n) in enumerate(zip(options, counts)):
        pct = (n / total * 100) if total else 0
        bar = "█" * int(pct // 10)
        mark = "🏆 " if i in best else ""
        lines.append(f"{mark}**{opt}** — {n} 票 ({pct:.0f}%) {bar}")
    embed = discord.Embed(
        title=f"📊 {poll['question']}",
        description="\n".join(lines),
        colour=discord.Colour.blurple() if poll["status"] == "open" else discord.Colour.dark_grey(),
    )
    kind = ("複数選択" if poll["multi"] else "単一選択") + ("・匿名" if poll["anonymous"] else "・記名")
    footer = f"{kind} ・ 投票者 {total} 人"
    if poll["status"] == "open" and poll["closes_at"]:
        footer += f" ・ 締切 {discord_ts(poll['closes_at'], 'R')}"
    if poll["status"] == "closed":
        footer = "締め切りました ・ " + footer
    embed.set_footer(text=footer)
    return embed


class PollSelect(
    discord.ui.DynamicItem[discord.ui.Select],
    template=r"ops:poll:(?P<pid>[0-9]+)",
):
    def __init__(self, poll_id: int, options: list[str], multi: bool) -> None:
        super().__init__(
            discord.ui.Select(
                placeholder="選択肢を選んでください",
                custom_id=f"ops:poll:{poll_id}",
                min_values=1,
                max_values=len(options) if multi else 1,
                options=[discord.SelectOption(label=o[:100], value=str(i)) for i, o in enumerate(options)],
            )
        )
        self.poll_id = poll_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):  # type: ignore[no-untyped-def]
        bot: OpsBot = interaction.client  # type: ignore[assignment]
        poll = bot.store.get_poll(int(match["pid"]))
        if poll is None:
            return cls(int(match["pid"]), ["（不明）"], False)
        return cls(poll["id"], json.loads(poll["options"]), bool(poll["multi"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: OpsBot = interaction.client  # type: ignore[assignment]
        poll = bot.store.get_poll(self.poll_id)
        if poll is None or poll["status"] != "open":
            await interaction.response.send_message("この投票は締め切られています。", ephemeral=True)
            return
        choices = sorted({int(v) for v in self.item.values})
        bot.store.set_poll_vote(self.poll_id, interaction.user.id, choices)
        # 結果表示は締切時にまとめて更新する（投票のたびに編集しないので負荷が小さい）
        await interaction.response.send_message("投票しました（変更は締切まで何度でも可能です）。", ephemeral=True)


class PollsCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self.bot.scheduler.register("poll_close", self._on_close)

    async def _on_close(self, job: dict) -> None:
        poll = self.bot.store.get_poll(job["poll_id"])
        if poll is None or poll["status"] != "open":
            return
        await self._finish(poll)

    async def _finish(self, poll) -> None:  # type: ignore[no-untyped-def]
        self.bot.store.close_poll(poll["id"])
        poll = self.bot.store.get_poll(poll["id"])
        channel = self.bot.get_channel(poll["channel_id"])
        if isinstance(channel, discord.abc.Messageable) and poll["message_id"]:
            try:
                msg = await channel.fetch_message(poll["message_id"])
                await msg.edit(embed=build_poll_embed(self.bot.store, poll), view=None)
            except discord.HTTPException:
                pass

    投票 = app_commands.Group(name="投票", description="投票の作成・確認・締切", guild_only=True)

    @投票.command(name="作成", description="投票を作成します（選択肢は | で区切る）")
    @app_commands.describe(
        質問="投票の質問",
        選択肢="選択肢を | で区切って入力（例: 赤|青|緑）",
        締切分="締切までの分数（省略で締切なし、最長30日）",
        複数選択="複数選べるようにする",
        匿名="誰が何に投票したかを伏せる（結果は件数のみ）",
    )
    @app_commands.checks.has_permissions(manage_messages=True)
    async def create(self, interaction: discord.Interaction, 質問: app_commands.Range[str, 1, 200],
                     選択肢: app_commands.Range[str, 3, 800], 締切分: app_commands.Range[int, 1, MAX_POLL_MINUTES] | None = None,
                     複数選択: bool = False, 匿名: bool = True) -> None:
        options = [o.strip() for o in 選択肢.split("|") if o.strip()]
        if not 2 <= len(options) <= MAX_OPTIONS:
            await interaction.response.send_message(f"選択肢は2〜{MAX_OPTIONS}件で指定してください。", ephemeral=True)
            return
        if len(set(options)) != len(options):
            await interaction.response.send_message("同じ選択肢が重複しています。", ephemeral=True)
            return
        channel = interaction.channel
        assert interaction.guild_id is not None and channel is not None
        if not isinstance(channel, discord.abc.Messageable):
            return
        closes = time.time() + 締切分 * 60 if 締切分 else None
        poll_id = self.bot.store.create_poll(interaction.guild_id, channel.id, 質問, options,
                                             複数選択, 匿名, closes, interaction.user.id)
        poll = self.bot.store.get_poll(poll_id)
        view = discord.ui.View(timeout=None)
        view.add_item(PollSelect(poll_id, options, 複数選択))
        msg = await channel.send(embed=build_poll_embed(self.bot.store, poll), view=view)
        self.bot.store.set_poll_message(poll_id, msg.id)
        if closes:
            self.bot.scheduler.add("poll_close", interaction.guild_id, closes, {"poll_id": poll_id})
        await interaction.response.send_message(f"投票を作成しました（#{poll_id}）。", ephemeral=True)

    @投票.command(name="結果", description="投票の結果を表示します（記名投票は投票者も表示）")
    @app_commands.describe(番号="投票の番号（投稿時に表示）")
    async def result(self, interaction: discord.Interaction, 番号: int) -> None:
        poll = self.bot.store.get_poll(番号)
        if poll is None or poll["guild_id"] != interaction.guild_id:
            await interaction.response.send_message("その投票は見つかりません。", ephemeral=True)
            return
        embed = build_poll_embed(self.bot.store, poll)
        if not poll["anonymous"]:
            options: list[str] = json.loads(poll["options"])
            votes = self.bot.store.poll_votes(poll["id"])
            for i, opt in enumerate(options):
                voters = [f"<@{uid}>" for uid, chs in votes.items() if i in chs]
                if voters:
                    embed.add_field(name=opt[:200], value=" ".join(voters[:30])[:1000], inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @投票.command(name="締切", description="投票を今すぐ締め切ります")
    @app_commands.describe(番号="投票の番号")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def close_now(self, interaction: discord.Interaction, 番号: int) -> None:
        poll = self.bot.store.get_poll(番号)
        if poll is None or poll["guild_id"] != interaction.guild_id or poll["status"] != "open":
            await interaction.response.send_message("締め切れる投票が見つかりません。", ephemeral=True)
            return
        await self._finish(poll)
        await interaction.response.send_message("締め切りました。", ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(PollsCog(bot))
