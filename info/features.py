# -*- coding: utf-8 -*-
"""情報BOTの11機能（外部API連携）と設置コマンド。

全機能共通の形:
- /〇〇設置 で「説明パネル（常設）」を設置し、ログ送信先も設定する
- パネルのセレクトメニューから使う。結果はログチャンネルへ embed で送る
- ログがパネルと同じチャンネルに流れると、1〜3分後に説明パネルが
  最下部へ自動で再設置される（埋もれ防止・core.schedule_panel_repost）
"""
from __future__ import annotations

import asyncio
import html
import random
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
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
                view: discord.ui.View | None = None):
    """パネル操作の結果をログチャンネルへ送り、操作者へ完了を伝える。"""
    msg = await send_log(bot, interaction.guild_id, key, embed, view=view)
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


async def _weather_handler(bot, interaction, value):
    gid = interaction.guild_id
    area = guild_config(gid)["area"]
    if value == "region":
        if not _is_admin(interaction):
            await _note(interaction, "地域の変更は管理者のみ可能です")
            return
        await interaction.response.send_modal(RegionModal(bot))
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
WARN_NAMES = {"02": "乾燥注意報", "03": "大雨警報", "04": "洪水警報",
              "05": "暴風雪警報", "06": "大雪警報", "07": "波浪警報",
              "08": "暴風警報", "09": "高潮警報", "10": "雷注意報",
              "12": "強風注意報", "13": "風雪注意報", "14": "濃霧注意報",
              "15": "霜注意報", "16": "低温注意報", "17": "雪崩注意報",
              "18": "融雪注意報", "19": "着氷注意報", "20": "着雪注意報",
              "33": "大雨特別警報", "35": "暴風特別警報", "36": "波浪特別警報",
              "37": "高潮特別警報", "38": "大雪特別警報",
              "39": "暴風雪特別警報"}


async def jma_warnings(office: str) -> tuple[list, str]:
    j = await fetch_json(
        f"https://www.jma.go.jp/bosai/warning/data/warning/{office}.json")
    active = []
    for at in j.get("areaTypes", []):
        for area in at.get("areas", []):
            names = []
            for w in area.get("warnings", []):
                if w.get("status") == "解除":
                    continue
                name = w.get("name") or WARN_NAMES.get(
                    str(w.get("code")), f"警報・注意報（{w.get('code')}）")
                if name not in names:
                    names.append(name)
            if names:
                active.append(f"{area.get('name')}: {'、'.join(names)}")
    return active, j.get("reportDatetime", "")


async def _warning_handler(bot, interaction, value):
    gid = interaction.guild_id
    area = guild_config(gid)["area"]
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
    try:
        active, _ = await jma_warnings(area["office"])
    except Exception:
        await _note(interaction, "警報情報の取得に失敗しました")
        return
    if active:
        embed = discord.Embed(
            title=f"⚠️ {area['place']}の警報・注意報",
            description="\n".join(active[:20]), color=0xE67E22)
    else:
        embed = discord.Embed(
            title=f"✅ {area['place']}の警報・注意報",
            description="現在、発表中の警報・注意報はありません",
            color=0x2ECC71)
    await _emit(bot, interaction, "warning", embed)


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


async def warning_monitor(bot) -> None:
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            for gid_s, gcfg in list(data()["guilds"].items()):
                fcfg = gcfg.get("features", {}).get("warning")
                if not fcfg or not fcfg.get("log_channel"):
                    continue
                gid = int(gid_s)
                office = guild_config(gid)["area"]["office"]
                try:
                    active, _ = await jma_warnings(office)
                except Exception:
                    continue
                settings = feature_cfg(gid, "warning")["settings"]
                stored = settings.get("warn_active")
                if stored is None:
                    settings["warn_active"] = active
                    save_data()
                    continue
                added = [a for a in active if a not in stored]
                removed = [a for a in stored if a not in active]
                if added:
                    await send_log(bot, gid, "warning", discord.Embed(
                        title="⚠️ 警報・注意報が発表されました",
                        description="\n".join(added[:20]), color=0xE74C3C))
                if removed:
                    await send_log(bot, gid, "warning", discord.Embed(
                        title="✅ 警報・注意報が解除されました",
                        description="\n".join(removed[:20]), color=0x2ECC71))
                if added or removed:
                    settings["warn_active"] = active
                    save_data()
        except Exception as e:
            print(f"⚠️ 警報監視でエラー: {e}")
        await asyncio.sleep(300)


# ---------------------------------------------------------------- ニュース
NHK_CATS = {"総合": "0", "社会": "1", "科学・文化": "2", "経済": "4",
            "国際": "5", "スポーツ": "6"}


async def _news_handler(bot, interaction, value):
    await _defer(interaction)
    cat_name = value
    try:
        xml = await fetch_text(
            f"https://www.nhk.or.jp/rss/news/cat{NHK_CATS[cat_name]}.xml")
        root = ET.fromstring(xml)
    except Exception:
        await _note(interaction, "ニュースの取得に失敗しました")
        return
    lines = []
    for item in root.iter("item"):
        title = item.findtext("title")
        link = item.findtext("link")
        if title and link:
            lines.append(f"・[{title}]({link})")
        if len(lines) >= 8:
            break
    embed = discord.Embed(title=f"📰 ニュース（{cat_name}）",
                          description="\n".join(lines) or "記事がありません",
                          color=0x95A5A6)
    embed.set_footer(text="出典: NHKニュース")
    await _emit(bot, interaction, "news", embed)


# ---------------------------------------------------------------- 今日は何の日
async def _onthisday_handler(bot, interaction, value):
    await _defer(interaction)
    now = now_jst()
    url = (f"https://api.wikimedia.org/feed/v1/wikipedia/ja/onthisday/all/"
           f"{now.month:02d}/{now.day:02d}")
    try:
        j = await fetch_json(url)
    except Exception:
        await _note(interaction, "情報の取得に失敗しました")
        return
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


async def _anime_handler(bot, interaction, value):
    await _defer(interaction)
    try:
        if value == "today":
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
                mid = (s["media"]["title"].get("native")
                       or s["media"]["title"].get("romaji") or "?")
                key = (mid, s["episode"])
                if key in seen:
                    continue
                seen.add(key)
                t = datetime.fromtimestamp(s["airingAt"], tz=core.JST)
                lines.append(f"{t:%H:%M}　第{s['episode']}話　{mid}")
            embed = discord.Embed(
                title="📺 今日放送のアニメ",
                description="\n".join(lines[:25]) or "今日の放送はありません",
                color=0xFF6B9D)
        else:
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
            embed = discord.Embed(
                title=f"📺 今期アニメ（{year} {season}） 人気順",
                description="\n".join(lines), color=0xFF6B9D)
    except Exception:
        await _note(interaction, "アニメ情報の取得に失敗しました")
        return
    embed.set_footer(text="出典: AniList")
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
class QuizView(discord.ui.View):
    """クイズ1問分の回答セレクト（その場限り・120秒）。"""

    def __init__(self, state: dict):
        super().__init__(timeout=120)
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
            await interaction.response.edit_message(view=self)
        except Exception:
            pass
        await send_log(state["bot"], state["guild_id"], "quiz", result)
        self.stop()

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        msg = self.state.get("message")
        if msg is not None:
            try:
                await msg.edit(view=self)
            except Exception:
                pass


async def _quiz_handler(bot, interaction, value):
    await _defer(interaction)
    params = {"amount": 1, "type": "multiple"}
    if value in ("easy", "medium", "hard"):
        params["difficulty"] = value
    try:
        j = await fetch_json("https://opentdb.com/api.php", params=params)
        r = j["results"][0]
    except Exception:
        await _note(interaction, "クイズの取得に失敗しました")
        return
    question = html.unescape(r["question"])
    options = [html.unescape(r["correct_answer"])] + \
        [html.unescape(a) for a in r["incorrect_answers"]]
    random.shuffle(options)
    state = {"bot": bot, "guild_id": interaction.guild_id,
             "question": question, "options": options,
             "answer_idx": options.index(html.unescape(r["correct_answer"])),
             "done": False, "message": None}
    diff_name = {"easy": "やさしい", "medium": "ふつう", "hard": "むずかしい",
                 "random": "ランダム"}.get(value, value)
    embed = discord.Embed(
        title=f"❓ クイズ（{diff_name}）",
        description=(f"**Q. {question}**\n\n"
                     f"カテゴリ: {html.unescape(r['category'])}\n"
                     "下のメニューから答えを選んでください（120秒）"),
        color=0x2ECC71)
    embed.set_footer(text="出典: Open Trivia DB（問題は英語です）")
    view = QuizView(state)
    msg = await _emit(bot, interaction, "quiz", embed, view=view)
    if msg is not None:
        state["message"] = msg


# ---------------------------------------------------------------- 宇宙画像
async def _apod_handler(bot, interaction, value):
    await _defer(interaction)
    try:
        j = await fetch_json("https://api.nasa.gov/planetary/apod",
                             params={"api_key": "DEMO_KEY"})
    except Exception:
        await _note(interaction, "宇宙画像の取得に失敗しました")
        return
    explanation = j.get("explanation") or ""
    embed = discord.Embed(title="🚀 NASA 今日の宇宙画像", color=0x34495E)
    embed.add_field(name="タイトル", value=j.get("title", ""), inline=False)
    if explanation:
        embed.description = explanation[:350] + \
            ("…" if len(explanation) > 350 else "")
    img = j.get("url") if j.get("media_type") == "image" \
        else j.get("thumbnail_url")
    if img:
        embed.set_image(url=img)
    if j.get("media_type") == "video" and j.get("url"):
        embed.add_field(name="動画リンク", value=j["url"], inline=False)
    embed.set_footer(text=f"出典: NASA APOD（{j.get('date', '')}）"
                          "※説明文は英語です")
    await _emit(bot, interaction, "apod", embed)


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


async def _horoscope_handler(bot, interaction, value):
    await _defer(interaction)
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
        "explain": ("津波情報と、地域の警報・注意報の発表/解除を自動で"
                    "お知らせします。\n下のメニューから現在の状況も"
                    "確認できます（地域は天気と共通です）。"),
        "placeholder": "警報メニュー",
        "options": [("current", "現在の警報・注意報", "⚠️"),
                    ("tsunami", "津波情報", "🌊")],
        "handler": _warning_handler, "view_class": FeaturePanelView,
        "settings_desc": _area_desc,
    },
    "news": {
        "name": "ニュース", "emoji": "📰", "color": 0x95A5A6,
        "explain": "NHKニュースの見出しをカテゴリ別に表示します。",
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
        "explain": ("4択クイズを出題します（問題は英語です）。\n"
                    "クイズはログチャンネルに出題され、そこのメニューから"
                    "誰でも回答できます。結果もログに残ります。"),
        "placeholder": "難易度を選んで出題",
        "options": [("random", "クイズ（ランダム）", "❓"),
                    ("easy", "クイズ（やさしい）", "🟢"),
                    ("medium", "クイズ（ふつう）", "🟡"),
                    ("hard", "クイズ（むずかしい）", "🔴")],
        "handler": _quiz_handler, "view_class": FeaturePanelView,
    },
    "apod": {
        "name": "宇宙画像", "emoji": "🚀", "color": 0x34495E,
        "explain": "NASAが毎日公開する「今日の宇宙画像」を表示します"
                   "（説明文は英語です）。",
        "placeholder": "メニュー",
        "options": [("show", "今日の宇宙画像", "🚀")],
        "handler": _apod_handler, "view_class": FeaturePanelView,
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
    _simple("宇宙画像設置", "apod", "宇宙画像")
    _simple("計算設置", "math", "計算")
    _simple("運勢設置", "horoscope", "運勢")


def register(bot) -> None:
    """常設ビューの登録・設置コマンドの登録・監視ループの開始。"""
    for key, meta in FEATURES.items():
        bot.add_view(meta["view_class"](bot, key))
    _register_commands(bot)
    asyncio.create_task(quake_monitor(bot))
    asyncio.create_task(warning_monitor(bot))
