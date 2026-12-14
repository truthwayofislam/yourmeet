import os
import secrets
import json
import sqlite3
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

import main
from routers import auth
from database import USER_COLS
from fastapi import HTTPException
from profile_privacy import (
    can_access_profile,
    can_view_photo_file,
    can_view_profile_photo,
    is_mystery_active,
)
from routers import profiles


class NonClosingConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, *args, **kwargs):
        return self.connection.execute(*args, **kwargs)

    def close(self):
        pass


class ProfilePrivacyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        columns = []
        integer_columns = {
            "id", "age", "is_premium", "is_approved", "is_verified",
            "is_rejected", "is_blocked", "is_admin", "min_age", "max_age",
            "profile_views",
        }
        real_columns = {"lat", "lng"}
        for column in USER_COLS:
            kind = (
                "INTEGER" if column in integer_columns
                else "REAL" if column in real_columns
                else "TEXT"
            )
            columns.append(f"{column} {kind}")
        self.db.execute(f"CREATE TABLE users ({', '.join(columns)})")
        self.db.execute(
            """CREATE TABLE user_blocks (
                blocker_id INTEGER NOT NULL,
                blocked_id INTEGER NOT NULL,
                UNIQUE(blocker_id, blocked_id)
            )"""
        )
        self.db.execute(
            "CREATE TABLE user_views (viewer_id INTEGER, viewed_id INTEGER)"
        )
        self.add_user(1, "Viewer", 25, "photo-viewer", "")
        self.add_user(
            2,
            "Mystery",
            26,
            "photo-secret",
            (datetime.now(timezone.utc) + timedelta(days=1)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def add_user(self, user_id, name, age, photo, mystery_until, approved=1):
        values = {column: "" for column in USER_COLS}
        values.update(
            {
                "id": user_id,
                "name": name,
                "age": age,
                "photo": photo,
                "photos": f'["{photo}"]',
                "telegram_id": str(user_id),
                "is_approved": approved,
                "is_blocked": 0,
                "is_rejected": 0,
                "is_premium": 0,
                "profile_views": 0,
                "mystery_until": mystery_until,
                "interests": "[]",
            }
        )
        placeholders = ", ".join("?" for _ in USER_COLS)
        self.db.execute(
            f"INSERT INTO users ({', '.join(USER_COLS)}) VALUES ({placeholders})",
            tuple(values[column] for column in USER_COLS),
        )

    def test_profile_access_checks_approval_and_mutual_blocks(self):
        self.assertTrue(can_access_profile(self.db, 1, 2))
        self.db.execute(
            "INSERT INTO user_blocks (blocker_id,blocked_id) VALUES (2,1)"
        )
        self.assertFalse(can_access_profile(self.db, 1, 2))
        self.db.execute("DELETE FROM user_blocks")
        self.add_user(3, "Pending", 25, "pending-photo", "", approved=0)
        self.assertFalse(can_access_profile(self.db, 1, 3))

    def test_mystery_mode_hides_photo_files_but_not_owners(self):
        self.assertFalse(can_view_profile_photo(1, 2, "2099-01-01 00:00:00"))
        self.assertTrue(can_view_profile_photo(2, 2, "2099-01-01 00:00:00"))
        self.assertFalse(can_view_photo_file(self.db, 1, "photo-secret"))
        self.assertTrue(can_view_photo_file(self.db, 2, "photo-secret"))
        self.assertFalse(can_view_photo_file(self.db, 1, "not-a-profile-photo"))

    def test_invalid_mystery_expiry_fails_closed(self):
        self.assertTrue(is_mystery_active("not-a-date"))

    async def test_signed_profile_hides_mystery_photo_and_rejects_blocked_viewer(self):
        expiry = int(time.time()) + 600
        signature = main.profile_sig(1, 2, expiry)
        with (
            patch.object(
                main, "get_conn", side_effect=lambda: NonClosingConnection(self.db)
            ),
            patch.object(main, "_photo_b64", new=AsyncMock()) as photo,
        ):
            response = await main.profile_page(2, 1, expiry, signature)
            self.assertIn(b"Hidden profile", response.body)
            self.assertNotIn(b"photo-secret", response.body)
            photo.assert_not_awaited()

            self.db.execute(
                "INSERT INTO user_blocks (blocker_id,blocked_id) VALUES (2,1)"
            )
            with self.assertRaises(HTTPException):
                await main.profile_page(2, 1, expiry, signature)

    async def test_signed_profile_shows_public_trust_badge_but_private_breakdown(self):
        expiry = int(time.time()) + 600
        store = SimpleNamespace(
            initialized=True,
            get_trust_breakdown=lambda user_id: {
                "score": 62,
                "reachability_adjustment": 1,
                "grateful_count": 4,
                "awkward_count": 2,
            },
        )
        with (
            patch.object(
                main, "get_conn", side_effect=lambda: NonClosingConnection(self.db)
            ),
            patch.object(main, "_photo_b64", new=AsyncMock(return_value="")),
            patch("feature_store.get_feature_store", return_value=store),
        ):
            public = await main.profile_page(
                2, 1, expiry, main.profile_sig(1, 2, expiry)
            )
            own = await main.profile_page(
                2, 2, expiry, main.profile_sig(2, 2, expiry)
            )

        self.assertIn(b"Trust score", public.body)
        self.assertIn(b"62", public.body)
        self.assertNotIn(b"Trust Breakdown", public.body)
        self.assertIn(b"Trust Breakdown", own.body)
        self.assertIn(b"Grateful feedback: 4", own.body)
        self.assertIn(b"Awkward feedback: 2", own.body)

    async def test_profile_api_returns_trust_score_after_privacy_check(self):
        store = SimpleNamespace(
            initialized=True,
            get_trust_breakdown=lambda user_id: {"score": 62},
        )
        with (
            patch.object(profiles.ratelimit, "allow", return_value=True),
            patch("feature_store.get_feature_store", return_value=store),
        ):
            response = await profiles.view_profile(
                2, None, self.db, SimpleNamespace(id=1)
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["trust_score"], 62)

    async def test_photo_proxy_rejects_mystery_photo_before_telegram_fetch(self):
        request = object()
        with (
            patch.object(
                main.auth,
                "get_current_user",
                new=AsyncMock(return_value=SimpleNamespace(id=1)),
            ),
            patch.object(main.os, "getenv", return_value="telegram-token"),
            patch.object(main.httpx, "AsyncClient") as client,
        ):
            response = await main.proxy_photo("photo-secret", request, self.db)

        self.assertEqual(response.status_code, 404)
        client.assert_not_called()

    async def test_auth_database_failure_is_a_sanitized_service_error(self):
        class FailingDatabase:
            def execute(self, *_args, **_kwargs):
                raise RuntimeError("sensitive query parameters")

        request = SimpleNamespace(
            cookies={"token": auth.create_token(1)},
            headers={},
        )
        with self.assertRaises(HTTPException) as raised:
            await auth.get_current_user(request, FailingDatabase())

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(
            raised.exception.detail,
            "authentication_service_unavailable",
        )


if __name__ == "__main__":
    unittest.main()
