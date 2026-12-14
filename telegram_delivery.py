import threading
import time
from collections import OrderedDict


_BLOCKED_RECIPIENT_TTL_SECONDS = 30 * 24 * 60 * 60
_BLOCKED_RECIPIENT_LIMIT = 5000
_blocked_recipients = OrderedDict()
_blocked_recipients_lock = threading.Lock()


def _recipient_key(chat_id):
    if chat_id is None:
        return ""
    return str(chat_id).strip()


def is_known_blocked_recipient(chat_id):
    key = _recipient_key(chat_id)
    if not key:
        return False
    now = time.monotonic()
    with _blocked_recipients_lock:
        expiry = _blocked_recipients.get(key)
        if expiry is None:
            return False
        if expiry <= now:
            del _blocked_recipients[key]
            return False
        return True


def remember_blocked_recipient(chat_id):
    key = _recipient_key(chat_id)
    if not key:
        return
    now = time.monotonic()
    with _blocked_recipients_lock:
        while _blocked_recipients:
            oldest_key, expiry = next(iter(_blocked_recipients.items()))
            if expiry > now:
                break
            del _blocked_recipients[oldest_key]
        _blocked_recipients.pop(key, None)
        _blocked_recipients[key] = now + _BLOCKED_RECIPIENT_TTL_SECONDS
        while len(_blocked_recipients) > _BLOCKED_RECIPIENT_LIMIT:
            _blocked_recipients.popitem(last=False)


def clear_blocked_recipient(chat_id):
    key = _recipient_key(chat_id)
    if not key:
        return
    with _blocked_recipients_lock:
        _blocked_recipients.pop(key, None)


def is_telegram_forbidden_error(error):
    if error is None:
        return False
    if type(error).__name__ == "Forbidden":
        return True
    if getattr(error, "error_code", None) == 403:
        return True
    response = getattr(error, "response", None)
    return getattr(response, "status_code", None) == 403


def is_telegram_forbidden_response(response):
    status_code = getattr(response, "status_code", None)
    if status_code == 403:
        return True
    if status_code != 400:
        return False
    try:
        description = response.json().get("description", "").lower()
    except (AttributeError, TypeError, ValueError):
        return False
    return any(
        phrase in description
        for phrase in (
            "bot was blocked by the user",
            "user is deactivated",
            "bot is not a member",
        )
    )


def remember_if_forbidden(chat_id, *, error=None, response=None):
    forbidden = is_telegram_forbidden_error(error)
    if response is not None:
        forbidden = forbidden or is_telegram_forbidden_response(response)
    if forbidden:
        remember_blocked_recipient(chat_id)
    return forbidden
