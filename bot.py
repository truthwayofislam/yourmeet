import os
import json
import logging
import warnings
warnings.filterwarnings("ignore", message=".*per_message=False.*", category=UserWarning)
import time

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ConversationHandler, TypeHandler, filters, ContextTypes,
)
from strings import get as s
from textsafe import esc
import ratelimit
from matching import (
    GENDER_CODES,
    DISCOVERY_RULES_VERSION,
    candidate_accepts_age,
    cached_discovery_rows,
    discovery_filters_enabled,
    discovery_rank,
    has_location_coordinates,
    haversine_distance_km,
    interest_overlap_count,
    is_compatible,
    parse_discovery_filters,
    parse_preferences,
)
from product import APP_NAME, TERMS_VERSION
from telegram_delivery import (
    clear_blocked_recipient,
    is_known_blocked_recipient,
    remember_if_forbidden,
)

BOT_TOKEN = os.getenv("TELEGRAM_BOTS_KEY", "")
APP_URL = os.getenv("APP_URL", "")
LANGUAGE_OPTIONS = [
    ("🇬🇧 English", "en"), ("🇪🇸 Español", "es"), ("🇷🇺 Русский", "ru"),
    ("🇰🇷 한국어", "ko"), ("🇨🇳 中文", "zh"), ("🇮🇩 Indonesia", "id"),
    ("🇸🇦 العربية", "ar"), ("🇧🇷 Português", "pt"), ("🇫🇷 Français", "fr"),
    ("🇩🇪 Deutsch", "de"), ("🇹🇷 Türkçe", "tr"), ("🇮🇹 Italiano", "it"),
    ("🇯🇵 日本語", "ja"), ("🇮🇳 हिंदी", "hi"),
]

# Conversation states
(
    SETUP_NAME, SETUP_AGE, SETUP_GENDER, SETUP_GENDER_CUSTOM,
    SETUP_PREFERENCES, SETUP_CITY, SETUP_BIO, SETUP_DATING_INTENT,
    SETUP_VIBE, SETUP_PHOTO, SETUP_VOICE,
) = range(11)

_ERROR_LOGGER = logging.getLogger("vibely.errors")


class PrivateCallbackQueryHandler(CallbackQueryHandler):
    """CallbackQueryHandler restricted to private chats.

    CallbackQueryHandler has no filters= parameter, so the
    group-chat privacy lock lives in check_update instead.
    """

    def check_update(self, update: object):
        chat = getattr(update, "effective_chat", None)
        if chat is not None and getattr(chat, "type", None) != "private":
            return None
        return super().check_update(update)


def build_bot() -> Application:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(TypeHandler(Update, touch_user_activity), group=-1)

    # The bot is strictly a PRIVATE-chat product. Without ChatType.PRIVATE
    # filters, adding it to a group would leak: /browse would post profile
    # cards (with buttons) into the group, and an @mention or reply-to-bot in
    # a group would be FORWARDED to the member's private match.
    PRIV = filters.ChatType.PRIVATE

    setup_conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", cmd_start, filters=PRIV),
            PrivateCallbackQueryHandler(cb_setup_start, pattern=r"^setup:start$"),
            # MUST be a conversation entry point: cb_terms_accept returns
            # SETUP_NAME, which only starts the conversation when the handler
            # belongs to it. As a standalone handler the return is ignored and
            # the user's first message falls through to handle_message,
            # leaving every new signup stuck at the name step.
            PrivateCallbackQueryHandler(cb_terms_accept, pattern=r"^terms:accept$"),
            PrivateCallbackQueryHandler(
                cb_onboarding_language, pattern=r"^onboardlang:"
            ),
            CommandHandler("editprofile", cmd_edit_profile, filters=PRIV),
        ],
        states={
            SETUP_NAME:          [MessageHandler(filters.TEXT & ~filters.COMMAND & PRIV, setup_name)],
            SETUP_AGE:           [MessageHandler(filters.TEXT & ~filters.COMMAND & PRIV, setup_age)],
            SETUP_GENDER:        [PrivateCallbackQueryHandler(setup_gender, pattern=r"^sg:")],
            SETUP_GENDER_CUSTOM: [MessageHandler(filters.TEXT & ~filters.COMMAND & PRIV, setup_gender_custom)],
            SETUP_PREFERENCES:   [PrivateCallbackQueryHandler(setup_preferences, pattern=r"^pref:")],
            SETUP_CITY:          [MessageHandler(filters.TEXT & ~filters.COMMAND & PRIV, setup_city)],
            SETUP_BIO:           [MessageHandler(filters.TEXT & ~filters.COMMAND & PRIV, setup_bio)],
            SETUP_DATING_INTENT: [PrivateCallbackQueryHandler(setup_dating_intent, pattern=r"^di:")],
            SETUP_VIBE: [PrivateCallbackQueryHandler(setup_vibe_answer, pattern=r"^vibeonboard:")],
            SETUP_PHOTO:         [
                MessageHandler(filters.PHOTO & PRIV, setup_photo),
                MessageHandler(filters.VIDEO & PRIV, setup_photo),
                # Text at the photo step must NOT fall through to chat routing
                # — guide the user back instead of a dead end.
                MessageHandler(filters.TEXT & ~filters.COMMAND & PRIV, setup_photo_remind),
            ],
            SETUP_VOICE: [
                MessageHandler(filters.VOICE & PRIV, setup_voice_note),
                PrivateCallbackQueryHandler(
                    setup_voice_skip, pattern=r"^setupvoice:skip$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND & PRIV,
                    setup_voice_remind,
                ),
            ],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel, filters=PRIV)],
        allow_reentry=True,
        per_chat=True,
        per_user=True,
        per_message=False,
    )

    app.add_handler(setup_conv)
    app.add_handler(CommandHandler("profile", cmd_profile, filters=PRIV))
    app.add_handler(CommandHandler("browse", cmd_browse, filters=PRIV))
    app.add_handler(CommandHandler("matches", cmd_matches, filters=PRIV))
    app.add_handler(CommandHandler("stats", cmd_stats, filters=PRIV))
    app.add_handler(CommandHandler("premium", cmd_premium, filters=PRIV))
    app.add_handler(CommandHandler("share", cmd_share, filters=PRIV))
    app.add_handler(CommandHandler("help", cmd_help, filters=PRIV))
    app.add_handler(CommandHandler("delete", cmd_delete, filters=PRIV))
    app.add_handler(CommandHandler("confirmdelete", cmd_confirm_delete, filters=PRIV))
    app.add_handler(CommandHandler("language", cmd_language, filters=PRIV))
    app.add_handler(CommandHandler("boost", cmd_boost, filters=PRIV))
    app.add_handler(CommandHandler("mystery", cmd_mystery, filters=PRIV))
    app.add_handler(CommandHandler("likes", cmd_likes, filters=PRIV))
    app.add_handler(CommandHandler("block", cmd_block, filters=PRIV))
    app.add_handler(CommandHandler("filters", cmd_filters, filters=PRIV))
    app.add_handler(CommandHandler("engagement", cmd_engagement, filters=PRIV))
    app.add_handler(CommandHandler("letters", cmd_letters, filters=PRIV))
    app.add_handler(CommandHandler("letter", cmd_letter, filters=PRIV))
    app.add_handler(PrivateCallbackQueryHandler(cb_language, pattern=r"^lang:"))
    app.add_handler(PrivateCallbackQueryHandler(cb_buy, pattern=r"^buy:"))
    app.add_handler(PrivateCallbackQueryHandler(cb_filter, pattern=r"^filter:"))
    app.add_handler(PrivateCallbackQueryHandler(
        cb_engagement, pattern=r"^engagement:(?:on|off)$"
    ))
    app.add_handler(PrivateCallbackQueryHandler(cb_vibe, pattern=r"^vibe:"))
    app.add_handler(PrivateCallbackQueryHandler(cb_report, pattern=r"^report:\d+$"))
    app.add_handler(PrivateCallbackQueryHandler(cb_report_reason, pattern=r"^reportreason:"))
    app.add_handler(PrivateCallbackQueryHandler(
        cb_report_random_letter, pattern=r"^letterreport:\d+$"
    ))
    app.add_handler(PrivateCallbackQueryHandler(
        cb_start_random_letter_chat, pattern=r"^letterchat:\d+$"
    ))
    app.add_handler(PrivateCallbackQueryHandler(
        cb_message_intro, pattern=r"^message:\d+$"
    ))
    app.add_handler(PrivateCallbackQueryHandler(cb_like, pattern=r"^like:"))
    app.add_handler(PrivateCallbackQueryHandler(cb_skip, pattern=r"^skip:"))
    app.add_handler(PrivateCallbackQueryHandler(cb_superlike, pattern=r"^superlike:"))
    app.add_handler(PrivateCallbackQueryHandler(cb_boost_purchase, pattern=r"^purchase:boost$"))
    app.add_handler(PrivateCallbackQueryHandler(cb_reveal_like, pattern=r"^reveal:\d+$"))
    app.add_handler(PrivateCallbackQueryHandler(cb_rewind, pattern=r"^rewind$"))
    app.add_handler(PrivateCallbackQueryHandler(cb_icebreaker, pattern=r"^icebreaker:\d+$"))
    app.add_handler(PrivateCallbackQueryHandler(
        cb_icebreaker_cancel, pattern=r"^icebreaker_cancel:[0-9a-f]{32}$"
    ))
    app.add_handler(PrivateCallbackQueryHandler(cb_next, pattern=r"^next$"))
    app.add_handler(PrivateCallbackQueryHandler(cb_unmatch, pattern=r"^unmatch:"))
    app.add_handler(PrivateCallbackQueryHandler(cb_block_user, pattern=r"^blockuser:"))
    app.add_handler(PrivateCallbackQueryHandler(cb_chat_match, pattern=r"^chat_match:"))
    app.add_handler(PrivateCallbackQueryHandler(
        cb_chat_feedback, pattern=r"^chatfeedback:(?:awkward|grateful):\d+$"
    ))
    app.add_handler(PrivateCallbackQueryHandler(
        cb_chat_purchase, pattern=r"^chatpay:(?:30|unlimited):\d+$"
    ))
    app.add_handler(CommandHandler("about", cmd_about, filters=PRIV))
    app.add_handler(PrivateCallbackQueryHandler(cb_cmd, pattern=r"^cmd:"))
    from telegram.ext import PreCheckoutQueryHandler
    app.add_handler(PreCheckoutQueryHandler(pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & PRIV, handle_message))
    app.add_error_handler(error_handler)
    return app


async def error_handler(update, context):
    from telegram.error import TimedOut, NetworkError, RetryAfter
    err = context.error
    if isinstance(err, (TimedOut, NetworkError)):
        return
    if isinstance(err, RetryAfter):
        return
    _ERROR_LOGGER.error("bot update failed error_type=%s", type(err).__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _lang(update: Update) -> str:
    return (update.effective_user.language_code or "en")[:2]


async def touch_user_activity(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    actor = update.effective_user
    if not actor or actor.is_bot:
        return
    clear_blocked_recipient(actor.id)
    from database import get_conn
    db = None
    try:
        db = get_conn()
        db.execute(
            """UPDATE users SET last_active=datetime('now')
               WHERE telegram_id=? AND COALESCE(last_active,'') < datetime('now','-5 minutes')""",
            (str(actor.id),),
        )
        db.commit()
    except Exception as e:
        print(f"[ACTIVITY] last_active update failed for {actor.id}: {type(e).__name__}")
    finally:
        if db:
            db.close()


def _get_user(tg_id: str):
    from database import get_conn, row_to_user, USER_COLS
    db = get_conn()
    cols = ", ".join(USER_COLS)
    row = db.execute(f"SELECT {cols} FROM users WHERE telegram_id=?", (tg_id,)).fetchone()
    db.close()
    user = row_to_user(row)
    # Real-time premium expiry: the hourly sweep can lag up to 1 hour, so an
    # expired premium must be treated as FREE immediately on any action. The
    # sweep still flips the DB row and sends the "expired" notification.
    if user and user.is_premium:
        from datetime import datetime
        try:
            until = datetime.strptime(user.premium_until or "", "%Y-%m-%d %H:%M:%S")
            if until <= datetime.utcnow():
                user._data["is_premium"] = 0
        except (ValueError, TypeError):
            pass
    return user


def _telegram_message_error_is_expected(error):
    message = str(error).casefold()
    return any(
        phrase in message
        for phrase in (
            "message to delete not found",
            "message to edit not found",
            "message is not modified",
            "message can't be deleted",
            "message can not be deleted",
        )
    )


async def _safe_delete_message(bot, chat_id: int, message_id: int) -> bool:
    from telegram.error import TelegramError
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        return True
    except TelegramError as exc:
        if _telegram_message_error_is_expected(exc):
            _ERROR_LOGGER.debug(
                "transient message already unavailable operation=delete"
            )
        else:
            _ERROR_LOGGER.warning(
                "transient message cleanup failed operation=delete error_type=%s",
                type(exc).__name__,
            )
        return False


async def _safe_delete_update_message(ctx, chat_id: int, message) -> bool:
    message_id = getattr(message, "message_id", None)
    if not message_id:
        return False
    return await _safe_delete_message(ctx.bot, chat_id, message_id)


async def _safe_edit_message_text(message, text, **kwargs) -> bool:
    from telegram.error import TelegramError
    try:
        await message.edit_text(text, **kwargs)
        return True
    except TelegramError as exc:
        if "message is not modified" in str(exc).casefold():
            return True
        if _telegram_message_error_is_expected(exc):
            _ERROR_LOGGER.debug(
                "transient message already unavailable operation=edit_text"
            )
        else:
            _ERROR_LOGGER.warning(
                "transient message update failed operation=edit_text error_type=%s",
                type(exc).__name__,
            )
        return False


async def _safe_edit_message_reply_markup(message, reply_markup=None) -> bool:
    from telegram.error import TelegramError
    try:
        await message.edit_reply_markup(reply_markup=reply_markup)
        return True
    except TelegramError as exc:
        if "message is not modified" in str(exc).casefold():
            return True
        if _telegram_message_error_is_expected(exc):
            _ERROR_LOGGER.debug(
                "profile keyboard already unavailable operation=edit_markup"
            )
        else:
            _ERROR_LOGGER.warning(
                "profile keyboard update failed error_type=%s",
                type(exc).__name__,
            )
        return False


async def _send_chat_action(bot, chat_id: int, action: str) -> bool:
    from telegram.error import TelegramError
    try:
        await bot.send_chat_action(chat_id=chat_id, action=action)
        return True
    except TelegramError as exc:
        _ERROR_LOGGER.debug(
            "chat action unavailable action=%s error_type=%s",
            action,
            type(exc).__name__,
        )
        return False


def _claim_browse_card_action(ctx, query):
    message = getattr(query, "message", None)
    if not message:
        return None
    key = f"{getattr(message, 'chat_id', '')}:{message.message_id}"
    states = ctx.user_data.setdefault("browse_card_actions", {})
    if key in states:
        return None
    states[key] = "pending"
    while len(states) > 20:
        states.pop(next(iter(states)))
    return key


def _finish_browse_card_action(ctx, key, *, succeeded):
    states = ctx.user_data.get("browse_card_actions", {})
    if succeeded:
        states[key] = "done"
    else:
        states.pop(key, None)


async def _cleanup_chat(ctx, chat_id: int):
    last_id = ctx.user_data.get("last_keyboard_msg_id")
    if last_id:
        await _safe_delete_message(ctx.bot, chat_id, last_id)
        ctx.user_data["last_keyboard_msg_id"] = None

    recent = ctx.user_data.get("recent_bot_msg_ids", [])
    if not recent:
        return
    for mid in recent:
        await _safe_delete_message(ctx.bot, chat_id, mid)
    ctx.user_data["recent_bot_msg_ids"] = []


async def _finish_transient_status(
    status_message,
    fallback_message,
    ctx,
    text,
    *,
    reply_markup=None,
):
    if status_message and await _safe_edit_message_text(
        status_message,
        text,
        parse_mode="HTML",
        reply_markup=reply_markup,
    ):
        if ctx:
            await _track_bot_message(ctx, status_message.message_id)
        return True
    if status_message:
        await _safe_delete_message(
            ctx.bot if ctx else status_message.get_bot(),
            status_message.chat_id,
            status_message.message_id,
        )
    sent = await fallback_message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=reply_markup,
    )
    if ctx:
        await _track_bot_message(ctx, sent.message_id)
    return False


def _match_action_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("💬 Open matches", callback_data="cmd:matches")
    ]])


def _discovery_help_keyboard(*, include_share=False):
    rows = [[InlineKeyboardButton(
        "🎯 Adjust filters",
        callback_data="cmd:filters",
    )]]
    if include_share:
        rows.append([InlineKeyboardButton(
            "🔗 Invite friends",
            callback_data="cmd:share",
        )])
    else:
        rows.append([InlineKeyboardButton(
            "👑 Premium",
            callback_data="cmd:premium",
        )])
    return InlineKeyboardMarkup(rows)


async def _track_bot_message(ctx, message_id: int):
    recent = ctx.user_data.get("recent_bot_msg_ids", [])
    recent.append(message_id)
    if len(recent) > 20:
        recent = recent[-20:]
    ctx.user_data["recent_bot_msg_ids"] = recent


async def _reply(ctx, chat_id, text, **kwargs):
    """Send a message with the persistent reply keyboard attached.

    PTB has no set_default_reply_keyboard, so every response must
    carry the keyboard explicitly. This helper makes that uniform.
    """
    kwargs.setdefault("parse_mode", "HTML")
    kwargs.setdefault("reply_markup", _main_keyboard())
    sent = await ctx.bot.send_message(chat_id=chat_id, text=text, **kwargs)
    await _track_bot_message(ctx, sent.message_id)
    return sent


def _main_keyboard():
    """Persistent reply keyboard — stays visible below the text input."""
    return ReplyKeyboardMarkup(
        [
            ["🔍 Browse", "💕 Matches", "👤 Profile", "📊 Stats"],
            ["👑 Premium", "📖 Commands", "🌐 Language", "🚀 Boost"],
            ["🎯 Filters", "✏️ Edit", "🚫 Block", "🗑 Delete"],
        ],
        resize_keyboard=True,
        one_time_keyboard=False,
        input_field_placeholder="Type a command or tap a button 👇",
    )


def _reengagement_toggle_keyboard(language, enabled):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            s(
                language,
                "engagement_stop_button"
                if enabled
                else "engagement_enable_button",
            ),
            callback_data="engagement:off" if enabled else "engagement:on",
        )
    ]])


def _browse_keyboard(
    target_id: int,
    super_left: int,
    profile_url: str = None,
    can_rewind: bool = False,
):
    if super_left >= 999999:
        sl_text = "⭐ Super Like (∞)"
    elif super_left > 0:
        sl_text = f"⭐ Super Like ({super_left})"
    else:
        sl_text = "💌 Super Like + Note — 20 Stars"
    rows = [
        [
            InlineKeyboardButton("❤️ Like", callback_data=f"like:{target_id}"),
            InlineKeyboardButton(
                "💬 Message", callback_data=f"message:{target_id}"
            ),
        ],
        [InlineKeyboardButton("👎 Skip", callback_data=f"skip:{target_id}")],
    ]
    if super_left > 0:
        rows.append([InlineKeyboardButton(sl_text, callback_data=f"superlike:{target_id}")])
    else:
        rows.append([InlineKeyboardButton(sl_text, callback_data=f"icebreaker:{target_id}")])
    if can_rewind:
        rows.append([InlineKeyboardButton(
            "↩️ Undo Last Skip — 10 Stars", callback_data="rewind"
        )])
    if profile_url:
        rows.append([InlineKeyboardButton("👤 Full Profile", url=profile_url)])
    rows.append([InlineKeyboardButton("⚠️ Report", callback_data=f"report:{target_id}")])
    return InlineKeyboardMarkup(rows)


# ── /start ────────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_user = update.effective_user
    tg_id = str(tg_user.id)
    lang = (tg_user.language_code or "en")[:2]
    await _send_chat_action(ctx.bot, update.effective_chat.id, "typing")

    if ctx.args:
        ref_code = ctx.args[0]
        if ref_code.startswith("ref_"):
            ctx.user_data["pending_ref"] = ref_code[4:]
        # web → editprofile deep link: jump straight into profile editing —
        # ONLY for an existing, terms-accepted user. Without this gate the
        # web "Edit profile" button would bypass the Terms flow entirely.
        elif ref_code == "editprofile":
            _u = _get_user(tg_id)
            if (
                _u
                and getattr(_u, "terms_accepted", 0)
                and int(getattr(_u, "terms_version", 0) or 0) >= TERMS_VERSION
            ):
                await _cleanup_chat(ctx, update.effective_chat.id)
                m = await update.message.reply_text(
                    "✏️ <b>Edit Profile</b>\n\nWhat would you like to change?\n\n"
                    "Send your new <b>name</b> (or type /cancel to abort):",
                    parse_mode="HTML",
                )
                _save_setup_data(tg_id, msg_id=m.message_id, data={"_edit_mode": True})
                await _track_bot_message(ctx, m.message_id)
                return SETUP_NAME
            # No account / terms not accepted → fall through to the normal
            # /start flow (terms gate + signup) instead of leaking into edit.

    user = _get_user(tg_id)
    if user:
        lang = user.language or lang
    else:
        await _cleanup_chat(ctx, update.effective_chat.id)
        sent = await update.message.reply_text(
            s(lang, "choose_language"),
            reply_markup=_language_keyboard("onboardlang:"),
        )
        ctx.user_data["last_keyboard_msg_id"] = sent.message_id
        await _track_bot_message(ctx, sent.message_id)
        return ConversationHandler.END

    # Terms not accepted
    if (
        not user
        or not getattr(user, "terms_accepted", 0)
        or int(getattr(user, "terms_version", 0) or 0) < TERMS_VERSION
    ):
        text = s(
            lang,
            "onboarding_terms",
            app_name=APP_NAME,
            terms_url=f"{APP_URL}/terms",
            privacy_url=f"{APP_URL}/privacy",
        )
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    s(lang, "terms_accept_button"),
                    callback_data="terms:accept",
                ),
            ],
            _reengagement_toggle_keyboard(
                lang,
                bool(getattr(user, "reengagement_opt_in", 0)),
            ).inline_keyboard[0],
        ])
        text += "\n\n" + s(lang, "engagement_opt_in_hint")
        await _cleanup_chat(ctx, update.effective_chat.id)
        sent = await update.message.reply_text(text, parse_mode="HTML",
                                        reply_markup=keyboard,
                                        disable_web_page_preview=True)
        ctx.user_data["last_keyboard_msg_id"] = sent.message_id
        await _track_bot_message(ctx, sent.message_id)
        return ConversationHandler.END

    # Profile incomplete — start setup
    if (
        not user
        or not (user.photo or getattr(user, "profile_video", ""))
        or not user.age
        or not user.gender
        or not parse_preferences(getattr(user, "interested_in", ""))
    ):
        m = await update.message.reply_text(
            s(lang, "setup_name_prompt"),
            parse_mode="HTML",
            reply_markup=_reengagement_toggle_keyboard(
                lang,
                bool(getattr(user, "reengagement_opt_in", 0)),
            ),
        )
        _save_setup_data(tg_id, msg_id=m.message_id)
        await _track_bot_message(ctx, m.message_id)
        return SETUP_NAME

    # Fully set up
    await _cleanup_chat(ctx, update.effective_chat.id)
    if user.is_approved:
        text = f"👋 Welcome back, <b>{esc(user.name)}</b>!\n\nWhat would you like to do?"
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔍 Browse", callback_data="next")],
            [InlineKeyboardButton("👤 My Profile", callback_data="cmd:profile")],
            [InlineKeyboardButton("💕 Matches", callback_data="cmd:matches")],
            *_reengagement_toggle_keyboard(
                lang,
                bool(getattr(user, "reengagement_opt_in", 0)),
            ).inline_keyboard,
        ])
    else:
        text = s(lang, "welcome")
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔍 Browse Profiles", callback_data="next"),
                InlineKeyboardButton("💕 Matches", callback_data="cmd:matches"),
            ],
            [
                InlineKeyboardButton("👤 My Profile", callback_data="cmd:profile"),
                InlineKeyboardButton("📊 Stats", callback_data="cmd:stats"),
            ],
            [
                InlineKeyboardButton("👑 Premium", callback_data="cmd:premium"),
                InlineKeyboardButton("📖 Commands", callback_data="cmd:help"),
            ],
            *_reengagement_toggle_keyboard(
                lang,
                bool(getattr(user, "reengagement_opt_in", 0)),
            ).inline_keyboard,
        ])
    sent = await update.message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)
    return ConversationHandler.END


async def cb_terms_accept(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    tg_user = update.effective_user
    tg_id = str(tg_user.id)
    lang = (tg_user.language_code or "en")[:2]

    from database import get_conn, row_to_user, USER_COLS
    db = get_conn()
    cols = ", ".join(USER_COLS)
    row = db.execute(f"SELECT {cols} FROM users WHERE telegram_id=?", (tg_id,)).fetchone()
    if not row:
        db.execute(
            "INSERT INTO users (name, telegram_id, language, terms_accepted, terms_version) "
            "VALUES (?,?,?,?,?)",
            (tg_user.first_name or "User", tg_id, lang, 1, TERMS_VERSION),
        )
    else:
        from database import row_to_user
        lang = row_to_user(row).language or lang
        db.execute(
            "UPDATE users SET terms_accepted=1, terms_version=? WHERE telegram_id=?",
            (TERMS_VERSION, tg_id),
        )
    db.commit()
    db.close()

    # Edit same message — set last_bot_msg so setup chain continues on this message
    await query.edit_message_text(
        s(lang, "terms_accepted_setup_name", app_name=APP_NAME),
        parse_mode="HTML"
    )
    _save_setup_data(tg_id, msg_id=query.message.message_id)
    return SETUP_NAME


async def cb_onboarding_language(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    lang = query.data.split(":", 1)[1]
    if lang not in {code for _, code in LANGUAGE_OPTIONS}:
        await query.answer("Please choose a language from the list.", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    tg_user = update.effective_user
    tg_id = str(tg_user.id)
    from database import get_conn
    db = get_conn()
    db.execute(
        "INSERT OR IGNORE INTO users (name, telegram_id, language) VALUES (?,?,?)",
        (tg_user.first_name or "User", tg_id, lang),
    )
    db.execute("UPDATE users SET language=? WHERE telegram_id=?", (lang, tg_id))
    db.commit()
    db.close()

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                s(lang, "terms_accept_button"),
                callback_data="terms:accept",
            ),
        ],
        _reengagement_toggle_keyboard(
            lang,
            False,
        ).inline_keyboard[0],
    ])
    await query.edit_message_text(
        s(
            lang,
            "onboarding_terms",
            app_name=APP_NAME,
            terms_url=f"{APP_URL}/terms",
            privacy_url=f"{APP_URL}/privacy",
        ) + "\n\n" + s(lang, "engagement_opt_in_hint"),
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    return ConversationHandler.END


async def cb_setup_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    tg_id = str(update.effective_user.id)
    await query.edit_message_text(
        f"Let’s set up your profile on <b>{APP_NAME}</b>! 💜\n\nWhat should we call you?",
        parse_mode="HTML"
    )
    _save_setup_data(tg_id, msg_id=query.message.message_id)
    return SETUP_NAME


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    sent = await update.message.reply_text("Setup cancelled. Use /start to begin again.")
    await _track_bot_message(ctx, sent.message_id)
    return ConversationHandler.END


async def cmd_about(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _cleanup_chat(ctx, update.effective_chat.id)
    await _reply(ctx, update.effective_chat.id,
        f"💜 <b>About {APP_NAME}</b>\n\n"
        f"{APP_NAME} is an adults-only dating community built around mutual interest, respectful conversations, and safer connections.\n\n"
        "Features:\n"
        "• Reviewed profiles\n"
        "• Matching preferences that you choose\n"
        "• Block and report controls\n"
        "• Private conversations after a match\n"
        "• Optional Premium features\n\n"
        "Use /help to explore the app."
    )


# ── Setup Conversation ────────────────────────────────────────────────────────

async def _get_setup_data(tg_id: str) -> dict:
    try:
        from database import get_conn
        import json as _j
        db = get_conn()
        row = db.execute(
            "SELECT setup_msg_id, setup_data FROM users WHERE telegram_id=?", (tg_id,)
        ).fetchone()
        db.close()
        if row:
            return {"msg_id": row[0] or 0, "data": _j.loads(row[1] or "{}")}
    except Exception:
        pass
    return {"msg_id": 0, "data": {}}


def _save_setup_data(tg_id: str, msg_id=None, data=None):
    try:
        from database import get_conn
        import json as _j
        db = get_conn()
        if msg_id is not None and data is not None:
            db.execute(
                "UPDATE users SET setup_msg_id=?, setup_data=? WHERE telegram_id=?",
                (msg_id, _j.dumps(data), tg_id)
            )
        elif msg_id is not None:
            db.execute("UPDATE users SET setup_msg_id=? WHERE telegram_id=?", (msg_id, tg_id))
        elif data is not None:
            db.execute(
                "UPDATE users SET setup_data=? WHERE telegram_id=?",
                (_j.dumps(data), tg_id)
            )
        db.commit()
        db.close()
    except Exception as e:
        print(f"[SETUP] save failed: {type(e).__name__}")


async def _edit_setup_msg(ctx, chat_id, tg_id, text, parse_mode=None, reply_markup=None):
    s = await _get_setup_data(tg_id)
    msg_id = s["msg_id"]
    if msg_id:
        try:
            await ctx.bot.edit_message_text(
                chat_id=chat_id, message_id=msg_id,
                text=text, parse_mode=parse_mode, reply_markup=reply_markup
            )
            return
        except Exception:
            pass
    m = await ctx.bot.send_message(
        chat_id=chat_id, text=text,
        parse_mode=parse_mode, reply_markup=reply_markup
    )
    _save_setup_data(tg_id, msg_id=m.message_id)
    await _track_bot_message(ctx, m.message_id)


# Reply-keyboard labels a user may tap mid-setup — these must never be
# accepted as profile field values.
_UI_BUTTONS = {
    "🔍 Browse", "💕 Matches", "👤 Profile", "📊 Stats", "👑 Premium",
    "📖 Commands", "🌐 Language", "🚀 Boost", "🎯 Filters", "✏️ Edit",
    "🚫 Block", "🗑 Delete",
}


async def setup_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    chat_id = update.effective_chat.id
    name = update.message.text.strip()[:50]
    try:
        await update.message.delete()
    except Exception:
        pass
    if len(name) < 2:
        await _edit_setup_msg(ctx, chat_id, tg_id, "Name too short. Please enter your real name:")
        return SETUP_NAME
    if name in _UI_BUTTONS:
        await _edit_setup_msg(ctx, chat_id, tg_id, "That's a keyboard button 🙂 Please <b>type</b> your name:", parse_mode="HTML")
        return SETUP_NAME
    s = await _get_setup_data(tg_id)
    d = s["data"]
    d["name"] = name
    _save_setup_data(tg_id, data=d)
    await _edit_setup_msg(ctx, chat_id, tg_id, f"Nice, <b>{esc(name)}</b>! How old are you?", parse_mode="HTML")
    return SETUP_AGE


async def setup_age(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    chat_id = update.effective_chat.id
    try:
        await update.message.delete()
    except Exception:
        pass
    try:
        age = int(update.message.text.strip())
    except ValueError:
        await _edit_setup_msg(ctx, chat_id, tg_id, "Please enter a valid age (number):")
        return SETUP_AGE
    if age < 18 or age > 80:
        await _edit_setup_msg(ctx, chat_id, tg_id, "Age must be between 18 and 80:")
        return SETUP_AGE
    s = await _get_setup_data(tg_id)
    d = s["data"]
    d["age"] = age
    _save_setup_data(tg_id, data=d)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Man", callback_data="sg:man"),
         InlineKeyboardButton("Woman", callback_data="sg:woman")],
        [InlineKeyboardButton("Non-binary", callback_data="sg:nonbinary"),
         InlineKeyboardButton("Another identity", callback_data="sg:self_describe")],
    ])
    await _edit_setup_msg(ctx, chat_id, tg_id, "What is your gender?", reply_markup=keyboard)
    return SETUP_GENDER


async def setup_gender(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    tg_id = str(update.effective_user.id)
    gender = query.data.split(":")[1]
    if gender not in GENDER_CODES:
        await query.edit_message_text("Please choose one of the listed options.")
        return SETUP_GENDER
    s = await _get_setup_data(tg_id)
    d = s["data"]
    d["gender"] = gender
    if gender == "self_describe":
        _save_setup_data(tg_id, data=d)
        await query.edit_message_text("How would you describe your gender? (2–50 characters)")
        return SETUP_GENDER_CUSTOM
    d["gender_self_description"] = ""
    d["interested_in"] = []
    _save_setup_data(tg_id, data=d)
    await query.edit_message_text(
        "Who would you like to meet? Choose any that fit, then tap Done.",
        reply_markup=_preferences_keyboard(),
    )
    return SETUP_PREFERENCES


async def setup_gender_custom(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    chat_id = update.effective_chat.id
    try:
        await update.message.delete()
    except Exception:
        pass
    value = update.message.text.strip()
    if not 2 <= len(value) <= 50:
        await _edit_setup_msg(ctx, chat_id, tg_id, "Please use 2–50 characters to describe your gender.")
        return SETUP_GENDER_CUSTOM
    setup = await _get_setup_data(tg_id)
    data = setup["data"]
    data["gender_self_description"] = value
    data["interested_in"] = []
    _save_setup_data(tg_id, data=data)
    await _edit_setup_msg(
        ctx, chat_id, tg_id,
        "Who would you like to meet? Choose any that fit, then tap Done.",
        reply_markup=_preferences_keyboard(),
    )
    return SETUP_PREFERENCES


def _preferences_keyboard(selected=None):
    selected = set(selected or [])
    options = [
        ("man", "Men"),
        ("woman", "Women"),
        ("nonbinary", "Non-binary people"),
        ("self_describe", "People with another gender"),
    ]
    rows = []
    for code, label in options:
        prefix = "✅ " if code in selected or "everyone" in selected else ""
        rows.append([InlineKeyboardButton(prefix + label, callback_data=f"pref:{code}")])
    everyone = "✅ " if "everyone" in selected else ""
    rows.append([InlineKeyboardButton(f"{everyone}✨ Everyone", callback_data="pref:everyone")])
    rows.append([InlineKeyboardButton("Done", callback_data="pref:done")])
    return InlineKeyboardMarkup(rows)


async def setup_preferences(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    tg_id = str(update.effective_user.id)
    choice = query.data.split(":", 1)[1]
    setup = await _get_setup_data(tg_id)
    data = setup["data"]
    selected = set(data.get("interested_in", []))

    if choice == "done":
        if not selected:
            await query.answer("Choose at least one option.", show_alert=True)
            return SETUP_PREFERENCES
        await query.answer()
        await query.edit_message_text("Which city are you in?")
        return SETUP_CITY

    if choice != "everyone" and choice not in GENDER_CODES:
        await query.answer("Please choose a listed option.", show_alert=True)
        return SETUP_PREFERENCES

    await query.answer()
    if choice == "everyone":
        selected = set() if selected == {"everyone"} else {"everyone"}
    elif choice in GENDER_CODES:
        selected.discard("everyone")
        if choice in selected:
            selected.remove(choice)
        else:
            selected.add(choice)
    data["interested_in"] = sorted(selected)
    _save_setup_data(tg_id, data=data)
    await query.edit_message_text(
        "Who would you like to meet? Choose any that fit, then tap Done.",
        reply_markup=_preferences_keyboard(selected),
    )
    return SETUP_PREFERENCES


async def setup_city(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    chat_id = update.effective_chat.id
    try:
        await update.message.delete()
    except Exception:
        pass
    city = update.message.text.strip()[:100]
    if len(city) < 2:
        await _edit_setup_msg(ctx, chat_id, tg_id, "Please enter a valid city name:", parse_mode="HTML")
        return SETUP_CITY
    s = await _get_setup_data(tg_id)
    d = s["data"]
    d["city"] = city
    _save_setup_data(tg_id, data=d)
    await _edit_setup_msg(
        ctx, chat_id, tg_id,
        "Write a short <b>intro</b> (10–300 characters).\n\n"
        "<i>Share a few things you enjoy or what a great connection feels like to you.</i>",
        parse_mode="HTML"
    )
    return SETUP_BIO


async def setup_bio(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    chat_id = update.effective_chat.id
    try:
        await update.message.delete()
    except Exception:
        pass
    bio = update.message.text.strip()[:300]
    if len(bio) < 10:
        await _edit_setup_msg(ctx, chat_id, tg_id, "Bio too short (min 10 chars). Try again:", parse_mode="HTML")
        return SETUP_BIO
    s = await _get_setup_data(tg_id)
    d = s["data"]
    d["bio"] = bio
    _save_setup_data(tg_id, data=d)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Long-term relationship", callback_data="di:long_term")],
        [InlineKeyboardButton("Something casual", callback_data="di:short_term")],
        [InlineKeyboardButton("New friends", callback_data="di:new_friends")],
        [InlineKeyboardButton("Still figuring it out", callback_data="di:figuring_it_out")],
    ])
    await _edit_setup_msg(
        ctx, chat_id, tg_id,
        "What kind of connection are you looking for?",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    return SETUP_DATING_INTENT


async def setup_dating_intent(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    intent = query.data.split(":", 1)[1]
    allowed = {
        "long_term", "short_term", "new_friends", "figuring_it_out",
    }
    if intent not in allowed:
        await query.edit_message_text("Please choose one of the listed options.")
        return SETUP_DATING_INTENT
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    lang = (getattr(user, "language", "") if user else "") or _lang(update)
    setup_data = await _get_setup_data(tg_id)
    d = setup_data["data"]
    d["dating_intent"] = intent
    _save_setup_data(tg_id, data=d)
    try:
        from feature_store import get_feature_store
        from vibe_matching import ONBOARDING_QUESTIONS, question_records
        get_feature_store().seed_profile_vibe_questions(question_records())
    except Exception as exc:
        _ERROR_LOGGER.error(
            "onboarding vibe catalog unavailable error_type=%s",
            type(exc).__name__,
        )
        await _edit_setup_msg(
            ctx,
            update.effective_chat.id,
            tg_id,
            s(lang, "vibe_unavailable"),
        )
        return SETUP_PHOTO

    await _show_onboarding_vibe_question(
        ctx, update.effective_chat.id, tg_id, lang, ONBOARDING_QUESTIONS[0]
    )
    return SETUP_VIBE


async def _show_onboarding_vibe_question(ctx, chat_id, tg_id, lang, question):
    from vibe_matching import answer_options, question_prompt_key

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            option["button"],
            callback_data=f"vibeonboard:{question['question_id']}:{option['key']}",
        )
        for option in answer_options(question["question_id"])
    ]])
    await _edit_setup_msg(
        ctx,
        chat_id,
        tg_id,
        s(lang, question_prompt_key(question["question_id"])),
        reply_markup=keyboard,
    )


async def setup_vibe_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    parts = query.data.split(":")
    if len(parts) != 3:
        await query.answer("That answer is no longer available.", show_alert=True)
        return SETUP_VIBE
    _, question_id, answer_key = parts
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    lang = (getattr(user, "language", "") if user else "") or _lang(update)
    from vibe_matching import (
        ONBOARDING_QUESTIONS,
        answer_tags,
        get_question,
    )
    question = get_question(question_id)
    if not user or not question:
        await query.answer("Please restart profile setup.", show_alert=True)
        return ConversationHandler.END
    try:
        tags = answer_tags(question_id, answer_key)
    except ValueError:
        await query.answer("That answer is no longer available.", show_alert=True)
        return SETUP_VIBE
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        store.save_profile_vibe_answer(
            user.id,
            question_id,
            question["version"],
            answer_key,
            tags,
            event_id=f"tg:{query.id}",
        )
    except Exception as exc:
        _ERROR_LOGGER.error(
            "onboarding vibe answer unavailable error_type=%s",
            type(exc).__name__,
        )
        await query.answer(s(lang, "vibe_unavailable"), show_alert=True)
        await _edit_setup_msg(
            ctx,
            update.effective_chat.id,
            tg_id,
            s(lang, "vibe_unavailable"),
        )
        return SETUP_PHOTO

    await query.answer()
    question_index = next(
        index for index, item in enumerate(ONBOARDING_QUESTIONS)
        if item["question_id"] == question_id
    )
    next_index = question_index + 1
    if next_index >= len(ONBOARDING_QUESTIONS):
        await _edit_setup_msg(
            ctx,
            update.effective_chat.id,
            tg_id,
            s(lang, "vibe_all_done"),
        )
        return SETUP_PHOTO
    await _show_onboarding_vibe_question(
        ctx,
        update.effective_chat.id,
        tg_id,
        lang,
        ONBOARDING_QUESTIONS[next_index],
    )
    return SETUP_VIBE


async def setup_photo_remind(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """User typed text at the profile-media step."""
    try:
        await update.message.delete()
    except Exception:
        pass
    tg_id = str(update.effective_user.id)
    await _edit_setup_msg(
        ctx, update.effective_chat.id, tg_id,
        "📷 That was text — please send a photo or a video up to 10 seconds:",
        parse_mode="HTML",
    )
    return SETUP_PHOTO


def valid_profile_video_duration(duration):
    return (
        isinstance(duration, int)
        and not isinstance(duration, bool)
        and 1 <= duration <= 10
    )


async def setup_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    chat_id = update.effective_chat.id
    try:
        await update.message.delete()
    except Exception:
        pass
    s = await _get_setup_data(tg_id)
    d = s["data"]
    if update.message.video:
        video = update.message.video
        if not valid_profile_video_duration(video.duration):
            sent = await update.message.reply_text(
                "Please send a video that is 10 seconds or shorter."
            )
            await _track_bot_message(ctx, sent.message_id)
            return SETUP_PHOTO
        media_type = "video"
        file_id = video.file_id
        duration = video.duration
        try:
            from storage import store_media_from_file_id
            admin_file_id = await store_media_from_file_id(file_id, "video")
        except Exception as exc:
            _ERROR_LOGGER.warning(
                "profile video storage unavailable error_type=%s",
                type(exc).__name__,
            )
            sent = await update.message.reply_text(
                "I couldn't securely store that video for profile review. "
                "Please try sending it again."
            )
            await _track_bot_message(ctx, sent.message_id)
            return SETUP_PHOTO
        d["profile_video"] = file_id
        d["profile_video_admin"] = admin_file_id
        d["profile_video_duration"] = duration
        d["photo"] = ""
        d["photo_admin"] = ""
        d["photos"] = "[]"
    elif update.message.photo:
        media_type = "photo"
        photo = update.message.photo[-1]
        file_id = photo.file_id
        duration = 0
        try:
            from storage import store_photo_from_file_id
            admin_file_id = await store_photo_from_file_id(ctx.bot, file_id)
        except Exception as exc:
            _ERROR_LOGGER.warning(
                "profile photo storage unavailable error_type=%s",
                type(exc).__name__,
            )
            sent = await update.message.reply_text(
                "I couldn't securely store that photo for profile review. "
                "Please try sending it again."
            )
            await _track_bot_message(ctx, sent.message_id)
            return SETUP_PHOTO
        d["profile_video"] = ""
        d["profile_video_admin"] = ""
        d["profile_video_duration"] = 0
        d["photo"] = file_id
        d["photo_admin"] = admin_file_id
        d["photos"] = json.dumps([file_id])
    else:
        return SETUP_PHOTO

    d["profile_media_type"] = media_type
    d["profile_media_id"] = file_id
    d["profile_media_admin_id"] = admin_file_id
    _save_setup_data(tg_id, data=d)
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("Skip voice note", callback_data="setupvoice:skip")
    ]])
    sent = await ctx.bot.send_message(
        chat_id,
        "🎙️ Optional: send a short voice note for verification. "
        "You can skip this and use Vibely normally.",
        reply_markup=keyboard,
    )
    await _track_bot_message(ctx, sent.message_id)
    return SETUP_VOICE


async def setup_voice_remind(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Voice is optional. Send a Telegram voice note or tap “Skip voice note”."
    )
    return SETUP_VOICE


async def setup_voice_note(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    voice = update.message.voice
    try:
        await update.message.delete()
    except Exception:
        pass
    setup = await _get_setup_data(tg_id)
    data = setup["data"]
    data["voice_note"] = voice.file_id
    try:
        from storage import store_media_from_file_id
        stored_id = await store_media_from_file_id(voice.file_id, "voice")
    except Exception as exc:
        _ERROR_LOGGER.warning(
            "optional voice storage unavailable error_type=%s",
            type(exc).__name__,
        )
        data["voice_note"] = ""
        data["voice_note_admin"] = ""
        await update.message.reply_text(
            "The optional voice note couldn't be saved; continuing without it."
        )
        _save_setup_data(tg_id, data=data)
        return await _finish_profile_setup(update, ctx)
    data["voice_note_admin"] = stored_id
    _save_setup_data(tg_id, data=data)
    return await _finish_profile_setup(update, ctx)


async def setup_voice_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    tg_id = str(update.effective_user.id)
    setup = await _get_setup_data(tg_id)
    setup["data"]["voice_note"] = ""
    setup["data"]["voice_note_admin"] = ""
    _save_setup_data(tg_id, data=setup["data"])
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as exc:
        _ERROR_LOGGER.debug(
            "optional voice prompt cleanup unavailable error_type=%s",
            type(exc).__name__,
        )
    return await _finish_profile_setup(update, ctx)


async def _finish_profile_setup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    chat_id = update.effective_chat.id
    s = await _get_setup_data(tg_id)
    d = s["data"]
    name = d.get("name", update.effective_user.first_name or "User")
    age = d.get("age")
    gender = d.get("gender")
    gender_self_description = d.get("gender_self_description", "")
    interested_in = d.get("interested_in", [])
    city = d.get("city", "")
    bio = d.get("bio", "")
    dating_intent = d.get("dating_intent", "long_term")
    media_type = d.get("profile_media_type", "photo")
    file_id = d.get("profile_media_id", "")
    admin_file_id = d.get("profile_media_admin_id", "")
    photo_id = file_id if media_type == "photo" else ""
    photo_admin_id = admin_file_id if media_type == "photo" else ""
    video_id = file_id if media_type == "video" else ""
    video_admin_id = admin_file_id if media_type == "video" else ""
    raw_video_duration = d.get("profile_video_duration", 0)
    video_duration = (
        raw_video_duration
        if valid_profile_video_duration(raw_video_duration)
        else 0
    )
    voice_id = d.get("voice_note", "") or ""
    voice_admin_id = d.get("voice_note_admin", "") or ""

    if (
        not age
        or gender not in GENDER_CODES
        or not parse_preferences(interested_in)
        or media_type not in {"photo", "video"}
        or (
            media_type == "video"
            and not valid_profile_video_duration(video_duration)
        )
        or not file_id
        or (media_type == "video" and not valid_profile_video_duration(video_duration))
    ):
        sent = await ctx.bot.send_message(chat_id, "Something went wrong. Please use /start to begin again.")
        await _track_bot_message(ctx, sent.message_id)
        return ConversationHandler.END

    lat, lng = None, None
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": city, "format": "json", "limit": 1},
                headers={"User-Agent": f"{APP_NAME}/1.0"},
            )
            if resp.status_code == 200:
                dd = resp.json()
                if dd:
                    coordinates = (float(dd[0]["lat"]), float(dd[0]["lon"]))
                    if has_location_coordinates(*coordinates):
                        lat, lng = coordinates
    except Exception:
        pass

    from database import get_conn, row_to_user, USER_COLS
    db = get_conn()
    cols = ", ".join(USER_COLS)
    row = db.execute(f"SELECT {cols} FROM users WHERE telegram_id=?", (tg_id,)).fetchone()
    existing = row_to_user(row)
    photos_json = json.dumps([photo_id]) if photo_id else "[]"

    # In edit mode, preserve the user's approval status so editing a profile
    # doesn't force them back into the review queue — EXCEPT rejected users,
    # whose new profile must go back into the review queue, otherwise they
    # stay rejected forever no matter how many times they edit.
    edit_mode = bool(d.get("_edit_mode"))
    resubmit = edit_mode and bool(existing and existing.is_rejected)

    if existing:
        if edit_mode and not resubmit:
            db.execute(
                """UPDATE users SET name=?, age=?, gender=?, gender_self_description=?,
                   interested_in=?, dating_intent=?, bio=?, city=?, lat=?, lng=?,
                   photo=?, photo_admin=?, photos=?, profile_media_type=?,
                   profile_video=?, profile_video_admin=?, profile_video_duration=?,
                   voice_note=?, voice_note_admin=?, terms_accepted=1, terms_version=?
                   WHERE id=?""",
                (name, age, gender, gender_self_description, json.dumps(interested_in),
                 dating_intent, bio, city, lat, lng, photo_id, photo_admin_id,
                 photos_json, media_type, video_id, video_admin_id, video_duration,
                 voice_id, voice_admin_id, TERMS_VERSION, existing.id),
            )
        else:
            db.execute(
                """UPDATE users SET name=?, age=?, gender=?, gender_self_description=?,
                   interested_in=?, dating_intent=?, bio=?, city=?, lat=?, lng=?,
                   photo=?, photo_admin=?, photos=?, profile_media_type=?,
                   profile_video=?, profile_video_admin=?, profile_video_duration=?,
                   voice_note=?, voice_note_admin=?, is_approved=0, is_rejected=0,
                   terms_accepted=1, terms_version=? WHERE id=?""",
                (name, age, gender, gender_self_description, json.dumps(interested_in),
                 dating_intent, bio, city, lat, lng, photo_id, photo_admin_id,
                 photos_json, media_type, video_id, video_admin_id, video_duration,
                 voice_id, voice_admin_id, TERMS_VERSION, existing.id),
            )
        user_id = existing.id
    else:
        db.execute(
            """INSERT INTO users
               (name, age, gender, gender_self_description, interested_in, dating_intent,
                bio, city, lat, lng, photo, photo_admin, photos, profile_media_type,
                profile_video, profile_video_admin, profile_video_duration,
                voice_note, voice_note_admin, telegram_id,
                terms_accepted, terms_version)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (name, age, gender, gender_self_description, json.dumps(interested_in),
             dating_intent, bio, city, lat, lng, photo_id, photo_admin_id,
             photos_json, media_type, video_id, video_admin_id, video_duration,
             voice_id, voice_admin_id, tg_id, 1, TERMS_VERSION),
        )
        row = db.execute("SELECT id FROM users WHERE telegram_id=?", (tg_id,)).fetchone()
        user_id = row[0]

    db.commit()
    _invalidate_profile_cache(user_id)
    from database import cache_remote_profiles
    saved_row = db.execute(
        f"SELECT {cols} FROM users WHERE id=?", (user_id,)
    ).fetchone()
    if saved_row:
        cache_remote_profiles(db, [row_to_user(saved_row)])
    db.close()

    ref_id = d.get("pending_ref") or ctx.user_data.get("pending_ref")
    if ref_id:
        await _handle_referral(tg_id, ref_id, bot=ctx.bot)

    try:
        from admin_bot import send_for_review
        if not edit_mode or resubmit:
            # Review cards are sent by the ADMIN bot — prefer its own file_id.
            await send_for_review(
                user_id,
                name,
                age,
                gender,
                city,
                photo_admin_id or photo_id,
                media_type=media_type,
                media_admin_id=video_admin_id,
                voice_admin_id=voice_admin_id,
            )
    except Exception as e:
        print(f"[SETUP] admin notify failed: {type(e).__name__}")

    if resubmit:
        sent = await ctx.bot.send_message(
            chat_id,
            "✅ <b>Profile updated &amp; resubmitted!</b>\n\n"
            "Your new profile is in the review queue — you'll be notified once approved!",
            parse_mode="HTML",
            reply_markup=_main_keyboard(),
        )
    elif edit_mode:
        sent = await ctx.bot.send_message(
            chat_id,
            f"✅ <b>Profile updated!</b>\n\nYour changes are live. Approval status preserved.",
            parse_mode="HTML",
            reply_markup=_main_keyboard(),
        )
    else:
        sent = await ctx.bot.send_message(
            chat_id,
            "<b>Profile submitted!</b>\n\n"
            "Our team will review your profile. We’ll let you know when it’s ready to meet people.\n\n"
            "Use /help to see all commands.",
            parse_mode="HTML",
            reply_markup=_main_keyboard(),
        )
    await _track_bot_message(ctx, sent.message_id)
    return ConversationHandler.END


# ── Browse / Swipe ────────────────────────────────────────────────────────────

async def cmd_browse(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await _send_chat_action(ctx.bot, chat_id, "typing")
    tg_id = str(update.effective_user.id)
    await _safe_delete_update_message(ctx, chat_id, update.message)
    user = _get_user(tg_id)
    lang = (user.language if user else _lang(update)) or "en"

    if not user or not (
        user.photo or getattr(user, "profile_video", "")
    ):
        await _cleanup_chat(ctx, update.effective_chat.id)
        sent = await update.message.reply_text("Complete your profile first with /start")
        await _track_bot_message(ctx, sent.message_id)
        return
    if not user.is_approved:
        await _cleanup_chat(ctx, update.effective_chat.id)
        sent = await update.message.reply_text("⏳ Your profile is pending approval. We'll notify you soon!")
        await _track_bot_message(ctx, sent.message_id)
        return

    status = await update.message.reply_text("🔍 Searching for your next vibe...")
    keep_status = False
    try:
        keep_status = await _send_next_profile(
            update.message,
            user,
            ctx,
            transient_status=status,
        )
    finally:
        if not keep_status:
            await _safe_delete_message(
                ctx.bot,
                chat_id,
                status.message_id,
            )


def _feature_store():
    from feature_store import get_feature_store
    return get_feature_store()


def _trust_breakdown(user_id):
    try:
        store = _feature_store()
        if not store.initialized:
            return None
        return store.get_trust_breakdown(user_id)
    except Exception as exc:
        _ERROR_LOGGER.error(
            "trust profile unavailable error_type=%s",
            type(exc).__name__,
        )
        return None


def _invalidate_profile_cache(user_id):
    try:
        store = _feature_store()
        if store.initialized:
            store.invalidate_user_profile(user_id)
    except Exception as exc:
        _ERROR_LOGGER.error(
            "profile feature cache invalidation unavailable error_type=%s",
            type(exc).__name__,
        )


def _invalidate_filter_cache(user_id):
    try:
        store = _feature_store()
        if store.initialized:
            store.invalidate_candidate_cache(user_id=user_id)
    except Exception as exc:
        _ERROR_LOGGER.error(
            "filter candidate cache invalidation unavailable error_type=%s",
            type(exc).__name__,
        )


def _invalidate_interaction_cache(actor_id, target_id):
    try:
        store = _feature_store()
        if store.initialized:
            store.invalidate_interaction(actor_id, target_id)
    except Exception as exc:
        _ERROR_LOGGER.error(
            "interaction candidate cache invalidation unavailable error_type=%s",
            type(exc).__name__,
        )


def _discover_candidate_profiles(db, user, limit=10):
    from database import (
        DatabaseUnavailableError,
        PROFILE_CACHE_STALE_TTL_SECONDS,
        get_cached_profiles,
        get_discovery_relationships,
        row_to_user,
        USER_COLS,
    )
    from vibe_matching import cached_compatibility

    cols = ", ".join(USER_COLS)
    filters_enabled = discovery_filters_enabled(db)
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
    min_age = (getattr(user, "min_age", 0) or 0) if filters_enabled else 0
    max_age = (getattr(user, "max_age", 0) or 0) if filters_enabled else 0
    age_sql = "AND age>=18"
    age_params = ()
    if min_age and max_age:
        age_sql += " AND age>=? AND age<=?"
        age_params = (min_age, max_age)
    elif min_age:
        age_sql += " AND age>=?"
        age_params = (min_age,)
    elif max_age:
        age_sql += " AND age<=?"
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
                f"""SELECT {cols},
                           CASE
                               WHEN boosted_until>datetime('now')
                                 OR id IN (SELECT user_id FROM boost_grants
                                           WHERE expires_at>datetime('now'))
                               THEN 0
                               WHEN id IN (SELECT from_user FROM likes WHERE to_user=?)
                               THEN 1
                               ELSE 2
                           END AS discovery_priority,
                           CASE WHEN last_active>=datetime('now','-72 hours')
                                THEN 0 ELSE 1 END AS activity_bucket
                    FROM users
                    WHERE id NOT IN ({placeholders})
                      {age_sql}
                      AND is_blocked=0 AND is_rejected=0 AND is_approved=1
                    ORDER BY discovery_priority,activity_bucket,RANDOM()""",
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
                "remote discovery unavailable; serving bounded stale profile cache"
            )
    store = _feature_store()
    trust_scores = {}
    if store.initialized:
        try:
            trust_scores = store.get_trust_scores(
                [row_to_user(row[:len(USER_COLS)]).id for row in rows]
            )
        except Exception as exc:
            _ERROR_LOGGER.error(
                "candidate trust ranking unavailable error_type=%s",
                type(exc).__name__,
            )
    ranked = []
    for row in rows:
        candidate = row_to_user(row[:len(USER_COLS)])
        if not is_compatible(
            user.gender,
            getattr(user, "interested_in", ""),
            candidate.gender,
            getattr(candidate, "interested_in", ""),
        ):
            continue
        if filters_enabled and not candidate_accepts_age(
            user.age,
            getattr(candidate, "min_age", 0),
            getattr(candidate, "max_age", 0),
        ):
            continue
        max_distance = (
            (getattr(user, "max_distance", 0) or 0) if filters_enabled else 0
        )
        if (
            max_distance
            and has_location_coordinates(user.lat, user.lng)
            and has_location_coordinates(candidate.lat, candidate.lng)
        ):
            if haversine_distance_km(
                user.lat, user.lng, candidate.lat, candidate.lng
            ) > max_distance:
                continue
        score = (
            cached_compatibility(store, user.id, candidate.id)[0]
            if store.initialized else 0
        )
        rank = discovery_rank(
            row[-2],
            row[-1],
            getattr(candidate, "last_active", ""),
            interest_overlap_count(
                getattr(user, "interests", "[]"),
                getattr(candidate, "interests", "[]"),
            ),
            compatibility_score=score,
            reachability_adjustment=trust_scores.get(
                candidate.id, {}
            ).get("reachability_adjustment", 0),
        )
        ranked.append((rank, candidate))
    ranked.sort(key=lambda item: item[0])
    return [candidate for _, candidate in ranked[:limit]]


def _candidate_cache_record(profile):
    return {
        "id": int(profile.id),
        "name": profile.name or "",
        "age": int(profile.age or 0),
        "gender": profile.gender or "",
        "city": profile.city or "",
        "bio": profile.bio or "",
        "interests": getattr(profile, "interests", "[]") or "[]",
        "last_active": getattr(profile, "last_active", "") or "",
        "is_verified": bool(profile.is_verified),
    }


def _prefetch_candidates(user):
    store = _feature_store()
    if store.initialized:
        try:
            cached = store.get_candidate_cache(
                user.id, DISCOVERY_RULES_VERSION
            )
            if cached:
                return cached
        except Exception as exc:
            _ERROR_LOGGER.error(
                "candidate cache read unavailable error_type=%s",
                type(exc).__name__,
            )
    from database import cache_remote_profiles, get_conn
    db = get_conn()
    try:
        profiles = _discover_candidate_profiles(db, user, limit=10)
        cache_remote_profiles(db, profiles)
        records = [_candidate_cache_record(profile) for profile in profiles]
    except Exception as exc:
        _ERROR_LOGGER.error(
            "candidate prefetch unavailable error_type=%s",
            type(exc).__name__,
        )
        return []
    finally:
        db.close()
    try:
        store.cache_candidates(
            user.id,
            records,
            ttl_seconds=300,
            rules_version=DISCOVERY_RULES_VERSION,
        )
    except Exception as exc:
        _ERROR_LOGGER.error(
            "candidate cache write unavailable error_type=%s",
            type(exc).__name__,
        )
    return records


def _load_candidate_for_delivery(db, user_id, candidate_id):
    from database import row_to_user, USER_COLS, get_profile_by_id

    cols = ", ".join(USER_COLS)
    viewer = row_to_user(db.execute(
        f"SELECT {cols} FROM users WHERE id=?", (int(user_id),)
    ).fetchone())
    if (
        not viewer
        or viewer._data.get("is_approved") != 1
        or viewer._data.get("is_blocked") != 0
        or viewer._data.get("is_rejected") != 0
        or not candidate_accepts_age(viewer.age, 18, 0)
    ):
        return None, None
    candidate = get_profile_by_id(db, candidate_id)
    if (
        not candidate
        or not candidate_accepts_age(candidate.age, 18, 0)
        or candidate._data.get("is_approved") != 1
        or candidate._data.get("is_blocked") != 0
        or candidate._data.get("is_rejected") != 0
    ):
        return viewer, None
    if db.execute(
        """SELECT 1 FROM user_blocks
           WHERE (blocker_id=? AND blocked_id=?)
              OR (blocker_id=? AND blocked_id=?)""",
        (viewer.id, candidate.id, candidate.id, viewer.id),
    ).fetchone():
        return viewer, None
    if db.execute(
        "SELECT 1 FROM likes WHERE from_user=? AND to_user=?",
        (viewer.id, candidate.id),
    ).fetchone():
        return viewer, None
    if db.execute(
        "SELECT 1 FROM skips WHERE user_id=? AND skipped_id=?",
        (viewer.id, candidate.id),
    ).fetchone():
        return viewer, None
    if not is_compatible(
        viewer.gender,
        getattr(viewer, "interested_in", ""),
        candidate.gender,
        getattr(candidate, "interested_in", ""),
    ):
        return viewer, None
    filters_enabled = discovery_filters_enabled(db)
    if filters_enabled and (
        not candidate_accepts_age(
            candidate.age,
            getattr(viewer, "min_age", 0),
            getattr(viewer, "max_age", 0),
        ) or not candidate_accepts_age(
            viewer.age,
            getattr(candidate, "min_age", 0),
            getattr(candidate, "max_age", 0),
        )
    ):
        return viewer, None
    max_distance = (
        (getattr(viewer, "max_distance", 0) or 0) if filters_enabled else 0
    )
    if (
        max_distance
        and has_location_coordinates(viewer.lat, viewer.lng)
        and has_location_coordinates(candidate.lat, candidate.lng)
    ):
        if haversine_distance_km(
            viewer.lat, viewer.lng, candidate.lat, candidate.lng
        ) > max_distance:
            return viewer, None
    return viewer, candidate


async def _send_next_profile(
    message,
    user,
    ctx=None,
    force_profile_id=None,
    transient_status=None,
):
    from database import get_conn, row_to_user, USER_COLS
    from swipe_quota import ensure_daily_quota
    db = get_conn()
    lang = getattr(user, "language", "en") or "en"

    if ctx:
        await _cleanup_chat(ctx, message.chat_id)

    cols = ", ".join(USER_COLS)
    fresh_user = row_to_user(db.execute(
        f"SELECT {cols} FROM users WHERE id=?", (user.id,)
    ).fetchone())
    if (
        not fresh_user
        or not fresh_user.is_approved
        or fresh_user.is_blocked
        or fresh_user.is_rejected
        or not (
            fresh_user.photo or getattr(fresh_user, "profile_video", "")
        )
    ):
        db.close()
        sent = await message.reply_text(s(lang, "not_approved_yet"))
        if ctx:
            ctx.user_data["last_keyboard_msg_id"] = sent.message_id
            await _track_bot_message(ctx, sent.message_id)
        return
    user = fresh_user
    quota = ensure_daily_quota(db, user.id)
    user._data["daily_swipes"] = quota["included_remaining"]
    user.__dict__["daily_swipes"] = quota["included_remaining"]
    user._data["swipe_bonus_remaining"] = quota["bonus_remaining"]
    user.__dict__["swipe_bonus_remaining"] = quota["bonus_remaining"]

    if not force_profile_id and not quota["is_premium"] and quota["remaining"] <= 0:
        db.close()
        return await _finish_transient_status(
            transient_status,
            message,
            ctx,
            s(lang, "swipes_over"),
            reply_markup=_discovery_help_keyboard(),
        )

    last_skip = db.execute(
        "SELECT skipped_id FROM skips WHERE user_id=? ORDER BY rowid DESC LIMIT 1",
        (user.id,),
    ).fetchone()
    can_rewind = bool(last_skip)
    profile = None
    liked_me = False
    if force_profile_id:
        user, profile = _load_candidate_for_delivery(db, user.id, force_profile_id)
    else:
        store = _feature_store()
        for refresh_attempt in range(2):
            records = _prefetch_candidates(user)
            if store.initialized:
                try:
                    while True:
                        record = store.pop_candidate_cache(
                            user.id, DISCOVERY_RULES_VERSION
                        )
                        if record is None:
                            break
                        user_at_delivery, current_profile = _load_candidate_for_delivery(
                            db, user.id, record["id"]
                        )
                        if user_at_delivery:
                            user = user_at_delivery
                        if current_profile:
                            profile = current_profile
                            break
                except Exception as exc:
                    _ERROR_LOGGER.error(
                        "candidate cache consume unavailable error_type=%s",
                        type(exc).__name__,
                    )
                    for record in records:
                        user_at_delivery, current_profile = _load_candidate_for_delivery(
                            db, user.id, record["id"]
                        )
                        if user_at_delivery:
                            user = user_at_delivery
                        if current_profile:
                            profile = current_profile
                            break
            else:
                for record in records:
                    user_at_delivery, current_profile = _load_candidate_for_delivery(
                        db, user.id, record["id"]
                    )
                    if user_at_delivery:
                        user = user_at_delivery
                    if current_profile:
                        profile = current_profile
                        break
            if profile or refresh_attempt:
                break

    if profile:
        liked_me = bool(db.execute(
            "SELECT 1 FROM likes WHERE from_user=? AND to_user=?",
            (profile.id, user.id),
        ).fetchone())
    db.close()

    if not profile:
        return await _finish_transient_status(
            transient_status,
            message,
            ctx,
            s(lang, "no_more_profiles"),
            reply_markup=_discovery_help_keyboard(include_share=True),
        )

    super_left = getattr(user, "super_likes_left", 1)

    try:
        interests = json.loads(profile.interests or "[]")
    except Exception:
        interests = []

    caption = (
        f"<b>{esc(profile.name)}, {profile.age}</b> 📍 {esc((profile.city or '')[:60]) or '-'}\n\n"
        f"{esc((profile.bio or '')[:220])}\n"
    )
    dating_intent = getattr(profile, "dating_intent", "long_term") or "long_term"
    intent_label = {
        "long_term": "Long-term",
        "short_term": "Something casual",
        "new_friends": "New friends",
        "figuring_it_out": "Still figuring it out",
    }.get(dating_intent, "Long-term")
    caption += f"\n✨ Looking for: {intent_label}"
    if interests:
        caption += f"\n🏷 {' · '.join(esc(str(i)[:30]) for i in interests[:3])}"
    if profile.is_verified:
        caption += "\n✅ Verified"
    if liked_me:
        caption += "\n" + s(lang, "already_likes_you")
    trust = _trust_breakdown(profile.id)
    if trust:
        caption += "\n\n" + s(lang, "trust_badge", score=trust["score"])

    # Signed, 1-hour profile web link for the card's "Full Profile" button
    profile_url = None
    if os.getenv("APP_URL", "").strip():
        try:
            from main import make_profile_link
            profile_url = make_profile_link(user.id, profile.id)
        except Exception as e:
            print(f"[BROWSE] profile link failed: {type(e).__name__}")
    keyboard = _browse_keyboard(profile.id, super_left, profile_url, can_rewind)

    from profile_privacy import can_view_profile_photo
    show_photo = can_view_profile_photo(
        user.id, profile.id, getattr(profile, "mystery_until", "")
    )

    try:
        if not show_photo:
            sent = await message.reply_text(
                caption + "\n\n" + s(lang, "mystery_hidden"),
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        else:
            if (
                getattr(profile, "profile_media_type", "photo") == "video"
                and getattr(profile, "profile_video", "")
            ):
                if ctx:
                    await _send_chat_action(
                        ctx.bot, message.chat_id, "upload_video"
                    )
                sent = await message.reply_video(
                    video=profile.profile_video,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
            else:
                if ctx:
                    await _send_chat_action(
                        ctx.bot, message.chat_id, "upload_photo"
                    )
                sent = await message.reply_photo(
                    photo=profile.photo,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
        if ctx:
            ctx.user_data["last_keyboard_msg_id"] = sent.message_id
            await _track_bot_message(ctx, sent.message_id)
    except Exception as exc:
        _ERROR_LOGGER.warning(
            "discovery profile media delivery failed error_type=%s",
            type(exc).__name__,
        )
        sent = await message.reply_text(
            caption + "\n\n" + s(lang, "photo_unavailable"),
            parse_mode="HTML",
            reply_markup=keyboard,
        )
        if ctx:
            ctx.user_data["last_keyboard_msg_id"] = sent.message_id
            await _track_bot_message(ctx, sent.message_id)
    return False


async def cb_message_intro(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    raw_target_id = (query.data or "").split(":", 1)[-1]
    if (
        not raw_target_id.isascii()
        or not raw_target_id.isdigit()
        or len(raw_target_id) > 19
        or int(raw_target_id) <= 0
        or int(raw_target_id) > 9_223_372_036_854_775_807
    ):
        await query.answer("That profile is unavailable.", show_alert=True)
        return
    target_id = int(raw_target_id)
    pending = ctx.user_data.get("pending_intro")
    if pending and pending.get("target_id") == target_id:
        if time.monotonic() - pending.get("started_at", 0) <= 300:
            await query.answer("You're already writing an intro.", show_alert=True)
            return
        ctx.user_data.pop("pending_intro", None)
    action_key = _claim_browse_card_action(ctx, query)
    if action_key is None:
        await query.answer("This profile action is already being handled.")
        return

    telegram_id = str(update.effective_user.id)
    succeeded = False
    try:
        await query.answer("💌 Preparing your intro…")
        await _send_chat_action(
            ctx.bot, update.effective_chat.id, "typing"
        )
        user = _get_user(telegram_id)
        if not user:
            await query.message.reply_text(
                "Please complete your profile first."
            )
            return
        if not ratelimit.allow(f"intro-start:{user.id}", 10, 60):
            await query.message.reply_text(
                "Please wait before starting another intro.",
            )
            return
        from database import get_conn
        db = get_conn()
        try:
            _viewer, target = _load_candidate_for_delivery(
                db, user.id, target_id
            )
        finally:
            db.close()
        if not target:
            await query.message.reply_text(
                "This profile is no longer available."
            )
            return
        ctx.user_data["pending_intro"] = {
            "target_id": target_id,
            "started_at": time.monotonic(),
        }
        await _safe_edit_message_reply_markup(query.message)
        prompt = await query.message.reply_text(
            f"💬 Send a short greeting to {esc(target.name)} (up to 40 characters). "
            "Contact details, usernames, links, and phone numbers aren't allowed. "
            "Sending it records your Like; chat opens only if they Like back."
        )
        await _track_bot_message(ctx, prompt.message_id)
        succeeded = True
    finally:
        _finish_browse_card_action(ctx, action_key, succeeded=succeeded)


async def _process_intro_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text):
    pending = ctx.user_data.get("pending_intro")
    if not pending:
        return False
    if time.monotonic() - pending.get("started_at", 0) > 300:
        ctx.user_data.pop("pending_intro", None)
        await update.message.reply_text(
            "That intro request expired. Open the profile again to start over."
        )
        return True

    from intro_messages import validate_intro_message
    reason = validate_intro_message(text)
    if reason == "too_long":
        await update.message.reply_text("Please keep your greeting to 40 characters or fewer.")
        return True
    if reason == "contact_info":
        await update.message.reply_text(
            "Contact details, usernames, links, and phone numbers aren't allowed."
        )
        return True
    if reason:
        await update.message.reply_text("Please send a short greeting.")
        return True

    telegram_id = str(update.effective_user.id)
    user = _get_user(telegram_id)
    if not user:
        ctx.user_data.pop("pending_intro", None)
        await update.message.reply_text("Please complete your profile first.")
        return True
    if not ratelimit.allow(f"intro-send:{user.id}", 5, 60):
        await update.message.reply_text("Please wait before sending another intro.")
        return True

    await _send_chat_action(
        ctx.bot, update.effective_chat.id, "typing"
    )
    status = await update.message.reply_text("💌 Sending your intro + Like…")
    try:
        result = await _do_like(
            user,
            int(pending["target_id"]),
            is_super=False,
            intro_message=text.strip(),
        )
    except Exception as exc:
        _ERROR_LOGGER.error(
            "intro interaction failed error_type=%s",
            type(exc).__name__,
        )
        result = "error"
    if result in {"sent", "matched"}:
        ctx.user_data.pop("pending_intro", None)
        await _finish_transient_status(
            status,
            update.message,
            ctx,
            "💌 Intro + Like sent. Chat opens if they Like you back."
            if result == "sent"
            else "🎉 It's a Vibe! Your chat is open.",
            reply_markup=(
                None if result == "sent" else _match_action_keyboard()
            ),
        )
    elif result == "delivery_failed":
        ctx.user_data.pop("pending_intro", None)
        await _finish_transient_status(
            status,
            update.message,
            ctx,
            "Your intro and Like were saved, but Telegram couldn't deliver the "
            "notification, so they may not have seen it."
        )
    elif result == "matched_delivery_failed":
        ctx.user_data.pop("pending_intro", None)
        await _finish_transient_status(
            status,
            update.message,
            ctx,
            "It's a match and chat is open, but Telegram couldn't deliver your "
            "intro notification.",
            reply_markup=_match_action_keyboard(),
        )
    elif result == "quota_exhausted":
        await _finish_transient_status(
            status,
            update.message,
            ctx,
            s(getattr(user, "language", "en") or "en", "swipes_over"),
            reply_markup=_discovery_help_keyboard(),
        )
    elif result in {"already_sent", "already_liked"}:
        ctx.user_data.pop("pending_intro", None)
        await _finish_transient_status(
            status,
            update.message,
            ctx,
            "You already used your one-time Like/intro for this profile."
        )
    elif result == "unavailable":
        ctx.user_data.pop("pending_intro", None)
        await _finish_transient_status(
            status,
            update.message,
            ctx,
            "This profile is no longer available.",
        )
    else:
        await _finish_transient_status(
            status,
            update.message,
            ctx,
            "Couldn't save the intro. Nothing was sent; please try again."
        )
    return True


async def cb_like(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    target_id = int(query.data.split(":")[1])
    action_key = _claim_browse_card_action(ctx, query)
    if action_key is None:
        await query.answer("This profile is already being handled.")
        return
    tg_id = str(update.effective_user.id)
    succeeded = False
    try:
        await query.answer("❤️ Like saved!")
        await _send_chat_action(
            ctx.bot, update.effective_chat.id, "typing"
        )
        user = _get_user(tg_id)
        if not user:
            return

        matched = await _do_like(user, target_id, is_super=False)
        if matched is None:
            await query.message.reply_text(
                "Couldn't save your like. Please try again."
            )
            return
        succeeded = True
        await _safe_edit_message_reply_markup(query.message)
        user = _get_user(tg_id)
        match_alert = None
        if matched:
            from database import get_conn, row_to_user, USER_COLS
            db = get_conn()
            cols = ", ".join(USER_COLS)
            target = row_to_user(
                db.execute(
                    f"SELECT {cols} FROM users WHERE id=?",
                    (target_id,),
                ).fetchone()
            )
            db.close()
            if target:
                mlang = getattr(user, "language", "en") or "en"
                match_alert = s(
                    mlang,
                    "its_a_match",
                    name=esc(target.name),
                )
        await _send_next_profile(query.message, user, ctx)
        if match_alert:
            sent = await ctx.bot.send_message(
                chat_id=query.message.chat_id,
                text=match_alert,
                parse_mode="HTML",
                reply_markup=_match_action_keyboard(),
            )
            await _track_bot_message(ctx, sent.message_id)
    finally:
        _finish_browse_card_action(
            ctx, action_key, succeeded=succeeded
        )


async def cb_superlike(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    target_id = int(query.data.split(":")[1])
    action_key = _claim_browse_card_action(ctx, query)
    if action_key is None:
        await query.answer("This profile is already being handled.")
        return
    succeeded = False
    try:
        await query.answer("⭐ Super Like…")
        await _send_chat_action(
            ctx.bot, update.effective_chat.id, "typing"
        )
        tg_id = str(update.effective_user.id)
        user = _get_user(tg_id)
        if not user:
            await query.message.reply_text(
                "Your profile could not be loaded. Please try /start."
            )
            return
        if user.super_likes_left <= 0:
            await query.message.reply_text(
                "No Super Likes left today. You can still use Like or Skip."
            )
            return
        matched = await _do_like(user, target_id, is_super=True)
        if matched is None:
            await query.message.reply_text(
                "Couldn't save your Super Like. Please try again."
            )
            return
        succeeded = True
        await _safe_edit_message_reply_markup(query.message)
        user = _get_user(tg_id)
        match_alert = None
        if matched:
            from database import get_conn, row_to_user, USER_COLS
            db = get_conn()
            cols = ", ".join(USER_COLS)
            target = row_to_user(
                db.execute(
                    f"SELECT {cols} FROM users WHERE id=?",
                    (target_id,),
                ).fetchone()
            )
            db.close()
            if target:
                mlang = getattr(user, "language", "en") or "en"
                match_alert = (
                    s(mlang, "its_a_match", name=esc(target.name))
                    + _match_extra_text(user, target)
                )
        await _send_next_profile(query.message, user, ctx)
        if match_alert:
            sent = await ctx.bot.send_message(
                chat_id=query.message.chat_id,
                text=match_alert,
                parse_mode="HTML",
                reply_markup=_match_action_keyboard(),
            )
            await _track_bot_message(ctx, sent.message_id)
    finally:
        _finish_browse_card_action(
            ctx, action_key, succeeded=succeeded
        )


REPORT_REASONS = ["fake_profile", "spam", "underage", "harassment", "inappropriate", "other"]
_REPORT_LABELS = {
    "fake_profile": "👤 Fake profile",
    "spam": "📢 Spam",
    "underage": "🔞 Underage",
    "harassment": "😠 Harassment",
    "inappropriate": "🚫 Inappropriate",
    "other": "❓ Other",
    "random_letter": "✉️ Random letter",
}


def _parse_report_target(raw: str) -> int | None:
    if not raw.isascii() or not raw.isdigit() or len(raw) > 19:
        return None
    try:
        target_id = int(raw)
    except ValueError:
        return None
    return target_id if 0 < target_id <= 9_223_372_036_854_775_807 else None


async def cb_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """⚠️ Report button on a browse card — show the reason picker."""
    query = update.callback_query
    parts = (query.data or "").split(":")
    target_id = _parse_report_target(parts[1]) if len(parts) == 2 else None
    if target_id is None:
        await query.answer("Invalid report request.", show_alert=True)
        return
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    if not user or target_id <= 0 or target_id == user.id:
        await query.answer("This profile is unavailable.", show_alert=True)
        return
    await query.answer()
    rlang = getattr(user, "language", "en") or "en"
    labels = {r: s(rlang, f"reason_{r}") for r in REPORT_REASONS}
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"reportreason:{target_id}:{reason}")]
        for reason, label in labels.items()
    ])
    sent = await query.message.reply_text(
        s(rlang, "report_title"),
        reply_markup=keyboard,
    )
    await _track_bot_message(ctx, sent.message_id)


async def cb_report_reason(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Reason picked — save report, auto-ban at 3+, ping the admin bot."""
    query = update.callback_query
    parts = (query.data or "").split(":")
    target_id = _parse_report_target(parts[1]) if len(parts) == 3 else None
    if target_id is None:
        await query.answer("Invalid report request.", show_alert=True)
        return
    reason = parts[2]
    if reason not in REPORT_REASONS:
        await query.answer()
        return
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    if not user or target_id == user.id:
        await query.answer("This profile is unavailable.", show_alert=True)
        return
    if not ratelimit.allow(f"report:{user.id}", 5, 60):
        await query.answer(s(getattr(user, "language", "en") or "en", "report_rate"), show_alert=True)
        return

    from database import get_conn, log_audit
    db = get_conn()
    try:
        if not db.execute("SELECT 1 FROM users WHERE id=?", (target_id,)).fetchone():
            await query.answer("This profile is unavailable.", show_alert=True)
            return
        db.begin()
        inserted = db.execute(
            """INSERT OR IGNORE INTO reports (reporter_id, reported_id, reason)
               VALUES (?,?,?) RETURNING id""",
            (user.id, target_id, reason),
        ).fetchone()
        row = db.execute(
            "SELECT COUNT(*) FROM reports WHERE reported_id=?", (target_id,)
        ).fetchone()
        count = row[0] if row else 0
        flagged = count >= 3
        if flagged:
            # Hide for admin review; never ban based only on reports.
            db.execute(
                """UPDATE users SET is_approved=0
                   WHERE id=? AND (
                       SELECT COUNT(*) FROM reports WHERE reported_id=?
                   ) >= 3""",
                (target_id, target_id),
            )
        trow = db.execute(
            "SELECT name FROM users WHERE id=?", (target_id,)
        ).fetchone()
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception as rollback_exc:
            _ERROR_LOGGER.error(
                "Telegram report rollback failed error_type=%s",
                type(rollback_exc).__name__,
            )
        _ERROR_LOGGER.error(
            "Telegram report persistence failed error_type=%s",
            type(exc).__name__,
        )
        await query.answer(
            "Could not submit the report. Please try again.",
            show_alert=True,
        )
        return
    finally:
        db.close()
    if not inserted:
        await query.answer(
            s(getattr(user, "language", "en") or "en", "report_already"),
            show_alert=True,
        )
        return
    log_audit(tg_id, "report_user", target_id, reason)

    await query.answer(s(getattr(user, "language", "en") or "en", "report_sent"))
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await _notify_admin_report(
        ctx.bot, user, target_id, (trow[0] if trow else "?"), reason, count, flagged
    )


async def _notify_admin_report(bot, reporter, target_id, target_name, reason, count, flagged_for_review):
    """Best-effort ping to the admin chat about a new report."""
    admin_tg_id = os.getenv("ADMIN_TG_ID", "").strip()
    admin_token = os.getenv("ADMIN_BOT_TOKEN", "").strip().strip("'\"")
    if not admin_tg_id or not admin_token:
        return
    label = _REPORT_LABELS.get(reason, reason)
    text = (
        f"🚨 <b>New Report</b>\n\n"
        f"👤 Reported: #{target_id} {esc(target_name)}\n"
        f"❓ Reason: {label}\n"
        f"🙋 By: #{reporter.id} {esc(reporter.name)}\n"
        f"📊 Total reports on this user: {count}"
    )
    if flagged_for_review:
        text += (
            "\n\n⚠️ <b>Profile HIDDEN from feed (3+ reports) — REVIEW NEEDED.</b>\n"
            "Approve or ban via /user <id> — no auto-ban, fake report brigades "
            "must not be able to ban innocent users."
        )
    try:
        from telegram import Bot
        await Bot(token=admin_token).send_message(chat_id=admin_tg_id, text=text, parse_mode="HTML")
    except Exception as e:
        print(f"[BOT] admin report notify failed: {type(e).__name__}")


async def cb_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    target_id = int(query.data.split(":")[1])
    action_key = _claim_browse_card_action(ctx, query)
    if action_key is None:
        await query.answer("This profile is already being handled.")
        return
    tg_id = str(update.effective_user.id)
    succeeded = False
    try:
        await query.answer("🔍 Searching...")
        await _send_chat_action(
            ctx.bot, update.effective_chat.id, "typing"
        )
        user = _get_user(tg_id)
        if not user or target_id == 0:
            return
        from database import get_conn
        db = get_conn()
        from swipe_quota import record_skip
        try:
            status, _event_id = record_skip(
                db, user.id, target_id, event_id=f"tg:{query.id}"
            )
        finally:
            db.close()
        if status == "exhausted":
            succeeded = True
            await _safe_edit_message_reply_markup(query.message)
            sent = await ctx.bot.send_message(
                chat_id=query.message.chat_id,
                text=s(
                    getattr(user, "language", "en") or "en",
                    "swipes_over",
                ),
                reply_markup=_discovery_help_keyboard(),
            )
            await _track_bot_message(ctx, sent.message_id)
            return
        succeeded = True
        await _safe_edit_message_reply_markup(query.message)
        user = _get_user(tg_id)
        await _send_next_profile(query.message, user, ctx)
    finally:
        _finish_browse_card_action(
            ctx, action_key, succeeded=succeeded
        )


async def cb_next(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_key = _claim_browse_card_action(ctx, query)
    if action_key is None:
        await query.answer("Already searching for profiles.")
        return
    succeeded = False
    try:
        await query.answer("🔍 Searching for your next vibe...")
        await _send_chat_action(
            ctx.bot, update.effective_chat.id, "typing"
        )
        tg_id = str(update.effective_user.id)
        user = _get_user(tg_id)
        if not user:
            return
        if not user.is_approved:
            await query.message.reply_text(
                "⏳ Your profile is still awaiting approval."
            )
            succeeded = True
            return
        await _send_next_profile(query.message, user, ctx)
        succeeded = True
    finally:
        _finish_browse_card_action(
            ctx, action_key, succeeded=succeeded
        )


async def _do_like(
    user,
    target_id: int,
    is_super: bool,
    paid: bool = False,
    notify: bool = True,
    intro_message: str | None = None,
) -> bool | str | None:
    from database import get_conn, row_to_user, USER_COLS, DuplicateError
    from swipe_quota import can_like, ensure_daily_quota
    if intro_message is not None:
        from intro_messages import validate_intro_message
        if validate_intro_message(intro_message):
            return "invalid_message"
    db = get_conn()

    local_usage_type = None
    local_usage_day = None
    try:
        # Serialize the like→match→chat sequence so concurrent requests cannot
        # create duplicate likes / matches / chat sessions.
        db.begin()
        if intro_message is not None:
            if target_id == user.id:
                db.rollback()
                db.close()
                return "unavailable"
            profile_rows = db.execute(
                """SELECT id,age,gender,interested_in,min_age,max_age,
                          is_approved,is_blocked,is_rejected
                   FROM users WHERE id IN (?,?)""",
                (user.id, target_id),
            ).fetchall()
            profiles = {int(row[0]): row for row in profile_rows}
            viewer = profiles.get(int(user.id))
            target_profile = profiles.get(int(target_id))
            if (
                not viewer
                or not target_profile
                or viewer[1] is None
                or target_profile[1] is None
                or int(viewer[1]) < 18
                or int(target_profile[1]) < 18
                or viewer[6] != 1
                or target_profile[6] != 1
                or viewer[7] != 0
                or target_profile[7] != 0
                or viewer[8] != 0
                or target_profile[8] != 0
            ):
                db.rollback()
                db.close()
                return "unavailable"
            from matching import (
                candidate_accepts_age,
                discovery_filters_enabled,
                is_compatible,
            )
            filters_enabled = discovery_filters_enabled(db)
            if not is_compatible(
                viewer[2], viewer[3], target_profile[2], target_profile[3]
            ) or (
                filters_enabled
                and (
                    not candidate_accepts_age(
                        target_profile[1], viewer[4], viewer[5]
                    )
                    or not candidate_accepts_age(
                        viewer[1], target_profile[4], target_profile[5]
                    )
                )
            ):
                db.rollback()
                db.close()
                return "unavailable"
            blocked = db.execute(
                """SELECT 1 FROM user_blocks
                   WHERE (blocker_id=? AND blocked_id=?)
                      OR (blocker_id=? AND blocked_id=?)""",
                (user.id, target_id, target_id, user.id),
            ).fetchone()
            if blocked or db.execute(
                """SELECT 1 FROM matches
                   WHERE (user1_id=? AND user2_id=?)
                      OR (user1_id=? AND user2_id=?)""",
                (user.id, target_id, target_id, user.id),
            ).fetchone():
                db.rollback()
                db.close()
                return "unavailable"
            if db.execute(
                "SELECT 1 FROM intro_messages WHERE from_user=? AND to_user=?",
                (user.id, target_id),
            ).fetchone():
                db.rollback()
                db.close()
                return "already_sent"
            if db.execute(
                "SELECT 1 FROM likes WHERE from_user=? AND to_user=?",
                (user.id, target_id),
            ).fetchone():
                db.rollback()
                db.close()
                return "already_liked"

        if not user.is_premium and not paid:
            if not can_like(db, user.id, is_super=is_super):
                db.rollback()
                db.close()
                return "quota_exhausted" if intro_message is not None else False
            quota_state = ensure_daily_quota(db, user.id)
            local_usage_day = quota_state["utc_day"]
            quota_before = db.execute(
                "SELECT daily_swipes,swipe_bonus_remaining FROM users WHERE id=?",
                (user.id,),
            ).fetchone()
        else:
            quota_before = None

        already = db.execute(
            "SELECT id FROM likes WHERE from_user=? AND to_user=?", (user.id, target_id)
        ).fetchone()
        liked_new = already is None
        if intro_message is not None:
            try:
                # The database trigger inserts the Like within this same
                # statement, so both records commit atomically on Turso too.
                db.execute(
                    """INSERT INTO intro_messages (from_user,to_user,message)
                       VALUES (?,?,?)""",
                    (user.id, target_id, intro_message),
                )
            except DuplicateError as exc:
                db.rollback()
                db.close()
                error = str(exc).casefold()
                if "blocked" in error or "unavailable" in error:
                    return "unavailable"
                if "quota" in error:
                    return "quota_exhausted"
                if "unique" in error or "already liked" in error:
                    return "already_sent"
                _ERROR_LOGGER.error(
                    "intro insert constraint failed error_type=%s",
                    type(exc).__name__,
                )
                return "error"
            if not db.execute(
                "SELECT id FROM likes WHERE from_user=? AND to_user=?",
                (user.id, target_id),
            ).fetchone():
                db.rollback()
                db.close()
                return "error"
            if quota_before:
                quota_after = db.execute(
                    "SELECT daily_swipes,swipe_bonus_remaining FROM users WHERE id=?",
                    (user.id,),
                ).fetchone()
                if quota_after:
                    local_usage_type = (
                        "included"
                        if quota_before[0] > quota_after[0]
                        else "bonus"
                    )
        elif liked_new:
            try:
                db.execute(
                    """INSERT INTO likes
                       (from_user, to_user, is_super, quota_exempt)
                       VALUES (?,?,?,?)""",
                    (user.id, target_id, int(is_super), int(paid)),
                )
                if not db.execute(
                    "SELECT id FROM likes WHERE from_user=? AND to_user=?",
                    (user.id, target_id),
                ).fetchone():
                    db.rollback()
                    db.close()
                    return False
                if quota_before:
                    quota_after = db.execute(
                        "SELECT daily_swipes,swipe_bonus_remaining FROM users WHERE id=?",
                        (user.id,),
                    ).fetchone()
                    if quota_after:
                        local_usage_type = (
                            "included"
                            if quota_before[0] > quota_after[0]
                            else "bonus"
                        )
            except DuplicateError:
                liked_new = False
        elif paid and is_super:
            db.execute(
                "UPDATE likes SET is_super=1 WHERE from_user=? AND to_user=?",
                (user.id, target_id),
            )

        # Recheck both directions because the block may change during the
        # intro submission's separately committed Turso statements.
        if intro_message is not None:
            target_blocked_liker = db.execute(
                """SELECT 1 FROM user_blocks
                   WHERE (blocker_id=? AND blocked_id=?)
                      OR (blocker_id=? AND blocked_id=?)""",
                (target_id, user.id, user.id, target_id),
            ).fetchone() is not None
            if target_blocked_liker:
                db.execute(
                    "DELETE FROM likes WHERE from_user=? AND to_user=?",
                    (user.id, target_id),
                )
                db.execute(
                    "DELETE FROM intro_messages WHERE from_user=? AND to_user=?",
                    (user.id, target_id),
                )
                db.commit()
                db.close()
                _invalidate_interaction_cache(user.id, target_id)
                return "unavailable"
        else:
            target_blocked_liker = db.execute(
                "SELECT 1 FROM user_blocks WHERE blocker_id=? AND blocked_id=?",
                (target_id, user.id),
            ).fetchone() is not None

        if target_blocked_liker:
            # A block must be final: drop the target's stale like toward the
            # liker so it can never produce a new match or chat session later.
            db.execute(
                "DELETE FROM likes WHERE from_user=? AND to_user=?",
                (target_id, user.id),
            )

        mutual = None if target_blocked_liker else db.execute(
            "SELECT id FROM likes WHERE from_user=? AND to_user=?", (target_id, user.id)
        ).fetchone()

        match_id = None
        new_match = False
        if mutual:
            existing_match = db.execute(
                "SELECT id FROM matches WHERE (user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)",
                (user.id, target_id, target_id, user.id),
            ).fetchone()
            if existing_match:
                match_id = existing_match[0]
            else:
                try:
                    db.execute("INSERT INTO matches (user1_id, user2_id) VALUES (?,?)", (user.id, target_id))
                    match_row = db.execute(
                        "SELECT id FROM matches WHERE (user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)",
                        (user.id, target_id, target_id, user.id)
                    ).fetchone()
                    match_id = match_row[0] if match_row else None
                    new_match = match_id is not None
                except DuplicateError:
                    # Concurrent request created the match — it will notify; don't.
                    match_row = db.execute(
                        "SELECT id FROM matches WHERE (user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)",
                        (user.id, target_id, target_id, user.id)
                    ).fetchone()
                    match_id = match_row[0] if match_row else None
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception as rollback_exc:
            _ERROR_LOGGER.error(
                "like transaction rollback failed error_type=%s",
                type(rollback_exc).__name__,
            )
        _ERROR_LOGGER.error(
            "like transaction failed error_type=%s",
            type(exc).__name__,
        )
        db.close()
        return "error" if intro_message is not None else None

    cols = ", ".join(USER_COLS)
    target = row_to_user(db.execute(f"SELECT {cols} FROM users WHERE id=?", (target_id,)).fetchone())
    db.close()

    if liked_new:
        _invalidate_interaction_cache(user.id, target_id)
        if local_usage_type:
            from swipe_quota import mirror_local_swipe
            mirror_local_swipe(
                user.id,
                target_id,
                f"like:{user.id}:{target_id}",
                local_usage_type,
                utc_date=local_usage_day,
            )

    if match_id and target and not new_match:
        # Re-like of an already-matched profile (old card, /likes Like-back):
        # stay silent — re-sending match notifications was a spam vector.
        if intro_message is not None and liked_new:
            delivered = await _notify_intro_message(target, user, intro_message)
            return "matched" if delivered else "matched_delivery_failed"
        return "matched" if intro_message is not None else False

    if match_id and target:
        try:
            from routers.chat import _start_chat_session
            from database import get_conn as gc
            chat_db = gc()
            await _start_chat_session(chat_db, match_id, user, target)
            chat_db.close()
        except Exception as e:
            print(f"[LIKE] chat session failed: {type(e).__name__}")
        try:
            from main import bot_app
            from routers.vibe import send_vibe_question_to_match
            if bot_app and target and target.telegram_id:
                await notify_match(bot_app.bot, target, user)
            if bot_app and match_id and target:
                await send_vibe_question_to_match(bot_app.bot, match_id, user, target)
        except Exception as e:
            print(f"[LIKE] notify failed: {type(e).__name__}")
        if intro_message is not None:
            delivered = await _notify_intro_message(target, user, intro_message)
            return "matched" if delivered else "matched_delivery_failed"
        return True

    # One-sided like — the notification reveals more profile details to Premium users.
    if (
        intro_message is not None
        and liked_new
        and target
        and not target_blocked_liker
    ):
        delivered = await _notify_intro_message(target, user, intro_message)
        return "sent" if delivered else "delivery_failed"
    if notify and liked_new and target and target.telegram_id and not target_blocked_liker:
        try:
            from main import bot_app
            if bot_app and target.is_premium:
                await notify_like(bot_app.bot, target, user, premium=True, is_super=is_super)
            else:
                await notify_like(bot_app.bot, target, user, premium=False, is_super=is_super)
        except Exception as e:
            print(f"[LIKE] notify_like failed: {type(e).__name__}")
    return "sent" if intro_message is not None else False


# ── Commands ──────────────────────────────────────────────────────────────────

async def cmd_profile(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _send_chat_action(
        ctx.bot, update.effective_chat.id, "typing"
    )
    tg_id = str(update.effective_user.id)
    await _safe_delete_update_message(
        ctx, update.effective_chat.id, update.message
    )
    user = _get_user(tg_id)
    lang = (user.language if user else _lang(update)) or "en"
    if not user or not (
        user.photo or getattr(user, "profile_video", "")
    ):
        await _cleanup_chat(ctx, update.effective_chat.id)
        sent = await update.message.reply_text("No profile yet. Use /start to create one.")
        await _track_bot_message(ctx, sent.message_id)
        return
    premium = "✅" if user.is_premium else "❌"
    status = "Approved ✅" if user.is_approved else ("Rejected ❌" if user.is_rejected else "Pending ⏳")
    dating_intent = getattr(user, "dating_intent", "long_term") or "long_term"
    intent_label = {
        "long_term": "Long-term",
        "short_term": "Something casual",
        "new_friends": "New friends",
        "figuring_it_out": "Still figuring it out",
    }.get(dating_intent, "Long-term")
    gender_labels = {
        "male": "Man",
        "man": "Man",
        "female": "Woman",
        "woman": "Woman",
        "nonbinary": "Non-binary",
        "self_describe": getattr(user, "gender_self_description", "") or "Another identity",
    }
    gender_label = gender_labels.get(user.gender, user.gender or "-")
    text = s(lang, "your_profile", name=esc(user.name), age=user.age,
             gender=esc(gender_label), city=esc(user.city) or "-",
             looking_for=intent_label,
             premium=premium, status=status)
    trust = _trust_breakdown(user.id)
    if trust:
        text += "\n\n" + s(
            lang,
            "trust_profile_summary",
            score=trust["score"],
            grateful=trust["grateful_count"],
            awkward=trust["awkward_count"],
        )
    else:
        text += "\n\n" + s(lang, "trust_unavailable")
    if user.is_premium and getattr(user, "premium_until", ""):
        text += f"\n\n📅 Premium valid till: {esc(user.premium_until[:10])}"
    await _cleanup_chat(ctx, update.effective_chat.id)
    keyboard = _main_keyboard()
    if os.getenv("APP_URL", "").strip():
        try:
            from main import make_profile_link
            web = make_profile_link(user.id, user.id)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("👤 Full Profile (Web)", url=web)]])
            sent = await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception:
            sent = await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)
    else:
        sent = await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def cmd_matches(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    chat_id = update.effective_chat.id
    await _send_chat_action(ctx.bot, chat_id, "typing")
    await _safe_delete_update_message(ctx, chat_id, update.message)
    user = _get_user(tg_id)
    lang = (user.language if user else _lang(update)) or "en"
    if not user:
        await _cleanup_chat(ctx, chat_id)
        sent = await ctx.bot.send_message(chat_id, "No profile yet. Use /start to create one.")
        await _track_bot_message(ctx, sent.message_id)
        return
    from database import get_conn, row_to_user, USER_COLS
    db = get_conn()
    cols = ", ".join(USER_COLS)
    rows = db.execute(
        "SELECT id, user1_id, user2_id FROM matches WHERE user1_id=? OR user2_id=? ORDER BY matched_at DESC LIMIT 10",
        (user.id, user.id)
    ).fetchall()
    db.close()
    if not rows:
        await _cleanup_chat(ctx, chat_id)
        sent = await ctx.bot.send_message(chat_id, "💔 No matches yet. Use /browse to find people!")
        await _track_bot_message(ctx, sent.message_id)
        return
    text = f"💕 <b>Your Matches ({len(rows)})</b>\n\n"
    buttons = []
    from database import get_conn as gc
    db2 = gc()
    for match_id, u1, u2 in rows:
        other_id = u2 if u1 == user.id else u1
        other_row = db2.execute(f"SELECT {cols} FROM users WHERE id=?", (other_id,)).fetchone()
        if other_row:
            other = row_to_user(other_row)
            text += f"• <b>{esc(other.name)}</b>, {other.age} — {esc(other.city) or '-'}\n"
            # Short labels: the list text above already shows the names.
            buttons.append([
                InlineKeyboardButton("💬 Chat", callback_data=f"chat_match:{match_id}"),
                InlineKeyboardButton("💔 Unmatch", callback_data=f"unmatch:{match_id}"),
                InlineKeyboardButton("🚫 Block", callback_data=f"blockuser:{other_id}"),
            ])
    db2.close()
    await _cleanup_chat(ctx, chat_id)
    reply_markup = InlineKeyboardMarkup(buttons) if buttons else _main_keyboard()
    sent = await ctx.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=reply_markup)
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _send_chat_action(
        ctx.bot, update.effective_chat.id, "typing"
    )
    tg_id = str(update.effective_user.id)
    await _safe_delete_update_message(
        ctx, update.effective_chat.id, update.message
    )
    user = _get_user(tg_id)
    if not user:
        await _cleanup_chat(ctx, update.effective_chat.id)
        sent = await update.message.reply_text("No profile yet. Use /start to create one.")
        await _track_bot_message(ctx, sent.message_id)
        return
    from database import get_conn
    db = get_conn()
    given = db.execute("SELECT COUNT(*) FROM likes WHERE from_user=?", (user.id,)).fetchone()[0]
    received = db.execute("SELECT COUNT(*) FROM likes WHERE to_user=?", (user.id,)).fetchone()[0]
    matches = db.execute(
        "SELECT COUNT(*) FROM matches WHERE user1_id=? OR user2_id=?", (user.id, user.id)
    ).fetchone()[0]
    lang = user.language or "en"
    from swipe_quota import ensure_daily_quota
    quota = ensure_daily_quota(db, user.id)
    db.close()
    swipes_display = "∞" if quota["is_premium"] else quota["remaining"]
    await _cleanup_chat(ctx, update.effective_chat.id)
    sent = await update.message.reply_text(
        s(lang, "your_stats", given=given, received=received,
          matches=matches, swipes=swipes_display),
        parse_mode="HTML",
        reply_markup=_main_keyboard()
    )
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def cmd_premium(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    try:
        await update.message.delete()
    except Exception:
        pass
    user = _get_user(tg_id)
    lang = (user.language if user else _lang(update)) or "en"
    await _cleanup_chat(ctx, update.effective_chat.id)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("1 Month — 150 ⭐", callback_data="buy:monthly")],
        [InlineKeyboardButton("3 Months — 350 ⭐", callback_data="buy:quarterly")],
    ])
    sent = await update.message.reply_text(s(lang, "premium_info"), parse_mode="HTML", reply_markup=keyboard)
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def cmd_share(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    try:
        await update.message.delete()
    except Exception:
        pass
    bot_username = os.getenv("BOT_USERNAME", "").strip().strip("'\"")
    if not bot_username:
        try:
            bot_info = await ctx.bot.get_me()
            bot_username = bot_info.username or ""
        except Exception:
            pass
    if not bot_username:
        await _cleanup_chat(ctx, update.effective_chat.id)
        sent = await update.message.reply_text("❌ Could not generate referral link.")
        await _track_bot_message(ctx, sent.message_id)
        return
    user = _get_user(tg_id)
    lang = (user.language if user else _lang(update)) or "en"
    link = f"https://t.me/{bot_username}?start=ref_{tg_id}"
    await _cleanup_chat(ctx, update.effective_chat.id)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 Share Link", url=link)],
    ])
    sent = await update.message.reply_text(s(lang, "referral_msg", link=link), reply_markup=keyboard)
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        await update.message.delete()
    except Exception:
        pass
    await _cleanup_chat(ctx, update.effective_chat.id)
    user = _get_user(str(update.effective_user.id))
    lang = (user.language if user else _lang(update)) or "en"
    sent = await update.message.reply_text(
        f"📖 <b>{APP_NAME} Commands</b>\n\n"
        "/profile — View your profile\n"
        "/matches — Your meaningful connections\n"
        "/premium — Community support and visibility\n\n"
        "/letter <text> — Send an anonymous letter (100 characters max)\n"
        "/letters on|off — Choose whether you receive random letters\n\n"
        f"{s(lang, 'engagement_help')}\n\n"
        "Tap a button below, or type any command.",
        parse_mode="HTML",
        reply_markup=_main_keyboard(),
    )
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


def _set_reengagement_opt_in(telegram_id, enabled):
    from database import get_conn

    db = get_conn()
    try:
        row = db.execute(
            "SELECT id FROM users WHERE telegram_id=?",
            (str(telegram_id),),
        ).fetchone()
        if not row:
            return False
        db.execute(
            "UPDATE users SET reengagement_opt_in=? WHERE id=?",
            (int(enabled), row[0]),
        )
        db.commit()
        return True
    finally:
        db.close()


async def cmd_engagement(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = _get_user(str(update.effective_user.id))
    language = (user.language if user else _lang(update)) or "en"
    if not user:
        await update.message.reply_text(s(language, "no_profile"))
        return

    args = [arg.casefold() for arg in (ctx.args or [])]
    if args in (["on"], ["off"]):
        enabled = args == ["on"]
        _set_reengagement_opt_in(
            update.effective_user.id,
            enabled,
        )
        await update.message.reply_text(
            s(
                language,
                "engagement_enabled" if enabled else "engagement_disabled",
            )
        )
        return

    enabled = bool(getattr(user, "reengagement_opt_in", 0))
    await update.message.reply_text(
        s(
            language,
            "engagement_status_enabled"
            if enabled
            else "engagement_status_disabled",
        )
        + "\n\n"
        + s(language, "engagement_usage")
    )


async def cb_engagement(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action = query.data.rsplit(":", 1)[-1]
    enabled = action == "on"
    user = _get_user(str(update.effective_user.id))
    language = (user.language if user else _lang(update)) or "en"
    if not user or not _set_reengagement_opt_in(
        update.effective_user.id,
        enabled,
    ):
        await query.answer(s(language, "no_profile"), show_alert=True)
        return
    await query.answer(
        s(
            language,
            "engagement_enabled" if enabled else "engagement_disabled",
        ),
        show_alert=True,
    )


async def cmd_letters(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = _get_user(str(update.effective_user.id))
    language = (user.language if user else _lang(update)) or "en"
    if not user:
        await update.message.reply_text(s(language, "no_profile"))
        return
    args = ctx.args or []
    action = args[0].casefold() if args else "status"
    if action not in {"on", "off", "status"} or len(args) > 1:
        await update.message.reply_text(
            "Use /letters on to opt in, /letters off to opt out, or /letters to check."
        )
        return

    from database import get_conn

    db = get_conn()
    try:
        if action == "status":
            row = db.execute(
                "SELECT random_letters_opt_in FROM users WHERE id=?",
                (user.id,),
            ).fetchone()
            enabled = bool(row and row[0])
        else:
            from random_letters import set_recipient_opt_in

            result = set_recipient_opt_in(db, user.id, action == "on")
    except Exception as exc:
        _ERROR_LOGGER.error(
            "random letter preference update failed error_type=%s",
            type(exc).__name__,
        )
        await update.message.reply_text(
            "Could not update your preference. Please try again."
        )
        return
    finally:
        db.close()

    if action == "status":
        await update.message.reply_text(
            "You are opted in to receive at most one random letter per day."
            if enabled
            else "You are not opted in to receive random letters."
        )
        return
    messages = {
        "enabled": (
            "You opted in. You may receive at most one anonymous letter per day; "
            "use /letters off whenever you want."
        ),
        "disabled": "You opted out and will not receive random letters.",
        "profile_required": "Create a profile before changing this setting.",
        "profile_unavailable": (
            "Only approved adult members with current terms accepted can opt in."
        ),
    }
    await update.message.reply_text(messages[result])


async def cmd_letter(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        await update.message.delete()
    except Exception as exc:
        _ERROR_LOGGER.error(
            "random letter source message deletion failed error_type=%s",
            type(exc).__name__,
        )
        await update.effective_chat.send_message(
            "Your letter was not sent because I could not delete your original message. "
            "Please try again."
        )
        return
    user = _get_user(str(update.effective_user.id))
    if not user:
        await update.effective_chat.send_message(
            "Create a profile before sending a random letter."
        )
        return
    parts = (update.message.text or "").split(maxsplit=1)
    raw_text = parts[1] if len(parts) > 1 else ""
    from database import get_conn
    from random_letters import (
        MAX_RANDOM_LETTER_LENGTH,
        complete_random_letter,
        reserve_random_letter,
    )

    db = get_conn()
    try:
        result, reservation = reserve_random_letter(db, user.id, raw_text)
    except Exception as exc:
        _ERROR_LOGGER.error(
            "random letter reservation failed error_type=%s",
            type(exc).__name__,
        )
        await update.effective_chat.send_message(
            "Could not send your letter right now. Please try again later."
        )
        return
    finally:
        db.close()

    if result != "reserved":
        messages = {
            "empty": "Write a short note after /letter.",
            "too_long": (
                f"Letters can be up to {MAX_RANDOM_LETTER_LENGTH} characters."
            ),
            "contact_info": (
                "Letters cannot include links, contact details, or usernames."
            ),
            "profile_required": "Create a profile before sending a random letter.",
            "profile_unavailable": (
                "Only approved adult members with current terms accepted can send letters."
            ),
            "daily_limit": "You have reached today's random-letter limit.",
            "no_recipient": "No eligible opted-in recipient is available right now.",
        }
        await update.effective_chat.send_message(messages[result])
        return

    letter_id = reservation["letter_id"]
    try:
        await ctx.bot.send_message(
            chat_id=reservation["telegram_id"],
            text=f"✉️ Anonymous letter:\n\n{raw_text.strip()}",
            parse_mode=None,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "💬 Start 1-minute chat",
                    callback_data=f"letterchat:{letter_id}",
                )],
                [InlineKeyboardButton(
                    "⚠️ Report letter",
                    callback_data=f"letterreport:{letter_id}",
                )],
            ]),
        )
    except Exception as exc:
        _ERROR_LOGGER.error(
            "random letter delivery failed error_type=%s",
            type(exc).__name__,
        )
        db = get_conn()
        try:
            complete_random_letter(db, letter_id, sent=False)
        except Exception as update_exc:
            _ERROR_LOGGER.error(
                "random letter failure state update failed error_type=%s",
                type(update_exc).__name__,
            )
        finally:
            db.close()
        await update.effective_chat.send_message(
            "Your letter could not be delivered. Please try again later."
        )
        return

    db = get_conn()
    try:
        complete_random_letter(db, letter_id, sent=True)
    except Exception as exc:
        _ERROR_LOGGER.error(
            "random letter sent state update failed error_type=%s",
            type(exc).__name__,
        )
    finally:
        db.close()
    await update.effective_chat.send_message(
        "Your anonymous letter was sent to a random opted-in member."
    )


async def cb_report_random_letter(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    raw_id = (query.data or "").split(":", 1)[-1]
    if not raw_id.isascii() or not raw_id.isdigit() or len(raw_id) > 19:
        await query.answer("Invalid report request.", show_alert=True)
        return
    letter_id = int(raw_id)
    reporter = _get_user(str(update.effective_user.id))
    if not reporter:
        await query.answer("This letter is unavailable.", show_alert=True)
        return

    from database import get_conn, log_audit

    db = get_conn()
    try:
        letter = db.execute(
            """SELECT sender_id FROM random_letters
               WHERE id=? AND recipient_id=? AND status='sent'""",
            (letter_id, reporter.id),
        ).fetchone()
        if not letter or int(letter[0]) == reporter.id:
            await query.answer("This letter is unavailable.", show_alert=True)
            return
        sender_id = int(letter[0])
        db.begin()
        inserted = db.execute(
            """INSERT OR IGNORE INTO reports (reporter_id,reported_id,reason)
               VALUES (?,?,'random_letter') RETURNING id""",
            (reporter.id, sender_id),
        ).fetchone()
        count_row = db.execute(
            "SELECT COUNT(*) FROM reports WHERE reported_id=?",
            (sender_id,),
        ).fetchone()
        count = int(count_row[0]) if count_row else 0
        flagged = count >= 3
        if flagged:
            db.execute(
                """UPDATE users SET is_approved=0
                   WHERE id=? AND (
                       SELECT COUNT(*) FROM reports WHERE reported_id=?
                   )>=3""",
                (sender_id, sender_id),
            )
        sender_row = db.execute(
            "SELECT name FROM users WHERE id=?",
            (sender_id,),
        ).fetchone()
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception as rollback_exc:
            _ERROR_LOGGER.error(
                "random letter report rollback failed error_type=%s",
                type(rollback_exc).__name__,
            )
        _ERROR_LOGGER.error(
            "random letter report failed error_type=%s",
            type(exc).__name__,
        )
        await query.answer(
            "Could not submit the report. Please try again.",
            show_alert=True,
        )
        return
    finally:
        db.close()

    if not inserted:
        await query.answer("You have already reported this member.", show_alert=True)
        return
    log_audit(str(update.effective_user.id), "report_random_letter", sender_id)
    await query.answer("Thanks. Your report was sent to the moderation team.")
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await _notify_admin_report(
        ctx.bot,
        reporter,
        sender_id,
        sender_row[0] if sender_row else "Unknown",
        "random_letter",
        count,
        flagged,
    )


async def cb_start_random_letter_chat(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    raw_id = (query.data or "").split(":", 1)[-1]
    if not raw_id.isascii() or not raw_id.isdigit() or len(raw_id) > 19:
        await query.answer("Invalid chat request.", show_alert=True)
        return
    letter_id = int(raw_id)
    recipient = _get_user(str(update.effective_user.id))
    if not recipient:
        await query.answer("This letter is unavailable.", show_alert=True)
        return

    from datetime import datetime, timedelta
    from database import DuplicateError, get_conn

    db = get_conn()
    created = None
    try:
        letter = db.execute(
            """SELECT sender.id,sender.telegram_id,sender.name,sender.language,
                      receiver.telegram_id,receiver.name,receiver.language
               FROM random_letters rl
               JOIN users sender ON sender.id=rl.sender_id
               JOIN users receiver ON receiver.id=rl.recipient_id
               WHERE rl.id=? AND rl.recipient_id=? AND rl.status='sent'
                 AND sender.age>=18 AND sender.is_approved=1
                 AND sender.is_blocked=0 AND sender.is_rejected=0
                 AND sender.terms_accepted=1 AND sender.terms_version>=?
                 AND receiver.age>=18 AND receiver.is_approved=1
                 AND receiver.is_blocked=0 AND receiver.is_rejected=0
                 AND receiver.terms_accepted=1 AND receiver.terms_version>=?
                 AND receiver.random_letters_opt_in=1
                 AND NOT EXISTS (
                     SELECT 1 FROM user_blocks
                     WHERE (blocker_id=sender.id AND blocked_id=receiver.id)
                        OR (blocker_id=receiver.id AND blocked_id=sender.id)
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM reports
                     WHERE (reporter_id=sender.id AND reported_id=receiver.id)
                        OR (reporter_id=receiver.id AND reported_id=sender.id)
                 )""",
            (letter_id, recipient.id, TERMS_VERSION, TERMS_VERSION),
        ).fetchone()
        if not letter or not letter[1] or not letter[4]:
            await query.answer("This letter is no longer available for chat.", show_alert=True)
            return
        sender_id, sender_tg, _sender_name, sender_lang, receiver_tg, _receiver_name, receiver_lang = letter
        existing = db.execute(
            "SELECT id FROM chat_sessions WHERE random_letter_id=?",
            (letter_id,),
        ).fetchone()
        if existing:
            await query.answer("This letter's one-minute chat was already started.", show_alert=True)
            return

        expiry = (datetime.utcnow() + timedelta(minutes=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        try:
            created = db.execute(
                """INSERT INTO chat_sessions
                   (user1_id,user2_id,user1_tg_id,user2_tg_id,
                    is_premium_chat,expires_at,random_letter_id)
                   VALUES (?,?,?,?,0,?,?) RETURNING id""",
                (
                    sender_id,
                    recipient.id,
                    str(sender_tg),
                    str(receiver_tg),
                    expiry,
                    letter_id,
                ),
            ).fetchone()
        except DuplicateError:
            created = None
        if not created:
            await query.answer("This letter's one-minute chat was already started.", show_alert=True)
            return
        session_id = int(created[0])
        db.commit()
    except Exception as exc:
        _ERROR_LOGGER.error(
            "random letter chat start failed error_type=%s",
            type(exc).__name__,
        )
        await query.answer("Could not start the chat. Please try again.", show_alert=True)
        return
    finally:
        db.close()

    await query.answer("One-minute anonymous chat started.")
    try:
        await query.edit_message_reply_markup(
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "⚠️ Report letter",
                    callback_data=f"letterreport:{letter_id}",
                )
            ]])
        )
    except Exception as exc:
        _ERROR_LOGGER.error(
            "random letter chat button update failed error_type=%s",
            type(exc).__name__,
        )

    from routers.chat import _notify_chat_start

    for telegram_id, language in (
        (str(sender_tg), sender_lang or "en"),
        (str(receiver_tg), receiver_lang or "en"),
    ):
        await _notify_chat_start(
            telegram_id,
            "another member",
            "1 minute",
            language,
            session_id,
        )


async def cmd_delete(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        await update.message.delete()
    except Exception:
        pass
    await _cleanup_chat(ctx, update.effective_chat.id)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes, Delete", callback_data="cmd:confirmdelete")],
    ])
    sent = await update.message.reply_text(
        "⚠️ Are you sure you want to delete your account?\n\n"
        "This will permanently delete all your data, matches and messages.\n\n"
        "Type /confirmdelete to confirm, or tap below.",
        reply_markup=keyboard
    )
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def cmd_confirm_delete(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    if user:
        from database import get_conn
        from routers.auth import _delete_user_data
        db = get_conn()
        _delete_user_data(db, user.id)
        db.close()
    await _cleanup_chat(ctx, update.effective_chat.id)
    sent = await update.message.reply_text("✅ Your account has been deleted. Goodbye! 👋")
    await _track_bot_message(ctx, sent.message_id)


def _language_keyboard(callback_prefix="lang:"):
    buttons = [
        [InlineKeyboardButton(name, callback_data=f"{callback_prefix}{code}")]
        for name, code in LANGUAGE_OPTIONS
    ]
    return InlineKeyboardMarkup(buttons)


async def cmd_language(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        await update.message.delete()
    except Exception:
        pass
    user = _get_user(str(update.effective_user.id))
    lang = (user.language if user else _lang(update)) or "en"
    await _cleanup_chat(ctx, update.effective_chat.id)
    sent = await update.message.reply_text(
        s(lang, "choose_language"),
        reply_markup=_language_keyboard(),
    )
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def cmd_boost(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    try:
        await update.message.delete()
    except Exception:
        pass
    user = _get_user(tg_id)
    lang = (user.language if user else _lang(update)) or "en"
    if not user or not user.is_premium:
        await _cleanup_chat(ctx, update.effective_chat.id)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "⚡ 30-Min Boost — 35 Stars",
                callback_data="purchase:boost",
            )
        ]])
        sent = await update.message.reply_text(
            "Give your profile a 30-minute visibility boost.",
            reply_markup=keyboard,
        )
        await _track_bot_message(ctx, sent.message_id)
        return
    from database import get_conn
    from routers.payment import activate_boost
    db = get_conn()
    activate_boost(user.id, db)
    db.close()
    await _cleanup_chat(ctx, update.effective_chat.id)
    keyboard = _main_keyboard()
    sent = await update.message.reply_text(s(lang, "boost_active"), parse_mode="HTML", reply_markup=keyboard)
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def _start_star_purchase(query, ctx, product, target_id=None):
    from routers.payment import STAR_PRODUCTS, send_star_invoice
    details = STAR_PRODUCTS[product]
    try:
        await send_star_invoice(
            str(query.from_user.id),
            details["title"],
            product,
            details["stars"],
            target_id=target_id,
            bot=ctx.bot,
        )
        await query.answer()
    except ValueError as e:
        await query.answer(str(e), show_alert=True)
    except Exception as e:
        print(f"[PAYMENT] could not send {product} invoice: {type(e).__name__}")
        await query.answer("Payment is temporarily unavailable. Please try again.", show_alert=True)


async def cb_boost_purchase(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _start_star_purchase(update.callback_query, ctx, "boost_30m")


async def cb_reveal_like(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    target_id = int(query.data.split(":")[1])
    await _start_star_purchase(query, ctx, "reveal_like", target_id)


async def cb_rewind(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _start_star_purchase(update.callback_query, ctx, "rewind_last")


async def cb_icebreaker(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    target_id = int(query.data.split(":")[1])
    await _start_star_purchase(query, ctx, "icebreaker", target_id)


async def cb_chat_purchase(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    _, purchase_type, session_id = query.data.split(":")
    product = "chat_extend_30m" if purchase_type == "30" else "chat_unlimited"
    await _start_star_purchase(query, ctx, product, int(session_id))


async def cb_icebreaker_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    purchase_id = query.data.split(":", 1)[1]
    telegram_user_id = str(update.effective_user.id)
    from database import get_conn
    db = None
    try:
        db = get_conn()
        purchase = db.execute(
            """SELECT p.status, pay.charge_id FROM star_purchases p
               JOIN telegram_star_payments pay ON pay.purchase_id=p.purchase_id
               WHERE p.purchase_id=? AND p.telegram_user_id=? AND p.product='icebreaker'""",
            (purchase_id, telegram_user_id),
        ).fetchone()
    except Exception as e:
        print(f"[PAYMENT] could not verify refund state for {purchase_id}: {type(e).__name__}")
        await query.answer(
            "Couldn't verify the refund state. Please contact Vibely support before retrying.",
            show_alert=True,
        )
        return
    finally:
        if db:
            db.close()

    if not purchase:
        await query.answer("This purchase can no longer be cancelled.", show_alert=True)
        return
    if purchase[0] == "refund_pending":
        await query.answer(
            "A refund is already being checked. Please contact Vibely support; don't retry it.",
            show_alert=True,
        )
        return
    if purchase[0] != "awaiting_note":
        await query.answer("This purchase can no longer be cancelled.", show_alert=True)
        return

    db = None
    try:
        db = get_conn()
        from routers.payment import claim_star_refund
        if not claim_star_refund(purchase_id, purchase[1], db):
            await query.answer(
                "A refund is already being processed or was recorded. Contact support if it hasn't arrived.",
                show_alert=True,
            )
            return
        db.execute(
            "UPDATE star_purchases SET status='refund_pending' "
            "WHERE purchase_id=? AND status='awaiting_note'",
            (purchase_id,),
        )
        db.commit()
    except Exception as e:
        print(f"[PAYMENT] could not record refund request for {purchase_id}: {type(e).__name__}")
        await query.answer(
            "The refund could not be safely started. Please contact Vibely support; don't retry.",
            show_alert=True,
        )
        return
    finally:
        if db:
            db.close()

    try:
        await ctx.bot.refund_star_payment(
            user_id=int(telegram_user_id),
            telegram_payment_charge_id=purchase[1],
        )
    except Exception as e:
        print(f"[PAYMENT] icebreaker refund failed for {purchase_id}: {type(e).__name__}")
        await query.answer(
            "The refund result couldn't be confirmed. Please contact Vibely support; don't retry it.",
            show_alert=True,
        )
        return

    db = None
    try:
        db = get_conn()
        from routers.payment import finish_star_refund
        finish_star_refund(purchase_id, db)
    except Exception as e:
        print(f"[PAYMENT] refunded icebreaker state could not be saved for {purchase_id}: {type(e).__name__}")
        await query.answer(
            "Telegram accepted the refund, but the app couldn't save its status. "
            "Don't retry; please contact Vibely support.",
            show_alert=True,
        )
        return
    finally:
        if db:
            db.close()
    await query.answer("Payment refunded.")
    sent = await query.message.reply_text("✅ Your 20 Stars have been refunded.")
    await _track_bot_message(ctx, sent.message_id)


async def _process_icebreaker_note(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str):
    telegram_user_id = str(update.effective_user.id)
    from database import get_conn, row_to_user, USER_COLS
    db = get_conn()
    row = db.execute(
        """SELECT purchase_id, target_id, status, note FROM star_purchases
           WHERE telegram_user_id=? AND product='icebreaker'
             AND status IN ('awaiting_note','note_ready')
             AND NOT EXISTS (
                 SELECT 1 FROM telegram_star_refunds r
                 WHERE r.purchase_id=star_purchases.purchase_id
             )
           ORDER BY rowid DESC LIMIT 1""",
        (telegram_user_id,),
    ).fetchone()
    if not row:
        db.close()
        return False
    purchase_id, target_id, status, note = row
    if status == "awaiting_note":
        if not text or len(text) > 100:
            sent = await update.message.reply_text(
                "Please send a note from 1 to 100 characters."
            )
            await _track_bot_message(ctx, sent.message_id)
            db.close()
            return True
        db.execute(
            "UPDATE star_purchases SET note=?, status='note_ready' "
            "WHERE purchase_id=? AND status='awaiting_note'",
            (text, purchase_id),
        )
        db.commit()
        note = text
    db.close()

    user = _get_user(telegram_user_id)
    if not user:
        return True
    db = get_conn()
    target_row = db.execute(
        f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=?",
        (target_id,),
    ).fetchone()
    target = row_to_user(target_row)
    from routers.payment import _target_is_available
    valid_target = bool(target and _target_is_available(db, user.id, "icebreaker", target_id))
    if not valid_target:
        refund = db.execute(
            "SELECT charge_id FROM telegram_star_payments WHERE purchase_id=?",
            (purchase_id,),
        ).fetchone()
        db.close()
        if not refund:
            sent = await update.message.reply_text(
                "That profile is no longer available. Please contact Vibely support for your refund."
            )
        else:
            db = None
            try:
                db = get_conn()
                from routers.payment import claim_star_refund
                refund_claimed = claim_star_refund(purchase_id, refund[0], db)
                if refund_claimed:
                    db.execute(
                        "UPDATE star_purchases SET status='refund_pending' "
                        "WHERE purchase_id=? AND status='note_ready'",
                        (purchase_id,),
                    )
                    db.commit()
            except Exception as e:
                print(f"[PAYMENT] invalid icebreaker refund could not be claimed for {purchase_id}: {type(e).__name__}")
                sent = await update.message.reply_text(
                    "That profile is no longer available. We couldn't safely start the refund. "
                    "Please contact Vibely support; don't retry it."
                )
                await _track_bot_message(ctx, sent.message_id)
                return True
            finally:
                if db:
                    db.close()

            if not refund_claimed:
                sent = await update.message.reply_text(
                    "A refund is already being processed or was recorded. "
                    "Contact Vibely support if it hasn't arrived."
                )
            else:
                try:
                    await ctx.bot.refund_star_payment(
                        user_id=int(telegram_user_id),
                        telegram_payment_charge_id=refund[0],
                    )
                except Exception as e:
                    print(f"[PAYMENT] invalid icebreaker refund result uncertain for {purchase_id}: {type(e).__name__}")
                    sent = await update.message.reply_text(
                        "The refund result couldn't be confirmed. Please contact Vibely support; don't retry it."
                    )
                else:
                    db = None
                    try:
                        db = get_conn()
                        from routers.payment import finish_star_refund
                        finish_star_refund(purchase_id, db)
                    except Exception as e:
                        print(f"[PAYMENT] invalid icebreaker refund state save failed for {purchase_id}: {type(e).__name__}")
                        sent = await update.message.reply_text(
                            "Telegram accepted the refund, but the app couldn't save its status. "
                            "Don't retry; please contact Vibely support."
                        )
                    else:
                        sent = await update.message.reply_text(
                            "That profile is no longer available. Your 20 Stars have been refunded."
                        )
                    finally:
                        if db:
                            db.close()
        await _track_bot_message(ctx, sent.message_id)
        return True
    db.close()

    matched = await _do_like(user, target_id, is_super=True, paid=True, notify=False)
    if matched is None:
        sent = await update.message.reply_text(
            "Your note is saved, but the Super Like could not be confirmed. "
            "Send any message here later to retry; your Stars won't be charged again."
        )
        await _track_bot_message(ctx, sent.message_id)
        return True
    try:
        await _send_liker_profile(
            ctx.bot, target.telegram_id, user, ctx=ctx, note=note
        )
    except Exception as e:
        print(f"[ICEBREAKER] delivery failed for purchase {purchase_id}: {type(e).__name__}")
        sent = await update.message.reply_text(
            "Your note is saved and we couldn't deliver it yet. Please send any message here to retry."
        )
        await _track_bot_message(ctx, sent.message_id)
        return True

    db = get_conn()
    db.execute(
        "UPDATE star_purchases SET status='completed' "
        "WHERE purchase_id=? AND status='note_ready'",
        (purchase_id,),
    )
    db.commit()
    db.close()
    sent = await update.message.reply_text(
        "💌 Your Super Like and note have been sent."
        if not matched else "💌 Your note was sent and you have a new match!"
    )
    await _track_bot_message(ctx, sent.message_id)
    return True


async def cmd_mystery(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Premium only — toggle Mystery Mode for 24h (hides photo in browse).

    The display side lives in _send_next_profile; the old toggle was an
    HTTP-only endpoint that died with the mini app.
    """
    tg_id = str(update.effective_user.id)
    try:
        await update.message.delete()
    except Exception:
        pass
    user = _get_user(tg_id)
    if not user or not user.is_premium:
        sent = await update.message.reply_text("🙈 Mystery Mode is a Premium feature. Use /premium to upgrade!")
        return
    from datetime import datetime as _dt, timedelta
    from database import get_conn
    db = get_conn()
    now = _dt.utcnow()
    current = getattr(user, "mystery_until", "") or ""
    active = False
    try:
        active = bool(current) and _dt.strptime(current, "%Y-%m-%d %H:%M:%S") > now
    except ValueError:
        active = False
    if active:
        db.execute("UPDATE users SET mystery_until='' WHERE id=?", (user.id,))
        msg = "🙈 <b>Mystery Mode OFF.</b>\n\nYour photo is visible in browse again."
    else:
        until = (now + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        db.execute("UPDATE users SET mystery_until=? WHERE id=?", (until, user.id))
        msg = (
            "🙈 <b>Mystery Mode ON for 24 hours!</b>\n\n"
            "Your photo is now hidden in browse — people still see your name, age and bio.\n"
            "Run /mystery again to turn it off."
        )
    db.commit()
    db.close()
    _invalidate_profile_cache(user.id)
    await _cleanup_chat(ctx, update.effective_chat.id)
    sent = await update.message.reply_text(msg, parse_mode="HTML", reply_markup=_main_keyboard())
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def cmd_likes(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Show Premium users all likes and sell single-profile reveals to others."""
    tg_id = str(update.effective_user.id)
    chat_id = update.effective_chat.id
    await _send_chat_action(ctx.bot, chat_id, "typing")
    await _safe_delete_update_message(ctx, chat_id, update.message)
    user = _get_user(tg_id)
    if not user:
        return
    from database import get_conn, row_to_user, USER_COLS
    cols = ", ".join(USER_COLS)
    db = get_conn()
    rows = db.execute(
        """SELECT l.from_user, l.is_super FROM likes l
           JOIN users u ON u.id=l.from_user
           WHERE l.to_user=? AND u.is_approved=1 AND u.is_blocked=0
             AND u.is_rejected=0 AND u.age>=18
             AND NOT EXISTS (
                 SELECT 1 FROM user_blocks b
                 WHERE (b.blocker_id=? AND b.blocked_id=l.from_user)
                    OR (b.blocker_id=l.from_user AND b.blocked_id=?)
             )
           ORDER BY l.is_super DESC, l.id DESC""",
        (user.id, user.id, user.id),
    ).fetchall()
    if not rows:
        db.close()
        await _cleanup_chat(ctx, chat_id)
        sent = await update.message.reply_text(
            "💔 No likes yet — keep browsing with /browse!",
            reply_markup=_main_keyboard(),
        )
        ctx.user_data["last_keyboard_msg_id"] = sent.message_id
        await _track_bot_message(ctx, sent.message_id)
        return

    intro_messages = {
        row[0]: row[1]
        for row in db.execute(
            "SELECT from_user,message FROM intro_messages WHERE to_user=?",
            (user.id,),
        ).fetchall()
    }
    profile_rows = []
    from profile_privacy import can_view_profile_photo
    for from_id, is_super in rows:
        profile_row = db.execute(f"SELECT {cols} FROM users WHERE id=?", (from_id,)).fetchone()
        liker = row_to_user(profile_row)
        if liker:
            if not can_view_profile_photo(
                user.id, liker.id, getattr(liker, "mystery_until", "")
            ):
                liker.photo = ""
                liker.profile_video = ""
            profile_rows.append(
                (liker, bool(is_super), intro_messages.get(from_id))
            )
    unlocked = {
        row[0] for row in db.execute(
            "SELECT liker_id FROM unlocked_likes WHERE user_id=?",
            (user.id,),
        ).fetchall()
    }
    db.close()

    await _cleanup_chat(ctx, chat_id)
    if user.is_premium:
        text = "⭐ <b>Who Liked You</b>\n\n"
        buttons = []
        for liker, is_super, intro in profile_rows[:10]:
            star = " ⭐ SUPER" if is_super else ""
            text += f"• <b>{esc(liker.name)}</b>, {liker.age} — {esc(liker.city) or '-'}{star}\n"
            if intro:
                text += f"  💌 {esc(intro)}\n"
            buttons.append([
                InlineKeyboardButton(
                    f"❤️ Like back — {liker.name}",
                    callback_data=f"like:{liker.id}",
                )
            ])
        markup = InlineKeyboardMarkup(buttons) if buttons else _main_keyboard()
        sent = await ctx.bot.send_message(
            chat_id, text, parse_mode="HTML", reply_markup=markup
        )
        ctx.user_data["last_keyboard_msg_id"] = sent.message_id
        await _track_bot_message(ctx, sent.message_id)
        return

    revealed = [
        (liker, is_super, intro)
        for liker, is_super, intro in profile_rows
        if liker.id in unlocked or intro
    ]
    locked = [
        (liker, is_super)
        for liker, is_super, intro in profile_rows
        if liker.id not in unlocked and not intro
    ]
    for liker, _is_super, intro in revealed:
        await _send_liker_profile(
            ctx.bot,
            chat_id,
            liker,
            ctx,
            note=intro,
            intro=bool(intro),
        )

    if not locked:
        return
    liker, _is_super = locked[0]
    masked_name = f"{liker.name[:1]}•••" if liker.name else "Someone"
    preview = (
        f"💖 <b>{len(profile_rows)} people liked you!</b>\n\n"
        f"👤 <b>{esc(masked_name)}</b>, {liker.age} — {esc(liker.city) or '-'}\n"
        "🔒 Photo and full profile are hidden."
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "🔓 Reveal This Profile — 15 Stars",
            callback_data=f"reveal:{liker.id}",
        )],
        [InlineKeyboardButton("👑 Unlock All with Premium", callback_data="cmd:premium")],
    ])
    sent = await ctx.bot.send_message(
        chat_id, preview, parse_mode="HTML", reply_markup=markup
    )
    ctx.user_data["last_keyboard_msg_id"] = sent.message_id
    await _track_bot_message(ctx, sent.message_id)


async def _send_liker_profile(bot, chat_id, liker, ctx=None, note=None, intro=False):
    intent = {
        "long_term": "Long-term",
        "short_term": "Something casual",
        "new_friends": "New friends",
        "figuring_it_out": "Still figuring it out",
    }.get(getattr(liker, "dating_intent", "long_term"), "Long-term")
    text = (
        f"💖 <b>{esc(liker.name)}, {liker.age}</b> — {esc(liker.city) or '-'}\n\n"
        f"{esc((liker.bio or '')[:350])}\n\n"
        f"✨ Looking for: {intent}"
    )
    if note:
        label = "Short intro" if intro else "Super Like + note"
        text = f"💌 <b>{label}</b>\n\n{esc(note)}\n\n{text}"
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("❤️ Like back", callback_data=f"like:{liker.id}")],
        [InlineKeyboardButton("⚠️ Report", callback_data=f"report:{liker.id}")],
    ])
    try:
        if (
            getattr(liker, "profile_media_type", "photo") == "video"
            and getattr(liker, "profile_video", "")
        ):
            await _send_chat_action(bot, chat_id, "upload_video")
            sent = await bot.send_video(
                chat_id=chat_id,
                video=liker.profile_video,
                caption=text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        elif liker.photo:
            await _send_chat_action(bot, chat_id, "upload_photo")
            sent = await bot.send_photo(
                chat_id=chat_id,
                photo=liker.photo,
                caption=text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        else:
            sent = await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        if ctx:
            await _track_bot_message(ctx, sent.message_id)
    except Exception as e:
        print(f"[BOT] liker profile delivery failed: {type(e).__name__}")
        raise


async def _notify_intro_message(target, liker, message):
    if (
        not target.telegram_id
        or getattr(target, "is_blocked", False)
        or is_known_blocked_recipient(target.telegram_id)
    ):
        return False
    try:
        from database import get_conn
        db = get_conn()
        try:
            blocked = db.execute(
                """SELECT 1 FROM user_blocks
                   WHERE (blocker_id=? AND blocked_id=?)
                      OR (blocker_id=? AND blocked_id=?) LIMIT 1""",
                (target.id, liker.id, liker.id, target.id),
            ).fetchone()
        finally:
            db.close()
    except Exception as exc:
        _ERROR_LOGGER.error(
            "intro recipient block check failed error_type=%s",
            type(exc).__name__,
        )
        return False
    if blocked:
        return False
    from profile_privacy import can_view_profile_photo
    if not can_view_profile_photo(
        target.id,
        liker.id,
        getattr(liker, "mystery_until", ""),
    ):
        liker.photo = ""
        liker.profile_video = ""
    try:
        from main import bot_app
        if not bot_app:
            _ERROR_LOGGER.error("intro notification unavailable bot_not_ready")
            return False
        await _send_liker_profile(
            bot_app.bot,
            target.telegram_id,
            liker,
            note=message,
            intro=True,
        )
        return True
    except Exception as exc:
        if remember_if_forbidden(target.telegram_id, error=exc):
            return False
        _ERROR_LOGGER.error(
            "intro notification failed error_type=%s",
            type(exc).__name__,
        )
        return False


async def cmd_block(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Block a user by Telegram ID or name search — /block <id>"""
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    lang = (user.language if user else _lang(update)) or "en"
    if not user:
        await update.message.reply_text("No profile yet. Use /start to create one.")
        return
    if not ctx.args:
        await update.message.reply_text(
            "Usage: /block <user_id>\n\n"
            "💡 Tip: open /matches and tap the 🚫 Block button to block a match directly."
        )
        return
    try:
        target_id = int(ctx.args[0])
    except ValueError:
        await update.message.reply_text("Invalid user ID.")
        return
    if target_id == user.id:
        await update.message.reply_text("You can't block yourself.")
        return
    from database import get_conn
    db = get_conn()
    db.execute("INSERT OR IGNORE INTO user_blocks (blocker_id, blocked_id) VALUES (?,?)", (user.id, target_id))
    db.execute("DELETE FROM matches WHERE (user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)", (user.id, target_id, target_id, user.id))
    db.commit()
    db.close()
    _invalidate_interaction_cache(user.id, target_id)
    from database import log_audit
    log_audit(tg_id, "block_user", target_id)
    await update.message.reply_text("🚫 User blocked. They can no longer see your profile or message you.")


async def cmd_filters(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Set age/distance filters — /filters <min_age> <max_age> <max_distance_km>"""
    tg_id = str(update.effective_user.id)
    try:
        await update.message.delete()
    except Exception:
        pass
    user = _get_user(tg_id)
    lang = (user.language if user else _lang(update)) or "en"
    if not user:
        await update.message.reply_text("No profile yet. Use /start to create one.")
        return
    if not ctx.args:
        from database import get_conn
        db = get_conn()
        row = db.execute("SELECT min_age, max_age, max_distance FROM users WHERE id=?", (user.id,)).fetchone()
        db.close()
        ma, xa, md = (row if row else (0, 0, 0))
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("18-25", callback_data="filter:18:25:0"),
                InlineKeyboardButton("25-35", callback_data="filter:25:35:0"),
                InlineKeyboardButton("35-50", callback_data="filter:35:50:0"),
            ],
            [
                InlineKeyboardButton("Within 10 km", callback_data="filter:0:0:10"),
                InlineKeyboardButton("Within 50 km", callback_data="filter:0:0:50"),
                InlineKeyboardButton("Within 100 km", callback_data="filter:0:0:100"),
            ],
            [InlineKeyboardButton("✖️ Clear Filters", callback_data="filter:0:0:0")],
        ])
        await _cleanup_chat(ctx, update.effective_chat.id)
        sent = await update.message.reply_text(
            f"🎯 <b>Your Filters</b>\n\n"
            f"Min age: {ma or 'any'}\n"
            f"Max age: {xa or 'any'}\n"
            f"Max distance: {md or 'any'} km\n\n"
            f"Or type: /filters <min> <max> <km>\nExample: /filters 20 35 50",
            parse_mode="HTML",
            reply_markup=keyboard,
        )
        ctx.user_data["last_keyboard_msg_id"] = sent.message_id
        await _track_bot_message(ctx, sent.message_id)
        return
    if len(ctx.args) > 3:
        await update.message.reply_text(
            "Usage: /filters <min_age> <max_age> <max_distance_km>"
        )
        return
    try:
        min_age, max_age, max_distance = parse_discovery_filters(
            ctx.args[0],
            ctx.args[1] if len(ctx.args) > 1 else 0,
            ctx.args[2] if len(ctx.args) > 2 else 0,
        )
    except ValueError as exc:
        await update.message.reply_text(
            f"{exc}\nUse 0 for any age/distance; age filters must be 18+."
        )
        return
    from database import get_conn
    db = get_conn()
    db.execute("UPDATE users SET min_age=?, max_age=?, max_distance=? WHERE id=?", (min_age, max_age, max_distance, user.id))
    db.commit()
    db.close()
    _invalidate_filter_cache(user.id)
    await update.message.reply_text(
        f"✅ Filters updated!\n\nMin age: {min_age or 'any'}\nMax age: {max_age or 'any'}\nMax distance: {max_distance or 'any'} km",
        parse_mode="HTML"
    )


async def cmd_edit_profile(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Re-enter setup to edit profile while preserving approval status."""
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    lang = (user.language if user else _lang(update)) or "en"
    if not user:
        await update.message.reply_text("No profile yet. Use /start to create one.")
        return
    await _cleanup_chat(ctx, update.effective_chat.id)
    # Mark that this is an edit session so setup_photo preserves approval.
    _save_setup_data(tg_id, data={"_edit_mode": True})
    m = await update.message.reply_text(
        "✏️ <b>Edit Profile</b>\n\nWhat would you like to change?\n\n"
        "Send your new <b>name</b> (or type /cancel to abort):",
        parse_mode="HTML"
    )
    _save_setup_data(tg_id, msg_id=m.message_id)
    await _track_bot_message(ctx, m.message_id)
    return SETUP_NAME


# ── Callbacks ─────────────────────────────────────────────────────────────────

async def cb_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Dispatch /help and /start inline buttons (cmd:<name>) to commands."""
    query = update.callback_query
    await query.answer()
    cmd = query.data.split(":")[1] if ":" in query.data else ""
    handlers = {
        "profile": cmd_profile, "browse": cmd_browse, "matches": cmd_matches,
        "stats": cmd_stats, "premium": cmd_premium, "share": cmd_share,
        "language": cmd_language, "boost": cmd_boost, "block": cmd_block,
        "filters": cmd_filters, "editprofile": cmd_edit_profile,
        "delete": cmd_delete, "confirmdelete": cmd_confirm_delete,
        "about": cmd_about, "help": cmd_help,
        "mystery": cmd_mystery, "likes": cmd_likes,
    }
    handler = handlers.get(cmd)
    if not handler:
        return
    fake_update = Update.de_json(
        {"update_id": update.update_id, "message": {
            "message_id": query.message.message_id,
            "date": int(__import__("time").time()),
            "chat": {"id": query.message.chat_id, "type": "private"},
            "from": {
                "id": update.effective_user.id,
                "is_bot": False,
                "first_name": update.effective_user.first_name or "User",
            },
            "text": f"/{cmd}",
        }},
        ctx.bot,
    )
    await handler(fake_update, ctx)


async def cb_chat_match(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Tapping 'Chat with X' from matches list — inform user to just send a message."""
    query = update.callback_query
    await query.answer()
    await _send_chat_action(
        ctx.bot, update.effective_chat.id, "typing"
    )
    match_id = int(query.data.split(":")[1])
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    if not user:
        return
    from database import get_conn, row_to_user, USER_COLS
    db = get_conn()
    cols = ", ".join(USER_COLS)
    match = db.execute(
        "SELECT user1_id, user2_id FROM matches WHERE id=? AND (user1_id=? OR user2_id=?)",
        (match_id, user.id, user.id)
    ).fetchone()
    if not match:
        db.close()
        await query.answer("Match not found.", show_alert=True)
        return
    other_id = match[1] if match[0] == user.id else match[0]
    other = row_to_user(db.execute(f"SELECT {cols} FROM users WHERE id=?", (other_id,)).fetchone())
    db.close()
    if not other:
        return
    # Pin this match as the message target: forward_message would otherwise
    # always route to the MOST RECENT active session, so with multiple matches
    # "Chat with X" would send messages to the wrong person.
    ctx.user_data["chat_target_tg"] = other.telegram_id
    sent = await query.message.reply_text(
        f"💬 <b>Chatting with {esc(other.name)}</b>\n\n"
        f"Just send your message here and it will be forwarded to {esc(other.name)}!",
        parse_mode="HTML",
        reply_markup=_main_keyboard(),
    )
    await _track_bot_message(ctx, sent.message_id)


async def cb_chat_feedback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    _, signal, session_value = query.data.split(":", 2)
    user = _get_user(str(update.effective_user.id))
    if not user:
        await query.answer("Please restart Vibely to continue.", show_alert=True)
        return
    lang = user.language or _lang(update)
    await query.answer(s(lang, "chat_feedback_processing"))

    from database import get_conn
    from routers.chat import process_chat_feedback
    db = get_conn()
    try:
        result = await process_chat_feedback(
            db,
            int(session_value),
            str(update.effective_user.id),
            signal,
            f"chat-feedback:{query.id}",
        )
    except Exception as exc:
        _ERROR_LOGGER.error(
            "chat feedback save unavailable error_type=%s",
            type(exc).__name__,
        )
        result = {"status": "unavailable"}
    finally:
        db.close()

    response_key = {
        "applied": "chat_feedback_saved",
        "duplicate": "chat_feedback_saved",
        "cooldown": "chat_feedback_cooldown",
        "rate_limited": "chat_feedback_rate_limited",
        "inactive": "chat_feedback_inactive",
        "forbidden": "chat_feedback_inactive",
        "invalid": "chat_feedback_inactive",
        "unavailable": "trust_unavailable",
    }.get(result["status"], "trust_unavailable")
    try:
        await ctx.bot.send_message(
            chat_id=query.message.chat_id,
            text=s(lang, response_key),
        )
    except Exception as exc:
        _ERROR_LOGGER.error(
            "chat feedback response unavailable error_type=%s",
            type(exc).__name__,
        )
    if result["status"] in {
        "applied", "duplicate", "cooldown", "rate_limited", "inactive",
    }:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception as exc:
            _ERROR_LOGGER.error(
                "chat feedback buttons cleanup unavailable error_type=%s",
                type(exc).__name__,
            )


async def cb_unmatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("💔 Unmatched")
    match_id = int(query.data.split(":")[1])
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    if not user:
        return
    from database import get_conn
    db = get_conn()
    match = db.execute(
        "SELECT user1_id, user2_id FROM matches WHERE id=? AND (user1_id=? OR user2_id=?)",
        (match_id, user.id, user.id),
    ).fetchone()
    if match:
        other_id = match[1] if match[0] == user.id else match[0]
        db.execute(
            "DELETE FROM matches WHERE id=? AND (user1_id=? OR user2_id=?)",
            (match_id, user.id, user.id),
        )
        # Close only the chat sessions of THIS pair — not the user's other chats.
        db.execute(
            "UPDATE chat_sessions SET is_active=0 WHERE "
            "((user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)) AND is_active=1",
            (user.id, other_id, other_id, user.id),
        )
    db.commit()
    db.close()
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    sent = await query.message.reply_text(
        "✅ Unmatched. They can no longer message you.",
        reply_markup=_main_keyboard()
    )
    await _track_bot_message(ctx, sent.message_id)


async def cb_block_user(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """🚫 Block button from the matches list — block + unmatch + close chat."""
    query = update.callback_query
    await query.answer("🚫 Blocked")
    target_id = int(query.data.split(":")[1])
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    if not user or target_id == user.id:
        return
    from database import get_conn, log_audit
    db = get_conn()
    db.execute("INSERT OR IGNORE INTO user_blocks (blocker_id, blocked_id) VALUES (?,?)", (user.id, target_id))
    db.execute(
        "DELETE FROM matches WHERE (user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)",
        (user.id, target_id, target_id, user.id),
    )
    db.execute(
        "UPDATE chat_sessions SET is_active=0 WHERE "
        "((user1_id=? AND user2_id=?) OR (user1_id=? AND user2_id=?)) AND is_active=1",
        (user.id, target_id, target_id, user.id),
    )
    db.commit()
    db.close()
    _invalidate_interaction_cache(user.id, target_id)
    log_audit(tg_id, "block_user", target_id)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    sent = await query.message.reply_text(
        "🚫 User blocked. They can no longer see your profile or message you.",
        reply_markup=_main_keyboard(),
    )
    await _track_bot_message(ctx, sent.message_id)


async def cb_buy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    plan = query.data.split(":")[1]
    from routers.payment import PLANS
    if plan not in PLANS:
        await query.answer("Invalid Premium plan.", show_alert=True)
        return
    p = PLANS[plan]
    await _cleanup_chat(ctx, update.effective_chat.id)
    try:
        from routers.payment import send_star_invoice
        await send_star_invoice(
            str(update.effective_user.id),
            p["title"],
            f"premium_{plan}",
            p["stars"],
            bot=ctx.bot,
        )
        await query.answer()
    except ValueError as e:
        await query.answer(str(e), show_alert=True)
    except Exception as e:
        print(f"[BOT] send_invoice failed: {type(e).__name__}")
        await query.answer("Payment is temporarily unavailable. Please try again.", show_alert=True)


async def cb_filter(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /filters quick-pick buttons (filter:min:max:km)."""
    query = update.callback_query
    parts = (query.data or "").split(":")
    if (
        len(parts) != 4
        or any(not part.isascii() or not part.isdigit() for part in parts[1:])
    ):
        await query.answer("Invalid filter selection.", show_alert=True)
        return
    _, min_age, max_age, max_distance = parts
    try:
        min_age_value, max_age_value, max_distance_value = (
            parse_discovery_filters(min_age, max_age, max_distance)
        )
    except ValueError:
        await query.answer(
            "Invalid filters. Ages must be 18+; distance must be 0-500 km.",
            show_alert=True,
        )
        return
    tg_id = str(update.effective_user.id)
    user = _get_user(tg_id)
    if not user:
        await query.answer("Profile unavailable.", show_alert=True)
        return
    await query.answer()
    from database import get_conn
    db = get_conn()
    db.execute(
        "UPDATE users SET min_age=?, max_age=?, max_distance=? WHERE id=?",
        (min_age_value, max_age_value, max_distance_value, user.id),
    )
    db.commit()
    db.close()
    _invalidate_filter_cache(user.id)
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(
        f"✅ Filters updated!\n\n"
        f"Min age: {min_age_value or 'any'}\n"
        f"Max age: {max_age_value or 'any'}\n"
        f"Max distance: {max_distance_value or 'any'} km",
        parse_mode="HTML",
        reply_markup=_main_keyboard(),
    )


async def cb_vibe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    parts = query.data.split(":")
    if len(parts) == 3:
        await query.answer(
            "This vibe question expired. Please open the latest one.",
            show_alert=True,
        )
        return
    await query.answer()
    if len(parts) != 5:
        return
    try:
        match_id = int(parts[1])
        if match_id <= 0:
            return
    except (TypeError, ValueError):
        return
    request_data = {"answer": parts[-1]}
    if len(parts) == 5:
        compact_date, concept_id = parts[2], parts[3]
        if (
            len(compact_date) != 8
            or not compact_date.isdigit()
            or not concept_id
            or len(concept_id) > 40
        ):
            return
        request_data.update({
            "question_date": (
                f"{compact_date[:4]}-{compact_date[4:6]}-{compact_date[6:]}"
            ),
            "concept_id": concept_id,
        })
    if request_data["answer"] not in {"a", "b"}:
        return
    tg_id = str(update.effective_user.id)
    from database import get_conn, row_to_user, USER_COLS
    db = get_conn()
    cols = ", ".join(USER_COLS)
    user = row_to_user(db.execute(f"SELECT {cols} FROM users WHERE telegram_id=?", (tg_id,)).fetchone())
    db.close()
    if not user:
        return
    from routers.vibe import submit_vibe_answer
    vibe_db = get_conn()
    try:
        result = await submit_vibe_answer(
            match_id,
            request_data,
            db=vibe_db,
            current_user=user,
        )
    finally:
        vibe_db.close()
    await query.edit_message_reply_markup(reply_markup=None)
    try:
        import json as _json
        body = _json.loads(result.body) if hasattr(result, "body") else {}
        if body.get("error"):
            sent = await query.message.reply_text("⚠️ Couldn't record your answer — please try again.")
            await _track_bot_message(ctx, sent.message_id)
        elif body.get("already_answered"):
            sent = await query.message.reply_text("✅ You already answered this vibe check!")
            await _track_bot_message(ctx, sent.message_id)
        elif body.get("waiting"):
            sent = await query.message.reply_text("✅ Answer recorded! Waiting for your match...")
            await _track_bot_message(ctx, sent.message_id)
        elif "matched_vibe" in body:
            compat = body.get("compatibility") or {}
            extra = ""
            if compat.get("percent") is not None:
                extra = (
                    f"\n\n💞 Vibe compatibility: <b>{compat['percent']}%</b> "
                    f"({compat['matched']} of {compat['asked']} matched)"
                )
            if body["matched_vibe"]:
                sent = await query.message.reply_text(
                    f"✨ Vibe Match! You both chose: <b>{body.get('my_choice', '')}</b> 💕{extra}",
                    parse_mode="HTML"
                )
                await _track_bot_message(ctx, sent.message_id)
            else:
                sent = await query.message.reply_text(
                    f"🎭 You: <b>{body.get('my_choice', '')}</b> | Match: <b>{body.get('other_choice', '')}</b>{extra}",
                    parse_mode="HTML"
                )
                await _track_bot_message(ctx, sent.message_id)
    except Exception:
        sent = await query.message.reply_text("✅ Answer recorded!")
        await _track_bot_message(ctx, sent.message_id)


async def cb_language(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = query.data.split(":")[1]
    if lang not in {code for _, code in LANGUAGE_OPTIONS}:
        await query.edit_message_text("Please choose a language from the list.")
        return
    tg_id = str(update.effective_user.id)
    from database import get_conn
    db = get_conn()
    db.execute("UPDATE users SET language=? WHERE telegram_id=?", (lang, tg_id))
    db.commit()
    db.close()
    await query.edit_message_text(s(lang, "language_changed"), parse_mode="HTML")


# ── Payments ──────────────────────────────────────────────────────────────────

async def pre_checkout(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query
    from database import get_conn
    from routers.payment import validate_star_checkout
    db = get_conn()
    try:
        purchase = validate_star_checkout(
            query.invoice_payload,
            query.from_user.id,
            query.currency,
            query.total_amount,
            db,
        )
    except Exception as e:
        print(f"[PAYMENT] pre-checkout validation failed: {type(e).__name__}")
        purchase = None
    finally:
        db.close()
    if not purchase:
        await query.answer(
            ok=False,
            error_message="This purchase is no longer available. Please start again.",
        )
        return
    await query.answer(ok=True)


async def successful_payment(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    payment = update.message.successful_payment
    from database import get_conn
    from routers.payment import (
        handle_successful_payment,
        normalize_legacy_premium_payment,
    )
    db = None
    purchase = None
    already_recorded = False
    try:
        db = get_conn()
        payload = payment.invoice_payload or ""
        if payload.startswith("premium:"):
            payload = normalize_legacy_premium_payment(
                payload,
                tg_id,
                payment.telegram_payment_charge_id,
                payment.currency,
                payment.total_amount,
                db,
            )
        purchase = handle_successful_payment(
            tg_id,
            payload,
            payment.telegram_payment_charge_id,
            payment.currency,
            payment.total_amount,
            db,
        )
        if not purchase:
            row = db.execute(
                "SELECT telegram_user_id FROM telegram_star_payments WHERE charge_id=?",
                (payment.telegram_payment_charge_id,),
            ).fetchone()
            already_recorded = bool(row and row[0] == tg_id)
    except Exception as e:
        print(f"[PAYMENT] could not process successful payment from {tg_id}: {type(e).__name__}")
        sent = await update.message.reply_text(
            "Telegram confirmed your payment, but Vibely couldn't finish verifying it. "
            "Please don't pay again; contact Vibely support if it isn't activated shortly."
        )
        await _track_bot_message(ctx, sent.message_id)
        return
    finally:
        if db:
            db.close()
    if not purchase:
        if already_recorded:
            message = (
                "This payment was already recorded. It won't be applied a second time; "
                "you don't need to pay again."
            )
        else:
            print(f"[PAYMENT] ignored invalid or untracked payment from {tg_id}")
            message = (
                "We couldn't verify this payment. Please don't pay again; "
                "contact Vibely support so we can check it."
            )
        sent = await update.message.reply_text(message)
        await _track_bot_message(ctx, sent.message_id)
        return

    if purchase["status"] == "refund_pending":
        unavailable_item = (
            "skipped profile" if purchase["product"] == "rewind_last" else "chat"
        )
        if not purchase.get("refund_claimed"):
            sent = await update.message.reply_text(
                "Your payment was received, but a refund is already being handled. "
                "Please contact Vibely support; don't pay again."
            )
            await _track_bot_message(ctx, sent.message_id)
            return
        try:
            await ctx.bot.refund_star_payment(
                user_id=update.effective_user.id,
                telegram_payment_charge_id=payment.telegram_payment_charge_id,
            )
        except Exception as e:
            print(f"[PAYMENT] unavailable purchase refund result uncertain: {type(e).__name__}")
            sent = await update.message.reply_text(
                f"The {unavailable_item} wasn't available and the refund result couldn't be confirmed. "
                "Please contact Vibely support; don't retry the payment."
            )
        else:
            db = None
            try:
                db = get_conn()
                from routers.payment import finish_star_refund
                finish_star_refund(purchase["purchase_id"], db)
            except Exception as e:
                print(f"[PAYMENT] unavailable purchase refund state save failed: {type(e).__name__}")
                sent = await update.message.reply_text(
                    f"The {unavailable_item} wasn't available. Telegram accepted the refund, but the app "
                    "couldn't save it. Please contact Vibely support; don't retry."
                )
            else:
                sent = await update.message.reply_text(
                    f"That {unavailable_item} is no longer available. Your Stars have been refunded."
                )
            finally:
                if db:
                    db.close()
        await _track_bot_message(ctx, sent.message_id)
        return

    await _cleanup_chat(ctx, update.effective_chat.id)
    product = purchase["product"]
    if product.startswith("premium_"):
        user = _get_user(tg_id)
        lang = (user.language if user else "en") or "en"
        premium_until = user.premium_until[:10] if user and user.premium_until else "-"
        sent = await update.message.reply_text(
            s(lang, "premium_activated", date=premium_until),
            parse_mode="HTML",
        )
        await _track_bot_message(ctx, sent.message_id)
    elif product == "boost_30m":
        sent = await update.message.reply_text(
            f"⚡ Your 30-minute Boost is active until {purchase['boost_expires_at']}."
        )
        await _track_bot_message(ctx, sent.message_id)
    elif product == "chat_extend_30m":
        sent = await update.message.reply_text(
            f"⏳ Your shared chat has 30 more minutes, until {purchase['chat_expires_at']}."
        )
        await _track_bot_message(ctx, sent.message_id)
        partner_ids = purchase.get("chat_members", ())
        for partner_id in partner_ids:
            if partner_id and str(partner_id) != tg_id:
                try:
                    await ctx.bot.send_message(
                        chat_id=partner_id,
                        text="⏳ The other participant extended the shared chat by 30 minutes.",
                    )
                except Exception as e:
                    print(f"[CHAT EXTEND] partner notification failed: {type(e).__name__}")
    elif product == "chat_unlimited":
        sent = await update.message.reply_text(
            "♾️ Unlimited time is now unlocked for this chat."
        )
        await _track_bot_message(ctx, sent.message_id)
        partner_ids = purchase.get("chat_members", ())
        for partner_id in partner_ids:
            if partner_id and str(partner_id) != tg_id:
                try:
                    await ctx.bot.send_message(
                        chat_id=partner_id,
                        text="♾️ The other participant unlocked unlimited time for this chat.",
                    )
                except Exception as e:
                    print(f"[CHAT EXTEND] partner notification failed: {type(e).__name__}")
    elif product == "reveal_like":
        from database import USER_COLS, row_to_user
        db = get_conn()
        try:
            target_row = db.execute(
                f"SELECT {', '.join(USER_COLS)} FROM users WHERE id=?",
                (purchase["target_id"],),
            ).fetchone()
            target = row_to_user(target_row)
            blocked = db.execute(
                "SELECT 1 FROM user_blocks WHERE (blocker_id=? AND blocked_id=?) "
                "OR (blocker_id=? AND blocked_id=?)",
                (purchase["user_id"], purchase["target_id"], purchase["target_id"], purchase["user_id"]),
            ).fetchone()
            still_likes = db.execute(
                "SELECT 1 FROM likes WHERE from_user=? AND to_user=?",
                (purchase["target_id"], purchase["user_id"]),
            ).fetchone()
        finally:
            db.close()
        if (
            target
            and target.is_approved
            and not target.is_blocked
            and not target.is_rejected
            and target.age >= 18
            and not blocked
            and still_likes
        ):
            await _send_liker_profile(ctx.bot, update.effective_chat.id, target, ctx)
        else:
            purchase_id = purchase["purchase_id"]
            db = None
            try:
                db = get_conn()
                charge = db.execute(
                    "SELECT charge_id FROM telegram_star_payments WHERE purchase_id=?",
                    (purchase_id,),
                ).fetchone()
                if charge:
                    from routers.payment import claim_star_refund
                    claimed = claim_star_refund(purchase_id, charge[0], db)
                    if claimed:
                        db.execute(
                            "UPDATE star_purchases SET status='refund_pending' "
                            "WHERE purchase_id=? AND status='completed'",
                            (purchase_id,),
                        )
                        db.execute(
                            "DELETE FROM unlocked_likes WHERE purchase_id=?",
                            (purchase_id,),
                        )
                        db.commit()
            except Exception as e:
                print(f"[PAYMENT] reveal refund could not be safely started for {purchase_id}: {type(e).__name__}")
                sent = await update.message.reply_text(
                    "That profile is unavailable. We couldn't safely start its refund. "
                    "Please contact Vibely support; don't retry the purchase."
                )
                await _track_bot_message(ctx, sent.message_id)
                return
            finally:
                if db:
                    db.close()

            if not charge:
                sent = await update.message.reply_text(
                    "That profile is unavailable. Please contact Vibely support about your payment."
                )
            elif not claimed:
                sent = await update.message.reply_text(
                    "A refund is already being processed or was recorded. "
                    "Contact support if it hasn't arrived."
                )
            else:
                try:
                    await ctx.bot.refund_star_payment(
                        user_id=update.effective_user.id,
                        telegram_payment_charge_id=charge[0],
                    )
                except Exception as e:
                    print(f"[PAYMENT] reveal refund result uncertain for {purchase_id}: {type(e).__name__}")
                    sent = await update.message.reply_text(
                        "The refund result couldn't be confirmed. Please contact Vibely support; don't retry it."
                    )
                else:
                    db = None
                    try:
                        db = get_conn()
                        from routers.payment import finish_star_refund
                        finish_star_refund(purchase_id, db)
                    except Exception as e:
                        print(f"[PAYMENT] reveal refund state save failed for {purchase_id}: {type(e).__name__}")
                        sent = await update.message.reply_text(
                            "Telegram accepted the refund, but the app couldn't save its status. "
                            "Don't retry; please contact Vibely support."
                        )
                    else:
                        sent = await update.message.reply_text(
                            "That profile is no longer available. Your 15 Stars have been refunded."
                        )
                    finally:
                        if db:
                            db.close()
            await _track_bot_message(ctx, sent.message_id)
    elif product == "rewind_last":
        user = _get_user(tg_id)
        if user:
            _invalidate_interaction_cache(user.id, purchase["target_id"])
            await _send_next_profile(
                update.message,
                user,
                ctx,
                force_profile_id=purchase["target_id"],
            )
        else:
            sent = await update.message.reply_text("Your profile could not be loaded. Please try /browse.")
            await _track_bot_message(ctx, sent.message_id)
    elif product == "icebreaker":
        purchase_id = purchase["purchase_id"]
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "Cancel and refund 20 Stars",
                callback_data=f"icebreaker_cancel:{purchase_id}",
            )
        ]])
        sent = await update.message.reply_text(
            "💌 Send your Super Like note (1–100 characters).",
            reply_markup=keyboard,
        )
        await _track_bot_message(ctx, sent.message_id)
    else:
        print(f"[PAYMENT] unhandled product {product!r} for {purchase['purchase_id']}")


# ── Message forwarding ────────────────────────────────────────────────────────

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg_id = str(update.effective_user.id)
    text = (update.message.text or "").strip()
    if await _process_intro_message(update, ctx, text):
        return
    if await _process_icebreaker_note(update, ctx, text):
        return

    # ── Persistent reply keyboard taps ──
    # Telegram sends the button text as a normal message — route it to the
    # matching command so tapping "🔍 Browse" behaves like /browse.
    button_map = {
        "🔍 Browse": "browse",
        "💕 Matches": "matches",
        "👤 Profile": "profile",
        "📊 Stats": "stats",
        "👑 Premium": "premium",
        "📖 Commands": "help",
        "🌐 Language": "language",
        "🚀 Boost": "boost",
        "🎯 Filters": "filters",
        "✏️ Edit": "editprofile",
        "🚫 Block": "block",
        "🗑 Delete": "delete",
    }
    if text in button_map:
        cmd = button_map[text]
        handlers = {
            "browse": cmd_browse, "matches": cmd_matches, "profile": cmd_profile,
            "stats": cmd_stats, "premium": cmd_premium, "help": cmd_help,
            "language": cmd_language, "boost": cmd_boost, "filters": cmd_filters,
            "editprofile": cmd_edit_profile, "delete": cmd_delete, "block": cmd_block,
        }
        handler = handlers.get(cmd)
        if handler:
            # Delete the keyboard button tap message so chat stays clean
            try:
                await update.message.delete()
            except Exception:
                pass
            fake_update = Update.de_json(
                {"update_id": update.update_id, "message": {
                    "message_id": update.message.message_id,
                    "date": int(__import__("time").time()),
                    "chat": {"id": update.message.chat_id, "type": "private"},
                    "from": {
                        "id": update.effective_user.id,
                        "is_bot": False,
                        "first_name": update.effective_user.first_name or "User",
                    },
                    "text": f"/{cmd}",
                }},
                ctx.bot,
            )
            await handler(fake_update, ctx)
            return

    from database import get_conn
    db = get_conn()
    from routers.chat import forward_message

    # Throttle chat forwarding — without this a user can flood their match
    # (and Telegram's API) with unlimited messages per minute.
    if not ratelimit.allow(f"msg:{tg_id}", 25, 60):
        db.close()
        sent = await update.message.reply_text("⏳ You're sending messages too fast. Please slow down a little!")
        await _track_bot_message(ctx, sent.message_id)
        return
    forwarded = await forward_message(
        tg_id, text, db, preferred_tg=ctx.user_data.get("chat_target_tg")
    )
    db.close()
    if forwarded == "loop_paused":
        return
    if forwarded == "recipient_unreachable":
        sent = await update.message.reply_text(
            "⚠️ Telegram couldn't deliver your message to this match. "
            "Your chat is still open, but the message wasn't sent."
        )
        await _track_bot_message(ctx, sent.message_id)
        return
    if not forwarded:
        await _cleanup_chat(ctx, update.effective_chat.id)
        sent = await update.message.reply_text(
            "💬 No active chat.\n\nUse /matches to see your matches and start chatting!"
        )
        await _track_bot_message(ctx, sent.message_id)


# ── Notify helpers ────────────────────────────────────────────────────────────

async def notify_like(bot, target, liker, premium: bool, is_super: bool = False):
    """Notify users about likes while honoring the Premium visibility rules."""
    if (
        not target.telegram_id
        or getattr(target, "is_blocked", False)
        or is_known_blocked_recipient(target.telegram_id)
    ):
        return
    lang = (target.language or "en") or "en"
    name = liker.name or "Someone"
    age = liker.age or "-"
    city = liker.city or "-"
    bio = (liker.bio or "")[:120]
    # NOTE: read the is_super PARAMETER — liker._is_super_like was never set
    # anywhere, so the ⭐ mark never rendered and super likes looked identical
    # to normal likes in the notification.
    if is_super:
        if premium:
            text = (
                f"⭐ <b>SUPER LIKE!</b>\n\n"
                f"<b>{esc(name)}, {age}</b> 📍 {esc(city)} super liked your profile!\n\n"
                f"{esc(bio)}\n\n"
                f"They liked you FIRST — open the app and match instantly!"
            )
        else:
            text = (
                f"⭐ <b>SUPER LIKE!</b>\n\n"
                f"<b>{esc(name)}</b> super liked your profile!\n\n"
                f"{esc(bio)}\n"
                f"📍 {esc(city)}\n\n"
                f"🔒 <i>See who and reply — upgrade to Premium.</i>"
            )
    elif premium:
        text = (
            f"🔔 <b>{esc(name)}, {age}</b> 📍 {esc(city)} just liked you!\n\n"
            f"{esc(bio)}\n\n"
            f"Open the app to see who and reply!"
        )
    else:
        text = (
            f"🔔 <b>{esc(name)}</b> just liked you!\n\n"
            f"{esc(bio)}\n"
            f"📍 {esc(city)}\n\n"
            f"🔒 <i>See who and reply — upgrade to Premium.</i>"
        )
    try:
        await bot.send_message(
            chat_id=target.telegram_id,
            text=text,
            parse_mode="HTML",
        )
    except Exception as e:
        if remember_if_forbidden(target.telegram_id, error=e):
            return
        _ERROR_LOGGER.error(
            "like notification failed error_type=%s",
            type(e).__name__,
        )


async def notify_match(bot, user, matched_with):
    if (
        not user.telegram_id
        or getattr(user, "is_blocked", False)
        or is_known_blocked_recipient(user.telegram_id)
    ):
        return
    lang = user.language or "en"
    text = s(lang, "match_notify", name=esc(matched_with.name))
    try:
        await bot.send_message(
            chat_id=user.telegram_id,
            text=text,
            parse_mode="HTML",
            reply_markup=_match_action_keyboard(),
        )
    except Exception as e:
        if remember_if_forbidden(user.telegram_id, error=e):
            return
        _ERROR_LOGGER.error(
            "match notification failed error_type=%s",
            type(e).__name__,
        )


# ── Referral ──────────────────────────────────────────────────────────────────

async def _handle_referral(new_tg_id: str, referrer_tg_id: str, bot=None):
    """Referral handling.

    Everyone: every 3 completed signups via the link = +10 bonus swipes.
    Admin-gifted users additionally earn premium automatically: when their
    link brings 3 users, they get the SAME number of days the admin gifted
    them (stored in referral_reward_days). Offer amount is admin-controlled.
    """
    if new_tg_id == referrer_tg_id:
        return
    from database import get_conn
    db = get_conn()
    try:
        new_user = _get_user(new_tg_id)
        referrer = _get_user(referrer_tg_id)
        if not new_user or not referrer:
            return
        existing = db.execute(
            "SELECT id FROM referrals WHERE referred_id=?", (new_user.id,)
        ).fetchone()
        if existing:
            return
        db.execute(
            "INSERT INTO referrals (referrer_id, referred_id) VALUES (?,?)",
            (referrer.id, new_user.id)
        )
        db.commit()
        count = db.execute(
            "SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (referrer.id,)
        ).fetchone()[0]
        db.execute("UPDATE users SET referral_count=? WHERE id=?", (count, referrer.id))
        rewarded = False
        reward_days = 0
        until = ""
        if count % 3 == 0:
            db.execute(
                """UPDATE users SET swipe_bonus_remaining=
                   COALESCE(swipe_bonus_remaining,0)+10 WHERE id=?""",
                (referrer.id,),
            )
            rrow = db.execute(
                "SELECT referral_reward_days FROM users WHERE id=?", (referrer.id,)
            ).fetchone()
            reward_days = (rrow[0] if rrow and rrow[0] else 0)
            if reward_days > 0:
                from datetime import datetime as _dt, timedelta
                base = _dt.utcnow()
                prow = db.execute(
                    "SELECT premium_until FROM users WHERE id=?", (referrer.id,)
                ).fetchone()
                if prow and prow[0]:
                    try:
                        ex = _dt.strptime(prow[0], "%Y-%m-%d %H:%M:%S")
                        if ex > base:
                            base = ex
                    except (ValueError, TypeError):
                        pass
                until = (base + timedelta(days=reward_days)).strftime("%Y-%m-%d %H:%M:%S")
                db.execute(
                    "UPDATE users SET is_premium=1, premium_until=?, super_likes_left=999999, "
                    "daily_swipes=999999 WHERE id=?",
                    (until, referrer.id),
                )
                # One-time offer: consume it so it can never fire again.
                # (Admin re-gifting later creates a fresh offer.)
                db.execute(
                    "UPDATE users SET referral_reward_days=0 WHERE id=?",
                    (referrer.id,),
                )
                rewarded = True
        db.commit()
        if rewarded and bot and referrer.telegram_id:
            rlang = getattr(referrer, "language", "en") or "en"
            try:
                await bot.send_message(
                    chat_id=referrer.telegram_id,
                    text=s(rlang, "referral_activated", days=reward_days, date=until[:10]),
                    parse_mode="HTML",
                )
            except Exception as e:
                print(f"[BOT] referral reward notify failed: {type(e).__name__}")
    except Exception as e:
        print(f"[BOT] referral failed: {type(e).__name__}")
    finally:
        try:
            db.close()
        except Exception:
            pass
