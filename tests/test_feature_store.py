import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import database
from feature_store import (
    FeatureStore,
    FeatureStoreFullError,
    OutboxConflictError,
)


class ApplyThenTimeout:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=()):
        result = self.connection.execute(sql, params)
        result.fetchall()
        self.connection.commit()
        raise TimeoutError("simulated lost response")

    def commit(self):
        self.connection.commit()

    def close(self):
        self.connection.close()


class FeatureStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.store = FeatureStore(
            path=self.root / "features.db",
            local_primary_path=self.root / "primary.db",
        )
        self.store.initialize()

    def tearDown(self):
        self.tempdir.cleanup()

    def remote_database(self):
        connection = sqlite3.connect(":memory:")
        connection.execute(
            """CREATE TABLE feature_events (
                event_id TEXT PRIMARY KEY,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        connection.commit()
        return connection

    def test_schema_indexes_wal_and_fallback_footprint_are_initialized(self):
        with sqlite3.connect(self.store.path) as connection:
            table_names = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertTrue(
                {
                    "daily_swipe_usage",
                    "interaction_events",
                    "profile_vibe_questions",
                    "profile_vibe_answers",
                    "daily_vibe_questions",
                    "daily_match_vibe_answers",
                    "daily_vibe_profile_answers",
                    "daily_vibe_comparisons",
                    "daily_vibe_scores",
                    "candidate_cache",
                    "profile_cache",
                    "compatibility_cache",
                    "step_state",
                    "outbox",
                    "trust_scores",
                    "trust_score_events",
                }.issubset(table_names)
            )
            index_names = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            self.assertTrue(
                {
                    "idx_interaction_actor_time",
                    "idx_profile_vibe_answers_user_question",
                    "idx_daily_vibe_questions_expiry",
                    "idx_daily_vibe_answers_user_slot",
                    "idx_daily_match_vibe_answers_pair",
                    "idx_candidate_cache_user_rank",
                    "idx_candidate_cache_expiry",
                    "idx_profile_cache_lru",
                    "idx_outbox_pending_time",
                    "idx_trust_score_events_user_time",
                    "idx_trust_events_actor_session",
                }.issubset(index_names)
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                "wal",
            )
        with self.store._connection() as connection:
            self.assertEqual(connection.execute("PRAGMA temp_store").fetchone()[0], 2)

        self.store.local_primary_path.write_bytes(b"fallback-db")
        self.assertGreaterEqual(
            self.store.footprint_bytes(),
            self.store.path.stat().st_size + len(b"fallback-db"),
        )

    def test_trust_schema_migrates_existing_local_feature_store(self):
        old_path = self.root / "old-features.db"
        with sqlite3.connect(old_path) as connection:
            connection.executescript(
                """CREATE TABLE trust_scores (
                       user_id INTEGER PRIMARY KEY,
                       score INTEGER NOT NULL,
                       updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                   );
                   CREATE TABLE trust_score_events (
                       event_id TEXT PRIMARY KEY,
                       user_id INTEGER NOT NULL,
                       delta INTEGER NOT NULL,
                       reason TEXT NOT NULL,
                       created_at TEXT NOT NULL DEFAULT (datetime('now'))
                   );
                   INSERT INTO trust_scores (user_id,score) VALUES (9,75);
                   PRAGMA user_version=1;"""
            )
        old_store = FeatureStore(
            path=old_path,
            local_primary_path=self.root / "old-primary.db",
        )

        old_store.initialize()

        with sqlite3.connect(old_path) as connection:
            score_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(trust_scores)")
            }
            event_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(trust_score_events)")
            }
            self.assertTrue({"reachability_adjustment"}.issubset(score_columns))
            self.assertTrue(
                {
                    "actor_id", "session_id", "feedback_type", "evaluation",
                    "score_after",
                }.issubset(event_columns)
            )
            self.assertEqual(
                connection.execute(
                    "SELECT score,reachability_adjustment FROM trust_scores WHERE user_id=9"
                ).fetchone(),
                (75, 0),
            )
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_application_database_init_creates_the_turso_feature_event_sink(self):
        connection = sqlite3.connect(":memory:")
        with patch.object(database, "get_conn", return_value=connection):
            database.init_db()

        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(feature_events)")
        }
        self.assertEqual(
            columns,
            {"event_id", "entity_type", "entity_id", "payload_json", "created_at"},
        )
        connection.close()

    def test_step_and_outbox_commit_atomically_and_event_replays_are_idempotent(self):
        event_id = self.store.complete_step(
            7, "profile-basics", {"name": "A", "age": 21}, "event-7",
            event_data={"version": 1},
        )
        replay = self.store.complete_step(
            7, "profile-basics", {"name": "A", "age": 21}, "event-7",
            event_data={"version": 1},
        )

        self.assertEqual(event_id, replay)
        self.assertEqual(self.store.pending_outbox_count(), 1)
        self.assertEqual(
            self.store.get_step(7, "profile-basics")["state"],
            {"age": 21, "name": "A"},
        )
        with self.assertRaises(OutboxConflictError):
            self.store.complete_step(
                7, "profile-basics", {"name": "Changed"}, "event-7",
                event_data={"version": 1},
            )
        self.assertEqual(self.store.pending_outbox_count(), 1)

    def test_step_state_rolls_back_when_outbox_insert_fails(self):
        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                """CREATE TRIGGER reject_outbox BEFORE INSERT ON outbox
                   BEGIN SELECT RAISE(ABORT,'test failure'); END"""
            )

        with self.assertRaises(sqlite3.IntegrityError):
            self.store.complete_step(8, "vibe-question", {"answer": "a"}, "event-8")

        self.assertIsNone(self.store.get_step(8, "vibe-question"))
        self.assertEqual(self.store.pending_outbox_count(), 0)

    def test_outbox_batch_sync_and_lost_ack_recovery_are_idempotent(self):
        self.store.complete_step(1, "step-a", {"done": True}, "event-a")
        self.store.complete_step(2, "step-b", {"done": True}, "event-b")
        remote = self.remote_database()

        with self.assertRaises(TimeoutError):
            self.store.sync_outbox_once(ApplyThenTimeout(remote), batch_size=10)

        restarted = FeatureStore(
            path=self.store.path,
            local_primary_path=self.store.local_primary_path,
        )
        restarted.initialize()
        self.assertEqual(restarted.pending_outbox_count(), 2)
        self.assertEqual(
            remote.execute("SELECT COUNT(*) FROM feature_events").fetchone()[0], 2
        )

        synced = restarted.sync_outbox_once(remote, batch_size=10)

        self.assertEqual(synced, 2)
        self.assertEqual(restarted.pending_outbox_count(), 0)
        self.assertEqual(
            remote.execute("SELECT COUNT(*) FROM feature_events").fetchone()[0], 2
        )
        self.assertEqual(
            remote.execute(
                "SELECT COUNT(*) FROM feature_events WHERE event_id IN ('event-a','event-b')"
            ).fetchone()[0],
            2,
        )
        remote.close()

    def test_outbox_rejects_reused_remote_event_with_different_payload(self):
        self.store.complete_step(3, "step-c", {"value": "local"}, "event-c")
        remote = self.remote_database()
        remote.execute(
            """INSERT INTO feature_events
               VALUES ('event-c','step.completed','3:step-c','{}','2000-01-01 00:00:00')"""
        )
        remote.commit()

        with self.assertRaises(OutboxConflictError):
            self.store.sync_outbox_once(remote)

        self.assertEqual(self.store.pending_outbox_count(), 1)
        with self.store._connection() as connection:
            outbox = connection.execute(
                "SELECT status,attempts,last_error FROM outbox WHERE event_id='event-c'"
            ).fetchone()
        self.assertEqual(outbox, ("pending", 1, "OutboxConflictError"))
        remote.close()

    def test_daily_swipe_events_are_idempotent_and_cache_reads_expire(self):
        self.assertTrue(
            self.store.record_daily_swipe(4, "2026-12-13", "swipe-1", target_id=9)
        )
        self.assertFalse(
            self.store.record_daily_swipe(4, "2026-12-13", "swipe-1", target_id=9)
        )
        with self.assertRaises(OutboxConflictError):
            self.store.record_daily_swipe(
                4, "2026-12-13", "swipe-1", usage_type="bonus", target_id=9
            )
        with sqlite3.connect(self.store.path) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT included_used FROM daily_swipe_usage "
                    "WHERE user_id=4 AND utc_date='2026-12-13'"
                ).fetchone()[0],
                1,
            )

        self.store.cache_candidates(
            4, [{"id": 9, "name": "Visible"}], ttl_seconds=300
        )
        self.assertEqual(self.store.get_candidate_cache(4), [{"id": 9, "name": "Visible"}])

    def test_candidate_cache_pop_and_pair_invalidation_are_precise(self):
        self.store.cache_candidates(
            1, [{"id": 10}, {"id": 11}], rules_version="vibe-v1"
        )
        self.store.cache_candidates(
            11, [{"id": 1}, {"id": 12}], rules_version="vibe-v1"
        )

        self.assertEqual(
            self.store.pop_candidate_cache(1, "vibe-v1"),
            {"id": 10},
        )
        self.assertEqual(self.store.invalidate_interaction(1, 11), 2)
        self.assertEqual(self.store.get_candidate_cache(1, "vibe-v1"), [])
        self.assertEqual(self.store.get_candidate_cache(11, "vibe-v1"), [{"id": 12}])

    def test_profile_cache_ttl_allowlist_and_lru_row_cap(self):
        profile = {
            "id": 1,
            "name": "Cached profile",
            "age": 28,
            "is_approved": 1,
            "telegram_id": "must-not-be-cached",
            "setup_data": "must-not-be-cached",
            "social_handle": "must-not-be-cached",
        }
        self.store.cache_profiles([profile])
        cached = self.store.get_profile_cache(1)
        self.assertEqual(cached["name"], "Cached profile")
        self.assertIn("cached_at", cached)
        self.assertNotIn("telegram_id", cached)
        self.assertNotIn("setup_data", cached)
        self.assertNotIn("social_handle", cached)

        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                "UPDATE profile_cache SET cached_at='2000-01-01 00:00:00' WHERE user_id=1"
            )
        self.assertIsNone(self.store.get_profile_cache(1, ttl_seconds=1200))

        self.store.cache_profiles([{"id": 1, "name": "Oldest"}], max_rows=2)
        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                """UPDATE profile_cache SET last_accessed_at='2000-01-01 00:00:00'
                   WHERE user_id=1"""
            )
        self.store.cache_profiles(
            [{"id": user_id, "name": f"User {user_id}"} for user_id in (2, 3)],
            max_rows=2,
        )
        with sqlite3.connect(self.store.path) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM profile_cache").fetchone()[0],
                2,
            )
        self.assertIsNone(self.store.get_profile_cache(1))

    def test_profile_cache_rejects_oversize_or_invalid_profile_data(self):
        with self.assertRaises(ValueError):
            self.store.cache_profiles([{"id": 0}])
        with self.assertRaises(ValueError):
            self.store.cache_profiles([{"id": 1, "name": object()}])
        with self.assertRaises(ValueError):
            self.store.cache_profiles([{"id": 1}], max_rows=10_001)

    def test_versioned_vibe_answers_are_atomic_idempotent_and_invalidate_scores(self):
        self.store.seed_profile_vibe_questions([
            {
                "question_id": "connect",
                "version": 1,
                "prompt": "How do you connect?",
                "answer_options": [
                    {"key": "deep", "tags": ["deep_talk"]},
                    {"key": "memes", "tags": ["humor"]},
                ],
                "tags": ["deep_talk", "humor"],
            }
        ])
        self.store.cache_candidates(7, [{"id": 8}], rules_version="vibe-v1")
        self.store.cache_compatibility(7, 8, 50, "vibe-v1", ["deep_talk"])

        event_id = self.store.save_profile_vibe_answer(
            7, "connect", 1, "deep", ["deep_talk"], "vibe-answer-1"
        )
        replay = self.store.save_profile_vibe_answer(
            7, "connect", 1, "deep", ["deep_talk"], "vibe-answer-1"
        )

        self.assertEqual(event_id, replay)
        self.assertEqual(self.store.get_profile_vibe_answers(7)["connect"], {
            "version": 1,
            "answer_key": "deep",
            "tags": ["deep_talk"],
        })
        self.assertEqual(self.store.pending_outbox_count(), 1)
        self.assertEqual(self.store.get_candidate_cache(7, "vibe-v1"), [])
        self.assertIsNone(self.store.get_compatibility(7, 8, "vibe-v1"))
        with self.assertRaises(ValueError):
            self.store.save_profile_vibe_answer(
                7, "connect", 1, "deep", ["humor"], "vibe-answer-invalid"
            )
        self.assertEqual(self.store.pending_outbox_count(), 1)

    def test_daily_vibe_answers_align_across_languages_and_batch_sync_once(self):
        question = {
            "utc_date": "2026-12-14",
            "concept_id": "values_security_growth",
            "language": "hi",
            "version": 1,
            "category": "personality_values",
            "question": "कठिन समय में आपके लिए क्या ज़रूरी है?",
            "option_a": "स्थिरता",
            "option_b": "विकास",
        }
        cached = self.store.cache_daily_vibe_question(question)
        self.store.seed_daily_vibe_score(45, 4, 2)
        self.assertEqual(cached["language"], "hi")
        self.assertEqual(
            self.store.get_daily_vibe_question(
                "2026-12-14", "values_security_growth", "hi", 1
            ),
            cached,
        )

        first = self.store.record_daily_match_vibe_answer(
            user_id=7,
            partner_id=8,
            match_id=45,
            utc_date="2026-12-14",
            concept_id="values_security_growth",
            version=1,
            answer_key="security",
            tags=["security", "stability"],
            language="hi",
            event_id="daily-vibe-45-7-2026-12-14-values",
        )
        self.assertTrue(first["waiting"])
        second = self.store.record_daily_match_vibe_answer(
            user_id=8,
            partner_id=7,
            match_id=45,
            utc_date="2026-12-14",
            concept_id="values_security_growth",
            version=1,
            answer_key="security",
            tags=["security", "stability"],
            language="es",
            event_id="daily-vibe-45-8-2026-12-14-values",
        )
        self.assertEqual(
            second,
            {
                "already_answered": False,
                "waiting": False,
                "matched": True,
                "partner_answer_key": "security",
                "asked": 5,
                "matched_count": 3,
            },
        )
        replay = self.store.record_daily_match_vibe_answer(
            user_id=8,
            partner_id=7,
            match_id=45,
            utc_date="2026-12-14",
            concept_id="values_security_growth",
            version=1,
            answer_key="security",
            tags=["security", "stability"],
            language="es",
            event_id="daily-vibe-45-8-2026-12-14-values",
        )
        self.assertTrue(replay["already_answered"])
        self.assertEqual(
            self.store.get_daily_match_vibe_answer(
                45, 8, "2026-12-14", "values_security_growth"
            ),
            {"answer_key": "security", "language": "es"},
        )
        self.assertEqual(
            self.store.get_daily_vibe_profile_answers(7)["daily:values_security_growth"],
            {
                "version": 1,
                "answer_key": "security",
                "tags": ["security", "stability"],
            },
        )
        self.assertEqual(self.store.pending_outbox_count(), 2)

        remote = self.remote_database()
        try:
            self.assertEqual(self.store.sync_outbox_once(remote), 2)
            self.assertEqual(
                remote.execute(
                    "SELECT COUNT(*) FROM feature_events "
                    "WHERE entity_type='daily_vibe.answer'"
                ).fetchone()[0],
                2,
            )
        finally:
            remote.close()

    def test_new_question_version_deactivates_old_answer(self):
        self.store.seed_profile_vibe_questions([
            {
                "question_id": "connect",
                "version": 1,
                "prompt": "Old prompt",
                "answer_options": [{"key": "deep", "tags": ["deep"]}],
                "tags": ["deep"],
            }
        ])
        self.store.save_profile_vibe_answer(
            9, "connect", 1, "deep", ["deep"], "vibe-old"
        )
        self.store.seed_profile_vibe_questions([
            {
                "question_id": "connect",
                "version": 2,
                "prompt": "New prompt",
                "answer_options": [{"key": "quiet", "tags": ["quiet"]}],
                "tags": ["quiet"],
            }
        ])

        self.assertEqual(
            self.store.get_profile_vibe_questions()[0]["version"],
            2,
        )
        self.assertEqual(self.store.get_profile_vibe_answers(9), {})

    def test_pruning_removes_only_expired_cache_rows(self):
        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                """INSERT INTO candidate_cache
                   (user_id,rank,candidate_id,profile_json,expires_at)
                   VALUES (1,0,10,'{}','2000-01-01 00:00:00')"""
            )
            connection.execute(
                """INSERT INTO candidate_cache
                   (user_id,rank,candidate_id,profile_json,expires_at)
                   VALUES (1,1,11,'{}','2999-01-01 00:00:00')"""
            )
            connection.execute(
                """INSERT INTO compatibility_cache
                   (user_low_id,user_high_id,rules_version,score,expires_at)
                   VALUES (1,2,'v1',50,'2000-01-01 00:00:00')"""
            )
            connection.execute(
                """INSERT INTO step_state (user_id,step_key,state_json,status)
                   VALUES (1,'active','{}','active')"""
            )
            connection.execute(
                """INSERT INTO outbox (event_id,entity_type,entity_id,payload_json)
                   VALUES ('pending','step','1:active','{}')"""
            )
            connection.execute(
                "INSERT INTO trust_scores (user_id,score) VALUES (1,75)"
            )
            connection.execute(
                """INSERT INTO daily_vibe_questions
                   (utc_date,concept_id,language,version,category,question,
                    option_a,option_b)
                   VALUES ('2000-01-01','old','en',1,'humor','Old?','A','B')"""
            )
            connection.execute(
                """INSERT INTO daily_match_vibe_answers
                   (match_id,user_id,utc_date,concept_id,version,answer_key,language)
                   VALUES (1,7,'2000-01-01','pending',1,'a','en'),
                          (2,8,'2000-01-01','synced',1,'b','es')"""
            )
            connection.execute(
                """INSERT INTO daily_vibe_comparisons
                   (match_id,utc_date,concept_id,matched)
                   VALUES (1,'2000-01-01','pending',1),
                          (2,'2000-01-01','synced',0)"""
            )
            connection.execute(
                """INSERT INTO outbox
                   (event_id,entity_type,entity_id,payload_json,status)
                   VALUES ('daily-vibe:1:7:2000-01-01:pending',
                           'daily_vibe.answer','7:1:2000-01-01:pending','{}','pending'),
                          ('daily-vibe:2:8:2000-01-01:synced',
                           'daily_vibe.answer','8:2:2000-01-01:synced','{}','synced')"""
            )
        self.store.prune_threshold_bytes = 0

        removed = self.store.prune_expired_caches()

        self.assertEqual(
            removed,
            {
                "candidate_cache": 1,
                "profile_cache": 0,
                "compatibility_cache": 1,
                "daily_vibe_questions": 1,
                "daily_match_vibe_answers": 1,
                "daily_vibe_comparisons": 1,
            },
        )
        with sqlite3.connect(self.store.path) as connection:
            self.assertEqual(
                connection.execute("SELECT candidate_id FROM candidate_cache").fetchall(),
                [(11,)],
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM step_state").fetchone()[0], 1
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM outbox WHERE status='pending'"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM trust_scores").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT concept_id FROM daily_match_vibe_answers"
                ).fetchall(),
                [("pending",)],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT concept_id FROM daily_vibe_comparisons"
                ).fetchall(),
                [("pending",)],
            )

    def test_hard_cap_rejects_optional_write_without_corrupting_outbox(self):
        self.store.max_bytes = self.store.footprint_bytes()
        self.store.prune_threshold_bytes = self.store.max_bytes

        with self.assertRaises(FeatureStoreFullError):
            self.store.complete_step(5, "blocked", {"data": "x"}, "event-full")

        self.assertEqual(self.store.pending_outbox_count(), 0)

    def test_existing_fallback_database_is_included_in_the_startup_cap(self):
        primary = self.root / "large-primary.db"
        primary.write_bytes(b"x" * 2048)
        store = FeatureStore(
            path=self.root / "other-features.db",
            local_primary_path=primary,
            max_bytes=1024,
            prune_threshold_bytes=800,
        )

        with self.assertRaises(FeatureStoreFullError):
            store.initialize()
        self.assertFalse(store.path.exists())


if __name__ == "__main__":
    unittest.main()
