import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import database
from database import USER_COLS, User
from intro_messages import validate_intro_message


class DatabaseWrapper:
    _use_turso = False

    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        user_columns = []
        integer_columns = {
            "id", "age", "is_premium", "is_approved", "is_verified",
            "is_rejected", "is_blocked", "is_admin", "daily_swipes",
            "swipe_bonus_remaining", "super_likes_left", "referral_count",
            "terms_accepted", "setup_msg_id", "min_age", "max_age",
            "max_distance", "profile_views", "guardian_consented",
            "terms_version", "profile_video_duration",
        }
        for column in USER_COLS:
            column_type = (
                "INTEGER PRIMARY KEY"
                if column == "id"
                else "INTEGER" if column in integer_columns else "TEXT"
            )
            user_columns.append(f"{column} {column_type}")
        self.connection.execute(
            f"CREATE TABLE users ({', '.join(user_columns)})"
        )
        self.connection.executescript(
            """
            CREATE TABLE likes (
                id INTEGER PRIMARY KEY,
                from_user INTEGER NOT NULL,
                to_user INTEGER NOT NULL,
                is_super INTEGER DEFAULT 0,
                quota_exempt INTEGER DEFAULT 0
            );
            CREATE UNIQUE INDEX idx_test_like_pair ON likes(from_user,to_user);
            CREATE TABLE matches (
                id INTEGER PRIMARY KEY,
                user1_id INTEGER NOT NULL,
                user2_id INTEGER NOT NULL
            );
            CREATE TABLE user_blocks (
                blocker_id INTEGER NOT NULL,
                blocked_id INTEGER NOT NULL
            );
            CREATE TABLE intro_messages (
                id INTEGER PRIMARY KEY,
                from_user INTEGER NOT NULL,
                to_user INTEGER NOT NULL,
                message TEXT NOT NULL,
                UNIQUE(from_user,to_user)
            );
            """
        )
        database.install_intro_message_triggers(self)

    def execute(self, sql, params=()):
        try:
            return self.connection.execute(sql, params)
        except sqlite3.IntegrityError as exc:
            raise database.DuplicateError(str(exc)) from exc

    def begin(self):
        self.connection.execute("BEGIN IMMEDIATE")

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        pass

    def add_user(self, user_id, gender, interested_in, *, premium=False):
        values = {column: "" for column in USER_COLS}
        values.update({
            "id": user_id,
            "name": f"User {user_id}",
            "age": 28,
            "gender": gender,
            "interested_in": interested_in,
            "telegram_id": f"tg-{user_id}",
            "is_premium": int(premium),
            "is_approved": 1,
            "is_blocked": 0,
            "is_rejected": 0,
            "daily_swipes": 10,
            "swipe_bonus_remaining": 0,
            "min_age": 18,
            "max_age": 0,
        })
        columns = ", ".join(USER_COLS)
        placeholders = ",".join("?" for _ in USER_COLS)
        self.execute(
            f"INSERT INTO users ({columns}) VALUES ({placeholders})",
            tuple(values[column] for column in USER_COLS),
        )
        self.commit()


class IntroValidationTests(unittest.TestCase):
    def test_short_greetings_are_allowed_and_bounded(self):
        self.assertIsNone(validate_intro_message("Hi"))
        self.assertIsNone(validate_intro_message("🙂" * 40))
        self.assertEqual(validate_intro_message("🙂" * 41), "too_long")
        self.assertEqual(validate_intro_message("  "), "empty")

    def test_contact_bypass_patterns_are_rejected(self):
        for text in (
            "@somebody",
            "https://example.com",
            "hello example.com",
            "hello example.xyz",
            "call 123-456-7890",
            "name at mail dot com",
            "n a m e at m a i l dot c o m",
            "name 🙂 at mail 🙂 dot com",
            "nаme at gmaіl dot com",
            "name(at)mail(dot)com",
            "telegram:somebody",
            "t e l e g r a m: a b c 1 2 3",
            "my username is abc123",
            "a b c 1 2 3",
            "e x a m p l e . c o m",
            "example🙂dot🙂com",
            "moc tod elpmaxe",
            "tеlеgram:abc",
            "t\u0338e\u0338l\u0338e\u0338gram:abc",
            "１２３４５６７",
            "١٢٣٤٥٦٧",
            "@\u200bhandle",
        ):
            with self.subTest(text=text):
                self.assertEqual(validate_intro_message(text), "contact_info")

    def test_normal_multilingual_greetings_are_not_rejected(self):
        self.assertIsNone(validate_intro_message("Hope we meet soon!"))
        self.assertIsNone(validate_intro_message("नमस्ते, कैसे हो?"))
        self.assertIsNone(validate_intro_message("你好，很高兴认识你"))


class IntroLikeTransactionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = DatabaseWrapper()
        self.db.add_user(1, "man", '["woman"]', premium=True)
        self.db.add_user(2, "woman", '["man"]', premium=True)
        self.notify_intro_message = bot._notify_intro_message
        self.patches = [
            patch("database.get_conn", return_value=self.db),
            patch("bot._invalidate_interaction_cache"),
            patch("bot._notify_intro_message", new_callable=AsyncMock),
            patch("main.bot_app", None),
        ]
        for active_patch in self.patches:
            active_patch.start()

    def tearDown(self):
        for active_patch in reversed(self.patches):
            active_patch.stop()
        self.db.connection.close()

    async def test_intro_and_like_are_atomically_one_time_per_pair(self):
        sender = database.row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )
        result = await bot._do_like(
            sender, 2, is_super=False, intro_message="Hello!"
        )
        self.assertEqual(result, "sent")
        self.assertEqual(
            self.db.execute(
                "SELECT message FROM intro_messages WHERE from_user=1 AND to_user=2"
            ).fetchone()[0],
            "Hello!",
        )
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM likes WHERE from_user=1 AND to_user=2"
            ).fetchone()[0],
            1,
        )

        result = await bot._do_like(
            sender, 2, is_super=False, intro_message="Again"
        )
        self.assertEqual(result, "already_sent")
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM intro_messages WHERE from_user=1 AND to_user=2"
            ).fetchone()[0],
            1,
        )

    async def test_mutual_like_creates_match_and_opens_chat_flow(self):
        self.db.execute(
            "INSERT INTO likes (from_user,to_user) VALUES (2,1)"
        )
        self.db.commit()
        sender = database.row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )
        with patch(
            "routers.chat._start_chat_session", new_callable=AsyncMock
        ) as start_chat:
            result = await bot._do_like(
                sender, 2, is_super=False, intro_message="Hi there"
            )
        self.assertEqual(result, "matched")
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM matches").fetchone()[0], 1
        )
        start_chat.assert_awaited_once()

    async def test_block_and_quota_boundaries_prevent_any_intro_write(self):
        sender = database.row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )
        self.db.execute(
            "INSERT INTO user_blocks (blocker_id,blocked_id) VALUES (2,1)"
        )
        self.db.commit()
        blocked = await bot._do_like(
            sender, 2, is_super=False, intro_message="Hi"
        )
        self.assertEqual(blocked, "unavailable")
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM likes").fetchone()[0], 0
        )
        self.db.execute("DELETE FROM user_blocks")
        self.db.commit()

        sender._data["is_premium"] = 0
        with patch("swipe_quota.can_like", return_value=False):
            quota = await bot._do_like(
                sender, 2, is_super=False, intro_message="Hi"
            )
        self.assertEqual(quota, "quota_exhausted")
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM intro_messages").fetchone()[0],
            0,
        )

    async def test_invalid_intro_does_not_open_database_or_record_like(self):
        with patch("database.get_conn", side_effect=AssertionError):
            result = await bot._do_like(
                SimpleNamespace(id=1), 2, False,
                intro_message="contact: @handle",
            )
        self.assertEqual(result, "invalid_message")

    async def test_intro_notification_rechecks_blocks_and_obeys_mystery_media_privacy(self):
        target = SimpleNamespace(
            id=2,
            telegram_id="tg-2",
            is_blocked=False,
        )
        liker = SimpleNamespace(
            id=1,
            mystery_until="2999-01-01 00:00:00",
            photo="private-photo",
            profile_video="private-video",
        )
        with (
            patch("bot.is_known_blocked_recipient", return_value=False),
            patch("main.bot_app", SimpleNamespace(bot=object())),
            patch("bot._send_liker_profile", new_callable=AsyncMock) as send,
        ):
            delivered = await self.notify_intro_message(
                target, liker, "Hello"
            )
        self.assertTrue(delivered)
        self.assertEqual(liker.photo, "")
        self.assertEqual(liker.profile_video, "")
        send.assert_awaited_once()

        self.db.execute(
            "INSERT INTO user_blocks (blocker_id,blocked_id) VALUES (2,1)"
        )
        self.db.commit()
        with (
            patch("bot.is_known_blocked_recipient", return_value=False),
            patch("main.bot_app", SimpleNamespace(bot=object())),
            patch("bot._send_liker_profile", new_callable=AsyncMock) as send,
        ):
            delivered = await self.notify_intro_message(
                target, liker, "Hello"
            )
        self.assertFalse(delivered)
        send.assert_not_awaited()

    async def test_database_trigger_keeps_intro_and_like_atomic_at_quota_boundary(self):
        self.db.execute(
            "UPDATE users SET is_premium=0,daily_swipes=0 WHERE id=1"
        )
        self.db.commit()
        with self.assertRaises(database.DuplicateError):
            self.db.execute(
                """INSERT INTO intro_messages (from_user,to_user,message)
                   VALUES (1,2,'Hi')"""
            )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM intro_messages").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM likes").fetchone()[0],
            0,
        )


if __name__ == "__main__":
    unittest.main()
