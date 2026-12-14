import logging
from datetime import date, datetime, timedelta, timezone
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from database import get_db, get_conn
from routers.auth import get_current_user
from textsafe import esc
import ratelimit
from feature_store import get_feature_store
from telegram_delivery import (
    is_known_blocked_recipient,
    remember_if_forbidden,
)
from strings import get as s
from vibe_matching import (
    DAILY_QUESTION_VERSION,
    daily_question_for_date,
    language_name,
    normalize_language,
)

router = APIRouter()
_ERROR_LOGGER = logging.getLogger("vibely.errors")


def _parse_dt(value) -> datetime | None:
    """Parse a 'YYYY-MM-DD HH:MM:SS' timestamp, returning None on any bad input."""
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


# ── Vibe Check ────────────────────────────────────────────────────────────────

def _utc_today():
    return datetime.now(timezone.utc).date()


def _canonical_question(slot):
    return {
        "question": slot["question"],
        "option_a": slot["option_a"]["label"],
        "option_b": slot["option_b"]["label"],
    }


async def ensure_today_question(db=None, language="en", store=None, when=None):
    """Return a cached localized translation for today's shared question slot."""
    store = store or get_feature_store()
    question_date = when or _utc_today()
    if isinstance(question_date, str):
        question_date = date.fromisoformat(question_date)
    if isinstance(question_date, datetime):
        question_date = question_date.date()
    slot = daily_question_for_date(question_date)
    requested_language = normalize_language(language)
    cached = store.get_daily_vibe_question(
        slot["date"],
        slot["concept_id"],
        requested_language,
        DAILY_QUESTION_VERSION,
    )
    if cached:
        return cached

    content_language = requested_language
    localized = (
        _canonical_question(slot) if requested_language == "en" else None
    )
    if localized is None:
        try:
            from ai_router import generate_vibe_question
            localized = await generate_vibe_question(
                language_name(requested_language), _canonical_question(slot)
            )
        except Exception as exc:
            _ERROR_LOGGER.warning(
                "vibe question localization unavailable error_type=%s",
                type(exc).__name__,
            )
    if not localized:
        content_language = "en"
        localized = _canonical_question(slot)
    return store.cache_daily_vibe_question({
        "utc_date": slot["date"],
        "concept_id": slot["concept_id"],
        "language": requested_language,
        "content_language": content_language,
        "version": DAILY_QUESTION_VERSION,
        "category": slot["category"],
        **localized,
    })


@router.get("/api/vibe/question")
async def get_vibe_question(
    request: Request,
    current_user=Depends(get_current_user),
):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    requested_language = (
        getattr(current_user, "language", "")
        or request.headers.get("accept-language", "")
    )
    q = await ensure_today_question(None, requested_language)
    return JSONResponse(q)


class VibeAnswerBody(BaseModel):
    answer: str
    question_date: str | None = None
    concept_id: str | None = None

@router.post("/api/vibe/answer/{match_id}")
async def submit_vibe_answer_route(match_id: int, body: VibeAnswerBody, db=Depends(get_db), current_user=Depends(get_current_user)):
    return await _process_vibe_answer(
        match_id,
        body.answer,
        db,
        current_user,
        question_date=body.question_date,
        concept_id=body.concept_id,
    )


async def submit_vibe_answer(match_id: int, request_data: dict, db, current_user):
    """Called directly from bot — not an HTTP route."""
    answer = request_data.get("answer", "")
    return await _process_vibe_answer(
        match_id,
        answer,
        db,
        current_user,
        question_date=request_data.get("question_date"),
        concept_id=request_data.get("concept_id"),
    )


async def _process_vibe_answer(
    match_id: int,
    answer: str,
    db,
    current_user,
    *,
    question_date=None,
    concept_id=None,
):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if answer not in ("a", "b"):
        return JSONResponse({"error": "invalid_answer"}, status_code=400)

    # Verify match belongs to user
    match = db.execute(
        "SELECT user1_id, user2_id FROM matches WHERE id=? AND (user1_id=? OR user2_id=?)",
        (match_id, current_user.id, current_user.id),
    ).fetchone()
    if not match:
        return JSONResponse({"error": "match_not_found"}, status_code=404)

    if not ratelimit.allow(f"vibe:{current_user.id}", 10, 60):
        return JSONResponse({"error": "rate_limited"}, status_code=429)

    try:
        selected_date = date.fromisoformat(question_date) if question_date else _utc_today()
        if selected_date > _utc_today():
            return JSONResponse({"error": "invalid_question_date"}, status_code=400)
        slot = daily_question_for_date(selected_date)
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid_question"}, status_code=400)
    if concept_id and concept_id != slot["concept_id"]:
        return JSONResponse({"error": "invalid_question"}, status_code=400)
    concept_id = slot["concept_id"]

    other_id = match[1] if match[0] == current_user.id else match[0]
    language = normalize_language(getattr(current_user, "language", ""))
    store = get_feature_store()
    try:
        question = await ensure_today_question(
            db, language, store, selected_date
        )
        if store.get_daily_vibe_score(match_id) is None:
            legacy_score = db.execute(
                "SELECT asked,matched FROM vibe_scores WHERE match_id=?",
                (match_id,),
            ).fetchone()
            store.seed_daily_vibe_score(
                match_id,
                legacy_score[0] if legacy_score else 0,
                legacy_score[1] if legacy_score else 0,
            )
        selected_option = slot["option_a"] if answer == "a" else slot["option_b"]
        event_id = (
            f"daily-vibe:{match_id}:{current_user.id}:"
            f"{selected_date.isoformat()}:{concept_id}"
        )
        result = store.record_daily_match_vibe_answer(
            user_id=current_user.id,
            partner_id=other_id,
            match_id=match_id,
            utc_date=selected_date.isoformat(),
            concept_id=concept_id,
            version=slot["version"],
            answer_key=selected_option["key"],
            tags=selected_option["tags"],
            language=question["language"],
            event_id=event_id,
        )
    except Exception as exc:
        _ERROR_LOGGER.error(
            "daily vibe answer unavailable error_type=%s",
            type(exc).__name__,
        )
        return JSONResponse({"error": "vibe_storage_unavailable"}, status_code=503)

    if result.get("already_answered"):
        return JSONResponse({"ok": True, "already_answered": True})
    if result.get("waiting"):
        return JSONResponse({"ok": True, "waiting": True})

    matched_vibe = result["matched"]
    partner_answer_key = result["partner_answer_key"]
    asked = result["asked"]
    matched = result["matched_count"]
    percent = round(100 * matched / asked) if asked else None
    my_answer_key = selected_option["key"]
    my_choice = (
        question["option_a"]
        if my_answer_key == slot["option_a"]["key"]
        else question["option_b"]
    )
    my_partner_choice = (
        question["option_a"]
        if partner_answer_key == slot["option_a"]["key"]
        else question["option_b"]
    )

    try:
        from main import bot_app
        from database import row_to_user, USER_COLS
        cols = ", ".join(USER_COLS)
        other_user = row_to_user(
            db.execute(
                f"SELECT {cols} FROM users WHERE id=?",
                (other_id,),
            ).fetchone()
        )
        other_language = normalize_language(
            getattr(other_user, "language", "") if other_user else ""
        )
        other_question = await ensure_today_question(
            db, other_language, store, selected_date
        )
        other_user_choice = (
            other_question["option_a"]
            if partner_answer_key == slot["option_a"]["key"]
            else other_question["option_b"]
        )
        other_partner_choice = (
            other_question["option_a"]
            if my_answer_key == slot["option_a"]["key"]
            else other_question["option_b"]
        )
        if bot_app and other_user:
            await _notify_vibe_result(
                bot_app.bot,
                current_user,
                other_user,
                question["question"],
                my_choice,
                my_partner_choice,
                matched_vibe,
                percent,
                matched,
                asked,
            )
            await _notify_vibe_result(
                bot_app.bot,
                other_user,
                current_user,
                other_question["question"],
                other_user_choice,
                other_partner_choice,
                matched_vibe,
                percent,
                matched,
                asked,
            )
    except Exception as exc:
        _ERROR_LOGGER.warning(
            "daily vibe result notification failed error_type=%s",
            type(exc).__name__,
        )

    return JSONResponse({
        "ok": True,
        "waiting": False,
        "matched_vibe": matched_vibe,
        "my_choice": my_choice,
        "other_choice": my_partner_choice,
        "question": question["question"],
        "question_date": selected_date.isoformat(),
        "concept_id": concept_id,
        "compatibility": {
            "asked": asked,
            "matched": matched,
            "percent": percent,
        },
    })


async def send_vibe_question_to_match(bot, match_id: int, user1, user2):
    """Send same daily question concept in each matched user's language."""
    store = get_feature_store()
    question_date = _utc_today()
    slot = daily_question_for_date(question_date)
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    for user in (user1, user2):
        tg_id = user.telegram_id
        if (
            not tg_id
            or getattr(user, "is_blocked", False)
            or is_known_blocked_recipient(tg_id)
        ):
            continue
        question = await ensure_today_question(
            None,
            getattr(user, "language", ""),
            store,
            question_date,
        )
        callback_date = question_date.strftime("%Y%m%d")
        text = (
            f"🎯 <b>Vibe Check</b>\n\n"
            f"<b>{esc(question['question'])}</b>\n\n"
            f"A — {esc(question['option_a'])}\n"
            f"B — {esc(question['option_b'])}"
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                question["option_a"],
                callback_data=(
                    f"vibe:{match_id}:{callback_date}:"
                    f"{slot['concept_id']}:a"
                ),
            ),
            InlineKeyboardButton(
                question["option_b"],
                callback_data=(
                    f"vibe:{match_id}:{callback_date}:"
                    f"{slot['concept_id']}:b"
                ),
            ),
        ]])
        try:
            await bot.send_message(
                chat_id=tg_id,
                text=text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        except Exception as exc:
            if not remember_if_forbidden(tg_id, error=exc):
                _ERROR_LOGGER.warning(
                    "daily vibe question delivery failed error_type=%s",
                    type(exc).__name__,
                )


async def _notify_vibe_result(
    bot,
    user,
    other_user,
    question,
    my_choice,
    other_choice,
    matched,
    percent,
    matched_count,
    asked,
):
    if (
        not user.telegram_id
        or getattr(user, "is_blocked", False)
        or is_known_blocked_recipient(user.telegram_id)
    ):
        return
    language = normalize_language(getattr(user, "language", ""))
    if matched:
        text = s(
            language,
            "vibe_result_matched",
            name=esc(other_user.name),
            question=esc(question),
            choice=esc(my_choice),
            percent=percent if percent is not None else 0,
            matched=matched_count,
            asked=asked,
        )
    else:
        text = s(
            language,
            "vibe_result_different",
            name=esc(other_user.name),
            question=esc(question),
            your_choice=esc(my_choice),
            their_choice=esc(other_choice),
            percent=percent if percent is not None else 0,
            matched=matched_count,
            asked=asked,
        )
    try:
        await bot.send_message(
            chat_id=user.telegram_id,
            text=text,
            parse_mode="HTML",
        )
    except Exception as exc:
        if not remember_if_forbidden(user.telegram_id, error=exc):
            _ERROR_LOGGER.warning(
                "daily vibe result delivery failed error_type=%s",
                type(exc).__name__,
            )


# ── Mystery Mode ──────────────────────────────────────────────────────────────

@router.post("/api/mystery/toggle")
async def toggle_mystery(db=Depends(get_db), current_user=Depends(get_current_user)):
    """Premium only — toggle mystery mode for 24 hours."""
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not current_user.is_premium:
        return JSONResponse({"error": "premium_required"}, status_code=403)

    now = datetime.utcnow()
    mystery_until = getattr(current_user, "mystery_until", "") or ""

    # If currently active, turn off
    active_until = _parse_dt(mystery_until)
    if active_until and active_until > now:
        db.execute("UPDATE users SET mystery_until='' WHERE id=?", (current_user.id,))
        db.commit()
        return JSONResponse({"ok": True, "active": False})

    # Turn on for 24 hours
    until = (now + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute("UPDATE users SET mystery_until=? WHERE id=?", (until, current_user.id))
    db.commit()
    return JSONResponse({"ok": True, "active": True, "until": until})


@router.get("/api/mystery/status")
async def mystery_status(db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    mystery_until = getattr(current_user, "mystery_until", "") or ""
    active = False
    active_until = _parse_dt(mystery_until)
    if active_until:
        active = active_until > datetime.utcnow()
    return JSONResponse({"active": active, "until": mystery_until if active else ""})
