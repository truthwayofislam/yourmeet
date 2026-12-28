import os
import json
import logging
import ipaddress
from datetime import datetime, timedelta
from urllib.parse import urlparse
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from telegram_delivery import (
    is_known_blocked_recipient,
    remember_if_forbidden,
)
from database import get_db, USER_COLS
from routers.auth import get_current_user
import ratelimit

router = APIRouter()

_COLS = ", ".join(USER_COLS)
BOT_TOKEN = os.getenv("TELEGRAM_BOTS_KEY", "")
_ERROR_LOGGER = logging.getLogger("vibely.errors")
FEEDBACK_CONTEXT_MESSAGES = 4
FEEDBACK_CONTEXT_CHARS = 240
CHAT_EVALUATOR_URL = os.getenv("LOCAL_CHAT_EVALUATOR_URL", "").strip()
CHAT_EVALUATOR_MODEL = os.getenv("LOCAL_CHAT_EVALUATOR_MODEL", "local")


def _chat_offer_markup(session_id: int) -> dict:
    return {
        "inline_keyboard": [
            [{
                "text": "⏳ Extend Chat +30 Mins — 15 Stars",
                "callback_data": f"chatpay:30:{session_id}",
            }],
            [{
                "text": "♾️ Unlimited for This Chat — 40 Stars",
                "callback_data": f"chatpay:unlimited:{session_id}",
            }],
        ]
    }


def _chat_feedback_markup(session_id: int, lang: str) -> dict:
    from strings import get as s

    return {
        "inline_keyboard": [[
            {
                "text": s(lang, "chat_feedback_awkward"),
                "callback_data": f"chatfeedback:awkward:{session_id}",
            },
            {
                "text": s(lang, "chat_feedback_grateful"),
                "callback_data": f"chatfeedback:grateful:{session_id}",
            },
        ]],
    }


def _detect_session_loop(db, session_id, sender_tg_id, text):
    recent = db.execute(
        """SELECT sender_tg_id,message FROM chat_messages
           WHERE session_id=? AND created_at>=datetime('now','-60 seconds')
           ORDER BY created_at DESC,id DESC LIMIT 50""",
        (session_id,),
    ).fetchall()
    if len(recent) >= 49:
        return "burst"

    def normalize(message):
        return " ".join((message or "").casefold().split())

    sequence = [
        (str(sender), normalize(message))
        for sender, message in reversed(recent[:7])
    ]
    sequence.append((str(sender_tg_id), normalize(text)))
    if len(sequence) != 8 or not sequence[-1][1]:
        return None
    participants = {sender for sender, _ in sequence}
    if len(participants) != 2:
        return None
    if any(sequence[index][0] == sequence[index - 1][0] for index in range(1, 8)):
        return None
    messages_by_sender = {
        sender: {message for message_sender, message in sequence if message_sender == sender}
        for sender in participants
    }
    if all(len(messages) == 1 and "" not in messages for messages in messages_by_sender.values()):
        return "reciprocal_loop"
    return None


async def _notify_loop_pause(tg1, tg2):
    token = os.getenv("TELEGRAM_BOTS_KEY", "")
    if not token:
        print("[CHAT LOOP] bot token missing; pause notice could not be sent")
        return
    import httpx

    for tg_id in dict.fromkeys((tg1, tg2)):
        if not tg_id or is_known_blocked_recipient(tg_id):
            continue
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={
                        "chat_id": tg_id,
                        "text": (
                            "⏸️ This chat was paused because it detected an unusual "
                            "repetitive message loop. Please contact Vibely support if "
                            "you think this is a mistake."
                        ),
                    },
                )
                if not response.is_success:
                    if remember_if_forbidden(tg_id, response=response):
                        continue
                    print(
                        f"[CHAT LOOP] pause notice rejected: HTTP "
                        f"{response.status_code}"
                    )
        except Exception as exc:
            if not remember_if_forbidden(tg_id, error=exc):
                _ERROR_LOGGER.error(
                    "chat-loop pause notice failed error_type=%s",
                    type(exc).__name__,
                )


@router.post("/chat/start/{match_id}")
async def start_chat(match_id: int, db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        match = db.execute(
            "SELECT user1_id, user2_id FROM matches WHERE id=? AND (user1_id=? OR user2_id=?)",
            (match_id, current_user.id, current_user.id),
        ).fetchone()
        if not match:
            return JSONResponse({"error": "match_not_found"}, status_code=404)

        other_id = match[1] if match[0] == current_user.id else match[0]
        other = db.execute(f"SELECT {_COLS} FROM users WHERE id=?", (other_id,)).fetchone()
        if not other:
            return JSONResponse({"error": "user_not_found"}, status_code=404)

        from database import row_to_user
        other_user = row_to_user(other)

        if not current_user.telegram_id or not other_user.telegram_id:
            return JSONResponse({"error": "telegram_required"}, status_code=400)

        existing = db.execute(
            """SELECT id FROM chat_sessions
               WHERE ((user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?))
               AND is_active=1""",
            (current_user.id, other_id, other_id, current_user.id),
        ).fetchone()
        if existing:
            return JSONResponse({"ok": True, "session_id": existing[0], "already_active": True})

        is_premium_chat = current_user.is_premium or other_user.is_premium
        expires_at = None if is_premium_chat else \
            (datetime.utcnow() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")

        db.execute(
            """INSERT INTO chat_sessions
               (user1_id, user2_id, user1_tg_id, user2_tg_id, is_premium_chat, expires_at)
               VALUES (?,?,?,?,?,?)""",
            (current_user.id, other_id, current_user.telegram_id, other_user.telegram_id,
             int(is_premium_chat), expires_at),
        )
        db.commit()
        session_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    except Exception as e:
        print(f"[CHAT START] error: {type(e).__name__}")
        return JSONResponse({"error": "Something went wrong."}, status_code=500)

    duration = "unlimited" if is_premium_chat else "5 minutes"
    await _notify_chat_start(
        current_user.telegram_id, other_user.name, duration,
        other_user.language or "en", session_id,
    )
    await _notify_chat_start(
        other_user.telegram_id, current_user.name, duration,
        current_user.language or "en", session_id,
    )
    return JSONResponse({"ok": True, "session_id": session_id, "expires_at": expires_at})


@router.get("/api/chat/history/{match_id}")
async def chat_history(match_id: int, db=Depends(get_db), current_user=Depends(get_current_user)):
    """Premium only — get chat message history for a match."""
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not current_user.is_premium:
        return JSONResponse({"error": "premium_required"}, status_code=403)
    try:
        # Verify match belongs to user
        match = db.execute(
            "SELECT user1_id, user2_id FROM matches WHERE id=? AND (user1_id=? OR user2_id=?)",
            (match_id, current_user.id, current_user.id),
        ).fetchone()
        if not match:
            return JSONResponse({"error": "match_not_found"}, status_code=404)

        other_id = match[1] if match[0] == current_user.id else match[0]
        other = db.execute("SELECT name, telegram_id FROM users WHERE id=?", (other_id,)).fetchone()
        other_name = other[0] if other else "Unknown"

        # Get all sessions for this match
        sessions = db.execute(
            """SELECT id FROM chat_sessions
               WHERE (user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)
               ORDER BY created_at DESC""",
            (current_user.id, other_id, other_id, current_user.id),
        ).fetchall()

        if not sessions:
            return JSONResponse({"messages": [], "other_name": other_name})

        session_ids = [s[0] for s in sessions]
        placeholders = ",".join("?" * len(session_ids))

        messages = db.execute(
            f"""SELECT sender_tg_id, message, created_at
                FROM chat_messages
                WHERE session_id IN ({placeholders})
                ORDER BY created_at ASC""",
            tuple(session_ids),
        ).fetchall()

        result = []
        for sender_tg_id, message, created_at in messages:
            is_me = sender_tg_id == current_user.telegram_id
            result.append({
                "text": message,
                "is_me": is_me,
                "sender": "You" if is_me else other_name,
                "time": (created_at or "")[:16].replace("T", " "),
            })

        return JSONResponse({"messages": result, "other_name": other_name})
    except Exception as e:
        _ERROR_LOGGER.error(
            "chat history lookup failed error_type=%s",
            type(e).__name__,
        )
        return JSONResponse({"error": "chat_history_unavailable"}, status_code=500)


@router.post("/chat/end/{session_id}")
async def end_chat(session_id: int, db=Depends(get_db), current_user=Depends(get_current_user)):
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        # Ownership check: a user may only end a session they belong to,
        # otherwise any authenticated user could kill anyone's active chat.
        session = db.execute(
            """SELECT user1_tg_id, user2_tg_id FROM chat_sessions
               WHERE id=? AND is_active=1
               AND (user1_tg_id=? OR user2_tg_id=?)""",
            (session_id, current_user.telegram_id, current_user.telegram_id),
        ).fetchone()
        if not session:
            return JSONResponse({"ok": True})
        db.execute("UPDATE chat_sessions SET is_active=0 WHERE id=?", (session_id,))
        db.commit()
    except Exception as e:
        print(f"[CHAT END] error: {type(e).__name__}")
        return JSONResponse({"error": "end_failed"}, status_code=500)
    await _notify_chat_end(session[0])
    await _notify_chat_end(session[1])
    return JSONResponse({"ok": True})


@router.post("/chat/message/{message_id}/delete")
async def delete_message(message_id: int, db=Depends(get_db), current_user=Depends(get_current_user)):
    """Delete a chat message sent by the current user."""
    if not current_user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not ratelimit.allow(f"delete_msg:{current_user.id}", 30, 60):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    try:
        row = db.execute(
            "SELECT session_id, sender_tg_id FROM chat_messages WHERE id=?",
            (message_id,),
        ).fetchone()
        if not row:
            return JSONResponse({"error": "not_found"}, status_code=404)
        session_id, sender_tg_id = row
        if sender_tg_id != current_user.telegram_id:
            return JSONResponse({"error": "not_yours"}, status_code=403)
        # Verify the session belongs to the user
        sess = db.execute(
            "SELECT 1 FROM chat_sessions WHERE id=? AND (user1_tg_id=? OR user2_tg_id=?)",
            (session_id, current_user.telegram_id, current_user.telegram_id),
        ).fetchone()
        if not sess:
            return JSONResponse({"error": "not_found"}, status_code=404)
        db.execute("UPDATE chat_messages SET message='[message deleted]' WHERE id=?", (message_id,))
        db.commit()
        # Best-effort: delete the forwarded copy on the other user's Telegram chat
        other_msg_id = getattr(db, "_last_forward_msg_id", None)
        return JSONResponse({"ok": True})
    except Exception as e:
        print(f"[CHAT DELETE] error: {type(e).__name__}")
        return JSONResponse({"error": "delete_failed"}, status_code=500)


async def forward_message(
    tg_id_from: str, text: str, db, preferred_tg: str = None
) -> bool | str:
    """Called by bot when user sends message — forward to other user in active session.

    preferred_tg: telegram_id of the partner picked via "Chat with X". Falls
    back to the most recent active session when unset or that chat is over.
    """
    # Sanitize message
    if not text or not text.strip():
        return False
    text = text.strip()[:1000]  # Max 1000 chars
    session = None
    if preferred_tg:
        session = db.execute(
            """SELECT id, user1_tg_id, user2_tg_id, expires_at,
                      is_premium_chat, loop_paused
               FROM chat_sessions
               WHERE ((user1_tg_id=? AND user2_tg_id=?) OR (user1_tg_id=? AND user2_tg_id=?))
               AND is_active=1 LIMIT 1""",
            (tg_id_from, preferred_tg, preferred_tg, tg_id_from),
        ).fetchone()
    if not session:
        session = db.execute(
            """SELECT id, user1_tg_id, user2_tg_id, expires_at,
                      is_premium_chat, loop_paused
               FROM chat_sessions
               WHERE (user1_tg_id=? OR user2_tg_id=?) AND is_active=1
               ORDER BY created_at DESC LIMIT 1""",
            (tg_id_from, tg_id_from),
        ).fetchone()

    if not session:
        return False

    session_id, tg1, tg2, expires_at, is_premium, loop_paused = session
    if loop_paused:
        return "loop_paused"

    # Check expiry
    if not is_premium:
        try:
            expired = not expires_at or datetime.utcnow() > datetime.strptime(
                expires_at, "%Y-%m-%d %H:%M:%S"
            )
        except (ValueError, TypeError):
            expired = True
        if expired:
            db.execute("UPDATE chat_sessions SET is_active=0 WHERE id=?", (session_id,))
            db.commit()
            # Notify BOTH users that chat ended
            await _notify_chat_end(tg1, session_id)
            await _notify_chat_end(tg2, session_id)
            return False

    loop_reason = _detect_session_loop(db, session_id, tg_id_from, text)
    if loop_reason:
        db.execute(
            """UPDATE chat_sessions
               SET loop_paused=1, loop_pause_notified=1
               WHERE id=? AND loop_paused=0""",
            (session_id,),
        )
        db.commit()
        await _notify_loop_pause(tg1, tg2)
        print(f"[CHAT LOOP] session {session_id} paused ({loop_reason})")
        return "loop_paused"

    target_tg_id = tg2 if tg1 == tg_id_from else tg1
    if is_known_blocked_recipient(target_tg_id):
        return "recipient_unreachable"

    token = os.getenv("TELEGRAM_BOTS_KEY", "")
    if not token:
        print("[CHAT] BOT_TOKEN missing, cannot forward message")
        return False

    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": target_tg_id,
                    "text": f"💬 {text}",
                },
            )
            if not resp.is_success:
                if remember_if_forbidden(target_tg_id, response=resp):
                    return "recipient_unreachable"
                print(f"[CHAT] forward failed: HTTP {resp.status_code}")
                return False
        # Save message for premium history
        try:
            db.execute(
                "INSERT INTO chat_messages (session_id, sender_tg_id, message) VALUES (?,?,?)",
                (session_id, tg_id_from, text),
            )
            db.commit()
        except Exception as e:
            print(f"[CHAT] save message failed: {type(e).__name__}")
        return True
    except Exception as e:
        if remember_if_forbidden(target_tg_id, error=e):
            return "recipient_unreachable"
        _ERROR_LOGGER.error(
            "chat message delivery failed error_type=%s",
            type(e).__name__,
        )
        return False


def _bounded_feedback_context(db, session_id, tg1, tg2):
    rows = db.execute(
        """SELECT sender_tg_id,message FROM chat_messages
           WHERE session_id=? AND sender_tg_id IN (?,?)
             AND message<>'[message deleted]'
           ORDER BY id DESC LIMIT ?""",
        (session_id, tg1, tg2, FEEDBACK_CONTEXT_MESSAGES),
    ).fetchall()
    context = []
    for sender_tg_id, message in reversed(rows):
        context.append({
            "speaker": "A" if str(sender_tg_id) == str(tg1) else "B",
            "text": str(message or "").strip()[:FEEDBACK_CONTEXT_CHARS],
        })
    return context


async def _evaluate_chat_feedback(
    signal,
    recent_messages,
    reporter_speaker=None,
):
    if CHAT_EVALUATOR_URL:
        parsed = urlparse(CHAT_EVALUATOR_URL)
        hostname = (parsed.hostname or "").lower()
        try:
            is_loopback = hostname == "localhost" or ipaddress.ip_address(
                hostname
            ).is_loopback
        except ValueError:
            is_loopback = False
        if (
            parsed.scheme in {"http", "https"}
            and is_loopback
            and not parsed.username
            and not parsed.password
        ):
            try:
                from ai_router import _SYSTEM_PROMPT, _parse_assessment
                import httpx

                payload = {
                    "feedback_signal": signal,
                    "recent_messages": recent_messages[:FEEDBACK_CONTEXT_MESSAGES],
                }
                if reporter_speaker in {"A", "B"}:
                    payload["reporter_speaker"] = reporter_speaker
                async with httpx.AsyncClient(
                    timeout=8,
                    trust_env=False,
                ) as client:
                    response = await client.post(
                        CHAT_EVALUATOR_URL,
                        headers={"Content-Type": "application/json"},
                        json={
                            "model": CHAT_EVALUATOR_MODEL,
                            "messages": [
                                {"role": "system", "content": _SYSTEM_PROMPT},
                                {
                                    "role": "user",
                                    "content": json.dumps(
                                        payload,
                                        ensure_ascii=False,
                                        separators=(",", ":"),
                                    ),
                                },
                            ],
                            "temperature": 0,
                            "max_tokens": 120,
                        },
                    )
                    response.raise_for_status()
                    content = response.json()["choices"][0]["message"]["content"]
                return _parse_assessment(content, signal)
            except Exception as exc:
                _ERROR_LOGGER.warning(
                    "local chat evaluator failed error_type=%s",
                    type(exc).__name__,
                )
        else:
            _ERROR_LOGGER.warning(
                "configured chat evaluator is not loopback; using provider router"
            )

    from ai_router import evaluate_chat_feedback

    return await evaluate_chat_feedback(
        signal,
        recent_messages,
        reporter_speaker,
    )


async def process_chat_feedback(db, session_id, actor_tg_id, signal, event_id):
    if signal not in {"awkward", "grateful"}:
        return {"status": "invalid"}
    session = db.execute(
        """SELECT user1_id,user2_id,user1_tg_id,user2_tg_id,loop_paused
           FROM chat_sessions
           WHERE id=? AND is_active=1
             AND (expires_at IS NULL OR expires_at>datetime('now'))""",
        (int(session_id),),
    ).fetchone()
    if not session:
        return {"status": "inactive"}
    user1_id, user2_id, tg1, tg2, loop_paused = session
    actor_tg_id = str(actor_tg_id)
    if actor_tg_id == str(tg1):
        actor_id, target_id = user1_id, user2_id
    elif actor_tg_id == str(tg2):
        actor_id, target_id = user2_id, user1_id
    else:
        return {"status": "forbidden"}
    if loop_paused or db.execute(
        """SELECT 1 FROM user_blocks
           WHERE (blocker_id=? AND blocked_id=?)
              OR (blocker_id=? AND blocked_id=?) LIMIT 1""",
        (actor_id, target_id, target_id, actor_id),
    ).fetchone():
        return {"status": "inactive"}

    from feature_store import get_feature_store
    store = get_feature_store()
    eligibility = store.check_chat_feedback_eligibility(
        actor_id, session_id, event_id
    )
    if eligibility != "ready":
        return {"status": eligibility}
    context = _bounded_feedback_context(db, session_id, tg1, tg2)
    reporter_speaker = "A" if actor_tg_id == str(tg1) else "B"
    evaluation = await _evaluate_chat_feedback(
        signal,
        context,
        reporter_speaker,
    )
    return store.apply_chat_feedback(
        target_id,
        actor_id,
        session_id,
        signal,
        evaluation,
        event_id,
    )


async def _start_chat_session(db, match_id: int, user1, user2):
    """Auto-start chat session on match."""
    if not user1.telegram_id or not user2.telegram_id:
        return
    existing = db.execute(
        """SELECT id FROM chat_sessions
           WHERE ((user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?))
           AND is_active=1""",
        (user1.id, user2.id, user2.id, user1.id),
    ).fetchone()
    if existing:
        return
    is_premium_chat = user1.is_premium or user2.is_premium
    expires_at = None if is_premium_chat else \
        (datetime.utcnow() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        """INSERT INTO chat_sessions
           (user1_id, user2_id, user1_tg_id, user2_tg_id, is_premium_chat, expires_at)
           VALUES (?,?,?,?,?,?)""",
        (user1.id, user2.id, user1.telegram_id, user2.telegram_id,
         int(is_premium_chat), expires_at),
    )
    db.commit()
    session_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    duration = "unlimited" if is_premium_chat else "5 minutes"
    await _notify_chat_start(
        user1.telegram_id, user2.name, duration, user1.language or "en", session_id
    )
    await _notify_chat_start(
        user2.telegram_id, user1.name, duration, user2.language or "en", session_id
    )


async def cleanup_expired_sessions(db):
    """Called by scheduler every minute."""
    try:
        expired = db.execute(
            "SELECT id, user1_tg_id, user2_tg_id FROM chat_sessions WHERE is_active=1 AND expires_at IS NOT NULL AND expires_at < datetime('now')"
        ).fetchall()
        for session_id, tg1, tg2 in expired:
            try:
                db.execute("UPDATE chat_sessions SET is_active=0 WHERE id=?", (session_id,))
                db.commit()
                await _notify_chat_end(tg1, session_id)
                await _notify_chat_end(tg2, session_id)
            except Exception as e:
                print(f"[CHAT CLEANUP] session {session_id} failed: {type(e).__name__}")
    except Exception as e:
        print(f"[CHAT CLEANUP] error: {type(e).__name__}")


async def notify_expiring_sessions(db):
    """Offer one paid extension when a free chat has about a minute left."""
    try:
        sessions = db.execute(
            """SELECT id,user1_tg_id,user2_tg_id FROM chat_sessions
               WHERE is_active=1 AND is_premium_chat=0
                 AND expires_at > datetime('now')
                 AND expires_at <= datetime('now','+1 minute')
                 AND COALESCE(random_letter_id,0)=0
                 AND extension_notified=0"""
        ).fetchall()
        for session_id, tg1, tg2 in sessions:
            try:
                db.execute(
                    "UPDATE chat_sessions SET extension_notified=1 "
                    "WHERE id=? AND extension_notified=0",
                    (session_id,),
                )
                db.commit()
            except Exception as e:
                print(f"[CHAT EXTEND] reminder state save failed for {session_id}: {type(e).__name__}")
                continue
            await _notify_chat_expiring(tg1, session_id)
            await _notify_chat_expiring(tg2, session_id)
    except Exception as e:
        print(f"[CHAT EXTEND] reminder scan failed: {type(e).__name__}")


async def notify_missed_chats(db):
    """Called by scheduler — notify users who got a chat session but sent no message within 1 min."""
    try:
        # Sessions created more than 1 min ago, still active or just expired, with 0 messages
        cutoff = (datetime.utcnow() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        sessions = db.execute(
            """SELECT cs.id, cs.user1_tg_id, cs.user2_tg_id, cs.created_at
               FROM chat_sessions cs
               WHERE cs.created_at <= ?
               AND cs.is_premium_chat = 0
               AND cs.is_active = 0
               AND cs.missed_notified = 0
               AND NOT EXISTS (
                   SELECT 1 FROM chat_messages cm WHERE cm.session_id = cs.id
               )""",
            (cutoff,),
        ).fetchall()
        token = os.getenv("TELEGRAM_BOTS_KEY", "")
        if not token:
            return
        import httpx
        for session_id, tg1, tg2, _created_at in sessions:
            from strings import get as s
            for tg_id in [tg1, tg2]:
                if not tg_id or is_known_blocked_recipient(tg_id):
                    continue
                try:
                    async with httpx.AsyncClient(timeout=10) as client:
                        response = await client.post(
                            f"https://api.telegram.org/bot{token}/sendMessage",
                            json={
                                "chat_id": tg_id,
                                "text": s(_user_lang(tg_id), "chat_missed"),
                                "parse_mode": "HTML",
                            },
                        )
                    if not response.is_success:
                        remember_if_forbidden(tg_id, response=response)
                except Exception as e:
                    if not remember_if_forbidden(tg_id, error=e):
                        _ERROR_LOGGER.error(
                            "missed-chat notification failed error_type=%s",
                            type(e).__name__,
                        )
            # Mark as notified using a dedicated column, not a fake chat message
            try:
                db.execute(
                    "UPDATE chat_sessions SET missed_notified=1 WHERE id=?",
                    (session_id,),
                )
                db.commit()
            except Exception:
                pass
    except Exception as e:
        print(f"[CHAT MISSED] error: {type(e).__name__}")


def _user_lang(tg_id: str) -> str:
    """Fetch a user's chosen language (fallback en)."""
    try:
        from database import get_conn
        c = get_conn()
        r = c.execute("SELECT language FROM users WHERE telegram_id=?", (tg_id,)).fetchone()
        c.close()
        return (r[0] if r and r[0] else "en")
    except Exception:
        return "en"


async def _notify_chat_start(
    tg_id: str, other_name: str, duration: str, lang: str, session_id: int
):
    token = os.getenv("TELEGRAM_BOTS_KEY", "")
    if not tg_id or not token or is_known_blocked_recipient(tg_id):
        return
    from textsafe import esc
    from strings import get as s
    # HTML + escaping: a crafted name must not inject markup/phishing links.
    text = s(lang or "en", "chat_started", name=esc(other_name), duration=duration)
    text += "\n\n" + s(lang or "en", "chat_feedback_ai_notice")
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": tg_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": _chat_feedback_markup(session_id, lang),
                },
            )
        if not response.is_success and not remember_if_forbidden(
            tg_id, response=response
        ):
            _ERROR_LOGGER.error(
                "chat-start notification rejected status_code=%s",
                response.status_code,
            )
    except Exception as exc:
        if not remember_if_forbidden(tg_id, error=exc):
            _ERROR_LOGGER.error(
                "chat-start notification failed error_type=%s",
                type(exc).__name__,
            )


async def _notify_chat_expiring(tg_id: str, session_id: int):
    token = os.getenv("TELEGRAM_BOTS_KEY", "")
    if not tg_id or not token or is_known_blocked_recipient(tg_id):
        return
    from strings import get as s
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": tg_id,
                    "text": s(_user_lang(tg_id), "chat_ending_soon"),
                    "parse_mode": "HTML",
                    "reply_markup": _chat_offer_markup(session_id),
                },
            )
        if not response.is_success:
            if not remember_if_forbidden(tg_id, response=response):
                _ERROR_LOGGER.error(
                    "chat-expiry notification rejected status_code=%s",
                    response.status_code,
                )
    except Exception as e:
        if not remember_if_forbidden(tg_id, error=e):
            _ERROR_LOGGER.error(
                "chat-expiry notification failed error_type=%s",
                type(e).__name__,
            )


async def _notify_chat_end(tg_id: str, session_id: int | None = None):
    token = os.getenv("TELEGRAM_BOTS_KEY", "")
    if not tg_id or not token or is_known_blocked_recipient(tg_id):
        return
    from strings import get as s
    text = s(
        _user_lang(tg_id),
        "chat_ended_offer" if session_id else "chat_ended",
    )
    payload = {
        "chat_id": tg_id,
        "text": text,
        "parse_mode": "HTML",
    }
    if session_id:
        payload["reply_markup"] = _chat_offer_markup(session_id)
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json=payload,
            )
        if not response.is_success:
            if not remember_if_forbidden(tg_id, response=response):
                _ERROR_LOGGER.error(
                    "chat-end notification rejected status_code=%s",
                    response.status_code,
                )
    except Exception as e:
        if not remember_if_forbidden(tg_id, error=e):
            _ERROR_LOGGER.error(
                "chat-end notification failed error_type=%s",
                type(e).__name__,
            )
