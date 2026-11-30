"""総合運営BOT の起動ファイル。

トークンは .env の OPS_DISCORD_TOKEN（音楽BOT・読み上げBOT・ロールBOT とは別アプリ）。
起動: python ops/ops_bot.py
"""
import logging
import os

from dotenv import load_dotenv

from core import OpsBot

load_dotenv()
TOKEN = os.getenv("OPS_DISCORD_TOKEN")


def main() -> None:
    if not TOKEN:
        raise SystemExit("OPS_DISCORD_TOKEN が未設定です（.env を確認してください）")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    OpsBot().run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
