"""ロール付与 BOT の起動ファイル。

トークンは .env の ROLE_DISCORD_TOKEN（音楽BOT・読み上げBOTとは別アプリ）。
"""
import os

from dotenv import load_dotenv

from core import RoleBot

load_dotenv()
TOKEN = os.environ["ROLE_DISCORD_TOKEN"]

bot = RoleBot()

if __name__ == "__main__":
    bot.run(TOKEN)
