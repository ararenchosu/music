# -*- coding: utf-8 -*-
"""
panel.py — 常設パネルと各種セレクトView

設計ルール（厳守）:
- UIは全てセレクトメニュー式。常設パネルはセレクト1つだけ。
- パネルは timeout=None + 固定custom_id で永久使用可能にし、
  setup_hook で add_view 登録、設置場所は store に保存して
  on_ready で自動再描画する。
- コールバックでは先に defer（is_done確認）、編集は defer 後。
  期限切れの discord.NotFound は静かに無視する。
- 再描画ヘルパーの名前は _redraw に統一する（旧名は使わない）。
- view を渡さない時は引数ごと省略する（Noneは渡さない）。
- Interaction に属性を追加して状態を渡さない（状態はView自身が持つ）。
"""

import asyncio
import urllib.parse
from typing import Optional

import discord
from discord.ext import commands

import store
import lyrics as lyrics_mod
from blacklist import check_interaction_allowed
from airequest import SearchPickView, search_deck, search_result_embed
from core import MAX_QUEUE_SHOW, FILTERS, FILTER_ORDER, filter_label, Track
from sources import resolve_query, is_playlist_query
from player import (GuildPlayer, PLAYERS, get_player, ensure_voice,
                    add_query, add_query_priority, add_tracks, play_next,
                    disconnect_player, set_volume, effective_seeds,
                    cycle_loop, LOOP_TEXT, can_control, can_change_setting,
                    pause_playback, resume_playback,
                    elapsed_seconds, progress_bar, format_seconds)


# ---------------------------------------------------------------- Embed
def queue_embed(player: GuildPlayer) -> discord.Embed:
    embed = discord.Embed(title="📜 キュー", color=0x5865F2)
    if player.current:
        embed.add_field(name="再生中",
                        value=f"{player.current.title}（{player.current.duration_text()}）",
                        inline=False)
    if player.queue:
        lines = [f"{i + 1}. {t.title}（{t.duration_text()}）"
                 for i, t in enumerate(player.queue[:MAX_QUEUE_SHOW])]
        if len(player.queue) > MAX_QUEUE_SHOW:
            lines.append(f"…ほか {len(player.queue) - MAX_QUEUE_SHOW} 曲")
        embed.add_field(name="待機中", value="\n".join(lines), inline=False)
    if not player.current and not player.queue:
        embed.description = "キューは空です。"
    embed.set_footer(text=f"ループ: {LOOP_TEXT[player.loop_mode]} ｜ 音量: {player.volume}% ｜ フィルター: {filter_label(player.filter_key)}")
    return embed


# ---------------------------------------------------------------- パネル再描画
async def _redraw(bot: commands.Bot, player: GuildPlayer):
    """設置済みパネルを現在の状態で描き直す。消えていたら設置記録を消す。"""
    loc = store.panel_locations().get(str(player.guild_id))
    if not loc:
        return
    try:
        channel = bot.get_channel(loc["channel"])
        if channel is None:
            channel = await bot.fetch_channel(loc["channel"])
        message = await channel.fetch_message(loc["message"])
        if not message.flags.components_v2:
            # 旧形式（embed）パネルは編集でV2化できないので貼り替える
            try:
                await message.delete()
            except discord.NotFound:
                pass
            msg = await channel.send(view=MusicPanelView(bot, player))
            store.save_panel(player.guild_id, channel.id, msg.id)
        else:
            await message.edit(view=MusicPanelView(bot, player))
    except discord.NotFound:
        store.drop_panel(player.guild_id)
    except Exception:
        pass


# 別名（他モジュールからの呼び出し名を統一するため）
redraw_panel = _redraw


async def repost_panel(bot: commands.Bot, player: GuildPlayer):
    """パネルを消して、設置チャンネルの一番下に再投稿する。

    再生中お知らせの直後に呼ぶことで、パネルが常に最新の位置に来る。
    設置記録が無いサーバーでは何もしない。
    """
    loc = store.panel_locations().get(str(player.guild_id))
    if not loc:
        return
    try:
        channel = bot.get_channel(loc["channel"])
        if channel is None:
            channel = await bot.fetch_channel(loc["channel"])
        try:
            old = await channel.fetch_message(loc["message"])
            await old.delete()
        except discord.NotFound:
            pass
        msg = await channel.send(view=MusicPanelView(bot, player))
        store.save_panel(player.guild_id, channel.id, msg.id)
    except Exception:
        pass


async def redraw_all_panels(bot: commands.Bot):
    """on_ready 用: 保存されている全パネルを再描画する。"""
    for gid in store.panel_locations():
        await _redraw(bot, get_player(int(gid)))
    for gid in store.all_panel_locs("sub_panels"):
        await update_sub_panel(bot, get_player(int(gid)), force=True)
    for gid in store.all_panel_locs("lyrics_panels"):
        await update_lyrics_panel(bot, get_player(int(gid)))
    for gid in store.all_panel_locs("lyrics_search_panels"):
        await _edit_typed_panel(bot, "lyrics_search_panels",
                                get_player(int(gid)),
                                LyricsSearchPanelView(bot, int(gid)))
    for gid in store.all_panel_locs("ai_panels"):
        from airequest import AiRequestPanelView
        await _edit_typed_panel(bot, "ai_panels",
                                get_player(int(gid)),
                                AiRequestPanelView(bot))
    for gid in store.all_panel_locs("help_panels"):
        await _edit_typed_panel(bot, "help_panels",
                                get_player(int(gid)),
                                HelpPanelView(bot))
    ensure_subpanel_loop(bot)


# ---------------------------------------------------------------- サブパネル（再生中の曲情報）
def _spotify_link(player: GuildPlayer) -> str:
    cur = player.current
    if cur is None:
        return ""
    if cur.origin_url:
        return cur.origin_url
    q = urllib.parse.quote(cur.title)
    return f"https://open.spotify.com/search/{q}"


def _sub_signature(player: GuildPlayer) -> str:
    cur = player.current
    if cur is None:
        return "none"
    paused = bool(player.voice and player.voice.is_paused())
    return f"{cur.webpage_url}|{int(elapsed_seconds(player)) // 5}|{paused}|{len(player.queue)}"


async def _edit_typed_panel(bot, kind: str, player: GuildPlayer,
                            view: discord.ui.LayoutView):
    """常設パネル（V2）を描き直す。旧形式（embed）なら貼り替えて移行する。"""
    loc = store.panel_loc(kind, player.guild_id)
    if not loc:
        return
    try:
        channel = bot.get_channel(loc["channel"])
        if channel is None:
            channel = await bot.fetch_channel(loc["channel"])
        message = await channel.fetch_message(loc["message"])
        if not message.flags.components_v2:
            try:
                await message.delete()
            except discord.NotFound:
                pass
            msg = await channel.send(view=view)
            store.save_panel_loc(kind, player.guild_id, channel.id, msg.id)
        else:
            await message.edit(view=view)
    except discord.NotFound:
        store.drop_panel_loc(kind, player.guild_id)
    except Exception:
        pass


def _is_v2_message(interaction: discord.Interaction) -> bool:
    """操作されたパネルメッセージがV2形式かどうか（旧形式は編集できない）。"""
    msg = interaction.message
    return bool(msg and msg.flags.components_v2)


async def update_sub_panel(bot: commands.Bot, player: GuildPlayer, force: bool = False):
    """サブパネルを現在の曲・進捗で更新する（変化が無い時は編集しない）。"""
    if not store.panel_loc("sub_panels", player.guild_id):
        return
    sig = _sub_signature(player)
    if not force and sig == player.sub_sig:
        return
    player.sub_sig = sig
    await _edit_typed_panel(bot, "sub_panels", player,
                            SubPanelView(bot, player))


class SubPanelView(discord.ui.LayoutView):
    """サブパネル（Components V2・更新ボタンのみ）。

    timeout=None + 固定custom_id。player=None は永続登録用の空表示。
    """

    def __init__(self, bot: commands.Bot, player: Optional[GuildPlayer] = None):
        super().__init__(timeout=None)
        self.bot = bot
        container = discord.ui.Container(accent_colour=0x1DB954)
        esc = discord.utils.escape_markdown
        cur = player.current if player else None
        if cur is None:
            container.add_item(discord.ui.TextDisplay(
                "## 🎧 再生中の曲\n再生中の曲はありません。"))
        else:
            container.add_item(discord.ui.TextDisplay(
                f"## 🎧 再生中の曲\n**{esc(cur.title)}**"))
            if cur.thumbnail:
                container.add_item(discord.ui.MediaGallery(
                    discord.MediaGalleryItem(cur.thumbnail)))
            paused = bool(player.voice and player.voice.is_paused())
            if cur.duration:
                state = "⏸ 一時停止中" if paused else "▶️ 再生中"
                progress = (f"**進捗**\n{state}　"
                            f"{format_seconds(elapsed_seconds(player))} / "
                            f"{cur.duration_text()}\n{progress_bar(player)}")
            else:
                progress = "**進捗**\n🔴 ライブ/長さ不明の曲です"
            links = [f"[YouTubeで開く]({cur.webpage_url})"]
            if cur.source == "spotify" or cur.origin_url:
                links.insert(0, f"[Spotifyで開く]({_spotify_link(player)})")
            else:
                links.append(f"[Spotifyで探す]({_spotify_link(player)})")
            container.add_item(discord.ui.TextDisplay(
                progress + "\n\n**リンク**\n" + " ｜ ".join(links) +
                f"\n\nリクエスト: {esc(cur.requester or '-')}　"
                f"待機中: {len(player.queue)} 曲"))
        container.add_item(discord.ui.Separator())
        btn = discord.ui.Button(custom_id="super_music:sub_refresh",
                                label="更新", emoji="🔄", style=discord.ButtonStyle.secondary)
        btn.callback = self._on_refresh
        container.add_item(discord.ui.ActionRow(btn))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 利用停止中のサーバー・ユーザーは操作できない（オーナーは通る）
        return await check_interaction_allowed(interaction)

    async def _on_refresh(self, interaction: discord.Interaction):
        player = get_player(interaction.guild_id)
        player.sub_sig = ""  # 強制更新
        if not _is_v2_message(interaction):
            # 旧形式パネルは編集できないので、貼り替え更新に回す
            await _safe_defer(interaction)
            await update_sub_panel(self.bot, player, force=True)
            return
        if not interaction.response.is_done():
            try:
                await interaction.response.edit_message(
                    view=SubPanelView(self.bot, player))
            except discord.NotFound:
                pass
        player.sub_sig = _sub_signature(player)


_subpanel_loop_task: Optional[asyncio.Task] = None


async def _subpanel_tick(bot: commands.Bot):
    while True:
        await asyncio.sleep(15)
        try:
            for gid in store.all_panel_locs("sub_panels"):
                player = get_player(int(gid))
                if player.current is not None:
                    await update_sub_panel(bot, player)
        except Exception:
            pass


def ensure_subpanel_loop(bot: commands.Bot):
    """サブパネルの進捗を15秒ごとに進める定期タスク（多重起動防止付き）。"""
    global _subpanel_loop_task
    if _subpanel_loop_task is None or _subpanel_loop_task.done():
        _subpanel_loop_task = asyncio.create_task(_subpanel_tick(bot))


# ---------------------------------------------------------------- 統計パネル
def _fmt_total_seconds(total: int) -> str:
    total = int(total or 0)
    h, rem = divmod(total, 3600)
    m, _s = divmod(rem, 60)
    if h:
        return f"{h}時間{m}分"
    if m:
        return f"{m}分"
    return f"{total}秒"


def _truncate(text, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def track_detail_embed(key: str, rec: dict) -> discord.Embed:
    from datetime import datetime, timedelta, timezone
    title = rec.get("title") or "（タイトル不明）"
    embed = discord.Embed(title=f"🎵 {_truncate(title, 240)}", color=0x1DB954)
    if rec.get("thumbnail"):
        embed.set_thumbnail(url=rec["thumbnail"])
    count = int(rec.get("count", 0))
    dur = int(rec.get("duration") or 0)
    if rec.get("uploader"):
        embed.add_field(name="作者", value=_truncate(rec["uploader"], 100),
                        inline=False)
    embed.add_field(name="再生回数", value=f"{count}回", inline=True)
    if dur:
        embed.add_field(name="曲の長さ", value=format_seconds(dur), inline=True)
        embed.add_field(name="累計再生時間", value=_fmt_total_seconds(dur * count),
                        inline=True)
    links = [f"[YouTubeで開く]({key})"]
    origin = rec.get("origin_url") or ""
    if origin:
        links.insert(0, f"[Spotifyで開く]({origin})")
    else:
        q = urllib.parse.quote(title)
        links.append(f"[Spotifyで探す](https://open.spotify.com/search/{q})")
    embed.add_field(name="リンク", value=" ｜ ".join(links), inline=False)
    last = int(rec.get("last_played") or 0)
    if last:
        dt = datetime.fromtimestamp(last, timezone(timedelta(hours=9)))
        embed.set_footer(text=f"最後に流れた: {dt.month}月{dt.day}日 {dt:%H:%M}")
    return embed


class StatsPanelView(discord.ui.LayoutView):
    """統計パネル（Components V2・ランキング曲の詳細セレクト）。

    timeout=None + 固定custom_id。guild_id=None は永続登録用の空表示。
    """

    def __init__(self, bot: commands.Bot, guild_id: Optional[int] = None):
        super().__init__(timeout=None)
        self.bot = bot
        container = discord.ui.Container(accent_colour=0x5865F2)
        esc = discord.utils.escape_markdown
        st = store.get_stats(guild_id) if guild_id is not None else {}
        total = int(st.get("total_plays", 0))
        if total <= 0:
            body = ("## 📊 音楽統計（全期間）\n"
                    "まだ再生記録がありません。\n"
                    "曲を再生すると、ここに統計がたまっていきます。")
        else:
            body = ("## 📊 音楽統計（全期間）\n"
                    f"🎵 総再生曲数　**{total}曲**\n"
                    f"⏱️ 総再生時間　**{_fmt_total_seconds(st.get('total_seconds', 0))}**")
            tops = store.top_tracks(guild_id, 10)
            if tops:
                lines = [f"{i}. {esc(_truncate(rec.get('title') or '（タイトル不明）', 55))}"
                         f"（{int(rec.get('count', 0))}回）"
                         for i, (_key, rec) in enumerate(tops, 1)]
                body += "\n\n**🏆 よく流れる曲 TOP10**\n" + "\n".join(lines)
            users = store.top_users(guild_id, 5)
            if users:
                lines = [f"{i}. {esc(name)}（{count}曲）"
                         for i, (name, count) in enumerate(users, 1)]
                body += "\n\n**👤 リクエストが多い人 TOP5**\n" + "\n".join(lines)
            body += "\n\n-# 曲が再生されるたびに自動で更新されます"
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator())
        options = []
        if guild_id is not None:
            for i, (key, rec) in enumerate(store.top_tracks(guild_id, 25), 1):
                if len(key) > 100:
                    continue  # セレクト値の上限（100文字）を超えるURLは載せない
                options.append(discord.SelectOption(
                    label=_truncate(f"{i}. {rec.get('title') or '（タイトル不明）'}", 100),
                    description=f"{int(rec.get('count', 0))}回再生",
                    value=key))
        if not options:
            options = [discord.SelectOption(label="まだ再生記録がありません",
                                            value="__none__")]
        sel = discord.ui.Select(
            custom_id="super_music:stats_detail",
            placeholder="🏆 ランキングから曲を選ぶと詳細が出ます",
            min_values=1, max_values=1, options=options)
        sel.callback = self._on_pick
        container.add_item(discord.ui.ActionRow(sel))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 利用停止中のサーバー・ユーザーは操作できない（オーナーは通る）
        return await check_interaction_allowed(interaction)

    async def _on_pick(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values") or []
        key = values[0] if values else ""
        if key in ("", "__none__"):
            # 記録が無い時（や再起動直後）は、パネルを最新状態に描き直す
            if not _is_v2_message(interaction):
                await _safe_defer(interaction)
                await _edit_typed_panel(
                    self.bot, "stats_panels", get_player(interaction.guild_id),
                    StatsPanelView(self.bot, interaction.guild_id))
                return
            try:
                await interaction.response.edit_message(
                    view=StatsPanelView(self.bot, interaction.guild_id))
            except discord.NotFound:
                pass
            return
        rec = store.get_stats(interaction.guild_id).get("tracks", {}).get(key)
        if rec is None:
            try:
                await interaction.response.send_message(
                    "その曲の記録が見つかりませんでした。", ephemeral=True)
            except discord.NotFound:
                pass
            return
        try:
            await interaction.response.send_message(
                embed=track_detail_embed(key, rec), ephemeral=True)
        except discord.NotFound:
            pass


def _stats_signature(guild_id: int) -> str:
    st = store.get_stats(guild_id)
    return f"{int(st.get('total_plays', 0))}|{int(st.get('total_seconds', 0))}"


async def update_stats_panel(bot: commands.Bot, player: GuildPlayer):
    """曲の再生開始に合わせて統計パネルを書き換える（変化が無い時は編集しない）。"""
    if not store.panel_loc("stats_panels", player.guild_id):
        return
    sig = _stats_signature(player.guild_id)
    if sig == player.stats_sig:
        return
    player.stats_sig = sig
    await _edit_typed_panel(bot, "stats_panels", player,
                            StatsPanelView(bot, player.guild_id))


# ---------------------------------------------------------------- 歌詞パネル
async def update_lyrics_panel(bot: commands.Bot, player: GuildPlayer):
    """曲が変わった時に歌詞パネルを更新する（キャッシュがあれば即、無ければ取得）。"""
    if not store.panel_loc("lyrics_panels", player.guild_id):
        return
    if player.current is None:
        await _edit_typed_panel(bot, "lyrics_panels", player,
                                LyricsPanelView(bot, player))
        return
    text = await lyrics_mod.fetch_lyrics(player.current)
    await _edit_typed_panel(bot, "lyrics_panels", player,
                            LyricsPanelView(bot, player, text))


class LyricsCandidateView(discord.ui.View):
    """歌詞候補の選択用（セレクトメニュー式・該当なしキャンセル付き）。"""

    def __init__(self, candidates: list, on_pick):
        super().__init__(timeout=180)
        self.candidates = candidates
        self.on_pick = on_pick
        options = []
        for i, c in enumerate(candidates):
            label = f"{c['track']} / {c['artist']}"[:100]
            desc_parts = []
            if c.get("duration"):
                d = int(c["duration"])
                desc_parts.append(f"{d // 60}:{d % 60:02d}")
            if c.get("album"):
                desc_parts.append(str(c["album"]))
            options.append(discord.SelectOption(
                label=label, value=str(i),
                description=(" ・ ".join(desc_parts)[:100] or None)))
        options.append(discord.SelectOption(
            label="該当なし・キャンセル", value="cancel", emoji="✖️",
            description="どれも違う場合はこれ（パネルは変更しません）"))
        sel = discord.ui.Select(
            placeholder="表示する歌詞を選んでください",
            options=options, custom_id="super_music:lyrics_pick")
        sel.callback = self._picked
        self.add_item(sel)

    async def _picked(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values") or ["cancel"]
        if values[0] == "cancel":
            if not interaction.response.is_done():
                await interaction.response.edit_message(
                    content="✖️ キャンセルしました（パネルは変更していません）",
                    view=None)
            return
        await self.on_pick(interaction, self.candidates[int(values[0])])


class LyricsSearchModal(discord.ui.Modal, title="歌詞を手動検索"):
    """作者＋曲名を入力して歌詞を探し、再生中の曲の歌詞として表示する。"""

    artist = discord.ui.TextInput(
        label="アーティスト名（作者）", required=True, max_length=100,
        placeholder="例: 米津玄師")
    song = discord.ui.TextInput(
        label="曲名", required=True, max_length=100,
        placeholder="例: Lemon")

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        artist = str(self.artist.value or "").strip()
        song = str(self.song.value or "").strip()
        cands = await lyrics_mod.search_lyrics_candidates(artist, song)
        if not cands:
            await update_lyrics_search_panel(self.bot, interaction.guild_id,
                                             artist, song, None)
            try:
                await interaction.followup.send(
                    f"🎤 「{artist} / {song}」の歌詞は見つかりませんでした。"
                    "表記（英語/日本語・正式名）を変えて試してみてください",
                    ephemeral=True)
            except discord.NotFound:
                pass
            return

        bot = self.bot

        async def _pick(itx: discord.Interaction, cand: dict):
            await update_lyrics_search_panel(
                bot, itx.guild_id, cand["artist"], cand["track"], cand["text"])
            if not itx.response.is_done():
                await itx.response.edit_message(
                    content=(f"🎤 「{cand['artist']} / {cand['track']}」の"
                             "歌詞を検索パネルに表示しました"),
                    view=None)

        try:
            await interaction.followup.send(
                f"🔍 {len(cands)}件見つかりました。表示する歌詞を選んでください",
                view=LyricsCandidateView(cands, _pick), ephemeral=True)
        except discord.NotFound:
            pass


class LyricsPanelView(discord.ui.LayoutView):
    """歌詞パネル（Components V2・表示/更新ボタン）。

    timeout=None + 固定custom_id。player=None は永続登録用の空表示。
    """

    def __init__(self, bot: commands.Bot,
                 player: Optional[GuildPlayer] = None,
                 text: Optional[str] = None, fetched: bool = True,
                 loading: bool = False):
        super().__init__(timeout=None)
        self.bot = bot
        container = discord.ui.Container(accent_colour=0xFF6B9D)
        esc = discord.utils.escape_markdown
        cur = player.current if player else None
        if cur is None:
            body = "## 🎤 歌詞\n再生中の曲はありません。"
        else:
            if loading:
                lyrics_text = "🎤 歌詞を取得中…"
            elif text:
                lyrics_text = text[:3700]
            elif fetched:
                lyrics_text = "この曲の歌詞は見つかりませんでした。"
            else:
                lyrics_text = "下の「歌詞を表示 / 更新」ボタンで取得します。"
            body = f"## 🎤 歌詞\n**曲**\n{esc(cur.title)}\n\n{lyrics_text}"
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator())
        btn = discord.ui.Button(custom_id="super_music:lyrics_refresh",
                                label="歌詞を表示 / 更新", emoji="🎤",
                                style=discord.ButtonStyle.primary)
        btn.callback = self._on_refresh
        container.add_item(discord.ui.ActionRow(btn))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 利用停止中のサーバー・ユーザーは操作できない（オーナーは通る）
        return await check_interaction_allowed(interaction)

    async def _on_refresh(self, interaction: discord.Interaction):
        player = get_player(interaction.guild_id)
        if not _is_v2_message(interaction):
            # 旧形式パネルは編集できないので、貼り替え更新に回す
            await _safe_defer(interaction)
            await update_lyrics_panel(self.bot, player)
            return
        if player.current is None:
            if not interaction.response.is_done():
                try:
                    await interaction.response.edit_message(
                        view=LyricsPanelView(self.bot, player))
                except discord.NotFound:
                    pass
            return
        # 先に「取得中」で応答してから、取得後にパネルメッセージ自体を書き換える
        if not interaction.response.is_done():
            try:
                await interaction.response.edit_message(
                    view=LyricsPanelView(self.bot, player, loading=True))
            except discord.NotFound:
                return
        text = await lyrics_mod.fetch_lyrics(player.current)
        if interaction.message is not None:
            try:
                await interaction.message.edit(
                    view=LyricsPanelView(self.bot, player, text))
            except discord.NotFound:
                pass


# ---------------------------------------------------------------- 歌詞検索パネル（手動専用・自動更新なし）
async def update_lyrics_search_panel(bot: commands.Bot, guild_id: int,
                                     artist: str, song: str,
                                     text: Optional[str]):
    store.set_lyrics_search(guild_id, artist, song, text)
    await _edit_typed_panel(bot, "lyrics_search_panels", get_player(guild_id),
                            LyricsSearchPanelView(bot, guild_id))


class LyricsSearchPanelView(discord.ui.LayoutView):
    """歌詞検索パネル（Components V2・検索/手動更新ボタン）。

    timeout=None + 固定custom_id。guild_id=None は永続登録用の空表示。
    """

    def __init__(self, bot: commands.Bot, guild_id: Optional[int] = None):
        super().__init__(timeout=None)
        self.bot = bot
        container = discord.ui.Container(accent_colour=0xFF6B9D)
        esc = discord.utils.escape_markdown
        state = store.get_lyrics_search(guild_id) if guild_id is not None else None
        if state is None:
            body = ("## 🔍 歌詞検索\n"
                    "下のボタンからアーティスト名と曲名を入力すると、歌詞を表示します。\n"
                    "このパネルは自動では変わりません（検索した時だけ更新されます）。\n"
                    "表示した歌詞は、次の検索までそのまま残ります。")
        else:
            lyrics_text = (state.get("text") or
                           "この曲の歌詞は見つかりませんでした。")
            body = ("## 🔍 歌詞検索\n**曲**\n"
                    f"{esc(state.get('artist', ''))} / {esc(state.get('song', ''))}"
                    f"\n\n{lyrics_text[:3700]}")
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator())
        btn = discord.ui.Button(custom_id="super_music:lyrics_search_open",
                                label="歌詞を検索（アーティスト＋曲名）", emoji="🔍",
                                style=discord.ButtonStyle.primary)
        btn.callback = self._on_search
        btn2 = discord.ui.Button(custom_id="super_music:lyrics_search_refresh",
                                 label="手動更新", emoji="🔄",
                                 style=discord.ButtonStyle.secondary)
        btn2.callback = self._on_refresh
        container.add_item(discord.ui.ActionRow(btn, btn2))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 利用停止中のサーバー・ユーザーは操作できない（オーナーは通る）
        return await check_interaction_allowed(interaction)

    async def _on_search(self, interaction: discord.Interaction):
        if not interaction.response.is_done():
            await interaction.response.send_modal(LyricsSearchModal(self.bot))

    async def _on_refresh(self, interaction: discord.Interaction):
        """最後に検索した条件でもう一度探して、パネルの表示を更新する。"""
        gid = interaction.guild_id
        state = store.get_lyrics_search(gid)
        if state is None:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "まだ検索されていません。"
                    "先に「歌詞を検索（アーティスト＋曲名）」から探してください",
                    ephemeral=True)
            return
        artist, song = state.get("artist", ""), state.get("song", "")
        await _safe_defer(interaction)
        cands = await lyrics_mod.search_lyrics_candidates(artist, song)
        new_text = None
        if cands:
            pick = next((c for c in cands
                         if c["track"] == song and c["artist"] == artist),
                        cands[0])
            artist, song, new_text = pick["artist"], pick["track"], pick["text"]
        await update_lyrics_search_panel(self.bot, gid, artist, song, new_text)
        try:
            if new_text:
                await interaction.followup.send(
                    f"🔄 「{artist} / {song}」の歌詞でパネルを更新しました",
                    ephemeral=True)
            else:
                await interaction.followup.send(
                    f"🔄 更新しましたが、「{artist} / {song}」の歌詞は"
                    "見つかりませんでした", ephemeral=True)
        except discord.NotFound:
            pass


# ---------------------------------------------------------------- 汎用: 安全な defer
async def _safe_defer(interaction: discord.Interaction):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)


# ---------------------------------------------------------------- 曲追加モーダル
class AddSongModal(discord.ui.Modal, title="曲を追加"):
    query = discord.ui.TextInput(
        label="曲名 / YouTube・SoundCloud URL / Spotifyリンク",
        placeholder="例: YOASOBI アイドル",
        max_length=300,
    )

    def __init__(self, bot: commands.Bot, priority: bool = False):
        super().__init__(title="割り込み予約（次に再生）" if priority else "曲を追加")
        self.bot = bot
        self.priority = priority

    async def on_submit(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        player = get_player(interaction.guild_id)
        query = str(self.query.value)
        try:
            await ensure_voice(player, interaction.user)
            if self.priority:
                added, note = await add_query_priority(
                    self.bot, player, query,
                    interaction.user.display_name, text_channel_id=interaction.channel_id)
            else:
                added, note = await add_query(
                    self.bot, player, query,
                    interaction.user.display_name, text_channel_id=interaction.channel_id)
        except Exception as e:
            try:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)
            except discord.NotFound:
                pass
            return
        mark = "⏭️ 割り込み予約しました" if self.priority else "✅ 追加しました"
        if len(added) == 1:
            msg = f"{mark}: **{added[0].title}**"
        elif len(added) > 1:
            msg = f"{mark}: {len(added)}曲"
        else:
            msg = ""  # プレイリスト逐次追加中などは note 側が案内する
        if note:
            msg = f"{msg}\n{note}" if msg else note
        try:
            await interaction.followup.send(msg, ephemeral=True)
        except discord.NotFound:
            pass


class SongSearchModal(discord.ui.Modal, title="曲を検索"):
    keyword = discord.ui.TextInput(
        label="検索キーワード（曲名・アーティスト名）",
        placeholder="例: YOASOBI アイドル",
        max_length=200,
    )

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        text = str(self.keyword.value or "").strip()
        if not text:
            try:
                await interaction.followup.send(
                    "キーワードを入力してください", ephemeral=True)
            except discord.NotFound:
                pass
            return
        try:
            tracks, query = await search_deck(
                text, interaction.user.display_name)
        except Exception as e:
            try:
                await interaction.followup.send(
                    f"❌ YouTube検索に失敗しました。\n理由: {str(e)[:300]}",
                    ephemeral=True)
            except discord.NotFound:
                pass
            return
        if not tracks:
            try:
                await interaction.followup.send(
                    "❌ 曲が見つかりませんでした。キーワードを変えて試してください",
                    ephemeral=True)
            except discord.NotFound:
                pass
            return
        view = SearchPickView(self.bot, interaction.guild_id, tracks,
                              interaction.user.id,
                              interaction.user.display_name,
                              interaction.channel_id, query,
                              label="🔍 曲検索")
        msg = await interaction.followup.send(
            embed=search_result_embed(tracks[0], 0, len(tracks), query),
            view=view, ephemeral=True)
        view.message = msg


# ---------------------------------------------------------------- マイリスト
class MylistImportModal(discord.ui.Modal, title="プレイリストをマイリストに保存"):
    name = discord.ui.TextInput(
        label="保存先リスト名（新しい名前で新規作成・同じ名前で追加）",
        placeholder="例: 失恋ソング",
        max_length=50,
    )
    url = discord.ui.TextInput(
        label="プレイリストURL（YouTube / Spotify / SoundCloud）",
        placeholder="https://www.youtube.com/playlist?list=...",
        max_length=500,
    )

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        name = str(self.name.value).strip()
        url = str(self.url.value).strip()
        try:
            if not name:
                await interaction.followup.send("リスト名を入力してください", ephemeral=True)
                return
            if not is_playlist_query(url):
                await interaction.followup.send(
                    "プレイリストのURLを入れてください（YouTube / Spotify / SoundCloud）",
                    ephemeral=True)
                return
            tracks, _note = await resolve_query(url, interaction.user.display_name)
            added = store.import_to_mylist(
                interaction.user.id, name, [t.to_dict() for t in tracks])
            total = len(store.mylists(interaction.user.id).get(name, []))
            await interaction.followup.send(
                f"📂 マイリスト「{name}」に **{added}曲** を保存しました（全{total}曲）",
                ephemeral=True)
        except Exception as e:
            try:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)
            except discord.NotFound:
                pass


class MylistView(discord.ui.View):
    """マイリスト操作（押した人専用の一時View）。

    リスト選択 → 再生 / 再生中の曲を追加 / 削除。URL取込はモーダルから。
    """

    def __init__(self, bot: commands.Bot, user_id: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.user_id = user_id
        self.selected: Optional[str] = None
        lists = store.mylists(user_id)
        if lists:
            options = [
                discord.SelectOption(label=f"{name}（{len(tracks)}曲）", value=name)
                for name, tracks in list(lists.items())[:25]
            ]
            sel = discord.ui.Select(placeholder="リストを選んでください", options=options)
            sel.callback = self._on_pick
            self.add_item(sel)
        btn_play = discord.ui.Button(label="再生", emoji="▶️", style=discord.ButtonStyle.primary)
        btn_play.callback = self._play
        self.add_item(btn_play)
        btn_add = discord.ui.Button(label="再生中の曲を追加", emoji="➕")
        btn_add.callback = self._add_current
        self.add_item(btn_add)
        btn_import = discord.ui.Button(label="URLから保存", emoji="📥")
        btn_import.callback = self._import
        self.add_item(btn_import)
        btn_delete = discord.ui.Button(label="リストを削除", emoji="🗑️", style=discord.ButtonStyle.danger)
        btn_delete.callback = self._delete
        self.add_item(btn_delete)

    async def _on_pick(self, interaction: discord.Interaction):
        self.selected = interaction.data["values"][0]
        try:
            await interaction.response.send_message(
                f"📂 「{self.selected}」を選択中（曲数: "
                f"{len(store.mylists(self.user_id).get(self.selected, []))}曲）",
                ephemeral=True)
        except discord.NotFound:
            pass

    async def _play(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        try:
            if not self.selected:
                await interaction.followup.send("先にリストを選んでください", ephemeral=True)
                return
            if not can_control(interaction):
                await interaction.followup.send(
                    "再生にはDJロール（または管理者）が必要です", ephemeral=True)
                return
            tracks = [Track.from_dict(t, interaction.user.display_name)
                      for t in store.mylists(self.user_id).get(self.selected, [])]
            if not tracks:
                await interaction.followup.send("そのリストは空です", ephemeral=True)
                return
            player = get_player(interaction.guild_id)
            await ensure_voice(player, interaction.user)
            await add_tracks(self.bot, player, tracks,
                             text_channel_id=interaction.channel_id)
            await interaction.followup.send(
                f"📂 「{self.selected}」から {len(tracks)}曲 を追加しました", ephemeral=True)
        except Exception as e:
            try:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)
            except discord.NotFound:
                pass

    async def _add_current(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        try:
            if not self.selected:
                await interaction.followup.send("先にリストを選んでください", ephemeral=True)
                return
            player = get_player(interaction.guild_id)
            if not player.current:
                await interaction.followup.send("再生中の曲がありません", ephemeral=True)
                return
            if store.add_to_mylist(self.user_id, self.selected, player.current.to_dict()):
                await interaction.followup.send(
                    f"📂 「{self.selected}」に **{player.current.title}** を追加しました",
                    ephemeral=True)
            else:
                await interaction.followup.send("そのリストがありません", ephemeral=True)
        except discord.NotFound:
            pass

    async def _import(self, interaction: discord.Interaction):
        if not interaction.response.is_done():
            await interaction.response.send_modal(MylistImportModal(self.bot))

    async def _delete(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        try:
            if not self.selected:
                await interaction.followup.send("先にリストを選んでください", ephemeral=True)
                return
            store.delete_mylist(self.user_id, self.selected)
            await interaction.followup.send(
                f"🗑 マイリスト「{self.selected}」を削除しました", ephemeral=True)
            self.selected = None
        except discord.NotFound:
            pass


# ---------------------------------------------------------------- フィルター選択
class FilterView(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=180)
        self.bot = bot
        select = discord.ui.Select(
            placeholder="フィルターを選んでください（次曲から適用）",
            options=[discord.SelectOption(label=FILTERS[k]["label"], value=k,
                                          default=False)
                     for k in FILTER_ORDER])
        select.callback = self._on_pick
        self.add_item(select)

    async def _on_pick(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        player = get_player(interaction.guild_id)
        player.filter_key = interaction.data["values"][0]
        try:
            await interaction.followup.send(
                f"🎛 フィルターを **{filter_label(player.filter_key)}** にしました（次曲から適用）",
                ephemeral=True)
        except discord.NotFound:
            pass
        await _redraw(self.bot, player)


# ---------------------------------------------------------------- 音量選択
class VolumeView(discord.ui.View):
    PRESETS = [0, 25, 50, 75, 100, 125, 150, 175, 200]

    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=180)
        self.bot = bot
        select = discord.ui.Select(
            placeholder="音量を選んでください（0-200%）",
            options=[discord.SelectOption(label=f"{v}%", value=str(v))
                     for v in self.PRESETS])
        select.callback = self._on_pick
        self.add_item(select)

    async def _on_pick(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        player = get_player(interaction.guild_id)
        applied = set_volume(player, int(interaction.data["values"][0]))
        try:
            await interaction.followup.send(f"🔊 音量を {applied}% にしました", ephemeral=True)
        except discord.NotFound:
            pass
        await _redraw(self.bot, player)


# ---------------------------------------------------------------- キュー削除選択
class QueueRemoveView(discord.ui.View):
    def __init__(self, bot: commands.Bot, player: GuildPlayer):
        super().__init__(timeout=180)
        self.bot = bot
        options = [discord.SelectOption(
            label=f"{i + 1}. {t.title}"[:100], value=str(i))
            for i, t in enumerate(player.queue[:25])]
        select = discord.ui.Select(
            placeholder="削除する曲を選んでください（複数選択OK）",
            options=options, min_values=1, max_values=len(options))
        select.callback = self._on_pick
        self.add_item(select)

    async def _on_pick(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        player = get_player(interaction.guild_id)
        indices = []
        for v in (interaction.data or {}).get("values") or []:
            try:
                indices.append(int(v))
            except (TypeError, ValueError):
                pass
        removed = player.remove_many(indices)
        if removed:
            if len(removed) == 1:
                content = f"🗑 キューから **{removed[0].title}** を削除しました"
            else:
                titles = "\n".join(f"・{_truncate(t.title, 60)}"
                                   for t in removed[:10])
                if len(removed) > 10:
                    titles += f"\n・他{len(removed) - 10}曲"
                content = (f"🗑 キューから **{len(removed)}曲** を削除しました\n"
                           f"{titles}")
        else:
            content = "その曲は既にキューにありません"
        try:
            if player.queue:
                await interaction.edit_original_response(
                    content=content + "\n\n続けて削除できます:",
                    view=QueueRemoveView(self.bot, player))
            else:
                await interaction.edit_original_response(
                    content=content + "\n\nキューが空になりました",
                    view=discord.ui.View())
        except discord.NotFound:
            pass
        await _redraw(self.bot, player)


# ---------------------------------------------------------------- 汎用: 曲ピック
class TrackPickView(discord.ui.View):
    """曲リストから1つ選ばせる汎用View。handler(interaction, index) を呼ぶ。"""

    def __init__(self, bot: commands.Bot, tracks: list, handler, placeholder: str):
        super().__init__(timeout=180)
        self.bot = bot
        self.handler = handler
        options = [discord.SelectOption(
            label=(f"{i + 1}. {t.get('title', '（タイトル不明）')}")[:100], value=str(i))
            for i, t in enumerate(tracks[:25])]
        select = discord.ui.Select(placeholder=placeholder, options=options)
        select.callback = self._on_pick
        self.add_item(select)

    async def _on_pick(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        await self.handler(interaction, int(interaction.data["values"][0]))


class NamePickView(discord.ui.View):
    """名前リスト（マイリスト名など）から1つ選ばせる汎用View。"""

    def __init__(self, bot: commands.Bot, names: list, handler, placeholder: str):
        super().__init__(timeout=180)
        self.bot = bot
        self.handler = handler
        options = [discord.SelectOption(label=n[:100], value=n) for n in names[:25]]
        select = discord.ui.Select(placeholder=placeholder, options=options)
        select.callback = self._on_pick
        self.add_item(select)

    async def _on_pick(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        await self.handler(interaction, interaction.data["values"][0])


# ---------------------------------------------------------------- 設定
class AutoplaySeedModal(discord.ui.Modal, title="種曲を追加"):
    seed = discord.ui.TextInput(
        label="アーティスト名・曲名・プレイリストのURL",
        placeholder="例: ヨルシカ / Ado / SpotifyプレイリストのURL",
        max_length=200, required=True)

    def __init__(self, bot: commands.Bot, guild_id: int):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id

    async def on_submit(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        if not can_change_setting(interaction, "autoplay_seeds"):
            try:
                await interaction.followup.send(
                    "🔐 種曲の変更は設定変更ロール所持者か管理者のみです", ephemeral=True)
            except discord.NotFound:
                pass
            return
        raw = str(self.seed.value or "").strip()
        cfg = store.guild_config(self.guild_id)
        seeds = effective_seeds(cfg)
        if raw in seeds:
            msg = "🌱 その種曲は既に登録されています"
        else:
            seeds.append(raw)
            store.set_guild_config(self.guild_id,
                                   autoplay_seeds=seeds, autoplay_seed="")
            get_player(self.guild_id).seed_pool = []
            msg = f"🌱 種曲に「{raw}」を追加しました（現在{len(seeds)}件）"
        try:
            await interaction.followup.send(msg, ephemeral=True)
        except discord.NotFound:
            pass


class SeedManageView(discord.ui.View):
    """種曲リストの管理（一覧から選んで削除／ボタンで追加・全解除）。"""

    def __init__(self, bot: commands.Bot, guild_id: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        seeds = effective_seeds(store.guild_config(guild_id))
        if seeds:
            options = [
                discord.SelectOption(label=f"{i + 1}. {s}"[:100], value=str(i))
                for i, s in enumerate(seeds[:25])
            ]
            select = discord.ui.Select(
                placeholder="🌱 種曲（選ぶと削除します）",
                options=options, custom_id="super_music:seed_remove")
            select.callback = self._remove
            self.add_item(select)
        add_btn = discord.ui.Button(
            label="➕ 種曲を追加", style=discord.ButtonStyle.primary,
            custom_id="super_music:seed_add")
        add_btn.callback = self._add
        self.add_item(add_btn)
        if seeds:
            clear_btn = discord.ui.Button(
                label="🗑 全て解除", style=discord.ButtonStyle.danger,
                custom_id="super_music:seed_clear")
            clear_btn.callback = self._clear
            self.add_item(clear_btn)

    def _save(self, seeds: list[str]):
        store.set_guild_config(self.guild_id,
                               autoplay_seeds=seeds, autoplay_seed="")
        get_player(self.guild_id).seed_pool = []

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if can_change_setting(interaction, "autoplay_seeds"):
            return True
        try:
            await interaction.response.send_message(
                "🔐 種曲の変更は設定変更ロール所持者か管理者のみです", ephemeral=True)
        except Exception:
            pass
        return False

    async def _remove(self, interaction: discord.Interaction):
        if not await self._guard(interaction):
            return
        try:
            idx = int(interaction.data["values"][0])
        except Exception:
            return
        seeds = effective_seeds(store.guild_config(self.guild_id))
        if 0 <= idx < len(seeds):
            removed = seeds.pop(idx)
            self._save(seeds)
            await interaction.response.send_message(
                f"🌱 種曲「{removed}」を削除しました（残り{len(seeds)}件）",
                ephemeral=True)
        else:
            await interaction.response.send_message(
                "⚠️ 一覧が古くなっています。もう一度開いてください", ephemeral=True)

    async def _add(self, interaction: discord.Interaction):
        if not await self._guard(interaction):
            return
        await interaction.response.send_modal(
            AutoplaySeedModal(self.bot, self.guild_id))

    async def _clear(self, interaction: discord.Interaction):
        if not await self._guard(interaction):
            return
        self._save([])
        await interaction.response.send_message(
            "🌱 種曲を全て解除しました（関連曲モードに戻ります）", ephemeral=True)


class SettingValueModal(discord.ui.Modal, title="設定値を入力"):
    value = discord.ui.TextInput(label="値", max_length=20)

    def __init__(self, bot: commands.Bot, guild_id: int, key: str, label: str):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.key = key
        self.value.label = label

    async def on_submit(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        if not can_change_setting(interaction, self.key):
            try:
                await interaction.followup.send(
                    "🔐 この設定の変更は設定変更ロール所持者か管理者のみです", ephemeral=True)
            except discord.NotFound:
                pass
            return
        raw = str(self.value.value).strip()
        try:
            if self.key == "dj_role_id":
                if raw == "":
                    store.set_guild_config(self.guild_id, dj_role_id=None)
                    msg = "DJロールを解除しました（全員操作可）"
                else:
                    role_id = int(raw.strip("<@&>"))
                    store.set_guild_config(self.guild_id, dj_role_id=role_id)
                    msg = f"DJロールを <@&{role_id}> に設定しました"
            elif self.key == "settings_role_id":
                if raw == "":
                    store.set_guild_config(self.guild_id, settings_role_id=None)
                    msg = "設定変更ロールを解除しました（危険な設定は管理者のみ変更可）"
                else:
                    role_id = int(raw.strip("<@&>"))
                    store.set_guild_config(self.guild_id, settings_role_id=role_id)
                    msg = f"設定変更ロールを <@&{role_id}> に設定しました"
            elif self.key == "default_volume":
                v = max(0, min(200, int(raw)))
                store.set_guild_config(self.guild_id, default_volume=v)
                get_player(self.guild_id).volume = v
                msg = f"デフォルト音量を {v}% にしました（次回起動時から初期値）"
            elif self.key in ("idle_seconds", "alone_seconds"):
                v = max(0, int(raw))
                store.set_guild_config(self.guild_id, **{self.key: v})
                label = "無再生時の自動退出" if self.key == "idle_seconds" else "BOTだけ残った時の自動退出"
                msg = f"{label}を {v} 秒にしました"
            else:
                msg = "不明な設定項目です"
        except ValueError:
            msg = "❌ 数字で入力してください（ロールはロールID、空欄で解除）"
        try:
            await interaction.followup.send(msg, ephemeral=True)
        except discord.NotFound:
            pass


class TextSettingModal(discord.ui.Modal, title="文章の設定"):
    """読み上げ文章などのテキスト設定用モーダル。"""

    value = discord.ui.TextInput(
        label="文章", required=False, max_length=200,
        style=discord.TextStyle.long)

    def __init__(self, bot: commands.Bot, guild_id: int, key: str, label: str):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.key = key
        self.value.label = label
        current = store.guild_config(guild_id).get(key)
        self.value.default = current or ""

    async def on_submit(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        if not can_change_setting(interaction, self.key):
            try:
                await interaction.followup.send(
                    "🔐 この設定の変更は設定変更ロール所持者か管理者のみです", ephemeral=True)
            except discord.NotFound:
                pass
            return
        raw = str(self.value.value or "").strip()
        store.set_guild_config(self.guild_id, **{self.key: raw})
        try:
            await interaction.followup.send(
                f"📝 文章を設定しました: {raw or '（空欄＝デフォルト）'}",
                ephemeral=True)
        except discord.NotFound:
            pass


class SettingsView(discord.ui.View):
    """ /設定 の入口。項目を選ぶとモーダル or 即時トグル。"""

    ITEMS = [
        ("dj_role_id", "DJロール（ID入力・空欄で解除）"),
        ("default_volume", "デフォルト音量（0-200）"),
        ("idle_seconds", "無再生時の自動退出（秒）"),
        ("alone_seconds", "BOTだけ残った時の自動退出（秒）"),
        ("stay_247", "24時間常駐モード ON/OFF"),
        ("announce", "再生開始のお知らせ ON/OFF"),
        ("repost_panel", "お知らせ後にパネルを再設置 ON/OFF"),
        ("autoplay", "関連曲オートプレイ ON/OFF"),
        ("silent_notify", "BOTのお知らせをサイレントにする ON/OFF"),
        ("ducking", "読み上げ中は音楽を自動で小さく ON/OFF"),
        ("announce_tts", "曲名アナウンス（読み上げBOTが読み上げ） ON/OFF"),
        ("announce_text", "曲名アナウンスの文章（{title}＝曲名）"),
        ("settings_role_id", "設定変更ロール（危険な設定の変更に必要）"),
        ("autoplay_seeds", "オートプレイの種曲リスト（複数登録可）"),
    ]

    def __init__(self, bot: commands.Bot, guild_id: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        cfg = store.guild_config(guild_id)
        options = []
        for key, label in self.ITEMS:
            desc = ""
            if key == "dj_role_id":
                desc = f"現在: {cfg.get('dj_role_id') or '未設定'}"
            elif key in ("default_volume", "idle_seconds", "alone_seconds"):
                desc = f"現在: {cfg.get(key)}"
            elif key == "stay_247":
                desc = f"現在: {'ON' if cfg.get('stay_247') else 'OFF'}"
            elif key == "announce":
                desc = f"現在: {'ON' if cfg.get('announce') else 'OFF'}"
            elif key == "repost_panel":
                desc = f"現在: {'ON' if cfg.get('repost_panel') else 'OFF'}"
            elif key == "autoplay":
                desc = f"現在: {'ON' if cfg.get('autoplay') else 'OFF'}"
            elif key == "silent_notify":
                desc = f"現在: {'ON' if cfg.get('silent_notify') else 'OFF'}"
            elif key == "ducking":
                desc = f"現在: {'ON' if cfg.get('ducking', True) else 'OFF'}"
            elif key == "announce_tts":
                desc = f"現在: {'ON' if cfg.get('announce_tts', True) else 'OFF'}"
            elif key == "announce_text":
                desc = "現在: " + (cfg.get("announce_text") or "次は、{title} です")
            elif key == "settings_role_id":
                desc = f"現在: {cfg.get('settings_role_id') or '未設定（管理者のみ）'}"
            elif key == "autoplay_seeds":
                _seeds = effective_seeds(cfg)
                desc = f"現在: {len(_seeds)}件登録" if _seeds else "現在: 未設定（関連曲モード）"
            options.append(discord.SelectOption(label=label, value=key, description=desc[:100]))
        select = discord.ui.Select(placeholder="変更する設定を選んでください", options=options)
        select.callback = self._on_pick
        self.add_item(select)

    async def _on_pick(self, interaction: discord.Interaction):
        key = interaction.data["values"][0]
        if not can_change_setting(interaction, key):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "🔐 この設定の変更は設定変更ロール所持者か管理者のみです"
                    "（危険な設定の場合）。通常の設定はDJロール/管理者権限に従います",
                    ephemeral=True)
            return
        if key == "announce_text":
            if not interaction.response.is_done():
                await interaction.response.send_modal(
                    TextSettingModal(self.bot, self.guild_id, key,
                                     "曲名アナウンスの文章（{title}＝曲名）"))
            return
        if key in ("stay_247", "announce", "repost_panel", "autoplay", "silent_notify", "ducking", "announce_tts"):
            await _safe_defer(interaction)
            cfg = store.guild_config(self.guild_id)
            new_val = not cfg.get(key, False)
            store.set_guild_config(self.guild_id, **{key: new_val})
            label = {"stay_247": "24時間常駐モード", "announce": "再生開始のお知らせ",
                     "repost_panel": "お知らせ後にパネルを再設置",
                     "autoplay": "関連曲オートプレイ",
                     "ducking": "読み上げ中は音楽を自動で小さく",
                     "announce_tts": "曲名アナウンス（読み上げBOT連携）",
                     "silent_notify": "BOTのお知らせをサイレントにする"}[key]
            try:
                await interaction.followup.send(
                    f"⚙️ {label} を **{'ON' if new_val else 'OFF'}** にしました", ephemeral=True)
            except discord.NotFound:
                pass
            return
        if key == "autoplay_seeds":
            await _safe_defer(interaction)
            seeds = effective_seeds(store.guild_config(self.guild_id))
            listing = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(seeds[:25]))
            if len(seeds) > 25:
                listing += f"\n…他{len(seeds) - 25}件"
            body = ("🌱 **種曲リスト**（何件でも登録できます）\n"
                    "種曲のアーティストの曲を集めてシャッフルし、20曲ずつ補充します。\n"
                    + (listing if listing else "（まだ登録がありません）"))
            try:
                await interaction.followup.send(
                    body, view=SeedManageView(self.bot, self.guild_id),
                    ephemeral=True)
            except discord.NotFound:
                pass
            return
        labels = dict(self.ITEMS)
        # モーダルは defer 前に返す必要があるため、未応答のまま send_modal する
        if not interaction.response.is_done():
            await interaction.response.send_modal(
                SettingValueModal(self.bot, self.guild_id, key, labels[key]))


# ---------------------------------------------------------------- 使い方パネル
HELP_SECTIONS = {
    "play": ("曲の流し方", "🎵",
             "**パネルから（おすすめ）**\n"
             "・「➕ 曲を追加」: 曲名・YouTube/SoundCloudのURL・Spotifyリンクを入力すると追加されます\n"
             "・「🔍 曲を検索」: キーワードで検索 → 候補をサムネイルで確認しながら複数選択 → "
             "追加方法（今すぐ再生／割り込み／最後尾）を選べます\n"
             "・「⏭️ 割り込み予約」: 入れた曲が今の曲の次に流れます\n\n"
             "**コマンドから**\n"
             "・`/再生 <曲名 or URL>`: 再生・キュー追加（プレイリストURLは全曲入ります）\n"
             "・`/割り込み <曲名 or URL>`: キューの先頭に入れて次に再生\n\n"
             "**対応ソース**: YouTube / Spotify / SoundCloud"
             "（YouTubeが取れない時はSoundCloudへ自動で切り替わります）"),
    "controls": ("パネルの操作", "🎛️",
                 "パネルのセレクト1つで全部操作できます。\n"
                 "・⏯️ 一時停止／再開 ・⏭️ スキップ ・⏹️ 停止（VCから退出）\n"
                 "・🔁 ループ切替（オフ → 1曲 → キュー全体） ・🔀 シャッフル\n"
                 "・🎛️ フィルター変更（低音ブースト等、次に流れる曲から適用）\n"
                 "・🔊 音量変更（0〜200%）\n"
                 "・📻 オートプレイ切替: キューが尽きたら関連曲を自動で流し続けます\n"
                 "操作にはDJロール（設定時）または管理者権限が必要です。"),
    "features": ("キューと便利機能", "📜",
                 "・📜 キュー表示: 再生待ちの一覧\n"
                 "・🗑️ キューから削除: 複数選択でまとめて削除できます\n"
                 "・⭐ 再生中の曲をお気に入りに追加 ／ `/お気に入り`: よく聴く曲を保存\n"
                 "・📂 マイリスト: 自分専用のプレイリスト（URLから丸ごと保存もできます）\n"
                 "・`/履歴`: 最近再生した曲\n"
                 "・`/取込`: プレイリスト書き出しファイル（CSV／txt）から全曲追加"),
    "panels": ("いろいろなパネル", "🧩",
               "設置は管理者のみ。各パネルは常設で、再起動しても使えます。\n"
               "・`/パネル設置`: メインの操作パネル\n"
               "・`/サブパネル設置`: 再生中の曲情報（画像・進捗バー・リンク）\n"
               "・`/歌詞パネル設置`: 再生中の曲の歌詞（自動更新）\n"
               "・`/歌詞検索パネル設置`: 手動専用の歌詞検索パネル\n"
               "・`/統計パネル設置`: よく流れる曲などの再生統計（全期間）\n"
               "・`/リクエストパネル設置`: 受付チャンネルで文章からリクエスト\n"
               "・`/使い方パネル設置`: このパネル"),
    "admin": ("管理者向け", "⚙️",
              "・`/設定`: DJロール／デフォルト音量／自動退出の秒数／24時間常駐／お知らせ等をサーバーごとに変更\n"
              "・`/診断`: YouTube・SoundCloudの取得状態を確認\n"
              "・`/音声診断`: 音が出ない時の切り分け（テスト音つき）\n"
              "・`/接続`: BOTだけ先にVCへ入れる\n"
              "・`/spotify連携`: Spotifyアカウント連携（大きいプレイリストを全曲取るため）\n"
              "困った時は、停止 → 再生でBOTをVCに入れ直すと直ることが多いです。"),
}


class HelpPanelView(discord.ui.LayoutView):
    """使い方パネル（Components V2・カテゴリセレクト）。

    timeout=None + 固定custom_id。
    """

    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot
        container = discord.ui.Container(accent_colour=0x1DB954)
        container.add_item(discord.ui.TextDisplay(
            "## 🎵 音楽BOTの使い方\n"
            "VCで音楽を流すためのBOTです。\n"
            "基本は **① VCに入る → ② パネルから曲を追加（または検索）→ ③ あとは選ぶだけ**。\n\n"
            "下のメニューから、知りたい項目を選んでください（押した人だけに表示されます）。"))
        container.add_item(discord.ui.Separator())
        options = [
            discord.SelectOption(label=label, value=key, emoji=emoji)
            for key, (label, emoji, _body) in HELP_SECTIONS.items()
        ]
        sel = discord.ui.Select(
            custom_id="super_music:help_menu",
            placeholder="📖 知りたい項目を選んでください",
            options=options)
        sel.callback = self._on_pick
        container.add_item(discord.ui.ActionRow(sel))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 利用停止中のサーバー・ユーザーは操作できない（オーナーは通る）
        return await check_interaction_allowed(interaction)

    async def _on_pick(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values") or []
        key = values[0] if values else ""
        section = HELP_SECTIONS.get(key)
        if section is None:
            if not _is_v2_message(interaction):
                await _safe_defer(interaction)
                await _edit_typed_panel(
                    self.bot, "help_panels", get_player(interaction.guild_id),
                    HelpPanelView(self.bot))
                return
            try:
                await interaction.response.edit_message(
                    view=HelpPanelView(self.bot))
            except discord.NotFound:
                pass
            return
        label, emoji, body = section
        embed = discord.Embed(title=f"{emoji} {label}",
                              description=body, color=0x1DB954)
        try:
            await interaction.response.send_message(embed=embed,
                                                    ephemeral=True)
        except discord.NotFound:
            pass


# ---------------------------------------------------------------- 常設パネル
class MusicPanelView(discord.ui.LayoutView):
    """常設パネル（Components V2）。セレクト1つで全操作を行う。

    timeout=None + 固定custom_id。player を渡すと現在の状態で描画する。
    setup_hook の永続登録用に player=None でも作れる（表示は空状態）。
    """

    def __init__(self, bot: commands.Bot, player: Optional[GuildPlayer] = None):
        super().__init__(timeout=None)
        self.bot = bot
        container = discord.ui.Container(accent_colour=0x5865F2)
        esc = discord.utils.escape_markdown
        current = player.current if player else None
        if current:
            header = (
                "## 🎵 音楽パネル\n"
                f"**再生中**\n{esc(current.title)}\n"
                f"⏱ {current.duration_text()} ｜ リクエスト: {esc(current.requester)}"
            )
            if current.thumbnail:
                container.add_item(discord.ui.Section(
                    discord.ui.TextDisplay(header),
                    accessory=discord.ui.Thumbnail(current.thumbnail),
                ))
            else:
                container.add_item(discord.ui.TextDisplay(header))
        else:
            container.add_item(discord.ui.TextDisplay(
                "## 🎵 音楽パネル\n"
                "再生中の曲はありません。\n"
                "下のメニューから「曲を追加」してください。"
            ))
        container.add_item(discord.ui.Separator())
        if player:
            cfg = store.guild_config(player.guild_id)
            container.add_item(discord.ui.TextDisplay(
                f"🔁 ループ: **{LOOP_TEXT[player.loop_mode]}**　"
                f"🔊 音量: **{player.volume}%**　"
                f"🎛️ フィルター: **{filter_label(player.filter_key)}**\n"
                f"📜 待機中: **{len(player.queue)} 曲**　"
                f"📻 オートプレイ: **{'ON' if cfg.get('autoplay') else 'OFF'}**"
            ))
            if player.queue:
                lines = [f"{i + 1}. {esc(t.title)}"
                         for i, t in enumerate(player.queue[:5])]
                if len(player.queue) > 5:
                    lines.append(f"…ほか {len(player.queue) - 5} 曲")
                container.add_item(discord.ui.TextDisplay(
                    "**次の曲**\n" + "\n".join(lines)))
            container.add_item(discord.ui.Separator())
        select = discord.ui.Select(
            custom_id="super_music:panel_main",
            placeholder="🎵 操作を選んでください",
            options=[
                discord.SelectOption(label="曲を追加", value="add", emoji="➕",
                                     description="曲名・URL・Spotifyリンクを入力"),
                discord.SelectOption(label="割り込み予約", value="add_priority", emoji="⏭️",
                                     description="現在の曲の次に再生する"),
                discord.SelectOption(label="曲を検索", value="search", emoji="🔍",
                                     description="キーワードで検索して候補から選ぶ"),
                discord.SelectOption(label="一時停止 / 再開", value="toggle_pause", emoji="⏯️"),
                discord.SelectOption(label="スキップ", value="skip", emoji="⏭️"),
                discord.SelectOption(label="停止", value="stop", emoji="⏹️"),
                discord.SelectOption(label="ループ切替", value="loop", emoji="🔁"),
                discord.SelectOption(label="シャッフル", value="shuffle", emoji="🔀"),
                discord.SelectOption(label="キュー表示", value="queue_show", emoji="📜"),
                discord.SelectOption(label="キューから削除", value="queue_remove", emoji="🗑️"),
                discord.SelectOption(label="再生中の曲をお気に入りに追加", value="fav_add", emoji="⭐"),
                discord.SelectOption(label="マイリスト", value="mylist", emoji="📂",
                                     description="保存したプレイリストの再生・URLから保存"),
                discord.SelectOption(label="フィルター変更", value="filter", emoji="🎛️"),
                discord.SelectOption(label="音量変更", value="volume", emoji="🔊"),
                discord.SelectOption(label="オートプレイ切替", value="autoplay", emoji="📻",
                                     description="キューが尽きたら関連曲を自動で流し続ける"),
            ])
        select.callback = self._on_action
        container.add_item(discord.ui.ActionRow(select))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 利用停止中のサーバー・ユーザーは操作できない（オーナーは通る）
        return await check_interaction_allowed(interaction)

    async def _on_action(self, interaction: discord.Interaction):
        action = interaction.data["values"][0]
        # 曲追加はモーダルが最初の応答でなければならないので defer しない
        if action == "add":
            if not interaction.response.is_done():
                await interaction.response.send_modal(AddSongModal(self.bot))
            return
        if action == "add_priority":
            if not interaction.response.is_done():
                await interaction.response.send_modal(AddSongModal(self.bot, priority=True))
            return
        if action == "search":
            if not can_control(interaction):
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "この操作はDJロール（または管理者）が必要です",
                        ephemeral=True)
                return
            if not interaction.response.is_done():
                await interaction.response.send_modal(SongSearchModal(self.bot))
            return
        await _safe_defer(interaction)
        player = get_player(interaction.guild_id)

        async def say(text: str, **kwargs):
            try:
                await interaction.followup.send(text, ephemeral=True, **kwargs)
            except discord.NotFound:
                pass

        if action == "mylist":
            # マイリストは個人機能なのでDJ権限チェックの前に開く（再生時のみ権限確認）
            lists = store.mylists(interaction.user.id)
            text = ("📂 マイリスト操作：リストを選んで再生できます"
                    if lists else
                    "📂 マイリストはまだありません。「📥 URLから保存」でプレイリストを取り込めます")
            try:
                await interaction.followup.send(
                    text, view=MylistView(self.bot, interaction.user.id), ephemeral=True)
            except discord.NotFound:
                pass
            return

        if not can_control(interaction):
            await say("この操作はDJロール（または管理者）が必要です")
            return

        if action == "toggle_pause":
            if pause_playback(player):
                await say("⏸ 一時停止しました")
                await update_sub_panel(self.bot, player, force=True)
            elif resume_playback(player):
                await say("▶️ 再開しました")
                await update_sub_panel(self.bot, player, force=True)
            else:
                await say("再生中の曲がありません")
        elif action == "autoplay":
            cfg = store.guild_config(interaction.guild_id)
            new_val = not cfg.get("autoplay", False)
            store.set_guild_config(interaction.guild_id, autoplay=new_val)
            await say(f"📻 オートプレイを **{'ON' if new_val else 'OFF'}** にしました"
                      "（キューが尽きた時に関連曲を自動追加します）")
            await _redraw(self.bot, player)
        elif action == "skip":
            if player.voice and (player.voice.is_playing() or player.voice.is_paused()):
                player.skip_requested = True
                player.voice.stop()
                await say("⏭ スキップしました")
            else:
                await say("再生中の曲がありません")
        elif action == "stop":
            await disconnect_player(self.bot, player)
            await say("⏹ 停止して退出しました")
        elif action == "loop":
            mode = cycle_loop(player)
            await say(f"🔁 ループ設定: {LOOP_TEXT[mode]}")
            await _redraw(self.bot, player)
        elif action == "shuffle":
            if player.queue:
                player.shuffle_queue()
                await say("🔀 キューをシャッフルしました")
                await _redraw(self.bot, player)
            else:
                await say("キューが空です")
        elif action == "queue_show":
            try:
                await interaction.followup.send(embed=queue_embed(player), ephemeral=True)
            except discord.NotFound:
                pass
        elif action == "queue_remove":
            if not player.queue:
                await say("キューが空です")
            else:
                try:
                    await interaction.followup.send(
                        "削除する曲を選んでください（複数選択できます）",
                        view=QueueRemoveView(self.bot, player), ephemeral=True)
                except discord.NotFound:
                    pass
        elif action == "fav_add":
            if not player.current:
                await say("再生中の曲がありません")
            else:
                added = store.add_favorite(interaction.user.id, player.current.to_dict())
                await say("⭐ お気に入りに追加しました" if added else "既にお気に入りに入っています")
        elif action == "filter":
            try:
                await interaction.followup.send(
                    "フィルターを選んでください",
                    view=FilterView(self.bot), ephemeral=True)
            except discord.NotFound:
                pass
        elif action == "volume":
            try:
                await interaction.followup.send(
                    "音量を選んでください",
                    view=VolumeView(self.bot), ephemeral=True)
            except discord.NotFound:
                pass
