# -*- coding: utf-8 -*-
"""
airequest.py — AIリクエスト（文章でYouTubeを直接検索してキューに入れる）

- 常設パネル（/リクエストパネル設置）のボタン → モーダルで文章を入力
- リクエスト文から曲数と検索語を取り出し、YouTubeを直接検索して上位の曲を入れる（AI不使用・APIキー不要）
- 選曲結果を見せてから【はい＝割り込み】【いいえ＝キューの最後】を選ぶ
  - はい: 複数曲でも全曲まとめてキューの先頭へ割り込む（順番維持）
  - いいえ: キューの最後に追加
"""

import asyncio
import re

import discord
from discord.ext import commands

import store
from blacklist import (check_interaction_allowed, is_blocked_guild,
                       is_blocked_user, is_owner)
from player import (can_control, can_control_member, ensure_voice,
                    get_player, insert_next, start_if_idle)
from sources import fetch_search_tracks

MAX_SONGS = 10
DEFAULT_SONGS = 5

_COUNT_RE = re.compile(r"(\d{1,2})\s*(?:曲|つ|個|本)")
_TAIL_RE = re.compile(
    r"(かけて|流して|再生して|お願いします|お願い|ください|聞きたい|聴きたい|ほしい)[。．\s]*$")


def parse_request_text(text: str) -> tuple[int, str]:
    """リクエスト文から (曲数, 検索語) を取り出す。

    例: 「back numberの失恋ソングを5曲かけて」→ (5, "back numberの失恋ソング")
    """
    count = DEFAULT_SONGS
    q = text.strip()
    m = _COUNT_RE.search(q)
    if m:
        count = max(1, min(MAX_SONGS, int(m.group(1))))
        q = (q[:m.start()] + q[m.end():]).strip()
    q = _TAIL_RE.sub("", q).strip()
    if q.endswith("を"):
        q = q[:-1].strip()
    q = re.sub(r"\s+", " ", q).strip("、。 ")
    return count, q or text.strip()


async def search_deck(request_text: str, requester: str):
    """リクエスト文でYouTubeを直接検索し、上位10件を返す。

    戻り値: (Trackリスト, 検索語)。ショートは除外する。
    """
    _count, query = parse_request_text(request_text)
    found = await fetch_search_tracks(query, requester, limit=25)
    deck: list = []
    seen = set()
    for t in found:
        if not t.webpage_url or t.webpage_url in seen:
            continue
        seen.add(t.webpage_url)
        if t.duration and t.duration < 45:
            continue  # ショート動画を除外
        deck.append(t)
        if len(deck) >= 10:
            break
    return deck, query

# ---------------------------------------------------------------- パネル
class AiRequestModal(discord.ui.Modal, title="AIリクエスト"):
    request = discord.ui.TextInput(
        label="リクエスト（例: back numberの失恋ソングを5曲）",
        style=discord.TextStyle.long, max_length=200,
        placeholder="アーティスト・テーマ・曲数を文章で書いてね")

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild_id
        text = str(self.request.value or "").strip()
        try:
            tracks, query = await search_deck(
                text, interaction.user.display_name)
        except Exception as e:
            import traceback
            traceback.print_exc()
            await interaction.followup.send(
                f"❌ YouTube検索に失敗しました。\n理由: {str(e)[:300]}",
                ephemeral=True)
            return
        if not tracks:
            await interaction.followup.send(
                "❌ 条件に合う曲が見つかりませんでした。書き方を変えて試してください",
                ephemeral=True)
            return
        view = SearchPickView(self.bot, guild_id, tracks,
                              interaction.user.id,
                              interaction.user.display_name,
                              interaction.channel_id, query)
        msg = await interaction.followup.send(
            embed=search_result_embed(tracks[0], 0, len(tracks), query),
            view=view, ephemeral=True)
        view.message = msg

class RequestActionView(discord.ui.View):
    """選んだ曲の追加方法をセレクトメニューで選ぶ。押せるのは本人だけ。

    - now: 今の曲を終わらせて再生（割り込んで即スキップ）
    - interrupt: 割り込み追加（今の曲の次）
    - end: 最後尾に追加
    """

    def __init__(self, bot: commands.Bot, guild_id: int, songs: list[dict],
                 owner_id: int, requester: str, channel_id: int | None,
                 tracks=None, label: str = "🤖 AIリクエスト"):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.songs = songs
        self.tracks = tracks  # 解決済みTrackリスト（YouTube直接検索モード）
        self.owner_id = owner_id
        self.requester = requester
        self.channel_id = channel_id
        self.label = label
        select = discord.ui.Select(
            placeholder="追加方法を選んでください",
            options=[
                discord.SelectOption(
                    label="今の曲を終わらせて再生", value="now", emoji="⏩",
                    description="現在の曲をスキップして、選んだ曲をすぐ再生します"),
                discord.SelectOption(
                    label="割り込み追加", value="interrupt", emoji="⏭️",
                    description="現在の曲の次に割り込みます"),
                discord.SelectOption(
                    label="最後尾に追加", value="end", emoji="➕",
                    description="キューの最後尾に追加します"),
            ])
        select.callback = self._on_action
        self.add_item(select)

    async def _check_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "リクエストした本人だけが選べます", ephemeral=True)
            return False
        return True

    async def _resolve_tracks(self, interaction: discord.Interaction):
        """解決済みの曲リストを返す（検索はピッカー表示前に完了している）。"""
        return list(self.tracks) if self.tracks else []

    async def _on_action(self, interaction: discord.Interaction):
        if await self._check_owner(interaction):
            await self._finish(interaction, interaction.data["values"][0])

    async def _finish(self, interaction: discord.Interaction, action: str):
        for item in self.children:
            item.disabled = True
        try:
            await interaction.response.edit_message(
                content="🎧 追加しています…", view=self)
        except Exception:
            pass
        player = get_player(self.guild_id)
        # AIリクエスト受付チャンネルからの操作では、再生中お知らせ等の
        # 送り先（セッションの軸チャンネル）をリクエストチャンネルへ
        # 移動させない（お知らせがリクエストチャンネルに流れ続けるため）
        cfg = store.guild_config(self.guild_id)
        from_request_channel = (
            self.channel_id is not None
            and int(cfg.get("ai_request_channel_id") or 0)
            == int(self.channel_id))
        if self.channel_id and not from_request_channel:
            player.text_channel_id = self.channel_id
        try:
            member = interaction.guild.get_member(self.owner_id) \
                if interaction.guild else None
            await ensure_voice(player, member or interaction.user)
        except Exception as e:
            await interaction.followup.send(
                f"❌ VCに入ってからリクエストしてください（{e}）",
                ephemeral=True)
            return
        tracks = await self._resolve_tracks(interaction)
        if not tracks:
            await interaction.followup.send(
                "❌ 選曲した曲を1曲も見つけられませんでした", ephemeral=True)
            return
        if action == "now":
            insert_next(player, tracks)
            vc = player.voice
            if vc and vc.is_connected() and (vc.is_playing() or vc.is_paused()):
                player.skip_requested = True
                vc.stop()  # 終了コールバックで割り込み曲が再生される
            else:
                await start_if_idle(self.bot, player)
            try:
                from player import _redraw
                await _redraw(self.bot, player)
            except Exception:
                pass
            label = f"⏩ 今の曲を終わらせて再生: {len(tracks)}曲を再生します"
        elif action == "interrupt":
            insert_next(player, tracks)
            await start_if_idle(self.bot, player)
            try:
                from player import _redraw
                await _redraw(self.bot, player)
            except Exception:
                pass
            label = f"⏭️ 割り込み追加: {len(tracks)}曲をキューの先頭に追加しました"
        else:
            from player import add_tracks
            await add_tracks(
                self.bot, player, tracks,
                text_channel_id=None if from_request_channel
                else self.channel_id)
            label = f"➕ {len(tracks)}曲をキューの最後に追加しました"
        names = "、".join(t.title for t in tracks[:3])
        if len(tracks) > 3:
            names += f" 他{len(tracks) - 3}曲"
        await interaction.followup.send(f"{label}\n（{names}）",
                                        ephemeral=True)
        if from_request_channel:
            # 受付チャンネルではピッカーのメッセージに結果を表示し、
            # 案内パネルを最下部へ再設置する
            if interaction.message is not None:
                try:
                    await interaction.message.edit(
                        content=f"✅ {label}\n（{names}）", view=None)
                except Exception:
                    pass
            if interaction.channel is not None:
                try:
                    await repost_ai_guide(self.bot, self.guild_id,
                                          interaction.channel)
                except Exception:
                    pass
        else:
            channel = interaction.channel
            if channel is not None:
                try:
                    await channel.send(
                        f"{self.label}: {label}\n（{names}）")
                except Exception:
                    pass

def search_result_embed(track, index: int, total: int,
                        query: str, selected: int = 0) -> discord.Embed:
    """検索結果1件分の表示（サブパネルの再生中embと同じ形式）。"""
    embed = discord.Embed(title=f"🔍 検索結果 {index + 1}/{total}",
                          color=0x7C5CFF)
    embed.description = f"**{track.title}**"
    embed.add_field(name="長さ", value=track.duration_text(), inline=True)
    embed.add_field(name="リンク",
                    value=f"[YouTubeで開く]({track.webpage_url})",
                    inline=True)
    embed.set_footer(text=f"検索: {query}｜選択中: {selected}曲"
                          "（セレクトメニューで複数選択OK）")
    if track.thumbnail:
        embed.set_image(url=track.thumbnail)
    return embed

class SearchPickView(discord.ui.View):
    """検索結果から曲を選ぶビュー。本人だけ操作可。

    セレクトメニューで複数選択でき、【前へ】【次へ】でサムネを確認しながら
    選べる。【決定】で割り込み確認へ、【キャンセル】で検索結果を削除する。
    何も選ばずに【決定】を押した場合は、表示中の曲が選ばれる。
    """

    def __init__(self, bot: commands.Bot, guild_id: int, tracks: list,
                 owner_id: int, requester: str, channel_id: int | None,
                 query: str, label: str = "🤖 AIリクエスト"):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.tracks = tracks
        self.owner_id = owner_id
        self.requester = requester
        self.channel_id = channel_id
        self.query = query
        self.label = label
        self.index = 0
        self.message = None
        self.selected: set[int] = set()
        options = []
        for i, t in enumerate(tracks):
            options.append(discord.SelectOption(
                label=(t.title or "（タイトル不明）")[:100],
                value=str(i),
                description=f"{i + 1}件目・{t.duration_text()}"))
        self.select = discord.ui.Select(
            placeholder="曲を選んでください（複数選択OK）",
            min_values=0, max_values=len(tracks), options=options, row=0)
        self.select.callback = self._on_select
        self.add_item(self.select)
        self.btn_prev = discord.ui.Button(
            label="前へ", emoji="⬅️", style=discord.ButtonStyle.secondary,
            row=1)
        self.btn_prev.callback = self._on_prev
        self.add_item(self.btn_prev)
        self.btn_decide = discord.ui.Button(
            label="決定", emoji="✅", style=discord.ButtonStyle.primary,
            row=1)
        self.btn_decide.callback = self._on_decide
        self.add_item(self.btn_decide)
        self.btn_next = discord.ui.Button(
            label="次へ", emoji="➡️", style=discord.ButtonStyle.secondary,
            row=1)
        self.btn_next.callback = self._on_next
        self.add_item(self.btn_next)
        self.btn_cancel = discord.ui.Button(
            label="キャンセル", emoji="✖️", style=discord.ButtonStyle.danger,
            row=1)
        self.btn_cancel.callback = self._on_cancel
        self.add_item(self.btn_cancel)
        self._sync_buttons()

    def _sync_buttons(self):
        self.btn_prev.disabled = self.index <= 0
        self.btn_next.disabled = self.index >= len(self.tracks) - 1

    def _sync_select(self):
        for opt in self.select.options:
            opt.default = int(opt.value) in self.selected

    async def _check_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "リクエストした本人だけが選べます", ephemeral=True)
            return False
        return True

    def _embed(self) -> discord.Embed:
        return search_result_embed(self.tracks[self.index], self.index,
                                   len(self.tracks), self.query,
                                   selected=len(self.selected))

    async def _on_select(self, interaction: discord.Interaction):
        if not await self._check_owner(interaction):
            return
        self.selected = {int(v) for v in interaction.data.get("values", [])}
        self._sync_select()
        await interaction.response.edit_message(embed=self._embed(), view=self)

    async def _on_prev(self, interaction: discord.Interaction):
        if not await self._check_owner(interaction):
            return
        self.index = max(0, self.index - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self._embed(), view=self)

    async def _on_next(self, interaction: discord.Interaction):
        if not await self._check_owner(interaction):
            return
        self.index = min(len(self.tracks) - 1, self.index + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self._embed(), view=self)

    async def _on_decide(self, interaction: discord.Interaction):
        if not await self._check_owner(interaction):
            return
        indices = sorted(self.selected) if self.selected else [self.index]
        tracks = [self.tracks[i] for i in indices]
        view = RequestActionView(self.bot, self.guild_id, [],
                                 self.owner_id, self.requester,
                                 self.channel_id, tracks=tracks,
                                 label=self.label)
        listing = "\n".join(
            f"{i + 1}. {t.title}" for i, t in enumerate(tracks))
        await interaction.response.edit_message(
            content=f"選択した曲（{len(tracks)}曲）\n{listing}"
                    "\n\n追加方法を選んでください",
            embed=None, view=view)

    async def _on_cancel(self, interaction: discord.Interaction):
        if not await self._check_owner(interaction):
            return
        await interaction.response.defer()
        msg = self.message or interaction.message
        if msg is not None:
            try:
                await msg.delete()
            except Exception:
                try:
                    await msg.edit(content="✖️ キャンセルしました",
                                   embed=None, view=None)
                except Exception:
                    pass
        # 受付チャンネルでは、キャンセル時も案内パネルを最下部へ再設置する
        cfg = store.guild_config(self.guild_id)
        if (self.channel_id is not None
                and int(cfg.get("ai_request_channel_id") or 0)
                == int(self.channel_id)
                and interaction.channel is not None):
            try:
                await repost_ai_guide(self.bot, self.guild_id,
                                      interaction.channel)
            except Exception:
                pass

class AiRequestPanelView(discord.ui.LayoutView):
    """AIリクエスト常設パネル（Components V2）。

    timeout=None + 固定custom_id。
    """

    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot
        container = discord.ui.Container(accent_colour=0x7C5CFF)
        container.add_item(discord.ui.TextDisplay(
            "## 🤖 AIリクエスト\n"
            "下のボタンを押して、文章でリクエストすると YouTube で直接検索して曲を入れます。\n"
            "例:「back numberの失恋ソングを5曲」「米津玄師の眠れる曲を3曲」"
            "「雨の日に合う洋楽を10曲」\n"
            "選曲結果が出たら、**割り込み**（今の曲の次に全曲）か"
            "**キューの最後に追加**かを選べます。"))
        container.add_item(discord.ui.Separator())
        btn = discord.ui.Button(custom_id="super_music:ai_request_open",
                                label="AIリクエスト", emoji="🤖",
                                style=discord.ButtonStyle.primary)
        btn.callback = self._on_open
        container.add_item(discord.ui.ActionRow(btn))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 利用停止中のサーバー・ユーザーは操作できない（オーナーは通る）
        return await check_interaction_allowed(interaction)

    async def _on_open(self, interaction: discord.Interaction):
        if not can_control(interaction):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "この操作はDJロール（または管理者）が必要です",
                    ephemeral=True)
            return
        if not interaction.response.is_done():
            await interaction.response.send_modal(
                AiRequestModal(self.bot))

# ---------------------------------------------------------------- チャット受付
class AiGuideView(discord.ui.LayoutView):
    """リクエスト受付中パネル（Components V2・曲を検索ボタン）。

    timeout=None + 固定custom_id。
    """

    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot
        container = discord.ui.Container(accent_colour=0x7C5CFF)
        container.add_item(discord.ui.TextDisplay(
            "## 🎧 リクエスト受付中\n"
            "このチャンネルでは、2つの方法で曲をリクエストできます。\n\n"
            "**① チャットに書く**\n"
            "曲名やアーティスト名をそのまま送信すると、YouTubeで検索して候補を表示します。\n"
            "例:「back number 失恋ソング」「YOASOBI アイドル」\n\n"
            "**② 下のボタンから検索**\n"
            "「🔍 曲を検索」ボタンからキーワードを入力すると、候補をサムネイルで"
            "確認しながら複数選べます。\n\n"
            "候補を選んだら、追加方法（今すぐ再生／割り込み／最後尾）を選んで完了です。"))
        container.add_item(discord.ui.Separator())
        btn = discord.ui.Button(custom_id="super_music:ai_guide_search",
                                label="曲を検索", emoji="🔍",
                                style=discord.ButtonStyle.primary)
        btn.callback = self._on_open
        container.add_item(discord.ui.ActionRow(btn))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 利用停止中のサーバー・ユーザーは操作できない（オーナーは通る）
        return await check_interaction_allowed(interaction)

    async def _on_open(self, interaction: discord.Interaction):
        if not can_control(interaction):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "この操作はDJロール（または管理者）が必要です",
                    ephemeral=True)
            return
        # panel.py は airequest を import しているため、ここでは遅延 import
        from panel import SongSearchModal
        if not interaction.response.is_done():
            await interaction.response.send_modal(
                SongSearchModal(self.bot))

async def post_ai_guide(bot, guild_id: int, channel) -> None:
    """案内パネル（V2）を送信して、メッセージIDを設定に保存する。"""
    msg = await channel.send(view=AiGuideView(bot))
    store.set_guild_config(guild_id, ai_guide_message_id=msg.id)


async def repost_ai_guide(bot, guild_id: int, channel) -> None:
    """案内パネルを消して最下部に再設置する（リクエスト完了時に呼ぶ）。"""
    cfg = store.guild_config(guild_id)
    guide_id = int(cfg.get("ai_guide_message_id") or 0)
    if guide_id:
        try:
            old = await channel.fetch_message(guide_id)
            await old.delete()
        except Exception:
            pass
    await post_ai_guide(bot, guild_id, channel)

async def handle_request_message(bot, message: discord.Message) -> None:
    """AIリクエスト受付チャンネルに書かれた文章を選曲リクエストとして処理する。"""
    if message.author.bot or message.guild is None:
        return
    # 利用停止中のサーバー・ユーザーの書き込みは無視する（オーナーは通る）
    if not is_owner(message.author.id) and (
            is_blocked_guild(message.guild.id)
            or is_blocked_user(message.author.id)):
        return
    cfg = store.guild_config(message.guild.id)
    if int(cfg.get("ai_request_channel_id") or 0) != message.channel.id:
        return
    text = (message.content or "").strip()
    if not text:
        return
    if not can_control_member(message.author):
        await message.reply("この操作はDJロール（または管理者）が必要です",
                            mention_author=False)
        return
    try:
        async with message.channel.typing():
            tracks, query = await search_deck(
                text, message.author.display_name)
    except Exception as e:
        import traceback
        traceback.print_exc()
        await message.reply(
            f"❌ YouTube検索に失敗しました。\n理由: {str(e)[:300]}",
            mention_author=False)
        return
    if not tracks:
        await message.reply(
            "❌ 条件に合う曲が見つかりませんでした。書き方を変えて試してください",
            mention_author=False)
        return
    view = SearchPickView(bot, message.guild.id, tracks,
                          message.author.id,
                          message.author.display_name,
                          message.channel.id, query)
    msg = await message.channel.send(
        embed=search_result_embed(tracks[0], 0, len(tracks), query),
        view=view)
    view.message = msg
