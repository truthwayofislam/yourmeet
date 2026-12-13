from datetime import datetime, timezone
import logging
from uuid import uuid4


FREE_DAILY_SWIPES = 10
_ERROR_LOGGER = logging.getLogger("vibely.errors")


def utc_day():
    return datetime.now(timezone.utc).date().isoformat()


def mirror_local_swipe(user_id, target_id, event_id, usage_type, utc_date=None):
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if not store.initialized:
            return
        store.record_daily_swipe(
            user_id,
            utc_date or utc_day(),
            event_id,
            usage_type=usage_type,
            target_id=target_id,
        )
    except Exception as exc:
        _ERROR_LOGGER.error(
            "local swipe usage mirror unavailable error_type=%s",
            type(exc).__name__,
        )


def _invalidate_local_interaction(user_id, target_id):
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if store.initialized:
            store.invalidate_interaction(user_id, target_id)
    except Exception as exc:
        _ERROR_LOGGER.error(
            "local candidate cache invalidation unavailable error_type=%s",
            type(exc).__name__,
        )


def ensure_daily_quota(db, user_id):
    today = utc_day()
    row = db.execute(
        """SELECT is_premium, daily_swipes, swipe_bonus_remaining,
                  swipes_reset_date
           FROM users WHERE id=?""",
        (user_id,),
    ).fetchone()
    if not row:
        raise ValueError("User profile not found.")

    is_premium = bool(row[0])
    if (row[3] or "") != today:
        db.execute(
            """UPDATE users
               SET daily_swipes=?, super_likes_left=1, swipes_reset_date=?
               WHERE id=? AND COALESCE(swipes_reset_date,'')<>?""",
            (
                999999 if is_premium else FREE_DAILY_SWIPES,
                today,
                user_id,
                today,
            ),
        )
        db.commit()
        row = db.execute(
            """SELECT is_premium, daily_swipes, swipe_bonus_remaining,
                      swipes_reset_date
               FROM users WHERE id=?""",
            (user_id,),
        ).fetchone()
        if not row:
            raise ValueError("User profile not found.")

    included = max(0, int(row[1] or 0))
    bonus = max(0, int(row[2] or 0))
    return {
        "is_premium": bool(row[0]),
        "included_remaining": included,
        "bonus_remaining": bonus,
        "remaining": 999999 if row[0] else included + bonus,
        "utc_day": today,
    }


def record_skip(db, user_id, target_id, event_id=None):
    event_id = event_id or uuid4().hex

    seen_event = db.execute(
        "SELECT event_id FROM skip_events WHERE event_id=?",
        (event_id,),
    ).fetchone()
    if seen_event:
        return "duplicate", seen_event[0]

    existing = db.execute(
        "SELECT skip_event_id FROM skips WHERE user_id=? AND skipped_id=?",
        (user_id, target_id),
    ).fetchone()
    if existing:
        return "duplicate", existing[0]

    quota = ensure_daily_quota(db, user_id)
    before = db.execute(
        "SELECT daily_swipes,swipe_bonus_remaining FROM users WHERE id=?",
        (user_id,),
    ).fetchone()
    db.execute(
        """INSERT OR IGNORE INTO skips
           (user_id, skipped_id, skip_event_id, created_at)
           VALUES (?,?,?,datetime('now'))""",
        (user_id, target_id, event_id),
    )
    db.commit()
    saved = db.execute(
        "SELECT skip_event_id FROM skips WHERE user_id=? AND skipped_id=?",
        (user_id, target_id),
    ).fetchone()
    if not saved:
        return "exhausted", None
    if saved[0] != event_id:
        return "duplicate", saved[0]
    after = db.execute(
        "SELECT daily_swipes,swipe_bonus_remaining FROM users WHERE id=?",
        (user_id,),
    ).fetchone()
    if not quota["is_premium"] and before and after:
        usage_type = "included" if before[0] > after[0] else "bonus"
        mirror_local_swipe(
            user_id,
            target_id,
            event_id,
            usage_type,
            utc_date=quota["utc_day"],
        )
    _invalidate_local_interaction(user_id, target_id)
    return "created", event_id


def can_like(db, user_id, is_super=False):
    quota = ensure_daily_quota(db, user_id)
    if quota["is_premium"]:
        return True
    row = db.execute(
        "SELECT super_likes_left FROM users WHERE id=?",
        (user_id,),
    ).fetchone()
    return bool(
        quota["remaining"] > 0
        and (not is_super or (row and int(row[0] or 0) > 0))
    )


def install_quota_triggers(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS skip_events (
            event_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        )"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS users_default_free_swipes
           AFTER INSERT ON users
           WHEN COALESCE(NEW.is_premium,0)=0 AND NEW.daily_swipes=30
           BEGIN
               UPDATE users SET daily_swipes=10 WHERE id=NEW.id;
           END"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS skips_consume_daily_quota
           BEFORE INSERT ON skips
           WHEN COALESCE(
                    (SELECT is_premium FROM users WHERE id=NEW.user_id),0
                )=0
                AND NOT EXISTS (
                    SELECT 1 FROM skips
                    WHERE user_id=NEW.user_id AND skipped_id=NEW.skipped_id
                )
           BEGIN
               SELECT CASE WHEN NOT EXISTS (
                   SELECT 1 FROM users WHERE id=NEW.user_id
                     AND (COALESCE(daily_swipes,0)>0
                          OR COALESCE(swipe_bonus_remaining,0)>0)
               ) THEN RAISE(IGNORE) END;
               UPDATE users
               SET daily_swipes=CASE
                       WHEN COALESCE(daily_swipes,0)>0
                       THEN daily_swipes-1 ELSE COALESCE(daily_swipes,0)
                   END,
                   swipe_bonus_remaining=CASE
                       WHEN COALESCE(daily_swipes,0)>0
                       THEN COALESCE(swipe_bonus_remaining,0)
                       ELSE swipe_bonus_remaining-1
                   END
               WHERE id=NEW.user_id;
           END"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS skips_log_event
           AFTER INSERT ON skips
           WHEN COALESCE(NEW.skip_event_id,'')<>''
           BEGIN
               INSERT OR IGNORE INTO skip_events
                   (event_id,user_id,target_id,created_at)
               VALUES (NEW.skip_event_id,NEW.user_id,NEW.skipped_id,NEW.created_at);
           END"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS likes_consume_daily_quota
           BEFORE INSERT ON likes
           WHEN COALESCE(
                    (SELECT is_premium FROM users WHERE id=NEW.from_user),0
                )=0
                AND COALESCE(NEW.quota_exempt,0)=0
                AND NOT EXISTS (
                    SELECT 1 FROM likes
                    WHERE from_user=NEW.from_user AND to_user=NEW.to_user
                )
           BEGIN
               SELECT CASE WHEN NOT EXISTS (
                   SELECT 1 FROM users WHERE id=NEW.from_user
                     AND (COALESCE(daily_swipes,0)>0
                          OR COALESCE(swipe_bonus_remaining,0)>0)
                     AND (COALESCE(NEW.is_super,0)=0
                          OR COALESCE(super_likes_left,0)>0)
               ) THEN RAISE(IGNORE) END;
               UPDATE users
               SET daily_swipes=CASE
                       WHEN COALESCE(daily_swipes,0)>0
                       THEN daily_swipes-1 ELSE COALESCE(daily_swipes,0)
                   END,
                   swipe_bonus_remaining=CASE
                       WHEN COALESCE(daily_swipes,0)>0
                       THEN COALESCE(swipe_bonus_remaining,0)
                       ELSE swipe_bonus_remaining-1
                   END,
                   super_likes_left=CASE
                       WHEN COALESCE(NEW.is_super,0)<>0
                       THEN super_likes_left-1
                       ELSE super_likes_left
                   END
               WHERE id=NEW.from_user;
           END"""
    )
    db.commit()
