import os
import time
import asyncio
import concurrent.futures as _cf
import re
import httpx
from logging_config import get_error_logger, get_operations_logger

_FUTURE_TIMEOUT = _cf.TimeoutError
_ERROR_LOGGER = get_error_logger()
_OPERATIONS_LOGGER = get_operations_logger()

TURSO_URL = os.getenv("TURSO_DATABASE_URL", "")
TURSO_TOKEN = os.getenv("TURSO_DATABASE_KEY", "")
LOCAL_DB_PATH = os.getenv("LOCAL_DB_PATH", "yourmeet.db")
PROFILE_CACHE_TTL_SECONDS = 1_200
PROFILE_CACHE_STALE_TTL_SECONDS = 1_800
_PROFILE_CACHE_READS_ENABLED = True
_PROFILE_CACHE_FIELDS = frozenset({
    "age", "gender", "gender_self_description", "interested_in", "name",
    "bio", "city", "lat", "lng", "photo", "interests", "is_approved",
    "is_verified", "is_rejected", "is_blocked", "mystery_until", "min_age",
    "max_age", "max_distance", "dating_intent", "last_active",
    "boosted_until", "profile_media_type", "profile_video",
    "profile_video_duration",
})

# ── DNS last-known-good cache (Botkeep's shared containers sometimes lose
# DNS entirely — "[Errno -3] Temporary failure in name resolution"). The
# Turso IP is extremely stable, so once resolved we keep it and fall back
# to the last-known-good address whenever resolution dies.
import socket as _socket
from urllib.parse import urlparse as _urlparse

_TURSO_HOST = _urlparse(TURSO_URL.replace("libsql://", "https://")).hostname if TURSO_URL else None
_dns_success: dict = {}   # host -> (result, timestamp)
_dns_lastgood: dict = {}  # host -> result
_orig_getaddrinfo = _socket.getaddrinfo


def _turso_dns_getaddrinfo(host, *args, **kwargs):
    if host != _TURSO_HOST:
        return _orig_getaddrinfo(host, *args, **kwargs)
    now = time.time()
    fresh = _dns_success.get(host)
    if fresh and now - fresh[1] < 300:   # healthy path: reuse for 5 minutes
        return fresh[0]
    try:
        res = _orig_getaddrinfo(host, *args, **kwargs)
        _dns_success[host] = (res, now)
        _dns_lastgood[host] = res
        return res
    except _socket.gaierror:
        last = _dns_lastgood.get(host)
        if last is not None:
            _ERROR_LOGGER.error("Turso DNS lookup failed; using cached address")
            return last
        raise


if _TURSO_HOST:
    _socket.getaddrinfo = _turso_dns_getaddrinfo


def _build_url():
    url = TURSO_URL.rstrip("/")
    url = url.replace("libsql://", "https://").replace("http://", "https://")
    if not url.endswith("/v2/pipeline"):
        url = url + "/v2/pipeline"
    return url


def _to_turso_arg(val):
    if val is None:
        return {"type": "null"}
    if isinstance(val, bool):
        return {"type": "integer", "value": str(int(val))}
    if isinstance(val, int):
        return {"type": "integer", "value": str(val)}
    if isinstance(val, float):
        return {"type": "float", "value": val}
    return {"type": "text", "value": str(val)}


def _from_turso_val(val):
    if val is None:
        return None
    if isinstance(val, dict):
        t = val.get("type", "text")
        v = val.get("value")
        if t == "null":
            return None
        if t == "integer":
            return int(v) if v is not None else 0
        if t == "float":
            return float(v) if v is not None else 0.0
        return v
    return val


class DuplicateError(Exception):
    """Raised when an INSERT violates a UNIQUE constraint (a benign race outcome)."""
    pass


class DatabaseUnavailableError(ValueError):
    """A transient remote database failure that may permit stale-cache fallback."""


class _TursoResult:
    def __init__(self, rows, last_insert_rowid=0):
        self._rows = rows
        self.lastrowid = last_insert_rowid

    def fetchone(self):
        return tuple(self._rows[0]) if self._rows else None

    def fetchall(self):
        return [tuple(r) for r in self._rows]


class _LocalResult:
    def __init__(self, cursor):
        self._cursor = cursor
        self.lastrowid = getattr(cursor, "lastrowid", 0)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()


def _invalidate_profile_cache_after_write(sql, params):
    global _PROFILE_CACHE_READS_ENABLED
    statement = sql.lstrip()
    user_update = re.match(
        r"UPDATE\s+[`\"\[]?users[`\"\]]?\s+SET\s+(.+?)(?:\s+WHERE\s+|$)",
        statement,
        re.IGNORECASE | re.DOTALL,
    )
    user_delete = re.match(
        r"DELETE\s+FROM\s+[`\"\[]?users[`\"\]]?",
        statement,
        re.IGNORECASE,
    )
    user_insert = re.match(
        r"(?:INSERT|REPLACE)\s+(?:OR\s+\w+\s+)?INTO\s+[`\"\[]?users[`\"\]]?",
        statement,
        re.IGNORECASE,
    )
    block_write = re.match(
        r"(?:INSERT|REPLACE|UPDATE|DELETE)\b.*?\buser_blocks\b",
        statement,
        re.IGNORECASE | re.DOTALL,
    )
    if not (user_update or user_delete or user_insert or block_write):
        return

    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if not store.initialized:
            return

        if user_update:
            assigned_columns = {
                name.lower()
                for name in re.findall(
                    r"(?:^|,)\s*([A-Za-z_][A-Za-z0-9_]*)\s*=",
                    user_update.group(1),
                )
            }
            if not assigned_columns.intersection(_PROFILE_CACHE_FIELDS):
                return

        if block_write:
            blocker_id = int(params[0]) if len(params) > 0 else None
            blocked_id = int(params[1]) if len(params) > 1 else None
            if blocker_id and blocked_id:
                store.invalidate_profile_cache(blocker_id)
                store.invalidate_profile_cache(blocked_id)
                store.invalidate_interaction(blocker_id, blocked_id)
            else:
                store.invalidate_profile_cache()
            return

        if user_insert:
            store.invalidate_profile_cache()
            return

        id_match = re.search(r"\bWHERE\s+id\s*=\s*\?", statement, re.IGNORECASE)
        if id_match:
            parameter_index = statement[:id_match.end()].count("?") - 1
            if 0 <= parameter_index < len(params):
                store.invalidate_profile_cache(int(params[parameter_index]))
                return
        store.invalidate_profile_cache()
    except Exception as exc:
        _PROFILE_CACHE_READS_ENABLED = False
        _ERROR_LOGGER.error(
            "profile cache invalidation failed; cache reads disabled error_type=%s",
            type(exc).__name__,
        )


class _ConnWrapper:
    """
    For Turso: uses plain synchronous httpx.post — no libsql, no streams.
    For local: uses libsql SQLite file.
    """

    def __init__(self):
        self._use_turso = bool(TURSO_URL and TURSO_TOKEN)
        self._last_insert_rowid = 0
        if not self._use_turso:
            import libsql_experimental as libsql
            self._local = libsql.connect(LOCAL_DB_PATH)
        else:
            self._local = None

    @staticmethod
    def _operation_name(sql):
        parts = sql.lstrip().split(None, 1)
        return parts[0].upper()[:20] if parts else "UNKNOWN"

    def execute(self, sql, params=()):
        operation = self._operation_name(sql)
        if not self._use_turso:
            try:
                _invalidate_profile_cache_after_write(sql, params)
                result = _LocalResult(self._local.execute(sql, params))
                _OPERATIONS_LOGGER.info(
                    "database operation=%s backend=local", operation
                )
                return result
            except Exception as e:
                # libsql wraps sqlite3.IntegrityError; detect UNIQUE violations
                msg = str(e).lower()
                if "unique" in msg or "constraint" in msg:
                    raise DuplicateError(str(e)) from e
                _ERROR_LOGGER.error(
                    "database operation failed backend=local operation=%s error_type=%s",
                    operation,
                    type(e).__name__,
                )
                raise

        # Handle last_insert_rowid() without HTTP call
        if sql.strip().upper() == "SELECT LAST_INSERT_ROWID()":
            _OPERATIONS_LOGGER.info(
                "database operation=SELECT backend=turso"
            )
            return _TursoResult([[self._last_insert_rowid]], self._last_insert_rowid)

        args = [_to_turso_arg(p) for p in params]
        payload = {
            "requests": [{"type": "execute", "stmt": {"sql": sql, "args": args}}]
        }
        _invalidate_profile_cache_after_write(sql, params)
        # Transient Turso/network failures are common on shared hosting:
        #   - httpx.ConnectError (DNS refused/lost) : request NEVER sent →
        #     retry-safe for reads AND writes.
        #   - httpx.ConnectTimeout (TCP/TLS handshake timed out) : connection
        #     never established → request never delivered → retry-safe for
        #     writes too (unlike ReadTimeout where delivery is ambiguous).
        #   - other httpx.TimeoutException : request MAY have reached Turso →
        #     retry reads only (a retried write could double-apply).
        # Other HTTP errors (auth, bad request) are not transient → no retry.
        is_read = sql.strip().upper().startswith("SELECT")
        attempt = 0
        while True:
            attempt += 1
            try:
                loop = None
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    pass
                if loop and loop.is_running():
                    import concurrent.futures
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(
                            httpx.post,
                            _build_url(),
                            json=payload,
                            headers={"Authorization": f"Bearer {TURSO_TOKEN}"},
                            timeout=httpx.Timeout(20.0, connect=15.0),
                        )
                    resp = future.result(timeout=28)
                else:
                    resp = httpx.post(
                        _build_url(),
                        json=payload,
                        headers={"Authorization": f"Bearer {TURSO_TOKEN}"},
                        timeout=httpx.Timeout(20.0, connect=15.0),
                    )
                resp.raise_for_status()
                data = resp.json()
                result = data["results"][0]
                if result.get("type") == "error":
                    err_detail = result.get('error', {})
                    err_msg = (
                        err_detail.get('message', '')
                        if isinstance(err_detail, dict)
                        else str(err_detail)
                    )
                    if 'duplicate column' in err_msg:
                        raise DuplicateError(err_msg)
                    if 'unique' in err_msg.lower() or 'constraint' in err_msg.lower():
                        raise DuplicateError(err_msg)
                    _ERROR_LOGGER.error(
                        "database operation failed backend=turso operation=%s",
                        operation,
                    )
                    raise ValueError("Database error. Please try again.")
                res = result.get("response", {}).get("result", {})
                cols = [c["name"] for c in res.get("cols", [])]
                raw_rows = res.get("rows", [])
                rows = [[_from_turso_val(v) for v in row] for row in raw_rows]
                rowid = res.get("last_insert_rowid")
                if rowid:
                    self._last_insert_rowid = int(rowid)
                _OPERATIONS_LOGGER.info(
                    "database operation=%s backend=turso", operation
                )
                return _TursoResult(rows, self._last_insert_rowid)
            except httpx.ConnectError as e:
                # DNS/resolution blips ("Temporary failure in name resolution").
                if attempt >= 3:
                    _ERROR_LOGGER.error(
                        "Turso connection failed after retries (%s)",
                        type(e).__name__,
                    )
                    raise DatabaseUnavailableError(
                        "Database error. Please try again."
                    ) from e
                time.sleep(1.5 * attempt)
            except httpx.ConnectTimeout as e:
                # TLS/TCP handshake never completed — the request was never
                # delivered, so retrying is safe even for writes (unlike
                # ReadTimeout where Turso may already have applied it).
                if attempt >= 3:
                    _ERROR_LOGGER.error(
                        "Turso connection timed out after retries (%s)",
                        type(e).__name__,
                    )
                    raise DatabaseUnavailableError(
                        "Database error. Please try again."
                    ) from e
                time.sleep(1.5 * attempt)
            except httpx.TimeoutException as e:
                if not is_read or attempt >= 3:
                    _ERROR_LOGGER.error(
                        "Turso request timed out operation=%s error_type=%s",
                        operation,
                        type(e).__name__,
                    )
                    raise DatabaseUnavailableError(
                        "Database error. Please try again."
                    ) from e
                time.sleep(1.5 * attempt)
            except _FUTURE_TIMEOUT as e:
                # The worker thread hung past its guard — treat as transient,
                # but never spin forever: single retry only.
                if attempt >= 2:
                    _ERROR_LOGGER.error(
                        "Turso request worker timed out operation=%s", operation
                    )
                    raise DatabaseUnavailableError(
                        "Database error. Please try again."
                    ) from e
                time.sleep(1.5)
            except httpx.HTTPError as e:
                _ERROR_LOGGER.error(
                    "Turso HTTP request failed operation=%s error_type=%s",
                    operation,
                    type(e).__name__,
                )
                status_code = getattr(getattr(e, "response", None), "status_code", 0)
                error = (
                    DatabaseUnavailableError
                    if status_code == 429 or status_code >= 500 or status_code == 0
                    else ValueError
                )
                raise error("Database error. Please try again.") from e

    def commit(self):
        # Turso HTTP API is auto-commit — no-op
        if not self._use_turso and self._local:
            self._local.commit()

    def rollback(self):
        if not self._use_turso and self._local:
            try:
                self._local.rollback()
            except Exception as exc:
                _ERROR_LOGGER.error(
                    "database rollback failed backend=local error_type=%s",
                    type(exc).__name__,
                )

    def begin(self):
        """Begin transaction — only for local SQLite, no-op for Turso (auto-commit)."""
        if not self._use_turso:
            try:
                self._local.execute("BEGIN IMMEDIATE")
            except Exception as exc:
                _ERROR_LOGGER.error(
                    "database transaction begin failed backend=local error_type=%s",
                    type(exc).__name__,
                )
                raise RuntimeError(
                    "Database transaction could not be started."
                ) from exc

    def close(self):
        if not self._use_turso and self._local:
            try:
                self._local.close()
            except Exception as exc:
                _ERROR_LOGGER.error(
                    "database close failed backend=local error_type=%s",
                    type(exc).__name__,
                )


def get_conn():
    return _ConnWrapper()


def get_db():
    """FastAPI dependency — fresh connection per request."""
    conn = _ConnWrapper()
    try:
        yield conn
    finally:
        conn.close()


def install_intro_message_triggers(db):
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS intro_messages_guard
           BEFORE INSERT ON intro_messages
           BEGIN
               SELECT CASE WHEN NEW.from_user=NEW.to_user
                   THEN RAISE(ABORT,'intro cannot target sender') END;
               SELECT CASE WHEN NOT EXISTS (
                   SELECT 1 FROM users WHERE id=NEW.from_user
                     AND age>=18 AND is_approved=1
                     AND is_blocked=0 AND is_rejected=0
               ) THEN RAISE(ABORT,'intro sender unavailable') END;
               SELECT CASE WHEN NOT EXISTS (
                   SELECT 1 FROM users WHERE id=NEW.to_user
                     AND age>=18 AND is_approved=1
                     AND is_blocked=0 AND is_rejected=0
               ) THEN RAISE(ABORT,'intro recipient unavailable') END;
               SELECT CASE WHEN EXISTS (
                   SELECT 1 FROM user_blocks
                   WHERE (blocker_id=NEW.from_user AND blocked_id=NEW.to_user)
                      OR (blocker_id=NEW.to_user AND blocked_id=NEW.from_user)
               ) THEN RAISE(ABORT,'intro blocked') END;
               SELECT CASE WHEN EXISTS (
                   SELECT 1 FROM likes
                   WHERE from_user=NEW.from_user AND to_user=NEW.to_user
               ) THEN RAISE(ABORT,'intro already liked') END;
               SELECT CASE WHEN COALESCE((
                   SELECT is_premium FROM users WHERE id=NEW.from_user
               ),0)=0 AND NOT EXISTS (
                   SELECT 1 FROM users WHERE id=NEW.from_user
                     AND (COALESCE(daily_swipes,0)>0
                          OR COALESCE(swipe_bonus_remaining,0)>0)
               ) THEN RAISE(ABORT,'intro quota exhausted') END;
           END"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS intro_messages_create_like
           AFTER INSERT ON intro_messages
           BEGIN
               INSERT INTO likes (from_user,to_user,is_super,quota_exempt)
               VALUES (NEW.from_user,NEW.to_user,0,0);
           END"""
    )


def init_db():
    conn = get_conn()

    statements = [
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            age INTEGER,
            gender TEXT,
            gender_self_description TEXT DEFAULT '',
            interested_in TEXT DEFAULT '',
            bio TEXT DEFAULT '',
            city TEXT DEFAULT '',
            lat REAL DEFAULT 0,
            lng REAL DEFAULT 0,
            photo TEXT DEFAULT '',
            photos TEXT DEFAULT '[]',
            profile_media_type TEXT DEFAULT 'photo',
            profile_video TEXT DEFAULT '',
            profile_video_admin TEXT DEFAULT '',
            profile_video_duration INTEGER DEFAULT 0,
            voice_note TEXT DEFAULT '',
            voice_note_admin TEXT DEFAULT '',
            interests TEXT DEFAULT '[]',
            social_handle TEXT DEFAULT '',
            telegram_id TEXT UNIQUE,
            language TEXT DEFAULT 'en',
            reengagement_opt_in INTEGER DEFAULT 0,
            is_premium INTEGER DEFAULT 0,
            premium_until TEXT DEFAULT '',
            is_approved INTEGER DEFAULT 0,
            is_verified INTEGER DEFAULT 0,
            is_rejected INTEGER DEFAULT 0,
            is_blocked INTEGER DEFAULT 0,
            is_admin INTEGER DEFAULT 0,
            daily_swipes INTEGER DEFAULT 10,
            swipe_bonus_remaining INTEGER DEFAULT 0,
            swipes_reset_date TEXT DEFAULT '',
            super_likes_left INTEGER DEFAULT 1,
            boosted_until TEXT DEFAULT '',
            referral_count INTEGER DEFAULT 0,
            mystery_until TEXT DEFAULT '',
            terms_accepted INTEGER DEFAULT 0,
            looking_for TEXT DEFAULT '',
            marital_intent TEXT DEFAULT 'serious_marriage',
            dating_intent TEXT DEFAULT 'long_term',
            deeni_level TEXT DEFAULT '',
            sect TEXT DEFAULT '',
            family_values TEXT DEFAULT '',
            guardian_consented INTEGER DEFAULT 0,
            terms_version INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now')),
            last_active TEXT DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS likes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_user INTEGER NOT NULL,
            to_user INTEGER NOT NULL,
            is_super INTEGER DEFAULT 0,
            quota_exempt INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS intro_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_user INTEGER NOT NULL,
            to_user INTEGER NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE (from_user, to_user)
        )""",
        """CREATE TABLE IF NOT EXISTS matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user1_id INTEGER NOT NULL,
            user2_id INTEGER NOT NULL,
            matched_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS skips (
            user_id INTEGER NOT NULL,
            skipped_id INTEGER NOT NULL,
            skip_event_id TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, skipped_id)
        )""",
        """CREATE TABLE IF NOT EXISTS skip_events (
            event_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS star_purchases (
            purchase_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            telegram_user_id TEXT NOT NULL,
            product TEXT NOT NULL,
            target_id INTEGER,
            target_event_id TEXT DEFAULT '',
            amount_stars INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            note TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now')),
            paid_at TEXT DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS telegram_star_payments (
            charge_id TEXT PRIMARY KEY,
            purchase_id TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL,
            telegram_user_id TEXT NOT NULL,
            amount_stars INTEGER NOT NULL,
            currency TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS telegram_star_refunds (
            purchase_id TEXT PRIMARY KEY,
            charge_id TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS feature_events (
            event_id TEXT PRIMARY KEY,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS premium_grants (
            purchase_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            premium_until TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS boost_grants (
            purchase_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            expires_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS unlocked_likes (
            user_id INTEGER NOT NULL,
            liker_id INTEGER NOT NULL,
            purchase_id TEXT NOT NULL UNIQUE,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, liker_id)
        )""",
        """CREATE TABLE IF NOT EXISTS referrals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_id INTEGER NOT NULL,
            referred_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER NOT NULL,
            reported_id INTEGER NOT NULL,
            reason TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS random_letters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL,
            recipient_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            delivery_date TEXT NOT NULL,
            recipient_slot INTEGER NOT NULL DEFAULT 1 CHECK (recipient_slot=1),
            sender_slot INTEGER NOT NULL DEFAULT 1 CHECK (sender_slot BETWEEN 1 AND 3),
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','sent','failed')),
            created_at TEXT DEFAULT (datetime('now')),
            sent_at TEXT DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS chat_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user1_id INTEGER NOT NULL,
            user2_id INTEGER NOT NULL,
            user1_tg_id TEXT NOT NULL,
            user2_tg_id TEXT NOT NULL,
            is_premium_chat INTEGER DEFAULT 0,
            expires_at TEXT,
            is_active INTEGER DEFAULT 1,
            missed_notified INTEGER DEFAULT 0,
            extension_notified INTEGER DEFAULT 0,
            loop_paused INTEGER DEFAULT 0,
            loop_pause_notified INTEGER DEFAULT 0,
            random_letter_id INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS chat_purchase_grants (
            purchase_id TEXT PRIMARY KEY,
            session_id INTEGER NOT NULL,
            product TEXT NOT NULL,
            expires_at TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_unlimited_once "
        "ON chat_purchase_grants(session_id) WHERE product='chat_unlimited'",
        """CREATE TABLE IF NOT EXISTS vibe_questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question TEXT NOT NULL,
            option_a TEXT NOT NULL,
            option_b TEXT NOT NULL,
            date TEXT NOT NULL UNIQUE
        )""",
        """CREATE TABLE IF NOT EXISTS vibe_answers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            answer TEXT NOT NULL,
            date TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(match_id, user_id)
        )""",
        """CREATE TABLE IF NOT EXISTS vibe_scores (
            match_id INTEGER PRIMARY KEY,
            asked INTEGER DEFAULT 0,
            matched INTEGER DEFAULT 0
        )""",
        """CREATE TABLE IF NOT EXISTS chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL,
            sender_tg_id TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS user_blocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            blocker_id INTEGER NOT NULL,
            blocked_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(blocker_id, blocked_id)
        )""",
        """CREATE TABLE IF NOT EXISTS user_views (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            viewer_id INTEGER NOT NULL,
            viewed_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_id TEXT NOT NULL,
            action TEXT NOT NULL,
            target_id INTEGER,
            detail TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )""",
        """CREATE TABLE IF NOT EXISTS broadcast_runs (
            update_id TEXT PRIMARY KEY,
            admin_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            sent INTEGER DEFAULT 0,
            failed INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now')),
            completed_at TEXT DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS broadcast_active (
            id INTEGER PRIMARY KEY CHECK (id=1),
            update_id TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS broadcast_deliveries (
            update_id TEXT NOT NULL,
            telegram_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'sending',
            PRIMARY KEY (update_id, telegram_id)
        )""",
        """CREATE TABLE IF NOT EXISTS reengagement_messages (
            delivery_date TEXT NOT NULL,
            delivery_slot TEXT NOT NULL,
            language TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (delivery_date, delivery_slot, language)
        )""",
        """CREATE TABLE IF NOT EXISTS reengagement_deliveries (
            user_id INTEGER NOT NULL,
            delivery_date TEXT NOT NULL,
            delivery_slot TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'sending',
            attempts INTEGER NOT NULL DEFAULT 1,
            lease_token TEXT NOT NULL DEFAULT '',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            sent_at TEXT DEFAULT '',
            PRIMARY KEY (user_id, delivery_date, delivery_slot)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_reengagement_status_updated "
        "ON reengagement_deliveries(status, updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_user_blocks_blocker ON user_blocks(blocker_id)",
        "CREATE INDEX IF NOT EXISTS idx_user_blocks_blocked ON user_blocks(blocked_id)",
        "CREATE INDEX IF NOT EXISTS idx_user_views_viewed ON user_views(viewed_id)",
        "CREATE INDEX IF NOT EXISTS idx_audit_log_tg ON audit_log(tg_id)",
        "CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_users_tg ON users(telegram_id)",
        "CREATE INDEX IF NOT EXISTS idx_users_gender ON users(gender)",
        "CREATE INDEX IF NOT EXISTS idx_users_approved ON users(is_approved)",
        "CREATE INDEX IF NOT EXISTS idx_likes_from ON likes(from_user)",
        "CREATE INDEX IF NOT EXISTS idx_likes_to ON likes(to_user)",
        "CREATE INDEX IF NOT EXISTS idx_chat_active ON chat_sessions(is_active)",
        "CREATE INDEX IF NOT EXISTS idx_star_purchases_user_status ON star_purchases(user_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_boost_grants_active ON boost_grants(user_id, expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_unlocked_likes_user ON unlocked_likes(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_feature_events_entity "
        "ON feature_events(entity_type, entity_id, created_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_skips_event_id ON skips(skip_event_id)",
        # Enforce uniqueness on existing tables. These use IF NOT EXISTS so they
        # are idempotent on every startup, and they actually create the constraint
        # even when the table already exists (inline UNIQUE in the DDL above is
        # ignored by CREATE TABLE IF NOT EXISTS).
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_likes_unique ON likes(from_user, to_user)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_matches_unique ON matches(user1_id, user2_id)",
    ]

    deferred_legacy_indexes = {
        "idx_skips_event_id",
        "idx_likes_unique",
        "idx_matches_unique",
    }
    for stmt in statements:
        try:
            conn.execute(stmt)
        except Exception as exc:
            deferred_index = next(
                (name for name in deferred_legacy_indexes if name in stmt),
                None,
            )
            if deferred_index:
                _ERROR_LOGGER.warning(
                    "database legacy index creation deferred index=%s error_type=%s",
                    deferred_index,
                    type(exc).__name__,
                )
                continue
            _ERROR_LOGGER.critical(
                "database initialization statement failed error_type=%s",
                type(exc).__name__,
            )
            conn.close()
            raise RuntimeError(
                "Database schema initialization could not be completed."
            ) from exc

    # Ensure UNIQUE constraints exist on tables that predate this code.
    # Inline UNIQUE in the DDL above is ignored by CREATE TABLE IF NOT EXISTS
    # when the table already exists, so these idempotent indexes are what
    # actually enforce uniqueness on a live database.
    for index_stmt, dedup_sql in [
        (
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_likes_unique ON likes(from_user, to_user)",
            "DELETE FROM likes WHERE id NOT IN ("
            "  SELECT MIN(id) FROM likes GROUP BY from_user, to_user"
            ")",
        ),
        (
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_matches_unique ON matches(user1_id, user2_id)",
            "DELETE FROM matches WHERE id NOT IN ("
            "  SELECT MIN(id) FROM matches GROUP BY user1_id, user2_id"
            ")",
        ),
    ]:
        try:
            conn.execute(dedup_sql)
            conn.commit()
            conn.execute(index_stmt)
            conn.commit()
        except Exception as exc:
            index_name = index_stmt.split("INDEX IF NOT EXISTS ", 1)[1].split()[0]
            _ERROR_LOGGER.critical(
                "database idempotency index unavailable index=%s error_type=%s",
                index_name,
                type(exc).__name__,
            )
            conn.close()
            raise RuntimeError(
                "Database idempotency constraint could not be initialized."
            ) from exc

    try:
        conn.execute(
            "DELETE FROM reports WHERE id NOT IN ("
            "SELECT MIN(id) FROM reports GROUP BY reporter_id, reported_id)"
        )
        conn.commit()
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_reports_unique "
            "ON reports(reporter_id, reported_id)"
        )
        conn.commit()
    except Exception as exc:
        _ERROR_LOGGER.critical(
            "report idempotency constraint unavailable error_type=%s",
            type(exc).__name__,
        )
        conn.close()
        raise RuntimeError(
            "Report idempotency constraint could not be initialized."
        ) from exc

    for alter in [
        "ALTER TABLE users ADD COLUMN mystery_until TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN terms_accepted INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN setup_msg_id INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN setup_data TEXT DEFAULT '{}'",
        "ALTER TABLE users ADD COLUMN min_age INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN max_age INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN max_distance INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN profile_views INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN looking_for TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN gender_self_description TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN marital_intent TEXT DEFAULT 'serious_marriage'",
        "ALTER TABLE users ADD COLUMN dating_intent TEXT DEFAULT 'long_term'",
        "ALTER TABLE users ADD COLUMN deeni_level TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN sect TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN family_values TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN guardian_consented INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN terms_version INTEGER DEFAULT 0",
        "ALTER TABLE chat_sessions ADD COLUMN missed_notified INTEGER DEFAULT 0",
        "ALTER TABLE chat_sessions ADD COLUMN extension_notified INTEGER DEFAULT 0",
        "ALTER TABLE chat_sessions ADD COLUMN loop_paused INTEGER DEFAULT 0",
        "ALTER TABLE chat_sessions ADD COLUMN loop_pause_notified INTEGER DEFAULT 0",
        "ALTER TABLE chat_sessions ADD COLUMN random_letter_id INTEGER DEFAULT 0",
        "ALTER TABLE random_letters ADD COLUMN sender_slot INTEGER DEFAULT 1",
        "ALTER TABLE vibe_answers ADD COLUMN date TEXT DEFAULT ''",
        # Premium-offer memory: how many days the admin gifted this user —
        # their referral reward equals this when their link brings 3 users.
        "ALTER TABLE users ADD COLUMN referral_reward_days INTEGER DEFAULT 0",
        # Telegram file_ids are bot-scoped: browse needs the MAIN bot's id
        # (users.photo), admin review needs the ADMIN bot's re-uploaded id.
        "ALTER TABLE users ADD COLUMN photo_admin TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN profile_media_type TEXT DEFAULT 'photo'",
        "ALTER TABLE users ADD COLUMN profile_video TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN profile_video_admin TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN profile_video_duration INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN voice_note TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN voice_note_admin TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN last_active TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN reengagement_opt_in INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN random_letters_opt_in INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN swipe_bonus_remaining INTEGER DEFAULT 0",
        "ALTER TABLE likes ADD COLUMN quota_exempt INTEGER DEFAULT 0",
        "ALTER TABLE skips ADD COLUMN skip_event_id TEXT DEFAULT ''",
        "ALTER TABLE skips ADD COLUMN created_at TEXT DEFAULT ''",
        "ALTER TABLE star_purchases ADD COLUMN target_event_id TEXT DEFAULT ''",
    ]:
        try:
            conn.execute(alter)
        except Exception as exc:
            if (
                isinstance(exc, DuplicateError)
                or "duplicate column name" in str(exc).lower()
            ):
                continue
            _ERROR_LOGGER.critical(
                "database schema migration failed operation=ALTER_TABLE error_type=%s",
                type(exc).__name__,
            )
            conn.close()
            raise RuntimeError(
                "Database schema migration could not be completed."
            ) from exc

    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_last_active ON users(last_active)")
    except Exception as e:
        _ERROR_LOGGER.warning(
            "database index creation deferred index=idx_users_last_active error_type=%s",
            type(e).__name__,
        )

    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_reengagement "
            "ON users(reengagement_opt_in, is_blocked, is_rejected, terms_accepted)"
        )
    except Exception as e:
        _ERROR_LOGGER.warning(
            "database index creation deferred index=idx_users_reengagement error_type=%s",
            type(e).__name__,
        )

    try:
        conn.execute(
            "UPDATE random_letters SET message='' WHERE message<>''"
        )
        conn.execute(
            """UPDATE random_letters
               SET status='failed',message=''
               WHERE status IN ('pending','sent')
                 AND id NOT IN (
                     SELECT MIN(id) FROM random_letters
                     WHERE status IN ('pending','sent')
                     GROUP BY recipient_id,delivery_date
                 )"""
        )
        conn.commit()
        conn.execute("DROP INDEX IF EXISTS idx_random_letters_sender_date")
        conn.execute("DROP INDEX IF EXISTS idx_random_letters_recipient_slot")
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_random_letters_sender_slot
               ON random_letters(sender_id, delivery_date, sender_slot)
               WHERE status IN ('pending','sent')"""
        )
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_random_letters_recipient_date
               ON random_letters(recipient_id, delivery_date)
               WHERE status IN ('pending','sent')"""
        )
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_sessions_random_letter
               ON chat_sessions(random_letter_id)
               WHERE random_letter_id>0"""
        )
    except Exception as exc:
        _ERROR_LOGGER.critical(
            "random letter idempotency constraint unavailable error_type=%s",
            type(exc).__name__,
        )
        conn.close()
        raise RuntimeError(
            "Random letter constraints could not be initialized."
        ) from exc

    try:
        conn.execute(
            """UPDATE users
               SET gender=CASE gender
                   WHEN 'male' THEN 'man'
                   WHEN 'female' THEN 'woman'
                   ELSE gender END
               WHERE gender IN ('male','female')"""
        )
        conn.execute(
            """UPDATE users
               SET interested_in=CASE interested_in
                   WHEN 'male' THEN '["man"]'
                   WHEN 'female' THEN '["woman"]'
                   ELSE interested_in END
               WHERE interested_in IN ('male','female')"""
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        _ERROR_LOGGER.critical(
            "legacy profile normalization failed error_type=%s",
            type(exc).__name__,
        )
        conn.close()
        raise RuntimeError(
            "Legacy profile normalization could not be completed."
        ) from exc

    try:
        conn.execute(
            """UPDATE users
               SET swipe_bonus_remaining=MAX(
                       COALESCE(swipe_bonus_remaining,0),
                       MAX(COALESCE(daily_swipes,0)-30,0)
                   ),
                   daily_swipes=MIN(MAX(COALESCE(daily_swipes,0),0),10)
               WHERE COALESCE(is_premium,0)=0"""
        )
        conn.execute(
            """UPDATE skips
               SET skip_event_id='legacy:' || user_id || ':' || skipped_id
               WHERE COALESCE(skip_event_id,'')=''
                  OR skip_event_id IN (
                      SELECT skip_event_id FROM skips
                      WHERE COALESCE(skip_event_id,'')<>''
                      GROUP BY skip_event_id HAVING COUNT(*)>1
                  )"""
        )
        conn.execute(
            "UPDATE skips SET created_at=datetime('now') WHERE COALESCE(created_at,'')=''"
        )
        conn.execute(
            """INSERT OR IGNORE INTO skip_events
               (event_id,user_id,target_id,created_at)
               SELECT skip_event_id,user_id,skipped_id,created_at FROM skips
               WHERE COALESCE(skip_event_id,'')<>''"""
        )
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_skips_event_id ON skips(skip_event_id)")
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_pending_rewind_event
               ON star_purchases(target_event_id)
               WHERE product='rewind_last' AND status='pending'
                 AND target_event_id<>''"""
        )
        conn.commit()
    except Exception as exc:
        _ERROR_LOGGER.critical(
            "database swipe quota migration failed error_type=%s",
            type(exc).__name__,
        )
        conn.close()
        raise RuntimeError(
            "Database swipe quota migration could not be completed."
        ) from exc

    from swipe_quota import install_quota_triggers
    install_quota_triggers(conn)
    install_intro_message_triggers(conn)

    try:
        unresolvable_dates = conn.execute(
            """SELECT COUNT(*) FROM vibe_answers
               WHERE date(date) IS NULL
                 AND date(created_at) IS NULL"""
        ).fetchone()[0]
        conn.execute(
            """UPDATE vibe_answers
               SET date=COALESCE(date(date),date(created_at),'1970-01-01')
               WHERE date IS NULL OR date='' OR date(date) IS NULL
                  OR date<>date(date)"""
        )
        remaining_invalid = conn.execute(
            """SELECT COUNT(*) FROM vibe_answers
               WHERE date IS NULL OR date='' OR date(date) IS NULL
                  OR date<>date(date)"""
        ).fetchone()[0]
        if remaining_invalid:
            raise RuntimeError("Vibe answer dates remain invalid after backfill.")
        conn.commit()
        if unresolvable_dates:
            _ERROR_LOGGER.warning(
                "legacy vibe answer dates lacked usable timestamps; quarantined count=%d",
                int(unresolvable_dates),
            )
    except Exception as exc:
        conn.rollback()
        _ERROR_LOGGER.critical(
            "vibe answer date backfill failed error_type=%s",
            type(exc).__name__,
        )
        conn.close()
        raise RuntimeError(
            "Vibe answer date backfill could not be completed."
        ) from exc

    conn.commit()


# ── Row helpers ──────────────────────────────────────────────────────────────

USER_COLS = [
    "id", "name", "age", "gender", "gender_self_description", "interested_in",
    "bio", "city", "lat", "lng", "photo", "photos", "interests",
    "social_handle", "telegram_id", "language", "is_premium",
    "premium_until", "is_approved", "is_verified", "is_rejected",
    "is_blocked", "is_admin", "daily_swipes", "swipe_bonus_remaining",
    "swipes_reset_date",
    "super_likes_left", "boosted_until", "referral_count", "created_at",
    "mystery_until", "terms_accepted", "setup_msg_id", "setup_data",
    "min_age", "max_age", "max_distance", "profile_views", "looking_for",
    "marital_intent", "dating_intent", "deeni_level", "sect", "family_values", "guardian_consented",
    "terms_version",
    "photo_admin",
    "profile_media_type",
    "profile_video",
    "profile_video_admin",
    "profile_video_duration",
    "voice_note",
    "voice_note_admin",
    "last_active",
    "reengagement_opt_in",
    ]
USER_SELECT = ", ".join(USER_COLS)


def log_audit(tg_id: str, action: str, target_id: int = None, detail: str = ""):
    """Insert an audit log entry. Best-effort — never raises."""
    try:
        db = get_conn()
        db.execute(
            "INSERT INTO audit_log (tg_id, action, target_id, detail) VALUES (?,?,?,?)",
            (str(tg_id), action, target_id, detail),
        )
        db.commit()
        db.close()
    except Exception as e:
        print(f"[AUDIT] log failed: {type(e).__name__}")


def row_to_user(row):
    if not row:
        return None
    return User(dict(zip(USER_COLS, row)))


def cache_remote_profiles(db, profiles):
    if not getattr(db, "_use_turso", False):
        return 0
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if not store.initialized:
            return 0
        payloads = []
        for profile in profiles:
            data = profile._data if isinstance(profile, User) else profile
            if not isinstance(data, dict):
                continue
            payloads.append({
                "id": data.get("id"),
                **{
                    field: data[field]
                    for field in _PROFILE_CACHE_FIELDS
                    if field in data
                },
            })
        return store.cache_profiles(payloads) if payloads else 0
    except Exception as exc:
        _ERROR_LOGGER.warning(
            "remote profile cache write unavailable error_type=%s",
            type(exc).__name__,
        )
        return 0


def get_discovery_relationships(db, user_id, candidate_ids=None):
    sql = """SELECT 'liked' AS kind,to_user AS other_id
           FROM likes WHERE from_user=?
           UNION ALL
           SELECT 'skipped',skipped_id FROM skips WHERE user_id=?
           UNION ALL
           SELECT 'blocked',blocked_id FROM user_blocks WHERE blocker_id=?
           UNION ALL
           SELECT 'blocked_me',blocker_id FROM user_blocks WHERE blocked_id=?
           UNION ALL
           SELECT 'liked_me',from_user FROM likes WHERE to_user=?"""
    params = [int(user_id)] * 5
    valid_candidate_ids = []
    seen_candidate_ids = set()
    for candidate_id in candidate_ids or ():
        try:
            candidate_id = int(candidate_id)
        except (TypeError, ValueError):
            continue
        if candidate_id > 0 and candidate_id not in seen_candidate_ids:
            valid_candidate_ids.append(candidate_id)
            seen_candidate_ids.add(candidate_id)
    if valid_candidate_ids:
        candidate_ids = valid_candidate_ids[:1_000]
        sql += (
            " UNION ALL SELECT 'boosted',user_id FROM boost_grants"
            " WHERE expires_at>datetime('now') AND user_id IN ("
            + ",".join("?" for _ in candidate_ids)
            + ")"
        )
        params.extend(candidate_ids)
    rows = db.execute(sql, tuple(params)).fetchall()
    relationships = {
        "liked": set(),
        "skipped": set(),
        "blocked": set(),
        "blocked_me": set(),
        "liked_me": set(),
        "boosted": set(),
    }
    for kind, other_id in rows:
        if kind in relationships and other_id is not None:
            relationships[kind].add(other_id)
    return relationships


def get_cached_profiles(ttl_seconds=PROFILE_CACHE_TTL_SECONDS, limit=10_000):
    if not _PROFILE_CACHE_READS_ENABLED:
        return []
    try:
        from feature_store import get_feature_store
        store = get_feature_store()
        if not store.initialized:
            return []
        return store.get_cached_profiles(ttl_seconds=ttl_seconds, limit=limit)
    except Exception as exc:
        _ERROR_LOGGER.warning(
            "local profile cache read unavailable error_type=%s",
            type(exc).__name__,
        )
        return []


def get_profile_by_id(db, user_id):
    user_id = int(user_id)
    if getattr(db, "_use_turso", False) and _PROFILE_CACHE_READS_ENABLED:
        try:
            from feature_store import get_feature_store
            store = get_feature_store()
            if store.initialized:
                cached = store.get_profile_cache(
                    user_id, ttl_seconds=PROFILE_CACHE_TTL_SECONDS
                )
                if cached:
                    cached.pop("cached_at", None)
                    return User(cached)
        except Exception as exc:
            _ERROR_LOGGER.warning(
                "remote profile cache read unavailable error_type=%s",
                type(exc).__name__,
            )

    try:
        row = db.execute(
            f"SELECT {USER_SELECT} FROM users WHERE id=?", (user_id,)
        ).fetchone()
    except DatabaseUnavailableError:
        if getattr(db, "_use_turso", False) and _PROFILE_CACHE_READS_ENABLED:
            try:
                from feature_store import get_feature_store
                store = get_feature_store()
                if store.initialized:
                    stale = store.get_profile_cache(
                        user_id,
                        ttl_seconds=PROFILE_CACHE_STALE_TTL_SECONDS,
                    )
                    if stale:
                        stale.pop("cached_at", None)
                        _ERROR_LOGGER.warning(
                            "remote profile read unavailable; serving bounded stale cache"
                        )
                        return User(stale)
            except Exception as exc:
                _ERROR_LOGGER.error(
                    "stale profile cache fallback failed error_type=%s",
                    type(exc).__name__,
                )
        raise
    profile = row_to_user(row)
    if profile:
        cache_remote_profiles(db, [profile])
    return profile


class User:
    def __init__(self, d: dict):
        self._data = d
        for k, v in d.items():
            if k not in ("is_premium", "is_approved", "is_verified", "is_blocked", "is_rejected", "is_admin"):
                self.__dict__[k] = v

    @property
    def is_premium(self):
        return bool(self._data.get("is_premium", 0))

    @property
    def is_approved(self):
        return bool(self._data.get("is_approved", 0))

    @property
    def is_verified(self):
        return bool(self._data.get("is_verified", 0))

    @property
    def is_blocked(self):
        return bool(self._data.get("is_blocked", 0))

    @property
    def is_rejected(self):
        return bool(self._data.get("is_rejected", 0))

    @property
    def is_admin(self):
        return bool(self._data.get("is_admin", 0))
