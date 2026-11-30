"""サーバー設定（管理者）・セットアップウィザード・ヘルプ・エクスポート/インポート。"""
from __future__ import annotations

import io
import json
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from config import DEFAULT_GUILD_CONFIG, FEATURES, PRESETS

if TYPE_CHECKING:
    from core import OpsBot

MAX_WELCOME_LEN = 500
MAX_IMPORT_BYTES = 256 * 1024

FEATURE_HELP: dict[str, str] = {
    "welcome": "`/設定 ウェルカム` で参加メッセージ、`/ルール パネル` で同意ボタン、自己紹介フォーム。",
    "roles": "`/ロール パネル` でボタン式ロール取得、`/ロール 追加` で登録、排他グループ、期間付きロール、一括操作。",
    "moderation": "`/警告`・`/履歴`・`/モデ`（タイムアウト・キック・BAN・ロックダウン・NGワード・自動処罰）。",
    "tickets": "`/チケット パネル` で問い合わせ受付。スレッドで対応し、閉じるとログを保存。",
    "reminders": "`/リマインド`（繰り返し可）、`/定期投稿` で決まった時刻に自動投稿。",
    "events": "`/イベント 作成` で参加ボタン付き告知、`/日程調整 作成` で候補日の投票。",
    "polls": "`/投票 作成` で単一・複数選択、匿名、締切つき投票。",
    "feeds": "`/通知 追加` で YouTube・RSS・GitHub の更新を通知。`/連携` で外部からの投稿受付。",
    "stats": "`/統計 サーバー`・`/統計 ヒートマップ`・`/統計 VC`。週次レポートも自動投稿可能。",
    "levels": "発言でXPが貯まりレベルアップ。`/レベル`、`/レベル報酬` でロール報酬。",
}


def _feature_choices() -> list[app_commands.Choice[str]]:
    return [app_commands.Choice(name=label, value=key) for key, (label, _) in FEATURES.items()]


class SetupView(discord.ui.View):
    """/setup のウィザード。チャンネル・機能・プリセットを画面で選んで保存する。"""

    def __init__(self, bot: OpsBot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        config = bot.store.get_config(guild_id)
        self.config = config

        self.log_select = discord.ui.ChannelSelect(
            placeholder="運営ログのチャンネル（任意）",
            channel_types=[discord.ChannelType.text],
            min_values=0, max_values=1,
        )
        self.log_select.callback = self._on_log
        self.add_item(self.log_select)

        options = [
            discord.SelectOption(label=label, value=key, default=config["features"].get(key, False))
            for key, (label, _) in FEATURES.items()
        ]
        self.feature_select = discord.ui.Select(
            placeholder="有効にする機能（複数選択）",
            min_values=0, max_values=len(options), options=options,
        )
        self.feature_select.callback = self._on_features
        self.add_item(self.feature_select)

        self.preset_select = discord.ui.Select(
            placeholder="プリセットを適用（機能の設定を上書き）",
            options=[discord.SelectOption(label=p["label"], value=k) for k, p in PRESETS.items()],
            min_values=1, max_values=1,
        )
        self.preset_select.callback = self._on_preset
        self.add_item(self.preset_select)

    def summary(self) -> discord.Embed:
        cfg = self.bot.store.get_config(self.guild_id)
        on = [label for key, (label, _) in FEATURES.items() if cfg["features"].get(key)]
        log_text = f"<#{cfg['log_channel_id']}>" if cfg["log_channel_id"] else "未設定"
        embed = discord.Embed(title="🛠 セットアップ", colour=discord.Colour.blurple())
        embed.add_field(name="運営ログ", value=log_text, inline=False)
        embed.add_field(name="有効な機能", value="\n".join(f"・{x}" for x in on) or "なし", inline=False)
        embed.set_footer(text="変更は即時保存されます。終わったら画面を閉じてください。")
        return embed

    async def _on_log(self, interaction: discord.Interaction) -> None:
        cfg = self.bot.store.get_config(self.guild_id)
        cfg["log_channel_id"] = self.log_select.values[0].id if self.log_select.values else 0
        self.bot.store.set_config(self.guild_id, cfg)
        await interaction.response.edit_message(embed=self.summary(), view=self)

    async def _on_features(self, interaction: discord.Interaction) -> None:
        cfg = self.bot.store.get_config(self.guild_id)
        selected = set(self.feature_select.values)
        for key in FEATURES:
            cfg["features"][key] = key in selected
        self.bot.store.set_config(self.guild_id, cfg)
        for option in self.feature_select.options:
            option.default = option.value in selected
        await interaction.response.edit_message(embed=self.summary(), view=self)

    async def _on_preset(self, interaction: discord.Interaction) -> None:
        preset = PRESETS[self.preset_select.values[0]]
        cfg = self.bot.store.get_config(self.guild_id)
        cfg["features"].update(preset["features"])
        self.bot.store.set_config(self.guild_id, cfg)
        for option in self.feature_select.options:
            option.default = bool(cfg["features"].get(option.value))
        await interaction.response.edit_message(embed=self.summary(), view=self)


class HelpView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=300)
        options = [discord.SelectOption(label=label, value=key, description=FEATURE_HELP[key][:95])
                   for key, (label, _) in FEATURES.items()]
        self.select = discord.ui.Select(placeholder="機能を選ぶと説明を表示", options=options)
        self.select.callback = self._on_select
        self.add_item(self.select)

    @staticmethod
    def main_embed() -> discord.Embed:
        embed = discord.Embed(
            title="📖 機能一覧",
            description="下のメニューから機能を選ぶと使い方を表示します。\n"
                        "管理者の設定は `/設定` と `/setup` から行えます。",
            colour=discord.Colour.blurple(),
        )
        return embed

    async def _on_select(self, interaction: discord.Interaction) -> None:
        key = self.select.values[0]
        label = FEATURES[key][0]
        embed = discord.Embed(title=f"📖 {label}", description=FEATURE_HELP[key], colour=discord.Colour.blurple())
        await interaction.response.edit_message(embed=embed, view=self)


class SettingsCog(commands.Cog):
    def __init__(self, bot: OpsBot) -> None:
        self.bot = bot

    設定 = app_commands.Group(
        name="設定",
        description="サーバー設定（管理者向け）",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @app_commands.command(name="setup", description="セットアップウィザードを開きます（管理者）")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setup_wizard(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        view = SetupView(self.bot, interaction.guild_id)
        await interaction.response.send_message(embed=view.summary(), view=view, ephemeral=True)

    @設定.command(name="ウェルカム", description="参加時メッセージの送信先と文面を設定します")
    @app_commands.describe(チャンネル="送信先のテキストチャンネル", メッセージ="{user}=メンション、{server}=サーバー名")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def welcome(
        self,
        interaction: discord.Interaction,
        チャンネル: discord.TextChannel | None = None,
        メッセージ: app_commands.Range[str, 1, MAX_WELCOME_LEN] | None = None,
    ) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        if チャンネル is not None:
            cfg["welcome"]["channel_id"] = チャンネル.id
        if メッセージ is not None:
            cfg["welcome"]["message"] = メッセージ
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(
            f"ウェルカムの設定を保存しました。送信先: <#{cfg['welcome']['channel_id']}>",
            ephemeral=True,
        )

    @設定.command(name="機能", description="機能を有効・無効にします")
    @app_commands.describe(機能="対象の機能", 有効="有効にするなら True")
    @app_commands.choices(機能=_feature_choices())
    @app_commands.checks.has_permissions(manage_guild=True)
    async def feature(self, interaction: discord.Interaction, 機能: app_commands.Choice[str], 有効: bool) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        cfg["features"][機能.value] = 有効
        self.bot.store.set_config(interaction.guild_id, cfg)
        state = "有効" if 有効 else "無効"
        await interaction.response.send_message(f"**{機能.name}** を{state}にしました。", ephemeral=True)

    @設定.command(name="ログ", description="運営ログ（モデレーション・エラー等）の送信先を設定します")
    @app_commands.describe(チャンネル="ログを送るチャンネル（未指定で解除）")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def log_channel(self, interaction: discord.Interaction, チャンネル: discord.TextChannel | None = None) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        cfg["log_channel_id"] = チャンネル.id if チャンネル else 0
        self.bot.store.set_config(interaction.guild_id, cfg)
        text = f"運営ログを <#{チャンネル.id}> に送ります。" if チャンネル else "運営ログを解除しました。"
        await interaction.response.send_message(text, ephemeral=True)

    @設定.command(name="言語", description="表示言語を設定します（ヘルプ等）")
    @app_commands.choices(言語=[app_commands.Choice(name="日本語", value="ja"),
                              app_commands.Choice(name="English", value="en")])
    @app_commands.checks.has_permissions(manage_guild=True)
    async def language(self, interaction: discord.Interaction, 言語: app_commands.Choice[str]) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        cfg["language"] = 言語.value
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(f"言語を {言語.name} にしました。", ephemeral=True)

    @設定.command(name="プリセット", description="機能の組み合わせをまとめて適用します")
    @app_commands.choices(種類=[app_commands.Choice(name=p["label"], value=k) for k, p in PRESETS.items()])
    @app_commands.checks.has_permissions(manage_guild=True)
    async def preset(self, interaction: discord.Interaction, 種類: app_commands.Choice[str]) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        cfg["features"].update(PRESETS[種類.value]["features"])
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message(f"プリセット「{種類.name}」を適用しました。", ephemeral=True)

    @設定.command(name="状態", description="現在のサーバー設定を表示します")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def status(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        embed = discord.Embed(title="⚙️ サーバー設定", colour=discord.Colour.blurple())
        features = "\n".join(
            f"{'✅' if cfg['features'].get(k) else '⬜'} {label}" for k, (label, _) in FEATURES.items()
        )
        embed.add_field(name="機能", value=features, inline=False)
        embed.add_field(name="運営ログ", value=f"<#{cfg['log_channel_id']}>" if cfg["log_channel_id"] else "未設定")
        embed.add_field(name="ウェルカム", value=f"<#{cfg['welcome']['channel_id']}>" if cfg["welcome"]["channel_id"] else "未設定")
        embed.add_field(name="ロール登録数", value=str(len(cfg["roles"]["role_ids"])))
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @設定.command(name="エクスポート", description="設定をJSONファイルで書き出します")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def export(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        cfg = self.bot.store.get_config(interaction.guild_id)
        data = json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")
        file = discord.File(fp=io.BytesIO(data), filename=f"ops-config-{interaction.guild_id}.json")
        await interaction.response.send_message("設定を書き出しました。", file=file, ephemeral=True)

    @設定.command(name="インポート", description="エクスポートしたJSONから設定を読み込みます")
    @app_commands.describe(ファイル="エクスポートしたJSONファイル")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def import_(self, interaction: discord.Interaction, ファイル: discord.Attachment) -> None:
        assert interaction.guild_id is not None
        if ファイル.size > MAX_IMPORT_BYTES:
            await interaction.response.send_message("ファイルが大きすぎます（256KBまで）。", ephemeral=True)
            return
        try:
            incoming = json.loads((await ファイル.read()).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            await interaction.response.send_message("JSON として読めませんでした。", ephemeral=True)
            return
        if not isinstance(incoming, dict):
            await interaction.response.send_message("設定の形式が正しくありません。", ephemeral=True)
            return

        # 既知のキーだけを取り込む（未知のキーは無視して、安全に読み込む）
        cfg = self.bot.store.get_config(interaction.guild_id)
        for key in DEFAULT_GUILD_CONFIG:
            if key in incoming and type(incoming[key]) is type(DEFAULT_GUILD_CONFIG[key]):
                if isinstance(DEFAULT_GUILD_CONFIG[key], dict):
                    for sub_key, sub_val in incoming[key].items():
                        if sub_key in DEFAULT_GUILD_CONFIG[key]:
                            cfg[key][sub_key] = sub_val
                else:
                    cfg[key] = incoming[key]
        self.bot.store.set_config(interaction.guild_id, cfg)
        await interaction.response.send_message("設定を読み込みました。", ephemeral=True)

    @app_commands.command(name="ヘルプ", description="使える機能の一覧を表示します")
    @app_commands.guild_only()
    async def help(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(embed=HelpView.main_embed(), view=HelpView(), ephemeral=True)


async def setup(bot: OpsBot) -> None:
    await bot.add_cog(SettingsCog(bot))
