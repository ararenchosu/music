"""情報BOTの起動ファイル。

トークンは .env の INFO_DISCORD_TOKEN（他のBOTとは別アプリ）。
"""
import os

from dotenv import load_dotenv

from core import InfoBot

load_dotenv()
TOKEN = os.environ["INFO_DISCORD_TOKEN"]

bot = InfoBot()

if __name__ == "__main__":
    bot.run(TOKEN)
