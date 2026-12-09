# -*- coding: utf-8 -*-
"""
blacklist.py — 利用停止（ブラックリスト）とサポートリンク

- 製作者専用。製作者は2名（環境変数 MUSIC_OWNER_ID で変更可、カンマ区切り）。
  製作者はブロックされない（サーバー・ユーザーどちらの停止も適用外）。
- data.json のトップレベルキー "blacklist"（{"guilds": {}, "users": {}}）と
  "support_invite_url"（""=未設定）を使う。各エントリは
  {"added_at": ISO JST, "name": 把握している名前 or ""}。
- 実施はチョークポイントで: スラッシュコマンドは tree の interaction_check、
  常設パネルは各 View の interaction_check、チャット受付は
  handle_request_message の先頭で弾く（詳細は core.py / panel.py / airequest.py）。
"""

import os
import re
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

import store

JST = timezone(timedelta(hours=9))

_DEFAULT_CREATOR_IDS = (1546348374922625065, 1256574550901133377)  # 製作者2名


def _read_creator_ids() -> tuple:
    """製作者IDの集合。環境変数 MUSIC_OWNER_ID（カンマ区切りで複数可）が優先。"""
    raw = (os.getenv("MUSIC_OWNER_ID", "") or "").strip()
    if raw:
        ids = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                ids.append(int(part))
            except ValueError:
                print(f"⚠️ MUSIC_OWNER_ID の値が数字ではありません: {part}")
        if ids:
            return tuple(ids)
    return _DEFAULT_CREATOR_IDS


CREATOR_IDS = _read_creator_ids()

BLOCKED_GUILD_MESSAGE = "⛔ このサーバーは利用を停止されています"
BLOCKED_USER_MESSAGE = "⛔ 利用を停止されています"

_INVITE_RE = re.compile(
    r"^https?://(www\.)?(discord\.gg/|discord\.com/invite/)\S+$",
    re.IGNORECASE)


def is_owner(user_id: int | None) -> bool:
    """製作者かどうか（製作者関係のチェックはすべてここを通る）。"""
    return user_id is not None and int(user_id) in CREATOR_IDS


def _now_iso() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def _blacklist() -> dict:
    """blacklist 構造を保証して返す（旧データの欠けもここで補う）。"""
    bl = store.data().get("blacklist")
    if not isinstance(bl, dict):
        bl = {"guilds": {}, "users": {}}
        store.data()["blacklist"] = bl
    for kind in ("guilds", "users"):
        if not isinstance(bl.get(kind), dict):
            bl[kind] = {}
    return bl


# ---------------------------------------------------------------- 判定・操作
def is_blocked_guild(guild_id: int | None) -> bool:
    if guild_id is None:
        return False
    return str(guild_id) in _blacklist()["guilds"]


def is_blocked_user(user_id: int | None) -> bool:
    if user_id is None or is_owner(user_id):
        return False  # 製作者はブロックされない
    return str(user_id) in _blacklist()["users"]


def block_guild(guild_id: int, name: str = "") -> dict:
    entry = {"added_at": _now_iso(), "name": name or ""}
    _blacklist()["guilds"][str(guild_id)] = entry
    store.save_data()
    return entry


def unblock_guild(guild_id: int) -> dict | None:
    entry = _blacklist()["guilds"].pop(str(guild_id), None)
    if entry is not None:
        store.save_data()
    return entry


def block_user(user_id: int, name: str = "") -> dict:
    entry = {"added_at": _now_iso(), "name": name or ""}
    _blacklist()["users"][str(user_id)] = entry
    store.save_data()
    return entry


def unblock_user(user_id: int) -> dict | None:
    entry = _blacklist()["users"].pop(str(user_id), None)
    if entry is not None:
        store.save_data()
    return entry


def list_blacklist() -> dict:
    """{"guilds": {id: entry}, "users": {id: entry}} のコピーを返す。"""
    bl = _blacklist()
    return {"guilds": dict(bl["guilds"]), "users": dict(bl["users"])}


# ---------------------------------------------------------------- サポートリンク
def is_valid_support_url(url: str) -> bool:
    return bool(_INVITE_RE.match((url or "").strip()))


# ---------------------------------------------------------------- 実施（チョークポイント）
async def _refuse(interaction: discord.Interaction, text: str) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except Exception:
        pass


async def check_interaction_allowed(interaction: discord.Interaction) -> bool:
    """続行してよければ True。停止中なら ephemeral で断って False を返す。

    tree の interaction_check と常設パネル各 View の interaction_check
    の両方から使う。製作者は常に通す（/ブラックリスト自体もここで通る）。
    """
    user = interaction.user
    if user is not None and is_owner(user.id):
        return True
    if interaction.guild_id is not None and is_blocked_guild(interaction.guild_id):
        await _refuse(interaction, BLOCKED_GUILD_MESSAGE)
        return False
    if user is not None and is_blocked_user(user.id):
        await _refuse(interaction, BLOCKED_USER_MESSAGE)
        return False
    return True


async def enforce_guild_block(bot: commands.Bot, guild_id: int) -> None:
    """ブロックしたサーバーで再生中なら即停止し、セッションを消す。"""
    try:
        from player import get_player, disconnect_player
        player = get_player(guild_id)
        await disconnect_player(bot, player)
    except Exception as e:
        print(f"⚠️ ブロック中の停止に失敗: {e}")


# ---------------------------------------------------------------- 一覧表示
def _fmt_added(entry: dict) -> str:
    raw = str(entry.get("added_at") or "")
    try:
        dt = datetime.fromisoformat(raw)
        return f"{dt.year}年{dt.month}月{dt.day}日 {dt:%H:%M}"
    except Exception:
        return raw or "不明"


def blacklist_list_embed() -> discord.Embed:
    bl = list_blacklist()
    embed = discord.Embed(title="⛔ 利用停止中の一覧", color=0xE74C3C)
    if not bl["guilds"] and not bl["users"]:
        embed.description = "現在停止中のサーバー・ユーザーはいません"
        return embed
    if bl["guilds"]:
        lines = []
        for gid, entry in bl["guilds"].items():
            name = entry.get("name") or "（名前不明）"
            lines.append(f"・{name}（{gid}）— {_fmt_added(entry)}")
        embed.add_field(name="サーバー", value="\n".join(lines[:25]), inline=False)
    if bl["users"]:
        lines = []
        for uid, entry in bl["users"].items():
            name = entry.get("name") or "（名前不明）"
            lines.append(f"・{name}（{uid}）— {_fmt_added(entry)}")
        embed.add_field(name="ユーザー", value="\n".join(lines[:25]), inline=False)
    return embed


# ---------------------------------------------------------------- 管理用モーダル
class BlockGuildModal(discord.ui.Modal, title="サーバーを利用停止"):
    guild_id_input = discord.ui.TextInput(
        label="サーバーID", placeholder="例: 123456789012345678",
        max_length=25, required=True)

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.guild_id_input.value or "").strip()
        try:
            gid = int(raw)
        except ValueError:
            await interaction.response.send_message(
                "❌ サーバーIDは数字で入力してください", ephemeral=True)
            return
        guild = self.bot.get_guild(gid)
        name = guild.name if guild is not None else ""
        block_guild(gid, name)
        await enforce_guild_block(self.bot, gid)
        label = f"{name}（{gid}）" if name else str(gid)
        await interaction.response.send_message(
            f"⛔ サーバー **{label}** を利用停止にしました。"
            "再生中だった場合は停止しました。",
            ephemeral=True)


class BlockUserModal(discord.ui.Modal, title="ユーザーを利用停止"):
    user_id_input = discord.ui.TextInput(
        label="ユーザーID", placeholder="例: 123456789012345678",
        max_length=25, required=True)

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.user_id_input.value or "").strip()
        try:
            uid = int(raw)
        except ValueError:
            await interaction.response.send_message(
                "❌ ユーザーIDは数字で入力してください", ephemeral=True)
            return
        if is_owner(uid):
            await interaction.response.send_message(
                "❌ 製作者は利用停止できません", ephemeral=True)
            return
        user = self.bot.get_user(uid)
        name = ""
        if user is not None:
            name = user.display_name or str(user)
        else:
            try:
                fetched = await self.bot.fetch_user(uid)
                name = fetched.display_name or str(fetched)
            except Exception:
                pass
        block_user(uid, name)
        label = f"{name}（{uid}）" if name else str(uid)
        await interaction.response.send_message(
            f"⛔ ユーザー **{label}** を利用停止にしました。",
            ephemeral=True)


async def _refresh_invite(interaction: discord.Interaction) -> None:
    """サポートリンクが変わったら導入リンクembedも追随させる。"""
    try:
        from invite import refresh_invite_embed
        await refresh_invite_embed(interaction.client)
    except Exception:
        pass


class SupportLinkModal(discord.ui.Modal, title="サポートリンク設定"):
    url_input = discord.ui.TextInput(
        label="サポートサーバーの招待リンク（空欄で解除）",
        placeholder="例: https://discord.gg/xxxxxx",
        max_length=200, required=False)

    def __init__(self):
        super().__init__()
        current = store.get_support_invite_url()
        if current:
            self.url_input.default = current

    async def on_submit(self, interaction: discord.Interaction):
        url = str(self.url_input.value or "").strip()
        if not url:
            store.set_support_invite_url("")
            await interaction.response.send_message(
                "🔗 サポートリンクを解除しました（参加時の案内からも消えます）",
                ephemeral=True)
            await _refresh_invite(interaction)
            return
        if not is_valid_support_url(url):
            await interaction.response.send_message(
                "❌ Discordの招待リンクを入力してください"
                "（discord.gg/… または discord.com/invite/…）",
                ephemeral=True)
            return
        store.set_support_invite_url(url)
        await interaction.response.send_message(
            f"🔗 サポートリンクを設定しました: {url}",
            ephemeral=True)
        await _refresh_invite(interaction)


# ---------------------------------------------------------------- 管理用ビュー
class BlacklistUnblockView(discord.ui.View):
    """停止中のサーバー・ユーザーを選んで解除する（製作者専用・一時的）。"""

    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=300)
        self.bot = bot
        self._build_select()

    def _entries(self) -> list[tuple[str, str, str]]:
        bl = list_blacklist()
        entries = []
        for gid, entry in bl["guilds"].items():
            label = entry.get("name") or f"サーバー {gid}"
            entries.append((f"g:{gid}", f"サーバー: {label}"[:100],
                            _fmt_added(entry)))
        for uid, entry in bl["users"].items():
            label = entry.get("name") or f"ユーザー {uid}"
            entries.append((f"u:{uid}", f"ユーザー: {label}"[:100],
                            _fmt_added(entry)))
        return entries[:25]

    def _build_select(self):
        entries = self._entries()
        options = [discord.SelectOption(label=label, value=value,
                                        description=desc)
                   for value, label, desc in entries]
        select = discord.ui.Select(
            placeholder="解除するものを選んでください（複数選択OK）",
            options=options, min_values=1, max_values=len(options))
        select.callback = self._on_pick
        self.add_item(select)

    async def _on_pick(self, interaction: discord.Interaction):
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        removed = []
        for value in (interaction.data or {}).get("values") or []:
            kind, _, raw_id = value.partition(":")
            try:
                target_id = int(raw_id)
            except ValueError:
                continue
            if kind == "g":
                entry = unblock_guild(target_id)
                label = (entry or {}).get("name") or str(target_id)
                removed.append(f"サーバー「{label}」")
            elif kind == "u":
                entry = unblock_user(target_id)
                label = (entry or {}).get("name") or str(target_id)
                removed.append(f"ユーザー「{label}」")
        remaining = self._entries()
        try:
            if remaining:
                await interaction.edit_original_response(
                    content="✅ 利用停止を解除しました: " + "、".join(removed)
                            + "\n\n続けて解除できます:",
                    view=BlacklistUnblockView(self.bot))
            else:
                await interaction.edit_original_response(
                    content="✅ 利用停止を解除しました: " + "、".join(removed)
                            + "\n\n停止中のサーバー・ユーザーはいません",
                    view=None)
        except discord.NotFound:
            pass


class BlacklistManageView(discord.ui.View):
    """ /ブラックリスト の管理ビュー（製作者専用・一時的）。"""

    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=300)
        self.bot = bot
        select = discord.ui.Select(
            placeholder="操作を選んでください",
            options=[
                discord.SelectOption(label="サーバーを利用停止", value="block_guild",
                                     emoji="⛔", description="サーバーIDを入力して停止"),
                discord.SelectOption(label="ユーザーを利用停止", value="block_user",
                                     emoji="⛔", description="ユーザーIDを入力して停止"),
                discord.SelectOption(label="停止中の一覧", value="list",
                                     emoji="📋", description="今止めているものを確認"),
                discord.SelectOption(label="停止を解除", value="unblock",
                                     emoji="✅", description="停止中のものから選んで解除"),
                discord.SelectOption(label="サポートリンク設定", value="support",
                                     emoji="🔗", description="参加時の案内に載せる招待リンク"),
            ])
        select.callback = self._on_pick
        self.add_item(select)

    async def _on_pick(self, interaction: discord.Interaction):
        action = (interaction.data or {}).get("values", [""])[0]
        if action == "block_guild":
            if not interaction.response.is_done():
                await interaction.response.send_modal(BlockGuildModal(self.bot))
            return
        if action == "block_user":
            if not interaction.response.is_done():
                await interaction.response.send_modal(BlockUserModal(self.bot))
            return
        if action == "support":
            if not interaction.response.is_done():
                await interaction.response.send_modal(SupportLinkModal())
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        if action == "list":
            try:
                await interaction.followup.send(
                    embed=blacklist_list_embed(), ephemeral=True)
            except discord.NotFound:
                pass
            return
        if action == "unblock":
            bl = list_blacklist()
            if not bl["guilds"] and not bl["users"]:
                try:
                    await interaction.followup.send(
                        "現在停止中のサーバー・ユーザーはいません",
                        ephemeral=True)
                except discord.NotFound:
                    pass
                return
            try:
                await interaction.followup.send(
                    "解除するものを選んでください",
                    view=BlacklistUnblockView(self.bot), ephemeral=True)
            except discord.NotFound:
                pass
