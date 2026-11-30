"""ウェルカム・ルール同意（認証ロール）・自己紹介フォーム・未同意者への通知。"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

if TYPE_CHECKING:
    from core import OpsBot

log = logging.getLogger("ops.welcome")

MAX_RULES_LEN = 3000


class IntroModal(discord.ui.Modal, title="自己紹介"):
    name = discord.ui.TextInput(label="名前・呼び名", max_length=32)
    about = discord.ui.TextInput(
        label="自己紹介（好きなこと・よく遊ぶゲームなど）",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )

    def __init__(self, intro_channel_id: int) -> None:
        super().__init__()
        self.intro_channel_id = intro_channel_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        channel = interaction.guild.get_channel(self.intro_channel_id) if interaction.guild else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("自己紹介の投稿先が見つかりません。", ephemeral=True)
            return
        embed = discord.Embed(title=f"👋 {self.name.value}", colour=discord.Colour.green())
        embed.add_field(name="自己紹介", value=self.about.value or "（未記入）", inline=False)
        embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
        await channel.send(
            content=interaction.user.mention,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(users=False),
        )
        await interaction.response.send_message("自己紹介を投稿しました。ようこそ！", ephemeral=True)


class AgreeButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ops:agree",
):
    def __init__(self) -> None:
        super().__init__(
            discord.ui.Button(
                label="ルールに同意する",
                style=discord.ButtonStyle.success,
                emoji="✅",
                custom_id="ops:agree",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):  # type: ignore[no-untyped-def]
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return
        cfg = interaction.client.store.get_config(guild.id)  # type: ignore[attr-defined]
        verify_id = cfg["welcome"]["verify_role_id"]
        verify_role = guild.get_role(verify_id) if verify_id else None
        if verify_role is None:
            await interaction.response.send_message("認証ロールが設定されていません。", ephemeral=True)
            return
        if verify_role in member.roles:
            await interaction.response.send_message("既に同意済みです。", ephemeral=True)
            return
        try:
            await member.add_roles(verify_role, reason="ルール同意")
        except discord.Forbidden:
            await interaction.response.send_message("Botに権限が足りず、ロールを付与できませんでした。", ephemeral=True)
            return

        intro_id = cfg["welcome"]["intro_channel_id"]
        if intro_id:
            await interaction.response.send_modal(IntroModal(intro_id))
        else:
            await interaction.response.send_message("ルールに同意しました。ようこそ！", ephemeral=True)


class WelcomeCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self.bot.scheduler.register("nag", self._on_nag)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        if not self.bot.feature_enabled(guild.id, "welcome"):
            return
        cfg = self.bot.store.peek_config(guild.id)
        welcome = cfg["welcome"]
        if not welcome["channel_id"]:
            return
        channel = guild.get_channel(welcome["channel_id"])
        if not isinstance(channel, discord.TextChannel):
            return

        text = welcome["message"].replace("{user}", member.mention).replace("{server}", guild.name)
        try:
            await channel.send(
                text[:2000],
                allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
            )
        except discord.HTTPException:
            log.warning("ウェルカム送信に失敗 (guild=%s)", guild.id, exc_info=True)

        # 認証ロールがあるサーバーは、一定時間たっても未同意なら通知する
        if welcome["verify_role_id"]:
            import time
            self.bot.scheduler.add(
                "nag", guild.id, time.time() + int(welcome["nag_hours"]) * 3600,
                {"user_id": member.id, "channel_id": channel.id},
            )

    async def _on_nag(self, job: dict) -> None:
        guild = self.bot.get_guild(job["guild_id"])
        if guild is None or not self.bot.feature_enabled(guild.id, "welcome"):
            return
        cfg = self.bot.store.get_config(guild.id)
        verify_role = guild.get_role(cfg["welcome"]["verify_role_id"]) if cfg["welcome"]["verify_role_id"] else None
        if verify_role is None:
            return
        try:
            member = guild.get_member(job["user_id"]) or await guild.fetch_member(job["user_id"])
        except discord.HTTPException:
            return  # 既に退出している
        if verify_role in member.roles:
            return
        channel = guild.get_channel(job["channel_id"])
        if isinstance(channel, discord.TextChannel):
            await channel.send(
                f"{member.mention} さん、まだルールへの同意が完了していないようです。`/ルール パネル` のボタンから同意をお願いします。",
                allowed_mentions=discord.AllowedMentions(users=True),
            )

    ルール = app_commands.Group(
        name="ルール",
        description="ルール同意パネル（管理者向け）",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    @ルール.command(name="設定", description="ルール本文と認証ロール、自己紹介の投稿先を設定します")
    @app_commands.describe(
        本文="ルールの本文（改行可）",
        認証ロール="同意後に付与するロール",
        自己紹介チャンネル="同意後に自己紹介フォームを出す場合の投稿先",
        未同意通知時間="参加から何時間後に未同意者へ通知するか（既定24）",
    )
    @app_commands.checks.has_permissions(manage_roles=True)
    async def rules_setup(
        self,
        interaction: discord.Interaction,
        本文: app_commands.Range[str, 1, MAX_RULES_LEN] | None = None,
        認証ロール: discord.Role | None = None,
        自己紹介チャンネル: discord.TextChannel | None = None,
        未同意通知時間: app_commands.Range[int, 1, 168] | None = None,
    ) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        welcome = cfg["welcome"]
        if 本文 is not None:
            welcome["rules_text"] = 本文
        if 認証ロール is not None:
            if not 認証ロール.is_assignable():
                await interaction.response.send_message(
                    "Botがこのロールを付与できません。Botのロールより下に配置してください。", ephemeral=True)
                return
            welcome["verify_role_id"] = 認証ロール.id
        if 自己紹介チャンネル is not None:
            welcome["intro_channel_id"] = 自己紹介チャンネル.id
        if 未同意通知時間 is not None:
            welcome["nag_hours"] = 未同意通知時間
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message("ルール同意の設定を保存しました。", ephemeral=True)

    @ルール.command(name="パネル", description="ルールと同意ボタンを現在のチャンネルに投稿します")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def rules_panel(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        if not cfg["welcome"]["verify_role_id"]:
            await interaction.response.send_message("先に `/ルール 設定` で認証ロールを指定してください。", ephemeral=True)
            return
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        embed = discord.Embed(
            title="📜 サーバールール",
            description=cfg["welcome"]["rules_text"] or "（ルール本文は未設定です）",
            colour=discord.Colour.gold(),
        )
        view = discord.ui.View(timeout=None)
        view.add_item(AgreeButton())
        await interaction.channel.send(embed=embed, view=view)
        await interaction.response.send_message("ルールパネルを投稿しました。", ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(WelcomeCog(bot))

