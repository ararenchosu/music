# -*- coding: utf-8 -*-
"""情報BOTの11機能（外部API連携）と設置コマンド。

全機能共通の形:
- /〇〇設置 で「説明パネル（常設）」を設置し、ログ送信先も設定する
- パネルのセレクトメニューから使う。結果はログチャンネルへ embed で送る
- ログがパネルと同じチャンネルに流れると、送信直後に説明パネルが
  最下部へ自動で再設置される（埋もれ防止・core.schedule_panel_repost）
"""
from __future__ import annotations

import asyncio
import html
import random
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import discord
from discord import app_commands

import core
from core import (data, feature_cfg, fetch_json, fetch_text, guild_config,
                  now_jst, save_data, send_log)

FEATURES: dict = {}


# ---------------------------------------------------------------- 共通部品
class FeaturePanelView(discord.ui.View):
    """全機能共通の常設パネル（セレクト1個）。中身は FEATURES の定義に従う。"""

    def __init__(self, bot, key: str):
        super().__init__(timeout=None)
        self.bot = bot
        self.key = key
        meta = FEATURES[key]
        select = discord.ui.Select(
            custom_id=f"info:{key}",
            placeholder=meta.get("placeholder", "選んでください"),
            options=[discord.SelectOption(value=v, label=l, emoji=e)
                     for (v, l, e) in meta["options"]])
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction):
        try:
            value = interaction.data["values"][0]
        except Exception:
            return
        try:
            await FEATURES[self.key]["handler"](self.bot, interaction, value)
        except Exception as e:
            print(f"⚠️ パネル処理でエラー ({self.key}): {e}")
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(
                        "処理中にエラーが発生しました", ephemeral=True)
                else:
                    await interaction.response.send_message(
                        "処理中にエラーが発生しました", ephemeral=True)
            except Exception:
                pass


async def _defer(interaction: discord.Interaction) -> None:
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception:
        pass


async def _note(interaction: discord.Interaction, text: str) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except Exception:
        pass


async def _emit(bot, interaction, key: str, embed: discord.Embed,
                view: discord.ui.View | None = None,
                repost: bool = True):
    """パネル操作の結果をログチャンネルへ送り、操作者へ完了を伝える。"""
    msg = await send_log(bot, interaction.guild_id, key, embed, view=view,
                         repost=repost)
    if msg is None:
        await _note(interaction,
                    "ログ送信先が未設定か送信に失敗しました。"
                    "先に設置コマンドを実行してください。")
        return None
    await _note(interaction, "📩 ログチャンネルに送りました")
    return msg


def _is_admin(interaction: discord.Interaction) -> bool:
    return bool(interaction.user.guild_permissions.administrator)


# ---------------------------------------------------------------- 天気
WMO = {0: ("☀️", "快晴"), 1: ("🌤️", "晴れ"), 2: ("⛅", "一部曇り"),
       3: ("☁️", "曇り"), 45: ("🌫️", "霧"), 48: ("🌫️", "霧氷"),
       51: ("🌦️", "弱い霧雨"), 53: ("🌦️", "霧雨"), 55: ("🌧️", "強い霧雨"),
       56: ("🌧️", "着氷性の霧雨"), 57: ("🌧️", "着氷性の霧雨"),
       61: ("🌧️", "弱い雨"), 63: ("🌧️", "雨"), 65: ("🌧️", "強い雨"),
       66: ("🌧️", "着氷性の雨"), 67: ("🌧️", "着氷性の雨"),
       71: ("🌨️", "弱い雪"), 73: ("🌨️", "雪"), 75: ("❄️", "強い雪"),
       77: ("🌨️", "霧雪"), 80: ("🌦️", "弱いにわか雨"), 81: ("🌧️", "にわか雨"),
       82: ("⛈️", "激しいにわか雨"), 85: ("🌨️", "にわか雪"),
       86: ("🌨️", "にわか雪"), 95: ("⛈️", "雷雨"), 96: ("⛈️", "雷雨（雹）"),
       99: ("⛈️", "雷雨（雹）")}

PREF_OFFICE = {"北海道": "016000", "青森県": "020000", "岩手県": "030000",
               "宮城県": "040000", "秋田県": "050000", "山形県": "060000",
               "福島県": "070000", "茨城県": "080000", "栃木県": "090000",
               "群馬県": "100000", "埼玉県": "110000", "千葉県": "120000",
               "東京都": "130000", "神奈川県": "140000", "新潟県": "150000",
               "富山県": "160000", "石川県": "170000", "福井県": "180000",
               "山梨県": "190000", "長野県": "200000", "岐阜県": "210000",
               "静岡県": "220000", "愛知県": "230000", "三重県": "240000",
               "滋賀県": "250000", "京都府": "260000", "大阪府": "270000",
               "兵庫県": "280000", "奈良県": "290000", "和歌山県": "300000",
               "鳥取県": "310000", "島根県": "320000", "岡山県": "330000",
               "広島県": "340000", "山口県": "350000", "徳島県": "360000",
               "香川県": "370000", "愛媛県": "380000", "高知県": "390000",
               "福岡県": "400000", "佐賀県": "410000", "長崎県": "420000",
               "熊本県": "430000", "大分県": "440000", "宮崎県": "450000",
               "鹿児島県": "460100", "沖縄県": "471000"}


REGIONS = [
    ("北海道", ["北海道"]),
    ("東北", ["青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県"]),
    ("関東", ["茨城県", "栃木県", "群馬県", "埼玉県", "千葉県", "東京都",
              "神奈川県"]),
    ("中部", ["新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県",
              "岐阜県", "静岡県", "愛知県"]),
    ("近畿", ["三重県", "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県",
              "和歌山県"]),
    ("中国", ["鳥取県", "島根県", "岡山県", "広島県", "山口県"]),
    ("四国", ["徳島県", "香川県", "愛媛県", "高知県"]),
    ("九州・沖縄", ["福岡県", "佐賀県", "長崎県", "熊本県", "大分県",
                    "宮崎県", "鹿児島県", "沖縄県"]),
]
PREF_REGION = {p: r for r, prefs in REGIONS for p in prefs}


def _wmo(code) -> tuple[str, str]:
    return WMO.get(code, ("🌡️", "不明"))


async def geocode(place: str) -> dict | None:
    try:
        j = await fetch_json(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": place, "count": 1, "language": "ja",
                    "format": "json"})
    except Exception:
        return None
    results = j.get("results") or []
    if not results:
        return None
    r = results[0]
    admin1 = r.get("admin1") or ""
    return {"place": r.get("name") or place, "lat": r["latitude"],
            "lon": r["longitude"], "admin1": admin1,
            "office": PREF_OFFICE.get(admin1, "280000")}


async def _weather_fetch(area: dict) -> dict:
    return await fetch_json(
        "https://api.open-meteo.com/v1/forecast",
        params={"latitude": area["lat"], "longitude": area["lon"],
                "current": "temperature_2m,relative_humidity_2m,"
                           "apparent_temperature,weather_code,"
                           "wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,"
                         "temperature_2m_min,precipitation_probability_max",
                "timezone": "Asia/Tokyo", "forecast_days": 7})


def _weather_today_embed(area: dict, j: dict) -> discord.Embed:
    cur = j.get("current") or {}
    daily = j.get("daily") or {}
    emoji, desc = _wmo(cur.get("weather_code"))
    embed = discord.Embed(title=f"🌤️ {area['place']}の天気（今日）",
                          color=0x3498DB)
    embed.description = f"# {emoji} {desc}　{cur.get('temperature_2m')}℃"
    if daily.get("temperature_2m_max"):
        embed.add_field(name="最高 / 最低",
                        value=f"{daily['temperature_2m_max'][0]}℃ / "
                              f"{daily['temperature_2m_min'][0]}℃",
                        inline=True)
    prob = (daily.get("precipitation_probability_max") or [None])[0]
    if prob is not None:
        embed.add_field(name="降水確率", value=f"{prob}%", inline=True)
    embed.add_field(name="体感温度",
                    value=f"{cur.get('apparent_temperature')}℃", inline=True)
    embed.add_field(name="湿度", value=f"{cur.get('relative_humidity_2m')}%",
                    inline=True)
    embed.add_field(name="風速", value=f"{cur.get('wind_speed_10m')} km/h",
                    inline=True)
    embed.set_footer(text="出典: Open-Meteo")
    return embed


def _weather_week_embed(area: dict, j: dict) -> discord.Embed:
    daily = j.get("daily") or {}
    lines = []
    for i, dstr in enumerate(daily.get("time", [])):
        d = datetime.strptime(dstr, "%Y-%m-%d")
        wd = "月火水木金土日"[d.weekday()]
        emoji, desc = _wmo(daily["weather_code"][i])
        prob = daily["precipitation_probability_max"][i]
        lines.append(f"**{d.month}/{d.day}（{wd}）** {emoji}{desc}　"
                     f"{daily['temperature_2m_max'][i]}℃/"
                     f"{daily['temperature_2m_min'][i]}℃　"
                     f"☔{prob if prob is not None else '-'}%")
    embed = discord.Embed(title=f"📅 {area['place']}の週間天気",
                          description="\n".join(lines), color=0x3498DB)
    embed.set_footer(text="出典: Open-Meteo")
    return embed


class RegionModal(discord.ui.Modal, title="天気の地域を変更"):
    place = discord.ui.TextInput(label="都市名", placeholder="例: 大阪市 / 東京 / 札幌市",
                                 max_length=30)

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        await _defer(interaction)
        area = await geocode(str(self.place.value).strip())
        if area is None:
            await _note(interaction, "その地名が見つかりませんでした")
            return
        guild_config(interaction.guild_id)["area"] = area
        save_data()
        embed = discord.Embed(
            title="🗺️ 地域を変更しました",
            description=f"{area['place']}（{area['admin1']}）",
            color=0x3498DB)
        await send_log(self.bot, interaction.guild_id, "weather", embed)
        await _note(interaction, f"✅ 地域を {area['place']} に変更しました")


PREF_CITIES = [
    ("北海道", 43.06, 141.35), ("青森県", 40.82, 140.74),
    ("岩手県", 39.70, 141.15), ("宮城県", 38.27, 140.87),
    ("秋田県", 39.72, 140.10), ("山形県", 38.24, 140.34),
    ("福島県", 37.75, 140.47), ("茨城県", 36.34, 140.45),
    ("栃木県", 36.57, 139.88), ("群馬県", 36.39, 139.06),
    ("埼玉県", 35.86, 139.65), ("千葉県", 35.61, 140.12),
    ("東京都", 35.68, 139.69), ("神奈川県", 35.44, 139.64),
    ("新潟県", 37.92, 139.06), ("富山県", 36.70, 137.21),
    ("石川県", 36.56, 136.66), ("福井県", 36.07, 136.22),
    ("山梨県", 35.66, 138.57), ("長野県", 36.65, 138.19),
    ("岐阜県", 35.42, 136.76), ("静岡県", 34.98, 138.38),
    ("愛知県", 35.18, 136.91), ("三重県", 34.73, 136.51),
    ("滋賀県", 35.00, 135.87), ("京都府", 35.01, 135.77),
    ("大阪府", 34.69, 135.50), ("兵庫県", 34.69, 135.20),
    ("奈良県", 34.69, 135.83), ("和歌山県", 34.23, 135.17),
    ("鳥取県", 35.50, 134.24), ("島根県", 35.47, 133.05),
    ("岡山県", 34.66, 133.92), ("広島県", 34.39, 132.46),
    ("山口県", 34.19, 131.47), ("徳島県", 34.07, 134.56),
    ("香川県", 34.34, 134.04), ("愛媛県", 33.84, 132.77),
    ("高知県", 33.55, 133.53), ("福岡県", 33.59, 130.40),
    ("佐賀県", 33.26, 130.30), ("長崎県", 32.75, 129.87),
    ("熊本県", 32.79, 130.74), ("大分県", 33.24, 131.61),
    ("宮崎県", 31.91, 131.42), ("鹿児島県", 31.59, 130.56),
    ("沖縄県", 26.21, 127.68),
]


async def build_nationwide_weather_embed() -> discord.Embed:
    lats = ",".join(str(c[1]) for c in PREF_CITIES)
    lons = ",".join(str(c[2]) for c in PREF_CITIES)
    j = await fetch_json(
        "https://api.open-meteo.com/v1/forecast",
        params={"latitude": lats, "longitude": lons,
                "daily": ("weather_code,temperature_2m_max,"
                          "temperature_2m_min,precipitation_probability_max"),
                "timezone": "Asia/Tokyo", "forecast_days": 1})
    if isinstance(j, dict):
        j = [j]
    per_pref = {}
    for (name, _la, _lo), loc in zip(PREF_CITIES, j):
        d = loc["daily"]
        emoji, desc = _wmo(d["weather_code"][0])
        pop = (d.get("precipitation_probability_max") or [None])[0]
        line = (f"{emoji} **{name}** {desc} "
                f"{d['temperature_2m_max'][0]:.0f}°/"
                f"{d['temperature_2m_min'][0]:.0f}°")
        if pop is not None:
            line += f" ☔{pop:.0f}%"
        per_pref[name] = line
    lines = []
    for region, prefs in REGIONS:
        lines.append(f"**【{region}】**")
        for p in prefs:
            if p in per_pref:
                lines.append(per_pref[p])
    embed = discord.Embed(title="🗾 全国の天気（47都道府県・今日）",
                          description="\n".join(lines), color=0x3498DB)
    embed.set_footer(text="出典: Open-Meteo（県庁所在地の予報）")
    return embed

async def _weather_handler(bot, interaction, value):
    gid = interaction.guild_id
    area = guild_config(gid)["area"]
    if value == "auto":
        await _toggle_auto(bot, interaction, "weather")
        return
    if value == "region":
        if not _is_admin(interaction):
            await _note(interaction, "地域の変更は管理者のみ可能です")
            return
        await interaction.response.send_modal(RegionModal(bot))
        return
    if value == "nation":
        await _defer(interaction)
        try:
            embed = await build_nationwide_weather_embed()
        except Exception:
            await _note(interaction, "天気の取得に失敗しました")
            return
        await _emit(bot, interaction, "weather", embed)
        return
    await _defer(interaction)
    try:
        j = await _weather_fetch(area)
    except Exception:
        await _note(interaction, "天気の取得に失敗しました")
        return
    embed = _weather_today_embed(area, j) if value == "today" \
        else _weather_week_embed(area, j)
    await _emit(bot, interaction, "weather", embed)


# ---------------------------------------------------------------- 地震・津波
SCALE_TEXT = {10: "1", 20: "2", 30: "3", 40: "4", 45: "5弱", 50: "5強",
              55: "6弱", 60: "6強", 70: "7"}
TSUNAMI_TEXT = {"None": "なし", "Unknown": "不明", "Checking": "調査中",
                "NonEffective": "若干の海面変動あり", "Watch": "津波注意報",
                "Warning": "津波警報", "MajorWarning": "大津波警報"}


def _scale_color(scale: int) -> int:
    if scale >= 50:
        return 0xE74C3C
    if scale >= 45:
        return 0xE67E22
    if scale >= 30:
        return 0xF1C40F
    return 0x2ECC71


async def p2p_history() -> list:
    try:
        items = await fetch_json(
            "https://api.p2pquake.net/v2/history",
            params={"codes": "551,552", "limit": "10"})
    except Exception:
        return []
    return items if isinstance(items, list) else []


def quake_embed(item: dict) -> discord.Embed:
    eq = item.get("earthquake") or {}
    hypo = eq.get("hypocenter") or {}
    scale = eq.get("maxScale", -1)
    embed = discord.Embed(
        title=f"🚨 地震速報　最大震度 {SCALE_TEXT.get(scale, '不明')}",
        color=_scale_color(scale if scale > 0 else 0))
    depth = hypo.get("depth", -1)
    mag = hypo.get("magnitude", -1)
    embed.add_field(name="発生時刻", value=eq.get("time", "-"), inline=False)
    embed.add_field(name="震源地", value=hypo.get("name") or "-", inline=True)
    embed.add_field(name="深さ",
                    value="ごく浅い" if depth == -1 else f"{depth} km",
                    inline=True)
    embed.add_field(name="規模",
                    value="不明" if mag == -1 else f"M{mag}", inline=True)
    embed.add_field(name="津波",
                    value=TSUNAMI_TEXT.get(eq.get("domesticTsunami"),
                                           "不明"),
                    inline=True)
    embed.set_footer(text="出典: P2P地震情報")
    return embed


def tsunami_embed(item: dict) -> discord.Embed:
    embed = discord.Embed(title="🌊 津波情報", color=0xE67E22)
    if item.get("cancelled"):
        embed.description = "津波警報・注意報は解除されました"
        return embed
    lines = []
    for a in (item.get("areas") or [])[:20]:
        grade = TSUNAMI_TEXT.get(a.get("grade"), a.get("grade") or "")
        lines.append(f"**{a.get('name')}**: {grade}")
    embed.description = "\n".join(lines) or "詳細不明"
    embed.set_footer(text="出典: P2P地震情報")
    return embed


async def _quake_handler(bot, interaction, value):
    await _defer(interaction)
    items = [i for i in await p2p_history() if i.get("code") == 551]
    if not items:
        await _emit(bot, interaction, "quake", discord.Embed(
            title="🚨 最近の地震", description="直近の地震情報はありません",
            color=0xE74C3C))
        return
    lines = []
    for it in items[:5]:
        eq = it.get("earthquake") or {}
        hypo = eq.get("hypocenter") or {}
        scale = SCALE_TEXT.get(eq.get("maxScale"), "不明")
        mag = eq.get("magnitude", -1)
        lines.append(f"震度{scale}　{eq.get('time', '')}　"
                     f"{hypo.get('name', '-')}　"
                     f"{'M' + str(mag) if mag != -1 else ''}")
    await _emit(bot, interaction, "quake", discord.Embed(
        title="🚨 最近の地震", description="\n".join(lines), color=0xE74C3C))


# ---------------------------------------------------------------- 警報・注意報
WARN_NAMES = {"02": "暴風雪警報", "03": "大雨警報", "04": "洪水警報",
              "05": "暴風警報", "06": "大雪警報", "07": "波浪警報",
              "08": "高潮警報", "09": "土砂災害警報",
              "10": "大雨注意報", "12": "大雪注意報", "13": "風雪注意報",
              "14": "雷注意報", "15": "強風注意報", "16": "波浪注意報",
              "17": "融雪注意報", "18": "洪水注意報", "19": "高潮注意報",
              "20": "濃霧注意報", "21": "乾燥注意報", "22": "なだれ注意報",
              "23": "低温注意報", "24": "霜注意報", "25": "着氷注意報",
              "26": "着雪注意報", "27": "その他の注意報",
              "29": "土砂災害注意報",
              "32": "暴風雪特別警報", "33": "大雨特別警報",
              "35": "暴風特別警報", "36": "大雪特別警報",
              "37": "波浪特別警報", "38": "高潮特別警報",
              "39": "土砂災害特別警報",
              "43": "大雨危険警報", "45": "洪水危険警報",
              "48": "高潮危険警報", "49": "土砂災害危険警報"}


async def jma_pref_warnings(office: str) -> list:
    """その都道府県で発表中の警報・注意報名を都道府県単位で集約して返す。

    市町村単位の内訳は返さない（都道府県ぶんの名前だけ）。
    並びは 特別警報 → 警報 → 注意報。
    """
    j = await fetch_json(
        f"https://www.jma.go.jp/bosai/warning/data/warning/{office}.json")
    found = []
    for at in j.get("areaTypes", []):
        for area in at.get("areas", []):
            for w in area.get("warnings", []):
                code = w.get("code")
                if not code or w.get("status") == "解除":
                    continue
                name = WARN_NAMES.get(str(code),
                                      f"警報・注意報（コード{code}）")
                if name not in found:
                    found.append(name)

    def rank(name: str) -> int:
        if "特別警報" in name or "危険警報" in name:
            return 0
        if "警報" in name:
            return 1
        return 2

    return sorted(found, key=lambda n: (rank(n), n))


async def _toggle_warn_auto(bot, interaction) -> None:
    cfg = feature_cfg(interaction.guild_id, "warning")
    settings = cfg["settings"]
    new = not settings.get("warn_auto", True)
    settings["warn_auto"] = new
    save_data()
    try:
        await core.post_panel(bot, interaction.guild_id, "warning")
    except Exception:
        pass
    await _note(interaction,
                f"🔁 警報・注意報の自動通知を {'ON' if new else 'OFF'} "
                "にしました")


class PagerView(discord.ui.View):
    """前へ/次へボタンで embed のページを切り替えるビュー。"""

    def __init__(self, pages: list):
        super().__init__(timeout=None)
        self.pages = pages
        self.i = 0
        self._sync()

    def _sync(self):
        self.prev_btn.disabled = self.i <= 0
        self.next_btn.disabled = self.i >= len(self.pages) - 1

    async def _go(self, interaction: discord.Interaction, delta: int):
        self.i = min(max(self.i + delta, 0), len(self.pages) - 1)
        self._sync()
        try:
            await interaction.response.edit_message(
                embed=self.pages[self.i], view=self)
        except discord.NotFound:
            pass

    @discord.ui.button(label="◀ 前へ", style=discord.ButtonStyle.secondary,
                       custom_id="info:pager:prev")
    async def prev_btn(self, interaction: discord.Interaction,
                       button: discord.ui.Button):
        await self._go(interaction, -1)

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.secondary,
                       custom_id="info:pager:next")
    async def next_btn(self, interaction: discord.Interaction,
                       button: discord.ui.Button):
        await self._go(interaction, 1)


def _warnings_pages(by_pref: dict) -> list:
    """全国の警報・注意報を地方ごとのページに分ける（全47都道府県表示）。

    発表中のない都道府県は「発表中の警報はありません」と表示する。
    """
    pages = []
    total = len(REGIONS)
    for n, (region, prefs) in enumerate(REGIONS, 1):
        lines = []
        for p in prefs:
            names = by_pref.get(p)
            if names:
                lines.append(f"{p}: {'、'.join(names)}")
            else:
                lines.append(f"{p}: 発表中の警報はありません")
        embed = discord.Embed(
            title=f"⚠️ 全国の警報・注意報（{len(by_pref)}都道府県で発表中）",
            description="\n".join(lines), color=0xE67E22)
        embed.set_footer(
            text=f"{region}（{n}/{total}ページ） • 出典: 気象庁")
        pages.append(embed)
    return pages


def _warning_change_pages(added: list) -> list:
    """新しく発表された警報・注意報を地方ごとのページに分ける。"""

    def region_of(line: str) -> str:
        return PREF_REGION.get(line.split(":", 1)[0], "その他")

    spec = []
    for region, _prefs in REGIONS:
        lines = [f"・{x}" for x in added if region_of(x) == region]
        for k in range(0, len(lines), 15):
            spec.append((region, lines[k:k + 15]))
    pages = []
    for n, (region, chunk) in enumerate(spec, 1):
        embed = discord.Embed(title="🆕 警報・注意報が発表されました（全国）",
                              description="\n".join(chunk),
                              color=0xE74C3C, timestamp=now_jst())
        if len(spec) > 1:
            embed.set_footer(text=f"{region}（{n}/{len(spec)}ページ）")
        pages.append(embed)
    return pages

async def _warning_handler(bot, interaction, value):
    if value == "warn_auto":
        await _toggle_warn_auto(bot, interaction)
        return
    await _defer(interaction)
    if value == "tsunami":
        items = [i for i in await p2p_history() if i.get("code") == 552]
        if items:
            await _emit(bot, interaction, "warning", tsunami_embed(items[0]))
        else:
            await _emit(bot, interaction, "warning", discord.Embed(
                title="🌊 津波情報", description="現在、津波情報はありません",
                color=0xE67E22))
        return
    by_pref = _WARN_CACHE.get("by_pref") or {}
    if not by_pref:
        try:
            by_pref = await _fetch_all_warnings()
            _WARN_CACHE["by_pref"] = by_pref
        except Exception:
            await _note(interaction, "警報情報の取得に失敗しました")
            return
    pages = _warnings_pages(by_pref)
    await _emit(bot, interaction, "warning", pages[0],
                view=PagerView(pages))

# ---------------------------------------------------------------- 監視ループ
async def quake_monitor(bot) -> None:
    await bot.wait_until_ready()
    initialized = False
    while not bot.is_closed():
        try:
            items = await p2p_history()
            mon = data()["monitors"]
            q_seen = set(mon.get("quake_ids", []))
            t_seen = set(mon.get("tsunami_ids", []))
            new_q, new_t = [], []
            for it in items:
                iid = it.get("id")
                if not iid:
                    continue
                if it.get("code") == 551 and iid not in q_seen:
                    new_q.append(it)
                    q_seen.add(iid)
                elif it.get("code") == 552 and iid not in t_seen:
                    new_t.append(it)
                    t_seen.add(iid)
            if initialized:
                guilds = list(data()["guilds"].items())
                for it in reversed(new_q):
                    scale = (it.get("earthquake") or {}).get("maxScale", -1)
                    for gid_s, gcfg in guilds:
                        fcfg = gcfg.get("features", {}).get("quake")
                        if not fcfg or not fcfg.get("log_channel"):
                            continue
                        threshold = int((fcfg.get("settings") or {})
                                        .get("min_scale", 30))
                        if scale >= threshold:
                            await send_log(bot, int(gid_s), "quake",
                                           quake_embed(it))
                for it in reversed(new_t):
                    for gid_s, gcfg in guilds:
                        fcfg = gcfg.get("features", {}).get("warning")
                        if not fcfg or not fcfg.get("log_channel"):
                            continue
                        await send_log(bot, int(gid_s), "warning",
                                       tsunami_embed(it))
            mon["quake_ids"] = list(q_seen)[-60:]
            mon["tsunami_ids"] = list(t_seen)[-60:]
            save_data()
            initialized = True
        except Exception as e:
            print(f"⚠️ 地震監視でエラー: {e}")
        await asyncio.sleep(45)


_WARN_CACHE: dict = {"by_pref": {}}


async def _fetch_all_warnings() -> dict:
    """全都道府県の警報・注意報を都道府県単位で取得する。

    取得に失敗した県だけ前回分を維持する（解除された県は正しく消える）。
    """
    sem = asyncio.Semaphore(8)

    async def one(pref: str, office: str):
        async with sem:
            try:
                names = await jma_pref_warnings(office)
            except Exception:
                return pref, None
            return pref, names

    results = await asyncio.gather(
        *[one(p, o) for p, o in PREF_OFFICE.items()])
    by_pref = {}
    for pref, names in results:
        if names is None:
            old = _WARN_CACHE.get("by_pref", {}).get(pref)
            if old:
                by_pref[pref] = old
        elif names:
            by_pref[pref] = names
    return by_pref


def _warning_desc(guild_id: int, cfg: dict):
    on = (cfg.get("settings") or {}).get("warn_auto", True)
    return [("対象地域", "全国"), ("自動通知", "ON" if on else "OFF")]


async def warning_monitor(bot) -> None:
    """全国の警報・注意報を5分ごとに監視し、都道府県単位で発表/解除を送る。"""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            by_pref = await _fetch_all_warnings()
            _WARN_CACHE["by_pref"] = by_pref
            for gid_s, gcfg in list(data()["guilds"].items()):
                fcfg = gcfg.get("features", {}).get("warning")
                if not fcfg or not fcfg.get("log_channel"):
                    continue
                gid = int(gid_s)
                settings = feature_cfg(gid, "warning")["settings"]
                prev = settings.get("warn_all_prev")
                if not isinstance(prev, dict):
                    settings["warn_all_prev"] = by_pref
                    save_data()
                    continue
                if not settings.get("warn_auto", True):
                    settings["warn_all_prev"] = by_pref
                    save_data()
                    continue
                added = []
                for pref, names in by_pref.items():
                    new = [n for n in names
                           if n not in prev.get(pref, [])]
                    if new:
                        added.append(f"{pref}: {'、'.join(new)}")
                settings["warn_all_prev"] = by_pref
                save_data()
                if added:
                    pages = _warning_change_pages(added)
                    if len(pages) > 1:
                        await send_log(bot, gid, "warning", pages[0],
                                       view=PagerView(pages))
                    else:
                        await send_log(bot, gid, "warning", pages[0])
        except Exception as e:
            print(f"⚠️ 警報監視でエラー: {e}")
        await asyncio.sleep(300)


async def warning_board_loop(bot) -> None:
    """警報ボード（全47都道府県・地方ページ）を1時間ごとに置き直す。

    置き直す直前に必ず最新データを取り直す（起動直後の空データで
    出してしまうのを防ぐ）。起動時にも1回置き直す。
    """
    await bot.wait_until_ready()
    first = True
    while not bot.is_closed():
        try:
            now_ts = now_jst().timestamp()
            due = []
            for gid_s, gcfg in list(data()["guilds"].items()):
                fcfg = gcfg.get("features", {}).get("warning")
                if not fcfg or not fcfg.get("log_channel"):
                    continue
                gid = int(gid_s)
                settings = feature_cfg(gid, "warning")["settings"]
                if first or now_ts - float(
                        settings.get("board_at") or 0) >= 3600:
                    due.append((gid, fcfg, settings))
            if due:
                by_pref = await _fetch_all_warnings()
                _WARN_CACHE["by_pref"] = by_pref
                pages = _warnings_pages(by_pref)
                for gid, fcfg, settings in due:
                    channel = bot.get_channel(fcfg["log_channel"])
                    if channel is None:
                        continue
                    old_id = settings.get("board_message")
                    if old_id:
                        try:
                            old = await channel.fetch_message(old_id)
                            await old.delete()
                        except Exception:
                            pass
                    msg = await channel.send(embed=pages[0],
                                             view=PagerView(pages))
                    settings["board_message"] = msg.id
                    settings["board_at"] = now_ts
                    save_data()
                    core.schedule_panel_repost(bot, gid, "warning")
            first = False
        except Exception as e:
            print(f"⚠️ 警報ボードでエラー: {e}")
        await asyncio.sleep(300)

# ---------------------------------------------------------------- ニュース
NHK_CATS = {"総合": "0", "社会": "1", "科学・文化": "2", "経済": "4",
            "国際": "5", "スポーツ": "6"}


YAHOO_TOP = "https://news.yahoo.co.jp/rss/topics/top-picks.xml"
NHK_TOP = "https://www.nhk.or.jp/rss/news/cat0.xml"


def _parse_rss(xml_text: str) -> list:
    root = ET.fromstring(xml_text)
    out = []
    for item in root.iter("item"):
        title = item.findtext("title")
        link = item.findtext("link")
        if not (title and link):
            continue
        dt = None
        pub = item.findtext("pubDate")
        if pub:
            try:
                dt = parsedate_to_datetime(pub)
            except Exception:
                dt = None
        out.append({"title": title, "link": link, "dt": dt})
    return out


async def build_news_embed(cat_name: str) -> discord.Embed:
    items = _parse_rss(await fetch_text(
        f"https://www.nhk.or.jp/rss/news/cat{NHK_CATS[cat_name]}.xml"))
    for it in items:
        it["source"] = "NHK"
    if cat_name == "総合":
        try:
            yahoo = _parse_rss(await fetch_text(YAHOO_TOP))
            for it in yahoo:
                it["source"] = "Yahoo"
            items += yahoo
        except Exception:
            pass
        items.sort(key=lambda x: x["dt"].timestamp() if x["dt"] else 0,
                   reverse=True)
    lines = [f"・[{it['title']}]({it['link']})" for it in items[:8]]
    embed = discord.Embed(title=f"📰 ニュース（{cat_name}）",
                          description="\n".join(lines) or "記事がありません",
                          color=0x95A5A6)
    embed.set_footer(text="出典: NHKニュース・Yahoo!ニュース")
    return embed


def news_article_embed(item: dict) -> discord.Embed:
    is_yahoo = item.get("source") == "Yahoo"
    embed = discord.Embed(title=f"📰 {item['title']}", url=item["link"],
                          color=0xE60033 if is_yahoo else 0x95A5A6)
    when = ""
    if item.get("dt"):
        when = item["dt"].astimezone(core.JST).strftime("%m/%d %H:%M")
    embed.set_footer(text=f"{'Yahoo!ニュース' if is_yahoo else 'NHKニュース'}"
                          f" {when}")
    return embed


async def news_monitor(bot) -> None:
    """NHK総合とYahoo主要を5分ごとに確認し、新着記事を1件ずつ送信する。"""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            items = []
            for source, url in (("NHK", NHK_TOP), ("Yahoo", YAHOO_TOP)):
                try:
                    got = _parse_rss(await fetch_text(url))
                except Exception:
                    continue
                for it in got:
                    it["source"] = source
                items += got
            uniq, seen_links = [], set()
            for it in items:
                if it["link"] not in seen_links:
                    seen_links.add(it["link"])
                    uniq.append(it)
            items = uniq
            mon = data()["monitors"]
            seen = set(mon.get("news_seen", []))
            seeded = bool(mon.get("news_seeded"))
            fresh = [it for it in items if it["link"] not in seen]
            mon["news_seen"] = list(seen | {it["link"] for it in items})[-300:]
            mon["news_seeded"] = True
            save_data()
            if fresh and seeded:
                fresh.sort(key=lambda x: x["dt"].timestamp() if x["dt"] else 0)
                fresh = fresh[-10:]
                for gid_s, gcfg in list(data()["guilds"].items()):
                    fcfg = gcfg.get("features", {}).get("news")
                    if not fcfg or not fcfg.get("log_channel"):
                        continue
                    if not (fcfg.get("settings") or {}).get("auto", True):
                        continue
                    for it in fresh:
                        await send_log(bot, int(gid_s), "news",
                                       news_article_embed(it))
        except Exception as e:
            print(f"⚠️ ニュース監視でエラー: {e}")
        await asyncio.sleep(300)



async def _news_handler(bot, interaction, value):
    if value == "auto":
        await _toggle_auto(bot, interaction, "news")
        return
    await _defer(interaction)
    try:
        embed = await build_news_embed(value)
    except Exception:
        await _note(interaction, "ニュースの取得に失敗しました")
        return
    await _emit(bot, interaction, "news", embed)


# ---------------------------------------------------------------- 今日は何の日
async def build_onthisday_embed() -> discord.Embed:
    now = now_jst()
    url = (f"https://api.wikimedia.org/feed/v1/wikipedia/ja/onthisday/all/"
           f"{now.month:02d}/{now.day:02d}")
    j = await fetch_json(url)
    embed = discord.Embed(title=f"📅 今日は何の日（{now.month}月{now.day}日）",
                          color=0x9B59B6)
    holidays = j.get("holidays") or []
    if holidays:
        embed.add_field(name="記念日・行事",
                        value="\n".join(f"・{h.get('text', '')}"
                                        for h in holidays[:8]),
                        inline=False)
    events = j.get("events") or []
    if events:
        lines = []
        for e in events[:6]:
            year = e.get("year")
            lines.append(f"・{year}年: {e.get('text', '')}"[:300])
        embed.add_field(name="出来事", value="\n".join(lines), inline=False)
    births = j.get("births") or []
    if births:
        lines = [f"・{b.get('year')}年: {b.get('text', '')}"[:200]
                 for b in births[:5]]
        embed.add_field(name="誕生日", value="\n".join(lines), inline=False)
    if not (holidays or events or births):
        embed.description = "情報が見つかりませんでした"
    embed.set_footer(text="出典: Wikipedia")
    return embed


async def _onthisday_handler(bot, interaction, value):
    if value == "auto":
        await _toggle_auto(bot, interaction, "onthisday")
        return
    await _defer(interaction)
    try:
        embed = await build_onthisday_embed()
    except Exception:
        await _note(interaction, "情報の取得に失敗しました")
        return
    await _emit(bot, interaction, "onthisday", embed)


# ---------------------------------------------------------------- アニメ
def _season_of(month: int) -> tuple[str, int]:
    now = now_jst()
    if month in (12, 1, 2):
        return "WINTER", now.year + (1 if month == 12 else 0)
    if month in (3, 4, 5):
        return "SPRING", now.year
    if month in (6, 7, 8):
        return "SUMMER", now.year
    return "FALL", now.year


async def _anilist(query: str, variables: dict) -> dict:
    return await fetch_json("https://graphql.anilist.co",
                            json_body={"query": query,
                                       "variables": variables})


async def build_anime_today_embed() -> discord.Embed:
    now = now_jst()
    start = int(now.replace(hour=0, minute=0, second=0,
                            microsecond=0).timestamp())
    end = start + 86400
    q = """query($s:Int,$e:Int){Page(page:1,perPage:30){
    airingSchedules(airingAt_greater:$s,airingAt_lesser:$e,sort:TIME){
    airingAt episode media{title{native romaji}}}}}"""
    j = await _anilist(q, {"s": start, "e": end})
    seen = set()
    lines = []
    for s in j["data"]["Page"]["airingSchedules"]:
        title = (s["media"]["title"].get("native")
                 or s["media"]["title"].get("romaji") or "?")
        key = (title, s["episode"])
        if key in seen:
            continue
        seen.add(key)
        t = datetime.fromtimestamp(s["airingAt"], tz=core.JST)
        lines.append(f"{t:%H:%M}　第{s['episode']}話　{title}")
    embed = discord.Embed(
        title="📺 今日放送のアニメ",
        description="\n".join(lines[:25]) or "今日の放送はありません",
        color=0xFF6B9D)
    embed.set_footer(text="出典: AniList")
    return embed


async def build_anime_season_embed() -> discord.Embed:
    season, year = _season_of(now_jst().month)
    q = """query($s:MediaSeason,$y:Int){Page(page:1,perPage:15){
    media(season:$s,seasonYear:$y,type:ANIME,sort:POPULARITY_DESC){
    title{native romaji} averageScore}}}"""
    j = await _anilist(q, {"s": season, "y": year})
    lines = []
    for i, m in enumerate(j["data"]["Page"]["media"], 1):
        title = m["title"].get("native") or m["title"].get("romaji")
        score = m.get("averageScore")
        lines.append(f"{i}. {title}"
                     + (f"（スコア {score}）" if score else ""))
    embed = discord.Embed(title=f"📺 今期アニメ（{year} {season}） 人気順",
                          description="\n".join(lines), color=0xFF6B9D)
    embed.set_footer(text="出典: AniList")
    return embed


async def _anime_handler(bot, interaction, value):
    if value == "auto":
        await _toggle_auto(bot, interaction, "anime")
        return
    await _defer(interaction)
    try:
        embed = await build_anime_today_embed() if value == "today" \
            else await build_anime_season_embed()
    except Exception:
        await _note(interaction, "アニメ情報の取得に失敗しました")
        return
    await _emit(bot, interaction, "anime", embed)


# ---------------------------------------------------------------- 猫・犬
async def _pet_handler(bot, interaction, value):
    await _defer(interaction)
    try:
        if value == "cat":
            j = await fetch_json("https://api.thecatapi.com/v1/images/search")
            url_img = j[0]["url"]
            title = "🐱 ランダム猫"
        else:
            j = await fetch_json("https://dog.ceo/api/breeds/image/random")
            url_img = j["message"]
            title = "🐶 ランダム犬"
    except Exception:
        await _note(interaction, "画像の取得に失敗しました")
        return
    embed = discord.Embed(title=title, color=0xF1C40F)
    embed.set_image(url=url_img)
    await _emit(bot, interaction, "pet", embed)


# ---------------------------------------------------------------- クイズ
QUIZ_TIME_LIMIT = 120
QUIZ_TICK = 10

# 都道府県と庁所在地
_PREFECTURES = [
    ("北海道", "札幌"), ("青森県", "青森"), ("岩手県", "盛岡"),
    ("宮城県", "仙台"), ("秋田県", "秋田"), ("山形県", "山形"),
    ("福島県", "福島"), ("茨城県", "水戸"), ("栃木県", "宇都宮"),
    ("群馬県", "前橋"), ("埼玉県", "さいたま"), ("千葉県", "千葉"),
    ("東京都", "新宿区"), ("神奈川県", "横浜"), ("新潟県", "新潟"),
    ("富山県", "富山"), ("石川県", "金沢"), ("福井県", "福井"),
    ("山梨県", "甲府"), ("長野県", "長野"), ("岐阜県", "岐阜"),
    ("静岡県", "静岡"), ("愛知県", "名古屋"), ("三重県", "津"),
    ("滋賀県", "大津"), ("京都府", "京都"), ("大阪府", "大阪"),
    ("兵庫県", "神戸"), ("奈良県", "奈良"), ("和歌山県", "和歌山"),
    ("鳥取県", "鳥取"), ("島根県", "松江"), ("岡山県", "岡山"),
    ("広島県", "広島"), ("山口県", "山口"), ("徳島県", "徳島"),
    ("香川県", "高松"), ("愛媛県", "松山"), ("高知県", "高知"),
    ("福岡県", "福岡"), ("佐賀県", "佐賀"), ("長崎県", "長崎"),
    ("熊本県", "熊本"), ("大分県", "大分"), ("宮崎県", "宮崎"),
    ("鹿児島県", "鹿児島"), ("沖縄県", "那覇"),
]

# 元素記号と元素名
_ELEMENTS = [
    ("H", "水素"), ("He", "ヘリウム"), ("Li", "リチウム"),
    ("Be", "ベリリウム"), ("B", "ホウ素"), ("C", "炭素"),
    ("N", "窒素"), ("O", "酸素"), ("F", "フッ素"), ("Ne", "ネオン"),
    ("Na", "ナトリウム"), ("Mg", "マグネシウム"), ("Al", "アルミニウム"),
    ("Si", "ケイ素"), ("P", "リン"), ("S", "硫黄"), ("Cl", "塩素"),
    ("K", "カリウム"), ("Ca", "カルシウム"), ("Fe", "鉄"),
    ("Cu", "銅"), ("Zn", "亜鉛"), ("Ag", "銀"), ("I", "ヨウ素"),
    ("Ba", "バリウム"), ("Pt", "白金"), ("Au", "金"), ("Hg", "水銀"),
    ("Pb", "鉛"), ("Sn", "すず"), ("Ni", "ニッケル"),
    ("Co", "コバルト"), ("Mn", "マンガン"), ("Cr", "クロム"),
    ("Br", "臭素"), ("W", "タングステン"), ("U", "ウラン"),
]

# (国名, 首都, 難易度)
_COUNTRIES = [
    ("アメリカ", "ワシントン", 1), ("イギリス", "ロンドン", 1),
    ("フランス", "パリ", 1), ("ドイツ", "ベルリン", 1),
    ("イタリア", "ローマ", 1), ("中国", "北京", 1), ("韓国", "ソウル", 1),
    ("スペイン", "マドリード", 2), ("ロシア", "モスクワ", 2),
    ("インド", "ニューデリー", 2), ("タイ", "バンコク", 2),
    ("ベトナム", "ハノイ", 2), ("エジプト", "カイロ", 2),
    ("オーストラリア", "キャンベラ", 2), ("カナダ", "オタワ", 2),
    ("ブラジル", "ブラジリア", 2), ("トルコ", "アンカラ", 2),
    ("インドネシア", "ジャカルタ", 2), ("フィリピン", "マニラ", 2),
    ("モンゴル", "ウランバートル", 2), ("スイス", "ベルン", 2),
    ("オランダ", "アムステルダム", 2), ("スウェーデン", "ストックホルム", 2),
    ("ギリシャ", "アテネ", 2), ("ポルトガル", "リスボン", 2),
    ("ニュージーランド", "ウェリントン", 2), ("メキシコ", "メキシコシティ", 2),
    ("アルゼンチン", "ブエノスアイレス", 2), ("南アフリカ", "プレトリア", 2),
    ("ケニア", "ナイロビ", 2), ("サウジアラビア", "リヤド", 2),
]

# (カテゴリ, 難易度, 問題, 正解, 不正解3つ) — 日本人向けの自作問題
_QUIZ_BANK = [
    ("日本史", 1, "江戸幕府を開いた人物は誰？", "徳川家康",
     ["織田信長", "豊臣秀吉", "徳川家光"]),
    ("日本史", 1, "794年に平安京へ都を移した天皇は誰？", "桓武天皇",
     ["聖武天皇", "天智天皇", "推古天皇"]),
    ("日本史", 1, "関ヶ原の戦いが起きた年は？", "1600年",
     ["1575年", "1615年", "1703年"]),
    ("日本史", 2, "鎌倉幕府を開いた人物は誰？", "源頼朝",
     ["源義経", "平清盛", "足利尊氏"]),
    ("日本史", 2, "本能寺の変で織田信長を討った人物は誰？", "明智光秀",
     ["豊臣秀吉", "柴田勝家", "滝川一益"]),
    ("日本史", 2, "ペリーが浦賀に来航した年は？", "1853年",
     ["1808年", "1868年", "1905年"]),
    ("日本史", 2, "日本で最初の内閣総理大臣は誰？", "伊藤博文",
     ["大隈重信", "板垣退助", "山縣有朋"]),
    ("日本史", 3, "大化の改新が始まった年は？", "645年",
     ["594年", "701年", "710年"]),
    ("日本史", 3, "現存する日本最古の歴史書は？", "古事記",
     ["日本書紀", "万葉集", "風土記"]),
    ("国語", 1, "「雛祭り」は何月何日？", "3月3日",
     ["5月5日", "7月7日", "1月7日"]),
    ("国語", 1, "四字熟語「一石二鳥」の意味は？", "1つのことで2つの利益を得ること",
     ["石を投げて鳥を落とすこと", "欲張って失敗すること", "2羽の鳥を一度に捕まえること"]),
    ("国語", 2, "「相殺」の読み方は？", "そうさい",
     ["そうさつ", "あいさつ", "そうしょう"]),
    ("国語", 2, "「更迭」の読み方は？", "こうてつ",
     ["こうそう", "さらてつ", "こうたい"]),
    ("国語", 2, "ことわざ「猿も木から落ちる」の意味は？", "得意な人でも失敗することがある",
     ["猿は木登りが苦手である", "油断すると捕まってしまう", "誰でも最初は初心者である"]),
    ("国語", 3, "「捺印」の読み方は？", "なついん",
     ["ねついん", "なつじるし", "おしいん"]),
    ("国語", 3, "「訃報」の読み方は？", "ふほう",
     ["とほう", "けいほう", "ふうほう"]),
    ("国語", 3, "「漸く」の読み方は？", "ようやく",
     ["しばらく", "すなわち", "おもむろに"]),
    ("国語", 3, "「出納」の読み方は？", "すいとう",
     ["しゅつのう", "でんのう", "すいのう"]),
    ("アニメ・漫画", 1, "ドラえもんの好物は？", "どら焼き",
     ["あんパン", "カステラ", "たい焼き"]),
    ("アニメ・漫画", 1, "漫画『ONE PIECE』の作者は誰？", "尾田栄一郎",
     ["鳥山明", "岸本斉史", "久保帯人"]),
    ("アニメ・漫画", 1, "サトシが最初にもらったポケモンは？", "ピカチュウ",
     ["ヒトカゲ", "ゼニガメ", "フシギダネ"]),
    ("アニメ・漫画", 1, "『名探偵コナン』で工藤新一が小さくなった姿の名前は？", "江戸川コナン",
     ["服部平次", "怪盗キッド", "毛利小五郎"]),
    ("アニメ・漫画", 2, "『ドラゴンボール』の孫悟空の声を担当する声優は誰？", "野沢雅子",
     ["田中真弓", "山口勝平", "神谷明"]),
    ("アニメ・漫画", 2, "『サザエさん』の主人公一家の名字は？", "磯野",
     ["波野", "フグ田", "岩本"]),
    ("アニメ・漫画", 2, "『鉄腕アトム』の作者は誰？", "手塚治虫",
     ["藤子・F・不二雄", "石ノ森章太郎", "水木しげる"]),
    ("スポーツ", 1, "サッカーで1チームがピッチに出る人数は？", "11人",
     ["9人", "10人", "12人"]),
    ("スポーツ", 2, "オリンピックの五つの輪の色に含まれないのは？", "紫",
     ["青", "緑", "黒"]),
    ("スポーツ", 2, "野球で満塁ホームランのことを英語で何という？", "グランドスラム",
     ["フルベース", "ランニングホームラン", "ウォークオフ"]),
    ("スポーツ", 2, "マラソンの距離は約何km？", "42.195km",
     ["40km", "45km", "50km"]),
    ("スポーツ", 2, "テニスで0点のことを何という？", "ラブ",
     ["ゼロ", "エッグ", "ノーポイント"]),
    ("食べ物・生活", 1, "味噌は主に何から作られる？", "大豆",
     ["小麦", "米", "とうもろこし"]),
    ("食べ物・生活", 1, "たこ焼き発祥の都道府県は？", "大阪府",
     ["東京都", "愛知県", "福岡県"]),
    ("食べ物・生活", 1, "現在の千円札に描かれている人物は誰？", "北里柴三郎",
     ["野口英世", "夏目漱石", "樋口一葉"]),
    ("食べ物・生活", 2, "現在の一万円札に描かれている人物は誰？", "渋沢栄一",
     ["福澤諭吉", "聖徳太子", "伊藤博文"]),
    ("食べ物・生活", 2, "本わさびの辛味に使う部分はどこ？", "根茎",
     ["葉", "実", "花"]),
    ("食べ物・生活", 2, "納豆は大豆を何で発酵させたもの？", "納豆菌",
     ["麹菌", "酵母", "乳酸菌"]),
    ("科学・雑学", 1, "水の化学式は？", "H2O",
     ["CO2", "O2", "H2O2"]),
    ("科学・雑学", 1, "地球から一番近い恒星は？", "太陽",
     ["シリウス", "プロキシマ・ケンタウリ", "北極星"]),
    ("科学・雑学", 1, "日本の都道府県はいくつある？", "47",
     ["45", "46", "48"]),
    ("科学・雑学", 2, "日本で一番長い川は？", "信濃川",
     ["利根川", "石狩川", "木曽川"]),
    ("科学・雑学", 2, "日本で二番目に高い山は？", "北岳",
     ["槍ヶ岳", "奥穂高岳", "乗鞍岳"]),
    ("科学・雑学", 2, "人間の体で一番大きな臓器は？", "皮膚",
     ["肝臓", "心臓", "肺"]),
    ("科学・雑学", 2, "東京スカイツリーの高さは？", "634m",
     ["333m", "600m", "828m"]),
    ("科学・雑学", 3, "面積が日本で一番小さい都道府県は？", "香川県",
     ["大阪府", "東京都", "沖縄県"]),
    ("科学・雑学", 3, "富士山の標高は？", "3776m",
     ["3772m", "3800m", "3756m"]),
]


def _quiz_pool() -> list[dict]:
    """出題候補を全部作る（自作問題＋データからの自動生成）。"""
    pool: list[dict] = []
    for cat, diff, q, ans, wrongs in _QUIZ_BANK:
        pool.append({"category": cat, "diff": diff, "question": q,
                     "answer": ans, "wrongs": list(wrongs)})
    capitals = [c for _, c in _PREFECTURES]
    prefs = [p for p, _ in _PREFECTURES]
    for pref, cap in _PREFECTURES:
        pool.append({"category": "地理", "diff": 1,
                     "question": f"{pref}の庁所在地はどこ？",
                     "answer": cap,
                     "wrongs": random.sample(
                         [c for c in capitals if c != cap], 3)})
        pool.append({"category": "地理", "diff": 2,
                     "question": f"庁所在地が「{cap}」なのはどこ？",
                     "answer": pref,
                     "wrongs": random.sample(
                         [p for p in prefs if p != pref], 3)})
    names = [n for _, n in _ELEMENTS]
    syms = [s for s, _ in _ELEMENTS]
    for sym, name in _ELEMENTS:
        pool.append({"category": "科学", "diff": 2,
                     "question": f"元素記号「{sym}」が表す元素は？",
                     "answer": name,
                     "wrongs": random.sample(
                         [n for n in names if n != name], 3)})
        pool.append({"category": "科学", "diff": 3,
                     "question": f"元素「{name}」の元素記号は？",
                     "answer": sym,
                     "wrongs": random.sample(
                         [s for s in syms if s != sym], 3)})
    caps = [c for _, c, _ in _COUNTRIES]
    for country, cap, diff in _COUNTRIES:
        pool.append({"category": "地理", "diff": diff,
                     "question": f"{country}の首都はどこ？",
                     "answer": cap,
                     "wrongs": random.sample(
                         [c for c in caps if c != cap], 3)})
    return pool


class QuizView(discord.ui.View):
    """クイズ1問分の回答セレクト（その場限り・制限時間あり）。"""

    def __init__(self, state: dict):
        super().__init__(timeout=QUIZ_TIME_LIMIT)
        self.state = state
        select = discord.ui.Select(
            placeholder="答えを選んでください",
            options=[discord.SelectOption(value=str(i), label=label[:100])
                     for i, label in enumerate(state["options"])])
        select.callback = self._on_answer
        self.add_item(select)

    async def _on_answer(self, interaction: discord.Interaction):
        state = self.state
        if state.get("done"):
            await _note(interaction, "このクイズはもう終わっています")
            return
        state["done"] = True
        picked = int(interaction.data["values"][0])
        correct = picked == state["answer_idx"]
        for item in self.children:
            item.disabled = True
        result = discord.Embed(
            title="⭕ 正解！" if correct else "❌ 不正解",
            description=(f"問題: {state['question']}\n"
                         f"正解: **{state['options'][state['answer_idx']]}**\n"
                         f"回答者: {interaction.user.mention}"),
            color=0x2ECC71 if correct else 0xE74C3C)
        try:
            embed = state.get("embed")
            if embed is not None:
                embed.set_footer(text="回答済み")
                await interaction.response.edit_message(view=self, embed=embed)
            else:
                await interaction.response.edit_message(view=self)
        except Exception:
            pass
        await send_log(state["bot"], state["guild_id"], "quiz", result)
        self.stop()

    async def on_timeout(self):
        state = self.state
        if state.get("done"):
            return
        state["done"] = True
        for item in self.children:
            item.disabled = True
        msg = state.get("message")
        if msg is None:
            return
        cfg = feature_cfg(state["guild_id"], "quiz")
        if cfg["panel_channel"] == cfg["log_channel"] and cfg["panel_message"]:
            core.schedule_panel_repost(state["bot"], state["guild_id"], "quiz")
        embed = state.get("embed")
        try:
            if embed is not None:
                embed.description = (embed.description or "") + (
                    f"\n\n⏰ 時間切れ！正解は "
                    f"**{state['options'][state['answer_idx']]}** でした")
                embed.set_footer(text="⏰ 時間切れ")
                await msg.edit(embed=embed, view=self)
            else:
                await msg.edit(view=self)
        except Exception:
            pass


async def _quiz_countdown(state: dict) -> None:
    """制限時間の残りを、問題メッセージのフッターに表示し続ける。"""
    msg = state.get("message")
    embed = state.get("embed")
    if msg is None or embed is None:
        return
    while not state.get("done"):
        remaining = int(state["deadline"] - time.monotonic() + 0.999)
        if remaining <= 0:
            return
        try:
            embed.set_footer(text=f"⏰ 残り{remaining}秒")
            await msg.edit(embed=embed)
        except Exception:
            return
        await asyncio.sleep(min(QUIZ_TICK, remaining))


async def _quiz_handler(bot, interaction, value):
    await _defer(interaction)
    diff_map = {"easy": 1, "medium": 2, "hard": 3}
    pool = _quiz_pool()
    if value in diff_map:
        filtered = [q for q in pool if q["diff"] == diff_map[value]]
        if filtered:
            pool = filtered
    item = random.choice(pool)
    pairs = [(item["answer"], True)] + [(w, False) for w in item["wrongs"]]
    random.shuffle(pairs)
    options = [p[0] for p in pairs]
    state = {"bot": bot, "guild_id": interaction.guild_id,
             "question": item["question"], "options": options,
             "answer_idx": [p[1] for p in pairs].index(True),
             "done": False, "message": None, "embed": None,
             "deadline": time.monotonic() + QUIZ_TIME_LIMIT}
    diff_name = {"easy": "やさしい", "medium": "ふつう", "hard": "むずかしい",
                 "random": "ランダム"}.get(value, value)
    embed = discord.Embed(
        title=f"❓ クイズ（{diff_name}）",
        description=(f"**Q. {item['question']}**\n\n"
                     f"カテゴリ: {item['category']}\n"
                     "下のメニューから答えを選んでください"),
        color=0x2ECC71)
    embed.set_footer(text=f"⏰ 残り{QUIZ_TIME_LIMIT}秒")
    state["embed"] = embed
    view = QuizView(state)
    msg = await _emit(bot, interaction, "quiz", embed, view=view,
                      repost=False)
    if msg is not None:
        state["message"] = msg
        asyncio.create_task(_quiz_countdown(state))




# ---------------------------------------------------------------- Wikipediaガチャ
async def build_wiki_random_embed() -> discord.Embed:
    j = await fetch_json(
        "https://ja.wikipedia.org/api/rest_v1/page/random/summary",
        headers={"User-Agent": "InfoBot/1.0 (Discord bot)"})
    title = j.get("title") or "（タイトル不明）"
    desc = j.get("description") or ""
    extract = j.get("extract") or ""
    embed = discord.Embed(title=f"🎲 {title}", color=0xFFFFFF)
    if desc:
        embed.add_field(name="概要", value=desc, inline=False)
    if extract:
        embed.description = extract[:350] + \
            ("…" if len(extract) > 350 else "")
    thumb = (j.get("thumbnail") or {}).get("source")
    if thumb:
        embed.set_thumbnail(url=thumb)
    url = ((j.get("content_urls") or {}).get("desktop") or {}).get("page")
    if url:
        embed.add_field(name="記事を読む", value=url, inline=False)
    embed.set_footer(text="出典: Wikipedia（日本語版）")
    return embed


async def _wiki_handler(bot, interaction, value):
    await _defer(interaction)
    try:
        embed = await build_wiki_random_embed()
    except Exception:
        await _note(interaction, "記事の取得に失敗しました")
        return
    await _emit(bot, interaction, "wiki", embed)


# ---------------------------------------------------------------- 計算
class MathModal(discord.ui.Modal, title="計算する"):
    expr = discord.ui.TextInput(
        label="式", placeholder="例: 1+2*3 / sqrt(16) / 5 km to mile / 2^10",
        max_length=200)

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        await _defer(interaction)
        expr = str(self.expr.value).strip()
        try:
            j = await fetch_json("https://api.mathjs.org/v4/",
                                 params={"expr": expr})
            result = j.get("result")
            if result is None:
                raise ValueError("no result")
        except Exception:
            await _note(interaction, f"計算できませんでした: {expr}")
            return
        embed = discord.Embed(title="🧮 計算結果", color=0x00BCD4)
        embed.add_field(name="式", value=f"`{expr}`", inline=False)
        embed.add_field(name="結果", value=f"**{result}**", inline=False)
        embed.set_footer(text="出典: math.js")
        await send_log(self.bot, interaction.guild_id, "math", embed)
        await _note(interaction, "📩 ログチャンネルに送りました")


async def _math_handler(bot, interaction, value):
    await interaction.response.send_modal(MathModal(bot))


# ---------------------------------------------------------------- 運勢
_SIGNS = ["牡羊座", "牡牛座", "双子座", "蟹座", "獅子座", "乙女座", "天秤座",
          "蠍座", "射手座", "山羊座", "水瓶座", "魚座"]
_LUCKY = ["青いハンカチ", "新しい靴下", "温かいお茶", "鍵", "読みかけの本",
          "傘", "イヤホン", "メモ帳", "コイン", "花", "腕時計", "マスク"]


async def build_horoscope_embed() -> discord.Embed:
    now = now_jst()
    key = f"{now.year}/{now.month:02d}/{now.day:02d}"
    items = None
    try:
        j = await fetch_json(
            f"https://api.jugemkey.jp/api/horoscope/free/{key}")
        items = (j.get("horoscope") or {}).get(key)
    except Exception:
        items = None
    embed = discord.Embed(title=f"🔮 今日の運勢（{now.month}月{now.day}日）",
                          color=0xF39C12)
    if items:
        items = sorted(items, key=lambda x: x.get("rank", 99))
        embed.description = "\n".join(
            f"{it.get('rank')}位　{it.get('sign')}" for it in items)
        top = items[0]
        embed.add_field(
            name=f"🏆 1位 {top.get('sign')}",
            value=((top.get("content") or "")[:280]
                   + f"\nラッキーアイテム: {top.get('item', '')}"),
            inline=False)
        embed.set_footer(text="出典: jugemkey 占いAPI")
    else:
        rng = random.Random(now.strftime("%Y%m%d"))
        signs = _SIGNS[:]
        rng.shuffle(signs)
        embed.description = "\n".join(
            f"{i}位　{s}" for i, s in enumerate(signs, 1))
        embed.add_field(name=f"🏆 1位 {signs[0]}",
                        value=f"ラッキーアイテム: {rng.choice(_LUCKY)}",
                        inline=False)
        embed.set_footer(text="占いAPIに接続できなかったため簡易版で表示中")
    return embed


async def _horoscope_handler(bot, interaction, value):
    if value == "auto":
        await _toggle_auto(bot, interaction, "horoscope")
        return
    await _defer(interaction)
    embed = await build_horoscope_embed()
    await _emit(bot, interaction, "horoscope", embed)


# ---------------------------------------------------------------- 機能定義
def _area_desc(guild_id: int, cfg: dict):
    return "地域", guild_config(guild_id)["area"]["place"]


def _quake_desc(guild_id: int, cfg: dict):
    scale = int((cfg.get("settings") or {}).get("min_scale", 30))
    return "通知する震度", f"震度{SCALE_TEXT.get(scale, scale)}以上"


FEATURES.update({
    "weather": {
        "name": "天気", "emoji": "🌤️", "color": 0x3498DB,
        "explain": ("登録した地域の天気を表示します。\n"
                    "・**今日の天気**: 現在の天気・気温・降水確率\n"
                    "・**週間天気**: 7日分の予報\n"
                    "・**全国の天気**: 47都道府県の今日の天気\n"
                    "・**地域を変更**: 管理者のみ（都市名で検索）\n"
                    "結果はログチャンネルに送信されます。"),
        "placeholder": "天気メニュー",
        "options": [("today", "今日の天気", "🌤️"),
                    ("week", "週間天気", "📅"),
                    ("region", "地域を変更（管理者）", "🗺️")],
        "handler": _weather_handler, "view_class": FeaturePanelView,
        "settings_desc": _area_desc,
    },
    "quake": {
        "name": "地震速報", "emoji": "🚨", "color": 0xE74C3C,
        "explain": ("地震が起きると自動で速報をログチャンネルに送ります"
                    "（通知する震度は設置時に選べます）。\n"
                    "下のメニューから最近の地震も確認できます。"),
        "placeholder": "地震メニュー",
        "options": [("recent", "最近の地震", "🚨")],
        "handler": _quake_handler, "view_class": FeaturePanelView,
        "settings_desc": _quake_desc,
    },
    "warning": {
        "name": "警報・津波", "emoji": "⚠️", "color": 0xE67E22,
        "explain": ("全国の警報・注意報（全47都道府県）を地方ごとの"
                    "ボードで表示します。ボードは1時間ごとに自動で"
                    "置き直されます。\n新しい警報の発表と津波情報も"
                    "自動でお知らせします（解除の通知はありません）。"),
        "placeholder": "警報メニュー",
        "options": [("current", "現在の警報・注意報", "⚠️"),
                    ("tsunami", "津波情報", "🌊")],
        "handler": _warning_handler, "view_class": FeaturePanelView,
        "settings_desc": _warning_desc,
    },
    "news": {
        "name": "ニュース", "emoji": "📰", "color": 0x95A5A6,
        "explain": ("NHKとYahoo!ニュースの新着記事を検知して、"
                    "1件ずつ自動でお知らせします。\n下のメニューからは"
                    "カテゴリ別の見出し一覧も見られます（総合はNHKと"
                    "Yahooの合流）。"),
        "placeholder": "ニュースのカテゴリ",
        "options": [(c, c, "📰") for c in NHK_CATS],
        "handler": _news_handler, "view_class": FeaturePanelView,
    },
    "onthisday": {
        "name": "今日は何の日", "emoji": "📅", "color": 0x9B59B6,
        "explain": "今日の記念日・出来事・誕生日をWikipediaから表示します。",
        "placeholder": "メニュー",
        "options": [("show", "今日は何の日", "📅")],
        "handler": _onthisday_handler, "view_class": FeaturePanelView,
    },
    "anime": {
        "name": "アニメ", "emoji": "📺", "color": 0xFF6B9D,
        "explain": ("今日放送のアニメと、今期アニメの人気順一覧を"
                    "表示します。"),
        "placeholder": "アニメメニュー",
        "options": [("today", "今日放送のアニメ", "📺"),
                    ("season", "今期アニメ一覧", "🌸")],
        "handler": _anime_handler, "view_class": FeaturePanelView,
    },
    "pet": {
        "name": "猫・犬", "emoji": "🐱", "color": 0xF1C40F,
        "explain": "ランダムな猫・犬の画像を表示します。",
        "placeholder": "どっちを表示する？",
        "options": [("cat", "猫の画像", "🐱"), ("dog", "犬の画像", "🐶")],
        "handler": _pet_handler, "view_class": FeaturePanelView,
    },
    "quiz": {
        "name": "クイズ", "emoji": "❓", "color": 0x2ECC71,
        "explain": ("日本人向けの4択クイズを出題します"
                    "（地理・歴史・国語・アニメ・スポーツなど）。\n"
                    "制限時間は120秒で、残り時間は問題の下に表示されます。"
                    "クイズはログチャンネルに出題され、そこのメニューから"
                    "誰でも回答できます。結果もログに残ります。"),
        "placeholder": "難易度を選んで出題",
        "options": [("random", "クイズ（ランダム）", "❓"),
                    ("easy", "クイズ（やさしい）", "🟢"),
                    ("medium", "クイズ（ふつう）", "🟡"),
                    ("hard", "クイズ（むずかしい）", "🔴")],
        "handler": _quiz_handler, "view_class": FeaturePanelView,
    },
    "wiki": {
        "name": "Wikipediaガチャ", "emoji": "🎲", "color": 0xFFFFFF,
        "explain": "Wikipedia（日本語版）のランダムな記事を1件表示します。",
        "placeholder": "メニュー",
        "options": [("show", "ランダム記事を引く", "🎲")],
        "handler": _wiki_handler, "view_class": FeaturePanelView,
    },
    "math": {
        "name": "計算", "emoji": "🧮", "color": 0x00BCD4,
        "explain": ("数式の計算と単位換算ができます。\n"
                    "例: `1+2*3` / `sqrt(16)` / `5 km to mile` / `2^10`"),
        "placeholder": "メニュー",
        "options": [("calc", "計算する", "🧮")],
        "handler": _math_handler, "view_class": FeaturePanelView,
    },
    "horoscope": {
        "name": "運勢", "emoji": "🔮", "color": 0xF39C12,
        "explain": "今日の12星座占いランキングを表示します。",
        "placeholder": "メニュー",
        "options": [("show", "今日の運勢", "🔮")],
        "handler": _horoscope_handler, "view_class": FeaturePanelView,
    },
})



# ---------------------------------------------------------------- 自動送信
AUTO_SCHEDULES = {
    "weather": ["07:00"],
    "onthisday": ["07:00"],
    "horoscope": ["07:00"],
    "anime": ["07:00"],
}
_AUTO_NOTES = {
    "weather": "毎朝7:00に今日の天気",
    "onthisday": "毎朝7:00",
    "horoscope": "毎朝7:00",
    "anime": "毎朝7:00に今日放送のアニメ",
}


async def _auto_weather(gid: int):
    area = guild_config(gid)["area"]
    j = await _weather_fetch(area)
    return _weather_today_embed(area, j)


AUTO_BUILDERS = {
    "weather": _auto_weather,
    "onthisday": lambda gid: build_onthisday_embed(),
    "horoscope": lambda gid: build_horoscope_embed(),
    "anime": lambda gid: build_anime_today_embed(),
}


def _auto_desc(key: str):
    def desc(guild_id: int, cfg: dict):
        on = (cfg.get("settings") or {}).get("auto", True)
        return ("自動送信",
                f"{'ON' if on else 'OFF'}（{'・'.join(AUTO_SCHEDULES[key])}）")
    return desc


def _weather_desc(guild_id: int, cfg: dict):
    return [("地域", guild_config(guild_id)["area"]["place"]),
            _auto_desc("weather")(guild_id, cfg)]


async def _toggle_auto(bot, interaction, key: str) -> None:
    cfg = feature_cfg(interaction.guild_id, key)
    settings = cfg["settings"]
    new = not settings.get("auto", True)
    settings["auto"] = new
    save_data()
    try:
        await core.post_panel(bot, interaction.guild_id, key)
    except Exception:
        pass
    await _note(interaction,
                f"🔁 自動送信を {'ON' if new else 'OFF'} にしました")


for _key, _note_text in _AUTO_NOTES.items():
    FEATURES[_key]["explain"] += \
        f"\n🔁 自動送信: {_note_text}（パネルでON/OFF切替）"
    FEATURES[_key]["options"].append(("auto", "自動送信 ON/OFF", "🔁"))
    FEATURES[_key]["settings_desc"] = _auto_desc(_key)
FEATURES["weather"]["settings_desc"] = _weather_desc
FEATURES["weather"]["options"].append(("nation", "全国の天気", "🗾"))
FEATURES["warning"]["options"].append(("warn_auto", "自動通知 ON/OFF", "🔁"))
FEATURES["news"]["options"].append(("auto", "自動送信 ON/OFF", "🔁"))


def _news_desc(guild_id: int, cfg: dict):
    on = (cfg.get("settings") or {}).get("auto", True)
    return ("自動送信",
            "ON（新着を検知して個別送信）" if on else "OFF")


FEATURES["news"]["settings_desc"] = _news_desc


async def auto_scheduler(bot) -> None:
    """毎分チェックし、設定時刻になったら自動送信する（重複送信防止つき）。"""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            now = now_jst()
            hhmm = now.strftime("%H:%M")
            today = now.strftime("%Y-%m-%d")
            for gid_s, gcfg in list(data()["guilds"].items()):
                gid = int(gid_s)
                for key, times in AUTO_SCHEDULES.items():
                    if hhmm not in times:
                        continue
                    fcfg = gcfg.get("features", {}).get(key)
                    if not fcfg or not fcfg.get("log_channel"):
                        continue
                    settings = fcfg.setdefault("settings", {})
                    if not settings.get("auto", True):
                        continue
                    slot = f"{today} {hhmm}"
                    if settings.get("auto_last") == slot:
                        continue
                    settings["auto_last"] = slot
                    save_data()
                    try:
                        embed = await AUTO_BUILDERS[key](gid)
                    except Exception as e:
                        print(f"⚠️ 自動送信の取得に失敗 ({key}): {e}")
                        continue
                    if embed is not None:
                        await send_log(bot, gid, key, embed)
        except Exception as e:
            print(f"⚠️ 自動送信でエラー: {e}")
        await asyncio.sleep(30)

# ---------------------------------------------------------------- 設置コマンド
async def _finish_setup(interaction: discord.Interaction, key: str,
                        log_channel) -> None:
    gid = interaction.guild_id
    cfg = feature_cfg(gid, key)
    old_ch, old_msg = cfg["panel_channel"], cfg["panel_message"]
    cfg["panel_channel"] = interaction.channel_id
    cfg["log_channel"] = log_channel.id if log_channel else interaction.channel_id
    save_data()
    if old_msg and old_ch and old_ch != interaction.channel_id:
        old_channel = interaction.client.get_channel(old_ch)
        if old_channel is not None:
            try:
                old = await old_channel.fetch_message(old_msg)
                await old.delete()
            except Exception:
                pass
    await core.post_panel(interaction.client, gid, key)


def _register_commands(bot) -> None:
    tree = bot.tree

    @tree.command(name="天気設置", description="天気パネルを設置します（管理者）")
    @app_commands.describe(ログチャンネル="ログの送信先（省略時はこのチャンネル）",
                           地域="天気の地域（省略時は現在の設定）")
    async def weather_setup(interaction: discord.Interaction,
                            ログチャンネル: discord.TextChannel = None,
                            地域: str = None):
        if not _is_admin(interaction):
            await _note(interaction, "設置は管理者のみ可能です")
            return
        await _defer(interaction)
        if 地域:
            area = await geocode(地域)
            if area is None:
                await _note(interaction, "その地名が見つかりませんでした")
                return
            guild_config(interaction.guild_id)["area"] = area
            save_data()
        await _finish_setup(interaction, "weather", ログチャンネル)
        place = guild_config(interaction.guild_id)["area"]["place"]
        await _note(interaction, f"✅ 天気パネルを設置しました（地域: {place}）")

    @tree.command(name="地震設置", description="地震速報パネルを設置します（管理者）")
    @app_commands.describe(ログチャンネル="ログの送信先（省略時はこのチャンネル）",
                           最小震度="通知する最小震度")
    @app_commands.choices(最小震度=[
        app_commands.Choice(name="震度1以上", value=10),
        app_commands.Choice(name="震度2以上", value=20),
        app_commands.Choice(name="震度3以上", value=30),
        app_commands.Choice(name="震度4以上", value=40),
        app_commands.Choice(name="震度5弱以上", value=45),
        app_commands.Choice(name="震度5強以上", value=50)])
    async def quake_setup(interaction: discord.Interaction,
                          ログチャンネル: discord.TextChannel = None,
                          最小震度: int = 30):
        if not _is_admin(interaction):
            await _note(interaction, "設置は管理者のみ可能です")
            return
        await _defer(interaction)
        feature_cfg(interaction.guild_id, "quake")["settings"]["min_scale"] \
            = 最小震度
        save_data()
        await _finish_setup(interaction, "quake", ログチャンネル)
        await _note(interaction, "✅ 地震速報パネルを設置しました")

    def _simple(name: str, key: str, label: str):
        @tree.command(name=name, description=f"{label}パネルを設置します（管理者）")
        @app_commands.describe(ログチャンネル="ログの送信先（省略時はこのチャンネル）")
        async def _setup(interaction: discord.Interaction,
                         ログチャンネル: discord.TextChannel = None):
            if not _is_admin(interaction):
                await _note(interaction, "設置は管理者のみ可能です")
                return
            await _defer(interaction)
            await _finish_setup(interaction, key, ログチャンネル)
            await _note(interaction, f"✅ {label}パネルを設置しました")
        return _setup

    _simple("警報設置", "warning", "警報・津波")
    _simple("ニュース設置", "news", "ニュース")
    _simple("今日は何の日設置", "onthisday", "今日は何の日")
    _simple("アニメ設置", "anime", "アニメ")
    _simple("猫犬設置", "pet", "猫・犬")
    _simple("クイズ設置", "quiz", "クイズ")
    _simple("記事ガチャ設置", "wiki", "Wikipediaガチャ")
    _simple("計算設置", "math", "計算")
    _simple("運勢設置", "horoscope", "運勢")


def register(bot) -> None:
    """常設ビューの登録・設置コマンドの登録・監視ループの開始。"""
    for key, meta in FEATURES.items():
        bot.add_view(meta["view_class"](bot, key))
    _register_commands(bot)
    asyncio.create_task(quake_monitor(bot))
    asyncio.create_task(warning_monitor(bot))
    asyncio.create_task(news_monitor(bot))
    asyncio.create_task(warning_board_loop(bot))
    asyncio.create_task(auto_scheduler(bot))
