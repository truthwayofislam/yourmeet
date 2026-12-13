import json
import os
import secrets
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

from database import USER_COLS
from routers import profiles
from swipe_quota import install_quota_triggers, utc_day


class SocialEndpointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            """
            CREATE TABLE matches (
                id INTEGER PRIMARY KEY,
                user1_id INTEGER NOT NULL,
                user2_id INTEGER NOT NULL
            );
            CREATE TABLE chat_sessions (
                id INTEGER PRIMARY KEY,
                user1_id INTEGER NOT NULL,
                user2_id INTEGER NOT NULL,
                is_active INTEGER NOT NULL
            );
            CREATE TABLE user_blocks (
                blocker_id INTEGER NOT NULL,
                blocked_id INTEGER NOT NULL,
                UNIQUE(blocker_id, blocked_id)
            );
            CREATE TABLE likes (
                id INTEGER PRIMARY KEY,
                from_user INTEGER NOT NULL,
                to_user INTEGER NOT NULL,
                is_super INTEGER DEFAULT 0,
                quota_exempt INTEGER DEFAULT 0
            );
            CREATE TABLE skips (
                user_id INTEGER NOT NULL,
                skipped_id INTEGER NOT NULL,
                skip_event_id TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, skipped_id)
            );
            CREATE TABLE user_views (
                id INTEGER PRIMARY KEY,
                viewer_id INTEGER NOT NULL,
                viewed_id INTEGER NOT NULL
            );
            INSERT INTO matches VALUES (10, 1, 2);
            INSERT INTO chat_sessions VALUES (20, 1, 2, 1);
            INSERT INTO chat_sessions VALUES (21, 1, 3, 1);
            """
        )
        user_columns = []
        for column in USER_COLS:
            column_type = (
                "INTEGER"
                if column in {
                    "id", "age", "is_premium", "is_approved", "is_verified",
                    "is_rejected", "is_blocked", "is_admin", "profile_views",
                    "daily_swipes", "swipe_bonus_remaining", "super_likes_left",
                }
                else "REAL" if column in {"lat", "lng"}
                else "TEXT"
            )
            user_columns.append(f"{column} {column_type}")
        self.db.execute(f"CREATE TABLE users ({', '.join(user_columns)})")
        self.add_user(1, is_premium=1)
        self.add_user(2)
        self.add_user(3, is_blocked=1)
        self.add_user(4, is_approved=0)
        self.add_user(5, age=17)
        self.add_user(6, mystery_until="2099-01-01 00:00:00")
        install_quota_triggers(self.db)
        self.db.executemany(
            "INSERT INTO likes (from_user,to_user,quota_exempt) VALUES (?,1,1)",
            [(2,), (3,), (4,), (5,), (6,)],
        )
        self.db.execute("INSERT INTO user_blocks (blocker_id,blocked_id) VALUES (3,1)")
        self.db.commit()
        self.user = SimpleNamespace(id=1, telegram_id="tg-1", is_premium=True)

    def add_user(
        self,
        user_id,
        age=25,
        is_premium=0,
        is_approved=1,
        is_blocked=0,
        is_rejected=0,
        mystery_until="",
    ):
        values = {column: "" for column in USER_COLS}
        values.update(
            {
                "id": user_id,
                "name": f"User {user_id}",
                "age": age,
                "telegram_id": f"tg-{user_id}",
                "is_premium": is_premium,
                "is_approved": is_approved,
                "is_blocked": is_blocked,
                "is_rejected": is_rejected,
                "profile_views": 0,
                "daily_swipes": 10,
                "swipe_bonus_remaining": 0,
                "swipes_reset_date": utc_day(),
                "super_likes_left": 1,
                "mystery_until": mystery_until,
                "photo": f"photo-{user_id}",
                "photos": json.dumps([f"photo-{user_id}"]),
                "interests": "[]",
            }
        )
        columns = ", ".join(USER_COLS)
        placeholders = ", ".join("?" for _ in USER_COLS)
        self.db.execute(
            f"INSERT INTO users ({columns}) VALUES ({placeholders})",
            tuple(values[column] for column in USER_COLS),
        )

    def tearDown(self):
        self.db.close()

    async def test_unmatch_closes_only_the_chat_for_that_pair(self):
        with patch.object(profiles.ratelimit, "allow", return_value=True):
            response = await profiles.unmatch(10, self.db, self.user)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.db.execute("SELECT id FROM matches").fetchone())
        self.assertEqual(
            self.db.execute(
                "SELECT id, is_active FROM chat_sessions ORDER BY id"
            ).fetchall(),
            [(20, 0), (21, 1)],
        )

    async def test_block_closes_the_existing_chat_for_that_pair(self):
        with (
            patch.object(profiles.ratelimit, "allow", return_value=True),
            patch.object(profiles, "log_audit"),
        ):
            response = await profiles.block_user(2, self.db, self.user)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.db.execute(
                "SELECT id, is_active FROM chat_sessions ORDER BY id"
            ).fetchall(),
            [(20, 0), (21, 1)],
        )
        self.assertEqual(
            self.db.execute("SELECT blocker_id, blocked_id FROM user_blocks").fetchall(),
            [(3, 1), (1, 2)],
        )

    async def test_who_liked_you_hides_unavailable_and_blocked_likers(self):
        response = await profiles.who_liked_you(self.db, self.user)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [user["id"] for user in json.loads(response.body)["users"]],
            [2, 6],
        )
        self.assertEqual(json.loads(response.body)["users"][1]["photo"], "")

    async def test_profile_api_hides_photos_in_mystery_mode(self):
        response = await profiles.view_profile(
            6, None, self.db, self.user
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["photos"], [])

    async def test_web_skip_uses_shared_quota_and_duplicate_is_free(self):
        user = SimpleNamespace(id=2, telegram_id="tg-2", is_premium=False)
        with patch.object(profiles.ratelimit, "allow", return_value=True):
            first = await profiles.skip_user(6, self.db, user)
            duplicate = await profiles.skip_user(6, self.db, user)

        self.assertEqual(json.loads(first.body)["remaining"], 9)
        self.assertFalse(json.loads(first.body)["duplicate"])
        self.assertTrue(json.loads(duplicate.body)["duplicate"])
        self.assertEqual(
            self.db.execute(
                "SELECT daily_swipes FROM users WHERE id=2"
            ).fetchone()[0],
            9,
        )

    async def test_profile_endpoint_does_not_expose_blocked_user(self):
        self.db.execute("DELETE FROM user_blocks WHERE blocker_id=3 AND blocked_id=1")
        with patch.object(profiles.ratelimit, "allow", return_value=True):
            response = await profiles.view_profile(3, None, self.db, self.user)

        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
