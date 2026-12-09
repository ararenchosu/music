# -*- coding: utf-8 -*-
"""
endless.py — エンドレス再生（プレイリストのランダム無限ループ）と専用パネル

- /エンドレス開始 <プレイリストURL> または専用パネルから開始する。
- プール全曲をシャッフルして流し、1周するたびに再シャッフルして無限に続く。
- プールは store に保存され、BOTを再起動してもモードは継続する。
- 止める時は /エンドレス停止 かパネルの「⏹ 停止」（再生ごと止まる）。
"""

import discord
from discord.ext import commands

import store
from core import Track
from blacklist import check_interaction_allowed
from player import (get_player, ensure_voice, start_if_idle,
                    disconnect_player, can_control)
from sources import resolve_query

ENDLESS_COLOR = 0x1DB954


def _pool_payload(player) -> list:
    return [{"title": t.title, "webpage_url": t.webpage_url,
             "duration": t.duration, "source": t.source,
             "thumbnail": t.thumbnail, "origin_url": t.origin_url,
             "uploader": t.uploader, "requester": t.requester}
            for t in player.endless_pool]


async def start_endless(bot, player, url: str, requester: str,
                        member, text_channel_id: int | None = None) -> str:
    """エンドレス再生を開始し、結果メッセージを返す。失敗時は例外。"""
    await ensure_voice(player, member)  # 同時再生の枠チェックもここで効く
    tracks, _note = await resolve_query(url, requester)
    if len(tracks) < 2:
        raise commands.CommandError(
            "プレイリストのURLを入れてください（2曲以上必要です）")
    if text_channel_id:
        player.text_channel_id = text_channel_id
    player.endless = True
    player.endless_pool = list(tracks)
    player.endless_name = url
    store.set_endless(player.guild_id, _pool_payload(player))
    player.clear_queue()
    from player import refill_endless
    refill_endless(player)
    await start_if_idle(bot, player)
    return (f"🔁 エンドレス再生を開始しました"
            f"（全{len(tracks)}曲・シャッフル無限ループ）")


async def stop_endless(bot, player) -> bool:
    """エンドレス再生を止める（再生ごと停止）。開始されていなければ False。"""
    if not player.endless:
        return False
    await disconnect_player(bot, player)  # endless の解除と保存クリアも行う
    return True


# ---------------------------------------------------------------- パネル
def endless_panel_embed(player) -> discord.Embed:
    embed = discord.Embed(title="🔁 エンドレス再生", color=ENDLESS_COLOR)
    if player.endless and player.endless_pool:
        lines = [f"状態： **再生中**（全{len(player.endless_pool)}曲を"
                 "シャッフル無限ループ中）"]
        if player.current is not None:
            lines.append(f"再生中の曲： {player.current.title}")
        lines.append("止める時は下のセレクトから「⏹ 停止」を選んでください。")
    else:
        lines = ["状態： **停止中**",
                 "下のセレクトから「▶ 開始」を選んで、"
                 "YouTubeプレイリストのURLを入力すると、"
                 "全曲シャッフルで無限ループ再生が始まります。",
                 "1周するたびにシャッフルし直すので、同じ順番にはなりません。"]
    embed.description = "\n".join(lines)
    return embed


async def redraw_endless_panel(bot, guild_id: int) -> None:
    loc = store.panel_loc("endless_panels", guild_id)
    if not loc:
        return
    try:
        channel = bot.get_channel(loc["channel"])
        if channel is None:
            channel = await bot.fetch_channel(loc["channel"])
        message = await channel.fetch_message(loc["message"])
        await message.edit(embed=endless_panel_embed(get_player(guild_id)),
                           view=EndlessPanelView(bot))
    except discord.NotFound:
        store.drop_panel_loc("endless_panels", guild_id)
    except Exception:
        pass


async def redraw_all_endless_panels(bot) -> None:
    for gid in store.all_panel_locs("endless_panels"):
        await redraw_endless_panel(bot, int(gid))


class EndlessStartModal(discord.ui.Modal, title="エンドレス再生を開始"):
    url_input = discord.ui.TextInput(
        label="YouTubeプレイリストのURL",
        placeholder="https://www.youtube.com/playlist?list=...",
        max_length=500)

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await check_interaction_allowed(interaction)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        player = get_player(interaction.guild_id)
        try:
            note = await start_endless(
                self.bot, player, str(self.url_input.value).strip(),
                interaction.user.display_name, interaction.user,
                text_channel_id=interaction.channel_id)
        except Exception as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)
            return
        await interaction.followup.send(note, ephemeral=True)
        await redraw_endless_panel(self.bot, interaction.guild_id)


class EndlessPanelView(discord.ui.View):
    """エンドレス再生パネル用（操作セレクト）。timeout=None + 固定custom_id。"""

    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot
        sel = discord.ui.Select(
            custom_id="super_music:endless_menu",
            placeholder="🔁 エンドレス再生の操作を選んでください",
            options=[
                discord.SelectOption(
                    label="開始する（プレイリストURLを入力）",
                    value="start", emoji="▶"),
                discord.SelectOption(
                    label="停止する", value="stop", emoji="⏹"),
                discord.SelectOption(
                    label="表示を更新", value="refresh", emoji="🔄"),
            ])
        sel.callback = self._on_pick
        self.add_item(sel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 利用停止中のサーバー・ユーザーは操作できない（製作者は通る）
        return await check_interaction_allowed(interaction)

    async def _on_pick(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values") or []
        key = values[0] if values else ""
        player = get_player(interaction.guild_id)
        if key == "refresh":
            try:
                await interaction.response.edit_message(
                    embed=endless_panel_embed(player),
                    view=EndlessPanelView(self.bot))
            except discord.NotFound:
                pass
            return
        if not can_control(interaction):
            await interaction.response.send_message(
                "この操作はDJロール（または管理者）が必要です", ephemeral=True)
            return
        if key == "start":
            await interaction.response.send_modal(
                EndlessStartModal(self.bot))
            return
        if key == "stop":
            if await stop_endless(self.bot, player):
                msg = "⏹ エンドレス再生を停止しました"
            else:
                msg = "エンドレス再生は開始されていません"
            try:
                await interaction.response.edit_message(
                    embed=endless_panel_embed(player),
                    view=EndlessPanelView(self.bot))
            except discord.NotFound:
                pass
            await interaction.followup.send(msg, ephemeral=True)
            return


# ---------------------------------------------------------------- 復元
async def restore_endless(bot) -> None:
    """起動時: 保存されたエンドレス再生のプールを読み戻す。

    VCに接続済み（常駐の自動復帰後など）で止まっていれば、そのまま再開する。
    """
    for gid, data in store.all_endless().items():
        guild_id = int(gid)
        if bot.get_guild(guild_id) is None:
            continue
        player = get_player(guild_id)
        if player.endless:
            continue
        pool = []
        for d in (data or {}).get("tracks") or []:
            if isinstance(d, dict) and d.get("webpage_url"):
                pool.append(Track.from_dict(
                    d, requester=d.get("requester", "")))
        if len(pool) < 2:
            continue
        player.endless = True
        player.endless_pool = pool
        print(f"🔁 エンドレス再生を復元: {len(pool)}曲 (guild {guild_id})")
        if player.voice and player.voice.is_connected() \
                and not player.voice.is_playing() \
                and not player.voice.is_paused() \
                and player.current is None and not player.queue:
            from player import refill_endless
            refill_endless(player)
            await start_if_idle(bot, player)
