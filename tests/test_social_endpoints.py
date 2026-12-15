import json
import os
import secrets
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

import database
from database import USER_COLS
from routers import profiles
from swipe_quota import install_quota_triggers, utc_day


class TransactionalConnection:
    def __init__(
        self, connection, fail_begin=False, fail_alter=False, fail_sql=None
    ):
        self.connection = connection
        self.fail_begin = fail_begin
        self.fail_alter = fail_alter
        self.fail_sql = fail_sql

    def execute(self, *args, **kwargs):
        if self.fail_sql and self.fail_sql in args[0]:
            raise sqlite3.OperationalError("disk I/O failure")
        if self.fail_alter and args[0].startswith(
            "ALTER TABLE users ADD COLUMN mystery_until"
        ):
            raise sqlite3.OperationalError("disk I/O failure")
        return self.connection.execute(*args, **kwargs)

    def begin(self):
        if self.fail_begin:
            raise RuntimeError("private database detail")
        self.connection.execute("BEGIN IMMEDIATE")

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        self.connection.close()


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
            CREATE TABLE reports (
                id INTEGER PRIMARY KEY,
                reporter_id INTEGER NOT NULL,
                reported_id INTEGER NOT NULL,
                reason TEXT,
                UNIQUE(reporter_id, reported_id)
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

    async def test_invalid_filters_do_not_overwrite_saved_values(self):
        self.db.execute(
            "UPDATE users SET min_age=25,max_age=35,max_distance=50 WHERE id=1"
        )
        self.db.commit()
        with patch.object(profiles.ratelimit, "allow", return_value=True):
            invalid_age = await profiles.set_filters(
                SimpleNamespace(json=AsyncMock(return_value={
                    "min_age": 0, "max_age": 17, "max_distance": 10,
                })),
                self.db,
                self.user,
            )
            malformed = await profiles.set_filters(
                SimpleNamespace(json=AsyncMock(side_effect=ValueError("invalid"))),
                self.db,
                self.user,
            )

        self.assertEqual(invalid_age.status_code, 422)
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(
            self.db.execute(
                "SELECT min_age,max_age,max_distance FROM users WHERE id=1"
            ).fetchone(),
            ("25", "35", "50"),
        )

    async def test_report_is_idempotent_and_database_failure_is_not_success_shaped(self):
        request = SimpleNamespace(
            json=AsyncMock(return_value={"reason": "spam"})
        )
        with (
            patch.object(profiles.ratelimit, "allow", return_value=True),
            patch.object(profiles, "log_audit"),
        ):
            first = await profiles.report_user(
                2, request, TransactionalConnection(self.db), self.user
            )
            duplicate = await profiles.report_user(
                2, request, TransactionalConnection(self.db), self.user
            )
            failed = await profiles.report_user(
                2,
                request,
                TransactionalConnection(self.db, fail_begin=True),
                self.user,
            )

        self.assertEqual(json.loads(first.body), {"ok": True, "duplicate": False})
        self.assertEqual(json.loads(duplicate.body), {"ok": True, "duplicate": True})
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn(b"private database detail", failed.body)
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM reports WHERE reporter_id=1 AND reported_id=2"
            ).fetchone()[0],
            1,
        )

    def test_database_migration_deduplicates_legacy_reports_and_enforces_uniqueness(self):
        connection = sqlite3.connect(":memory:")
        connection.execute(
            """CREATE TABLE reports (
                id INTEGER PRIMARY KEY,
                reporter_id INTEGER NOT NULL,
                reported_id INTEGER NOT NULL,
                reason TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )"""
        )
        connection.execute(
            """CREATE TABLE skips (
                user_id INTEGER NOT NULL,
                skipped_id INTEGER NOT NULL,
                skip_event_id TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, skipped_id)
            )"""
        )
        connection.executemany(
            "INSERT INTO reports (reporter_id,reported_id,reason) VALUES (1,2,?)",
            [("spam",), ("harassment",)],
        )
        connection.executemany(
            "INSERT INTO skips (user_id,skipped_id,skip_event_id) VALUES (?,?,?)",
            [(1, 2, "duplicate-event"), (1, 3, "duplicate-event")],
        )
        connection.commit()
        wrapper = TransactionalConnection(connection)
        with patch.object(database, "get_conn", return_value=wrapper):
            database.init_db()

        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM reports WHERE reporter_id=1 AND reported_id=2"
            ).fetchone()[0],
            1,
        )
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO reports (reporter_id,reported_id) VALUES (1,2)"
            )
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(DISTINCT skip_event_id) FROM skips"
            ).fetchone()[0],
            2,
        )
        connection.close()

    def test_database_migration_failure_does_not_continue_with_partial_schema(self):
        connection = sqlite3.connect(":memory:")
        wrapper = TransactionalConnection(connection, fail_alter=True)
        with patch.object(database, "get_conn", return_value=wrapper):
            with self.assertRaisesRegex(
                RuntimeError,
                "Database schema migration could not be completed",
            ):
                database.init_db()
        connection.close()

    def test_database_initialization_and_idempotency_index_failures_abort_startup(self):
        for fail_sql in (
            "CREATE TABLE IF NOT EXISTS users",
            "idx_likes_unique",
            "idx_pending_rewind_event",
        ):
            with self.subTest(fail_sql=fail_sql):
                connection = sqlite3.connect(":memory:")
                wrapper = TransactionalConnection(
                    connection,
                    fail_sql=fail_sql,
                )
                with patch.object(database, "get_conn", return_value=wrapper):
                    with self.assertRaises(RuntimeError):
                        database.init_db()
                connection.close()

    def test_legacy_profile_normalization_failure_aborts_initialization(self):
        connection = sqlite3.connect(":memory:")
        wrapper = TransactionalConnection(
            connection,
            fail_sql="SET gender=CASE",
        )
        with patch.object(database, "get_conn", return_value=wrapper):
            with self.assertRaisesRegex(
                RuntimeError,
                "Legacy profile normalization could not be completed",
            ):
                database.init_db()

    def test_legacy_vibe_dates_are_backfilled_or_quarantined_validly(self):
        connection = sqlite3.connect(":memory:")
        connection.execute(
            """CREATE TABLE vibe_answers (
                id INTEGER PRIMARY KEY,
                match_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                answer TEXT NOT NULL,
                created_at TEXT
            )"""
        )
        connection.executemany(
            """INSERT INTO vibe_answers (match_id,user_id,answer,created_at)
               VALUES (?,?,?,?)""",
            [
                (1, 1, "a", "2025-02-03 12:00:00"),
                (2, 2, "b", "not-a-date"),
            ],
        )
        with patch.object(database, "get_conn", return_value=connection):
            database.init_db()

        self.assertEqual(
            connection.execute(
                "SELECT date FROM vibe_answers ORDER BY id"
            ).fetchall(),
            [("2025-02-03",), ("1970-01-01",)],
        )
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM vibe_answers "
                "WHERE date IS NULL OR date='' OR date(date) IS NULL"
            ).fetchone()[0],
            0,
        )
        connection.close()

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
