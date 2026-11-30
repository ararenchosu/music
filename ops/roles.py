"""ロール取得パネルのボタン。

DynamicItem を使うので、パネルごとの登録情報は不要。
custom_id（ops:role:<ロールID>）から毎回ロールを解決するため、Bot を再起動しても
既に投稿済みのパネルのボタンがそのまま動く。
"""
from __future__ import annotations

import logging
import re

import discord

log = logging.getLogger("ops.roles")

MAX_ROLES_PER_PANEL = 25  # Discord のボタン上限（5行 × 5個）


class RoleToggleButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ops:role:(?P<role_id>[0-9]+)",
):
    def __init__(self, role_id: int, label: str = "ロール") -> None:
        super().__init__(
            discord.ui.Button(
                label=label[:80],
                style=discord.ButtonStyle.secondary,
                custom_id=f"ops:role:{role_id}",
            )
        )
        self.role_id = role_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> RoleToggleButton:
        return cls(int(match["role_id"]), label=item.label or "ロール")

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return

        role = guild.get_role(self.role_id)
        if role is None:
            await interaction.response.send_message(
                "このロールは既に削除されています。パネルを作り直してください。", ephemeral=True
            )
            return
        if not role.is_assignable():
            await interaction.response.send_message(
                "Botがこのロールを操作できません（Botのロールより上にあるか、権限を確認してください）。",
                ephemeral=True,
            )
            return

        try:
            if role in member.roles:
                await member.remove_roles(role, reason="ロール取得パネル（解除）")
                msg = f"ロール **{role.name}** を解除しました。"
            else:
                await member.add_roles(role, reason="ロール取得パネル（取得）")
                msg = f"ロール **{role.name}** を取得しました。"
        except discord.Forbidden:
            msg = "Botに権限が足りないため、変更できませんでした。"
        except discord.HTTPException:
            log.warning("ロール変更に失敗 (role=%s)", self.role_id, exc_info=True)
            msg = "通信エラーのため変更できませんでした。もう一度お試しください。"

        await interaction.response.send_message(msg, ephemeral=True)
