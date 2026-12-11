import os
import sqlite3
import unittest
from datetime import datetime
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "unit-test-only")

from routers import payment


class TestDatabase:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                telegram_id TEXT NOT NULL,
                is_premium INTEGER DEFAULT 0,
                super_likes_left INTEGER DEFAULT 0,
                daily_swipes INTEGER DEFAULT 0,
                premium_until TEXT DEFAULT '',
                is_approved INTEGER DEFAULT 1,
                is_blocked INTEGER DEFAULT 0,
                is_rejected INTEGER DEFAULT 0,
                age INTEGER DEFAULT 21
            );
            CREATE TABLE star_purchases (
                purchase_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                telegram_user_id TEXT NOT NULL,
                product TEXT NOT NULL,
                target_id INTEGER,
                amount_stars INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                paid_at TEXT DEFAULT ''
            );
            CREATE TABLE telegram_star_payments (
                charge_id TEXT PRIMARY KEY,
                purchase_id TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                telegram_user_id TEXT NOT NULL,
                amount_stars INTEGER NOT NULL,
                currency TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE premium_grants (
                purchase_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                premium_until TEXT NOT NULL
            );
            CREATE TABLE boost_grants (
                purchase_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE unlocked_likes (
                user_id INTEGER NOT NULL,
                liker_id INTEGER NOT NULL,
                purchase_id TEXT NOT NULL UNIQUE,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, liker_id)
            );
            CREATE TABLE likes (
                from_user INTEGER NOT NULL,
                to_user INTEGER NOT NULL
            );
            CREATE TABLE user_blocks (
                blocker_id INTEGER NOT NULL,
                blocked_id INTEGER NOT NULL
            );
            CREATE TABLE skips (
                user_id INTEGER NOT NULL,
                skipped_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, skipped_id)
            );
            """
        )
        self.connection.execute(
            "INSERT INTO users (id,telegram_id) VALUES (1,'100')"
        )
        self.connection.commit()

    def execute(self, query, params=()):
        return self.connection.execute(query, params)

    def begin(self):
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN")

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        pass


class FakeBot:
    def __init__(self):
        self.invoice = None

    async def send_invoice(self, **kwargs):
        self.invoice = kwargs


class StarPaymentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TestDatabase()

    def add_purchase(self, product, amount, target_id=None, purchase_id="purchase-1"):
        self.db.execute(
            """INSERT INTO star_purchases
               (purchase_id,user_id,telegram_user_id,product,target_id,amount_stars)
               VALUES (?,?,?,?,?,?)""",
            (purchase_id, 1, "100", product, target_id, amount),
        )
        self.db.commit()
        return f"{product}:{purchase_id}"

    async def test_unified_invoice_tracks_a_single_use_boost_purchase(self):
        bot = FakeBot()
        with patch.object(payment, "get_conn", return_value=self.db):
            payload = await payment.send_star_invoice(
                "100", "Boost", "boost_30m", 35, bot=bot
            )

        self.assertRegex(payload, r"^boost_30m:[0-9a-f]{32}$")
        self.assertEqual(bot.invoice["payload"], payload)
        self.assertEqual(bot.invoice["currency"], "XTR")
        self.assertEqual(bot.invoice["prices"][0]["amount"], 35)
        self.assertEqual(
            self.db.execute(
                "SELECT product,status FROM star_purchases"
            ).fetchone(),
            ("boost_30m", "pending"),
        )

    def test_checkout_rejects_wrong_owner_and_amount(self):
        payload = self.add_purchase("boost_30m", 35)

        self.assertIsNone(
            payment.validate_star_checkout(payload, "999", "XTR", 35, self.db)
        )
        self.assertIsNone(
            payment.validate_star_checkout(payload, "100", "XTR", 15, self.db)
        )
        purchase = payment.validate_star_checkout(
            payload, "100", "XTR", 35, self.db
        )
        self.assertEqual(purchase["product"], "boost_30m")

    def test_paid_boost_is_fulfilled_once_per_charge(self):
        payload = self.add_purchase("boost_30m", 35)

        purchase = payment.handle_successful_payment(
            "100", payload, "charge-1", "XTR", 35, self.db
        )
        duplicate = payment.handle_successful_payment(
            "100", payload, "charge-1", "XTR", 35, self.db
        )

        self.assertEqual(purchase["status"], "completed")
        self.assertRegex(purchase["boost_expires_at"], r"^\d{4}-\d\d-\d\d ")
        self.assertIsNone(duplicate)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM telegram_star_payments").fetchone()[0],
            1,
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM boost_grants").fetchone()[0],
            1,
        )

    def test_paid_boost_extends_an_active_paid_boost(self):
        first_payload = self.add_purchase("boost_30m", 35, purchase_id="first")
        first = payment.handle_successful_payment(
            "100", first_payload, "charge-first", "XTR", 35, self.db
        )
        second_payload = self.add_purchase(
            "boost_30m", 35, purchase_id="second"
        )

        second = payment.handle_successful_payment(
            "100", second_payload, "charge-second", "XTR", 35, self.db
        )

        first_expiry = datetime.strptime(
            first["boost_expires_at"], "%Y-%m-%d %H:%M:%S"
        )
        second_expiry = datetime.strptime(
            second["boost_expires_at"], "%Y-%m-%d %H:%M:%S"
        )
        self.assertGreater(second_expiry, first_expiry)

    def test_charge_id_cannot_be_reused_for_another_purchase(self):
        first_payload = self.add_purchase("boost_30m", 35, purchase_id="first")
        second_payload = self.add_purchase(
            "boost_30m", 35, purchase_id="second"
        )
        payment.handle_successful_payment(
            "100", first_payload, "reused-charge", "XTR", 35, self.db
        )

        rejected = payment.handle_successful_payment(
            "100", second_payload, "reused-charge", "XTR", 35, self.db
        )

        self.assertIsNone(rejected)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM boost_grants").fetchone()[0],
            1,
        )

    def test_legacy_premium_invoice_is_migrated_and_granted_once(self):
        normalized = payment.normalize_legacy_premium_payment(
            "premium:monthly:1", "100", "legacy-charge", "XTR", 150, self.db
        )
        purchase = payment.handle_successful_payment(
            "100", normalized, "legacy-charge", "XTR", 150, self.db
        )
        duplicate_payload = payment.normalize_legacy_premium_payment(
            "premium:monthly:1", "100", "legacy-charge", "XTR", 150, self.db
        )
        duplicate = payment.handle_successful_payment(
            "100", duplicate_payload, "legacy-charge", "XTR", 150, self.db
        )

        self.assertEqual(purchase["product"], "premium_monthly")
        self.assertIsNone(duplicate)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM premium_grants").fetchone()[0],
            1,
        )
        self.assertIsNone(
            payment.normalize_legacy_premium_payment(
                "premium:monthly:1", "999", "charge-other", "XTR", 150, self.db
            )
        )

    def test_reveal_unlocks_only_the_purchased_liker(self):
        self.db.execute(
            "INSERT INTO users (id,telegram_id) VALUES (2,'200')"
        )
        self.db.execute("INSERT INTO likes (from_user,to_user) VALUES (2,1)")
        payload = self.add_purchase("reveal_like", 15, target_id=2)

        purchase = payment.handle_successful_payment(
            "100", payload, "charge-reveal", "XTR", 15, self.db
        )

        self.assertEqual(purchase["status"], "completed")
        self.assertEqual(
            self.db.execute(
                "SELECT user_id,liker_id FROM unlocked_likes"
            ).fetchone(),
            (1, 2),
        )

    def test_rewind_deletes_only_the_skipped_profile_bought(self):
        self.db.execute("INSERT INTO skips (user_id,skipped_id) VALUES (1,2)")
        self.db.execute("INSERT INTO skips (user_id,skipped_id) VALUES (1,3)")
        payload = self.add_purchase("rewind_last", 10, target_id=3)

        purchase = payment.handle_successful_payment(
            "100", payload, "charge-rewind", "XTR", 10, self.db
        )

        self.assertEqual(purchase["status"], "completed")
        self.assertEqual(
            self.db.execute(
                "SELECT skipped_id FROM skips WHERE user_id=1"
            ).fetchall(),
            [(2,)],
        )

    def test_icebreaker_payment_waits_for_note_without_second_charge(self):
        self.db.execute(
            "INSERT INTO users (id,telegram_id) VALUES (2,'200')"
        )
        payload = self.add_purchase("icebreaker", 20, target_id=2)

        purchase = payment.handle_successful_payment(
            "100", payload, "charge-note", "XTR", 20, self.db
        )

        self.assertEqual(purchase["status"], "awaiting_note")
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM telegram_star_payments").fetchone()[0],
            1,
        )


if __name__ == "__main__":
    unittest.main()
