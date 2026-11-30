"""外部連携の受付（Webhook）と、運営用の簡易ダッシュボード（aiohttp）。

- OPS_WEB_PORT を設定したときだけ起動する（未設定なら何もしない）。
- 既定では 127.0.0.1 にだけ待ち受ける。外部公開するならリバースプロキシ（HTTPS）の後ろに置く。
- /hook/<token>   : 発行済みトークン宛ての JSON POST を、紐づいたチャンネルへ投稿する
- /dashboard      : OPS_DASHBOARD_TOKEN が一致するときだけ閲覧できる（読み取り専用）
- /healthz        : 生存確認
"""
from __future__ import annotations

import html
import logging
import os
import time
from collections import defaultdict, deque
from typing import TYPE_CHECKING

import discord
from aiohttp import web

from config import FEATURES

if TYPE_CHECKING:
    from core import OpsBot

log = logging.getLogger("ops.web")

MAX_BODY = 8_000
HOOK_LIMIT_PER_MIN = 20


def _rate_limited(bucket: deque[float], now: float) -> bool:
    while bucket and now - bucket[0] > 60:
        bucket.popleft()
    if len(bucket) >= HOOK_LIMIT_PER_MIN:
        return True
    bucket.append(now)
    return False


async def start_web_server(bot: OpsBot) -> web.AppRunner | None:
    port_text = os.getenv("OPS_WEB_PORT")
    if not port_text:
        return None
    host = os.getenv("OPS_WEB_HOST", "127.0.0.1")
    dashboard_token = os.getenv("OPS_DASHBOARD_TOKEN", "")
    buckets: dict[str, deque[float]] = defaultdict(deque)

    async def hook(request: web.Request) -> web.Response:
        token = request.match_info["token"]
        row = bot.store.get_webhook(token)
        if row is None:
            return web.Response(status=404, text="not found")
        if _rate_limited(buckets[token], time.time()):
            return web.Response(status=429, text="too many requests")
        if request.content_length and request.content_length > MAX_BODY:
            return web.Response(status=413, text="too large")
        try:
            data = await request.json()
        except ValueError:
            return web.Response(status=400, text="invalid json")
        content = str(data.get("content", "")).strip() if isinstance(data, dict) else ""
        if not content:
            return web.Response(status=400, text="content is required")

        channel = bot.get_channel(row["channel_id"])
        if not isinstance(channel, discord.abc.Messageable):
            return web.Response(status=410, text="channel gone")
        # 外部からの文字列でメンションを起こさせない
        await channel.send(content[:1900], allowed_mentions=discord.AllowedMentions.none())
        return web.Response(status=204)

    async def healthz(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, "guilds": len(bot.guilds)})

    async def dashboard(request: web.Request) -> web.Response:
        if not dashboard_token or request.query.get("token") != dashboard_token:
            return web.Response(status=404, text="not found")
        rows = []
        for guild in sorted(bot.guilds, key=lambda g: g.member_count or 0, reverse=True):
            cfg = bot.store.get_config(guild.id)
            on = sum(1 for k in FEATURES if cfg["features"].get(k))
            rows.append(
                f"<tr><td>{html.escape(guild.name)}</td><td>{guild.member_count or '-'}</td>"
                f"<td>{on}/{len(FEATURES)}</td><td>{len(bot.store.guild_feed_subs(guild.id))}</td></tr>"
            )
        body = (
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>ops dashboard</title><style>body{font-family:sans-serif;margin:16px}"
            "table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px;text-align:left}"
            "</style>"
            f"<h2>運営ダッシュボード</h2><p>サーバー数: {len(bot.guilds)} ・ 待機中ジョブ: {bot.scheduler.queued} ・ "
            f"起動: {bot.started_at:%Y-%m-%d %H:%M} UTC</p>"
            "<table><tr><th>サーバー</th><th>人数</th><th>有効な機能</th><th>通知数</th></tr>"
            + "".join(rows) + "</table>"
        )
        return web.Response(text=body, content_type="text/html", charset="utf-8")

    app = web.Application(client_max_size=MAX_BODY)
    app.router.add_post("/hook/{token}", hook)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/dashboard", dashboard)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, int(port_text))
    await site.start()
    log.info("Web 受付を開始しました: http://%s:%s", host, port_text)
    return runner
