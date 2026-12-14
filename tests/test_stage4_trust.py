import os
import secrets
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

from feature_store import FeatureStore, OutboxConflictError
from routers import chat


class MockGroqResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return {
            "choices": [{
                "message": {"content": '{"assessment":"supportive"}'}
            }]
        }


class MockGroqClient:
    last_payload = None
    last_trust_env = None

    def __init__(self, timeout, trust_env):
        self.timeout = timeout
        self.trust_env = trust_env

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, headers, json):
        type(self).last_payload = json
        type(self).last_trust_env = self.trust_env
        return MockGroqResponse()


class Stage4TrustTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.store = FeatureStore(
            path=root / "features.db",
            local_primary_path=root / "primary.db",
        )
        self.store.initialize()
        self.db = sqlite3.connect(":memory:")
        self.db.execute(
            """CREATE TABLE chat_sessions (
                   id INTEGER PRIMARY KEY,
                   user1_id INTEGER NOT NULL,
                   user2_id INTEGER NOT NULL,
                   user1_tg_id TEXT NOT NULL,
                   user2_tg_id TEXT NOT NULL,
                   is_active INTEGER NOT NULL,
                   expires_at TEXT,
                   loop_paused INTEGER NOT NULL DEFAULT 0
               )"""
        )
        self.db.execute(
            """CREATE TABLE user_blocks (
                   blocker_id INTEGER NOT NULL,
                   blocked_id INTEGER NOT NULL
               )"""
        )
        self.db.execute(
            """CREATE TABLE chat_messages (
                   id INTEGER PRIMARY KEY,
                   session_id INTEGER NOT NULL,
                   sender_tg_id TEXT NOT NULL,
                   message TEXT NOT NULL
               )"""
        )
        self.db.execute(
            """INSERT INTO chat_sessions
               (id,user1_id,user2_id,user1_tg_id,user2_tg_id,is_active,expires_at)
               VALUES (8,1,2,'tg-1','tg-2',1,'2999-01-01 00:00:00')"""
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.tempdir.cleanup()

    def test_active_chat_feedback_markup_is_session_scoped(self):
        buttons = chat._chat_feedback_markup(8, "en")["inline_keyboard"][0]

        self.assertEqual(len(buttons), 2)
        self.assertIn("Awkward", buttons[0]["text"])
        self.assertIn("Grateful", buttons[1]["text"])
        self.assertEqual(
            [button["callback_data"] for button in buttons],
            ["chatfeedback:awkward:8", "chatfeedback:grateful:8"],
        )

    def test_trust_feedback_is_idempotent_cooldown_limited_and_bounded(self):
        self.store.cache_candidates(88, [{"id": 2, "name": "Target"}])
        first = self.store.apply_chat_feedback(
            2, 1, 8, "awkward", "concerning", "feedback-1"
        )
        replay = self.store.apply_chat_feedback(
            2, 1, 8, "awkward", "concerning", "feedback-1"
        )
        with self.assertRaises(OutboxConflictError):
            self.store.apply_chat_feedback(
                2, 1, 8, "grateful", "supportive", "feedback-1"
            )
        cooldown = self.store.apply_chat_feedback(
            2, 1, 8, "grateful", "supportive", "feedback-2"
        )

        self.assertEqual(
            first,
            {
                "status": "applied",
                "score": 48,
                "reachability_adjustment": -1,
                "delta": -2,
            },
        )
        self.assertEqual(replay["status"], "duplicate")
        self.assertEqual(cooldown["status"], "cooldown")
        self.assertEqual(
            self.store.check_chat_feedback_eligibility(1, 8, "feedback-1"),
            "duplicate",
        )
        self.assertEqual(
            self.store.get_trust_breakdown(2),
            {
                "score": 48,
                "reachability_adjustment": -1,
                "grateful_count": 0,
                "awkward_count": 1,
            },
        )
        self.assertEqual(self.store.pending_outbox_count(), 1)
        self.assertEqual(self.store.get_candidate_cache(88), [])

    def test_daily_feedback_limit_and_score_reachability_bounds(self):
        for session_id in (10, 11, 12):
            result = self.store.apply_chat_feedback(
                2, 1, session_id, "grateful", "supportive",
                f"daily-{session_id}",
            )
            self.assertEqual(result["status"], "applied")
        limited = self.store.apply_chat_feedback(
            2, 1, 13, "grateful", "supportive", "daily-limited"
        )
        self.assertEqual(limited["status"], "rate_limited")

        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                """INSERT INTO trust_scores
                   (user_id,score,reachability_adjustment) VALUES (9,99,2)"""
            )
        bounded = self.store.apply_chat_feedback(
            9, 8, 20, "grateful", "supportive", "bounded-score"
        )
        self.assertEqual(bounded["score"], 100)
        self.assertEqual(bounded["reachability_adjustment"], 2)
        self.assertEqual(bounded["delta"], 1)
        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                """UPDATE trust_scores SET score=1,reachability_adjustment=-2
                   WHERE user_id=9"""
            )
        lower = self.store.apply_chat_feedback(
            9, 8, 21, "awkward", "concerning", "bounded-low"
        )
        self.assertEqual(lower["score"], 0)
        self.assertEqual(lower["reachability_adjustment"], -2)
        self.assertEqual(lower["delta"], -1)

    def test_trust_update_and_outbox_are_atomic(self):
        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                """CREATE TRIGGER fail_trust_outbox
                   BEFORE INSERT ON outbox
                   WHEN NEW.entity_type='trust_score.update'
                   BEGIN SELECT RAISE(ABORT,'simulated outbox failure'); END"""
            )

        with self.assertRaises(sqlite3.IntegrityError):
            self.store.apply_chat_feedback(
                2, 1, 8, "grateful", "supportive", "feedback-atomic"
            )

        self.assertEqual(
            self.store.get_trust_breakdown(2),
            {
                "score": 50,
                "reachability_adjustment": 0,
                "grateful_count": 0,
                "awkward_count": 0,
            },
        )
        self.assertEqual(self.store.pending_outbox_count(), 0)

    def test_explicit_reporter_misuse_penalizes_reporter_not_partner(self):
        result = self.store.apply_chat_feedback(
            2,
            1,
            8,
            "awkward",
            "reporter_misuse",
            "feedback-misuse",
        )

        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["score"], 49)
        self.assertEqual(result["delta"], -1)
        self.assertEqual(self.store.get_trust_breakdown(1)["score"], 49)
        self.assertEqual(self.store.get_trust_breakdown(2)["score"], 50)
        with sqlite3.connect(self.store.path) as connection:
            row = connection.execute(
                """SELECT user_id,reason,delta FROM trust_score_events
                   WHERE event_id='feedback-misuse'"""
            ).fetchone()
        self.assertEqual(row, (1, "chat_feedback_misuse", -1))

    def test_unclear_awkward_feedback_is_recorded_without_score_penalty(self):
        result = self.store.apply_chat_feedback(
            2,
            1,
            8,
            "awkward",
            "mutual_or_unclear",
            "feedback-unclear",
        )

        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["score"], 50)
        self.assertEqual(result["delta"], 0)
        self.assertEqual(self.store.get_trust_breakdown(2)["awkward_count"], 1)

    async def test_recent_context_is_limited_and_ai_payload_contains_only_signal_and_context(self):
        for index in range(6):
            message = "x" * 400 if index == 5 else f"message {index}"
            self.db.execute(
                """INSERT INTO chat_messages
                   (session_id,sender_tg_id,message) VALUES (8,?,?)""",
                ("tg-1" if index % 2 == 0 else "tg-2", message),
            )
        self.db.execute(
            """INSERT INTO chat_messages
               (session_id,sender_tg_id,message)
               VALUES (8,'tg-1','[message deleted]')"""
        )
        context = chat._bounded_feedback_context(
            self.db, 8, "tg-1", "tg-2"
        )
        self.assertEqual(len(context), 4)
        self.assertTrue(all(len(item["text"]) <= 240 for item in context))
        self.assertEqual(context[0]["text"], "message 2")
        self.assertEqual(len(context[-1]["text"]), 240)
        self.assertNotIn("tg-1", json.dumps(context))

        with (
            patch.object(
                chat,
                "CHAT_EVALUATOR_URL",
                "http://127.0.0.1:1234/v1/chat/completions",
            ),
            patch.object(chat, "CHAT_EVALUATOR_MODEL", "test-model"),
            patch("httpx.AsyncClient", MockGroqClient),
        ):
            assessment = await chat._evaluate_chat_feedback("grateful", context)

        self.assertEqual(assessment, "supportive")
        self.assertFalse(MockGroqClient.last_trust_env)
        sent = json.loads(
            MockGroqClient.last_payload["messages"][1]["content"]
        )
        self.assertEqual(
            set(sent),
            {"feedback_signal", "recent_messages"},
        )
        self.assertEqual(sent["feedback_signal"], "grateful")
        self.assertEqual(sent["recent_messages"], context)

    async def test_external_chat_evaluator_is_not_called_without_provider_config(self):
        with (
            patch.object(
                chat,
                "CHAT_EVALUATOR_URL",
                "https://api.example.test/v1/chat/completions",
            ),
            patch("httpx.AsyncClient") as client,
        ):
            result = await chat._evaluate_chat_feedback("awkward", [])

        self.assertEqual(result, "mutual_or_unclear")
        client.assert_not_called()

    async def test_feedback_requires_active_session_member_before_ai_or_score_write(self):
        self.db.executemany(
            """INSERT INTO chat_messages (session_id,sender_tg_id,message)
               VALUES (8,?,?)""",
            [("tg-1", "hello"), ("tg-2", "hi")],
        )
        with (
            patch("feature_store.get_feature_store", return_value=self.store),
            patch.object(chat, "_evaluate_chat_feedback",
                         new_callable=AsyncMock, return_value="neutral") as evaluate,
        ):
            result = await chat.process_chat_feedback(
                self.db, 8, "tg-1", "grateful", "chat-feedback-1"
            )
            forbidden = await chat.process_chat_feedback(
                self.db, 8, "tg-outsider", "grateful", "chat-feedback-2"
            )
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["score"], 51)
        self.assertEqual(forbidden["status"], "forbidden")
        evaluate.assert_awaited_once()
        remote = sqlite3.connect(":memory:")
        remote.execute(
            """CREATE TABLE feature_events (
                   event_id TEXT PRIMARY KEY,
                   entity_type TEXT NOT NULL,
                   entity_id TEXT NOT NULL,
                   payload_json TEXT NOT NULL,
                   created_at TEXT NOT NULL
               )"""
        )
        self.store.sync_outbox_once(remote_connection=remote)
        payload = remote.execute(
            "SELECT entity_type,payload_json FROM feature_events"
        ).fetchone()
        self.assertEqual(payload[0], "trust_score.update")
        self.assertNotIn("hello", payload[1])
        self.assertNotIn("hi", payload[1])
        synced_feedback = json.loads(payload[1])
        self.assertEqual(synced_feedback["score"], 51)
        self.assertEqual(synced_feedback["delta"], 1)
        remote.close()

        self.db.execute("UPDATE chat_sessions SET is_active=0 WHERE id=8")
        self.db.commit()
        with (
            patch("feature_store.get_feature_store", return_value=self.store),
            patch.object(chat, "_evaluate_chat_feedback",
                         new_callable=AsyncMock) as inactive_evaluate,
        ):
            inactive = await chat.process_chat_feedback(
                self.db, 8, "tg-1", "awkward", "chat-feedback-3"
            )
        self.assertEqual(inactive["status"], "inactive")
        inactive_evaluate.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
