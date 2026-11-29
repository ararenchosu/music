# -*- coding: utf-8 -*-
"""
airequest.py — AIリクエスト（AI が文章から選曲してキューに入れる）

- 常設パネル（/リクエストパネル設置）のボタン → モーダルで文章を入力
- AI API（Groq 優先 / Gemini）が「アーティスト / テーマ / 曲数」を解釈して実在の曲を選ぶ
- 選曲結果を見せてから【はい＝割り込み】【いいえ＝キューの最後】を選ぶ
  - はい: 複数曲でも全曲まとめてキューの先頭へ割り込む（順番維持）
  - いいえ: キューの最後に追加
- APIキーは /設定 の「AIリクエスト用 Groq / Gemini APIキー」（危険な設定扱い）
  または環境変数 GROQ_API_KEY / GEMINI_API_KEY から読む
  （Groq は高速で混雑しにくいので推奨。Groq が失敗したら Gemini に自動で切替）
"""

import asyncio
import json
import os
import urllib.error
import urllib.request

import discord
from discord.ext import commands

import store
from player import (can_control, can_control_member, ensure_voice,
                    get_player, insert_next, start_if_idle)
from sources import search_with_fallback

GEMINI_MODELS = ["gemini-3.8-flash-lite", "gemini-3.8-flash", "gemini-flash-latest"]
MAX_SONGS = 10
DEFAULT_SONGS = 5


def gemini_api_key(guild_id: int) -> str:
    env = os.getenv("GEMINI_API_KEY", "").strip()
    if env:
        return env
    cfg = store.guild_config(guild_id)
    return (cfg.get("gemini_api_key") or "").strip()


def groq_api_key(guild_id: int) -> str:
    env = os.getenv("GROQ_API_KEY", "").strip()
    if env:
        return env
    cfg = store.guild_config(guild_id)
    return (cfg.get("groq_api_key") or "").strip()


def cerebras_api_key(guild_id: int) -> str:
    env = os.getenv("CEREBRAS_API_KEY", "").strip()
    if env:
        return env
    cfg = store.guild_config(guild_id)
    return (cfg.get("cerebras_api_key") or "").strip()


def any_ai_key(guild_id: int) -> bool:
    return bool(cerebras_api_key(guild_id) or groq_api_key(guild_id)
                or gemini_api_key(guild_id))


# ---------------------------------------------------------------- Gemini 呼び出し
def _build_prompt(request_text: str) -> str:
    return (
        "あなたは音楽選曲AIです。ユーザーのリクエスト文を解釈して、"
        "条件に合う実在の曲を選んでください。\n"
        "ルール:\n"
        "- アーティストの指定があれば、そのアーティストの曲だけを選ぶ\n"
        "- テーマ（失恋・恋愛・元気・眠い・雨の日 など）に合う曲を選ぶ\n"
        "- 曲数の指定があればその曲数、無ければ5曲。最大10曲\n"
        "- 実在しない曲は作らない\n"
        "- 出力はJSONのみ。説明文やコードブロック記号は付けない\n"
        '形式: {"songs": [{"artist": "アーティスト名", "title": "曲名"}], '
        '"summary": "解釈を一言で"}\n'
        f"リクエスト: {request_text}"
    )
def _call_gemini_sync(api_key: str, request_text: str) -> str:
    """Gemini に選曲させて、返ってきた JSON 文字列をそのまま返す（同期処理）。"""
    prompt = _build_prompt(request_text)
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json",
                             "temperature": 0.4},
    }).encode("utf-8")
    import time
    last_error: Exception | None = None
    for model in GEMINI_MODELS:
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               f"{model}:generateContent")
        # 503（混雑）/ 429（上限）は少し待って同じモデルを再試行する
        for attempt in range(3):
            req = urllib.request.Request(
                url, data=body, method="POST",
                headers={"Content-Type": "application/json",
                         "x-goog-api-key": api_key})
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                return payload["candidates"][0]["content"]["parts"][0]["text"]
            except urllib.error.HTTPError as e:
                # エラー本文に本当の理由（キー無効・上限・API未有効化など）が入っている
                try:
                    detail = e.read().decode("utf-8", "replace")[:300]
                except Exception:
                    detail = ""
                last_error = RuntimeError(f"HTTP {e.code}: {detail or e.reason}")
                if e.code in (429, 503) and attempt < 2:
                    time.sleep(3 + attempt * 4)
                    continue
                break  # 次のモデル候補へ
            except Exception as e:  # 通信エラー等
                last_error = e
                if attempt < 2:
                    time.sleep(3)
                    continue
                break
    raise RuntimeError(f"Gemini API 呼び出しに失敗しました: {last_error}")


_MODEL_CACHE: dict[str, str] = {}
_MODEL_PREFERRED = ("llama-4", "qwen", "gpt-oss", "llama-3.3", "llama3.3",
                    "llama-3.1", "llama3.1", "llama", "mixtral", "gemma")
_MODEL_EXCLUDE = ("whisper", "tts", "guard", "embed", "rerank", "ocr")
_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/126.0 Safari/537.36")


def _fetch_model_sync(base_url: str, api_key: str, label: str) -> str:
    """モデル一覧APIから、このキーで使えるチャットモデルを自動で選ぶ。"""
    req = urllib.request.Request(
        f"{base_url}/models", method="GET",
        headers={"Authorization": f"Bearer {api_key}",
                 "Accept": "application/json",
                 "User-Agent": _BROWSER_UA})
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    ids = [str(m.get("id")) for m in (payload.get("data") or []) if m.get("id")]
    chat_ids = [i for i in ids
                if not any(x in i.lower() for x in _MODEL_EXCLUDE)]
    for pref in _MODEL_PREFERRED:
        for mid in chat_ids:
            if pref in mid.lower():
                return mid
    if chat_ids:
        return chat_ids[0]
    raise RuntimeError(f"{label}で使えるチャットモデルが見つかりませんでした")


def _call_openai_sync(base_url: str, api_key: str, request_text: str,
                      label: str, json_mode: bool) -> str:
    """OpenAI互換API（Cerebras / Groq）に選曲させる共通処理（同期）。"""
    import time
    cache_key = f"{base_url}|{api_key}"
    model = _MODEL_CACHE.get(cache_key)
    if model is None:
        model = _fetch_model_sync(base_url, api_key, label)
        _MODEL_CACHE[cache_key] = model
    last_error: Exception | None = None
    for attempt in range(3):
        payload_req = {
            "model": model,
            "messages": [{"role": "user",
                          "content": _build_prompt(request_text)}],
            "temperature": 0.4,
        }
        if json_mode:
            payload_req["response_format"] = {"type": "json_object"}
        body = json.dumps(payload_req).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}",
                     "Accept": "application/json",
                     "User-Agent": _BROWSER_UA})
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            return payload["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                detail = ""
            last_error = RuntimeError(f"HTTP {e.code}: {detail or e.reason}")
            if e.code == 404 and attempt == 0:
                # モデルが提供終了していたら一覧を取り直して1回だけやり直す
                _MODEL_CACHE.pop(cache_key, None)
                model = _fetch_model_sync(base_url, api_key, label)
                _MODEL_CACHE[cache_key] = model
                continue
            if e.code in (429, 503) and attempt < 2:
                time.sleep(3 + attempt * 4)
                continue
            raise last_error
        except Exception as e:  # 通信エラー・タイムアウトは再試行
            last_error = e
            if attempt < 2:
                time.sleep(3)
                continue
            raise
    raise RuntimeError(f"{label} API 呼び出しに失敗しました: {last_error}")


def _call_groq_sync(api_key: str, request_text: str) -> str:
    return _call_openai_sync("https://api.groq.com/openai/v1",
                             api_key, request_text, "Groq", json_mode=True)


def _call_cerebras_sync(api_key: str, request_text: str) -> str:
    return _call_openai_sync("https://api.cerebras.ai/v1",
                             api_key, request_text, "Cerebras",
                             json_mode=False)

def parse_gemini_text(text: str) -> tuple[list[dict], str]:
    """Gemini の返答テキストから (曲リスト, 解釈サマリー) を取り出す。"""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
    data = json.loads(cleaned)
    songs = []
    for item in data.get("songs") or []:
        artist = str(item.get("artist") or "").strip()
        title = str(item.get("title") or "").strip()
        if title:
            songs.append({"artist": artist, "title": title})
    return songs[:MAX_SONGS], str(data.get("summary") or "").strip()


async def pick_songs(guild_id: int, request_text: str) -> tuple[list[dict], str]:
    """Cerebras → Groq → Gemini の順（速い順）に試し、失敗したら次へ。"""
    errors = []
    ckey = cerebras_api_key(guild_id)
    if ckey:
        try:
            raw = await asyncio.to_thread(_call_cerebras_sync, ckey,
                                          request_text)
            return parse_gemini_text(raw)
        except Exception as e:
            errors.append(f"Cerebras: {e}")
    gkey = groq_api_key(guild_id)
    if gkey:
        try:
            raw = await asyncio.to_thread(_call_groq_sync, gkey, request_text)
            return parse_gemini_text(raw)
        except Exception as e:
            errors.append(f"Groq: {e}")
    mkey = gemini_api_key(guild_id)
    if mkey:
        try:
            raw = await asyncio.to_thread(_call_gemini_sync, mkey, request_text)
            return parse_gemini_text(raw)
        except Exception as e:
            errors.append(f"Gemini: {e}")
    raise RuntimeError(" / ".join(errors) if errors else "APIキーが未設定です")


# ---------------------------------------------------------------- パネル
def ai_request_embed(guild_id: int) -> discord.Embed:
    embed = discord.Embed(title="🤖 AIリクエスト", color=0x7C5CFF)
    embed.description = (
        "下のボタンを押して、文章でリクエストすると AI が選曲します。\n"
        "例:「back numberの失恋ソングを5曲」「米津玄師の眠れる曲を3曲」"
        "「雨の日に合う洋楽を10曲」\n"
        "選曲結果が出たら、**割り込み**（今の曲の次に全曲）か"
        "**キューの最後に追加**かを選べます。")
    if not any_ai_key(guild_id):
        embed.set_footer(text="⚠️ AIのAPIキーが未設定です（管理者が /設定 で "
                              "Cerebras / Groq / Gemini のキーを設定してください）")
    return embed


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
            songs, summary = await pick_songs(guild_id, text)
        except Exception as e:
            import traceback
            traceback.print_exc()
            reason = str(e)[:350]
            hint = ""
            if "API_KEY_INVALID" in reason or "API key" in reason:
                hint = "\n→ APIキーが違うかもしれません。/設定 で貼り直してみてください"
            elif "401" in reason:
                hint = "\n→ APIキーが違うかもしれません。/設定 で貼り直してみてください"
            elif "429" in reason or "quota" in reason.lower():
                hint = "\n→ 無料枠の上限に達しています。少し待ってから試してください"
            elif "503" in reason or "UNAVAILABLE" in reason:
                hint = "\n→ Gemini側が混雑しています（自動で3回まで再試行済み）。数分待ってから試してください"
            elif "403" in reason:
                hint = "\n→ そのキーで Gemini API が使えていません。AI Studio で作ったキーか確認してください"
            await interaction.followup.send(
                f"❌ AIの選曲に失敗しました。\n理由: {reason}{hint}",
                ephemeral=True)
            return
        if not songs:
            await interaction.followup.send(
                "❌ 条件に合う曲が見つかりませんでした。書き方を変えて試してください",
                ephemeral=True)
            return
        listing = "\n".join(
            f"{i + 1}. {s['artist']} / {s['title']}" if s["artist"]
            else f"{i + 1}. {s['title']}"
            for i, s in enumerate(songs))
        head = f"🤖 AIの選曲（{summary}）\n" if summary else "🤖 AIの選曲\n"
        view = InterruptConfirmView(self.bot, guild_id, songs,
                                    interaction.user.id,
                                    interaction.user.display_name,
                                    interaction.channel_id)
        await interaction.followup.send(
            head + listing + "\n\n割り込み予約しますか？",
            view=view, ephemeral=True)


class InterruptConfirmView(discord.ui.View):
    """【はい＝割り込み】【いいえ＝キューの最後】の確認。押せるのは本人だけ。"""

    def __init__(self, bot: commands.Bot, guild_id: int, songs: list[dict],
                 owner_id: int, requester: str, channel_id: int | None):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.songs = songs
        self.owner_id = owner_id
        self.requester = requester
        self.channel_id = channel_id
        yes = discord.ui.Button(label="はい（割り込み）", emoji="⏭️",
                                style=discord.ButtonStyle.primary)
        yes.callback = self._on_yes
        self.add_item(yes)
        no = discord.ui.Button(label="いいえ（最後に追加）", emoji="➕",
                               style=discord.ButtonStyle.secondary)
        no.callback = self._on_no
        self.add_item(no)

    async def _check_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "リクエストした本人だけが選べます", ephemeral=True)
            return False
        return True

    async def _resolve_tracks(self, interaction: discord.Interaction):
        """AI の選曲を実際の曲データに解決する。失敗した曲は飛ばす。

        1曲ずつ順番に検索すると曲数ぶん待たされるので、同時並行で検索する
        （順番は維持。同時実行は最大4件に制限）。
        """
        sem = asyncio.Semaphore(4)

        async def _one(song):
            query = f"{song['artist']} {song['title']}".strip()
            async with sem:
                try:
                    track, _ = await search_with_fallback(query, self.requester)
                    return track
                except Exception:
                    return None

        results = await asyncio.gather(*[_one(s) for s in self.songs])
        return [t for t in results if t is not None]

    async def _finish(self, interaction: discord.Interaction,
                      interrupt: bool):
        for item in self.children:
            item.disabled = True
        try:
            await interaction.response.edit_message(
                content="🎧 曲を解決しています…", view=self)
        except Exception:
            pass
        player = get_player(self.guild_id)
        if self.channel_id:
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
        if interrupt:
            insert_next(player, tracks)
            await start_if_idle(self.bot, player)
            try:
                from player import _redraw
                await _redraw(self.bot, player)
            except Exception:
                pass
            label = f"⏭️ 割り込み予約: {len(tracks)}曲をキューの先頭に追加しました"
        else:
            from player import add_tracks
            await add_tracks(self.bot, player, tracks,
                             text_channel_id=self.channel_id)
            label = f"➕ {len(tracks)}曲をキューの最後に追加しました"
        names = "、".join(t.title for t in tracks[:3])
        if len(tracks) > 3:
            names += f" 他{len(tracks) - 3}曲"
        await interaction.followup.send(f"{label}\n（{names}）",
                                        ephemeral=True)
        channel = interaction.channel
        if channel is not None:
            try:
                await channel.send(f"🤖 AIリクエスト: {label}\n（{names}）")
            except Exception:
                pass

    async def _on_yes(self, interaction: discord.Interaction):
        if await self._check_owner(interaction):
            await self._finish(interaction, interrupt=True)

    async def _on_no(self, interaction: discord.Interaction):
        if await self._check_owner(interaction):
            await self._finish(interaction, interrupt=False)


class AiRequestPanelView(discord.ui.View):
    """AIリクエスト常設パネル。timeout=None + 固定custom_id。"""

    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot
        btn = discord.ui.Button(custom_id="super_music:ai_request_open",
                                label="AIリクエスト", emoji="🤖",
                                style=discord.ButtonStyle.primary)
        btn.callback = self._on_open
        self.add_item(btn)

    async def _on_open(self, interaction: discord.Interaction):
        if not can_control(interaction):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "この操作はDJロール（または管理者）が必要です",
                    ephemeral=True)
            return
        if not any_ai_key(interaction.guild_id):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "⚠️ AIのAPIキーが未設定です。管理者が /設定 → "
                    "「AIリクエスト用 Cerebras APIキー（最速・推奨）」などの"
                    "キーを設定してください",
                    ephemeral=True)
            return
        if not interaction.response.is_done():
            await interaction.response.send_modal(
                AiRequestModal(self.bot))

# ---------------------------------------------------------------- チャット受付
def ai_guide_embed(guild_id: int) -> discord.Embed:
    """AIリクエスト受付チャンネルに常駐させる案内emb。"""
    embed = discord.Embed(title="🤖 AIリクエスト受付", color=0x7C5CFF)
    embed.description = (
        "このチャンネルに文章で書くと、AIが選曲してキューに入れます。\n"
        "例:「back numberの失恋ソングを5曲」「米津玄師の眠れる曲を3曲」"
        "「雨の日に合う洋楽を10曲」\n"
        "選曲結果が出たら、**割り込み**（今の曲の次に全曲）か"
        "**キューの最後に追加**かをボタンで選んでください。")
    if not any_ai_key(guild_id):
        embed.set_footer(text="⚠️ AIのAPIキーが未設定です（管理者が /設定 で "
                              "Cerebras / Groq / Gemini のキーを設定してください）")
    return embed


async def post_ai_guide(guild_id: int, channel) -> None:
    """案内embを送信して、メッセージIDを設定に保存する。"""
    msg = await channel.send(embed=ai_guide_embed(guild_id))
    store.set_guild_config(guild_id, ai_guide_message_id=msg.id)


_guide_task: asyncio.Task | None = None


def start_guide_watcher(bot) -> None:
    global _guide_task
    if _guide_task is None or _guide_task.done():
        _guide_task = asyncio.create_task(_guide_watcher(bot))


async def _guide_watcher(bot) -> None:
    await bot.wait_until_ready()
    while True:
        try:
            for guild in list(bot.guilds):
                try:
                    await _guide_tick(guild)
                except Exception:
                    pass
        except Exception:
            pass
        await asyncio.sleep(30)


async def _guide_tick(guild) -> None:
    """案内embが一番下でなくなってから3分経ったら、消して最下部に再送信する。"""
    cfg = store.guild_config(guild.id)
    ch_id = int(cfg.get("ai_request_channel_id") or 0)
    if not ch_id:
        return
    channel = guild.get_channel(ch_id)
    if channel is None:
        return
    guide_id = int(cfg.get("ai_guide_message_id") or 0)
    last_id = channel.last_message_id
    if last_id is None or int(last_id) == guide_id:
        return
    last_time = discord.utils.snowflake_time(int(last_id))
    if (discord.utils.utcnow() - last_time).total_seconds() < 180:
        return
    if guide_id:
        try:
            old = await channel.fetch_message(guide_id)
            await old.delete()
        except Exception:
            pass
    await post_ai_guide(guild.id, channel)


async def handle_request_message(bot, message: discord.Message) -> None:
    """AIリクエスト受付チャンネルに書かれた文章を選曲リクエストとして処理する。"""
    if message.author.bot or message.guild is None:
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
    if not any_ai_key(message.guild.id):
        await message.reply(
            "⚠️ AIのAPIキーが未設定です。管理者が /設定 で Cerebras / Groq / "
            "Gemini のキーを設定してください", mention_author=False)
        return
    try:
        async with message.channel.typing():
            songs, summary = await pick_songs(message.guild.id, text)
    except Exception as e:
        import traceback
        traceback.print_exc()
        await message.reply(
            f"❌ AIの選曲に失敗しました。\n理由: {str(e)[:300]}",
            mention_author=False)
        return
    if not songs:
        await message.reply(
            "❌ 条件に合う曲が見つかりませんでした。書き方を変えて試してください",
            mention_author=False)
        return
    listing = "\n".join(
        f"{i + 1}. {s['artist']} / {s['title']}" if s["artist"]
        else f"{i + 1}. {s['title']}"
        for i, s in enumerate(songs))
    head = f"🤖 AIの選曲（{summary}）\n" if summary else "🤖 AIの選曲\n"
    view = InterruptConfirmView(bot, message.guild.id, songs,
                                message.author.id,
                                message.author.display_name,
                                message.channel.id)
    await message.channel.send(
        head + listing + "\n\n割り込み予約しますか？", view=view)

