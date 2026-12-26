import json
import os
import secrets
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

import bot
from database import USER_COLS, row_to_user
from feature_store import FeatureStore
from profile_privacy import can_view_profile_photo
from matching import DISCOVERY_RULES_VERSION


class NonClosingConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, *args, **kwargs):
        return self.connection.execute(*args, **kwargs)

    def commit(self):
        return self.connection.commit()

    def close(self):
        pass


class Stage3DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        user_columns = []
        integer_columns = {
            "id", "age", "is_premium", "is_approved", "is_verified",
            "is_rejected", "is_blocked", "is_admin", "min_age", "max_age",
        }
        for column in USER_COLS:
            column_type = (
                "INTEGER" if column in integer_columns
                else "REAL" if column in {"lat", "lng"}
                else "TEXT"
            )
            user_columns.append(f"{column} {column_type}")
        self.db.execute(f"CREATE TABLE users ({', '.join(user_columns)})")
        self.db.executescript(
            """
            CREATE TABLE likes (from_user INTEGER, to_user INTEGER);
            CREATE TABLE skips (user_id INTEGER, skipped_id INTEGER);
            CREATE TABLE user_blocks (blocker_id INTEGER, blocked_id INTEGER);
            CREATE TABLE boost_grants (user_id INTEGER, expires_at TEXT);
            """
        )
        self.add_user(1, "Current", 25, "man", '["woman"]')
        for user_id in range(2, 15):
            self.add_user(
                user_id,
                f"Candidate {user_id}",
                20 + user_id,
                "woman",
                '["man"]',
            )
        self.add_user(20, "Underage", 17, "woman", '["man"]')
        self.db.commit()
        self.user = row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.store = FeatureStore(
            path=root / "features.db",
            local_primary_path=root / "primary.db",
        )
        self.store.initialize()

    def tearDown(self):
        self.tempdir.cleanup()
        self.db.close()

    def add_user(self, user_id, name, age, gender, interested_in):
        values = {column: "" for column in USER_COLS}
        values.update({
            "id": user_id,
            "name": name,
            "age": age,
            "gender": gender,
            "interested_in": interested_in,
            "telegram_id": f"tg-{user_id}",
            "is_approved": 1,
            "is_blocked": 0,
            "is_rejected": 0,
            "is_premium": 0,
            "is_verified": 0,
            "min_age": 0,
            "max_age": 0,
            "max_distance": 0,
            "lat": 0,
            "lng": 0,
            "photo": f"private-file-id-{user_id}",
            "photos": json.dumps([f"private-file-id-{user_id}"]),
            "interests": "[]",
        })
        columns = ", ".join(USER_COLS)
        placeholders = ", ".join("?" for _ in USER_COLS)
        self.db.execute(
            f"INSERT INTO users ({columns}) VALUES ({placeholders})",
            tuple(values[column] for column in USER_COLS),
        )

    def test_prefetch_caches_at_most_ten_safe_snapshots_and_reuses_them(self):
        with (
            patch("bot._feature_store", return_value=self.store),
            patch("database.get_conn", return_value=NonClosingConnection(self.db)),
        ):
            cached = bot._prefetch_candidates(self.user)

        self.assertEqual(len(cached), 10)
        self.assertTrue(all("photo" not in candidate for candidate in cached))
        self.assertEqual(
            len(self.store.get_candidate_cache(1, DISCOVERY_RULES_VERSION)),
            10,
        )
        with (
            patch("bot._feature_store", return_value=self.store),
            patch("database.get_conn", side_effect=AssertionError("cache was bypassed")),
        ):
            self.assertEqual(bot._prefetch_candidates(self.user), cached)

    def test_delivery_rechecks_live_approval_blocks_age_filters_and_mystery(self):
        viewer, candidate = bot._load_candidate_for_delivery(self.db, 1, 2)
        self.assertEqual((viewer.id, candidate.id), (1, 2))
        self.assertTrue(can_view_profile_photo(1, 2, candidate.mystery_until))

        self.db.execute("UPDATE users SET is_approved=0 WHERE id=2")
        self.assertIsNone(bot._load_candidate_for_delivery(self.db, 1, 2)[1])
        self.db.execute("UPDATE users SET is_approved=1, mystery_until=? WHERE id=2",
                        ("2999-01-01 00:00:00",))
        viewer, candidate = bot._load_candidate_for_delivery(self.db, 1, 2)
        self.assertFalse(can_view_profile_photo(viewer.id, candidate.id, candidate.mystery_until))

        self.db.execute("UPDATE users SET min_age=40 WHERE id=1")
        with patch("bot.discovery_filters_enabled", return_value=True):
            self.assertIsNone(bot._load_candidate_for_delivery(self.db, 1, 2)[1])
        self.db.execute("UPDATE users SET min_age=0 WHERE id=1")
        self.db.execute("INSERT INTO user_blocks VALUES (1,2)")
        self.assertIsNone(bot._load_candidate_for_delivery(self.db, 1, 2)[1])

    def test_prefetch_keeps_only_mutually_compatible_adult_candidates(self):
        self.add_user(21, "Wrong preferences", 26, "woman", '["woman"]')
        self.add_user(22, "Wrong reciprocal age", 26, "woman", '["man"]')
        self.db.execute("UPDATE users SET min_age=30,max_age=40 WHERE id=22")
        self.db.commit()
        with (
            patch("bot._feature_store", return_value=SimpleNamespace(initialized=False)),
            patch("bot.discovery_filters_enabled", return_value=True),
        ):
            candidates = bot._discover_candidate_profiles(self.db, self.user, limit=20)

        ids = {candidate.id for candidate in candidates}
        self.assertNotIn(20, ids)
        self.assertNotIn(21, ids)
        self.assertNotIn(22, ids)
        self.assertTrue(all(candidate.age >= 18 for candidate in candidates))

    def test_small_population_relaxes_age_preferences_but_not_gender_preferences(self):
        self.db.execute(
            "UPDATE users SET min_age=35,max_age=40 WHERE id=1"
        )
        self.db.execute(
            "UPDATE users SET min_age=50,max_age=60 WHERE id=2"
        )
        self.db.commit()

        with patch("bot._feature_store", return_value=SimpleNamespace(initialized=False)):
            candidates = bot._discover_candidate_profiles(self.db, self.user, limit=20)

        ids = {candidate.id for candidate in candidates}
        self.assertIn(2, ids)
        self.assertNotIn(21, ids)


if __name__ == "__main__":
    unittest.main()
