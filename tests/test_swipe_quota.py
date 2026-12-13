import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from feature_store import FeatureStore
from swipe_quota import (
    FREE_DAILY_SWIPES,
    can_like,
    ensure_daily_quota,
    install_quota_triggers,
    record_skip,
    utc_day,
)


class SwipeQuotaTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                is_premium INTEGER DEFAULT 0,
                daily_swipes INTEGER DEFAULT 10,
                swipe_bonus_remaining INTEGER DEFAULT 0,
                swipes_reset_date TEXT DEFAULT '',
                super_likes_left INTEGER DEFAULT 1
            );
            CREATE TABLE skips (
                user_id INTEGER NOT NULL,
                skipped_id INTEGER NOT NULL,
                skip_event_id TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, skipped_id)
            );
            CREATE TABLE likes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_user INTEGER NOT NULL,
                to_user INTEGER NOT NULL,
                is_super INTEGER DEFAULT 0,
                quota_exempt INTEGER DEFAULT 0
            );
            CREATE UNIQUE INDEX idx_test_likes_unique ON likes(from_user,to_user);
            INSERT INTO users VALUES (1,0,10,0,'',1);
            INSERT INTO users VALUES (2,1,999999,0,'',999999);
            """
        )
        install_quota_triggers(self.db)

    def tearDown(self):
        self.db.close()

    def remaining(self, user_id=1):
        return self.db.execute(
            "SELECT daily_swipes,swipe_bonus_remaining,super_likes_left "
            "FROM users WHERE id=?",
            (user_id,),
        ).fetchone()

    def test_reset_uses_utc_day_and_preserves_referral_bonus(self):
        self.db.execute(
            """UPDATE users SET daily_swipes=2,swipe_bonus_remaining=7,
               swipes_reset_date='2020-01-01',super_likes_left=0 WHERE id=1"""
        )

        quota = ensure_daily_quota(self.db, 1)

        self.assertEqual(quota["utc_day"], utc_day())
        self.assertEqual(quota["included_remaining"], FREE_DAILY_SWIPES)
        self.assertEqual(quota["bonus_remaining"], 7)
        self.assertEqual(self.remaining(), (10, 7, 1))

    def test_duplicate_skip_does_not_consume_quota_twice(self):
        first = record_skip(self.db, 1, 10, event_id="skip-one")
        repeated = record_skip(self.db, 1, 10, event_id="duplicate-callback")

        self.assertEqual(first, ("created", "skip-one"))
        self.assertEqual(repeated, ("duplicate", "skip-one"))
        self.assertEqual(self.remaining(), (9, 0, 1))
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM skips").fetchone()[0], 1
        )

    def test_replayed_skip_event_after_rewind_does_not_charge_again(self):
        self.assertEqual(
            record_skip(self.db, 1, 10, event_id="rewound-event")[0],
            "created",
        )
        self.db.execute("DELETE FROM skips WHERE user_id=1 AND skipped_id=10")
        self.db.commit()

        result = record_skip(self.db, 1, 10, event_id="rewound-event")

        self.assertEqual(result, ("duplicate", "rewound-event"))
        self.assertEqual(self.remaining(), (9, 0, 1))
        self.assertIsNone(
            self.db.execute("SELECT 1 FROM skips WHERE user_id=1").fetchone()
        )

    def test_bonus_is_used_after_included_swipes_and_survives_daily_reset(self):
        self.db.execute(
            """UPDATE users SET daily_swipes=0,swipe_bonus_remaining=2,
               swipes_reset_date=? WHERE id=1""",
            (utc_day(),),
        )

        self.assertEqual(record_skip(self.db, 1, 11)[0], "created")
        self.assertEqual(self.remaining(), (0, 1, 1))

        self.db.execute(
            "UPDATE users SET swipes_reset_date='2020-01-01' WHERE id=1"
        )
        quota = ensure_daily_quota(self.db, 1)
        self.assertEqual(quota["remaining"], 11)

    def test_exhausted_skip_is_not_recorded_and_premium_skips_are_unlimited(self):
        self.db.execute(
            """UPDATE users SET daily_swipes=0,swipe_bonus_remaining=0,
               swipes_reset_date=? WHERE id=1""",
            (utc_day(),),
        )

        self.assertEqual(record_skip(self.db, 1, 12)[0], "exhausted")
        self.assertIsNone(
            self.db.execute("SELECT 1 FROM skips WHERE user_id=1").fetchone()
        )
        self.assertEqual(record_skip(self.db, 2, 12)[0], "created")
        self.assertEqual(self.remaining(2), (999999, 0, 1))

    def test_like_trigger_charges_once_and_keeps_paid_likes_exempt(self):
        self.db.execute(
            """UPDATE users SET daily_swipes=1,swipe_bonus_remaining=0,
               swipes_reset_date=? WHERE id=1""",
            (utc_day(),),
        )

        self.assertTrue(can_like(self.db, 1))
        self.db.execute(
            "INSERT INTO likes (from_user,to_user) VALUES (1,10)"
        )
        self.db.execute(
            "INSERT OR IGNORE INTO likes (from_user,to_user) VALUES (1,10)"
        )
        self.assertEqual(self.remaining(), (0, 0, 1))

        self.db.execute(
            """INSERT INTO likes (from_user,to_user,is_super,quota_exempt)
               VALUES (1,11,1,1)"""
        )
        self.assertEqual(self.remaining(), (0, 0, 1))
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM likes WHERE from_user=1").fetchone()[0],
            2,
        )

    def test_free_super_like_atomically_spends_swipe_and_daily_super_like(self):
        self.db.execute(
            """UPDATE users SET daily_swipes=1,swipe_bonus_remaining=0,
               swipes_reset_date=?,super_likes_left=1 WHERE id=1""",
            (utc_day(),),
        )

        self.db.execute(
            "INSERT INTO likes (from_user,to_user,is_super) VALUES (1,20,1)"
        )

        self.assertEqual(self.remaining(), (0, 0, 0))
        self.db.execute(
            "INSERT OR IGNORE INTO likes (from_user,to_user,is_super) VALUES (1,21,1)"
        )
        self.assertIsNone(
            self.db.execute("SELECT 1 FROM likes WHERE from_user=1 AND to_user=21").fetchone()
        )
        self.assertEqual(self.remaining(), (0, 0, 0))

    def test_committed_free_skip_is_mirrored_locally_without_changing_authority(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            store = FeatureStore(
                path=root / "features.db",
                local_primary_path=root / "primary.db",
            )
            store.initialize()
            with patch("feature_store.get_feature_store", return_value=store):
                result = record_skip(
                    self.db, 1, 25, event_id="local-skip-mirror"
                )

            self.assertEqual(result, ("created", "local-skip-mirror"))
            self.assertEqual(self.remaining(), (9, 0, 1))
            with store._connection() as connection:
                self.assertEqual(
                    connection.execute(
                        """SELECT included_used,bonus_used FROM daily_swipe_usage
                           WHERE user_id=1 AND utc_date=?""",
                        (utc_day(),),
                    ).fetchone(),
                    (1, 0),
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT event_id,target_id FROM interaction_events"
                    ).fetchone(),
                    ("local-skip-mirror", 25),
                )


if __name__ == "__main__":
    unittest.main()
