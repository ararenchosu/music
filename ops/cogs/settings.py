"""サーバー設定（管理者）と /ヘルプ。"""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from core import OpsBot

MAX_WELCOME_LEN = 500


class SettingsCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot

    設定 = app_commands.Group(
        name="設定",
        description="サーバー設定（管理者向け）",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @設定.command(name="ウェルカム", description="参加者へのウェルカムメッセージを設定します")
    @app_commands.describe(
        有効="ウェルカムメッセージを送るかどうか",
        チャンネル="送信先のテキストチャンネル（有効時は必須）",
        メッセージ="{user}=参加者のメンション、{server}=サーバー名",
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def welcome(
        self,
        interaction: discord.Interaction,
        有効: bool,
        チャンネル: discord.TextChannel | None = None,
        メッセージ: app_commands.Range[str, 1, MAX_WELCOME_LEN] | None = None,
    ) -> None:
        guild_id = interaction.guild_id
        assert guild_id is not None
        config = self.bot.store.get_config(guild_id)
        welcome = config["welcome"]

        if 有効 and チャンネル is None and welcome["channel_id"] == 0:
            await interaction.response.send_message(
                "有効にする場合は送信先のチャンネルを指定してください。", ephemeral=True
            )
            return

        welcome["enabled"] = 有効
        if チャンネル is not None:
            welcome["channel_id"] = チャンネル.id
        if メッセージ is not None:
            welcome["message"] = メッセージ
        self.bot.store.set_config(guild_id, config)

        status = "有効" if welcome["enabled"] else "無効"
        await interaction.response.send_message(
            f"ウェルカムメッセージを **{status}** にしました。", ephemeral=True
        )

    @設定.command(name="状態", description="現在のサーバー設定を表示します")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def status(self, interaction: discord.Interaction) -> None:
        guild_id = interaction.guild_id
        assert guild_id is not None
        config = self.bot.store.get_config(guild_id)
        welcome = config["welcome"]
        roles = config["roles"]["role_ids"]

        channel_text = f"<#{welcome['channel_id']}>" if welcome["channel_id"] else "未設定"
        embed = discord.Embed(title="⚙️ サーバー設定", colour=discord.Colour.blurple())
        embed.add_field(
            name="ウェルカム",
            value=(
                f"状態: {'有効' if welcome['enabled'] else '無効'}\n"
                f"チャンネル: {channel_text}\n"
                f"メッセージ: {welcome['message']}"
            ),
            inline=False,
        )
        embed.add_field(name="ロール取得パネル", value=f"登録ロール: {len(roles)} 件", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="ヘルプ", description="使える機能の一覧を表示します")
    @app_commands.guild_only()
    async def help(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="📖 機能一覧",
            description="管理者向けの設定は `/設定` から行えます。",
            colour=discord.Colour.blurple(),
        )
        embed.add_field(
            name="⏰ リマインダー",
            value="`/リマインド 時間 内容`（例: `10分` `2時間` `1日`）\n`/リマインド一覧`　`/リマインド取消`",
            inline=False,
        )
        embed.add_field(
            name="🎭 ロール取得",
            value="`/ロール パネル`（管理者）で、ボタンからロールを取得・解除できるパネルを投稿",
            inline=False,
        )
        embed.add_field(
            name="👋 ウェルカム",
            value="新しく参加した人にメッセージを送ります（`/設定 ウェルカム`で設定）",
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(SettingsCog(bot))
