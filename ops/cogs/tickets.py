"""チケット（問い合わせ）：パネル → モーダル → 専用スレッド → 閉じるとログ保存。"""
from __future__ import annotations

import io
import logging
import secrets
import time
import uuid
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from services.timeutil import discord_ts

if TYPE_CHECKING:
    from core import OpsBot

log = logging.getLogger("ops.tickets")

MAX_CATEGORIES = 10
STATUS_LABELS = {"open": "受付中", "working": "対応中", "closed": "完了"}


def _new_category_id() -> str:
    return uuid.uuid4().hex[:8]


def _is_staff(member: discord.Member, staff_role_id: int) -> bool:
    if member.guild_permissions.manage_threads:
        return True
    return bool(staff_role_id) and any(r.id == staff_role_id for r in member.roles)


class TicketModal(discord.ui.Modal, title="問い合わせ"):
    subject = discord.ui.TextInput(label="件名", max_length=60)
    body = discord.ui.TextInput(label="内容", style=discord.TextStyle.paragraph, max_length=1000)

    def __init__(self, category_id: str, category_label: str) -> None:
        super().__init__()
        self.category_id = category_id
        self.category_label = category_label

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot: OpsBot = interaction.client  # type: ignore[assignment]
        guild = interaction.guild
        channel = interaction.channel
        if guild is None or not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("テキストチャンネルから開いてください。", ephemeral=True)
            return

        cfg = bot.store.get_config(guild.id)["tickets"]
        open_count = sum(1 for t in bot.store.open_tickets(guild.id)
                         if t["opener_id"] == interaction.user.id)
        if open_count >= 3:
            await interaction.response.send_message("同時に開けるチケットは3件までです。", ephemeral=True)
            return

        # サーバーがブーストされていれば非公開スレッド、そうでなければ公開スレッド
        thread_type = (discord.ChannelType.private_thread if guild.premium_tier >= 2
                       else discord.ChannelType.public_thread)
        name = f"ticket-{secrets.token_hex(3)}-{self.category_label[:12]}"
        try:
            thread = await channel.create_thread(name=name, type=thread_type,
                                                 invitable=False, auto_archive_duration=10080)
        except discord.HTTPException:
            await interaction.response.send_message("チケットを作成できませんでした（権限を確認してください）。", ephemeral=True)
            return

        ticket_id = bot.store.create_ticket(guild.id, thread.id, interaction.user.id,
                                            self.category_label, self.subject.value)
        await thread.add_user(interaction.user)
        staff = f"<@&{cfg['staff_role_id']}> " if cfg["staff_role_id"] else ""

        embed = discord.Embed(
            title=f"🎫 チケット #{ticket_id}: {self.subject.value}",
            description=self.body.value,
            colour=discord.Colour.blurple(),
        )
        embed.add_field(name="カテゴリ", value=self.category_label)
        embed.add_field(name="状態", value=STATUS_LABELS["open"])
        view = discord.ui.View(timeout=None)
        view.add_item(TicketCloseButton())
        await thread.send(
            content=f"{interaction.user.mention} {staff}".strip(),
            embed=embed, view=view,
            allowed_mentions=discord.AllowedMentions(users=True, roles=True),
        )

        # 放置チケットの確認タイミング（既定 stale_days 日後）
        bot.scheduler.add("ticket_stale", guild.id, time.time() + cfg["stale_days"] * 86400,
                          {"thread_id": thread.id})
        await interaction.response.send_message(f"チケットを作成しました: {thread.mention}", ephemeral=True)


class TicketOpenButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ops:ticket:(?P<cid>[0-9a-f]{8})",
):
    def __init__(self, category_id: str, label: str = "問い合わせ") -> None:
        super().__init__(
            discord.ui.Button(
                label=label[:80], style=discord.ButtonStyle.primary, emoji="🎫",
                custom_id=f"ops:ticket:{category_id}",
            )
        )
        self.category_id = category_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):  # type: ignore[no-untyped-def]
        return cls(match["cid"], label=item.label or "問い合わせ")

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return
        cfg = interaction.client.store.get_config(guild.id)["tickets"]  # type: ignore[attr-defined]
        category = next((c for c in cfg["categories"] if c["id"] == self.category_id), None)
        if category is None:
            await interaction.response.send_message("このカテゴリは削除されています。パネルを作り直してください。", ephemeral=True)
            return
        await interaction.response.send_modal(TicketModal(self.category_id, category["label"]))


class TicketCloseButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ops:tkclose",
):
    def __init__(self) -> None:
        super().__init__(
            discord.ui.Button(label="閉じる", style=discord.ButtonStyle.danger, emoji="🔒",
                              custom_id="ops:tkclose")
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):  # type: ignore[no-untyped-def]
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: OpsBot = interaction.client  # type: ignore[assignment]
        thread = interaction.channel
        guild = interaction.guild
        if not isinstance(thread, discord.Thread) or guild is None or not isinstance(interaction.user, discord.Member):
            return
        ticket = bot.store.get_ticket_by_thread(thread.id)
        if ticket is None:
            await interaction.response.send_message("チケットではありません。", ephemeral=True)
            return
        staff_role = bot.store.get_config(guild.id)["tickets"]["staff_role_id"]
        if interaction.user.id != ticket["opener_id"] and not _is_staff(interaction.user, staff_role):
            await interaction.response.send_message("閉じられるのは依頼者と担当者のみです。", ephemeral=True)
            return
        await interaction.response.send_message("チケットを閉じてログを保存します…", ephemeral=True)
        await close_ticket(bot, thread, ticket, interaction.user)


async def close_ticket(bot: OpsBot, thread: discord.Thread, ticket, closed_by: discord.abc.User) -> None:
    """ログを運営ログへ保存し、スレッドをロックしてアーカイブする。"""
    guild = thread.guild
    lines: list[str] = []
    async for msg in thread.history(limit=500, oldest_first=True):
        if msg.author.bot and not msg.content:
            continue
        ts = msg.created_at.strftime("%Y-%m-%d %H:%M")
        text = msg.content.replace("\n", " ")
        attachments = " ".join(a.url for a in msg.attachments)
        lines.append(f"[{ts}] {msg.author.display_name}: {text} {attachments}".rstrip())
    transcript = "\n".join(lines) or "（発言なし）"

    bot.store.update_ticket(thread.id, status="closed")
    channel_id = bot.store.get_config(guild.id)["log_channel_id"]
    log_channel = guild.get_channel(channel_id) if channel_id else None
    if isinstance(log_channel, discord.TextChannel):
        file = discord.File(io.BytesIO(transcript.encode("utf-8")), filename=f"ticket-{ticket['id']}.txt")
        await log_channel.send(
            f"🔒 チケット #{ticket['id']}（{ticket['title']}）を閉じました。by {closed_by.mention}",
            file=file, allowed_mentions=discord.AllowedMentions.none(),
        )
    try:
        await thread.send("🔒 このチケットは閉じられました。")
        await thread.edit(archived=True, locked=True)
    except discord.HTTPException:
        log.warning("チケットのアーカイブに失敗 (thread=%s)", thread.id, exc_info=True)


class TicketsCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self.bot.scheduler.register("ticket_stale", self._on_stale)

    async def _on_stale(self, job: dict) -> None:
        thread = self.bot.get_channel(job["thread_id"])
        if not isinstance(thread, discord.Thread):
            return
        ticket = self.bot.store.get_ticket_by_thread(thread.id)
        if ticket is None or ticket["status"] == "closed" or ticket["notified"]:
            return
        self.bot.store.update_ticket(thread.id, notified=1)
        await thread.send(
            f"⏳ しばらく発言がありません。解決している場合は `/チケット 閉じる` で閉じてください。（作成: {discord_ts(ticket['created_at'], 'R')}）"
        )

    チケット = app_commands.Group(
        name="チケット",
        description="チケット（問い合わせ）の設定と操作",
        guild_only=True,
    )

    @チケット.command(name="カテゴリ追加", description="問い合わせのカテゴリを追加します（管理者）")
    @app_commands.describe(名前="カテゴリ名（ボタンに表示）")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def category_add(self, interaction: discord.Interaction, 名前: app_commands.Range[str, 1, 30]) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        cats = cfg["tickets"]["categories"]
        if len(cats) >= MAX_CATEGORIES:
            await interaction.response.send_message(f"カテゴリは{MAX_CATEGORIES}件までです。", ephemeral=True)
            return
        cats.append({"id": _new_category_id(), "label": 名前})
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(f"カテゴリ「{名前}」を追加しました。", ephemeral=True)

    @チケット.command(name="カテゴリ削除", description="カテゴリを削除します（管理者）")
    @app_commands.describe(名前="削除するカテゴリ名")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def category_remove(self, interaction: discord.Interaction, 名前: str) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        before = len(cfg["tickets"]["categories"])
        cfg["tickets"]["categories"] = [c for c in cfg["tickets"]["categories"] if c["label"] != 名前]
        self.bot.store.set_config(interaction.guild_id, cfg)
        text = "削除しました。" if len(cfg["tickets"]["categories"]) < before else "そのカテゴリはありません。"
        await interaction.response.send_message(text, ephemeral=True)

    @チケット.command(name="設定", description="担当ロールと放置判定の日数を設定します（管理者）")
    @app_commands.describe(担当ロール="対応するスタッフのロール", 放置日数="この日数発言がなければ通知（1〜30）")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def settings(self, interaction: discord.Interaction, 担当ロール: discord.Role | None = None,
                       放置日数: app_commands.Range[int, 1, 30] | None = None) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        if 担当ロール is not None:
            cfg["tickets"]["staff_role_id"] = 担当ロール.id
        if 放置日数 is not None:
            cfg["tickets"]["stale_days"] = 放置日数
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message("チケットの設定を保存しました。", ephemeral=True)

    @チケット.command(name="パネル", description="問い合わせボタンを現在のチャンネルに投稿します（管理者）")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def panel(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        cats = self.bot.store.get_config(interaction.guild_id)["tickets"]["categories"]
        if not cats:
            await interaction.response.send_message("先に `/チケット カテゴリ追加` で追加してください。", ephemeral=True)
            return
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        view = discord.ui.View(timeout=None)
        for cat in cats:
            view.add_item(TicketOpenButton(cat["id"], label=cat["label"]))
        embed = discord.Embed(
            title="🎫 お問い合わせ",
            description="下のボタンからカテゴリを選ぶと、専用のスレッドが作られます。",
            colour=discord.Colour.blurple(),
        )
        await interaction.channel.send(embed=embed, view=view)
        await interaction.response.send_message("パネルを投稿しました。", ephemeral=True)

    @チケット.command(name="担当", description="このチケットの担当者を設定します（スレッド内で実行）")
    @app_commands.describe(ユーザー="担当するスタッフ")
    @app_commands.checks.has_permissions(manage_threads=True)
    async def assign(self, interaction: discord.Interaction, ユーザー: discord.Member) -> None:
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            await interaction.response.send_message("チケットのスレッド内で実行してください。", ephemeral=True)
            return
        ticket = self.bot.store.get_ticket_by_thread(thread.id)
        if ticket is None:
            await interaction.response.send_message("チケットではありません。", ephemeral=True)
            return
        self.bot.store.update_ticket(thread.id, assignee_id=ユーザー.id, status="working")
        await interaction.response.send_message(f"担当を {ユーザー.mention} に設定しました。", ephemeral=True)
        await thread.send(f"👤 担当: {ユーザー.mention}", allowed_mentions=discord.AllowedMentions(users=True))

    @チケット.command(name="閉じる", description="このチケットを閉じてログを保存します（スレッド内で実行）")
    async def close(self, interaction: discord.Interaction) -> None:
        thread = interaction.channel
        guild = interaction.guild
        if not isinstance(thread, discord.Thread) or guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("チケットのスレッド内で実行してください。", ephemeral=True)
            return
        ticket = self.bot.store.get_ticket_by_thread(thread.id)
        if ticket is None:
            await interaction.response.send_message("チケットではありません。", ephemeral=True)
            return
        staff_role = self.bot.store.get_config(guild.id)["tickets"]["staff_role_id"]
        if interaction.user.id != ticket["opener_id"] and not _is_staff(interaction.user, staff_role):
            await interaction.response.send_message("閉じられるのは依頼者と担当者のみです。", ephemeral=True)
            return
        await interaction.response.send_message("閉じています…", ephemeral=True)
        await close_ticket(self.bot, thread, ticket, interaction.user)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(TicketsCog(bot))

