"""ロール付与パネル / 管理画面。

- /ロール付与パネル設置（管理者）: 常設パネルを設置。セレクトで付け外し。
- /管理（管理者）: 付与可能ロールの追加・削除。
"""
from __future__ import annotations

import uuid
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

import core as store

PANEL_CUSTOM_ID = "rolepanel:select"
COLOR_PANEL_CUSTOM_ID = "colorpanel:select"
DIST_PANEL_CUSTOM_ID = "distpanel:select"
MAX_ROLES = 25
MAX_DIST_ITEMS = 25
MAX_FILE_BYTES = 25 * 1024 * 1024  # Discordの添付上限に合わせる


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

def configured_color_roles(guild: discord.Guild, cfg: dict) -> list[discord.Role]:
    roles = []
    for rid in cfg.get("color_roles") or []:
        role = guild.get_role(int(rid))
        if role is not None:
            roles.append(role)
    return roles


def compute_color_change(color_role_ids, member_role_ids, selected_id):
    """色ロールの付け替え計算。(追加するID or None, 外すIDリスト) を返す。

    色は1つだけ: 選んだ色以外で持っている色ロールは全部外す。
    selected_id=None は「色を外す」。
    """
    color_ids = list(color_role_ids)
    held = [rid for rid in color_ids if rid in set(member_role_ids)]
    to_remove = [rid for rid in held if rid != selected_id]
    to_add = selected_id if (selected_id is not None
                             and selected_id in color_ids
                             and selected_id not in held) else None
    return to_add, to_remove


def color_emoji(color: discord.Color) -> str:
    """ロールの色に一番近い丸絵文字を返す（パネルの選択肢用）。"""
    if color.value == 0:
        return "⚪"
    r, g, b = color.r, color.g, color.b
    if max(r, g, b) - min(r, g, b) < 30:
        return "⚪" if (r + g + b) / 3 > 128 else "⚫"
    import colorsys
    h, _s, _v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    deg = h * 360
    if deg < 15 or deg >= 345:
        return "🔴"
    if deg < 45:
        return "🟠"
    if deg < 70:
        return "🟡"
    if deg < 160:
        return "🟢"
    if deg < 260:
        return "🔵"
    if deg < 290:
        return "🟣"
    return "🩷"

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
            await redraw_color_panel(bot, guild)
            await redraw_dist_panel(bot, guild)


# ---------------------------------------------------------------- カラーパネル
def color_panel_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    embed = discord.Embed(title="🎨 カラーパネル", color=0xFF9EC7)
    embed.description = (
        "自分の持っているロールの中から、名前の色にしたいものを選べます。\n"
        "下のメニューを押すと、あなたの色付きロールの一覧が表示されます。\n"
        "選んだ色は専用ロールで適用され、別の色を選ぶと自動で付け替わります。")
    return embed


class ColorPanelView(discord.ui.View):
    """常設カラーパネル（timeout=None・固定custom_id）。

    押した人専用の選択画面（ColorPickView）を開くランチャー。
    選択肢は人によって違うため、パネル自体の選択肢は1つだけ。
    """

    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot
        self.select = discord.ui.Select(
            custom_id=COLOR_PANEL_CUSTOM_ID,
            placeholder="自分のロールから色を選ぶ",
            min_values=1, max_values=1,
            options=[discord.SelectOption(
                label="🎨 色を選ぶ", value="open", emoji="🎨")])
        self.select.callback = self._on_open
        self.add_item(self.select)

    async def _on_open(self, interaction: discord.Interaction):
        if interaction.guild is None or not isinstance(
                interaction.user, discord.Member):
            return
        view = ColorPickView(self.bot, interaction.guild, interaction.user)
        if not view.has_colored:
            await interaction.response.send_message(
                "色付きのロールを持っていません", ephemeral=True)
            return
        await interaction.response.send_message(
            "名前の色にしたいロールを選んでください",
            view=view, ephemeral=True)


class ColorPickView(discord.ui.View):
    """押した人専用: 自分の色付きロールから、適用したい色を選ぶ。"""

    def __init__(self, bot: commands.Bot, guild: discord.Guild,
                 member: discord.Member):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild = guild
        self.owner_id = member.id
        cfg = store.guild_config(guild.id)
        managed_ids = {int(r) for r in cfg.get("color_roles") or []}
        options = [discord.SelectOption(
            label="色を外す（通常の表示に戻す）", value="none", emoji="⬜")]
        for role in member.roles:
            if role.is_default() or role.id in managed_ids:
                continue
            if role.color is None or role.color.value == 0:
                continue
            options.append(discord.SelectOption(
                label=role.name, value=str(role.id),
                emoji=color_emoji(role.color),
                description=f"#{role.color.value:06X}"))
        self.has_colored = len(options) > 1
        self.select = discord.ui.Select(
            placeholder="色にしたいロールを選ぶ",
            min_values=1, max_values=1, options=options[:25])
        self.select.callback = self._on_pick
        self.add_item(self.select)

    async def _on_pick(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "開いた本人だけが選べます", ephemeral=True)
            return
        guild = self.guild
        cfg = store.guild_config(guild.id)
        raw = (interaction.data.get("values") or ["none"])[0]
        managed = configured_color_roles(guild, cfg)
        managed_ids = [r.id for r in managed]
        member = interaction.user
        if raw == "none":
            _a, to_remove = compute_color_change(
                managed_ids, [r.id for r in member.roles], None)
            if not to_remove:
                await interaction.response.send_message(
                    "変更はありませんでした", ephemeral=True)
                return
            try:
                await member.remove_roles(
                    *[guild.get_role(i) for i in to_remove],
                    reason="カラーパネル")
            except discord.Forbidden:
                await interaction.response.send_message(
                    "❌ 色を外せませんでした。BOTの権限を確認してください",
                    ephemeral=True)
                return
            await interaction.response.send_message(
                "🎨 色を外しました", ephemeral=True)
            return
        try:
            source = guild.get_role(int(raw))
        except (TypeError, ValueError):
            source = None
        if source is None or source.color is None or source.color.value == 0:
            await interaction.response.send_message(
                "❌ そのロールは見つからないか、色がありません", ephemeral=True)
            return
        hexv = source.color.value
        target = None
        for r in managed:
            if r.color is not None and r.color.value == hexv:
                target = r
                break
        if target is None:
            try:
                target = await guild.create_role(
                    name=f"🎨{hexv:06X}", color=discord.Color(hexv),
                    reason="カラーパネル（自分のロールの色を適用）")
            except (discord.Forbidden, discord.HTTPException):
                await interaction.response.send_message(
                    "❌ 色用ロールを作成できませんでした。「ロールの管理」"
                    "権限を確認してください", ephemeral=True)
                return
            try:
                me = guild.me
                if me is not None and me.top_role is not None:
                    await target.edit(
                        position=max(1, me.top_role.position - 1))
            except Exception:
                pass
            current = [int(r) for r in cfg.get("color_roles") or []]
            if target.id not in current:
                current.append(target.id)
                store.set_guild_config(guild.id, color_roles=current)
            managed_ids.append(target.id)
        to_add, to_remove = compute_color_change(
            managed_ids, [r.id for r in member.roles], target.id)
        try:
            if to_remove:
                await member.remove_roles(
                    *[guild.get_role(i) for i in to_remove],
                    reason="カラーパネル")
            if to_add is not None:
                await member.add_roles(
                    guild.get_role(to_add), reason="カラーパネル")
        except discord.Forbidden:
            await interaction.response.send_message(
                "❌ 色を変更できませんでした。BOTのロールが色用ロールより"
                "上にあるか、「ロールの管理」権限があるか確認してください",
                ephemeral=True)
            return
        note = f"🎨 {source.mention} の色を適用しました"
        higher = [r for r in member.roles
                  if r.color is not None and r.color.value
                  and r.id != target.id and r.position > target.position]
        if higher:
            note += ("\n（より上位の色付きロールがあるため、そちらの色が"
                     "優先される場合があります）")
        await interaction.response.send_message(note, ephemeral=True)

async def redraw_color_panel(bot: commands.Bot, guild: discord.Guild) -> None:
    """設置済みカラーパネルを最新の設定で描き直す。"""
    cfg = store.guild_config(guild.id)
    ch_id = int(cfg.get("color_panel_channel") or 0)
    msg_id = int(cfg.get("color_panel_message") or 0)
    if not ch_id or not msg_id:
        return
    channel = guild.get_channel(ch_id)
    if channel is None:
        return
    try:
        msg = await channel.fetch_message(msg_id)
    except Exception:
        return
    try:
        await msg.edit(embed=color_panel_embed(guild, cfg),
                       view=ColorPanelView(bot))
    except Exception:
        pass


# ---------------------------------------------------------------- 配布パネル
DIST_DIR = store.BASE_DIR / "dist_files"


def dist_items(cfg: dict) -> list[dict]:
    items = cfg.get("dist_items") or []
    return [it for it in items if isinstance(it, dict) and it.get("id")]


def find_dist_item(cfg: dict, item_id: str) -> dict | None:
    for it in dist_items(cfg):
        if str(it.get("id")) == str(item_id):
            return it
    return None


def human_size(num: int) -> str:
    if num >= 1024 * 1024:
        return f"{num / 1024 / 1024:.1f}MB"
    if num >= 1024:
        return f"{num / 1024:.0f}KB"
    return f"{num}B"


def dist_panel_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    items = dist_items(cfg)
    embed = discord.Embed(title="📦 ソースコード配布", color=0x2ECC71)
    lines = ["受け取りたいソースコードを下のメニューから選択してください。",
             "選ぶとDMにファイルが送られます。", ""]
    if items:
        for it in items:
            lines.append(f"**{it.get('name', '名称未設定')}**")
            if it.get("desc"):
                lines.append(str(it["desc"])[:200])
            lines.append(
                f"ファイル: {it.get('original', '')}"
                f"（{human_size(int(it.get('size') or 0))}）")
            lines.append("")
    else:
        lines.append("（配布物はまだ登録されていません）")
    embed.description = "\n".join(lines).strip()[:4000]
    return embed


def dist_dm_embed(item: dict) -> discord.Embed:
    embed = discord.Embed(title=f"📦 {item.get('name', '配布物')}",
                          color=0x2ECC71)
    if item.get("desc"):
        embed.description = str(item["desc"])[:2000]
    embed.add_field(
        name="ファイル",
        value=f"{item.get('original', '')}"
              f"（{human_size(int(item.get('size') or 0))}）",
        inline=False)
    return embed


class DistPanelView(discord.ui.View):
    """常設の配布パネル（timeout=None・固定custom_id）。

    セレクトで選んだ配布物のファイルを、その人のDMに送る。ボタンはなし。
    """

    def __init__(self, bot: commands.Bot, items: list[dict] | None = None):
        super().__init__(timeout=None)
        self.bot = bot
        if items:
            self.select = discord.ui.Select(
                custom_id=DIST_PANEL_CUSTOM_ID,
                placeholder="ソースコードを選択",
                min_values=1, max_values=1,
                options=[discord.SelectOption(
                    label=str(it.get("name", "名称未設定"))[:100],
                    value=str(it["id"]), emoji="📦",
                    description=(str(it.get("desc")
                                     or it.get("original") or ""))[:100]
                    or None)
                    for it in items[:MAX_DIST_ITEMS]])
        else:
            self.select = discord.ui.Select(
                custom_id=DIST_PANEL_CUSTOM_ID,
                placeholder="配布物がまだ登録されていません",
                min_values=1, max_values=1, disabled=True,
                options=[discord.SelectOption(label="未登録", value="none")])
        self.select.callback = self._on_select
        self.add_item(self.select)

    async def _on_select(self, interaction: discord.Interaction):
        if interaction.guild is None:
            return
        await interaction.response.defer(ephemeral=True)
        cfg = store.guild_config(interaction.guild.id)
        item = find_dist_item(cfg, (interaction.data.get("values")
                                    or [""])[0])
        if item is None:
            await interaction.followup.send(
                "❌ その配布物は見つかりませんでした", ephemeral=True)
            return
        path = DIST_DIR / str(item.get("file", ""))
        if not path.is_file():
            await interaction.followup.send(
                "❌ ファイルが見つかりませんでした（管理者に連絡してください）",
                ephemeral=True)
            return
        try:
            dm = await interaction.user.create_dm()
            await dm.send(
                embed=dist_dm_embed(item),
                file=discord.File(
                    path, filename=str(item.get("original") or path.name)))
        except discord.Forbidden:
            await interaction.followup.send(
                "❌ DMに送れませんでした。「サーバーのプライバシー設定」で"
                "DMを許可してから、もう一度選んでください", ephemeral=True)
            return
        except discord.HTTPException:
            await interaction.followup.send(
                "❌ 送信に失敗しました（ファイルが大きすぎる可能性があります）",
                ephemeral=True)
            return
        await interaction.followup.send(
            f"📩 「{item.get('name', '配布物')}」をDMに送りました",
            ephemeral=True)


async def redraw_dist_panel(bot: commands.Bot, guild: discord.Guild) -> None:
    """設置済み配布パネルを最新の設定で描き直す。"""
    cfg = store.guild_config(guild.id)
    ch_id = int(cfg.get("dist_panel_channel") or 0)
    msg_id = int(cfg.get("dist_panel_message") or 0)
    if not ch_id or not msg_id:
        return
    channel = guild.get_channel(ch_id)
    if channel is None:
        return
    try:
        msg = await channel.fetch_message(msg_id)
    except Exception:
        return
    try:
        await msg.edit(embed=dist_panel_embed(guild, cfg),
                       view=DistPanelView(bot, dist_items(cfg)))
    except Exception:
        pass

# ---------------------------------------------------------------- 管理画面
def admin_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    roles = configured_roles(guild, cfg)
    embed = discord.Embed(title="🛠 管理", color=0x2ECC71)
    embed.add_field(
        name=f"付与可能ロール（{len(roles)}/{MAX_ROLES}）",
        value=" ".join(r.mention for r in roles) if roles else "なし",
        inline=False)
    color_roles = configured_color_roles(guild, cfg)
    embed.add_field(
        name=f"カラーロール（{len(color_roles)}/{MAX_ROLES}）",
        value=" ".join(r.mention for r in color_roles) if color_roles else "なし",
        inline=False)
    items = dist_items(cfg)
    embed.add_field(
        name=f"配布物（{len(items)}/{MAX_DIST_ITEMS}）",
        value="、".join(str(it.get("name", "")) for it in items)
        if items else "なし",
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
        items = dist_items(cfg)
        if items:
            dist_remove = discord.ui.Select(
                placeholder="配布物を削除…",
                min_values=1, max_values=len(items), row=2,
                options=[discord.SelectOption(
                    label=str(it.get("name", "名称未設定"))[:100],
                    value=str(it["id"])) for it in items])
            dist_remove.callback = self._on_remove_dist
            self.add_item(dist_remove)
            dist_edit = discord.ui.Select(
                placeholder="配布物を編集（名前・説明）…",
                min_values=1, max_values=1, row=3,
                options=[discord.SelectOption(
                    label=str(it.get("name", "名称未設定"))[:100],
                    value=str(it["id"])) for it in items])
            dist_edit.callback = self._on_edit_dist
            self.add_item(dist_edit)

    async def _refresh(self, interaction: discord.Interaction, note: str):
        cfg = store.guild_config(self.guild.id)
        try:
            await interaction.response.edit_message(
                content=note, embed=admin_embed(self.guild, cfg),
                view=AdminView(self.bot, self.guild))
        except Exception:
            pass
        await redraw_panel(self.bot, self.guild)
        await redraw_color_panel(self.bot, self.guild)
        await redraw_dist_panel(self.bot, self.guild)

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

    async def _on_remove_dist(self, interaction: discord.Interaction):
        cfg = store.guild_config(self.guild.id)
        remove_ids = set(interaction.data.get("values", []))
        kept = []
        for it in dist_items(cfg):
            if str(it.get("id")) in remove_ids:
                try:
                    (DIST_DIR / str(it.get("file", ""))).unlink(
                        missing_ok=True)
                except Exception:
                    pass
            else:
                kept.append(it)
        store.set_guild_config(self.guild.id, dist_items=kept)
        await self._refresh(
            interaction, f"✅ 配布物を {len(remove_ids)}件 削除しました")

    async def _on_edit_dist(self, interaction: discord.Interaction):
        cfg = store.guild_config(self.guild.id)
        item = find_dist_item(cfg, (interaction.data.get("values")
                                    or [""])[0])
        if item is None:
            await interaction.response.send_message(
                "❌ その配布物は見つかりませんでした", ephemeral=True)
            return
        await interaction.response.send_modal(
            DistEditModal(self.bot, self.guild, item))


class DistEditModal(discord.ui.Modal):
    """配布物の名前と説明を変更する。

    ファイル自体の差し替えはできない（削除して /配布物追加 で登録し直す）。
    """

    def __init__(self, bot: commands.Bot, guild: discord.Guild, item: dict):
        super().__init__(title="配布物の編集")
        self.bot = bot
        self.guild = guild
        self.item_id = str(item.get("id"))
        self.name_input = discord.ui.TextInput(
            label="名前", max_length=100,
            default=str(item.get("name", "")))
        self.desc_input = discord.ui.TextInput(
            label="説明", style=discord.TextStyle.paragraph, required=False,
            max_length=1000, default=str(item.get("desc", "")))
        self.add_item(self.name_input)
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction):
        cfg = store.guild_config(self.guild.id)
        items = dist_items(cfg)
        for it in items:
            if str(it.get("id")) == self.item_id:
                it["name"] = (self.name_input.value.strip()
                              or str(it.get("name", "")))
                it["desc"] = self.desc_input.value.strip()
        store.set_guild_config(self.guild.id, dist_items=items)
        await interaction.response.send_message(
            "✅ 配布物を編集しました", ephemeral=True)
        await redraw_dist_panel(self.bot, self.guild)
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
        name="カラーパネル設置",
        description="カラーパネル（名前の色を選ぶパネル）をこのチャンネルに設置します（管理者）")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def install_color_panel(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "管理者だけが使えます", ephemeral=True)
            return
        cfg = store.guild_config(interaction.guild.id)
        old_ch = int(cfg.get("color_panel_channel") or 0)
        old_msg = int(cfg.get("color_panel_message") or 0)
        if old_ch and old_msg:
            try:
                ch = interaction.guild.get_channel(old_ch)
                if ch is not None:
                    msg = await ch.fetch_message(old_msg)
                    await msg.delete()
            except Exception:
                pass
        msg = await interaction.channel.send(
            embed=color_panel_embed(interaction.guild, cfg),
            view=ColorPanelView(bot))
        store.set_guild_config(interaction.guild.id,
                               color_panel_channel=interaction.channel.id,
                               color_panel_message=msg.id)
        await interaction.response.send_message(
            "✅ カラーパネルを設置しました", ephemeral=True)

    @bot.tree.command(
        name="配布パネル設置",
        description="ソースコード配布パネルをこのチャンネルに設置します（管理者）")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def install_dist_panel(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "管理者だけが使えます", ephemeral=True)
            return
        cfg = store.guild_config(interaction.guild.id)
        old_ch = int(cfg.get("dist_panel_channel") or 0)
        old_msg = int(cfg.get("dist_panel_message") or 0)
        if old_ch and old_msg:
            try:
                ch = interaction.guild.get_channel(old_ch)
                if ch is not None:
                    msg = await ch.fetch_message(old_msg)
                    await msg.delete()
            except Exception:
                pass
        msg = await interaction.channel.send(
            embed=dist_panel_embed(interaction.guild, cfg),
            view=DistPanelView(bot, dist_items(cfg)))
        store.set_guild_config(interaction.guild.id,
                               dist_panel_channel=interaction.channel.id,
                               dist_panel_message=msg.id)
        await interaction.response.send_message(
            "✅ 配布パネルを設置しました", ephemeral=True)

    @bot.tree.command(
        name="配布物追加",
        description="配布物を追加します（ファイル添付・管理者）")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(
        名前="配布物の名前",
        ファイル="配布するファイル（zipなど・25MBまで）",
        説明="配布物の説明（任意）")
    async def add_dist_item(interaction: discord.Interaction,
                            名前: str, ファイル: discord.Attachment,
                            説明: str = ""):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "管理者だけが使えます", ephemeral=True)
            return
        cfg = store.guild_config(interaction.guild.id)
        items = dist_items(cfg)
        if len(items) >= MAX_DIST_ITEMS:
            await interaction.response.send_message(
                f"❌ 配布物は最大{MAX_DIST_ITEMS}件までです", ephemeral=True)
            return
        if ファイル.size > MAX_FILE_BYTES:
            await interaction.response.send_message(
                "❌ ファイルが大きすぎます（25MBまで）", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        item_id = uuid.uuid4().hex[:12]
        ext = Path(ファイル.filename).suffix
        stored = f"{interaction.guild.id}_{item_id}{ext}"
        DIST_DIR.mkdir(parents=True, exist_ok=True)
        await ファイル.save(DIST_DIR / stored)
        items.append({
            "id": item_id,
            "name": 名前.strip() or ファイル.filename,
            "desc": 説明.strip(),
            "file": stored,
            "original": ファイル.filename,
            "size": ファイル.size,
        })
        store.set_guild_config(interaction.guild.id, dist_items=items)
        await redraw_dist_panel(bot, interaction.guild)
        await interaction.followup.send(
            f"✅ 配布物「{名前.strip() or ファイル.filename}」を追加しました",
            ephemeral=True)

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
