import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from database import DuplicateError, get_conn
from routers.auth import get_current_user

router = APIRouter()

PLANS = {
    "monthly": {
        "stars": 150,
        "days": 30,
        "title": "Vibely Premium — 1 Month",
        "desc": "Unlimited likes, super likes, chat & more for 30 days",
    },
    "quarterly": {
        "stars": 350,
        "days": 90,
        "title": "Vibely Premium — 3 Months",
        "desc": "Unlimited likes, super likes, chat & more for 90 days",
    },
}

STAR_PRODUCTS = {
    "boost_30m": {
        "stars": 35,
        "title": "Vibely 30-Minute Boost",
        "desc": "Prioritized profile visibility for 30 minutes",
    },
    "reveal_like": {
        "stars": 15,
        "title": "Reveal One Like",
        "desc": "Reveal one profile that liked you",
    },
    "rewind_last": {
        "stars": 10,
        "title": "Undo Last Skip",
        "desc": "Bring back the profile you skipped most recently",
    },
    "icebreaker": {
        "stars": 20,
        "title": "Super Like + Note",
        "desc": "Send a Super Like with a note of up to 100 characters",
    },
    "chat_extend_30m": {
        "stars": 15,
        "title": "Extend Chat — 30 Minutes",
        "desc": "Add 30 minutes to this shared chat",
    },
    "chat_unlimited": {
        "stars": 40,
        "title": "Unlimited Chat",
        "desc": "Unlock unlimited time for this shared chat",
    },
}

for _plan, _details in PLANS.items():
    STAR_PRODUCTS[f"premium_{_plan}"] = {
        "stars": _details["stars"],
        "title": _details["title"],
        "desc": _details["desc"],
    }


def _parts(payload):
    if not isinstance(payload, str) or ":" not in payload:
        return None, None
    product, purchase_id = payload.split(":", 1)
    if product not in STAR_PRODUCTS or not purchase_id:
        return None, None
    return product, purchase_id


def normalize_legacy_premium_payment(
    payload, telegram_user_id, charge_id, currency, total_amount, db
):
    """Track a Premium invoice created before server-side purchase records existed."""
    parts = payload.split(":") if isinstance(payload, str) else []
    if (
        len(parts) != 3
        or parts[0] != "premium"
        or parts[1] not in PLANS
        or not charge_id
        or currency != "XTR"
        or total_amount != PLANS[parts[1]]["stars"]
    ):
        return None
    try:
        user_id = int(parts[2])
    except ValueError:
        return None
    user = db.execute(
        "SELECT id FROM users WHERE id=? AND telegram_id=?",
        (user_id, str(telegram_user_id)),
    ).fetchone()
    if not user:
        return None

    purchase_id = "legacy_" + hashlib.sha256(charge_id.encode()).hexdigest()[:32]
    product = f"premium_{parts[1]}"
    db.execute(
        """INSERT OR IGNORE INTO star_purchases
           (purchase_id,user_id,telegram_user_id,product,amount_stars,status)
           VALUES (?,?,?,?,?,'pending')""",
        (
            purchase_id,
            user_id,
            str(telegram_user_id),
            product,
            PLANS[parts[1]]["stars"],
        ),
    )
    db.commit()
    return f"{product}:{purchase_id}"


def _random_letter_chat_exists(db, session_id, user1_id, user2_id):
    return bool(db.execute(
        """SELECT 1
           FROM chat_sessions cs
           JOIN random_letters rl ON rl.id=cs.random_letter_id
           WHERE cs.id=? AND cs.random_letter_id>0
             AND rl.status='sent'
             AND ((rl.sender_id=? AND rl.recipient_id=?)
               OR (rl.sender_id=? AND rl.recipient_id=?))
             AND NOT EXISTS (
                 SELECT 1 FROM user_blocks
                 WHERE (blocker_id=cs.user1_id AND blocked_id=cs.user2_id)
                    OR (blocker_id=cs.user2_id AND blocked_id=cs.user1_id)
             )
             AND NOT EXISTS (
                 SELECT 1 FROM reports
                 WHERE (reporter_id=cs.user1_id AND reported_id=cs.user2_id)
                    OR (reporter_id=cs.user2_id AND reported_id=cs.user1_id)
             )""",
        (session_id, user1_id, user2_id, user2_id, user1_id),
    ).fetchone())


def _target_is_available(db, user_id, product, target_id, target_event_id=""):
    if product in ("chat_extend_30m", "chat_unlimited"):
        if not target_id:
            return False
        session = db.execute(
            """SELECT user1_id,user2_id,is_premium_chat,is_active,expires_at
               FROM chat_sessions WHERE id=? AND (user1_id=? OR user2_id=?)""",
            (target_id, user_id, user_id),
        ).fetchone()
        if not session or session[2]:
            return False
        if not session[3] and (
            not session[4] or session[4] > datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        ):
            return False
        match = db.execute(
            """SELECT 1 FROM matches
               WHERE (user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)""",
            (session[0], session[1], session[1], session[0]),
        ).fetchone()
        if match:
            return True
        return bool(_random_letter_chat_exists(db, target_id, session[0], session[1]))

    if product in ("reveal_like", "icebreaker", "rewind_last") and not target_id:
        return False
    if product not in ("reveal_like", "icebreaker", "rewind_last"):
        return True

    target = db.execute(
        "SELECT id FROM users WHERE id=? AND is_approved=1 AND is_blocked=0 "
        "AND is_rejected=0 AND age>=18",
        (target_id,),
    ).fetchone()
    if not target:
        return False
    blocked = db.execute(
        "SELECT 1 FROM user_blocks WHERE (blocker_id=? AND blocked_id=?) "
        "OR (blocker_id=? AND blocked_id=?)",
        (user_id, target_id, target_id, user_id),
    ).fetchone()
    if blocked:
        return False

    if product == "reveal_like":
        liked_user = db.execute(
            "SELECT 1 FROM likes WHERE from_user=? AND to_user=?",
            (target_id, user_id),
        ).fetchone()
        already_unlocked = db.execute(
            "SELECT 1 FROM unlocked_likes WHERE user_id=? AND liker_id=?",
            (user_id, target_id),
        ).fetchone()
        return bool(liked_user and not already_unlocked)
    if product == "rewind_last":
        latest = db.execute(
            """SELECT skip_event_id FROM skips
               WHERE user_id=? AND skipped_id=?""",
            (user_id, target_id),
        ).fetchone()
        return bool(
            latest
            and (not target_event_id or latest[0] == target_event_id)
        )
    return True


def _purchase_is_available(db, user, product, target_id, target_event_id=""):
    user_id, is_premium, super_likes_left = user[:3]
    if len(user) >= 7:
        is_approved, is_blocked, is_rejected, age = user[3:7]
        if not is_approved or is_blocked or is_rejected or age is None or age < 18:
            return False
    if product == "boost_30m" and is_premium:
        return False
    if product == "reveal_like" and is_premium:
        return False
    if product == "icebreaker" and (is_premium or super_likes_left > 0):
        return False
    if product == "icebreaker" and db.execute(
        "SELECT 1 FROM star_purchases WHERE user_id=? AND product='icebreaker' "
        "AND status IN ('awaiting_note','note_ready') LIMIT 1",
        (user_id,),
    ).fetchone():
        return False
    return _target_is_available(
        db, user_id, product, target_id, target_event_id
    )


def _load_purchase(db, payload, telegram_user_id, require_pending=False):
    product, purchase_id = _parts(payload)
    if not product:
        return None
    row = db.execute(
        """SELECT purchase_id, user_id, telegram_user_id, product, target_id,
                  target_event_id, amount_stars, status, note, paid_at
           FROM star_purchases WHERE purchase_id=?""",
        (purchase_id,),
    ).fetchone()
    if not row:
        return None
    keys = (
        "purchase_id", "user_id", "telegram_user_id", "product", "target_id",
        "target_event_id", "amount_stars", "status", "note", "paid_at",
    )
    purchase = dict(zip(keys, row))
    if (
        purchase["product"] != product
        or purchase["telegram_user_id"] != str(telegram_user_id)
        or purchase["amount_stars"] != STAR_PRODUCTS[product]["stars"]
        or (require_pending and purchase["status"] != "pending")
    ):
        return None
    return purchase


async def send_star_invoice(user_id, title, payload, amount_stars, target_id=None, bot=None):
    """Create a server-tracked Stars purchase and send its single-use invoice."""
    product = payload
    details = STAR_PRODUCTS.get(product)
    if not details or amount_stars != details["stars"]:
        raise ValueError("Invalid Stars product or amount.")

    telegram_user_id = str(user_id)
    db = get_conn()
    try:
        user = db.execute(
            """SELECT id, is_premium, super_likes_left, is_approved,
                      is_blocked, is_rejected, age
               FROM users WHERE telegram_id=?""",
            (telegram_user_id,),
        ).fetchone()
        if not user:
            raise ValueError("A Vibely profile is required for this purchase.")

        target_event_id = ""
        if product == "rewind_last":
            latest = db.execute(
                """SELECT skipped_id, skip_event_id FROM skips
                   WHERE user_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (user[0],),
            ).fetchone()
            target_id = latest[0] if latest else None
            target_event_id = latest[1] if latest else ""
            if target_event_id:
                pending = db.execute(
                    """SELECT 1 FROM star_purchases
                       WHERE product='rewind_last' AND target_event_id=?
                         AND status='pending' LIMIT 1""",
                    (target_event_id,),
                ).fetchone()
                if pending:
                    raise ValueError("A Rewind invoice is already pending for this skip.")
        if not _purchase_is_available(
            db, user, product, target_id, target_event_id
        ):
            raise ValueError("This purchase is no longer available.")

        purchase_id = uuid4().hex
        invoice_payload = f"{product}:{purchase_id}"
        db.execute(
            """INSERT INTO star_purchases
               (purchase_id, user_id, telegram_user_id, product, target_id,
                target_event_id, amount_stars, status)
               VALUES (?,?,?,?,?,?,?, 'pending')""",
            (
                purchase_id, user[0], telegram_user_id, product, target_id,
                target_event_id, amount_stars,
            ),
        )
        db.commit()

        if bot is None:
            from main import bot_app
            bot = bot_app.bot if bot_app else None
        if bot is None:
            raise RuntimeError("Telegram bot is unavailable for Stars payments.")

        await bot.send_invoice(
            chat_id=telegram_user_id,
            title=title,
            description=details["desc"],
            payload=invoice_payload,
            currency="XTR",
            prices=[{"label": title, "amount": amount_stars}],
            provider_token="",
        )
        return invoice_payload
    finally:
        db.close()


def validate_star_checkout(payload, telegram_user_id, currency, total_amount, db):
    purchase = _load_purchase(db, payload, telegram_user_id, require_pending=True)
    if not purchase or currency != "XTR" or total_amount != purchase["amount_stars"]:
        return None
    user = db.execute(
        """SELECT id, is_premium, super_likes_left, is_approved,
                  is_blocked, is_rejected, age
           FROM users WHERE id=? AND telegram_id=?""",
        (purchase["user_id"], str(telegram_user_id)),
    ).fetchone()
    if not user or not _purchase_is_available(
        db, user, purchase["product"], purchase["target_id"],
        purchase["target_event_id"],
    ):
        return None
    return purchase


def activate_boost(user_id, db, purchase_id=None):
    if purchase_id:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        current = db.execute(
            "SELECT MAX(expires_at) FROM boost_grants "
            "WHERE user_id=? AND expires_at > datetime('now')",
            (user_id,),
        ).fetchone()
        base = now
        if current and current[0]:
            try:
                active_until = datetime.strptime(current[0], "%Y-%m-%d %H:%M:%S")
                if active_until > base:
                    base = active_until
            except ValueError:
                pass
        expires_at = (base + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        db.execute(
            "INSERT OR IGNORE INTO boost_grants (purchase_id, user_id, expires_at) "
            "VALUES (?,?,?)",
            (purchase_id, user_id, expires_at),
        )
        row = db.execute(
            "SELECT expires_at FROM boost_grants WHERE purchase_id=?",
            (purchase_id,),
        ).fetchone()
        return row[0] if row else expires_at
    expires_at = (
        datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=30)
    ).strftime("%Y-%m-%d %H:%M:%S")
    db.execute("UPDATE users SET boosted_until=? WHERE id=?", (expires_at, user_id))
    db.commit()
    return expires_at


def activate_chat_purchase(purchase, db):
    product = purchase["product"]
    session_id = purchase["target_id"]
    grant = db.execute(
        "SELECT session_id,product,expires_at FROM chat_purchase_grants WHERE purchase_id=?",
        (purchase["purchase_id"],),
    ).fetchone()
    session = db.execute(
        """SELECT user1_id,user2_id,user1_tg_id,user2_tg_id,
                  is_premium_chat,expires_at
           FROM chat_sessions WHERE id=? AND (user1_id=? OR user2_id=?)""",
        (session_id, purchase["user_id"], purchase["user_id"]),
    ).fetchone()
    if not session:
        return False, None
    matched = db.execute(
        """SELECT 1 FROM matches
           WHERE (user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)""",
        (session[0], session[1], session[1], session[0]),
    ).fetchone()
    if not matched and not _random_letter_chat_exists(
        db, session_id, session[0], session[1]
    ):
        return False, None
    purchase["chat_members"] = (session[2], session[3])

    if grant:
        if grant[0] != session_id or grant[1] != product:
            return False, None
        if product == "chat_extend_30m":
            if session[4]:
                return False, None
            expires_at = grant[2]
            db.execute(
                """UPDATE chat_sessions
                   SET is_active=CASE WHEN ? > datetime('now') THEN 1 ELSE is_active END,
                       expires_at=CASE WHEN expires_at > ? THEN expires_at ELSE ? END,
                       extension_notified=0
                   WHERE id=?""",
                (expires_at, expires_at, expires_at, session_id),
            )
            return True, expires_at
        db.execute(
            """UPDATE chat_sessions
               SET is_active=1, is_premium_chat=1, expires_at=NULL,
                   extension_notified=0
               WHERE id=?""",
            (session_id,),
        )
        return True, None

    if not _target_is_available(db, purchase["user_id"], product, session_id):
        return False, None

    if product == "chat_extend_30m":
        now = datetime.utcnow()
        base = now
        if session[5]:
            try:
                current_expiry = datetime.strptime(session[5], "%Y-%m-%d %H:%M:%S")
                if current_expiry > base:
                    base = current_expiry
            except ValueError:
                pass
        expires_at = (base + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        db.execute(
            """INSERT OR IGNORE INTO chat_purchase_grants
               (purchase_id,session_id,product,expires_at) VALUES (?,?,?,?)""",
            (purchase["purchase_id"], session_id, product, expires_at),
        )
        grant = db.execute(
            "SELECT session_id,product,expires_at FROM chat_purchase_grants WHERE purchase_id=?",
            (purchase["purchase_id"],),
        ).fetchone()
        if not grant:
            return False, None
        expires_at = grant[2]
        db.execute(
            """UPDATE chat_sessions
               SET is_active=1, expires_at=CASE
                   WHEN expires_at > ? THEN expires_at ELSE ? END,
                   extension_notified=0
               WHERE id=?""",
            (expires_at, expires_at, session_id),
        )
        return True, expires_at

    db.execute(
        """INSERT OR IGNORE INTO chat_purchase_grants
           (purchase_id,session_id,product,expires_at) VALUES (?,?,?,'')""",
        (purchase["purchase_id"], session_id, product),
    )
    grant = db.execute(
        "SELECT session_id,product FROM chat_purchase_grants WHERE purchase_id=?",
        (purchase["purchase_id"],),
    ).fetchone()
    if not grant or grant[0] != session_id or grant[1] != product:
        return False, None
    db.execute(
        """UPDATE chat_sessions
           SET is_active=1, is_premium_chat=1, expires_at=NULL,
               extension_notified=0
           WHERE id=?""",
        (session_id,),
    )
    return True, None


def claim_star_refund(purchase_id, charge_id, db):
    """Claim a refund once; an uncertain API result must not trigger a retry."""
    try:
        db.execute(
            "INSERT INTO telegram_star_refunds (purchase_id,charge_id,status) "
            "VALUES (?,?,'pending')",
            (purchase_id, charge_id),
        )
    except DuplicateError:
        return False
    return True


def finish_star_refund(purchase_id, db):
    db.execute(
        "UPDATE telegram_star_refunds SET status='refunded' "
        "WHERE purchase_id=? AND status='pending'",
        (purchase_id,),
    )
    db.execute(
        "UPDATE star_purchases SET status='refunded' "
        "WHERE purchase_id=? AND status='refund_pending'",
        (purchase_id,),
    )
    db.commit()


def _grant_premium(purchase, db):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    existing = db.execute(
        "SELECT premium_until FROM premium_grants WHERE purchase_id=?",
        (purchase["purchase_id"],),
    ).fetchone()
    if existing:
        premium_until = existing[0]
    else:
        plan = purchase["product"].removeprefix("premium_")
        current = db.execute(
            "SELECT premium_until FROM users WHERE id=?",
            (purchase["user_id"],),
        ).fetchone()
        base = now
        if current and current[0]:
            try:
                active_until = datetime.strptime(current[0], "%Y-%m-%d %H:%M:%S")
                if active_until > now:
                    base = active_until
            except ValueError:
                pass
        premium_until = (base + timedelta(days=PLANS[plan]["days"])).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        db.execute(
            "INSERT OR IGNORE INTO premium_grants (purchase_id,user_id,premium_until) "
            "VALUES (?,?,?)",
            (purchase["purchase_id"], purchase["user_id"], premium_until),
        )
        row = db.execute(
            "SELECT premium_until FROM premium_grants WHERE purchase_id=?",
            (purchase["purchase_id"],),
        ).fetchone()
        premium_until = row[0] if row else premium_until

    db.execute(
        """UPDATE users SET is_premium=1,
                  premium_until=CASE WHEN premium_until > ? THEN premium_until ELSE ? END,
                  super_likes_left=999999, daily_swipes=999999
           WHERE id=?""",
        (premium_until, premium_until, purchase["user_id"]),
    )
    return premium_until


def handle_successful_payment(
    telegram_user_id, payload, charge_id, currency, total_amount, db
):
    """Record and idempotently fulfill a validated Stars payment."""
    purchase = _load_purchase(db, payload, telegram_user_id)
    if (
        not purchase
        or not charge_id
        or currency != "XTR"
        or total_amount != purchase["amount_stars"]
        or purchase["status"] not in ("pending", "awaiting_note")
    ):
        return None
    if purchase["product"] == "icebreaker" and db.execute(
        "SELECT 1 FROM telegram_star_refunds WHERE purchase_id=?",
        (purchase["purchase_id"],),
    ).fetchone():
        return None

    old_charge = db.execute(
        "SELECT purchase_id, telegram_user_id, amount_stars, currency "
        "FROM telegram_star_payments WHERE charge_id=?",
        (charge_id,),
    ).fetchone()
    if old_charge and old_charge != (
        purchase["purchase_id"], str(telegram_user_id), total_amount, currency
    ):
        print(f"[PAYMENT] charge id does not match purchase {purchase['purchase_id']}")
        return None
    other_charge = db.execute(
        "SELECT charge_id FROM telegram_star_payments WHERE purchase_id=?",
        (purchase["purchase_id"],),
    ).fetchone()
    if other_charge and other_charge[0] != charge_id:
        print(f"[PAYMENT] purchase {purchase['purchase_id']} already has another charge")
        return None

    db.begin()
    db.execute(
        """INSERT OR IGNORE INTO telegram_star_payments
           (charge_id, purchase_id, user_id, telegram_user_id, amount_stars, currency)
           VALUES (?,?,?,?,?,?)""",
        (
            charge_id, purchase["purchase_id"], purchase["user_id"],
            str(telegram_user_id), total_amount, currency,
        ),
    )

    if purchase["status"] == "pending":
        refund_pending = False
        if purchase["product"] == "rewind_last" and not _target_is_available(
            db,
            purchase["user_id"],
            "rewind_last",
            purchase["target_id"],
            purchase["target_event_id"],
        ):
            db.execute(
                """UPDATE star_purchases SET status='refund_pending',
                   paid_at=datetime('now') WHERE purchase_id=? AND status='pending'""",
                (purchase["purchase_id"],),
            )
            purchase["refund_claimed"] = claim_star_refund(
                purchase["purchase_id"], charge_id, db
            )
            refund_pending = True
        elif purchase["product"].startswith("premium_"):
            premium_until = _grant_premium(purchase, db)
            purchase["premium_until"] = premium_until
        elif purchase["product"] == "boost_30m":
            purchase["boost_expires_at"] = activate_boost(
                purchase["user_id"], db, purchase["purchase_id"]
            )
        elif purchase["product"] == "reveal_like":
            db.execute(
                "INSERT OR IGNORE INTO unlocked_likes (user_id,liker_id,purchase_id) "
                "VALUES (?,?,?)",
                (purchase["user_id"], purchase["target_id"], purchase["purchase_id"]),
            )
        elif purchase["product"] == "rewind_last":
            if purchase["target_event_id"]:
                db.execute(
                    """DELETE FROM skips
                       WHERE user_id=? AND skipped_id=? AND skip_event_id=?""",
                    (
                        purchase["user_id"],
                        purchase["target_id"],
                        purchase["target_event_id"],
                    ),
                )
            else:
                db.execute(
                    "DELETE FROM skips WHERE user_id=? AND skipped_id=?",
                    (purchase["user_id"], purchase["target_id"]),
                )
        elif purchase["product"] in ("chat_extend_30m", "chat_unlimited"):
            activated, purchase["chat_expires_at"] = activate_chat_purchase(purchase, db)
            if not activated:
                db.execute(
                    "UPDATE star_purchases SET status='refund_pending', "
                    "paid_at=datetime('now') WHERE purchase_id=? AND status='pending'",
                    (purchase["purchase_id"],),
                )
                purchase["refund_claimed"] = claim_star_refund(
                    purchase["purchase_id"], charge_id, db
                )
                refund_pending = True
        elif purchase["product"] == "icebreaker":
            db.execute(
                "UPDATE star_purchases SET status='awaiting_note', "
                "paid_at=datetime('now') WHERE purchase_id=? AND status='pending'",
                (purchase["purchase_id"],),
            )

        if purchase["product"] != "icebreaker" and not refund_pending:
            db.execute(
                "UPDATE star_purchases SET status='completed', "
                "paid_at=CASE WHEN paid_at='' THEN datetime('now') ELSE paid_at END "
                "WHERE purchase_id=? AND status='pending'",
                (purchase["purchase_id"],),
            )
        else:
            purchase["status"] = (
                "refund_pending" if refund_pending else "awaiting_note"
            )
    db.commit()

    if purchase["product"].startswith("premium_") and "premium_until" not in purchase:
        row = db.execute(
            "SELECT premium_until FROM premium_grants WHERE purchase_id=?",
            (purchase["purchase_id"],),
        ).fetchone()
        if row:
            purchase["premium_until"] = row[0]
    if purchase["product"] != "icebreaker" and purchase["status"] != "refund_pending":
        purchase["status"] = "completed"
    return purchase


@router.post("/payment/invoice/{plan}")
async def create_invoice(plan: str, request: Request, current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if plan not in PLANS:
        return JSONResponse({"error": "invalid_plan"}, status_code=400)
    if not current_user.telegram_id:
        return JSONResponse({"error": "telegram_required"}, status_code=400)
    try:
        await send_star_invoice(
            current_user.telegram_id,
            PLANS[plan]["title"],
            f"premium_{plan}",
            PLANS[plan]["stars"],
        )
        return JSONResponse({"ok": True})
    except Exception as e:
        print(f"[PAYMENT] invoice error: {type(e).__name__}")
        return JSONResponse({"error": "Payment unavailable. Please try again."}, status_code=500)
