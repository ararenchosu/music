"""ロール取得パネルのボタン。

DynamicItem を使うので、パネルごとの登録情報は不要。
custom_id（ops:role:<ロールID>）から毎回ロールを解決するため、Bot を再起動しても
投稿済みのパネルのボタンがそのまま動く。
排他ロールグループ（同じグループは1つだけ）に対応する。
"""
from __future__ import annotations

import logging
import re

import discord

log = logging.getLogger("ops.roles")

MAX_ROLES_PER_PANEL = 25  # Discord のボタン上限（5行 × 5個）


def exclusive_partners(groups: list[list[int]], role_id: int) -> list[int]:
    """role_id と同じ排他グループに属する、他のロールIDを返す。"""
    partners: list[int] = []
    for group in groups:
        if role_id in group:
            partners.extend(rid for rid in group if rid != role_id)
    return partners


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

        bot = interaction.client
        groups = bot.store.get_config(guild.id)["roles"]["groups"]  # type: ignore[attr-defined]

        try:
            if role in member.roles:
                await member.remove_roles(role, reason="ロール取得パネル（解除）")
                msg = f"ロール **{role.name}** を解除しました。"
            else:
                # 排他グループの他ロールを先に外す
                removed = []
                for partner_id in exclusive_partners(groups, role.id):
                    partner = guild.get_role(partner_id)
                    if partner is not None and partner in member.roles:
                        removed.append(partner)
                if removed:
                    await member.remove_roles(*removed, reason="排他ロールグループ")
                await member.add_roles(role, reason="ロール取得パネル（取得）")
                msg = f"ロール **{role.name}** を取得しました。"
                if removed:
                    names = "、".join(r.name for r in removed)
                    msg += f"（排他のため {names} は外れました）"
        except discord.Forbidden:
            msg = "Botに権限が足りないため、変更できませんでした。"
        except discord.HTTPException:
            log.warning("ロール変更に失敗 (role=%s)", self.role_id, exc_info=True)
            msg = "通信エラーのため変更できませんでした。もう一度お試しください。"

        await interaction.response.send_message(msg, ephemeral=True)
