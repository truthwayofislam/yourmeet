import asyncio
import logging
import secrets
from datetime import datetime, time, timedelta, timezone
from uuid import uuid4

from telegram.error import NetworkError, RetryAfter

from telegram_delivery import is_known_blocked_recipient, remember_if_forbidden
from vibe_matching import language_name, normalize_language


_LOGGER = logging.getLogger("vibely.errors")
_DELIVERY_SLOTS = (("morning", 10), ("evening", 18))
_DELIVERY_WINDOW = timedelta(hours=4)
_INACTIVITY_PERIOD = timedelta(hours=24)
_BATCH_SIZE = 100
_MAX_ATTEMPTS = 3
_reported_ai_failures = set()


def due_delivery_slot(now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    for slot, hour in reversed(_DELIVERY_SLOTS):
        scheduled = datetime.combine(
            now.date(),
            time(hour=hour, tzinfo=timezone.utc),
        )
        if scheduled <= now < scheduled + _DELIVERY_WINDOW:
            return now.date().isoformat(), slot
    return None


async def _campaign_message(db, delivery_date, delivery_slot, language):
    row = db.execute(
        """SELECT message FROM reengagement_messages
           WHERE delivery_date=? AND delivery_slot=? AND language=?""",
        (delivery_date, delivery_slot, language),
    ).fetchone()
    if row:
        return row[0]

    from ai_router import generate_reengagement_message

    message = await generate_reengagement_message(
        language_name(language),
        delivery_date,
        delivery_slot,
        creative_seed=secrets.token_urlsafe(12),
    )
    if not message:
        failure_key = (delivery_date, delivery_slot, language)
        if failure_key not in _reported_ai_failures:
            if len(_reported_ai_failures) >= 1_000:
                _reported_ai_failures.clear()
            _reported_ai_failures.add(failure_key)
            _LOGGER.warning(
                "AI re-engagement copy unavailable; delivery skipped date=%s slot=%s",
                delivery_date,
                delivery_slot,
            )
        return None
    _reported_ai_failures.discard(
        (delivery_date, delivery_slot, language)
    )

    db.execute(
        """INSERT OR IGNORE INTO reengagement_messages
           (delivery_date, delivery_slot, language, message)
           VALUES (?,?,?,?)""",
        (delivery_date, delivery_slot, language, message),
    )
    row = db.execute(
        """SELECT message FROM reengagement_messages
           WHERE delivery_date=? AND delivery_slot=? AND language=?""",
        (delivery_date, delivery_slot, language),
    ).fetchone()
    return row[0] if row else None


def _eligible_users_query():
    return """SELECT u.id, u.telegram_id, u.language
              FROM users u
              WHERE COALESCE(u.reengagement_opt_in,0)=1
                AND COALESCE(u.terms_accepted,0)=1
                AND COALESCE(u.is_blocked,0)=0
                AND COALESCE(u.is_rejected,0)=0
                AND COALESCE(u.telegram_id,'')!=''
                AND COALESCE(NULLIF(u.last_active,''),u.created_at) <= ?
                AND NOT EXISTS (
                    SELECT 1 FROM reengagement_deliveries d
                    WHERE d.user_id=u.id
                      AND d.delivery_date=? AND d.delivery_slot=?
                      AND (
                          d.status IN ('sending','sent','cancelled')
                          OR (d.status='failed' AND d.attempts>=?)
                      )
                )
              ORDER BY u.id
              LIMIT ?"""


async def run_due_reengagement(bot, *, now=None):
    slot = due_delivery_slot(now)
    if not slot:
        return {"sent": 0, "failed": 0, "skipped": 0}
    delivery_date, delivery_slot = slot
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    inactive_before = (
        current_time.astimezone(timezone.utc) - _INACTIVITY_PERIOD
    ).strftime("%Y-%m-%d %H:%M:%S")

    from database import get_conn

    db = get_conn()
    counts = {"sent": 0, "failed": 0, "skipped": 0}
    try:
        db.execute(
            """UPDATE reengagement_deliveries
               SET status=CASE WHEN attempts < ? THEN 'failed' ELSE 'cancelled' END,
                   updated_at=datetime('now')
               WHERE status='sending'
                 AND updated_at < datetime('now','-30 minutes')""",
            (_MAX_ATTEMPTS,),
        )
        candidates = db.execute(
            _eligible_users_query(),
            (
                inactive_before,
                delivery_date,
                delivery_slot,
                _MAX_ATTEMPTS,
                _BATCH_SIZE,
            ),
        ).fetchall()
        if not candidates:
            db.commit()
            return counts

        messages = {}
        for _, _, raw_language in candidates:
            language = normalize_language(raw_language)
            if language not in messages:
                messages[language] = await _campaign_message(
                    db,
                    delivery_date,
                    delivery_slot,
                    language,
                )
        sendable_languages = {
            language for language, message in messages.items() if message
        }
        candidate_ids = [
            int(row[0])
            for row in candidates
            if normalize_language(row[2]) in sendable_languages
        ]
        if not candidate_ids:
            counts["skipped"] = len(candidates)
            db.commit()
            return counts

        lease_token = uuid4().hex
        placeholders = ",".join("?" for _ in candidate_ids)
        db.execute(
            f"""INSERT OR IGNORE INTO reengagement_deliveries
                (user_id, delivery_date, delivery_slot, status, attempts,
                 lease_token, created_at, updated_at)
                SELECT u.id, ?, ?, 'sending', 1, ?, datetime('now'), datetime('now')
                FROM users u
                WHERE u.id IN ({placeholders})
                  AND COALESCE(u.reengagement_opt_in,0)=1
                  AND COALESCE(u.terms_accepted,0)=1
                  AND COALESCE(u.is_blocked,0)=0
                  AND COALESCE(u.is_rejected,0)=0
                  AND COALESCE(u.telegram_id,'')!=''
                  AND COALESCE(NULLIF(u.last_active,''),u.created_at) <= ?
                  AND NOT EXISTS (
                      SELECT 1 FROM reengagement_deliveries d
                      WHERE d.user_id=u.id AND d.delivery_date=?
                        AND d.delivery_slot=?
                  )""",
            (
                delivery_date,
                delivery_slot,
                lease_token,
                *candidate_ids,
                inactive_before,
                delivery_date,
                delivery_slot,
            ),
        )
        db.execute(
            f"""UPDATE reengagement_deliveries
                SET status='sending', attempts=attempts+1,
                    lease_token=?, updated_at=datetime('now')
                WHERE delivery_date=? AND delivery_slot=?
                  AND status='failed' AND attempts < ?
                  AND user_id IN ({placeholders})
                  AND EXISTS (
                      SELECT 1 FROM users u
                      WHERE u.id=reengagement_deliveries.user_id
                        AND COALESCE(u.reengagement_opt_in,0)=1
                        AND COALESCE(u.terms_accepted,0)=1
                        AND COALESCE(u.is_blocked,0)=0
                        AND COALESCE(u.is_rejected,0)=0
                        AND COALESCE(u.telegram_id,'')!=''
                        AND COALESCE(NULLIF(u.last_active,''),u.created_at) <= ?
                  )""",
            (
                lease_token,
                delivery_date,
                delivery_slot,
                _MAX_ATTEMPTS,
                *candidate_ids,
                inactive_before,
            ),
        )
        deliveries = db.execute(
            """SELECT d.user_id, u.telegram_id, u.language
               FROM reengagement_deliveries d
               JOIN users u ON u.id=d.user_id
               WHERE d.lease_token=? AND d.delivery_date=?
                 AND d.delivery_slot=? AND d.status='sending'
                 AND COALESCE(u.reengagement_opt_in,0)=1
                 AND COALESCE(u.terms_accepted,0)=1
                 AND COALESCE(u.is_blocked,0)=0
                 AND COALESCE(u.is_rejected,0)=0
                 AND COALESCE(u.telegram_id,'')!=''
                 AND COALESCE(NULLIF(u.last_active,''),u.created_at) <= ?""",
            (
                lease_token,
                delivery_date,
                delivery_slot,
                inactive_before,
            ),
        ).fetchall()

        successful_ids = []
        failed_ids = []
        blocked_ids = []
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from strings import get as s

        for user_id, telegram_id, raw_language in deliveries:
            language = normalize_language(raw_language)
            if is_known_blocked_recipient(telegram_id):
                failed_ids.append(int(user_id))
                blocked_ids.append(int(user_id))
                counts["skipped"] += 1
                continue
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    s(language, "engagement_browse_button"),
                    callback_data="cmd:browse",
                ),
                InlineKeyboardButton(
                    s(language, "engagement_stop_button"),
                    callback_data="engagement:off",
                ),
            ]])
            error = None
            for attempt in range(_MAX_ATTEMPTS):
                try:
                    await bot.send_message(
                        chat_id=telegram_id,
                        text=messages[language],
                        reply_markup=keyboard,
                    )
                    error = None
                    break
                except RetryAfter as exc:
                    error = exc
                    if attempt + 1 < _MAX_ATTEMPTS:
                        delay = exc.retry_after
                        if isinstance(delay, timedelta):
                            delay = delay.total_seconds()
                        await asyncio.sleep(min(float(delay), 15))
                except NetworkError as exc:
                    error = exc
                    if attempt + 1 < _MAX_ATTEMPTS:
                        await asyncio.sleep(attempt + 1)
                except Exception as exc:
                    error = exc
                    break
            if error is None:
                successful_ids.append(int(user_id))
                continue

            failed_ids.append(int(user_id))
            if remember_if_forbidden(telegram_id, error=error):
                blocked_ids.append(int(user_id))
            _LOGGER.warning(
                "AI re-engagement delivery failed error_type=%s",
                type(error).__name__,
            )

        if successful_ids:
            ids = ",".join("?" for _ in successful_ids)
            db.execute(
                f"""UPDATE reengagement_deliveries
                    SET status='sent', sent_at=datetime('now'),
                        updated_at=datetime('now')
                    WHERE lease_token=? AND user_id IN ({ids})""",
                (lease_token, *successful_ids),
            )
        if failed_ids:
            ids = ",".join("?" for _ in failed_ids)
            db.execute(
                f"""UPDATE reengagement_deliveries
                    SET status='failed', updated_at=datetime('now')
                    WHERE lease_token=? AND user_id IN ({ids})""",
                (lease_token, *failed_ids),
            )
        if blocked_ids:
            ids = ",".join("?" for _ in blocked_ids)
            db.execute(
                f"""UPDATE users SET reengagement_opt_in=0
                    WHERE id IN ({ids})""",
                blocked_ids,
            )
        db.execute(
            """UPDATE reengagement_deliveries
               SET status='cancelled', updated_at=datetime('now')
               WHERE lease_token=? AND status='sending'""",
            (lease_token,),
        )
        db.commit()
        counts["sent"] = len(successful_ids)
        counts["failed"] = len(failed_ids) - len(blocked_ids)
        return counts
    finally:
        db.close()


def cleanup_reengagement_history():
    from database import get_conn

    db = get_conn()
    try:
        db.execute(
            "DELETE FROM reengagement_deliveries "
            "WHERE delivery_date < date('now','-45 days')"
        )
        db.execute(
            "DELETE FROM reengagement_messages "
            "WHERE delivery_date < date('now','-45 days')"
        )
        db.commit()
    finally:
        db.close()
