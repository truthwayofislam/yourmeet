import os
import secrets
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

import bot
from routers import chat
from telegram_delivery import (
    clear_blocked_recipient,
    is_known_blocked_recipient,
    is_telegram_forbidden_response,
)


class Forbidden(Exception):
    pass


class ForbiddenResponse:
    status_code = 403
    is_success = False


class _ForbiddenTelegramClient:
    calls = 0

    def __init__(self, timeout):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, json):
        type(self).calls += 1
        return ForbiddenResponse()


class TelegramDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear_blocked_recipient("recipient")
        _ForbiddenTelegramClient.calls = 0

    def tearDown(self):
        clear_blocked_recipient("recipient")

    async def test_like_forbidden_is_cached_and_match_notice_is_skipped(self):
        target = SimpleNamespace(
            telegram_id="recipient",
            language="en",
            is_blocked=False,
        )
        liker = SimpleNamespace(
            name="Liker",
            age=25,
            city="",
            bio="",
        )
        mock_bot = SimpleNamespace(
            send_message=AsyncMock(side_effect=Forbidden("blocked"))
        )

        await bot.notify_like(mock_bot, target, liker, premium=False)
        await bot.notify_match(
            mock_bot,
            target,
            SimpleNamespace(name="Match"),
        )

        mock_bot.send_message.assert_awaited_once()
        self.assertTrue(is_known_blocked_recipient("recipient"))

    async def test_moderation_block_skips_like_notification(self):
        target = SimpleNamespace(
            telegram_id="recipient",
            language="en",
            is_blocked=True,
        )
        mock_bot = SimpleNamespace(send_message=AsyncMock())

        await bot.notify_like(
            mock_bot,
            target,
            SimpleNamespace(name="Liker", age=25, city="", bio=""),
            premium=False,
        )

        mock_bot.send_message.assert_not_awaited()

    async def test_chat_forbidden_recipient_is_not_retried_or_saved_as_delivered(self):
        db = sqlite3.connect(":memory:")
        db.executescript(
            """
            CREATE TABLE chat_sessions (
                id INTEGER PRIMARY KEY,
                user1_tg_id TEXT NOT NULL,
                user2_tg_id TEXT NOT NULL,
                expires_at TEXT,
                is_premium_chat INTEGER DEFAULT 1,
                is_active INTEGER DEFAULT 1,
                loop_paused INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL,
                sender_tg_id TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );
            INSERT INTO chat_sessions
                (id,user1_tg_id,user2_tg_id) VALUES (10,'sender','recipient');
            """
        )
        try:
            with (
                patch.dict(os.environ, {"TELEGRAM_BOTS_KEY": "test-token"}),
                patch("httpx.AsyncClient", _ForbiddenTelegramClient),
            ):
                first = await chat.forward_message("sender", "hello", db)
                retry = await chat.forward_message("sender", "hello again", db)

            self.assertEqual(first, "recipient_unreachable")
            self.assertEqual(retry, "recipient_unreachable")
            self.assertEqual(_ForbiddenTelegramClient.calls, 1)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0],
                0,
            )
        finally:
            db.close()

    def test_http_forbidden_and_blocked_description_are_recognized(self):
        response = SimpleNamespace(status_code=403)
        blocked_response = SimpleNamespace(
            status_code=400,
            json=lambda: {"description": "Forbidden: bot was blocked by the user"},
        )
        self.assertTrue(is_telegram_forbidden_response(response))
        self.assertTrue(is_telegram_forbidden_response(blocked_response))


if __name__ == "__main__":
    unittest.main()
