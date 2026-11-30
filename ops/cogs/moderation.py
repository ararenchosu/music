"""モデレーション：警告・自動処罰・連投/NGワード検知・ロックダウン・スローモード。"""
from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from services.text import NGFilter, SpamDetector
from services.timeutil import discord_ts

if TYPE_CHECKING:
    from core import OpsBot

log = logging.getLogger("ops.moderation")

ACTION_LABELS = {"warn": "警告", "timeout": "タイムアウト", "kick": "キック", "ban": "BAN",
                 "unlock": "ロックダウン解除", "spam": "連投"}
PUNISH_CHOICES = [app_commands.Choice(name="タイムアウト", value="timeout"),
                  app_commands.Choice(name="キック", value="kick"),
                  app_commands.Choice(name="BAN", value="ban")]


class ModerationCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot
        self._spam = SpamDetector(count=5, seconds=5)  # 実際の閾値は設定から都度読み込む（下で上書き）
        self.bot.scheduler.register("unlock", self._on_unlock)

    # ---------- 自動検知 ----------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or not isinstance(message.author, discord.Member):
            return
        if not self.bot.feature_enabled(message.guild.id, "moderation"):
            return
        member = message.author
        if member.guild_permissions.manage_messages:
            return  # 管理者・モデレーターは対象外
        cfg = self.bot.store.peek_config(message.guild.id)["moderation"]
        if any(r.id in cfg["exempt_role_ids"] for r in member.roles):
            return

        # NGワード
        found = NGFilter(cfg["ng_words"], cfg["ng_regex"]).find(message.content)
        if found is not None:
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            await self._warn(message.guild, member, self.bot.user.id, f"NGワード（{found}）", automated=True)
            return

        # 連投・同一内容の繰り返し（閾値は設定値を使う）
        self._spam.count = int(cfg["spam_count"])
        self._spam.seconds = float(cfg["spam_seconds"])
        reason = self._spam.check(message.guild.id, member.id, message.content, time.time())
        if reason is not None:
            await self._timeout(member, int(cfg["spam_timeout_minutes"]), f"自動検知: {reason}")
            self.bot.store.add_mod_action(message.guild.id, member.id, self.bot.user.id, "spam", reason)
            await self._warn(message.guild, member, self.bot.user.id, reason, automated=True)

    # ---------- 共通処理 ----------

    async def _warn(self, guild: discord.Guild, member: discord.Member, moderator_id: int,
                    reason: str, automated: bool = False) -> None:
        store = self.bot.store
        store.add_mod_action(guild.id, member.id, moderator_id, "warn", reason)
        count = store.active_warning_count(guild.id, member.id)
        cfg = store.get_config(guild.id)["moderation"]
        punishment = next((p for p in cfg["punishments"] if int(p["warnings"]) == count), None)

        text = f"⚠️ 警告: {member.mention}（現在 {count} 件）理由: {reason}"
        if automated:
            text = "🤖 自動" + text
        if punishment is not None:
            done = await self._apply_punishment(guild, member, punishment, f"警告 {count} 件に到達")
            if done:
                text += f"\n→ 自動処罰: {ACTION_LABELS.get(punishment['action'], punishment['action'])}"
        await self.bot.audit(guild.id, text)
        try:
            await member.send(f"{guild.name} で警告を受けました（理由: {reason}）。")
        except discord.HTTPException:
            pass  # DM を拒否している場合は無視

    async def _apply_punishment(self, guild: discord.Guild, member: discord.Member,
                                punishment: dict, reason: str) -> bool:
        action = punishment["action"]
        if action == "timeout":
            return await self._timeout(member, int(punishment.get("minutes", 60)), reason)
        if action == "kick":
            try:
                await member.kick(reason=reason)
                self.bot.store.add_mod_action(guild.id, member.id, self.bot.user.id, "kick", reason)
                return True
            except discord.HTTPException:
                return False
        if action == "ban":
            try:
                await guild.ban(member, reason=reason, delete_message_seconds=0)
                self.bot.store.add_mod_action(guild.id, member.id, self.bot.user.id, "ban", reason)
                return True
            except discord.HTTPException:
                return False
        return False

    async def _timeout(self, member: discord.Member, minutes: int, reason: str) -> bool:
        try:
            await member.timeout(discord.utils.utcnow() + timedelta(minutes=minutes), reason=reason)
            self.bot.store.add_mod_action(member.guild.id, member.id, self.bot.user.id, "timeout",
                                          f"{minutes}分: {reason}")
            return True
        except discord.HTTPException:
            log.warning("タイムアウトに失敗 (guild=%s)", member.guild.id, exc_info=True)
            return False

    # ---------- 警告 ----------

    警告 = app_commands.Group(
        name="警告",
        description="警告の付与・確認・取消し（モデレーター向け）",
        guild_only=True,
        default_permissions=discord.Permissions(manage_messages=True),
    )

    @警告.command(name="付与", description="ユーザーに警告を付けます")
    @app_commands.describe(ユーザー="対象", 理由="警告の理由")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def warn(self, interaction: discord.Interaction, ユーザー: discord.Member,
                   理由: app_commands.Range[str, 1, 300]) -> None:
        assert interaction.guild is not None
        await self._warn(interaction.guild, ユーザー, interaction.user.id, 理由)
        count = self.bot.store.active_warning_count(interaction.guild.id, ユーザー.id)
        await interaction.response.send_message(
            f"{ユーザー.mention} に警告を付けました（現在 {count} 件）。", ephemeral=True)

    @警告.command(name="一覧", description="ユーザーの有効な警告を表示します")
    @app_commands.describe(ユーザー="対象")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def warn_list(self, interaction: discord.Interaction, ユーザー: discord.Member) -> None:
        assert interaction.guild is not None
        rows = [r for r in self.bot.store.user_history(interaction.guild.id, ユーザー.id, 50)
                if r["action"] == "warn" and r["active"]]
        if not rows:
            await interaction.response.send_message("有効な警告はありません。", ephemeral=True)
            return
        lines = [f"`#{r['id']}` {discord_ts(r['created_at'], 'd')} — {r['reason']}" for r in rows]
        await interaction.response.send_message("\n".join(lines[:20]), ephemeral=True)

    @警告.command(name="取消", description="警告を番号で取り消します（番号は /警告 一覧）")
    @app_commands.describe(番号="警告の番号")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def warn_revoke(self, interaction: discord.Interaction, 番号: int) -> None:
        assert interaction.guild is not None
        ok = self.bot.store.revoke_warning(interaction.guild.id, 番号)
        await interaction.response.send_message(
            "取り消しました。" if ok else "その番号の有効な警告が見つかりません。", ephemeral=True)

    # ---------- 履歴・手動処罰 ----------

    @app_commands.command(name="履歴", description="ユーザーの処罰・警告の履歴を表示します")
    @app_commands.describe(ユーザー="対象")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_messages=True)
    async def history(self, interaction: discord.Interaction, ユーザー: discord.User) -> None:
        assert interaction.guild is not None
        rows = self.bot.store.user_history(interaction.guild.id, ユーザー.id, 20)
        if not rows:
            await interaction.response.send_message("履歴はありません。", ephemeral=True)
            return
        embed = discord.Embed(title=f"📋 {ユーザー.display_name} の履歴", colour=discord.Colour.orange())
        for r in rows:
            label = ACTION_LABELS.get(r["action"], r["action"])
            state = "" if r["active"] or r["action"] != "warn" else "（取消済）"
            embed.add_field(
                name=f"#{r['id']} {label}{state}",
                value=f"{discord_ts(r['created_at'], 'd')} {r['reason'][:200] or '—'}",
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    モデ = app_commands.Group(
        name="モデ",
        description="モデレーション操作・設定（モデレーター向け）",
        guild_only=True,
        default_permissions=discord.Permissions(manage_messages=True),
    )

    @モデ.command(name="タイムアウト", description="ユーザーを指定時間タイムアウトします")
    @app_commands.describe(ユーザー="対象", 分="分（最長28日）", 理由="理由")
    @app_commands.checks.has_permissions(moderate_members=True)
    async def timeout_cmd(self, interaction: discord.Interaction, ユーザー: discord.Member,
                          分: app_commands.Range[int, 1, 40320], 理由: str = "") -> None:
        assert interaction.guild is not None
        ok = await self._timeout(ユーザー, 分, f"{interaction.user}: {理由}")
        await interaction.response.send_message(
            f"{ユーザー.mention} を {分} 分タイムアウトしました。" if ok else "実行できませんでした（権限を確認してください）。",
            ephemeral=True)
        await self.bot.audit(interaction.guild.id, f"🔇 タイムアウト: {ユーザー.mention} {分}分 by {interaction.user.mention} {理由}")

    @モデ.command(name="解除", description="ユーザーのタイムアウトを解除します")
    @app_commands.checks.has_permissions(moderate_members=True)
    async def untimeout(self, interaction: discord.Interaction, ユーザー: discord.Member) -> None:
        try:
            await ユーザー.timeout(None, reason=f"解除 by {interaction.user}")
            text = f"{ユーザー.mention} のタイムアウトを解除しました。"
        except discord.HTTPException:
            text = "解除できませんでした。"
        await interaction.response.send_message(text, ephemeral=True)

    @モデ.command(name="キック", description="ユーザーをサーバーから退出させます")
    @app_commands.describe(ユーザー="対象", 理由="理由")
    @app_commands.checks.has_permissions(kick_members=True)
    async def kick_cmd(self, interaction: discord.Interaction, ユーザー: discord.Member, 理由: str = "") -> None:
        assert interaction.guild is not None
        ok = await self._apply_punishment(interaction.guild, ユーザー, {"action": "kick"},
                                          f"{interaction.user}: {理由}")
        await interaction.response.send_message("キックしました。" if ok else "キックできませんでした。", ephemeral=True)
        await self.bot.audit(interaction.guild.id, f"👢 キック: {ユーザー} by {interaction.user.mention} {理由}")

    @モデ.command(name="ban", description="ユーザーをサーバーから追放します")
    @app_commands.describe(ユーザー="対象", 理由="理由")
    @app_commands.checks.has_permissions(ban_members=True)
    async def ban_cmd(self, interaction: discord.Interaction, ユーザー: discord.Member, 理由: str = "") -> None:
        assert interaction.guild is not None
        ok = await self._apply_punishment(interaction.guild, ユーザー, {"action": "ban"},
                                          f"{interaction.user}: {理由}")
        await interaction.response.send_message("BANしました。" if ok else "BANできませんでした。", ephemeral=True)
        await self.bot.audit(interaction.guild.id, f"🔨 BAN: {ユーザー} by {interaction.user.mention} {理由}")

    @モデ.command(name="ロックダウン", description="このチャンネルの発言を一時的に止めます")
    @app_commands.describe(分="止める時間（分、最長24時間）")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def lockdown(self, interaction: discord.Interaction, 分: app_commands.Range[int, 1, 1440]) -> None:
        guild = interaction.guild
        channel = interaction.channel
        assert guild is not None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("テキストチャンネルで実行してください。", ephemeral=True)
            return
        default = guild.default_role
        prev = channel.overwrites_for(default).send_messages
        await channel.set_permissions(default, send_messages=False, reason=f"ロックダウン by {interaction.user}")
        self.bot.scheduler.add("unlock", guild.id, time.time() + 分 * 60,
                               {"channel_id": channel.id, "prev": prev})
        await interaction.response.send_message(f"{分}分間、発言を停止しました。", ephemeral=True)
        await channel.send(f"🔒 {分}分間、このチャンネルの発言を停止しています。")

    async def _on_unlock(self, job: dict) -> None:
        guild = self.bot.get_guild(job["guild_id"])
        channel = guild.get_channel(job["channel_id"]) if guild else None
        if guild is None or not isinstance(channel, discord.TextChannel):
            return
        try:
            await channel.set_permissions(guild.default_role, send_messages=job["prev"],
                                          reason="ロックダウン終了")
            await channel.send("🔓 ロックダウンを解除しました。")
        except discord.HTTPException:
            log.warning("ロックダウン解除に失敗 (guild=%s)", guild.id, exc_info=True)

    @モデ.command(name="スローモード", description="このチャンネルの発言間隔を設定します（0で解除）")
    @app_commands.describe(秒="発言間隔（秒、0〜21600）")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def slowmode(self, interaction: discord.Interaction, 秒: app_commands.Range[int, 0, 21600]) -> None:
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("テキストチャンネルで実行してください。", ephemeral=True)
            return
        await channel.edit(slowmode_delay=秒, reason=f"by {interaction.user}")
        text = f"スローモードを {秒} 秒にしました。" if 秒 else "スローモードを解除しました。"
        await interaction.response.send_message(text, ephemeral=True)

    @モデ.command(name="ng追加", description="NGワードを追加します（管理者）")
    @app_commands.describe(単語="NGワード（正規表現を有効にしている場合は正規表現）")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def ng_add(self, interaction: discord.Interaction, 単語: app_commands.Range[str, 1, 100]) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        words = cfg["moderation"]["ng_words"]
        if 単語 in words:
            await interaction.response.send_message("既に登録されています。", ephemeral=True)
            return
        if len(words) >= 200:
            await interaction.response.send_message("NGワードは200件までです。", ephemeral=True)
            return
        words.append(単語)
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message("NGワードを追加しました。", ephemeral=True)

    @モデ.command(name="ng削除", description="NGワードを削除します（管理者）")
    @app_commands.describe(単語="削除するNGワード")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def ng_remove(self, interaction: discord.Interaction, 単語: str) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        words = cfg["moderation"]["ng_words"]
        if 単語 not in words:
            await interaction.response.send_message("登録されていません。", ephemeral=True)
            return
        words.remove(単語)
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message("削除しました。", ephemeral=True)

    @モデ.command(name="ng設定", description="NGワードの扱いと連投検知の閾値を設定します（管理者）")
    @app_commands.describe(正規表現="NGワードを正規表現として扱う", 連投件数="この秒数の間に", 連投秒数="この件数以上で連投扱い")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def ng_settings(self, interaction: discord.Interaction, 正規表現: bool | None = None,
                          連投件数: app_commands.Range[int, 2, 30] | None = None,
                          連投秒数: app_commands.Range[int, 1, 60] | None = None) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        mod = cfg["moderation"]
        if 正規表現 is not None:
            mod["ng_regex"] = 正規表現
        if 連投件数 is not None:
            mod["spam_count"] = 連投件数
        if 連投秒数 is not None:
            mod["spam_seconds"] = 連投秒数
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(
            f"保存しました（正規表現: {mod['ng_regex']} / 連投: {mod['spam_seconds']}秒に{mod['spam_count']}件）。",
            ephemeral=True)

    @モデ.command(name="自動処罰", description="警告数に応じた自動処罰を設定します（同じ警告数は上書き）")
    @app_commands.describe(警告数="この件数に達したら", 処罰="実行する処罰", 分="タイムアウトの分数（タイムアウト時）")
    @app_commands.choices(処罰=PUNISH_CHOICES)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def punish_set(self, interaction: discord.Interaction, 警告数: app_commands.Range[int, 1, 50],
                         処罰: app_commands.Choice[str], 分: app_commands.Range[int, 1, 40320] | None = None) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        entries = [p for p in cfg["moderation"]["punishments"] if int(p["warnings"]) != 警告数]
        entry: dict = {"warnings": 警告数, "action": 処罰.value}
        if 処罰.value == "timeout":
            entry["minutes"] = 分 or 60
        entries.append(entry)
        cfg["moderation"]["punishments"] = sorted(entries, key=lambda p: int(p["warnings"]))
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(f"警告 {警告数} 件で {処罰.name} を設定しました。", ephemeral=True)

    @モデ.command(name="除外ロール", description="このロールを持つ人をモデレーションの対象外にします（管理者）")
    @app_commands.describe(ロール="対象外にするロール（同じものを再度指定すると解除）")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def exempt_role(self, interaction: discord.Interaction, ロール: discord.Role) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        ids: list[int] = cfg["moderation"]["exempt_role_ids"]
        if ロール.id in ids:
            ids.remove(ロール.id)
            text = f"{ロール.name} を除外から外しました。"
        else:
            ids.append(ロール.id)
            text = f"{ロール.name} を除外に追加しました。"
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(text, ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(ModerationCog(bot))
