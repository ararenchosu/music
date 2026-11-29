"""ロール付与パネル / 管理画面。

- /ロール付与パネル設置（管理者）: 常設パネルを設置。セレクトで付け外し。
- /管理（管理者）: 付与可能ロールの追加・削除。
"""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

import core as store

PANEL_CUSTOM_ID = "rolepanel:select"
MAX_ROLES = 25


# ---------------------------------------------------------------- 純粋ロジック
def compute_role_changes(configured_ids, member_role_ids, selected_ids):
    """付け外しの計算。(追加するID, 外すID) を返す。

    選んだロールのうち、持っていないものは追加、持っているものは解除。
    """
    configured = set(configured_ids)
    selected = set(selected_ids) & configured
    held = configured & set(member_role_ids)
    return sorted(selected - held), sorted(selected & held)


def configured_roles(guild: discord.Guild, cfg: dict) -> list[discord.Role]:
    roles = []
    for rid in cfg.get("roles") or []:
        role = guild.get_role(int(rid))
        if role is not None:
            roles.append(role)
    return roles


# ---------------------------------------------------------------- ロール付与パネル
def panel_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    roles = configured_roles(guild, cfg)
    embed = discord.Embed(title="🎭 ロール付与パネル", color=0x7C5CFF)
    lines = ["欲しいロールを選ぶと、その場で付け外しできます。",
             "持っているロールを選ぶと外れ、持っていないロールを選ぶと付きます。",
             "", "**付与できるロール**"]
    if roles:
        lines.append(" ".join(r.mention for r in roles))
    else:
        lines.append("（まだ登録されていません。管理者は /管理 から追加してください）")
    embed.description = "\n".join(lines)
    return embed


class RolePanelView(discord.ui.View):
    """常設のロール付与パネル（timeout=None・固定custom_id）。

    サーバーごとに選択肢が違うため、実データは常に interaction と
    保存済み設定から読む（ビューの選択肢自体には依存しない）。
    """

    def __init__(self, bot: commands.Bot,
                 roles: list[discord.Role] | None = None):
        super().__init__(timeout=None)
        self.bot = bot
        if roles:
            options = [discord.SelectOption(label=r.name, value=str(r.id),
                                            emoji="🎭")
                       for r in roles[:MAX_ROLES]]
            self.select = discord.ui.Select(
                custom_id=PANEL_CUSTOM_ID,
                placeholder="ロールを選ぶ（付け外し・複数OK）",
                min_values=1, max_values=len(options), options=options)
        else:
            self.select = discord.ui.Select(
                custom_id=PANEL_CUSTOM_ID,
                placeholder="ロール未設定（/管理 から追加してください）",
                min_values=1, max_values=1, disabled=True,
                options=[discord.SelectOption(label="未設定", value="none")])
        self.select.callback = self._on_select
        self.add_item(self.select)

    async def _on_select(self, interaction: discord.Interaction):
        if interaction.guild is None or not isinstance(
                interaction.user, discord.Member):
            return
        cfg = store.guild_config(interaction.guild.id)
        configured = [r.id for r in configured_roles(interaction.guild, cfg)]
        try:
            selected = [int(v) for v in interaction.data.get("values", [])]
        except (TypeError, ValueError):
            selected = []
        add_ids, remove_ids = compute_role_changes(
            configured, [r.id for r in interaction.user.roles], selected)
        if not add_ids and not remove_ids:
            await interaction.response.send_message(
                "変更はありませんでした", ephemeral=True)
            return
        guild = interaction.guild
        try:
            if add_ids:
                await interaction.user.add_roles(
                    *[guild.get_role(i) for i in add_ids],
                    reason="ロール付与パネル")
            if remove_ids:
                await interaction.user.remove_roles(
                    *[guild.get_role(i) for i in remove_ids],
                    reason="ロール付与パネル")
        except discord.Forbidden:
            await interaction.response.send_message(
                "❌ ロールを付け外しできませんでした。BOTのロールが対象ロールより"
                "上にあるか、「ロールの管理」権限があるか確認してください",
                ephemeral=True)
            return
        parts = []
        if add_ids:
            parts.append("付けたロール: " + " ".join(
                guild.get_role(i).mention for i in add_ids))
        if remove_ids:
            parts.append("外したロール: " + " ".join(
                guild.get_role(i).mention for i in remove_ids))
        await interaction.response.send_message(
            "✅ " + "\n".join(parts), ephemeral=True)


async def redraw_panel(bot: commands.Bot, guild: discord.Guild) -> None:
    """設置済みパネルを最新の設定で描き直す。"""
    cfg = store.guild_config(guild.id)
    ch_id = int(cfg.get("panel_channel") or 0)
    msg_id = int(cfg.get("panel_message") or 0)
    if not ch_id or not msg_id:
        return
    channel = guild.get_channel(ch_id)
    if channel is None:
        return
    try:
        msg = await channel.fetch_message(msg_id)
    except Exception:
        return
    roles = configured_roles(guild, cfg)
    try:
        await msg.edit(embed=panel_embed(guild, cfg),
                       view=RolePanelView(bot, roles))
    except Exception:
        pass


async def redraw_all_panels(bot: commands.Bot) -> None:
    for gid in list(store.data()["guilds"].keys()):
        guild = bot.get_guild(int(gid))
        if guild is not None:
            await redraw_panel(bot, guild)


# ---------------------------------------------------------------- 管理画面
def admin_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    roles = configured_roles(guild, cfg)
    embed = discord.Embed(title="🛠 管理", color=0x2ECC71)
    embed.add_field(
        name=f"付与可能ロール（{len(roles)}/{MAX_ROLES}）",
        value=" ".join(r.mention for r in roles) if roles else "なし",
        inline=False)
    embed.set_footer(text="下のセレクトメニューから変更できます")
    return embed


class AdminView(discord.ui.View):
    """管理者専用の設定画面。すべてセレクトメニュー式。"""

    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild
        cfg = store.guild_config(guild.id)

        add = discord.ui.RoleSelect(
            placeholder="付与可能ロールを追加…",
            min_values=1, max_values=MAX_ROLES, row=0)
        add.callback = self._on_add_roles
        self.add_item(add)

        roles = configured_roles(guild, cfg)
        if roles:
            remove = discord.ui.Select(
                placeholder="付与可能ロールを削除…",
                min_values=1, max_values=len(roles), row=1,
                options=[discord.SelectOption(label=r.name, value=str(r.id))
                         for r in roles])
            remove.callback = self._on_remove_roles
            self.add_item(remove)

    async def _refresh(self, interaction: discord.Interaction, note: str):
        cfg = store.guild_config(self.guild.id)
        try:
            await interaction.response.edit_message(
                content=note, embed=admin_embed(self.guild, cfg),
                view=AdminView(self.bot, self.guild))
        except Exception:
            pass
        await redraw_panel(self.bot, self.guild)

    async def _on_add_roles(self, interaction: discord.Interaction):
        cfg = store.guild_config(self.guild.id)
        current = [int(r) for r in cfg.get("roles") or []]
        added, skipped = [], []
        roles = []
        for v in interaction.data.get("values", []):
            role = self.guild.get_role(int(v))
            if role is not None:
                roles.append(role)
        for role in roles:
            if role.is_default() or role.managed:
                skipped.append(role.name)
            elif role.id not in current and len(current) < MAX_ROLES:
                current.append(role.id)
                added.append(role.name)
            elif role.id in current:
                skipped.append(role.name + "（登録済み）")
            else:
                skipped.append(role.name + "（上限25）")
        store.set_guild_config(self.guild.id, roles=current)
        note = "✅ 追加しました: " + "、".join(added) if added else "変更なし"
        if skipped:
            note += "\nスキップ: " + "、".join(skipped)
        await self._refresh(interaction, note)

    async def _on_remove_roles(self, interaction: discord.Interaction):
        cfg = store.guild_config(self.guild.id)
        remove_ids = {int(v) for v in interaction.data.get("values", [])}
        current = [int(r) for r in cfg.get("roles") or []
                   if int(r) not in remove_ids]
        store.set_guild_config(self.guild.id, roles=current)
        await self._refresh(interaction,
                            f"✅ {len(remove_ids)}件のロールを削除しました")


# ---------------------------------------------------------------- コマンド登録
def setup(bot: commands.Bot) -> None:
    @bot.tree.command(
        name="ロール付与パネル設置",
        description="ロール付与パネルをこのチャンネルに設置します（管理者）")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def install_panel(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "管理者だけが使えます", ephemeral=True)
            return
        cfg = store.guild_config(interaction.guild.id)
        # 既存パネルがあれば消して引っ越す
        old_ch = int(cfg.get("panel_channel") or 0)
        old_msg = int(cfg.get("panel_message") or 0)
        if old_ch and old_msg:
            try:
                ch = interaction.guild.get_channel(old_ch)
                if ch is not None:
                    msg = await ch.fetch_message(old_msg)
                    await msg.delete()
            except Exception:
                pass
        roles = configured_roles(interaction.guild, cfg)
        msg = await interaction.channel.send(
            embed=panel_embed(interaction.guild, cfg),
            view=RolePanelView(bot, roles))
        store.set_guild_config(interaction.guild.id,
                               panel_channel=interaction.channel.id,
                               panel_message=msg.id)
        await interaction.response.send_message(
            "✅ ロール付与パネルを設置しました", ephemeral=True)

    @bot.tree.command(
        name="管理",
        description="付与可能ロールの追加・削除（管理者）")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def manage(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "管理者だけが使えます", ephemeral=True)
            return
        cfg = store.guild_config(interaction.guild.id)
        await interaction.response.send_message(
            embed=admin_embed(interaction.guild, cfg),
            view=AdminView(bot, interaction.guild), ephemeral=True)
