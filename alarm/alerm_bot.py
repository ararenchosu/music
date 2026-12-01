"""アラームBOT の起動ファイル。

トークンは .env の ALARM_DISCORD_TOKEN（他のBOTとは別アプリ）。
"""
import os

from dotenv import load_dotenv

from core import AlarmBot

load_dotenv()
TOKEN = os.environ["ALARM_DISCORD_TOKEN"]

bot = AlarmBot()

if __name__ == "__main__":
    bot.run(TOKEN)
