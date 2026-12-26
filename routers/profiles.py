import json
import logging
import os
import httpx
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from database import (
    DatabaseUnavailableError,
    PROFILE_CACHE_STALE_TTL_SECONDS,
    cache_remote_profiles,
    get_cached_profiles,
    get_discovery_relationships,
    get_db,
    row_to_user,
    USER_COLS,
    log_audit,
)
from profile_privacy import can_access_profile, can_view_profile_photo
from matching import (
    GENDER_CODES,
    PREFERENCE_CODES,
    candidate_accepts_age,
    cached_discovery_rows,
    discovery_filters_enabled,
    discovery_rank,
    has_location_coordinates,
    haversine_distance_km,
    interest_overlap_count,
    is_compatible,
    parse_discovery_filters,
)
from product import TERMS_VERSION
from routers.auth import get_current_user
import ratelimit

router = APIRouter()
_ERROR_LOGGER = logging.getLogger("vibely.errors")

_COLS = ", ".join(USER_COLS)


async def _upload_profile_photo(image: bytes, content_type: str) -> tuple[str, str]:
    main_token = os.getenv("TELEGRAM_BOTS_KEY", "").strip().strip("'\"")
    admin_token = os.getenv("ADMIN_BOT_TOKEN", "").strip().strip("'\"")
    storage_chat_id = (
        os.getenv("TELEGRAM_STORAGE_CHAT_ID", "").strip().strip("'\"")
        or os.getenv("ADMIN_TG_ID", "").strip().strip("'\"")
    )
    if not main_token or not admin_token or not storage_chat_id:
        raise ValueError("photo storage is not configured")

    async def upload(token: str) -> str:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data={"chat_id": storage_chat_id},
                files={"photo": ("profile-photo", image, content_type)},
            )
        result = response.json()
        if not response.is_success or not result.get("ok"):
            raise RuntimeError(result.get("description", "Telegram photo upload failed"))
        photos = result.get("result", {}).get("photo", [])
        if not photos or not photos[-1].get("file_id"):
            raise RuntimeError("Telegram did not return a photo file id")
        return photos[-1]["file_id"]

    return await upload(main_token), await upload(admin_token)


async def _geocode_city(city: str) -> tuple[float, float] | None:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": city, "format": "json", "limit": 1},
                headers={"User-Agent": "Vibely/1.0"},
            )
        response.raise_for_status()
        results = response.json()
        if not results:
            return None
        return float(results[0]["lat"]), float(results[0]["lon"])
    except Exception as exc:
        print(f"[WEB PROFILE] Location lookup failed: {type(exc).__name__}")
        return None


def _haversine(lat1, lng1, lat2, lng2):
    return haversine_distance_km(lat1, lng1, lat2, lng2)


def _reset_swipes_if_needed(db, user):
    from swipe_quota import ensure_daily_quota
    quota = ensure_daily_quota(db, user.id)
    user._data["daily_swipes"] = quota["included_remaining"]
    user._data["swipe_bonus_remaining"] = quota["bonus_remaining"]
    user._data["swipes_reset_date"] = quota["utc_day"]
    user.__dict__["daily_swipes"] = quota["included_remaining"]
    user.__dict__["swipe_bonus_remaining"] = quota["bonus_remaining"]
    user.__dict__["swipes_reset_date"] = quota["utc_day"]


def _get_feed(db, user, limit=10):
    try:
        from feature_store import get_feature_store
        from vibe_matching import cached_compatibility
        feature_store = get_feature_store()
        db.execute(
            """UPDATE users SET last_active=datetime('now')
               WHERE id=? AND COALESCE(last_active,'') < datetime('now','-5 minutes')""",
            (user.id,),
        )
        db.commit()
        cached_profiles = (
            get_cached_profiles(limit=1_000)
            if getattr(db, "_use_turso", False)
            else []
        )
        relationships = get_discovery_relationships(
            db,
            user.id,
            [profile.get("id") for profile in cached_profiles],
        )
        excluded = list(set(
            relationships["liked"]
            | relationships["skipped"]
            | relationships["blocked"]
            | relationships["blocked_me"]
            | {user.id}
        ))
        placeholders = ",".join("?" * len(excluded))
        # Optional user filters
        filters_enabled = discovery_filters_enabled(db)
        min_age = (getattr(user, "min_age", 0) or 0) if filters_enabled else 0
        max_age = (getattr(user, "max_age", 0) or 0) if filters_enabled else 0
        max_distance = (
            (getattr(user, "max_distance", 0) or 0) if filters_enabled else 0
        )
        age_sql = "AND age >= 18"
        age_params = ()
        if min_age and max_age:
            age_sql = "AND age >= ? AND age <= ?"
            age_params = (max(18, min_age), max_age)
        elif min_age:
            age_sql = "AND age >= ?"
            age_params = (max(18, min_age),)
        elif max_age:
            age_sql = "AND age >= 18 AND age <= ?"
            age_params = (max_age,)

        rows = None
        if getattr(db, "_use_turso", False):
            if cached_profiles:
                rows = cached_discovery_rows(
                    cached_profiles,
                    USER_COLS,
                    excluded,
                    min_age,
                    max_age,
                    relationships["liked_me"],
                    relationships["boosted"],
                )
                if not rows:
                    rows = None

        if rows is None:
            try:
                rows = db.execute(
                    f"""SELECT {_COLS},
                               CASE
                                   WHEN boosted_until > datetime('now')
                                     OR id IN (
                                         SELECT user_id FROM boost_grants
                                         WHERE expires_at > datetime('now')
                                     )
                                   THEN 0
                                   WHEN id IN (SELECT from_user FROM likes WHERE to_user=?) THEN 1
                                   ELSE 2
                               END AS discovery_priority,
                               CASE WHEN last_active >= datetime('now','-72 hours')
                                    THEN 0 ELSE 1 END AS activity_bucket
                        FROM users
                        WHERE id NOT IN ({placeholders})
                        {age_sql}
                        AND is_blocked=0 AND is_rejected=0 AND is_approved=1
                        ORDER BY discovery_priority, activity_bucket, RANDOM()
                        """,
                    (user.id, *excluded, *age_params),
                ).fetchall()
            except DatabaseUnavailableError:
                stale_profiles = get_cached_profiles(
                    ttl_seconds=PROFILE_CACHE_STALE_TTL_SECONDS,
                    limit=1_000,
                )
                if not stale_profiles:
                    raise
                fallback_relationships = get_discovery_relationships(
                    db,
                    user.id,
                    [profile.get("id") for profile in stale_profiles],
                )
                fallback_excluded = list(set(
                    fallback_relationships["liked"]
                    | fallback_relationships["skipped"]
                    | fallback_relationships["blocked"]
                    | fallback_relationships["blocked_me"]
                    | {user.id}
                ))
                rows = cached_discovery_rows(
                    stale_profiles,
                    USER_COLS,
                    fallback_excluded,
                    min_age,
                    max_age,
                    fallback_relationships["liked_me"],
                    fallback_relationships["boosted"],
                )
                if not rows:
                    raise
                _ERROR_LOGGER.warning(
                    "remote feed unavailable; serving bounded stale profile cache"
                )
            else:
                cache_remote_profiles(
                    db,
                    [
                        row_to_user(row[:len(USER_COLS)])
                        for row in rows[:100]
                    ],
                )
        trust_scores = {}
        if feature_store.initialized:
            try:
                trust_scores = feature_store.get_trust_scores(
                    [int(row[0]) for row in rows]
                )
            except Exception as exc:
                import logging
                logging.getLogger("vibely.errors").error(
                    "feed trust ranking unavailable error_type=%s",
                    type(exc).__name__,
                )
        ranked_profiles = []
        for r in rows:
            u = row_to_user(r[:len(USER_COLS)])
            if not is_compatible(
                user.gender,
                getattr(user, "interested_in", ""),
                u.gender,
                getattr(u, "interested_in", ""),
            ):
                continue
            if filters_enabled and not candidate_accepts_age(
                user.age,
                getattr(u, "min_age", 0),
                getattr(u, "max_age", 0),
            ):
                continue
            coordinates = (
                getattr(user, "lat", None),
                getattr(user, "lng", None),
                getattr(u, "lat", None),
                getattr(u, "lng", None),
            )
            if (
                max_distance
                and has_location_coordinates(*coordinates[:2])
                and has_location_coordinates(*coordinates[2:])
            ):
                d = _haversine(user.lat, user.lng, u.lat, u.lng)
                if d > max_distance:
                    continue
            if not can_view_profile_photo(
                user.id, u.id, getattr(u, "mystery_until", "")
            ):
                u.photo = ""
                u.photos = "[]"
                u.profile_video = ""
            rank = discovery_rank(
                r[-2],
                r[-1],
                getattr(u, "last_active", ""),
                interest_overlap_count(
                    getattr(user, "interests", "[]"),
                    getattr(u, "interests", "[]"),
                ),
                compatibility_score=(
                    cached_compatibility(feature_store, user.id, u.id)[0]
                    if feature_store.initialized else 0
                ),
                reachability_adjustment=trust_scores.get(
                    u.id, {}
                ).get("reachability_adjustment", 0),
            )
            ranked_profiles.append((rank, u))
        ranked_profiles.sort(key=lambda item: item[0])
        return [profile for _, profile in ranked_profiles[:limit]]
    except Exception as exc:
        _ERROR_LOGGER.error(
            "feed generation failed error_type=%s",
            type(exc).__name__,
        )
        raise


@router.post("/skip/{target_id}")
async def skip_user(target_id: int, db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not ratelimit.allow(f"skip:{current_user.id}", 60, 60):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    if target_id == current_user.id or not can_access_profile(
        db, current_user.id, target_id
    ):
        return JSONResponse({"error": "profile_unavailable"}, status_code=404)
    from swipe_quota import ensure_daily_quota, record_skip
    status, event_id = record_skip(db, current_user.id, target_id)
    quota = ensure_daily_quota(db, current_user.id)
    if status == "exhausted":
        return JSONResponse(
            {"error": "daily_swipes_exhausted", "remaining": 0}, status_code=429
        )
    return JSONResponse({
        "ok": True,
        "duplicate": status == "duplicate",
        "skip_event_id": event_id,
        "remaining": quota["remaining"],
    })


@router.post("/unmatch/{match_id}")
async def unmatch(match_id: int, db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not ratelimit.allow(f"unmatch:{current_user.id}", 30, 60):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    match = db.execute(
        "SELECT user1_id, user2_id FROM matches "
        "WHERE id=? AND (user1_id=? OR user2_id=?)",
        (match_id, current_user.id, current_user.id),
    ).fetchone()
    if not match:
        return JSONResponse({"ok": True})
    other_id = match[1] if match[0] == current_user.id else match[0]
    db.execute(
        "DELETE FROM matches WHERE id=? AND (user1_id=? OR user2_id=?)",
        (match_id, current_user.id, current_user.id),
    )
    db.execute(
        "UPDATE chat_sessions SET is_active=0 WHERE "
        "((user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)) "
        "AND is_active=1",
        (current_user.id, other_id, other_id, current_user.id),
    )
    db.commit()
    return JSONResponse({"ok": True})


@router.post("/block/{target_id}")
async def block_user(target_id: int, db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if target_id == current_user.id:
        return JSONResponse({"error": "invalid_target"}, status_code=400)
    if not ratelimit.allow(f"block:{current_user.id}", 20, 60):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    db.execute("INSERT OR IGNORE INTO user_blocks (blocker_id, blocked_id) VALUES (?,?)", (current_user.id, target_id))
    # Remove any existing match so the blocked user is no longer reachable
    db.execute("DELETE FROM matches WHERE (user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)", (current_user.id, target_id, target_id, current_user.id))
    db.execute(
        "UPDATE chat_sessions SET is_active=0 WHERE "
        "((user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)) "
        "AND is_active=1",
        (current_user.id, target_id, target_id, current_user.id),
    )
    db.commit()
    _invalidate_local_interaction_cache(current_user.id, target_id)
    log_audit(str(getattr(current_user, "telegram_id", "")), "block_user", target_id)
    return JSONResponse({"ok": True})


@router.post("/unblock/{target_id}")
async def unblock_user(target_id: int, db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    db.execute("DELETE FROM user_blocks WHERE blocker_id=? AND blocked_id=?", (current_user.id, target_id))
    db.commit()
    _invalidate_local_interaction_cache(current_user.id, target_id)
    return JSONResponse({"ok": True})


def _invalidate_local_interaction_cache(actor_id, target_id):
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if store.initialized:
            store.invalidate_interaction(actor_id, target_id)
    except Exception as exc:
        import logging
        logging.getLogger("vibely.errors").error(
            "profile interaction cache invalidation unavailable error_type=%s",
            type(exc).__name__,
        )


@router.get("/who-liked-you")
async def who_liked_you(db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not current_user.is_premium:
        return JSONResponse({"error": "premium_required"}, status_code=403)
    rows = db.execute(
        """SELECT DISTINCT l.from_user FROM likes l
           JOIN users u ON u.id=l.from_user
           WHERE l.to_user=?
             AND u.is_approved=1 AND u.is_blocked=0
             AND u.is_rejected=0 AND u.age>=18
             AND NOT EXISTS (
                 SELECT 1 FROM user_blocks b
                 WHERE (b.blocker_id=? AND b.blocked_id=l.from_user)
                    OR (b.blocker_id=l.from_user AND b.blocked_id=?)
             )""",
        (current_user.id, current_user.id, current_user.id),
    ).fetchall()
    out = []
    for (uid,) in rows:
        u = row_to_user(db.execute(f"SELECT {_COLS} FROM users WHERE id=?", (uid,)).fetchone())
        if u:
            is_super_row = db.execute("SELECT is_super FROM likes WHERE from_user=? AND to_user=?", (uid, current_user.id)).fetchone()
            visible = can_access_profile(db, current_user.id, u.id)
            if not visible:
                continue
            out.append({
                "id": u.id, "name": u.name, "age": u.age, "gender": u.gender,
                "city": getattr(u, "city", ""),
                "photo": getattr(u, "photo", "") if (
                    can_view_profile_photo(
                        current_user.id, u.id, getattr(u, "mystery_until", "")
                    )
                ) else "",
                "is_super": bool(is_super_row[0]) if is_super_row else False,
            })
    return JSONResponse({"users": out})


@router.get("/profile/{user_id}")
async def view_profile(user_id: int, request: Request, db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not ratelimit.allow(f"profile_view:{current_user.id}", 60, 60):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    blocked = db.execute(
        """SELECT 1 FROM user_blocks
           WHERE (blocker_id=? AND blocked_id=?) OR (blocker_id=? AND blocked_id=?)""",
        (current_user.id, user_id, user_id, current_user.id),
    ).fetchone()
    if blocked:
        return JSONResponse({"error": "user_blocked"}, status_code=403)
    row = db.execute(f"SELECT {_COLS} FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        return JSONResponse({"error": "not_found"}, status_code=404)
    u = row_to_user(row)
    if not can_access_profile(db, current_user.id, user_id):
        return JSONResponse({"error": "not_found"}, status_code=404)
    # Track profile views
    db.execute("INSERT INTO user_views (viewer_id, viewed_id) VALUES (?,?)", (current_user.id, user_id))
    db.execute("UPDATE users SET profile_views=profile_views+1 WHERE id=?", (user_id,))
    db.commit()
    trust_score = None
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if store.initialized:
            trust_score = store.get_trust_breakdown(u.id)["score"]
    except Exception as exc:
        import logging
        logging.getLogger("vibely.errors").error(
            "profile trust badge unavailable error_type=%s",
            type(exc).__name__,
        )
    return JSONResponse({
        "id": u.id, "name": u.name, "age": u.age, "gender": u.gender,
        "gender_self_description": getattr(u, "gender_self_description", "") or "",
        "bio": getattr(u, "bio", ""), "city": getattr(u, "city", ""),
        "photos": (
            json.loads(getattr(u, "photos", "[]") or "[]")
            if can_view_profile_photo(
                current_user.id, user_id, getattr(u, "mystery_until", "")
            )
            else []
        ),
        "interests": json.loads(getattr(u, "interests", "[]") or "[]"),
        "dating_intent": getattr(u, "dating_intent", "long_term") or "long_term",
        "profile_views": getattr(u, "profile_views", 0),
        "is_verified": u.is_verified, "is_premium": u.is_premium,
        "trust_score": trust_score,
    })


@router.post("/api/profile/setup")
async def submit_web_profile(
    request: Request,
    name: str = Form(...),
    age: int = Form(...),
    gender: str = Form(...),
    gender_self_description: str = Form(""),
    interested_in: list[str] = Form(...),
    city: str = Form(...),
    bio: str = Form(...),
    dating_intent: str = Form(...),
    terms_accepted: bool = Form(...),
    photo: UploadFile | None = File(None),
    db=Depends(get_db),
    current_user=Depends(get_current_user),
):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not ratelimit.allow(f"profile_setup:{current_user.id}", 5, 300):
        return JSONResponse({"error": "rate_limited"}, status_code=429)

    name = name.strip()
    gender = gender.strip()
    gender_self_description = gender_self_description.strip()
    city = city.strip()
    bio = bio.strip()

    errors = {}
    if not 2 <= len(name) <= 50:
        errors["name"] = "Enter a name between 2 and 50 characters."
    if not 18 <= age <= 80:
        errors["age"] = "Age must be between 18 and 80."
    if gender not in GENDER_CODES:
        errors["gender"] = "Choose a valid gender."
    if gender == "self_describe":
        if not 2 <= len(gender_self_description) <= 50:
            errors["gender_self_description"] = "Describe your gender in 2–50 characters."
    else:
        gender_self_description = ""
    selected_preferences = {item.strip() for item in interested_in if item.strip()}
    if not selected_preferences or not selected_preferences.issubset(PREFERENCE_CODES):
        errors["interested_in"] = "Choose who you would like to meet."
    elif "everyone" in selected_preferences:
        if selected_preferences != {"everyone"}:
            errors["interested_in"] = "Choose Everyone by itself or select individual preferences."
    if not 2 <= len(city) <= 100:
        errors["city"] = "Enter a city and country between 2 and 100 characters."
    if not 10 <= len(bio) <= 300:
        errors["bio"] = "Bio must be between 10 and 300 characters."
    if dating_intent not in {"long_term", "short_term", "new_friends", "figuring_it_out"}:
        errors["dating_intent"] = "Choose a valid dating goal."
    if not terms_accepted:
        errors["terms_accepted"] = "Accept the terms and privacy policy to continue."
    if errors:
        return JSONResponse({"error": "validation_error", "fields": errors}, status_code=422)

    photo_id = ""
    photo_admin_id = ""
    if photo and photo.filename:
        content_type = (photo.content_type or "").lower()
        image = await photo.read(5 * 1024 * 1024 + 1)
        if len(image) > 5 * 1024 * 1024:
            return JSONResponse(
                {"error": "validation_error", "fields": {"photo": "Photo must be 5 MB or smaller."}},
                status_code=422,
            )
        signatures = {
            "image/jpeg": image.startswith(b"\xff\xd8\xff"),
            "image/png": image.startswith(b"\x89PNG\r\n\x1a\n"),
            "image/webp": image.startswith(b"RIFF") and image[8:12] == b"WEBP",
        }
        if content_type not in signatures or not signatures[content_type]:
            return JSONResponse(
                {"error": "validation_error", "fields": {"photo": "Upload a valid JPEG, PNG, or WebP image."}},
                status_code=422,
            )
        try:
            photo_id, photo_admin_id = await _upload_profile_photo(image, content_type)
        except ValueError as exc:
            print(f"[WEB PROFILE] {type(exc).__name__}")
            return JSONResponse({"error": "photo_storage_unavailable"}, status_code=503)
        except Exception as exc:
            print(f"[WEB PROFILE] Telegram photo upload failed: {type(exc).__name__}")
            return JSONResponse({"error": "photo_upload_failed"}, status_code=503)
        finally:
            await photo.close()

    if not photo_id and not (
        getattr(current_user, "photo", "")
        or getattr(current_user, "profile_video", "")
    ):
        return JSONResponse(
            {"error": "validation_error", "fields": {"photo": "Add a profile photo or short video to submit your profile."}},
            status_code=422,
        )

    if photo_id:
        photos_json = json.dumps([photo_id])
        saved_photo_admin_id = photo_admin_id
        media_type = "photo"
        video_id = ""
        video_admin_id = ""
        video_duration = 0
    elif getattr(current_user, "profile_video", ""):
        photos_json = "[]"
        saved_photo_admin_id = ""
        photo_id = ""
        media_type = "video"
        video_id = current_user.profile_video
        video_admin_id = getattr(current_user, "profile_video_admin", "") or ""
        video_duration = int(
            getattr(current_user, "profile_video_duration", 0) or 0
        )
    else:
        photos_json = getattr(current_user, "photos", "[]") or "[]"
        saved_photo_admin_id = getattr(current_user, "photo_admin", "") or ""
        photo_id = getattr(current_user, "photo", "") or ""
        media_type = getattr(current_user, "profile_media_type", "photo") or "photo"
        video_id = ""
        video_admin_id = ""
        video_duration = 0

    lat = getattr(current_user, "lat", None)
    lng = getattr(current_user, "lng", None)
    location_resolved = has_location_coordinates(lat, lng)
    if city != (getattr(current_user, "city", "") or "") or not location_resolved:
        coordinates = await _geocode_city(city)
        if coordinates and has_location_coordinates(*coordinates):
            lat, lng = coordinates
            location_resolved = True
        else:
            lat, lng = None, None
            location_resolved = False

    approved = 0 if current_user.is_rejected else int(bool(current_user.is_approved))
    db.execute(
        """UPDATE users SET name=?, age=?, gender=?, gender_self_description=?, interested_in=?,
           dating_intent=?, bio=?, city=?, lat=?, lng=?, photo=?, photo_admin=?, photos=?,
           profile_media_type=?, profile_video=?, profile_video_admin=?,
           profile_video_duration=?,
           terms_accepted=1, terms_version=?, is_approved=?, is_rejected=0 WHERE id=?""",
        (
            name, age, gender, gender_self_description, json.dumps(sorted(selected_preferences)),
            dating_intent, bio, city, lat, lng, photo_id, saved_photo_admin_id, photos_json,
            media_type, video_id, video_admin_id, video_duration,
            TERMS_VERSION, approved, current_user.id,
        ),
    )
    db.commit()
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if store.initialized:
            store.invalidate_user_profile(current_user.id)
    except Exception as exc:
        import logging
        logging.getLogger("vibely.errors").error(
            "web profile cache invalidation unavailable error_type=%s",
            type(exc).__name__,
        )
    saved_row = db.execute(
        f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=?",
        (current_user.id,),
    ).fetchone()
    if saved_row:
        cache_remote_profiles(db, [row_to_user(saved_row)])

    review_notified = False
    if not approved:
        try:
            from admin_bot import send_for_review
            review_notified = await send_for_review(
                current_user.id,
                name,
                age,
                gender,
                city,
                saved_photo_admin_id,
                media_type=media_type,
                media_admin_id=video_admin_id,
                voice_admin_id=getattr(current_user, "voice_note_admin", "") or "",
            )
        except Exception as exc:
            print(f"[WEB PROFILE] Admin review notification failed: {type(exc).__name__}")

    return JSONResponse({
        "ok": True,
        "status": "approved" if approved else "pending_review",
        "review_notified": review_notified,
        "location_resolved": location_resolved,
    })


@router.get("/filters")
async def get_filters(db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse({
        "min_age": getattr(current_user, "min_age", 0) or 0,
        "max_age": getattr(current_user, "max_age", 0) or 0,
        "max_distance": getattr(current_user, "max_distance", 0) or 0,
    })


@router.post("/filters")
async def set_filters(request: Request, db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_filter_payload"}, status_code=422)
    try:
        min_age, max_age, max_distance = parse_discovery_filters(
            body.get("min_age", 0),
            body.get("max_age", 0),
            body.get("max_distance", 0),
        )
    except ValueError as exc:
        return JSONResponse(
            {"error": "invalid_filter_value", "detail": str(exc)},
            status_code=422,
        )
    db.execute("UPDATE users SET min_age=?, max_age=?, max_distance=? WHERE id=?", (min_age, max_age, max_distance, current_user.id))
    db.commit()
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if store.initialized:
            store.invalidate_candidate_cache(user_id=current_user.id)
    except Exception as exc:
        import logging
        logging.getLogger("vibely.errors").error(
            "web filter cache invalidation unavailable error_type=%s",
            type(exc).__name__,
        )
    return JSONResponse({"ok": True, "min_age": min_age, "max_age": max_age, "max_distance": max_distance})


@router.post("/report/{target_id}")
async def report_user(target_id: int, request: Request, db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not ratelimit.allow(f"report:{current_user.id}", 5, 60):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    if target_id <= 0 or target_id == current_user.id:
        return JSONResponse({"error": "invalid_target"}, status_code=400)
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_report_payload"}, status_code=422)
    reason = body.get("reason", "inappropriate")
    valid_reasons = ["fake_profile", "spam", "underage", "harassment", "inappropriate", "other"]
    if not isinstance(reason, str) or reason not in valid_reasons:
        return JSONResponse({"error": "invalid_report_reason"}, status_code=422)
    if not db.execute("SELECT 1 FROM users WHERE id=?", (target_id,)).fetchone():
        return JSONResponse({"error": "profile_unavailable"}, status_code=404)
    try:
        db.begin()
        inserted = db.execute(
            """INSERT OR IGNORE INTO reports (reporter_id, reported_id, reason)
               VALUES (?,?,?) RETURNING id""",
            (current_user.id, target_id, reason),
        ).fetchone()
        row = db.execute(
            "SELECT COUNT(*) FROM reports WHERE reported_id=?", (target_id,)
        ).fetchone()
        count = row[0] if row else 0
        if count >= 3:
            # Keep reports reviewable without allowing a single signal to ban.
            db.execute(
                """UPDATE users SET is_approved=0
                   WHERE id=? AND (
                       SELECT COUNT(*) FROM reports WHERE reported_id=?
                   ) >= 3""",
                (target_id, target_id),
            )
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception as rollback_exc:
            _ERROR_LOGGER.error(
                "report rollback failed error_type=%s",
                type(rollback_exc).__name__,
            )
        _ERROR_LOGGER.error(
            "report persistence failed error_type=%s",
            type(exc).__name__,
        )
        return JSONResponse(
            {"error": "report_submission_unavailable"},
            status_code=503,
        )
    if inserted:
        log_audit(
            str(getattr(current_user, "telegram_id", "")),
            "report_user",
            target_id,
            reason,
        )
    return JSONResponse({"ok": True, "duplicate": not bool(inserted)})
