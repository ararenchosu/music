# -*- coding: utf-8 -*-
"""
panel.py — 時計パネルと各種セレクトView、スラッシュコマンド

設計ルール（他のBOTと共通）:
- UIは全てセレクトメニュー式。常設パネルはセレクト1つだけ。
- 常設パネルは timeout=None + 固定custom_id、setup_hook で add_view 登録。
- コールバックでは先に defer、期限切れの discord.NotFound は静かに無視する。
"""

import discord
from discord import app_commands
from discord.ext import commands

import core

_panel_sig: dict = {}


async def _safe_defer(interaction: discord.Interaction):
    if not interaction.response.is_done():
        try:
            await interaction.response.defer(ephemeral=True)
        except discord.NotFound:
            pass


def _remain_text(dt, now) -> str:
    mins = int((dt - now).total_seconds() // 60)
    if mins >= 60:
        return f"あと{mins // 60}時間{mins % 60}分"
    return f"あと{max(mins, 0)}分"


# ---------------------------------------------------------------- 時計パネル
def clock_embed(guild_id: int) -> discord.Embed:
    now = core.now_jst()
    embed = discord.Embed(title=f"⏰ {now:%H:%M}", color=0xE67E22)
    embed.description = (f"**{now.year}年{now.month}月{now.day}日"
                         f"（{core.WEEKDAY_JA[now.weekday()]}）**")
    nxt, dt = core.next_alarm_for_guild(guild_id, now)
    if nxt is not None:
        embed.add_field(
            name="次のアラーム",
            value=(f"{nxt.get('time')}「{nxt.get('name') or 'アラーム'}」"
                   f"（{core.REPEAT_LABELS.get(nxt.get('repeat'), '')}）"
                   f"まで {_remain_text(dt, now)}"),
            inline=False)
    else:
        embed.add_field(name="次のアラーム", value="登録されていません",
                        inline=False)
    alarms = [a for a in core.guild_alarms(guild_id) if a.get("enabled", True)]
    if alarms:
        alarms = sorted(alarms, key=lambda x: str(x.get("time", "")))
        lines = [f"・{a.get('time')} {a.get('name') or 'アラーム'}"
                 f"（{core.REPEAT_LABELS.get(a.get('repeat'), '')}）"
                 for a in alarms[:5]]
        if len(alarms) > 5:
            lines.append(f"・他{len(alarms) - 5}件")
        embed.add_field(name=f"登録中のアラーム（{len(alarms)}件）",
                        value="\n".join(lines), inline=False)
    if core.is_ringing(guild_id):
        embed.add_field(name="状態",
                        value="🔔 アラーム鳴動中（メニューの「止める」で停止）",
                        inline=False)
    embed.set_footer(text="メニューからアラームの追加・削除・設定ができます")
    return embed


def _clock_signature(guild_id: int) -> str:
    now = core.now_jst()
    nxt, dt = core.next_alarm_for_guild(guild_id, now)
    alarms = core.guild_alarms(guild_id)
    return (f"{now:%H:%M}|{nxt.get('id') if nxt else 0}|"
            f"{len(alarms)}|{core.is_ringing(guild_id)}")


async def update_clock_panel(bot: commands.Bot, guild_id: int,
                             force: bool = False):
    cfg = core.guild_config(guild_id)
    channel_id = int(cfg.get("panel_channel") or 0)
    message_id = int(cfg.get("panel_message") or 0)
    if not channel_id or not message_id:
        return
    sig = _clock_signature(guild_id)
    if not force and _panel_sig.get(guild_id) == sig:
        return
    _panel_sig[guild_id] = sig
    try:
        channel = bot.get_channel(channel_id)
        if channel is None:
            channel = await bot.fetch_channel(channel_id)
        message = await channel.fetch_message(message_id)
        await message.edit(embed=clock_embed(guild_id),
                           view=ClockPanelView(bot))
    except discord.NotFound:
        core.set_guild_config(guild_id, panel_channel=0, panel_message=0)
    except Exception:
        pass


async def redraw_all_panels(bot: commands.Bot):
    for gid in core.all_guild_ids():
        await update_clock_panel(bot, gid, force=True)


class ClockPanelView(discord.ui.View):
    """時計パネル用（メインメニュー）。timeout=None + 固定custom_id。"""

    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot
        sel = discord.ui.Select(
            custom_id="alarm_clock:menu",
            placeholder="⏰ アラームの操作を選んでください",
            min_values=1, max_values=1,
            options=[
                discord.SelectOption(label="アラームを追加", value="add",
                                     emoji="📝"),
                discord.SelectOption(label="アラーム一覧・削除・切替",
                                     value="list", emoji="📋"),
                discord.SelectOption(label="鳴っているアラームを止める",
                                     value="stop", emoji="🔕"),
                discord.SelectOption(label="設定（デフォルト音・音量・常駐）",
                                     value="settings", emoji="⚙️"),
            ])
        sel.callback = self._on_action
        self.add_item(sel)

    async def _on_action(self, interaction: discord.Interaction):
        action = (interaction.data or {}).get("values", [""])[0]
        gid = interaction.guild_id
        if action == "add":
            try:
                await interaction.response.send_modal(AlarmAddModal(self.bot))
            except discord.NotFound:
                pass
            return
        await _safe_defer(interaction)
        try:
            if action == "list":
                if not core.guild_alarms(gid):
                    await interaction.followup.send(
                        "アラームは登録されていません", ephemeral=True)
                else:
                    await interaction.followup.send(
                        "アラームを選ぶと、ON/OFF切替と削除ができます",
                        view=AlarmListView(self.bot, gid), ephemeral=True)
            elif action == "stop":
                stopped = await core.stop_alarm(self.bot, gid)
                await interaction.followup.send(
                    "🔕 アラームを止めました" if stopped
                    else "鳴っているアラームはありません", ephemeral=True)
                await update_clock_panel(self.bot, gid, force=True)
            elif action == "settings":
                await interaction.followup.send(
                    _settings_text(gid),
                    view=SettingsView(self.bot, gid), ephemeral=True)
        except discord.NotFound:
            pass


# ---------------------------------------------------------------- アラーム追加
class AlarmAddModal(discord.ui.Modal, title="アラームを追加"):
    time_input = discord.ui.TextInput(
        label="時刻（例: 7:00）", placeholder="07:00", max_length=8)
    name_input = discord.ui.TextInput(
        label="名前（任意）", placeholder="起床", required=False, max_length=50)
    sound_input = discord.ui.TextInput(
        label="アラーム音（任意: 曲名 / YouTube URL）",
        placeholder="空欄ならデフォルト音", required=False, max_length=200)

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        parsed = core.parse_hhmm(self.time_input.value)
        if parsed is None:
            try:
                await interaction.response.send_message(
                    "時刻の形式が分かりませんでした。「7:00」のように入力してください。",
                    ephemeral=True)
            except discord.NotFound:
                pass
            return
        hh, mm = parsed
        voice = getattr(interaction.user, "voice", None)
        pending = {
            "time": f"{hh:02d}:{mm:02d}",
            "name": str(self.name_input.value or "").strip(),
            "sound": str(self.sound_input.value or "").strip(),
            "creator_id": interaction.user.id,
            "vc_id": voice.channel.id if voice and voice.channel else 0,
        }
        try:
            await interaction.response.send_message(
                f"⏰ {pending['time']} のアラーム。繰り返しを選んでください:",
                view=RepeatPickView(self.bot, pending), ephemeral=True)
        except discord.NotFound:
            pass


class RepeatPickView(discord.ui.View):
    def __init__(self, bot: commands.Bot, pending: dict):
        super().__init__(timeout=180)
        self.bot = bot
        self.pending = pending
        sel = discord.ui.Select(
            placeholder="繰り返しを選んでください",
            options=[discord.SelectOption(label=label, value=key)
                     for key, label in core.REPEAT_LABELS.items()])
        sel.callback = self._on_pick
        self.add_item(sel)

    async def _on_pick(self, interaction: discord.Interaction):
        await _safe_defer(interaction)
        gid = interaction.guild_id
        if len(core.guild_alarms(gid)) >= core.MAX_ALARMS:
            try:
                await interaction.edit_original_response(
                    content=f"アラームは最大{core.MAX_ALARMS}件までです。"
                            "先に古いアラームを削除してください。",
                    view=discord.ui.View())
            except discord.NotFound:
                pass
            return
        repeat = (interaction.data or {}).get("values", ["once"])[0]
        alarm = core.add_alarm(gid, repeat=repeat, **self.pending)
        try:
            await interaction.edit_original_response(
                content=(f"✅ アラームを登録しました:"
                         f" **{alarm['time']}**"
                         f"「{alarm.get('name') or 'アラーム'}」"
                         f"（{core.REPEAT_LABELS.get(repeat, '')}）"),
                view=discord.ui.View())
        except discord.NotFound:
            pass
        await update_clock_panel(self.bot, gid, force=True)


# ---------------------------------------------------------------- 一覧・切替・削除
def _alarm_option(a: dict) -> discord.SelectOption:
    state = "🔔" if a.get("enabled", True) else "🔕"
    return discord.SelectOption(
        label=(f"{a.get('time')} {a.get('name') or 'アラーム'}"
               f"（{core.REPEAT_LABELS.get(a.get('repeat'), '')}）{state}")[:100],
        value=str(a.get("id")),
        description=f"音: {a.get('sound') or 'デフォルト'}"[:100])


class AlarmListView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        alarms = sorted(core.guild_alarms(guild_id),
                        key=lambda x: str(x.get("time", "")))
        options = [_alarm_option(a) for a in alarms[:25]]
        if not options:
            options = [discord.SelectOption(label="登録されていません",
                                            value="__none__")]
        sel = discord.ui.Select(placeholder="アラームを選んでください",
                                options=options)
        sel.callback = self._on_pick
        self.add_item(sel)

    async def _on_pick(self, interaction: discord.Interaction):
        value = (interaction.data or {}).get("values", [""])[0]
        if value == "__none__":
            await _safe_defer(interaction)
            return
        alarm = core.get_alarm(self.guild_id, int(value))
        if alarm is None:
            await _safe_defer(interaction)
            return
        try:
            await interaction.response.edit_message(
                content=(f"⏰ **{alarm.get('time')}**"
                         f"「{alarm.get('name') or 'アラーム'}」"
                         f"（{core.REPEAT_LABELS.get(alarm.get('repeat'), '')}）"
                         f" 音: {alarm.get('sound') or 'デフォルト'}"),
                view=AlarmItemView(self.bot, self.guild_id, alarm["id"]))
        except discord.NotFound:
            pass


class AlarmItemView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: int, alarm_id: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.alarm_id = alarm_id
        sel = discord.ui.Select(
            placeholder="操作を選んでください",
            options=[
                discord.SelectOption(label="ON/OFFを切り替える", value="toggle"),
                discord.SelectOption(label="削除する", value="delete"),
                discord.SelectOption(label="一覧に戻る", value="back"),
            ])
        sel.callback = self._on_action
        self.add_item(sel)

    async def _on_action(self, interaction: discord.Interaction):
        action = (interaction.data or {}).get("values", [""])[0]
        gid = self.guild_id
        if action == "back":
            try:
                await interaction.response.edit_message(
                    content="アラームを選ぶと、ON/OFF切替と削除ができます",
                    view=AlarmListView(self.bot, gid))
            except discord.NotFound:
                pass
            return
        await _safe_defer(interaction)
        alarm = core.get_alarm(gid, self.alarm_id)
        try:
            if action == "toggle" and alarm is not None:
                alarm["enabled"] = not alarm.get("enabled", True)
                core.save_data()
                core.notify_alarms_changed()
                state = "ON" if alarm["enabled"] else "OFF"
                await interaction.edit_original_response(
                    content=(f"⏰ **{alarm.get('time')}**"
                             f"「{alarm.get('name') or 'アラーム'}」"
                             f"を {state} にしました"),
                    view=AlarmItemView(self.bot, gid, self.alarm_id))
            elif action == "delete":
                core.remove_alarm(gid, self.alarm_id)
                if core.guild_alarms(gid):
                    await interaction.edit_original_response(
                        content="🗑 アラームを削除しました",
                        view=AlarmListView(self.bot, gid))
                else:
                    await interaction.edit_original_response(
                        content="🗑 アラームを削除しました",
                        view=discord.ui.View())
            else:
                await interaction.edit_original_response(
                    content="そのアラームは既にありません",
                    view=discord.ui.View())
        except discord.NotFound:
            pass
        await update_clock_panel(self.bot, gid, force=True)


# ---------------------------------------------------------------- 設定
def _settings_text(guild_id: int) -> str:
    cfg = core.guild_config(guild_id)
    stay = int(cfg.get("stay_vc_id") or 0)
    return (f"⚙️ **アラーム設定**\n"
            f"デフォルトのアラーム音: {cfg.get('default_sound') or '内蔵ビープ音'}\n"
            f"音量: {cfg.get('volume', 100)}%\n"
            f"常駐モード: {'ON' if stay else 'OFF'}"
            "（ONだとVCに常駐して、アラームが即鳴ります）")


class SettingsView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        sel = discord.ui.Select(
            placeholder="変更する設定を選んでください",
            options=[
                discord.SelectOption(label="デフォルトのアラーム音を設定",
                                     value="sound"),
                discord.SelectOption(label="音量を選ぶ", value="volume"),
                discord.SelectOption(label="常駐する（今いるVCに居座る）",
                                     value="stay_on"),
                discord.SelectOption(label="常駐をやめる", value="stay_off"),
            ])
        sel.callback = self._on_action
        self.add_item(sel)

    async def _on_action(self, interaction: discord.Interaction):
        action = (interaction.data or {}).get("values", [""])[0]
        gid = self.guild_id
        if action == "sound":
            try:
                await interaction.response.send_modal(
                    DefaultSoundModal(self.bot, gid))
            except discord.NotFound:
                pass
            return
        if action == "volume":
            try:
                await interaction.response.edit_message(
                    content="アラームの音量を選んでください",
                    view=VolumePickView(self.bot, gid))
            except discord.NotFound:
                pass
            return
        await _safe_defer(interaction)
        guild = interaction.guild
        try:
            if action == "stay_on":
                voice = getattr(interaction.user, "voice", None)
                if not voice or not voice.channel:
                    await interaction.edit_original_response(
                        content="先にVCへ入ってから選んでください",
                        view=SettingsView(self.bot, gid))
                    return
                core.set_guild_config(gid, stay_vc_id=voice.channel.id)
                vc = guild.voice_client if guild else None
                if vc is not None and vc.channel != voice.channel:
                    await vc.move_to(voice.channel)
                elif vc is None:
                    await voice.channel.connect()
                await interaction.edit_original_response(
                    content=_settings_text(gid) + "\n\n✅ 常駐モードをONにしました",
                    view=SettingsView(self.bot, gid))
            elif action == "stay_off":
                core.set_guild_config(gid, stay_vc_id=0)
                vc = guild.voice_client if guild else None
                if vc is not None and not core.is_ringing(gid):
                    await vc.disconnect()
                await interaction.edit_original_response(
                    content=_settings_text(gid) + "\n\n✅ 常駐モードをOFFにしました",
                    view=SettingsView(self.bot, gid))
        except discord.NotFound:
            pass


class VolumePickView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        sel = discord.ui.Select(
            placeholder="音量を選んでください",
            options=[discord.SelectOption(label=f"{v}%", value=str(v))
                     for v in (50, 80, 100, 150, 200)])
        sel.callback = self._on_pick
        self.add_item(sel)

    async def _on_pick(self, interaction: discord.Interaction):
        value = int((interaction.data or {}).get("values", ["100"])[0])
        core.set_guild_config(self.guild_id, volume=value)
        try:
            await interaction.response.edit_message(
                content=_settings_text(self.guild_id) + f"\n\n✅ 音量を {value}% にしました",
                view=SettingsView(self.bot, self.guild_id))
        except discord.NotFound:
            pass


class DefaultSoundModal(discord.ui.Modal, title="デフォルトのアラーム音"):
    sound_input = discord.ui.TextInput(
        label="曲名 / YouTube URL（空欄で内蔵ビープ音）",
        required=False, max_length=200)

    def __init__(self, bot: commands.Bot, guild_id: int):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id

    async def on_submit(self, interaction: discord.Interaction):
        value = str(self.sound_input.value or "").strip()
        core.set_guild_config(self.guild_id, default_sound=value)
        try:
            await interaction.response.send_message(
                f"✅ デフォルトのアラーム音を "
                f"「{value or '内蔵ビープ音'}」にしました", ephemeral=True)
        except discord.NotFound:
            pass


# ---------------------------------------------------------------- コマンド
def setup(bot: commands.Bot):
    @bot.tree.command(name="時計パネル設置",
                      description="時計embed付きのアラームパネルをこのチャンネルに設置します")
    @app_commands.default_permissions(administrator=True)
    async def cmd_clock_setup(interaction: discord.Interaction):
        await interaction.response.send_message(
            embed=clock_embed(interaction.guild_id), view=ClockPanelView(bot))
        message = await interaction.original_response()
        core.set_guild_config(interaction.guild_id,
                              panel_channel=interaction.channel_id,
                              panel_message=message.id)
        _panel_sig.pop(interaction.guild_id, None)

    @bot.tree.command(name="アラーム追加",
                      description="アラームを追加します（時刻・名前・音を入力）")
    async def cmd_alarm_add(interaction: discord.Interaction):
        await interaction.response.send_modal(AlarmAddModal(bot))

    @bot.tree.command(name="アラーム一覧",
                      description="登録中のアラーム一覧（ON/OFF切替・削除もできます）")
    async def cmd_alarm_list(interaction: discord.Interaction):
        if not core.guild_alarms(interaction.guild_id):
            await interaction.response.send_message(
                "アラームは登録されていません", ephemeral=True)
            return
        await interaction.response.send_message(
            "アラームを選ぶと、ON/OFF切替と削除ができます",
            view=AlarmListView(bot, interaction.guild_id), ephemeral=True)

    @bot.tree.command(name="アラーム停止",
                      description="鳴っているアラームを止めます")
    async def cmd_alarm_stop(interaction: discord.Interaction):
        await _safe_defer(interaction)
        stopped = await core.stop_alarm(bot, interaction.guild_id)
        try:
            await interaction.followup.send(
                "🔕 アラームを止めました" if stopped
                else "鳴っているアラームはありません", ephemeral=True)
        except discord.NotFound:
            pass
        await update_clock_panel(bot, interaction.guild_id, force=True)

    @bot.tree.command(name="ヘルプ", description="アラームBOTの使い方")
    async def cmd_help(interaction: discord.Interaction):
        embed = discord.Embed(title="⏰ アラームBOTの使い方", color=0xE67E22)
        embed.description = (
            "`/時計パネル設置` 時計パネルを設置（管理者）\n"
            "`/アラーム追加` アラームを登録（時刻・名前・アラーム音）\n"
            "`/アラーム一覧` ON/OFF切替・削除\n"
            "`/アラーム停止` 鳴っているアラームを止める\n\n"
            "アラーム音は曲名・YouTube URLで指定できます"
            "（未指定ならデフォルト音、デフォルト未設定なら内蔵ビープ音）。\n"
            "時刻になると、作成者がいるVC（無ければ登録時のVC）に参加して鳴らします。\n"
            "常駐モード（パネルの設定）をONにするとVCに居座るため、"
            "遅延なく即鳴ります。")
        await interaction.response.send_message(embed=embed, ephemeral=True)
