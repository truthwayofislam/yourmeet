import os
import secrets
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

from routers import chat


class ChatLoopGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            """
            CREATE TABLE chat_sessions (
                id INTEGER PRIMARY KEY,
                user1_tg_id TEXT NOT NULL,
                user2_tg_id TEXT NOT NULL,
                expires_at TEXT,
                is_premium_chat INTEGER DEFAULT 1,
                is_active INTEGER DEFAULT 1,
                loop_paused INTEGER DEFAULT 0,
                loop_pause_notified INTEGER DEFAULT 0,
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
                (id,user1_tg_id,user2_tg_id) VALUES (10,'100','200');
            """
        )

    def tearDown(self):
        self.db.close()

    def add_alternating_messages(self, count, repeated=False):
        messages = []
        for index in range(count):
            sender = "100" if index % 2 == 0 else "200"
            message = f"same-{sender}" if repeated else f"message-{index}"
            messages.append((10, sender, message))
        self.db.executemany(
            "INSERT INTO chat_messages (session_id,sender_tg_id,message) "
            "VALUES (?,?,?)",
            messages,
        )
        self.db.commit()

    def test_detects_reciprocal_repetition_but_not_fast_distinct_chat(self):
        self.add_alternating_messages(7, repeated=True)
        self.assertEqual(
            chat._detect_session_loop(self.db, 10, "200", "same-200"),
            "reciprocal_loop",
        )
        self.db.execute("DELETE FROM chat_messages")
        self.add_alternating_messages(7)
        self.assertIsNone(
            chat._detect_session_loop(self.db, 10, "200", "message-7")
        )

    def test_detects_abnormal_session_wide_burst(self):
        self.add_alternating_messages(49)
        self.assertEqual(
            chat._detect_session_loop(self.db, 10, "200", "message-49"),
            "burst",
        )

    async def test_forward_pauses_session_and_notifies_once(self):
        self.add_alternating_messages(7, repeated=True)
        with patch.object(
            chat, "_notify_loop_pause", new_callable=AsyncMock
        ) as notify:
            result = await chat.forward_message("200", "same-200", self.db)
            again = await chat.forward_message("200", "another message", self.db)

        self.assertEqual(result, "loop_paused")
        self.assertEqual(again, "loop_paused")
        self.assertEqual(
            self.db.execute(
                "SELECT loop_paused,loop_pause_notified,is_active "
                "FROM chat_sessions WHERE id=10"
            ).fetchone(),
            (1, 1, 1),
        )
        self.assertEqual(notify.await_count, 1)
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM chat_messages WHERE session_id=10"
            ).fetchone()[0],
            7,
        )

    async def test_free_chat_with_missing_expiry_is_closed(self):
        self.db.execute(
            "UPDATE chat_sessions SET is_premium_chat=0,expires_at=NULL WHERE id=10"
        )
        self.db.commit()

        with patch(
            "routers.chat._notify_chat_end", new_callable=AsyncMock
        ) as notify:
            result = await chat.forward_message("100", "hello", self.db)

        self.assertFalse(result)
        self.assertEqual(
            self.db.execute(
                "SELECT is_active FROM chat_sessions WHERE id=10"
            ).fetchone()[0],
            0,
        )
        notify.assert_any_await("100", 10)
        notify.assert_any_await("200", 10)

    async def test_chat_history_reports_database_errors_instead_of_empty_history(self):
        class FailingDatabase:
            def execute(self, *_args, **_kwargs):
                raise sqlite3.OperationalError("database unavailable")

        response = await chat.chat_history(
            10,
            db=FailingDatabase(),
            current_user=SimpleNamespace(id=100, is_premium=True),
        )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.body,
            b'{"error":"chat_history_unavailable"}',
        )


if __name__ == "__main__":
    unittest.main()
