import json
import os
import secrets
import sqlite3
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

from database import USER_COLS, row_to_user
from routers.profiles import _get_feed, _haversine


class DiscoveryFeedTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        user_columns = []
        for column in USER_COLS:
            column_type = (
                "INTEGER"
                if column in {
                    "id", "age", "is_premium", "is_approved", "is_verified",
                    "is_rejected", "is_blocked", "is_admin", "min_age", "max_age",
                    "max_distance",
                }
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
        now = datetime.utcnow()
        self.add_user(
            1,
            "Current",
            25,
            "man",
            '["woman"]',
            interests=["Coffee"],
            last_active=now - timedelta(days=30),
        )
        self.add_user(
            2,
            "Boosted",
            24,
            "woman",
            '["man"]',
            boosted_until="2099-01-01 00:00:00",
            last_active=now - timedelta(days=60),
            mystery_until=(now + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.add_user(
            3,
            "Liked",
            26,
            "woman",
            '["man"]',
            last_active=now - timedelta(days=10),
        )
        self.add_user(
            4,
            "Recently active",
            27,
            "woman",
            '["man"]',
            last_active=now - timedelta(days=1),
        )
        self.add_user(
            5,
            "Shared interest",
            28,
            "woman",
            '["man"]',
            interests=["coffee", "Music"],
            last_active=now - timedelta(days=2),
        )
        self.add_user(
            6,
            "Age incompatible",
            29,
            "woman",
            '["man"]',
            min_age=30,
            max_age=40,
            last_active=now,
        )
        self.db.execute("INSERT INTO likes (from_user,to_user) VALUES (3,1)")
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def add_user(
        self,
        user_id,
        name,
        age,
        gender,
        interested_in,
        interests=None,
        min_age=0,
        max_age=0,
        boosted_until="",
        last_active=None,
        mystery_until="",
    ):
        values = {column: "" for column in USER_COLS}
        values.update(
            {
                "id": user_id,
                "name": name,
                "age": age,
                "gender": gender,
                "interested_in": interested_in,
                "interests": json.dumps(interests or []),
                "telegram_id": str(user_id),
                "is_approved": 1,
                "is_blocked": 0,
                "is_rejected": 0,
                "is_premium": 0,
                "min_age": min_age,
                "max_age": max_age,
                "boosted_until": boosted_until,
                "mystery_until": mystery_until,
                "photo": f"photo-{user_id}",
                "photos": json.dumps([f"photo-{user_id}"]),
                "last_active": (
                    last_active.strftime("%Y-%m-%d %H:%M:%S") if last_active else ""
                ),
            }
        )
        columns = ", ".join(USER_COLS)
        placeholders = ", ".join("?" for _ in USER_COLS)
        self.db.execute(
            f"INSERT INTO users ({columns}) VALUES ({placeholders})",
            tuple(values[column] for column in USER_COLS),
        )

    def test_feed_orders_boosts_likes_recent_activity_and_shared_interests(self):
        current = row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )

        profiles = _get_feed(self.db, current, limit=10)

        self.assertEqual([profile.id for profile in profiles], [2, 3, 5, 6, 4])
        self.assertEqual(profiles[0].photo, "")
        self.assertEqual(profiles[0].photos, "[]")
        self.assertEqual(profiles[1].photo, "photo-3")
        last_active = self.db.execute(
            "SELECT last_active FROM users WHERE id=1"
        ).fetchone()[0]
        self.assertGreater(
            datetime.strptime(last_active, "%Y-%m-%d %H:%M:%S"),
            datetime.utcnow() - timedelta(minutes=5),
        )

    def test_relaxed_age_filters_never_include_underage_profiles(self):
        self.add_user(7, "Underage", 17, "woman", '["man"]')
        self.db.execute("UPDATE users SET max_age=17 WHERE id=1")
        current = row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )

        profiles = _get_feed(self.db, current)
        self.assertTrue(profiles)
        self.assertTrue(all(profile.age >= 18 for profile in profiles))

    def test_small_population_relaxes_age_and_distance_but_keeps_gender_rules(self):
        self.db.execute(
            """UPDATE users SET lat=0,lng=1,min_age=40,max_age=50,
               max_distance=10 WHERE id=1"""
        )
        self.db.execute(
            "UPDATE users SET age=24,lat=0,lng=2,min_age=60,max_age=70 WHERE id=2"
        )
        self.db.commit()
        current = row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )

        profiles = _get_feed(self.db, current, limit=10)

        self.assertIn(2, [profile.id for profile in profiles])
        self.assertAlmostEqual(_haversine(0, 1, 0, 2), 111.2, delta=0.2)

    def test_saved_age_filters_apply_above_profile_threshold(self):
        self.db.execute("UPDATE users SET max_age=25 WHERE id=1")
        self.db.commit()
        current = row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )

        with patch(
            "routers.profiles.discovery_filters_enabled", return_value=True
        ):
            profiles = _get_feed(self.db, current, limit=10)

        self.assertNotIn(3, [profile.id for profile in profiles])

    def test_strict_distance_filter_works_on_the_equator(self):
        self.db.execute(
            "UPDATE users SET lat=0,lng=1,max_distance=10 WHERE id=1"
        )
        self.db.execute("UPDATE users SET lat=0,lng=2 WHERE id=2")
        self.db.commit()
        current = row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )

        with patch(
            "routers.profiles.discovery_filters_enabled", return_value=True
        ):
            profiles = _get_feed(self.db, current, limit=10)

        self.assertNotIn(2, [profile.id for profile in profiles])

    def test_feed_database_errors_are_not_reported_as_an_empty_feed(self):
        self.db.execute("DROP TABLE likes")
        current = row_to_user(
            self.db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=1"
            ).fetchone()
        )

        with self.assertRaises(sqlite3.OperationalError):
            _get_feed(self.db, current)


if __name__ == "__main__":
    unittest.main()
