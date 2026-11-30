"""ロール取得パネル。管理者がロールを登録し、パネルを投稿する。"""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from core import OpsBot
from roles import MAX_ROLES_PER_PANEL, RoleToggleButton


class RolesCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot

    ロール = app_commands.Group(
        name="ロール",
        description="ロール取得パネル（管理者向け）",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    @ロール.command(name="追加", description="パネルに載せるロールを登録します")
    @app_commands.describe(ロール="パネルに追加するロール")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def add(self, interaction: discord.Interaction, ロール: discord.Role) -> None:
        guild_id = interaction.guild_id
        assert guild_id is not None
        config = self.bot.store.get_config(guild_id)
        role_ids: list[int] = config["roles"]["role_ids"]

        if ロール.id in role_ids:
            await interaction.response.send_message("そのロールは既に登録されています。", ephemeral=True)
            return
        if len(role_ids) >= MAX_ROLES_PER_PANEL:
            await interaction.response.send_message(
                f"登録できるロールは {MAX_ROLES_PER_PANEL} 件までです。", ephemeral=True
            )
            return
        if not ロール.is_assignable():
            await interaction.response.send_message(
                "Botがこのロールを付与できません。Botのロールより下に配置してください。",
                ephemeral=True,
            )
            return

        role_ids.append(ロール.id)
        self.bot.store.set_config(guild_id, config)
        await interaction.response.send_message(
            f"ロール **{ロール.name}** を登録しました（{len(role_ids)}/{MAX_ROLES_PER_PANEL}）。",
            ephemeral=True,
        )

    @ロール.command(name="削除", description="パネルから外すロールを選びます")
    @app_commands.describe(ロール="パネルから外すロール")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def remove(self, interaction: discord.Interaction, ロール: discord.Role) -> None:
        guild_id = interaction.guild_id
        assert guild_id is not None
        config = self.bot.store.get_config(guild_id)
        role_ids: list[int] = config["roles"]["role_ids"]

        if ロール.id not in role_ids:
            await interaction.response.send_message("そのロールは登録されていません。", ephemeral=True)
            return

        role_ids.remove(ロール.id)
        self.bot.store.set_config(guild_id, config)
        await interaction.response.send_message(
            f"ロール **{ロール.name}** を登録から外しました。", ephemeral=True
        )

    @ロール.command(name="一覧", description="登録済みのロールを表示します")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def list_roles(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        config = self.bot.store.get_config(guild.id)
        role_ids: list[int] = config["roles"]["role_ids"]

        if not role_ids:
            text = "登録されたロールはありません。`/ロール 追加` で登録してください。"
        else:
            lines = []
            for rid in role_ids:
                role = guild.get_role(rid)
                lines.append(f"・{role.mention if role else f'（削除済み: {rid}）'}")
            text = "\n".join(lines)
        await interaction.response.send_message(text, ephemeral=True)

    @ロール.command(name="パネル", description="現在のチャンネルにロール取得パネルを投稿します")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def panel(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        channel = interaction.channel
        assert guild is not None
        if not isinstance(channel, discord.abc.Messageable):
            return

        config = self.bot.store.get_config(guild.id)
        role_ids: list[int] = config["roles"]["role_ids"]
        if not role_ids:
            await interaction.response.send_message(
                "先に `/ロール 追加` でロールを登録してください。", ephemeral=True
            )
            return

        view = discord.ui.View(timeout=None)
        for rid in role_ids:
            role = guild.get_role(rid)
            if role is None:
                continue  # 削除済みのロールはパネルに載せない
            view.add_item(RoleToggleButton(rid, label=role.name))

        if not view.children:
            await interaction.response.send_message(
                "有効なロールがありません。`/ロール 一覧` で確認してください。", ephemeral=True
            )
            return

        embed = discord.Embed(
            title="🎭 ロール取得",
            description="ボタンを押すとロールを取得、もう一度押すと解除できます。",
            colour=discord.Colour.blurple(),
        )
        await channel.send(embed=embed, view=view)
        await interaction.response.send_message("パネルを投稿しました。", ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(RolesCog(bot))
