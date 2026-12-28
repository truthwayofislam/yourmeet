import os
import secrets
import sqlite3
import unittest

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

from routers.auth import _delete_user_data


class AccountDeletionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY);
            CREATE TABLE likes (from_user INTEGER, to_user INTEGER);
            CREATE TABLE intro_messages (from_user INTEGER, to_user INTEGER);
            CREATE TABLE matches (
                id INTEGER PRIMARY KEY, user1_id INTEGER, user2_id INTEGER
            );
            CREATE TABLE skips (user_id INTEGER, skipped_id INTEGER);
            CREATE TABLE skip_events (user_id INTEGER, target_id INTEGER);
            CREATE TABLE referrals (referrer_id INTEGER, referred_id INTEGER);
            CREATE TABLE reports (reporter_id INTEGER, reported_id INTEGER);
            CREATE TABLE user_blocks (blocker_id INTEGER, blocked_id INTEGER);
            CREATE TABLE user_views (viewer_id INTEGER, viewed_id INTEGER);
            CREATE TABLE unlocked_likes (user_id INTEGER, liker_id INTEGER);
            CREATE TABLE chat_sessions (
                id INTEGER PRIMARY KEY, user1_id INTEGER, user2_id INTEGER
            );
            CREATE TABLE chat_messages (session_id INTEGER, message TEXT);
            CREATE TABLE vibe_answers (match_id INTEGER, user_id INTEGER);
            CREATE TABLE vibe_scores (match_id INTEGER);
            CREATE TABLE reengagement_deliveries (user_id INTEGER);
            CREATE TABLE random_letters (
                sender_id INTEGER, recipient_id INTEGER, message TEXT
            );

            INSERT INTO users VALUES (1);
            INSERT INTO users VALUES (2);
            INSERT INTO users VALUES (3);
            INSERT INTO likes VALUES (1,2);
            INSERT INTO likes VALUES (2,3);
            INSERT INTO intro_messages VALUES (1,2);
            INSERT INTO matches VALUES (10,1,2);
            INSERT INTO matches VALUES (11,2,3);
            INSERT INTO skips VALUES (1,3);
            INSERT INTO skip_events VALUES (1,3);
            INSERT INTO referrals VALUES (1,2);
            INSERT INTO reports VALUES (1,3);
            INSERT INTO user_blocks VALUES (1,3);
            INSERT INTO user_views VALUES (2,1);
            INSERT INTO unlocked_likes VALUES (1,2);
            INSERT INTO chat_sessions VALUES (20,1,2);
            INSERT INTO chat_sessions VALUES (21,2,3);
            INSERT INTO chat_messages VALUES (20,'private');
            INSERT INTO chat_messages VALUES (21,'keep');
            INSERT INTO vibe_answers VALUES (10,1);
            INSERT INTO vibe_answers VALUES (10,2);
            INSERT INTO vibe_answers VALUES (11,2);
            INSERT INTO vibe_scores VALUES (10);
            INSERT INTO vibe_scores VALUES (11);
            INSERT INTO reengagement_deliveries VALUES (1);
            INSERT INTO random_letters VALUES (1,2,'private letter');
            INSERT INTO random_letters VALUES (3,1,'another letter');
            """
        )

    def tearDown(self):
        self.db.close()

    def test_deletion_removes_related_records_and_preserves_unrelated_data(self):
        _delete_user_data(self.db, 1)

        remaining_rows = {
            "users": 2,
            "likes": 1,
            "intro_messages": 0,
            "matches": 1,
            "skips": 0,
            "skip_events": 0,
            "referrals": 0,
            "reports": 0,
            "user_blocks": 0,
            "user_views": 0,
            "unlocked_likes": 0,
            "chat_sessions": 1,
            "chat_messages": 1,
            "reengagement_deliveries": 0,
            "random_letters": 0,
        }
        for table, expected_count in remaining_rows.items():
            self.assertEqual(
                self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],
                expected_count,
                table,
            )

        self.assertEqual(
            self.db.execute(
                "SELECT match_id,user_id FROM vibe_answers ORDER BY match_id,user_id"
            ).fetchall(),
            [(11, 2)],
        )
        self.assertEqual(
            self.db.execute("SELECT match_id FROM vibe_scores").fetchall(),
            [(11,)],
        )
        self.assertEqual(
            self.db.execute("SELECT id FROM users").fetchall(),
            [(2,), (3,)],
        )


if __name__ == "__main__":
    unittest.main()
