"""レベル：発言でXPが貯まり、レベルアップ時に報酬ロールを付与する。"""
from __future__ import annotations

import random
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from services.levels import level_of, xp_for_level

if TYPE_CHECKING:
    from core import OpsBot

XP_COOLDOWN_S = 60
XP_MIN, XP_MAX = 15, 25


class LevelsCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self._last_xp: dict[tuple[int, int], float] = {}

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or not isinstance(message.author, discord.Member):
            return
        if not self.bot.feature_enabled(message.guild.id, "levels"):
            return
        key = (message.guild.id, message.author.id)
        now = time.time()
        if now - self._last_xp.get(key, 0.0) < XP_COOLDOWN_S:
            return  # 連投でXPを稼げないよう、一定時間に一度だけ加算する
        self._last_xp[key] = now
        if len(self._last_xp) > 50_000:  # 古い記録を掃除（メモリ保護）
            self._last_xp = {k: v for k, v in self._last_xp.items() if now - v < XP_COOLDOWN_S}

        before, after = self.bot.store.add_xp(message.guild.id, message.author.id,
                                              random.randint(XP_MIN, XP_MAX))
        old_level, new_level = level_of(before), level_of(after)
        if new_level > old_level:
            await self._level_up(message, new_level)

    async def _level_up(self, message: discord.Message, level: int) -> None:
        guild = message.guild
        assert guild is not None
        rewards: dict[str, int] = self.bot.store.get_config(guild.id)["levels"]["rewards"]
        reward_id = rewards.get(str(level))
        reward_text = ""
        if reward_id:
            role = guild.get_role(int(reward_id))
            if role is not None and role.is_assignable():
                try:
                    await message.author.add_roles(role, reason=f"レベル {level} 報酬")  # type: ignore[union-attr]
                    reward_text = f"（報酬: {role.name}）"
                except discord.HTTPException:
                    pass
        try:
            await message.channel.send(
                f"🎉 {message.author.mention} がレベル **{level}** になりました！{reward_text}",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
        except discord.HTTPException:
            pass

    @app_commands.command(name="レベル", description="レベルと次のレベルまでの進捗を表示します")
    @app_commands.describe(ユーザー="確認する相手（省略で自分）")
    @app_commands.guild_only()
    async def level(self, interaction: discord.Interaction, ユーザー: discord.Member | None = None) -> None:
        assert interaction.guild_id is not None
        target = ユーザー or interaction.user
        xp = self.bot.store.get_xp(interaction.guild_id, target.id)
        lv = level_of(xp)
        floor_xp, next_xp = xp_for_level(lv), xp_for_level(lv + 1)
        ratio = (xp - floor_xp) / (next_xp - floor_xp)
        bar = "█" * int(ratio * 10) + "░" * (10 - int(ratio * 10))
        embed = discord.Embed(title=f"🏅 {target.display_name} のレベル", colour=discord.Colour.gold())
        embed.add_field(name="レベル", value=str(lv))
        embed.add_field(name="XP", value=f"{xp:,}（次まで {next_xp - xp:,}）")
        embed.add_field(name="進捗", value=bar, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="レベルランキング", description="XPの多い順に上位10人を表示します")
    @app_commands.guild_only()
    async def ranking(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        rows = self.bot.store.level_ranking(interaction.guild_id, 10)
        if not rows:
            await interaction.response.send_message("まだデータがありません。", ephemeral=True)
            return
        lines = [f"{i}. <@{uid}> Lv.{level_of(xp)}（{xp:,} XP）" for i, (uid, xp) in enumerate(rows, 1)]
        await interaction.response.send_message("\n".join(lines), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    レベル報酬 = app_commands.Group(name="レベル報酬", description="レベルごとの報酬ロール（管理者）", guild_only=True,
                                 default_permissions=discord.Permissions(manage_roles=True))

    @レベル報酬.command(name="設定", description="このレベルに到達したら付与するロールを設定します（ロール未指定で解除）")
    @app_commands.describe(レベル="対象のレベル（1〜200）", ロール="付与するロール")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def set_reward(self, interaction: discord.Interaction, レベル: app_commands.Range[int, 1, 200],
                         ロール: discord.Role | None = None) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        rewards: dict[str, int] = cfg["levels"]["rewards"]
        if ロール is None:
            rewards.pop(str(レベル), None)
            text = f"レベル {レベル} の報酬を解除しました。"
        else:
            if not ロール.is_assignable():
                await interaction.response.send_message("Botがこのロールを付与できません。", ephemeral=True)
                return
            rewards[str(レベル)] = ロール.id
            text = f"レベル {レベル} で {ロール.name} を付与します。"
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(text, ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(LevelsCog(bot))
