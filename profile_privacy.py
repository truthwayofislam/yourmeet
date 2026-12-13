import json
from datetime import datetime, timezone


_PROFILE_ACCESS_COLUMNS = """
    SELECT age, is_approved, is_blocked, is_rejected, mystery_until, photo, photos
    FROM users WHERE id=?
"""


def is_mystery_active(until, now=None):
    if not until:
        return False
    try:
        expiry = datetime.strptime(until, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except (TypeError, ValueError):
        return True
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return expiry > now


def can_access_profile(db, viewer_id, target_id):
    target = db.execute(_PROFILE_ACCESS_COLUMNS, (target_id,)).fetchone()
    if not target:
        return False
    if viewer_id == target_id:
        return True

    viewer = db.execute(
        "SELECT age, is_approved, is_blocked, is_rejected FROM users WHERE id=?",
        (viewer_id,),
    ).fetchone()
    if not viewer:
        return False

    def is_visible(row):
        age, approved, blocked, rejected = row[:4]
        return bool(approved) and not blocked and not rejected and age is not None and age >= 18

    if not is_visible(viewer) or not is_visible(target):
        return False
    return not db.execute(
        """SELECT 1 FROM user_blocks
           WHERE (blocker_id=? AND blocked_id=?)
              OR (blocker_id=? AND blocked_id=?)""",
        (viewer_id, target_id, target_id, viewer_id),
    ).fetchone()


def can_view_profile_photo(viewer_id, target_id, mystery_until):
    return viewer_id == target_id or not is_mystery_active(mystery_until)


def profile_photo_ids(photo, photos):
    photo_ids = []
    if photo:
        photo_ids.append(photo)
    try:
        saved = json.loads(photos or "[]")
    except (TypeError, ValueError):
        saved = []
    if isinstance(saved, list):
        photo_ids.extend(item for item in saved if isinstance(item, str) and item)
    return set(photo_ids)


def can_view_photo_file(db, viewer_id, file_id):
    rows = db.execute(
        """SELECT id, age, is_approved, is_blocked, is_rejected, mystery_until,
                  photo, photos
           FROM users
           WHERE photo=? OR instr(COALESCE(photos,''),?)>0""",
        (file_id, file_id),
    ).fetchall()
    for row in rows:
        target_id = row[0]
        if (
            file_id in profile_photo_ids(row[6], row[7])
            and can_access_profile(db, viewer_id, target_id)
            and can_view_profile_photo(viewer_id, target_id, row[5])
        ):
            return True
    return False
