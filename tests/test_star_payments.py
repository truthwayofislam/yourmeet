import os
import secrets
import sqlite3
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

import bot
from database import DuplicateError
from routers import payment
from routers.chat import notify_expiring_sessions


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
                swipe_bonus_remaining INTEGER DEFAULT 0,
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
                target_event_id TEXT DEFAULT '',
                amount_stars INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                paid_at TEXT DEFAULT ''
            );
            CREATE UNIQUE INDEX idx_test_pending_rewind_event
                ON star_purchases(target_event_id)
                WHERE product='rewind_last' AND status='pending'
                  AND target_event_id<>'';
            CREATE TABLE telegram_star_payments (
                charge_id TEXT PRIMARY KEY,
                purchase_id TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                telegram_user_id TEXT NOT NULL,
                amount_stars INTEGER NOT NULL,
                currency TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE telegram_star_refunds (
                purchase_id TEXT PRIMARY KEY,
                charge_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending',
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
            CREATE TABLE chat_sessions (
                id INTEGER PRIMARY KEY,
                user1_id INTEGER NOT NULL,
                user2_id INTEGER NOT NULL,
                user1_tg_id TEXT NOT NULL,
                user2_tg_id TEXT NOT NULL,
                is_premium_chat INTEGER DEFAULT 0,
                expires_at TEXT,
                is_active INTEGER DEFAULT 1,
                extension_notified INTEGER DEFAULT 0,
                random_letter_id INTEGER DEFAULT 0
            );
            CREATE TABLE chat_purchase_grants (
                purchase_id TEXT PRIMARY KEY,
                session_id INTEGER NOT NULL,
                product TEXT NOT NULL,
                expires_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE UNIQUE INDEX idx_chat_unlimited_once
                ON chat_purchase_grants(session_id) WHERE product='chat_unlimited';
            CREATE TABLE matches (
                id INTEGER PRIMARY KEY,
                user1_id INTEGER NOT NULL,
                user2_id INTEGER NOT NULL
            );
            CREATE TABLE random_letters (
                id INTEGER PRIMARY KEY,
                sender_id INTEGER NOT NULL,
                recipient_id INTEGER NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE unlocked_likes (
                user_id INTEGER NOT NULL,
                liker_id INTEGER NOT NULL,
                purchase_id TEXT NOT NULL UNIQUE,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, liker_id)
            );
            CREATE TABLE likes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_user INTEGER NOT NULL,
                to_user INTEGER NOT NULL,
                is_super INTEGER DEFAULT 0
            );
            CREATE TABLE user_blocks (
                blocker_id INTEGER NOT NULL,
                blocked_id INTEGER NOT NULL
            );
            CREATE TABLE reports (
                reporter_id INTEGER NOT NULL,
                reported_id INTEGER NOT NULL,
                reason TEXT
            );
            CREATE TABLE skips (
                user_id INTEGER NOT NULL,
                skipped_id INTEGER NOT NULL,
                skip_event_id TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, skipped_id)
            );
            """
        )
        self.connection.execute(
            "INSERT INTO users (id,telegram_id) VALUES (1,'100')"
        )
        self.connection.commit()

    def execute(self, query, params=()):
        try:
            return self.connection.execute(query, params)
        except sqlite3.IntegrityError as e:
            raise DuplicateError(str(e)) from e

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

    def tearDown(self):
        self.db.connection.close()

    def add_purchase(
        self, product, amount, target_id=None, purchase_id="purchase-1",
        target_event_id="",
    ):
        self.db.execute(
            """INSERT INTO star_purchases
               (purchase_id,user_id,telegram_user_id,product,target_id,
                target_event_id,amount_stars)
               VALUES (?,?,?,?,?,?,?)""",
            (
                purchase_id, 1, "100", product, target_id,
                target_event_id, amount,
            ),
        )
        self.db.commit()
        return f"{product}:{purchase_id}"

    def add_chat_session(
        self,
        session_id=500,
        expires_at="2099-01-01 12:00:00",
        is_active=1,
        matched=True,
        random_letter_id=0,
    ):
        self.db.execute("INSERT INTO users (id,telegram_id) VALUES (2,'200')")
        if matched:
            self.db.execute(
                "INSERT INTO matches (id,user1_id,user2_id) VALUES (1,1,2)"
            )
        self.db.execute(
            """INSERT INTO chat_sessions
               (id,user1_id,user2_id,user1_tg_id,user2_tg_id,is_premium_chat,
               expires_at,is_active,random_letter_id)
               VALUES (?,?,?,'100','200',0,?,?,?)""",
            (session_id, 1, 2, expires_at, is_active, random_letter_id),
        )
        if random_letter_id:
            self.db.execute(
               "INSERT INTO random_letters VALUES (?,?,?,'sent')",
               (random_letter_id, 1, 2),
            )
        self.db.commit()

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

    async def test_rewind_without_a_previous_skip_is_rejected_before_invoice(self):
        bot_client = FakeBot()
        with patch.object(payment, "get_conn", return_value=self.db):
            with self.assertRaises(ValueError):
                await payment.send_star_invoice(
                    "100", "Rewind", "rewind_last", 10, bot=bot_client
                )

        self.assertIsNone(bot_client.invoice)

    async def test_chat_extension_applies_to_both_and_duplicate_delivery_does_not_stack(self):
        self.add_chat_session()
        bot_client = FakeBot()
        with patch.object(payment, "get_conn", return_value=self.db):
            payload = await payment.send_star_invoice(
                "100",
                "Extend chat",
                "chat_extend_30m",
                15,
                target_id=500,
                bot=bot_client,
            )
        self.assertEqual(bot_client.invoice["prices"][0]["amount"], 15)

        with self.subTest("first payment"):
            purchase = payment.handle_successful_payment(
                "100", payload, "chat-charge", "XTR", 15, self.db
            )
        duplicate = payment.handle_successful_payment(
            "100", payload, "chat-charge", "XTR", 15, self.db
        )

        self.assertEqual(purchase["status"], "completed")
        self.assertIsNone(duplicate)
        self.assertEqual(
            self.db.execute(
                "SELECT expires_at,is_active FROM chat_sessions WHERE id=500"
            ).fetchone(),
            ("2099-01-01 12:30:00", 1),
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM chat_purchase_grants").fetchone()[0],
            1,
        )

    async def test_chat_unlimited_reactivates_expired_match_for_both_users(self):
        self.add_chat_session(
            expires_at="2000-01-01 00:00:00",
            is_active=0,
        )
        bot_client = FakeBot()
        with patch.object(payment, "get_conn", return_value=self.db):
            payload = await payment.send_star_invoice(
                "100",
                "Unlimited chat",
                "chat_unlimited",
                40,
                target_id=500,
                bot=bot_client,
            )

        purchase = payment.handle_successful_payment(
            "100", payload, "unlimited-charge", "XTR", 40, self.db
        )

        self.assertEqual(purchase["status"], "completed")
        self.assertEqual(
            self.db.execute(
                "SELECT is_premium_chat,expires_at,is_active "
                "FROM chat_sessions WHERE id=500"
            ).fetchone(),
            (1, None, 1),
        )

    async def test_chat_extension_invoice_rejects_unmatched_session(self):
        self.add_chat_session(matched=False)
        bot_client = FakeBot()
        with patch.object(payment, "get_conn", return_value=self.db):
            with self.assertRaises(ValueError):
                await payment.send_star_invoice(
                    "100",
                    "Extend chat",
                    "chat_extend_30m",
                    15,
                    target_id=500,
                    bot=bot_client,
                )
        self.assertIsNone(bot_client.invoice)

    async def test_letter_chat_can_use_existing_paid_extension_products(self):
        self.add_chat_session(matched=False, random_letter_id=900)
        bot_client = FakeBot()
        with patch.object(payment, "get_conn", return_value=self.db):
            payload = await payment.send_star_invoice(
                "100",
                "Extend letter chat",
                "chat_extend_30m",
                15,
                target_id=500,
                bot=bot_client,
            )

        purchase = payment.handle_successful_payment(
            "100", payload, "letter-chat-charge", "XTR", 15, self.db
        )

        self.assertEqual(purchase["status"], "completed")
        self.assertEqual(
            self.db.execute(
                "SELECT expires_at,is_active FROM chat_sessions WHERE id=500"
            ).fetchone(),
            ("2099-01-01 12:30:00", 1),
        )

    async def test_chat_payment_after_unmatch_is_claimed_for_one_refund(self):
        self.add_chat_session()
        bot_client = FakeBot()
        with patch.object(payment, "get_conn", return_value=self.db):
            payload = await payment.send_star_invoice(
                "100",
                "Extend chat",
                "chat_extend_30m",
                15,
                target_id=500,
                bot=bot_client,
            )
        self.db.execute("DELETE FROM matches")
        self.db.commit()

        purchase = payment.handle_successful_payment(
            "100", payload, "unmatched-chat-charge", "XTR", 15, self.db
        )
        duplicate = payment.handle_successful_payment(
            "100", payload, "unmatched-chat-charge", "XTR", 15, self.db
        )

        self.assertEqual(purchase["status"], "refund_pending")
        self.assertTrue(purchase["refund_claimed"])
        self.assertIsNone(duplicate)
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM telegram_star_refunds"
            ).fetchone(),
            ("pending",),
        )
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM star_purchases"
            ).fetchone(),
            ("refund_pending",),
        )

    async def test_expiring_chat_offer_is_sent_once_to_each_match(self):
        self.add_chat_session(
            expires_at=(datetime.utcnow() + timedelta(seconds=30)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        )

        with patch(
            "routers.chat._notify_chat_expiring", new_callable=AsyncMock
        ) as notify:
            await notify_expiring_sessions(self.db)
            await notify_expiring_sessions(self.db)

        self.assertEqual(notify.await_count, 2)
        self.assertEqual(
            self.db.execute(
                "SELECT extension_notified FROM chat_sessions WHERE id=500"
            ).fetchone(),
            (1,),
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
        self.db.execute("INSERT INTO users (id,telegram_id) VALUES (2,'200')")
        self.db.execute("INSERT INTO users (id,telegram_id) VALUES (3,'300')")
        self.db.execute(
            """INSERT INTO skips (user_id,skipped_id,skip_event_id)
               VALUES (1,2,'event-2')"""
        )
        self.db.execute(
            """INSERT INTO skips (user_id,skipped_id,skip_event_id)
               VALUES (1,3,'event-3')"""
        )
        payload = self.add_purchase(
            "rewind_last", 10, target_id=3, target_event_id="event-3"
        )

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

    async def test_rewind_invoice_binds_to_specific_persisted_skip_event(self):
        self.db.execute(
            "INSERT INTO users (id,telegram_id) VALUES (2,'200')"
        )
        self.db.execute(
            """INSERT INTO skips (user_id,skipped_id,skip_event_id)
               VALUES (1,2,'skip-event-1')"""
        )
        bot_client = FakeBot()
        with patch.object(payment, "get_conn", return_value=self.db):
            payload = await payment.send_star_invoice(
                "100", "Rewind", "rewind_last", 10, bot=bot_client
            )

        purchase = self.db.execute(
            "SELECT target_id,target_event_id FROM star_purchases"
        ).fetchone()
        self.assertEqual(purchase, (2, "skip-event-1"))
        self.assertIsNotNone(
            payment.validate_star_checkout(payload, "100", "XTR", 10, self.db)
        )
        self.db.execute(
            "UPDATE skips SET skip_event_id='replacement-event' WHERE user_id=1 AND skipped_id=2"
        )
        self.db.commit()
        self.assertIsNone(
            payment.validate_star_checkout(payload, "100", "XTR", 10, self.db)
        )

    async def test_rewind_for_replaced_skip_claims_the_existing_safe_refund_path(self):
        self.db.execute(
            "INSERT INTO users (id,telegram_id) VALUES (2,'200')"
        )
        self.db.execute(
            """INSERT INTO skips (user_id,skipped_id,skip_event_id)
               VALUES (1,2,'skip-event-1')"""
        )
        bot_client = FakeBot()
        with patch.object(payment, "get_conn", return_value=self.db):
            payload = await payment.send_star_invoice(
                "100", "Rewind", "rewind_last", 10, bot=bot_client
            )
        self.db.execute(
            "UPDATE skips SET skip_event_id='replacement-event' WHERE user_id=1 AND skipped_id=2"
        )

        purchase = payment.handle_successful_payment(
            "100", payload, "rewind-stale-charge", "XTR", 10, self.db
        )

        self.assertEqual(purchase["status"], "refund_pending")
        self.assertTrue(purchase["refund_claimed"])
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM telegram_star_refunds"
            ).fetchone(),
            ("pending",),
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

    def test_refund_claim_prevents_second_refund_attempt(self):
        self.add_purchase("icebreaker", 20, target_id=2)
        self.db.execute(
            "UPDATE star_purchases SET status='refund_pending' WHERE purchase_id='purchase-1'"
        )
        self.db.commit()

        self.assertTrue(
            payment.claim_star_refund("purchase-1", "refund-charge", self.db)
        )
        self.assertFalse(
            payment.claim_star_refund("purchase-1", "refund-charge", self.db)
        )
        payment.finish_star_refund("purchase-1", self.db)

        self.assertEqual(
            self.db.execute(
                "SELECT status FROM telegram_star_refunds WHERE purchase_id='purchase-1'"
            ).fetchone(),
            ("refunded",),
        )
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM star_purchases WHERE purchase_id='purchase-1'"
            ).fetchone(),
            ("refunded",),
        )

    def test_refund_claim_does_not_commit_before_purchase_state_update(self):
        self.add_purchase("icebreaker", 20, target_id=2)
        self.db.begin()

        self.assertTrue(
            payment.claim_star_refund("purchase-1", "refund-charge", self.db)
        )
        self.assertTrue(self.db.connection.in_transaction)

        self.db.rollback()
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM telegram_star_refunds"
            ).fetchone()[0],
            0,
        )

    async def test_likes_empty_state_does_not_offer_reveal(self):
        message = SimpleNamespace(
            delete=AsyncMock(),
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=9)),
        )
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=100),
            effective_chat=SimpleNamespace(id=100),
        )
        ctx = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(
                send_chat_action=AsyncMock(),
                delete_message=AsyncMock(),
            ),
        )
        user = SimpleNamespace(id=1, language="en", is_premium=False)

        with (
            patch.object(bot, "_get_user", return_value=user),
            patch.object(bot, "_cleanup_chat", new_callable=AsyncMock),
            patch.object(bot, "_track_bot_message", new_callable=AsyncMock),
            patch("database.get_conn", return_value=self.db),
        ):
            await bot.cmd_likes(update, ctx)

        markup = message.reply_text.await_args.kwargs["reply_markup"]
        self.assertNotIn("reveal:", repr(markup))

    async def test_icebreaker_note_rejects_empty_and_overlong_input(self):
        for note in ("", "x" * 101):
            with self.subTest(length=len(note)):
                self.db.execute(
                    "INSERT INTO star_purchases "
                    "(purchase_id,user_id,telegram_user_id,product,target_id,amount_stars,status) "
                    "VALUES ('purchase-1',1,'100','icebreaker',2,20,'awaiting_note')"
                )
                self.db.commit()
                message = SimpleNamespace(
                    reply_text=AsyncMock(return_value=SimpleNamespace(message_id=10))
                )
                update = SimpleNamespace(
                    message=message,
                    effective_user=SimpleNamespace(id=100),
                )
                ctx = SimpleNamespace(user_data={})
                with (
                    patch.object(bot, "_track_bot_message", new_callable=AsyncMock),
                    patch("database.get_conn", return_value=self.db),
                ):
                    handled = await bot._process_icebreaker_note(update, ctx, note)

                self.assertTrue(handled)
                self.assertEqual(
                    self.db.execute(
                        "SELECT status,note FROM star_purchases WHERE purchase_id='purchase-1'"
                    ).fetchone(),
                    ("awaiting_note", ""),
                )
                self.db.execute("DELETE FROM star_purchases WHERE purchase_id='purchase-1'")
                self.db.commit()

    async def test_icebreaker_note_accepts_exactly_100_characters(self):
        self.db.execute(
            "INSERT INTO star_purchases "
            "(purchase_id,user_id,telegram_user_id,product,target_id,amount_stars,status) "
            "VALUES ('purchase-1',1,'100','icebreaker',2,20,'awaiting_note')"
        )
        self.db.commit()
        message = SimpleNamespace(
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=11))
        )
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=100),
        )
        ctx = SimpleNamespace(user_data={})
        note = "x" * 100
        with (
            patch.object(bot, "_get_user", return_value=None),
            patch.object(bot, "_track_bot_message", new_callable=AsyncMock),
            patch("database.get_conn", return_value=self.db),
        ):
            handled = await bot._process_icebreaker_note(update, ctx, note)

        self.assertTrue(handled)
        self.assertEqual(
            self.db.execute(
                "SELECT status,note FROM star_purchases WHERE purchase_id='purchase-1'"
            ).fetchone(),
            ("note_ready", note),
        )

    async def test_failed_like_transaction_is_not_treated_as_a_saved_like(self):
        class FailingBeginDatabase:
            def __init__(self):
                self.executed = False

            def begin(self):
                raise RuntimeError("private database detail")

            def execute(self, *_args, **_kwargs):
                self.executed = True
                raise AssertionError("query must not run without the transaction")

            def rollback(self):
                pass

            def close(self):
                pass

        db = FailingBeginDatabase()
        with patch("database.get_conn", return_value=db):
            result = await bot._do_like(
                SimpleNamespace(id=1, is_premium=True),
                2,
                is_super=False,
            )

        self.assertIsNone(result)
        self.assertFalse(db.executed)

    async def test_icebreaker_failure_keeps_note_ready_and_does_not_deliver(self):
        self.db.execute(
            "INSERT INTO users (id,telegram_id) VALUES (2,'200')"
        )
        self.db.execute(
            "INSERT INTO star_purchases "
            "(purchase_id,user_id,telegram_user_id,product,target_id,amount_stars,status,note) "
            "VALUES ('purchase-1',1,'100','icebreaker',2,20,'note_ready','hello')"
        )
        self.db.commit()
        message = SimpleNamespace(
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=15))
        )
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=100),
        )
        ctx = SimpleNamespace(user_data={})
        with (
            patch.object(bot, "_get_user", return_value=SimpleNamespace(id=1)),
            patch.object(bot, "_track_bot_message", new_callable=AsyncMock),
            patch.object(bot, "_do_like", new_callable=AsyncMock, return_value=None),
            patch.object(bot, "_send_liker_profile", new_callable=AsyncMock) as deliver,
            patch("database.get_conn", return_value=self.db),
            patch("database.USER_COLS", ["id"]),
        ):
            handled = await bot._process_icebreaker_note(update, ctx, "retry")

        self.assertTrue(handled)
        deliver.assert_not_awaited()
        self.assertIn("Stars won't be charged again", message.reply_text.await_args.args[0])
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM star_purchases WHERE purchase_id='purchase-1'"
            ).fetchone()[0],
            "note_ready",
        )

    async def test_unavailable_icebreaker_refund_is_claimed_before_api_and_not_retried(self):
        self.add_purchase("icebreaker", 20, target_id=2)
        self.db.execute(
            "UPDATE star_purchases SET status='note_ready' WHERE purchase_id='purchase-1'"
        )
        self.db.execute(
            """INSERT INTO telegram_star_payments
               (charge_id,purchase_id,user_id,telegram_user_id,amount_stars,currency)
               VALUES ('charge-1','purchase-1',1,'100',20,'XTR')"""
        )
        self.db.commit()

        message = SimpleNamespace(
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=12))
        )
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=100),
        )
        refund_star_payment = AsyncMock()
        ctx = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(refund_star_payment=refund_star_payment),
        )

        with (
            patch.object(bot, "_get_user", return_value=SimpleNamespace(id=1)),
            patch.object(bot, "_track_bot_message", new_callable=AsyncMock),
            patch("database.get_conn", return_value=self.db),
            patch("database.USER_COLS", ["id"]),
            patch(
                "routers.payment.finish_star_refund",
                side_effect=RuntimeError("database unavailable"),
            ),
        ):
            handled = await bot._process_icebreaker_note(update, ctx, "hello")
            retry_handled = await bot._process_icebreaker_note(update, ctx, "hello")

        self.assertTrue(handled)
        self.assertFalse(retry_handled)
        refund_star_payment.assert_awaited_once()
        self.assertIn(
            "couldn't save its status",
            message.reply_text.await_args.args[0],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM telegram_star_refunds WHERE purchase_id='purchase-1'"
            ).fetchone(),
            ("pending",),
        )
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM star_purchases WHERE purchase_id='purchase-1'"
            ).fetchone(),
            ("refund_pending",),
        )

    async def test_uncertain_telegram_refund_is_not_retried(self):
        self.add_purchase("icebreaker", 20, target_id=2)
        self.db.execute(
            "UPDATE star_purchases SET status='note_ready' WHERE purchase_id='purchase-1'"
        )
        self.db.execute(
            """INSERT INTO telegram_star_payments
               (charge_id,purchase_id,user_id,telegram_user_id,amount_stars,currency)
               VALUES ('charge-1','purchase-1',1,'100',20,'XTR')"""
        )
        self.db.commit()

        message = SimpleNamespace(
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=13))
        )
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=100),
        )
        refund_star_payment = AsyncMock(side_effect=RuntimeError("timeout"))
        ctx = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(refund_star_payment=refund_star_payment),
        )

        with (
            patch.object(bot, "_get_user", return_value=SimpleNamespace(id=1)),
            patch.object(bot, "_track_bot_message", new_callable=AsyncMock),
            patch("database.get_conn", return_value=self.db),
            patch("database.USER_COLS", ["id"]),
        ):
            handled = await bot._process_icebreaker_note(update, ctx, "hello")
            retry_handled = await bot._process_icebreaker_note(update, ctx, "hello")

        self.assertTrue(handled)
        self.assertFalse(retry_handled)
        refund_star_payment.assert_awaited_once()
        self.assertIn(
            "couldn't be confirmed",
            message.reply_text.await_args.args[0],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM telegram_star_refunds WHERE purchase_id='purchase-1'"
            ).fetchone(),
            ("pending",),
        )


if __name__ == "__main__":
    unittest.main()
