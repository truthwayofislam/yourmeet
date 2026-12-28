import os
import secrets
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

import bot
import database as database_module
from product import TERMS_VERSION
from routers import chat as chat_router
from random_letters import (
    MAX_RANDOM_LETTER_LENGTH,
    complete_random_letter,
    reserve_random_letter,
    set_recipient_opt_in,
)


class RandomLetterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                name TEXT,
                age INTEGER,
                telegram_id TEXT,
                is_approved INTEGER,
                is_blocked INTEGER,
                is_rejected INTEGER,
                terms_accepted INTEGER,
                terms_version INTEGER,
                random_letters_opt_in INTEGER DEFAULT 0,
                is_premium INTEGER DEFAULT 0,
                premium_until TEXT DEFAULT ''
            );
            CREATE TABLE user_blocks (blocker_id INTEGER, blocked_id INTEGER);
            CREATE TABLE reports (
                reporter_id INTEGER, reported_id INTEGER, reason TEXT
            );
            CREATE TABLE random_letters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER NOT NULL,
                recipient_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                delivery_date TEXT NOT NULL,
                recipient_slot INTEGER NOT NULL DEFAULT 1 CHECK (recipient_slot=1),
                sender_slot INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT DEFAULT (datetime('now')),
                sent_at TEXT DEFAULT '',
                CHECK (sender_slot BETWEEN 1 AND 3)
            );
            CREATE UNIQUE INDEX idx_test_random_letter_recipient_date
                ON random_letters(recipient_id, delivery_date)
                WHERE status IN ('pending','sent');
            CREATE UNIQUE INDEX idx_test_random_letter_sender_slot
                ON random_letters(sender_id, delivery_date, sender_slot)
                WHERE status IN ('pending','sent');
            """
        )
        self.delivery_date = "2026-12-28"
        self.add_user(1, "sender", opted_in=False)
        self.add_user(2, "recipient", opted_in=True)

    def tearDown(self):
        self.db.close()

    def add_user(
        self,
        user_id,
        telegram_id,
        *,
        age=25,
        opted_in=False,
        approved=True,
        blocked=False,
        rejected=False,
        terms=True,
        premium=False,
    ):
        self.db.execute(
            """INSERT INTO users
               (id,name,age,telegram_id,is_approved,is_blocked,is_rejected,
                terms_accepted,terms_version,random_letters_opt_in,
                is_premium,premium_until)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                user_id,
                f"User {user_id}",
                age,
                telegram_id,
                int(approved),
                int(blocked),
                int(rejected),
                int(terms),
                TERMS_VERSION if terms else 0,
                int(opted_in),
                int(premium),
                "2099-01-01 00:00:00" if premium else "",
            ),
        )

    def test_only_approved_opted_in_adults_receive_and_blocked_pairs_are_skipped(self):
        self.add_user(3, "not-opted-in", opted_in=False)
        self.add_user(4, "underage", age=17, opted_in=True)
        self.add_user(5, "blocked", opted_in=True)
        self.add_user(12, "not-approved", opted_in=True, approved=False)
        self.add_user(13, "rejected", opted_in=True, rejected=True)
        self.add_user(14, "old-terms", opted_in=True, terms=False)
        self.add_user(11, "reported", opted_in=True)
        self.db.execute("INSERT INTO user_blocks VALUES (1,5)")
        self.db.execute("INSERT INTO reports VALUES (1,11,'spam')")

        result, reservation = reserve_random_letter(
            self.db,
            1,
            "A kind thought for your day.",
            self.delivery_date,
        )

        self.assertEqual(result, "reserved")
        self.assertEqual(reservation["recipient_id"], 2)
        self.assertEqual(reservation["telegram_id"], "recipient")
        self.assertEqual(
            self.db.execute(
                "SELECT message FROM random_letters WHERE id=?",
                (reservation["letter_id"],),
            ).fetchone()[0],
            "",
        )
        complete_random_letter(self.db, reservation["letter_id"], sent=True)
        self.assertEqual(
            self.db.execute(
                "SELECT message,status FROM random_letters WHERE id=?",
                (reservation["letter_id"],),
            ).fetchone(),
            ("", "sent"),
        )

    def test_letter_length_and_contact_details_are_validated(self):
        accepted = "a" * MAX_RANDOM_LETTER_LENGTH
        self.assertEqual(
            reserve_random_letter(self.db, 1, accepted, self.delivery_date)[0],
            "reserved",
        )

        self.db.execute("DELETE FROM random_letters")
        self.assertEqual(
            reserve_random_letter(
                self.db, 1, accepted + "a", self.delivery_date
            )[0],
            "too_long",
        )
        self.assertEqual(
            reserve_random_letter(
                self.db, 1, "Message me at @sampleuser", self.delivery_date
            )[0],
            "contact_info",
        )

    def test_sender_daily_limit_and_recipient_daily_cap_are_enforced(self):
        result, reservation = reserve_random_letter(
            self.db, 1, "Hello there", self.delivery_date
        )
        self.assertEqual(result, "reserved")
        complete_random_letter(self.db, reservation["letter_id"], sent=True)
        self.assertEqual(
            reserve_random_letter(
                self.db, 1, "Second note", self.delivery_date
            )[0],
            "daily_limit",
        )

        self.db.execute(
            "UPDATE random_letters SET status='failed' WHERE recipient_id=2"
        )
        self.add_user(6, "sender-2")
        self.add_user(7, "sender-3")
        result, second_reservation = reserve_random_letter(
            self.db, 6, "Another hello", self.delivery_date
        )
        self.assertEqual(result, "reserved")
        complete_random_letter(self.db, second_reservation["letter_id"], sent=True)
        self.assertEqual(
            reserve_random_letter(self.db, 7, "One more hello", self.delivery_date)[0],
            "no_recipient",
        )

    def test_premium_sender_can_send_three_different_letters_per_day(self):
        self.db.execute(
            "UPDATE users SET is_premium=1,premium_until='2099-01-01 00:00:00' "
            "WHERE id=1"
        )
        for recipient_id in (20, 21, 22, 23):
            self.add_user(
                recipient_id,
                f"recipient-{recipient_id}",
                opted_in=True,
            )

        received_ids = []
        for content in ("First note", "Second note", "Third note"):
            result, reservation = reserve_random_letter(
                self.db, 1, content, self.delivery_date
            )
            self.assertEqual(result, "reserved")
            received_ids.append(reservation["recipient_id"])
            complete_random_letter(self.db, reservation["letter_id"], sent=True)

        self.assertEqual(len(set(received_ids)), 3)
        self.assertEqual(
            reserve_random_letter(
                self.db, 1, "Fourth note", self.delivery_date
            )[0],
            "daily_limit",
        )

    def test_opt_in_requires_approved_adult_with_current_terms(self):
        self.add_user(10, "new-user", age=17, opted_in=False)
        self.assertEqual(set_recipient_opt_in(self.db, 10, True), "profile_unavailable")
        self.assertEqual(set_recipient_opt_in(self.db, 2, True), "enabled")
        self.assertEqual(
            self.db.execute(
                "SELECT random_letters_opt_in FROM users WHERE id=2"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(set_recipient_opt_in(self.db, 2, False), "disabled")

    def test_database_init_erases_letter_bodies_from_older_schema(self):
        legacy_db = sqlite3.connect(":memory:")
        legacy_db.execute(
            """CREATE TABLE random_letters (
                id INTEGER PRIMARY KEY,
                sender_id INTEGER NOT NULL,
                recipient_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                delivery_date TEXT NOT NULL,
                recipient_slot INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'sent',
                created_at TEXT DEFAULT (datetime('now')),
                sent_at TEXT DEFAULT ''
            )"""
        )
        legacy_db.execute(
            """INSERT INTO random_letters
               (sender_id,recipient_id,message,delivery_date)
               VALUES (1,2,'old private letter','2026-12-28')"""
        )
        try:
            with patch.object(database_module, "get_conn", return_value=legacy_db):
                database_module.init_db()
            self.assertEqual(
                legacy_db.execute(
                    "SELECT message FROM random_letters"
                ).fetchone()[0],
                "",
            )
        finally:
            legacy_db.close()

    async def test_command_delivers_anonymous_note_and_report_button(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "letters.db"
            with sqlite3.connect(db_path) as db:
                db.executescript(
                    """
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY,
                        name TEXT DEFAULT '',
                        language TEXT DEFAULT 'en',
                        age INTEGER,
                        telegram_id TEXT,
                        is_approved INTEGER,
                        is_blocked INTEGER,
                        is_rejected INTEGER,
                        terms_accepted INTEGER,
                        terms_version INTEGER,
                        random_letters_opt_in INTEGER,
                        is_premium INTEGER DEFAULT 0,
                        premium_until TEXT DEFAULT ''
                    );
                    CREATE TABLE user_blocks (blocker_id INTEGER, blocked_id INTEGER);
                    CREATE TABLE reports (
                        reporter_id INTEGER, reported_id INTEGER, reason TEXT
                    );
                    CREATE TABLE random_letters (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        sender_id INTEGER NOT NULL,
                        recipient_id INTEGER NOT NULL,
                        message TEXT NOT NULL,
                        delivery_date TEXT NOT NULL,
                        recipient_slot INTEGER NOT NULL DEFAULT 1,
                        sender_slot INTEGER NOT NULL DEFAULT 1,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT DEFAULT (datetime('now')),
                        sent_at TEXT DEFAULT ''
                    );
                    CREATE TABLE chat_sessions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user1_id INTEGER NOT NULL,
                        user2_id INTEGER NOT NULL,
                        user1_tg_id TEXT NOT NULL,
                        user2_tg_id TEXT NOT NULL,
                        is_premium_chat INTEGER DEFAULT 0,
                        expires_at TEXT,
                        is_active INTEGER DEFAULT 1,
                        extension_notified INTEGER DEFAULT 0,
                        random_letter_id INTEGER DEFAULT 0,
                        created_at TEXT DEFAULT (datetime('now'))
                    );
                    CREATE UNIQUE INDEX idx_test_random_letter_recipient_date
                        ON random_letters(recipient_id, delivery_date)
                        WHERE status IN ('pending','sent');
                    CREATE UNIQUE INDEX idx_test_random_letter_sender_slot
                        ON random_letters(sender_id, delivery_date,sender_slot)
                        WHERE status IN ('pending','sent');
                    """
                )
                db.executemany(
                    "INSERT INTO users "
                    "(id,age,telegram_id,is_approved,is_blocked,is_rejected,"
                    "terms_accepted,terms_version,random_letters_opt_in,"
                    "is_premium,premium_until) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (1, 25, "sender", 1, 0, 0, 1, TERMS_VERSION, 0, 0, ""),
                        (2, 25, "recipient", 1, 0, 0, 1, TERMS_VERSION, 1, 0, ""),
                    ],
                )

            message = SimpleNamespace(
                text="/letter\nA small kind thought",
                delete=AsyncMock(),
            )
            chat = SimpleNamespace(
                id=100,
                send_message=AsyncMock(),
            )
            update = SimpleNamespace(
                message=message,
                effective_user=SimpleNamespace(id=100),
                effective_chat=chat,
            )
            telegram_bot = SimpleNamespace(send_message=AsyncMock())
            context = SimpleNamespace(bot=telegram_bot)

            with (
                patch.object(
                    bot, "_get_user", return_value=SimpleNamespace(id=1)
                ),
                patch("database.get_conn", side_effect=lambda: sqlite3.connect(db_path)),
            ):
                await bot.cmd_letter(update, context)

            message.delete.assert_awaited_once()
            telegram_bot.send_message.assert_awaited_once()
            delivery = telegram_bot.send_message.await_args.kwargs
            self.assertEqual(delivery["chat_id"], "recipient")
            self.assertIn("A small kind thought", delivery["text"])
            self.assertIsNone(delivery["parse_mode"])
            buttons = delivery["reply_markup"].inline_keyboard
            self.assertEqual(buttons[0][0].text, "💬 Start 1-minute chat")
            self.assertTrue(buttons[0][0].callback_data.startswith("letterchat:"))
            self.assertEqual(buttons[1][0].text, "⚠️ Report letter")
            self.assertTrue(buttons[1][0].callback_data.startswith("letterreport:"))
            chat.send_message.assert_awaited_once_with(
                "Your anonymous letter was sent to a random opted-in member."
            )
            with sqlite3.connect(db_path) as db:
                stored = db.execute(
                    "SELECT status,message FROM random_letters"
                ).fetchone()
            self.assertEqual(stored, ("sent", ""))

    async def test_letter_is_not_sent_when_original_message_cannot_be_deleted(self):
        message = SimpleNamespace(
            text="/letter A private thought",
            delete=AsyncMock(side_effect=RuntimeError("delete failed")),
        )
        chat = SimpleNamespace(send_message=AsyncMock())
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=100),
            effective_chat=chat,
        )
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))

        with (
            patch.object(bot, "_get_user", return_value=SimpleNamespace(id=1)),
            patch("database.get_conn") as get_conn,
        ):
            await bot.cmd_letter(update, context)

        get_conn.assert_not_called()
        context.bot.send_message.assert_not_awaited()
        chat.send_message.assert_awaited_once()
        self.assertIn("was not sent", chat.send_message.await_args.args[0])

    async def test_letter_recipient_can_start_a_one_minute_chat(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "letter-chat.db"
            with sqlite3.connect(db_path) as db:
                db.executescript(
                    """
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY,
                        name TEXT,
                        language TEXT,
                        age INTEGER,
                        telegram_id TEXT,
                        is_approved INTEGER,
                        is_blocked INTEGER,
                        is_rejected INTEGER,
                        terms_accepted INTEGER,
                        terms_version INTEGER,
                        random_letters_opt_in INTEGER
                    );
                    CREATE TABLE user_blocks (blocker_id INTEGER, blocked_id INTEGER);
                    CREATE TABLE reports (
                        reporter_id INTEGER, reported_id INTEGER, reason TEXT
                    );
                    CREATE TABLE random_letters (
                        id INTEGER PRIMARY KEY,
                        sender_id INTEGER,
                        recipient_id INTEGER,
                        status TEXT
                    );
                    CREATE TABLE chat_sessions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user1_id INTEGER NOT NULL,
                        user2_id INTEGER NOT NULL,
                        user1_tg_id TEXT NOT NULL,
                        user2_tg_id TEXT NOT NULL,
                        is_premium_chat INTEGER DEFAULT 0,
                        expires_at TEXT,
                        is_active INTEGER DEFAULT 1,
                        extension_notified INTEGER DEFAULT 0,
                        random_letter_id INTEGER DEFAULT 0
                    );
                    CREATE UNIQUE INDEX idx_test_chat_session_letter
                        ON chat_sessions(random_letter_id)
                        WHERE random_letter_id>0;
                    INSERT INTO random_letters VALUES (10,1,2,'sent');
                    """
                )
                db.executemany(
                    """INSERT INTO users VALUES
                       (?,?,?,?,?,?,?,?,?,?,?)""",
                    [
                        (1, "Sender", "en", 25, "sender-tg", 1, 0, 0, 1, TERMS_VERSION, 0),
                        (2, "Receiver", "fr", 25, "receiver-tg", 1, 0, 0, 1, TERMS_VERSION, 1),
                    ],
                )

            query = SimpleNamespace(
                data="letterchat:10",
                answer=AsyncMock(),
                edit_message_reply_markup=AsyncMock(),
            )
            update = SimpleNamespace(
                callback_query=query,
                effective_user=SimpleNamespace(id=202),
            )
            with (
                patch.object(
                    bot, "_get_user", return_value=SimpleNamespace(id=2)
                ),
                patch(
                    "database.get_conn",
                    side_effect=lambda: sqlite3.connect(db_path),
                ),
                patch.object(
                    chat_router,
                    "_notify_chat_start",
                    new_callable=AsyncMock,
                ) as notify,
            ):
                await bot.cb_start_random_letter_chat(
                    update,
                    SimpleNamespace(),
                )

            query.answer.assert_awaited_once_with(
                "One-minute anonymous chat started."
            )
            self.assertEqual(notify.await_count, 2)
            with sqlite3.connect(db_path) as db:
                session = db.execute(
                    """SELECT user1_id,user2_id,user1_tg_id,user2_tg_id,
                              is_premium_chat,random_letter_id,expires_at
                       FROM chat_sessions"""
                ).fetchone()
            self.assertEqual(
                session[:6],
                (1, 2, "sender-tg", "receiver-tg", 0, 10),
            )
            remaining = (
                datetime.strptime(session[6], "%Y-%m-%d %H:%M:%S")
                - datetime.utcnow()
            ).total_seconds()
            self.assertGreater(remaining, 55)
            self.assertLessEqual(remaining, 60)
            query.answer.reset_mock()
            with (
                patch.object(
                    bot, "_get_user", return_value=SimpleNamespace(id=2)
                ),
                patch(
                    "database.get_conn",
                    side_effect=lambda: sqlite3.connect(db_path),
                ),
                patch.object(
                    chat_router,
                    "_notify_chat_start",
                    new_callable=AsyncMock,
                ) as duplicate_notify,
            ):
                await bot.cb_start_random_letter_chat(update, SimpleNamespace())
            query.answer.assert_awaited_once()
            duplicate_notify.assert_not_awaited()
            with sqlite3.connect(db_path) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0],
                    1,
                )


if __name__ == "__main__":
    unittest.main()
