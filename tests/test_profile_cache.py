import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import database
from bot import _discover_candidate_profiles, _load_candidate_for_delivery
from database import USER_COLS
from feature_store import FeatureStore


class Result:
    def __init__(self, row=None, rows=None):
        self.row = row
        self.rows = rows or []

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class RemoteProfileConnection:
    _use_turso = True

    def __init__(self, profiles, unavailable=False, blocked=False):
        self.profiles = profiles
        self.unavailable = unavailable
        self.blocked = blocked
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        if self.unavailable:
            raise database.DatabaseUnavailableError("remote unavailable")
        if "COUNT(*) FROM users" in sql:
            return Result(row=(1,))
        if "FROM users WHERE id=?" in sql:
            row = self.profiles.get(int(params[0]))
            return Result(row=row)
        if "FROM user_blocks" in sql:
            return Result(row=(1,) if self.blocked else None)
        if "FROM likes" in sql or "FROM skips" in sql:
            return Result()
        raise AssertionError(f"Unexpected query: {sql}")


def _row_for(profile):
    return tuple(profile.get(column) for column in USER_COLS)


class ProfileCacheTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = FeatureStore(
            path=Path(self.tempdir.name) / "features.db",
            local_primary_path=Path(self.tempdir.name) / "primary.db",
        )
        self.store.initialize()
        self.store_patch = patch(
            "feature_store.get_feature_store", return_value=self.store
        )
        self.store_patch.start()
        self.cache_flag = database._PROFILE_CACHE_READS_ENABLED
        database._PROFILE_CACHE_READS_ENABLED = True

    def tearDown(self):
        database._PROFILE_CACHE_READS_ENABLED = self.cache_flag
        self.store_patch.stop()
        self.tempdir.cleanup()

    def test_profile_read_uses_fresh_cache_and_refreshes_expired_entry(self):
        source = {
            "id": 7,
            "name": "Remote name",
            "age": 31,
            "gender": "woman",
            "is_approved": 1,
        }
        remote = RemoteProfileConnection({7: _row_for(source)})

        first = database.get_profile_by_id(remote, 7)
        second = database.get_profile_by_id(remote, 7)
        self.assertEqual(first.name, "Remote name")
        self.assertEqual(second.name, "Remote name")
        self.assertEqual(len(remote.calls), 1)

        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                "UPDATE profile_cache SET cached_at='2000-01-01 00:00:00' WHERE user_id=7"
            )
        refreshed = database.get_profile_by_id(remote, 7)
        self.assertEqual(refreshed.name, "Remote name")
        self.assertEqual(len(remote.calls), 2)

    def test_video_metadata_is_cached_but_admin_and_voice_file_ids_are_not(self):
        profile = database.User({
            "id": 8,
            "profile_media_type": "video",
            "profile_video": "main-video-file-id",
            "profile_video_admin": "admin-video-file-id",
            "profile_video_duration": 10,
            "voice_note": "private-voice-file-id",
            "voice_note_admin": "admin-voice-file-id",
        })
        cached = database.cache_remote_profiles(
            RemoteProfileConnection({}), [profile]
        )
        self.assertEqual(cached, 1)
        stored = self.store.get_profile_cache(8)
        self.assertEqual(stored["profile_media_type"], "video")
        self.assertEqual(stored["profile_video"], "main-video-file-id")
        self.assertEqual(stored["profile_video_duration"], 10)
        self.assertNotIn("profile_video_admin", stored)
        self.assertNotIn("voice_note", stored)
        self.assertNotIn("voice_note_admin", stored)

    def test_profile_read_uses_bounded_stale_cache_only_for_transient_remote_errors(self):
        source = {
            "id": 7,
            "name": "Cached during outage",
            "age": 31,
            "gender": "woman",
            "is_approved": 1,
        }
        remote = RemoteProfileConnection({7: _row_for(source)})
        database.get_profile_by_id(remote, 7)
        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                """UPDATE profile_cache
                   SET cached_at=datetime('now','-25 minutes')
                   WHERE user_id=7"""
            )

        outage = RemoteProfileConnection({}, unavailable=True)
        cached = database.get_profile_by_id(outage, 7)
        self.assertEqual(cached.name, "Cached during outage")
        self.assertEqual(len(outage.calls), 1)

        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                """UPDATE profile_cache
                   SET cached_at=datetime('now','-31 minutes')
                   WHERE user_id=7"""
            )
        with self.assertRaises(database.DatabaseUnavailableError):
            database.get_profile_by_id(outage, 7)

    def test_successful_profile_and_block_writes_invalidate_cached_records(self):
        self.store.cache_profiles([
            {"id": 1, "name": "One"},
            {"id": 2, "name": "Two"},
        ])
        connection = sqlite3.connect(":memory:")
        connection.executescript(
            """CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, is_approved INTEGER);
               INSERT INTO users VALUES (1,'One',1),(2,'Two',1);
               CREATE TABLE user_blocks (blocker_id INTEGER, blocked_id INTEGER);"""
        )
        wrapper = database._ConnWrapper.__new__(database._ConnWrapper)
        wrapper._use_turso = False
        wrapper._local = connection

        wrapper.execute("UPDATE users SET name=? WHERE id=?", ("Changed", 2))
        self.assertIsNone(self.store.get_profile_cache(2))
        self.assertEqual(self.store.get_profile_cache(1)["name"], "One")

        self.store.cache_profiles([{"id": 2, "name": "Two"}])
        wrapper.execute(
            "UPDATE users SET is_approved=0 WHERE id=?", (2,)
        )
        self.assertIsNone(self.store.get_profile_cache(2))
        self.store.cache_profiles([
            {"id": 1, "name": "One"},
            {"id": 2, "name": "Two"},
        ])
        wrapper.execute(
            "INSERT INTO user_blocks (blocker_id,blocked_id) VALUES (?,?)",
            (1, 2),
        )
        self.assertIsNone(self.store.get_profile_cache(1))
        self.assertIsNone(self.store.get_profile_cache(2))
        wrapper.close()

    def test_cached_candidate_still_obeys_visibility_and_mutual_filter_checks(self):
        viewer = {
            "id": 1,
            "name": "Viewer",
            "age": 30,
            "gender": "man",
            "interested_in": '["woman"]',
            "is_approved": 1,
            "is_blocked": 0,
            "is_rejected": 0,
        }
        candidate = {
            "id": 2,
            "name": "Candidate",
            "age": 28,
            "gender": "woman",
            "interested_in": '["man"]',
            "is_approved": 1,
            "is_blocked": 0,
            "is_rejected": 0,
            "min_age": 18,
            "max_age": 40,
            "is_verified": 1,
        }
        remote = RemoteProfileConnection({1: _row_for(viewer)})

        for overrides in (
            {"age": 17},
            {"is_approved": 0},
            {"is_approved": 2},
            {"is_blocked": 1},
            {"is_blocked": None},
            {"is_rejected": 1},
            {"interested_in": '["woman"]'},
            {"min_age": 35},
        ):
            with self.subTest(overrides=overrides):
                profile = {**candidate, **overrides}
                self.store.cache_profiles([profile])
                with patch("bot.discovery_filters_enabled", return_value=True):
                    _viewer, delivered = _load_candidate_for_delivery(remote, 1, 2)
                self.assertIsNone(delivered)
                self.assertFalse(any(
                    "FROM users WHERE id=?" in sql and params == (2,)
                    for sql, params in remote.calls
                ))
        self.store.cache_profiles([candidate])
        with patch("bot.discovery_filters_enabled", return_value=True):
            _viewer, delivered = _load_candidate_for_delivery(remote, 1, 2)
        self.assertIsNotNone(delivered)
        self.assertEqual(delivered.name, "Candidate")
        self.assertFalse(any(
            "FROM users WHERE id=?" in sql and params == (2,)
            for sql, params in remote.calls
        ))
        blocked_remote = RemoteProfileConnection(
            {1: _row_for(viewer)}, blocked=True
        )
        _viewer, delivered = _load_candidate_for_delivery(
            blocked_remote, 1, 2
        )
        self.assertIsNone(delivered)

    def test_cached_discovery_avoids_remote_profile_scan_and_filters_relationships(self):
        from database import User

        candidate = {
            "id": 2,
            "name": "Cached candidate",
            "age": 29,
            "gender": "woman",
            "interested_in": '["man"]',
            "is_approved": 1,
            "is_blocked": 0,
            "is_rejected": 0,
            "min_age": 18,
            "max_age": 40,
            "is_verified": 1,
        }

        class Store:
            initialized = False

        class DiscoveryConnection:
            _use_turso = True

            def __init__(self):
                self.queries = []

            def execute(self, sql, params=()):
                self.queries.append(sql)
                if "COUNT(*) FROM users" in sql:
                    return Result(row=(1,))
                return Result(rows=[])

        viewer = User({
            "id": 1,
            "age": 30,
            "gender": "man",
            "interested_in": '["woman"]',
            "is_approved": 1,
            "is_blocked": 0,
            "is_rejected": 0,
            "min_age": 0,
            "max_age": 0,
            "max_distance": 0,
            "interests": "[]",
        })
        remote = DiscoveryConnection()
        with (
            patch("database.get_cached_profiles", return_value=[candidate]),
            patch("bot._feature_store", return_value=Store()),
        ):
            profiles = _discover_candidate_profiles(remote, viewer)

        self.assertEqual([profile.id for profile in profiles], [2])
        self.assertFalse(any(
            "FROM users" in query and "COUNT(*)" not in query
            for query in remote.queries
        ))
        self.assertTrue(any("FROM user_blocks" in query for query in remote.queries))

    def test_web_feed_includes_cached_candidate_ids_when_loading_boosts(self):
        from database import User
        from routers.profiles import _get_feed

        candidates = [
            {
                "id": candidate_id,
                "name": f"Candidate {candidate_id}",
                "age": 28,
                "gender": "woman",
                "interested_in": '["man"]',
                "is_approved": 1,
                "is_blocked": 0,
                "is_rejected": 0,
                "min_age": 18,
                "max_age": 40,
                "last_active": "2026-12-15 00:00:00",
                "interests": "[]",
            }
            for candidate_id in (3, 2)
        ]

        class Store:
            initialized = False

        class FeedConnection:
            _use_turso = True

            def execute(self, _sql, _params=()):
                if "COUNT(*) FROM users" in _sql:
                    return Result(row=(2,))
                return Result()

            def commit(self):
                pass

        viewer = User({
            "id": 1,
            "age": 30,
            "gender": "man",
            "interested_in": '["woman"]',
            "is_approved": 1,
            "is_blocked": 0,
            "is_rejected": 0,
            "min_age": 0,
            "max_age": 0,
            "max_distance": 0,
            "interests": "[]",
        })
        relationships = {
            "liked": set(),
            "skipped": set(),
            "blocked": set(),
            "blocked_me": set(),
            "liked_me": set(),
            "boosted": {2},
        }
        remote = FeedConnection()
        with (
            patch("routers.profiles.get_cached_profiles", return_value=candidates),
            patch("routers.profiles.get_discovery_relationships", return_value=relationships) as get_relationships,
            patch("feature_store.get_feature_store", return_value=Store()),
        ):
            profiles = _get_feed(remote, viewer)

        get_relationships.assert_called_once_with(remote, 1, [3, 2])
        self.assertEqual([profile.id for profile in profiles], [2, 3])
