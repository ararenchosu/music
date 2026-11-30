"""参加者へのウェルカムメッセージ（SettingsCog で設定）。"""
from __future__ import annotations

import logging

import discord
from discord.ext import commands

from core import OpsBot

log = logging.getLogger("ops.welcome")


class WelcomeCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        welcome = self.bot.store.get_config(guild.id)["welcome"]
        if not welcome["enabled"] or not welcome["channel_id"]:
            return

        channel = guild.get_channel(welcome["channel_id"])
        if not isinstance(channel, discord.TextChannel):
            return

        text = (
            welcome["message"]
            .replace("{user}", member.mention)
            .replace("{server}", guild.name)
        )
        try:
            await channel.send(
                text[:2000],
                allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
            )
        except discord.HTTPException:
            log.warning("ウェルカム送信に失敗 (guild=%s)", guild.id, exc_info=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(WelcomeCog(bot))
