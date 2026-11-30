"""通知（YouTube・RSS・GitHub の更新）と連携（外部サービスからの投稿受付）。

- 同じURLは全サーバー分をまとめて1回だけ取得する（feeds テーブルは URL 単位）。
- 取得は1つのループが期限の来たものだけを順に処理する。同時接続数も上限を設ける。
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from services.feeds import KINDS, FeedItem, feed_url, parse_feed

if TYPE_CHECKING:
    from core import OpsBot

log = logging.getLogger("ops.feeds")

CHECK_INTERVAL_S = 600        # 同じフィードを確認する間隔（10分）
MAX_BODY_BYTES = 1_000_000    # 取得するサイズの上限（1MB）
MAX_POSTS_PER_CYCLE = 5       # 1回の確認で投稿する件数の上限（大量投稿を防ぐ）
MAX_SUBS_PER_GUILD = 20
MAX_WEBHOOKS_PER_GUILD = 10


async def _read_limited(resp: aiohttp.ClientResponse) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise ValueError("フィードが大きすぎます")
        chunks.append(chunk)
    return b"".join(chunks)


class FeedsCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self._session: aiohttp.ClientSession | None = None
        self._sem = asyncio.Semaphore(4)

    async def cog_load(self) -> None:
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15),
            headers={"User-Agent": "ops-bot/1.0 (feed reader)"},
        )
        self._poll.start()

    async def cog_unload(self) -> None:
        self._poll.cancel()
        if self._session is not None:
            await self._session.close()

    # ---------- 取得ループ ----------

    @tasks.loop(seconds=30)
    async def _poll(self) -> None:
        due = self.bot.store.due_feeds(time.time())
        if not due:
            return
        await asyncio.gather(*(self._check_feed(row) for row in due), return_exceptions=True)

    @_poll.before_loop
    async def _before_poll(self) -> None:
        await self.bot.wait_until_ready()

    async def _check_feed(self, row) -> None:  # type: ignore[no-untyped-def]
        url = row["url"]
        async with self._sem:
            next_check = time.time() + CHECK_INTERVAL_S
            headers = {}
            if row["etag"]:
                headers["If-None-Match"] = row["etag"]
            if row["last_modified"]:
                headers["If-Modified-Since"] = row["last_modified"]
            try:
                assert self._session is not None
                async with self._session.get(url, headers=headers, allow_redirects=True) as resp:
                    if resp.status == 304:
                        self.bot.store.update_feed(url, etag=row["etag"], last_modified=row["last_modified"],
                                                   next_check=next_check, seen=self.bot.store.feed_seen(row))
                        return
                    if resp.status != 200:
                        log.info("フィード取得失敗 status=%s url=%s", resp.status, url)
                        self.bot.store.update_feed(url, etag=row["etag"], last_modified=row["last_modified"],
                                                   next_check=next_check, seen=self.bot.store.feed_seen(row))
                        return
                    body = await _read_limited(resp)
                    etag = resp.headers.get("ETag", "")
                    last_modified = resp.headers.get("Last-Modified", "")
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                log.info("フィードに接続できません: %s", url, exc_info=True)
                self.bot.store.update_feed(url, etag=row["etag"], last_modified=row["last_modified"],
                                           next_check=next_check, seen=self.bot.store.feed_seen(row))
                return

        try:
            title, items = parse_feed(body.decode("utf-8", errors="replace"))
        except ValueError:
            log.info("フィードを解析できません: %s", url)
            self.bot.store.update_feed(url, etag=etag, last_modified=last_modified,
                                       next_check=next_check, seen=self.bot.store.feed_seen(row))
            return

        seen = self.bot.store.feed_seen(row)
        # 初回の確認（next_check が 0）は既存分を投稿せず、既読として記録だけする
        first_time = float(row["next_check"]) == 0.0
        seen_set = set(seen)
        new_items = [it for it in items if it.id not in seen_set]
        seen.extend(it.id for it in new_items)
        self.bot.store.update_feed(url, etag=etag, last_modified=last_modified,
                                   next_check=next_check, seen=seen)

        if first_time or not new_items:
            return
        subs = self.bot.store.feed_subs_for_url(url)
        for item in list(reversed(new_items))[:MAX_POSTS_PER_CYCLE]:
            for sub in subs:
                await self._post(sub["channel_id"], title or sub["label"], item)

    async def _post(self, channel_id: int, feed_title: str, item: FeedItem) -> None:
        channel = self.bot.get_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            return
        embed = discord.Embed(title=item.title[:250] or "（無題）", url=item.link or None,
                              colour=discord.Colour.red())
        embed.set_author(name=feed_title[:100] or "フィード")
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.info("通知の送信に失敗 channel=%s", channel_id)

    # ---------- 通知コマンド ----------

    通知 = app_commands.Group(name="通知", description="更新通知の追加・確認（管理者向け）",
                              guild_only=True, default_permissions=discord.Permissions(manage_guild=True))

    @通知.command(name="追加", description="更新を通知するフィードを追加します")
    @app_commands.describe(
        種類="通知元の種類",
        対象="YouTubeはチャンネルID（UCで始まる）、GitHubは owner/repo、RSSはURL",
        チャンネル="通知を投稿するチャンネル",
        名前="一覧で見分けるための名前（任意）",
    )
    @app_commands.choices(種類=[app_commands.Choice(name=v, value=k) for k, v in KINDS.items()])
    @app_commands.checks.has_permissions(manage_guild=True)
    async def add(self, interaction: discord.Interaction, 種類: app_commands.Choice[str],
                  対象: app_commands.Range[str, 1, 300], チャンネル: discord.TextChannel,
                  名前: app_commands.Range[str, 0, 50] = "") -> None:
        assert interaction.guild_id is not None
        url = feed_url(種類.value, 対象)
        if url is None:
            await interaction.response.send_message("対象の形式が正しくありません（http/https のURL、またはIDの形式を確認してください）。", ephemeral=True)
            return
        if len(self.bot.store.guild_feed_subs(interaction.guild_id)) >= MAX_SUBS_PER_GUILD:
            await interaction.response.send_message(f"通知は{MAX_SUBS_PER_GUILD}件までです。", ephemeral=True)
            return
        self.bot.store.ensure_feed(url, 種類.value)
        self.bot.store.add_feed_sub(interaction.guild_id, url, チャンネル.id, 名前 or 対象)
        await interaction.response.send_message(
            f"通知を追加しました。新着は {チャンネル.mention} に投稿されます（最初の取得では既存分は投稿しません）。",
            ephemeral=True)

    @通知.command(name="一覧", description="このサーバーの通知設定を表示します")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def list_subs(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        rows = self.bot.store.guild_feed_subs(interaction.guild_id)
        if not rows:
            await interaction.response.send_message("通知はありません。", ephemeral=True)
            return
        lines = [f"`{i}` {r['label']} → <#{r['channel_id']}>" for i, r in enumerate(rows, start=1)]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @通知.command(name="削除", description="通知を番号で削除します（番号は /通知 一覧）")
    @app_commands.describe(番号="一覧の番号")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def remove(self, interaction: discord.Interaction, 番号: app_commands.Range[int, 1, 100]) -> None:
        assert interaction.guild_id is not None
        rows = self.bot.store.guild_feed_subs(interaction.guild_id)
        if not 1 <= 番号 <= len(rows):
            await interaction.response.send_message("その番号はありません。", ephemeral=True)
            return
        self.bot.store.remove_feed_sub(interaction.guild_id, rows[番号 - 1]["url"])
        await interaction.response.send_message("通知を削除しました。", ephemeral=True)

    # ---------- 連携（Webhook受付） ----------

    連携 = app_commands.Group(name="連携", description="外部サービスからの投稿受付（管理者向け）",
                              guild_only=True, default_permissions=discord.Permissions(manage_guild=True))

    @連携.command(name="作成", description="外部から投稿できる受付URLを発行します")
    @app_commands.describe(チャンネル="投稿先", 名前="管理用の名前")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def hook_create(self, interaction: discord.Interaction, チャンネル: discord.TextChannel,
                          名前: app_commands.Range[str, 1, 40]) -> None:
        assert interaction.guild_id is not None
        if len(self.bot.store.guild_webhooks(interaction.guild_id)) >= MAX_WEBHOOKS_PER_GUILD:
            await interaction.response.send_message(f"受付は{MAX_WEBHOOKS_PER_GUILD}件までです。", ephemeral=True)
            return
        token = secrets.token_urlsafe(24)
        self.bot.store.add_webhook(token, interaction.guild_id, チャンネル.id, 名前)
        base = self.bot.web_base_url()
        if base:
            text = f"受付URL（POST）: `{base}/hook/{token}`\n本文は JSON: `{{\"content\": \"...\"}}`。このURLは再表示されないので控えてください。"
        else:
            text = f"トークン: `{token}`\n※ OPS_PUBLIC_URL が未設定のため、URLは表示できません。このトークンは再表示されないので控えてください。"
        await interaction.response.send_message(text, ephemeral=True)

    @連携.command(name="一覧", description="発行済みの受付を表示します（トークンは表示しません）")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def hook_list(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        rows = self.bot.store.guild_webhooks(interaction.guild_id)
        if not rows:
            await interaction.response.send_message("受付はありません。", ephemeral=True)
            return
        lines = [f"・{r['name']} → <#{r['channel_id']}> （末尾: …{r['token'][-4:]}）" for r in rows]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @連携.command(name="削除", description="受付を末尾4文字で指定して削除します")
    @app_commands.describe(末尾="一覧に表示されるトークンの末尾4文字")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def hook_remove(self, interaction: discord.Interaction, 末尾: app_commands.Range[str, 4, 4]) -> None:
        assert interaction.guild_id is not None
        matches = [r for r in self.bot.store.guild_webhooks(interaction.guild_id) if r["token"].endswith(末尾)]
        if len(matches) != 1:
            await interaction.response.send_message("一つに特定できませんでした。", ephemeral=True)
            return
        self.bot.store.remove_webhook(matches[0]["token"], interaction.guild_id)
        await interaction.response.send_message("受付を削除しました。", ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(FeedsCog(bot))

