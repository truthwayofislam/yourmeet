import asyncio
import os

from dotenv import load_dotenv
from telegram import Bot

from bot_commands import MAIN_BOT_COMMANDS


async def sync_commands():
    load_dotenv()
    token = os.getenv("TELEGRAM_BOTS_KEY", "").strip().strip("'\"")
    if not token:
        raise RuntimeError("TELEGRAM_BOTS_KEY is required to sync bot commands.")

    bot = Bot(token=token)
    await bot.initialize()
    try:
        await bot.set_my_commands(list(MAIN_BOT_COMMANDS))
    finally:
        await bot.shutdown()


if __name__ == "__main__":
    asyncio.run(sync_commands())
    print("Main bot command menu updated.")
