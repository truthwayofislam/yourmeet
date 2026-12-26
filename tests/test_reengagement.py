import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from telegram.error import NetworkError

import reengagement


class ReengagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "reengagement.db"
        with sqlite3.connect(self.db_path) as db:
            db.executescript(
                """CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    telegram_id TEXT,
                    language TEXT,
                    reengagement_opt_in INTEGER DEFAULT 0,
                    terms_accepted INTEGER DEFAULT 0,
                    is_blocked INTEGER DEFAULT 0,
                    is_rejected INTEGER DEFAULT 0,
                    last_active TEXT DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE TABLE reengagement_messages (
                    delivery_date TEXT NOT NULL,
                    delivery_slot TEXT NOT NULL,
                    language TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY (delivery_date, delivery_slot, language)
                );
                CREATE TABLE reengagement_deliveries (
                    user_id INTEGER NOT NULL,
                    delivery_date TEXT NOT NULL,
                    delivery_slot TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'sending',
                    attempts INTEGER NOT NULL DEFAULT 1,
                    lease_token TEXT NOT NULL DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now')),
                    sent_at TEXT DEFAULT '',
                    PRIMARY KEY (user_id, delivery_date, delivery_slot)
                );"""
            )
        self.connection_patch = patch(
            "database.get_conn",
            side_effect=lambda: sqlite3.connect(self.db_path),
        )
        self.connection_patch.start()
        self.addCleanup(self.connection_patch.stop)

    def tearDown(self):
        self.tempdir.cleanup()

    def add_user(
        self,
        user_id,
        *,
        opted_in=True,
        terms=True,
        blocked=False,
        rejected=False,
        active_hours_ago=48,
        language="en",
    ):
        active_at = (
            datetime.now(timezone.utc) - timedelta(hours=active_hours_ago)
        ).strftime("%Y-%m-%d %H:%M:%S")
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                """INSERT INTO users
                   (id, telegram_id, language, reengagement_opt_in,
                    terms_accepted, is_blocked, is_rejected, last_active)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    user_id,
                    str(user_id + 1000),
                    language,
                    int(opted_in),
                    int(terms),
                    int(blocked),
                    int(rejected),
                    active_at,
                ),
            )

    async def test_only_opted_in_inactive_eligible_users_are_sent_and_deduped(self):
        self.add_user(1)
        self.add_user(2, opted_in=False)
        self.add_user(3, active_hours_ago=2)
        self.add_user(4, terms=False)
        self.add_user(5, blocked=True)
        self.add_user(6, rejected=True)
        bot = type("Bot", (), {"send_message": AsyncMock()})()
        now = datetime(2026, 12, 26, 10, 5, tzinfo=timezone.utc)

        with patch(
            "reengagement._campaign_message",
            new=AsyncMock(return_value="A fresh connection question?"),
        ) as generate:
            result = await reengagement.run_due_reengagement(bot, now=now)
            duplicate = await reengagement.run_due_reengagement(bot, now=now)

        self.assertEqual(result["sent"], 1)
        self.assertEqual(duplicate["sent"], 0)
        self.assertEqual(bot.send_message.await_count, 1)
        generate.assert_awaited_once()
        sent = bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"], "1001")
        self.assertEqual(sent["text"], "A fresh connection question?")
        button_data = [
            button.callback_data
            for row in sent["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn("engagement:off", button_data)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(
                db.execute(
                    "SELECT status FROM reengagement_deliveries "
                    "WHERE user_id=1"
                ).fetchone()[0],
                "sent",
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM reengagement_deliveries"
                ).fetchone()[0],
                1,
            )

    async def test_network_failure_retries_without_creating_a_second_delivery(self):
        self.add_user(1)
        bot = type("Bot", (), {"send_message": AsyncMock(
            side_effect=[NetworkError("temporary"), None]
        )})()
        now = datetime(2026, 12, 26, 18, 5, tzinfo=timezone.utc)

        with (
            patch(
                "reengagement._campaign_message",
                new=AsyncMock(return_value="A fresh connection question?"),
            ),
            patch("reengagement.asyncio.sleep", new=AsyncMock()),
        ):
            result = await reengagement.run_due_reengagement(bot, now=now)

        self.assertEqual(result["sent"], 1)
        self.assertEqual(bot.send_message.await_count, 2)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(
                db.execute(
                    "SELECT status, attempts FROM reengagement_deliveries "
                    "WHERE user_id=1"
                ).fetchone(),
                ("sent", 1),
            )

    async def test_ai_unavailable_skips_without_sending_canned_copy(self):
        self.add_user(1)
        bot = type("Bot", (), {"send_message": AsyncMock()})()
        now = datetime(2026, 12, 26, 10, 5, tzinfo=timezone.utc)

        with patch(
            "reengagement._campaign_message",
            new=AsyncMock(return_value=None),
        ):
            result = await reengagement.run_due_reengagement(bot, now=now)

        self.assertEqual(result["skipped"], 1)
        bot.send_message.assert_not_awaited()
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM reengagement_deliveries"
                ).fetchone()[0],
                0,
            )

    def test_delivery_slots_are_twice_daily_utc_windows(self):
        self.assertIsNone(
            reengagement.due_delivery_slot(
                datetime(2026, 12, 26, 9, 59, tzinfo=timezone.utc)
            )
        )
        self.assertEqual(
            reengagement.due_delivery_slot(
                datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
            ),
            ("2026-12-26", "morning"),
        )
        self.assertEqual(
            reengagement.due_delivery_slot(
                datetime(2026, 12, 26, 18, 0, tzinfo=timezone.utc)
            ),
            ("2026-12-26", "evening"),
        )
        self.assertIsNone(
            reengagement.due_delivery_slot(
                datetime(2026, 12, 26, 22, 1, tzinfo=timezone.utc)
            )
        )


if __name__ == "__main__":
    unittest.main()
