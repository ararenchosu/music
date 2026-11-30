"""ロール管理：パネル・排他グループ・期間付きロール・一括操作。"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from roles import MAX_ROLES_PER_PANEL, RoleToggleButton

if TYPE_CHECKING:
    from core import OpsBot

log = logging.getLogger("ops.roles")

MAX_EXPIRY_MINUTES = 60 * 24 * 90  # 最長90日


class RolesCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self.bot.scheduler.register("role_expire", self._on_expire)

    ロール = app_commands.Group(
        name="ロール",
        description="ロール取得パネル・排他グループ（管理者向け）",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    # ---------- 登録 ----------

    @ロール.command(name="追加", description="パネルに載せるロールを登録します")
    @app_commands.describe(ロール="パネルに追加するロール")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def add(self, interaction: discord.Interaction, ロール: discord.Role) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        role_ids: list[int] = cfg["roles"]["role_ids"]
        if ロール.id in role_ids:
            await interaction.response.send_message("そのロールは既に登録されています。", ephemeral=True)
            return
        if len(role_ids) >= MAX_ROLES_PER_PANEL:
            await interaction.response.send_message(f"登録できるロールは {MAX_ROLES_PER_PANEL} 件までです。", ephemeral=True)
            return
        if not ロール.is_assignable():
            await interaction.response.send_message(
                "Botがこのロールを付与できません。Botのロールより下に配置してください。", ephemeral=True)
            return
        role_ids.append(ロール.id)
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(
            f"ロール **{ロール.name}** を登録しました（{len(role_ids)}/{MAX_ROLES_PER_PANEL}）。", ephemeral=True)

    @ロール.command(name="削除", description="パネルから外すロールを選びます")
    @app_commands.describe(ロール="パネルから外すロール")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def remove(self, interaction: discord.Interaction, ロール: discord.Role) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        role_ids: list[int] = cfg["roles"]["role_ids"]
        if ロール.id not in role_ids:
            await interaction.response.send_message("そのロールは登録されていません。", ephemeral=True)
            return
        role_ids.remove(ロール.id)
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(f"ロール **{ロール.name}** を登録から外しました。", ephemeral=True)

    @ロール.command(name="一覧", description="登録済みのロールと排他グループを表示します")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def list_roles(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        cfg = self.bot.store.get_config(guild.id)

        def mention(rid: int) -> str:
            role = guild.get_role(rid)
            return role.mention if role else f"（削除済み: {rid}）"

        role_lines = [f"・{mention(rid)}" for rid in cfg["roles"]["role_ids"]] or ["（なし）"]
        group_lines = [
            f"{i}. " + " / ".join(mention(rid) for rid in group)
            for i, group in enumerate(cfg["roles"]["groups"], start=1)
        ] or ["（なし）"]
        embed = discord.Embed(title="🎭 ロール設定", colour=discord.Colour.blurple())
        embed.add_field(name="パネル掲載ロール", value="\n".join(role_lines), inline=False)
        embed.add_field(name="排他グループ（同時に1つだけ）", value="\n".join(group_lines), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @ロール.command(name="排他追加", description="同時に持てないロールのグループを作ります")
    @app_commands.describe(ロール1="対象ロール1", ロール2="対象ロール2", ロール3="対象ロール3（任意）")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def exclusive_add(self, interaction: discord.Interaction, ロール1: discord.Role,
                            ロール2: discord.Role, ロール3: discord.Role | None = None) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        ids = [r.id for r in (ロール1, ロール2, ロール3) if r is not None]
        if len(set(ids)) != len(ids):
            await interaction.response.send_message("同じロールを複数指定できません。", ephemeral=True)
            return
        if len(cfg["roles"]["groups"]) >= 20:
            await interaction.response.send_message("排他グループは20件までです。", ephemeral=True)
            return
        cfg["roles"]["groups"].append(ids)
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(
            f"排他グループを追加しました（{len(cfg['roles']['groups'])}件）。", ephemeral=True)

    @ロール.command(name="排他削除", description="排他グループを番号で削除します（番号は /ロール 一覧）")
    @app_commands.describe(番号="一覧に表示される番号")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def exclusive_remove(self, interaction: discord.Interaction, 番号: app_commands.Range[int, 1, 50]) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        groups = cfg["roles"]["groups"]
        if not 1 <= 番号 <= len(groups):
            await interaction.response.send_message("その番号のグループはありません。", ephemeral=True)
            return
        groups.pop(番号 - 1)
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message("排他グループを削除しました。", ephemeral=True)

    @ロール.command(name="パネル", description="ロール取得パネルを現在のチャンネルに投稿します")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def panel(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        channel = interaction.channel
        assert guild is not None
        if not isinstance(channel, discord.abc.Messageable):
            return
        cfg = self.bot.store.get_config(guild.id)
        role_ids: list[int] = cfg["roles"]["role_ids"]
        if not role_ids:
            await interaction.response.send_message("先に `/ロール 追加` でロールを登録してください。", ephemeral=True)
            return
        view = discord.ui.View(timeout=None)
        for rid in role_ids:
            role = guild.get_role(rid)
            if role is not None:  # 削除済みのロールは載せない
                view.add_item(RoleToggleButton(rid, label=role.name))
        if not view.children:
            await interaction.response.send_message("有効なロールがありません。`/ロール 一覧` で確認してください。", ephemeral=True)
            return
        embed = discord.Embed(
            title="🎭 ロール取得",
            description="ボタンを押すとロールを取得、もう一度押すと解除できます。\n排他グループのロールは同時に1つだけ付きます。",
            colour=discord.Colour.blurple(),
        )
        await channel.send(embed=embed, view=view)
        await interaction.response.send_message("パネルを投稿しました。", ephemeral=True)

    # ---------- 期間付きロール ----------

    @app_commands.command(name="期間ロール", description="指定した時間だけロールを付与し、終わったら自動で外します")
    @app_commands.describe(ユーザー="付与する相手", ロール="付与するロール", 分="付与する時間（分、最長90日）")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_roles=True)
    async def timed_role(self, interaction: discord.Interaction, ユーザー: discord.Member, ロール: discord.Role,
                         分: app_commands.Range[int, 1, MAX_EXPIRY_MINUTES]) -> None:
        assert interaction.guild is not None
        if not ロール.is_assignable():
            await interaction.response.send_message("Botがこのロールを付与できません。", ephemeral=True)
            return
        try:
            await ユーザー.add_roles(ロール, reason=f"期間付与（{分}分）by {interaction.user}")
        except discord.HTTPException:
            await interaction.response.send_message("ロールを付与できませんでした（権限を確認してください）。", ephemeral=True)
            return
        self.bot.scheduler.add(
            "role_expire", interaction.guild.id, time.time() + 分 * 60,
            {"user_id": ユーザー.id, "role_id": ロール.id},
        )
        await interaction.response.send_message(
            f"{ユーザー.mention} に **{ロール.name}** を {分} 分付与しました。", ephemeral=True)
        await self.bot.audit(interaction.guild.id, f"🏷 期間ロール付与: {ユーザー.mention} に {ロール.name}（{分}分）by {interaction.user.mention}")

    async def _on_expire(self, job: dict) -> None:
        guild = self.bot.get_guild(job["guild_id"])
        if guild is None:
            return
        role = guild.get_role(job["role_id"])
        try:
            member = guild.get_member(job["user_id"]) or await guild.fetch_member(job["user_id"])
        except discord.HTTPException:
            return
        if role is None or role not in member.roles:
            return
        try:
            await member.remove_roles(role, reason="期間付きロールの期限切れ")
            await self.bot.audit(guild.id, f"🏷 期間ロール終了: {member.mention} から {role.name} を外しました")
        except discord.HTTPException:
            log.warning("期間ロールの解除に失敗 (guild=%s)", guild.id, exc_info=True)

    # ---------- 一括操作 ----------

    @app_commands.command(name="ロール一括", description="多人数のロールをまとめて付与・剥奪します（管理者）")
    @app_commands.describe(操作="付与するか剥奪するか", 対象="対象の範囲", ロール="操作するロール", 確認="実行するなら True")
    @app_commands.choices(
        操作=[app_commands.Choice(name="付与", value="add"), app_commands.Choice(name="剥奪", value="remove")],
        対象=[app_commands.Choice(name="このロールを持つ人", value="holders"),
              app_commands.Choice(name="サーバーの全員（Bot除く）", value="all")],
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_roles=True)
    async def bulk(self, interaction: discord.Interaction, 操作: app_commands.Choice[str],
                   対象: app_commands.Choice[str], ロール: discord.Role, 確認: bool) -> None:
        guild = interaction.guild
        assert guild is not None
        if not 確認:
            await interaction.response.send_message("確認が False のため実行しませんでした。", ephemeral=True)
            return
        if not ロール.is_assignable():
            await interaction.response.send_message("Botがこのロールを操作できません。", ephemeral=True)
            return
        if 操作.value == "add" and 対象.value == "holders":
            await interaction.response.send_message("「このロールを持つ人」への付与は意味がないため対象外です。", ephemeral=True)
            return
        await interaction.response.send_message(
            f"一括処理を開始しました（{操作.name}: {ロール.name} / {対象.name}）。完了したら運営ログに報告します。",
            ephemeral=True)
        asyncio.create_task(self._run_bulk(guild.id, 操作.value, 対象.value, ロール.id, interaction.user.id),
                            name=f"ops-bulk-{guild.id}")

    async def _run_bulk(self, guild_id: int, op: str, target: str, role_id: int, by_user: int) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        role = guild.get_role(role_id)
        if role is None:
            return
        changed = failed = 0
        # 大規模サーバーでも負荷が一定になるよう、少しずつ間隔をあけて処理する
        async for member in guild.fetch_members(limit=None):
            if member.bot:
                continue
            has = role in member.roles
            if target == "holders" and not has:
                continue
            if op == "add" and has:
                continue
            if op == "remove" and not has:
                continue
            try:
                if op == "add":
                    await member.add_roles(role, reason=f"一括付与 by {by_user}")
                else:
                    await member.remove_roles(role, reason=f"一括剥奪 by {by_user}")
                changed += 1
            except discord.HTTPException:
                failed += 1
            if (changed + failed) % 10 == 0:
                await asyncio.sleep(1.0)
        verb = "付与" if op == "add" else "剥奪"
        await self.bot.audit(
            guild_id,
            f"🏷 一括{verb}が完了: {role.name} を {changed} 人に{verb}（失敗 {failed} 件）by <@{by_user}>",
        )


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(RolesCog(bot))
