import os
import re
import time
import asyncio
import hmac
import base64
import hashlib
import json
import httpx
import uvicorn
from contextlib import asynccontextmanager
from datetime import datetime
from fastapi import FastAPI, Depends, Request, HTTPException
from fastapi.responses import JSONResponse, Response, HTMLResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from matching import parse_preferences
from product import APP_NAME

load_dotenv()

from logging_config import (
    configure_logging,
    get_error_logger,
    get_operations_logger,
)

try:
    configure_logging()
except Exception as exc:
    get_error_logger().error(
        "managed file logging unavailable error_type=%s",
        type(exc).__name__,
    )

# Telegram file_ids are opaque tokens with no fixed length, but they always
# consist of a single segment of base64url characters. This rejects anything
# that isn't a plausible file_id (path traversal, control chars, SQL, etc.).
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")


def _valid_file_id(file_id: str) -> bool:
    return bool(file_id) and bool(_FILE_ID_RE.match(file_id))


def _webhook_secret(token: str) -> str:
    """Stable per-bot secret for Telegram's X-Telegram-Bot-Api-Secret-Token header.

    Telegram echoes this value on every webhook request, so even someone who
    discovers the webhook URL cannot forge updates without the derived secret.
    """
    return hashlib.sha256(("yourmeet-wh:" + token).encode()).hexdigest()

from database import init_db, get_conn, get_db
from routers import auth, profiles, chat, payment, vibe

BOT_TOKEN = os.getenv("TELEGRAM_BOTS_KEY", "")
ADMIN_BOT_TOKEN = os.getenv("ADMIN_BOT_TOKEN", "")
APP_URL = os.getenv("APP_URL", "")

bot_app = None
admin_bot_app = None
_FEATURE_STORE_READY = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot_app, admin_bot_app, _FEATURE_STORE_READY

    init_db()
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        store.initialize()
        store.invalidate_profile_cache()
        _FEATURE_STORE_READY = True
        await _sync_feature_outbox()
    except Exception as exc:
        get_error_logger().error(
            "feature store initialization failed (%s)", type(exc).__name__
        )

    if BOT_TOKEN and APP_URL:
        from bot import build_bot
        bot_app = build_bot()
        await bot_app.initialize()
        await bot_app.bot.set_webhook(
            f"{APP_URL}/webhook/{BOT_TOKEN}",
            secret_token=_webhook_secret(BOT_TOKEN),
            drop_pending_updates=True,
        )
        # Register the command menu so Telegram shows commands in autocomplete.
        try:
            from telegram import BotCommand
            await bot_app.bot.set_my_commands([
                BotCommand("start", "Create or update profile"),
                BotCommand("cancel", "Cancel profile setup"),
                BotCommand("browse", "Browse & swipe profiles"),
                BotCommand("matches", "See your matches"),
                BotCommand("profile", "View your profile"),
                BotCommand("stats", "Your activity stats"),
                BotCommand("premium", "Upgrade to Premium"),
                BotCommand("likes", "See your likes"),
                BotCommand("mystery", "Mystery Mode (Premium)"),
                BotCommand("share", "Invite friends"),
                BotCommand("language", "Change language"),
                BotCommand("boost", "Boost with Stars or Premium"),
                BotCommand("block", "Block a user"),
                BotCommand("filters", "Set age/distance filters"),
                BotCommand("engagement", "Manage optional AI prompts"),
                BotCommand("editprofile", "Edit your profile"),
                BotCommand("delete", "Delete your account"),
                BotCommand("confirmdelete", "Confirm account deletion"),
                BotCommand("about", "About Vibely"),
                BotCommand("help", "Show all commands"),
            ])
        except Exception as e:
            get_error_logger().error(
                "main bot command menu setup failed error_type=%s",
                type(e).__name__,
            )
        await bot_app.start()
        get_operations_logger().info("main bot webhook set")
    else:
        get_operations_logger().warning(
            "main bot webhook skipped because token or app URL is missing"
        )

    if ADMIN_BOT_TOKEN and APP_URL:
        from admin_bot import build_admin_bot
        admin_bot_app = build_admin_bot()
        await admin_bot_app.initialize()
        await admin_bot_app.bot.set_webhook(
            f"{APP_URL}/admin-webhook/{ADMIN_BOT_TOKEN}",
            secret_token=_webhook_secret(ADMIN_BOT_TOKEN),
            drop_pending_updates=True,
        )
        try:
            from telegram import BotCommand
            await admin_bot_app.bot.set_my_commands([
                BotCommand("start", "Admin bot start"),
                BotCommand("pending", "Show pending profiles"),
                BotCommand("pendingall", "Show all users with status"),
                BotCommand("stats", "Full app stats"),
                BotCommand("reports", "Show recent user reports"),
                BotCommand("post", "Generate promo post (lang)"),
                BotCommand("broadcast", "Send to all users"),
                BotCommand("stopbroadcast", "Stop the active broadcast"),
                BotCommand("remind", "Remind incomplete users"),
                BotCommand("remind_blocked", "Notify rejected users"),
                BotCommand("find", "Search user by name"),
                BotCommand("user", "View user details"),
                BotCommand("users", "List all users"),
                BotCommand("cleanup", "Find incomplete users"),
                BotCommand("confirmcleanup", "Delete incomplete users"),
                BotCommand("deleteuser", "Delete a user"),
                BotCommand("fixuser", "Reset a user to pending"),
                BotCommand("grantpremium", "Gift premium days (support)"),
                BotCommand("revokepremium", "Revoke premium (support)"),
                BotCommand("auditlog", "Show recent admin actions"),
            ])
        except Exception as e:
            get_error_logger().error(
                "admin bot command menu setup failed error_type=%s",
                type(e).__name__,
            )
        await admin_bot_app.start()
        get_operations_logger().info("admin bot webhook set")
    else:
        get_operations_logger().warning(
            "admin bot webhook skipped because token or app URL is missing"
        )

    scheduler = AsyncIOScheduler()
    scheduler.add_job(_cleanup_chats, "interval", minutes=1, misfire_grace_time=120, max_instances=1)
    scheduler.add_job(_notify_chat_extensions, "interval", minutes=1, misfire_grace_time=120, max_instances=1)
    scheduler.add_job(_notify_missed_chats, "interval", minutes=1, misfire_grace_time=120, max_instances=1)
    scheduler.add_job(_expire_premium, "interval", hours=1, misfire_grace_time=600, max_instances=1)
    scheduler.add_job(
        _run_reengagement_notifications,
        "interval",
        minutes=10,
        misfire_grace_time=600,
        max_instances=1,
    )
    scheduler.add_job(
        _cleanup_reengagement_history,
        "cron",
        hour=3,
        timezone="UTC",
        misfire_grace_time=21_600,
        max_instances=1,
    )
    if _FEATURE_STORE_READY:
        scheduler.add_job(
            _sync_feature_outbox,
            "interval",
            seconds=30,
            misfire_grace_time=30,
            max_instances=1,
        )
    scheduler.start()
    get_operations_logger().info("background scheduler started")

    yield

    if bot_app:
        await bot_app.stop()
        await bot_app.shutdown()
    if admin_bot_app:
        await admin_bot_app.stop()
        await admin_bot_app.shutdown()
    scheduler.shutdown()


async def _sync_feature_outbox():
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if store.pending_outbox_count():
            await asyncio.to_thread(store.sync_outbox_once)
    except Exception as exc:
        get_error_logger().error(
            "feature outbox sync deferred (%s)", type(exc).__name__
        )


async def _cleanup_chats():
    try:
        from routers.chat import cleanup_expired_sessions
        db = get_conn()
        await cleanup_expired_sessions(db)
        db.close()
    except Exception as e:
        get_error_logger().error(
            "scheduled chat cleanup failed error_type=%s",
            type(e).__name__,
        )


async def _notify_missed_chats():
    try:
        from routers.chat import notify_missed_chats
        db = get_conn()
        await notify_missed_chats(db)
        db.close()
    except Exception as e:
        get_error_logger().error(
            "scheduled missed-chat notification failed error_type=%s",
            type(e).__name__,
        )


async def _notify_chat_extensions():
    db = None
    try:
        from routers.chat import notify_expiring_sessions
        db = get_conn()
        await notify_expiring_sessions(db)
    except Exception as e:
        get_error_logger().error(
            "scheduled chat-extension notification failed error_type=%s",
            type(e).__name__,
        )
    finally:
        if db:
            db.close()


async def _expire_premium():
    try:
        db = get_conn()
        rows = db.execute(
            "SELECT telegram_id FROM users "
            "WHERE is_premium=1 AND premium_until != '' AND premium_until < datetime('now')"
        ).fetchall()
        db.execute(
            "UPDATE users SET is_premium=0, super_likes_left=1, daily_swipes=10 "
            "WHERE is_premium=1 AND premium_until != '' AND premium_until < datetime('now')"
        )
        db.commit()
        db.close()
        if not rows:
            return
        # Tell users their premium expired — silence reads like a billing bug.
        token = os.getenv("TELEGRAM_BOTS_KEY", "").strip().strip("'\"")
        if not token:
            return
        import httpx
        for (tg_id,) in rows:
            if not tg_id:
                continue
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    await client.post(
                        f"https://api.telegram.org/bot{token}/sendMessage",
                        json={
                            "chat_id": tg_id,
                            "text": "⏰ <b>Your Premium has expired.</b>\n\n"
                                    "You're back on the free plan (10 swipes/day).\n"
                                    "Renew anytime with /premium — unlimited swipes & chat are waiting!",
                            "parse_mode": "HTML",
                        },
                    )
            except Exception:
                pass
    except Exception as e:
        get_error_logger().error(
            "scheduled premium expiry failed error_type=%s",
            type(e).__name__,
        )


async def _run_reengagement_notifications():
    if not bot_app:
        return
    try:
        from reengagement import run_due_reengagement

        counts = await run_due_reengagement(bot_app.bot)
        if counts["sent"] or counts["failed"]:
            get_operations_logger().info(
                "AI re-engagement run sent=%s failed=%s skipped=%s",
                counts["sent"],
                counts["failed"],
                counts["skipped"],
            )
    except Exception as exc:
        get_error_logger().error(
            "scheduled AI re-engagement failed error_type=%s",
            type(exc).__name__,
        )


async def _cleanup_reengagement_history():
    try:
        from reengagement import cleanup_reengagement_history

        await asyncio.to_thread(cleanup_reengagement_history)
    except Exception as exc:
        get_error_logger().error(
            "AI re-engagement history cleanup failed error_type=%s",
            type(exc).__name__,
        )


# docs/redoc/openapi disabled: FastAPI exposes them publicly by default, which
# hands outsiders a complete map of every endpoint (mini app era is over, no
# one needs the schema).
app = FastAPI(
    title=APP_NAME,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Basic hardening headers — the terms/privacy pages must not be framable."""
    response = await call_next(request)
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response

app.include_router(auth.router)
app.include_router(profiles.router)
app.include_router(chat.router)
app.include_router(payment.router)
app.include_router(vibe.router)


@app.get("/api/export")
async def export_data(request: Request, db=Depends(get_db)):
    """Export all of the current user's data (GDPR-style data portability)."""
    user = await auth.get_current_user(request, db=db)
    if not user:
        raise HTTPException(status_code=401, detail="unauthorized")
    cols = ", ".join(auth.USER_COLS)
    row = db.execute(f"SELECT {cols} FROM users WHERE id=?", (user.id,)).fetchone()
    u = auth.row_to_user(row)
    profile = {
        "id": u.id, "name": u.name, "age": u.age, "gender": u.gender,
        "gender_self_description": getattr(u, "gender_self_description", "") or "",
        "interested_in": sorted(parse_preferences(getattr(u, "interested_in", ""))),
        "bio": getattr(u, "bio", ""), "city": getattr(u, "city", ""),
        "photos": json.loads(getattr(u, "photos", "[]") or "[]"),
        "interests": json.loads(getattr(u, "interests", "[]") or "[]"),
        "social_handle": getattr(u, "social_handle", "") or "",
        "language": getattr(u, "language", "en"),
        "dating_intent": getattr(u, "dating_intent", "long_term") or "long_term",
        "legacy_profile_data": {
            "marital_intent": getattr(u, "marital_intent", "") or "",
            "deeni_level": getattr(u, "deeni_level", "") or "",
            "sect": getattr(u, "sect", "") or "",
            "family_values": getattr(u, "family_values", "") or "",
            "guardian_consented": bool(getattr(u, "guardian_consented", 0)),
        },
        "is_verified": u.is_verified, "is_premium": u.is_premium,
        "profile_views": getattr(u, "profile_views", 0),
        "created_at": getattr(u, "created_at", ""),
    }
    likes_given = [r[0] for r in db.execute("SELECT to_user FROM likes WHERE from_user=?", (user.id,)).fetchall()]
    likes_received = [r[0] for r in db.execute("SELECT from_user FROM likes WHERE to_user=?", (user.id,)).fetchall()]
    matches = [r[0] for r in db.execute("SELECT id FROM matches WHERE user1_id=? OR user2_id=?", (user.id, user.id)).fetchall()]
    reports = [r[0] for r in db.execute("SELECT reported_id FROM reports WHERE reporter_id=?", (user.id,)).fetchall()]
    blocks = [r[0] for r in db.execute("SELECT blocked_id FROM user_blocks WHERE blocker_id=?", (user.id,)).fetchall()]
    return JSONResponse({
        "profile": profile,
        "likes_given_to": likes_given,
        "likes_received_from": likes_received,
        "match_ids": matches,
        "reported_users": reports,
        "blocked_users": blocks,
        "exported_at": datetime.utcnow().isoformat(),
    })


@app.get("/photo/{file_id:path}")
async def proxy_photo(file_id: str, request: Request, db=Depends(get_db)):
    # Reject anything that isn't a plausible Telegram file_id before it ever
    # reaches the Telegram API (blocks path traversal and injection).
    if not _valid_file_id(file_id):
        raise HTTPException(status_code=400, detail="invalid file_id")

    # Only authenticated users may fetch photos through the proxy.
    user = await auth.get_current_user(request, db=db)
    if not user:
        raise HTTPException(status_code=401, detail="unauthorized")
    from profile_privacy import can_view_photo_file
    if not can_view_photo_file(db, user.id, file_id):
        return Response(status_code=404)

    token = os.getenv("TELEGRAM_BOTS_KEY", "").strip().strip("'\"")
    if not token:
        return Response(status_code=404)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"https://api.telegram.org/bot{token}/getFile?file_id={file_id}")
            if r.is_success and r.json().get("ok"):
                file_path = r.json()["result"]["file_path"]
                img = await client.get(f"https://api.telegram.org/file/bot{token}/{file_path}")
                return Response(content=img.content, media_type="image/jpeg")
    except Exception as e:
        get_error_logger().error(
            "photo proxy failed error_type=%s",
            type(e).__name__,
        )
    return Response(status_code=404)


@app.post("/webhook/{token}")
async def webhook(token: str, request: Request):
    if (
        not BOT_TOKEN
        or not hmac.compare_digest(token, BOT_TOKEN)
        or not bot_app
        or not hmac.compare_digest(
            request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""),
            _webhook_secret(BOT_TOKEN),
        )
    ):
        return JSONResponse({"error": "invalid"}, status_code=403)
    from telegram import Update
    update = Update.de_json(await request.json(), bot_app.bot)
    await bot_app.process_update(update)
    return JSONResponse({"ok": True})


@app.post("/admin-webhook/{token}")
async def admin_webhook(token: str, request: Request):
    if (
        not ADMIN_BOT_TOKEN
        or not hmac.compare_digest(token, ADMIN_BOT_TOKEN)
        or not admin_bot_app
        or not hmac.compare_digest(
            request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""),
            _webhook_secret(ADMIN_BOT_TOKEN),
        )
    ):
        return JSONResponse({"error": "invalid"}, status_code=403)
    from telegram import Update
    update = Update.de_json(await request.json(), admin_bot_app.bot)
    await admin_bot_app.process_update(update)
    return JSONResponse({"ok": True})


@app.api_route("/ping", methods=["GET", "HEAD"])
def ping():
    return JSONResponse({"status": "ok"})


# ── Public web profiles (/p/<id>) ────────────────────────────────────────────
# Bot buttons link here. Links are HMAC-signed and expire in 1 hour, so a
# leaked URL goes stale and outsiders can't enumerate profiles by id.

_PROFILE_LINK_TTL = 3600


def profile_sig(viewer_id: int, target_id: int, exp: int) -> str:
    secret = os.getenv("SECRET_KEY", "")
    msg = f"{viewer_id}:{target_id}:{exp}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def make_profile_link(viewer_id: int, target_id: int) -> str:
    """Signed, time-limited /p/ URL — also imported by bot.py for buttons."""
    exp = int(time.time()) + _PROFILE_LINK_TTL
    return f"{APP_URL}/p/{target_id}?v={viewer_id}&e={exp}&t={profile_sig(viewer_id, target_id, exp)}"


_PHOTO_CACHE: dict = {}


async def _photo_b64(file_id: str) -> str:
    """Download a profile photo via the MAIN bot's file_id, base64 for embed."""
    now = time.time()
    cached = _PHOTO_CACHE.get(file_id)
    if cached and now - cached[1] < 600:
        return cached[0]
    token = os.getenv("TELEGRAM_BOTS_KEY", "").strip().strip("'\"")
    if not token or not _valid_file_id(file_id):
        return ""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"https://api.telegram.org/bot{token}/getFile?file_id={file_id}")
            if not (r.is_success and r.json().get("ok")):
                return ""
            fp = r.json()["result"]["file_path"]
            img = await client.get(f"https://api.telegram.org/file/bot{token}/{fp}")
            if not img.is_success:
                return ""
            b64 = base64.b64encode(img.content).decode()
        if len(_PHOTO_CACHE) > 64:
            _PHOTO_CACHE.clear()
        _PHOTO_CACHE[file_id] = (b64, now)
        return b64
    except Exception:
        return ""


_PROFILE_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__NAME__ — Vibely</title>
<meta property="og:title" content="__NAME__ on Vibely">
<meta name="theme-color" content="#100b19">
<link rel="icon" href="/favicon.ico">
<style>
* {box-sizing:border-box}
html {min-height:100%;background:#100b19}
body {
    min-height:100vh;
    margin:0;
    padding:34px 20px;
    color:#fbf7ff;
    font-family:"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    line-height:1.6;
    background:
        radial-gradient(ellipse at 12% 0%,rgba(176,75,255,.18),transparent 34%),
        radial-gradient(ellipse at 92% 18%,rgba(255,86,157,.12),transparent 28%),
        linear-gradient(180deg,#100b19 0%,#0e0a16 100%);
}
a {color:inherit;text-decoration:none}
a:focus-visible {outline:3px solid #f079c8;outline-offset:4px}
.page-shell {width:min(100%,980px);margin:0 auto}
.topbar {
    display:flex;
    align-items:center;
    justify-content:space-between;
    gap:16px;
    margin:0 0 22px;
}
.brand {display:inline-flex;align-items:center;gap:10px;font-size:1.1rem;font-weight:750;letter-spacing:-.04em}
.brand img {width:34px;height:34px;border-radius:10px}
.page-label {color:#b8acc8;font-size:.73rem;font-weight:700;letter-spacing:.14em;text-transform:uppercase}
.profile-card {
    display:grid;
    grid-template-columns:minmax(0,.92fr) minmax(0,1.08fr);
    overflow:hidden;
    border:1px solid rgba(238,222,255,.14);
    border-radius:30px;
    background:rgba(24,17,36,.86);
    box-shadow:0 28px 72px rgba(2,0,10,.42);
    animation:rise-in .45s ease-out both;
}
.visual {position:relative;min-height:660px;overflow:hidden;background:#21152e}
.visual::after {
    position:absolute;
    inset:40% 0 0;
    background:linear-gradient(180deg,transparent,rgba(13,9,20,.48));
    content:"";
    pointer-events:none;
}
.photo {position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.nophoto {
    position:absolute;
    inset:0;
    display:flex;
    flex-direction:column;
    align-items:center;
    justify-content:center;
    gap:10px;
    color:#ded3ec;
    font-size:.9rem;
    background:
        radial-gradient(circle at 50% 42%,rgba(229,139,255,.2),transparent 28%),
        linear-gradient(145deg,#241831,#392044 58%,#23162e);
}
.nophoto::before {color:#f079c8;font-size:5rem;line-height:1;content:"✦"}
.visual-label {
    position:absolute;
    z-index:1;
    bottom:22px;
    left:24px;
    padding:8px 12px;
    border:1px solid rgba(255,255,255,.2);
    border-radius:999px;
    color:#fff;
    background:rgba(16,11,25,.6);
    backdrop-filter:blur(12px);
    font-size:.75rem;
    font-weight:650;
}
.profile-content {align-self:center;padding:clamp(28px,5vw,58px)}
.eyebrow {
    display:inline-flex;
    align-items:center;
    gap:8px;
    margin-bottom:20px;
    color:#e58bff;
    font-size:.72rem;
    font-weight:750;
    letter-spacing:.14em;
    text-transform:uppercase;
}
.eyebrow::before {width:7px;height:7px;border-radius:50%;background:#f079c8;content:""}
h1 {
    display:flex;
    align-items:baseline;
    flex-wrap:wrap;
    gap:8px 12px;
    margin:0;
    font-size:clamp(2rem,4vw,3rem);
    line-height:1.08;
    letter-spacing:-.055em;
    overflow-wrap:anywhere;
}
.age {color:#e58bff;font-size:.68em;font-weight:500;letter-spacing:-.02em}
.badges {display:flex;flex-wrap:wrap;gap:8px;margin-top:18px}
.badge {
    padding:6px 11px;
    border:1px solid rgba(229,139,255,.24);
    border-radius:999px;
    color:#f2dfff;
    background:rgba(190,91,255,.1);
    font-size:.75rem;
    font-weight:650;
}
.meta {
    margin-top:20px;
    color:#ded3ec;
    font-size:.92rem;
    line-height:1.8;
}
.bio-block,.interests-block {margin-top:30px}
.bio-block h2,.interests-block h2 {margin:0 0 10px;color:#b8acc8;font-size:.72rem;letter-spacing:.13em;text-transform:uppercase}
.bio {
    color:#f3eaff;
    font-size:1rem;
    line-height:1.8;
    white-space:pre-wrap;
    overflow-wrap:anywhere;
}
.tags {display:flex;flex-wrap:wrap;gap:9px}
.tag {
    padding:7px 12px;
    border:1px solid rgba(229,139,255,.22);
    border-radius:999px;
    color:#f5dcff;
    background:rgba(190,91,255,.09);
    font-size:.82rem;
    font-weight:600;
}
.trust-card {
    display:flex;
    align-items:center;
    gap:14px;
    margin-top:28px;
    padding:16px 18px;
    border:1px solid rgba(126,235,194,.22);
    border-radius:18px;
    background:linear-gradient(120deg,rgba(52,170,130,.12),rgba(145,105,255,.1));
}
.trust-score {
    display:grid;
    width:58px;
    height:58px;
    flex:0 0 58px;
    place-items:center;
    border:1px solid rgba(126,235,194,.35);
    border-radius:50%;
    color:#b9ffdf;
    background:rgba(52,170,130,.12);
    font-weight:800;
}
.trust-copy strong {display:block;color:#e8fff4;font-size:.95rem}
.trust-copy span {display:block;margin-top:4px;color:#b8acc8;font-size:.8rem}
.trust-breakdown {
    margin-top:12px;
    padding:15px 18px;
    border:1px solid rgba(229,139,255,.18);
    border-radius:16px;
    color:#ded3ec;
    background:rgba(255,255,255,.025);
    font-size:.86rem;
    line-height:1.7;
}
.trust-breakdown summary {color:#f2dfff;font-weight:700;cursor:pointer}
.trust-breakdown ul {margin:12px 0 0;padding-left:20px}
.trust-tip {margin:10px 0 0;color:#b8acc8}
.actions {margin-top:32px}
.actions:empty {display:none}
.button {
    display:inline-flex;
    min-height:48px;
    align-items:center;
    justify-content:center;
    gap:9px;
    padding:0 20px;
    border:1px solid transparent;
    border-radius:999px;
    color:#fff;
    background:linear-gradient(120deg,#f079c8,#ba68ff 55%,#8a73ff);
    box-shadow:0 14px 32px rgba(172,80,255,.22);
    font-size:.9rem;
    font-weight:700;
    transition:transform .2s ease,box-shadow .2s ease;
}
.button:hover {transform:translateY(-2px);box-shadow:0 18px 36px rgba(172,80,255,.3)}
.page-footer {
    display:flex;
    justify-content:space-between;
    gap:14px;
    margin:18px 4px 0;
    color:#9588a6;
    font-size:.78rem;
}
.page-footer a {color:#ded3ec}
@keyframes rise-in {from {opacity:0;transform:translateY(12px)}to {opacity:1;transform:translateY(0)}}
@media (max-width:720px) {
    body {padding:18px 12px 24px}
    .topbar {margin:0 4px 14px}
    .profile-card {grid-template-columns:1fr;border-radius:24px}
    .visual {min-height:0;aspect-ratio:1/1.08}
    .profile-content {padding:28px 24px 32px}
    .page-footer {padding:0 4px;flex-direction:column}
}
@media (prefers-reduced-motion:reduce) {
    *,*::before,*::after {scroll-behavior:auto!important;animation-duration:.01ms!important;transition-duration:.01ms!important}
}
</style>
</head>
<body>
<div class="page-shell">
    <header class="topbar">
        <a class="brand" href="/" aria-label="Vibely home">
            <img src="/static/img/vibely-mark.svg" alt="">
            <span>Vibely</span>
        </a>
        <span class="page-label">A profile worth knowing</span>
    </header>
    <main class="profile-card">
        <div class="visual">
            __PHOTO__
            <span class="visual-label">A little more about them</span>
        </div>
        <section class="profile-content" aria-label="Profile details">
            <div class="eyebrow">Meet your people</div>
            <h1>__NAME__ <span class="age">__AGE__</span></h1>
            <div class="badges">__BADGES__</div>
            <div class="meta">__META__</div>
            __BIO__
            __TAGS__
            __TRUST__
            __TRUST_BREAKDOWN__
            <div class="actions">__BUTTON__</div>
        </section>
    </main>
    <footer class="page-footer">
        <span>Vibely · Good people. Better connections.</span>
        <a href="/profile-setup">Make your own profile ↗</a>
    </footer>
</div>
</body></html>"""


@app.get("/p/{target_id}")
async def profile_page(target_id: int, v: int = 0, e: int = 0, t: str = ""):
    # Signature + expiry gate — unsigned links must never reveal profiles.
    if not hmac.compare_digest(t, profile_sig(v, target_id, e)) or e < int(time.time()):
        raise HTTPException(status_code=404)

    from database import row_to_user, USER_COLS
    from profile_privacy import can_access_profile, can_view_profile_photo
    from textsafe import esc
    db = get_conn()
    cols = ", ".join(USER_COLS)
    row = db.execute(f"SELECT {cols} FROM users WHERE id=?", (target_id,)).fetchone()
    allowed = can_access_profile(db, v, target_id)
    db.close()
    u = row_to_user(row)
    if not u or not allowed:
        raise HTTPException(status_code=404)

    trust = None
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if store.initialized:
            trust = store.get_trust_breakdown(u.id)
    except Exception as exc:
        get_error_logger().error(
            "signed profile trust data unavailable error_type=%s",
            type(exc).__name__,
        )

    from datetime import datetime as _dt
    mystery = not can_view_profile_photo(v, target_id, getattr(u, "mystery_until", ""))

    photo_html = '<div class="nophoto">Photo unavailable</div>'
    if mystery:
        photo_html = '<div class="nophoto">Hidden profile</div>'
    elif getattr(u, "photo", ""):
        b64 = await _photo_b64(u.photo)
        if b64:
            photo_html = f'<img class="photo" src="data:image/jpeg;base64,{b64}" alt="profile photo">'

    badges = []
    if u.is_verified:
        badges.append('<span class="badge">Verified</span>')
    if u.is_premium:
        badges.append('<span class="badge">Premium</span>')
    try:
        bu = getattr(u, "boosted_until", "") or ""
        if bu and _dt.strptime(bu, "%Y-%m-%d %H:%M:%S") > _dt.utcnow():
            badges.append('<span class="badge">Boosted</span>')
    except ValueError:
        pass

    dating_intent = getattr(u, "dating_intent", "long_term") or "long_term"
    intent_map = {
        "long_term": "Long-term",
        "short_term": "Something casual",
        "new_friends": "New friends",
        "figuring_it_out": "Still figuring it out",
    }

    meta_parts = []
    if getattr(u, "city", ""):
        meta_parts.append(f"City: {esc(u.city)}")
    if u.gender:
        gender_label = (
            "Man" if u.gender in {"male", "man"}
            else "Woman" if u.gender in {"female", "woman"}
            else "Non-binary" if u.gender == "nonbinary"
            else esc(getattr(u, "gender_self_description", "") or "Another gender")
        )
        meta_parts.append(f"Gender: {gender_label}")
    meta_parts.append(f"Looking for: {intent_map.get(dating_intent, 'Long-term')}")

    try:
        interests = json.loads(getattr(u, "interests", "[]") or "[]")[:8]
    except Exception:
        interests = []
    tags_html = (
        '<section class="interests-block"><h2>Interests</h2><div class="tags">'
        + "".join(f'<span class="tag">#{esc(i)}</span>' for i in interests)
        + "</div></section>"
        if interests else ""
    )
    bio = getattr(u, "bio", "") or ""
    bio_html = (
        f'<section class="bio-block"><h2>About</h2><div class="bio">{esc(bio)}</div></section>'
        if bio else ""
    )
    if trust:
        trust_html = (
            '<section class="trust-card" aria-label="Trust score">'
            f'<span class="trust-score">{trust["score"]}</span>'
            '<div class="trust-copy"><strong>Trust score</strong>'
            '<span>A community signal, not a safety guarantee</span></div></section>'
        )
        trust_breakdown_html = ""
        if v == target_id:
            trust_breakdown_html = (
                '<details class="trust-breakdown"><summary>Trust Breakdown</summary>'
                '<ul>'
                f'<li>Positive · Grateful feedback: {trust["grateful_count"]}</li>'
                f'<li>Needs attention · Awkward feedback: {trust["awkward_count"]}</li>'
                '</ul>'
                '<p class="trust-tip">Keep conversations respectful, listen to boundaries, '
                'and respond thoughtfully. Feedback is rate-limited and only changes '
                'the score gradually.</p></details>'
            )
    else:
        trust_html = (
            '<section class="trust-card" aria-label="Trust score">'
            '<div class="trust-copy"><strong>Trust score temporarily unavailable</strong>'
            '<span>This does not affect profile access.</span></div></section>'
        )
        trust_breakdown_html = ""

    name = esc(u.name or "Someone")
    _bu = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    edit_href = f"https://t.me/{_bu}?start=editprofile" if _bu else ""
    button_html = (
        f'<a class="button" href="{edit_href}" target="_blank" rel="noopener noreferrer">Edit my profile ↗</a>'
        if (v == target_id and edit_href) else ""
    )
    page = (
        _PROFILE_PAGE
        .replace("__PHOTO__", photo_html)
        .replace("__NAME__", name)
        .replace("__AGE__", str(u.age or ""))
        .replace("__BADGES__", "".join(badges))
        .replace("__META__", " · ".join(meta_parts))
        .replace("__BIO__", bio_html)
        .replace("__TAGS__", tags_html)
        .replace("__TRUST__", trust_html)
        .replace("__TRUST_BREAKDOWN__", trust_breakdown_html)
        .replace("__BUTTON__", button_html)
    )
    return HTMLResponse(page)


_FAVICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<defs><linearGradient id="g" x1="0" x2="1" y1="0" y2="1">'
    '<stop stop-color="#ff5fac"/><stop offset="1" stop-color="#9d62ff"/></linearGradient></defs>'
    '<rect x="1" y="1" width="62" height="62" rx="18" fill="#17112b"/>'
    '<path d="M32 50S12 38 12 25a10 10 0 0 1 19-4 10 10 0 0 1 21 4c0 13-20 25-20 25Z" fill="url(#g)"/>'
    '</svg>'
)


def _render_page(path: str, bot_link: str = "", bot_username: str = "") -> HTMLResponse:
    with open(path, encoding="utf-8") as f:
        html = f.read()
    if bot_link:
        html = html.replace("__BOT_LINK__", bot_link)
    html = html.replace("__BOT_USERNAME__", bot_username)
    return HTMLResponse(html)


@app.get("/")
async def home():
    bot_username = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    bot_link = f"https://t.me/{bot_username}?start=ref_home" if bot_username else "https://t.me"
    return _render_page("static/home.html", bot_link)


@app.get("/about")
async def about_page():
    bot_username = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    bot_link = f"https://t.me/{bot_username}?start=ref_about" if bot_username else "https://t.me"
    return _render_page("static/about.html", bot_link)


@app.get("/how-it-works")
async def how_it_works_page():
    bot_username = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    bot_link = f"https://t.me/{bot_username}?start=ref_how" if bot_username else "https://t.me"
    return _render_page("static/how-it-works.html", bot_link)


@app.get("/profile-setup")
async def profile_setup_page():
    bot_username = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", bot_username):
        bot_username = ""
    bot_link = f"https://t.me/{bot_username}?start=ref_profile_setup" if bot_username else "https://t.me"
    return _render_page("static/profile-setup.html", bot_link, bot_username)


@app.get("/favicon.ico")
def favicon():
    return Response(
        content=_FAVICON,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/terms", response_class=HTMLResponse)
def terms():
    with open("static/terms.html", encoding="utf-8") as f:
        return f.read()


@app.get("/privacy", response_class=HTMLResponse)
def privacy():
    with open("static/privacy.html", encoding="utf-8") as f:
        return f.read()


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
