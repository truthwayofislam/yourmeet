from datetime import datetime, timezone

from database import DuplicateError
from intro_messages import validate_intro_message
from product import TERMS_VERSION


MAX_RANDOM_LETTER_LENGTH = 100
MAX_RANDOM_LETTERS_PER_FREE_SENDER_PER_DAY = 1
MAX_RANDOM_LETTERS_PER_PREMIUM_SENDER_PER_DAY = 3


def set_recipient_opt_in(db, user_id, enabled):
    user_id = int(user_id)
    if enabled:
        row = db.execute(
            """SELECT age,is_approved,is_blocked,is_rejected,terms_accepted,
                      terms_version
               FROM users WHERE id=?""",
            (user_id,),
        ).fetchone()
        if not row:
            return "profile_required"
        age, approved, blocked, rejected, terms_accepted, terms_version = row
        if (
            int(age or 0) < 18
            or not approved
            or blocked
            or rejected
            or not terms_accepted
            or int(terms_version or 0) < TERMS_VERSION
        ):
            return "profile_unavailable"
    else:
        row = db.execute(
            "SELECT id FROM users WHERE id=?",
            (user_id,),
        ).fetchone()
        if not row:
            return "profile_required"
    db.execute(
        "UPDATE users SET random_letters_opt_in=? WHERE id=?",
        (int(bool(enabled)), user_id),
    )
    db.commit()
    return "enabled" if enabled else "disabled"


def reserve_random_letter(db, sender_id, message, delivery_date=None):
    if not isinstance(message, str) or not message.strip():
        return "empty", None
    message = message.strip()
    validation_error = validate_intro_message(
        message,
        max_length=MAX_RANDOM_LETTER_LENGTH,
    )
    if validation_error == "too_long":
        return "too_long", None
    if validation_error:
        return "contact_info", None

    sender_id = int(sender_id)
    delivery_date = delivery_date or datetime.now(timezone.utc).date().isoformat()
    db.execute(
        """UPDATE random_letters SET status='failed',message=''
           WHERE status='pending'
             AND created_at<datetime('now','-15 minutes')"""
    )
    db.commit()
    sender = db.execute(
        """SELECT age,is_approved,is_blocked,is_rejected,terms_accepted,
                  terms_version,is_premium,premium_until
           FROM users WHERE id=?""",
        (sender_id,),
    ).fetchone()
    if not sender:
        return "profile_required", None
    (
        age, approved, blocked, rejected, terms_accepted, terms_version,
        is_premium, premium_until,
    ) = sender
    if (
        int(age or 0) < 18
        or not approved
        or blocked
        or rejected
        or not terms_accepted
        or int(terms_version or 0) < TERMS_VERSION
    ):
        return "profile_unavailable", None

    active_premium = bool(is_premium)
    if active_premium and premium_until:
        try:
            active_premium = datetime.strptime(
                premium_until, "%Y-%m-%d %H:%M:%S"
            ) > datetime.utcnow()
        except (TypeError, ValueError):
            active_premium = False
    daily_limit = (
        MAX_RANDOM_LETTERS_PER_PREMIUM_SENDER_PER_DAY
        if active_premium
        else MAX_RANDOM_LETTERS_PER_FREE_SENDER_PER_DAY
    )
    sent_today = db.execute(
        """SELECT COUNT(*) FROM random_letters
           WHERE sender_id=? AND delivery_date=?
             AND status IN ('pending','sent')""",
        (sender_id, delivery_date),
    ).fetchone()
    if sent_today and int(sent_today[0]) >= daily_limit:
        return "daily_limit", None

    slots = " UNION ALL ".join(
        f"SELECT {slot}" + (" AS sender_slot" if slot == 1 else "")
        for slot in range(1, MAX_RANDOM_LETTERS_PER_PREMIUM_SENDER_PER_DAY + 1)
    )
    try:
        reservation = db.execute(
            f"""INSERT INTO random_letters
                   (sender_id,recipient_id,message,delivery_date,
                    recipient_slot,sender_slot,status)
               SELECT ?,recipient.id,'',?,1,slot.sender_slot,'pending'
               FROM users AS recipient
               CROSS JOIN ({slots}) AS slot
               WHERE slot.sender_slot<=?
                 AND recipient.id<>?
                 AND recipient.age>=18
                 AND recipient.is_approved=1
                 AND recipient.is_blocked=0
                 AND recipient.is_rejected=0
                 AND recipient.terms_accepted=1
                 AND recipient.terms_version>=?
                 AND recipient.random_letters_opt_in=1
                 AND recipient.telegram_id IS NOT NULL
                 AND recipient.telegram_id<>''
                 AND NOT EXISTS (
                     SELECT 1 FROM user_blocks
                     WHERE (blocker_id=recipient.id AND blocked_id=?)
                        OR (blocker_id=? AND blocked_id=recipient.id)
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM reports
                     WHERE (reporter_id=recipient.id AND reported_id=?)
                        OR (reporter_id=? AND reported_id=recipient.id)
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM random_letters AS prior
                     WHERE prior.recipient_id=recipient.id
                       AND prior.delivery_date=?
                       AND prior.status IN ('pending','sent')
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM random_letters AS prior
                     WHERE prior.sender_id=? AND prior.delivery_date=?
                       AND prior.sender_slot=slot.sender_slot
                       AND prior.status IN ('pending','sent')
                 )
               ORDER BY RANDOM()
               LIMIT 1
               RETURNING id,recipient_id""",
            (
                sender_id,
                delivery_date,
                daily_limit,
                sender_id,
                TERMS_VERSION,
                sender_id,
                sender_id,
                sender_id,
                sender_id,
                delivery_date,
                sender_id,
                delivery_date,
            ),
        ).fetchone()
    except DuplicateError:
        sent_today = db.execute(
            """SELECT COUNT(*) FROM random_letters
               WHERE sender_id=? AND delivery_date=?
                 AND status IN ('pending','sent')""",
            (sender_id, delivery_date),
        ).fetchone()
        return (
            ("daily_limit", None)
            if sent_today and int(sent_today[0]) >= daily_limit
            else ("no_recipient", None)
        )

    if not reservation:
        return "no_recipient", None
    letter_id, recipient_id = reservation
    recipient = db.execute(
        "SELECT telegram_id FROM users WHERE id=?",
        (recipient_id,),
    ).fetchone()
    if not recipient or not recipient[0]:
        db.execute(
            "UPDATE random_letters SET status='failed' WHERE id=?",
            (letter_id,),
        )
        db.commit()
        return "no_recipient", None
    db.commit()
    return "reserved", {
        "letter_id": int(letter_id),
        "recipient_id": int(recipient_id),
        "telegram_id": str(recipient[0]),
    }


def complete_random_letter(db, letter_id, *, sent):
    status = "sent" if sent else "failed"
    sent_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if sent else ""
    db.execute(
        """UPDATE random_letters SET status=?,sent_at=?,message=''
           WHERE id=? AND status='pending'""",
        (status, sent_at, int(letter_id)),
    )
    db.commit()
