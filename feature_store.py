import json
import logging
import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


LOCAL_DB_LIMIT_BYTES = 500_000_000
LOCAL_DB_PRUNE_THRESHOLD_BYTES = 400_000_000
LOCAL_DB_HEADROOM_BYTES = 5_000_000
MAX_OUTBOX_BATCH_SIZE = 25
MAX_EVENT_PAYLOAD_BYTES = 64_000
MAX_CACHED_PROFILE_ROWS = 10_000
MAX_CACHED_PROFILE_BYTES = 8_192
PROFILE_CACHE_TTL_SECONDS = 1_200

_PROFILE_CACHE_TEXT_LIMITS = {
    "name": 120,
    "gender": 40,
    "gender_self_description": 120,
    "interested_in": 512,
    "bio": 1_000,
    "city": 160,
    "photo": 1_024,
    "profile_media_type": 16,
    "profile_video": 1_024,
    "interests": 1_000,
    "mystery_until": 32,
    "boosted_until": 32,
    "dating_intent": 40,
    "last_active": 32,
}
_PROFILE_CACHE_INTEGER_FIELDS = {
    "age",
    "is_approved",
    "is_verified",
    "is_rejected",
    "is_blocked",
    "min_age",
    "max_age",
    "max_distance",
    "profile_video_duration",
}
_PROFILE_CACHE_FLOAT_FIELDS = {"lat", "lng"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_swipe_usage (
    user_id INTEGER NOT NULL,
    utc_date TEXT NOT NULL,
    included_used INTEGER NOT NULL DEFAULT 0,
    bonus_used INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, utc_date)
);

CREATE TABLE IF NOT EXISTS interaction_events (
    event_id TEXT PRIMARY KEY,
    actor_id INTEGER NOT NULL,
    target_id INTEGER,
    event_type TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    occurred_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS profile_vibe_questions (
    question_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    prompt TEXT NOT NULL,
    answer_options_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (question_id, version)
);

CREATE TABLE IF NOT EXISTS profile_vibe_answers (
    user_id INTEGER NOT NULL,
    question_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    answer_key TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, question_id, version)
);

CREATE TABLE IF NOT EXISTS daily_vibe_questions (
    utc_date TEXT NOT NULL,
    concept_id TEXT NOT NULL,
    language TEXT NOT NULL,
    version INTEGER NOT NULL,
    category TEXT NOT NULL,
    content_language TEXT NOT NULL DEFAULT 'en',
    question TEXT NOT NULL,
    option_a TEXT NOT NULL,
    option_b TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (utc_date, concept_id, language, version)
);

CREATE TABLE IF NOT EXISTS daily_match_vibe_answers (
    match_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    utc_date TEXT NOT NULL,
    concept_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    answer_key TEXT NOT NULL,
    language TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (match_id, user_id, utc_date, concept_id)
);

CREATE TABLE IF NOT EXISTS daily_vibe_profile_answers (
    user_id INTEGER NOT NULL,
    concept_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    answer_key TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, concept_id)
);

CREATE TABLE IF NOT EXISTS daily_vibe_comparisons (
    match_id INTEGER NOT NULL,
    utc_date TEXT NOT NULL,
    concept_id TEXT NOT NULL,
    matched INTEGER NOT NULL CHECK (matched IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (match_id, utc_date, concept_id)
);

CREATE TABLE IF NOT EXISTS daily_vibe_scores (
    match_id INTEGER PRIMARY KEY,
    asked INTEGER NOT NULL DEFAULT 0,
    matched INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS candidate_cache (
    user_id INTEGER NOT NULL,
    rank INTEGER NOT NULL,
    candidate_id INTEGER NOT NULL,
    profile_json TEXT NOT NULL,
    rules_version TEXT NOT NULL DEFAULT '1',
    cached_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    PRIMARY KEY (user_id, rank),
    UNIQUE (user_id, candidate_id)
);

CREATE TABLE IF NOT EXISTS profile_cache (
    user_id INTEGER PRIMARY KEY,
    profile_json TEXT NOT NULL,
    cached_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_accessed_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS compatibility_cache (
    user_low_id INTEGER NOT NULL,
    user_high_id INTEGER NOT NULL,
    rules_version TEXT NOT NULL,
    score REAL NOT NULL,
    highlights_json TEXT NOT NULL DEFAULT '[]',
    computed_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    PRIMARY KEY (user_low_id, user_high_id, rules_version)
);

CREATE TABLE IF NOT EXISTS step_state (
    user_id INTEGER NOT NULL,
    step_key TEXT NOT NULL,
    state_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'completed')),
    completion_event_id TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at TEXT,
    PRIMARY KEY (user_id, step_key)
);

CREATE TABLE IF NOT EXISTS outbox (
    event_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'synced')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_attempt_at TEXT,
    synced_at TEXT
);

CREATE TABLE IF NOT EXISTS trust_scores (
    user_id INTEGER PRIMARY KEY,
    score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 100),
    reachability_adjustment INTEGER NOT NULL DEFAULT 0
        CHECK (reachability_adjustment BETWEEN -2 AND 2),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS trust_score_events (
    event_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    delta INTEGER NOT NULL,
    reason TEXT NOT NULL,
    actor_id INTEGER NOT NULL DEFAULT 0,
    session_id INTEGER NOT NULL DEFAULT 0,
    feedback_type TEXT NOT NULL DEFAULT '',
    evaluation TEXT NOT NULL DEFAULT 'neutral',
    score_after INTEGER NOT NULL DEFAULT 50
        CHECK (score_after BETWEEN 0 AND 100),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_daily_swipe_usage_date
    ON daily_swipe_usage (utc_date, user_id);
CREATE INDEX IF NOT EXISTS idx_interaction_actor_time
    ON interaction_events (actor_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_interaction_target_time
    ON interaction_events (target_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_profile_vibe_answers_user_question
    ON profile_vibe_answers (user_id, question_id);
CREATE INDEX IF NOT EXISTS idx_daily_vibe_questions_expiry
    ON daily_vibe_questions (utc_date);
CREATE INDEX IF NOT EXISTS idx_daily_vibe_answers_user_slot
    ON daily_vibe_profile_answers (user_id, concept_id);
CREATE INDEX IF NOT EXISTS idx_daily_match_vibe_answers_pair
    ON daily_match_vibe_answers (match_id, utc_date, concept_id, user_id);
CREATE INDEX IF NOT EXISTS idx_candidate_cache_user_rank
    ON candidate_cache (user_id, rank);
CREATE INDEX IF NOT EXISTS idx_candidate_cache_expiry
    ON candidate_cache (expires_at);
CREATE INDEX IF NOT EXISTS idx_profile_cache_lru
    ON profile_cache (last_accessed_at, cached_at);
CREATE INDEX IF NOT EXISTS idx_compatibility_cache_expiry
    ON compatibility_cache (expires_at);
CREATE INDEX IF NOT EXISTS idx_step_state_user_status
    ON step_state (user_id, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_outbox_pending_time
    ON outbox (status, created_at);
CREATE INDEX IF NOT EXISTS idx_trust_scores_score
    ON trust_scores (score, user_id);
CREATE INDEX IF NOT EXISTS idx_trust_score_events_user_time
    ON trust_score_events (user_id, created_at);
"""

_ERROR_LOGGER = logging.getLogger("vibely.errors")
_OPERATIONS_LOGGER = logging.getLogger("vibely.operations")


class FeatureStoreError(RuntimeError):
    pass


class FeatureStoreFullError(FeatureStoreError):
    pass


class OutboxConflictError(FeatureStoreError):
    pass


def _utc_timestamp():
    return datetime.now(timezone.utc).replace(tzinfo=None).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _canonical_json(value):
    try:
        encoded = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("Feature-store data must be finite JSON data.") from exc
    if len(encoded.encode("utf-8")) > MAX_EVENT_PAYLOAD_BYTES:
        raise ValueError("Feature-store payload exceeds the configured size limit.")
    return encoded


def _validate_event_id(event_id):
    if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 200:
        raise ValueError("A stable event_id of 1-200 characters is required.")
    return event_id


def _sanitize_cached_profile(profile):
    if not isinstance(profile, dict):
        raise ValueError("Cached profile must be an object.")
    try:
        user_id = int(profile["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Cached profile requires a valid id.") from exc
    if user_id <= 0:
        raise ValueError("Cached profile requires a positive id.")

    sanitized = {"id": user_id}
    for field, limit in _PROFILE_CACHE_TEXT_LIMITS.items():
        value = profile.get(field, "")
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError(f"Cached profile field {field} must be text.")
        sanitized[field] = value[:limit]
    for field in _PROFILE_CACHE_INTEGER_FIELDS:
        value = profile.get(field, 0)
        if field in {"is_approved", "is_blocked", "is_rejected"} and value is None:
            sanitized[field] = None
            continue
        try:
            sanitized[field] = int(value or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Cached profile field {field} must be an integer.") from exc
    for field in _PROFILE_CACHE_FLOAT_FIELDS:
        value = profile.get(field, 0)
        try:
            number = float(value or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Cached profile field {field} must be numeric.") from exc
        if not math.isfinite(number):
            raise ValueError(f"Cached profile field {field} must be finite.")
        if (field == "lat" and not -90 <= number <= 90) or (
            field == "lng" and not -180 <= number <= 180
        ):
            raise ValueError(f"Cached profile field {field} is out of range.")
        sanitized[field] = number
    encoded = _canonical_json(sanitized)
    if len(encoded.encode("utf-8")) > MAX_CACHED_PROFILE_BYTES:
        raise ValueError("Cached profile exceeds the configured size limit.")
    return user_id, encoded


class FeatureStore:
    def __init__(
        self,
        path=None,
        local_primary_path=None,
        max_bytes=LOCAL_DB_LIMIT_BYTES,
        prune_threshold_bytes=LOCAL_DB_PRUNE_THRESHOLD_BYTES,
    ):
        base_dir = Path(__file__).resolve().parent
        configured_path = path or os.getenv(
            "FEATURE_STORE_PATH", str(base_dir / "vibely_features.db")
        )
        self.path = Path(configured_path).expanduser().resolve()
        primary_path = local_primary_path or os.getenv(
            "LOCAL_DB_PATH", "yourmeet.db"
        )
        self.local_primary_path = Path(primary_path).expanduser()
        if not self.local_primary_path.is_absolute():
            self.local_primary_path = (Path.cwd() / self.local_primary_path).resolve()
        self.max_bytes = int(max_bytes)
        self.prune_threshold_bytes = int(prune_threshold_bytes)
        if self.max_bytes <= 0 or not 0 <= self.prune_threshold_bytes <= self.max_bytes:
            raise ValueError("Invalid feature-store storage limits.")
        self._initialized = False

    @property
    def initialized(self):
        return self._initialized

    @contextmanager
    def _connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path), timeout=10)
        try:
            os.chmod(self.path, 0o600)
            connection.execute("PRAGMA busy_timeout=10000")
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise FeatureStoreError("SQLite WAL mode could not be enabled.")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA temp_store=MEMORY")
            connection.execute("PRAGMA cache_size=-8192")
            connection.execute("PRAGMA mmap_size=0")
            connection.execute("PRAGMA journal_size_limit=8388608")
            yield connection
        finally:
            connection.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.footprint_bytes() >= self.max_bytes:
            _ERROR_LOGGER.error("feature store hard storage cap reached at startup")
            raise FeatureStoreFullError(
                "Local database storage is at its hard limit; feature storage is disabled."
            )
        with self._connection() as connection:
            connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            connection.executescript(_SCHEMA)
            self._migrate_trust_schema(connection)
            connection.execute(
                """CREATE INDEX IF NOT EXISTS idx_trust_events_actor_session
                   ON trust_score_events (actor_id, session_id, created_at)"""
            )
            connection.execute("PRAGMA user_version=3")
            connection.commit()
        self._initialized = True
        self._checkpoint()
        self._ensure_capacity(0)
        _OPERATIONS_LOGGER.info("feature store initialized")

    @staticmethod
    def _migrate_trust_schema(connection):
        migrations = {
            "trust_scores": {
                "reachability_adjustment":
                    "INTEGER NOT NULL DEFAULT 0 CHECK (reachability_adjustment BETWEEN -2 AND 2)",
            },
            "trust_score_events": {
                "actor_id": "INTEGER NOT NULL DEFAULT 0",
                "session_id": "INTEGER NOT NULL DEFAULT 0",
                "feedback_type": "TEXT NOT NULL DEFAULT ''",
                "evaluation": "TEXT NOT NULL DEFAULT 'neutral'",
                "score_after":
                    "INTEGER NOT NULL DEFAULT 50 CHECK (score_after BETWEEN 0 AND 100)",
            },
        }
        for table, columns in migrations.items():
            existing = {
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            for name, definition in columns.items():
                if name not in existing:
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
                    )

    def _ensure_initialized(self):
        if not self._initialized:
            self.initialize()

    def _database_paths(self):
        paths = []
        for base in (self.path, self.local_primary_path):
            for suffix in ("", "-wal", "-shm", "-journal"):
                candidate = Path(f"{base}{suffix}")
                if candidate not in paths:
                    paths.append(candidate)
        return paths

    def footprint_bytes(self):
        total = 0
        for path in self._database_paths():
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError as exc:
                raise FeatureStoreError(
                    "Could not measure the local database footprint."
                ) from exc
        return total

    def _checkpoint(self):
        if not self.path.exists():
            return
        with self._connection() as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("PRAGMA incremental_vacuum(0)")

    def prune_expired_caches(self, force=False):
        self._ensure_initialized()
        if not force and self.footprint_bytes() < self.prune_threshold_bytes:
            return {
                "candidate_cache": 0,
                "profile_cache": 0,
                "compatibility_cache": 0,
                "daily_vibe_questions": 0,
                "daily_match_vibe_answers": 0,
                "daily_vibe_comparisons": 0,
            }
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            candidates = connection.execute(
                "DELETE FROM candidate_cache WHERE expires_at<=datetime('now')"
            ).rowcount
            profiles = connection.execute(
                """DELETE FROM profile_cache
                   WHERE cached_at<=datetime('now','-24 hours')"""
            ).rowcount
            compatibility = connection.execute(
                "DELETE FROM compatibility_cache WHERE expires_at<=datetime('now')"
            ).rowcount
            vibe_questions = connection.execute(
                """DELETE FROM daily_vibe_questions
                   WHERE utc_date<date('now','-30 days')"""
            ).rowcount
            vibe_answers = connection.execute(
                """DELETE FROM daily_match_vibe_answers
                   WHERE utc_date<date('now','-30 days')
                     AND NOT EXISTS (
                       SELECT 1 FROM outbox o
                       WHERE o.event_id='daily-vibe:'||match_id||':'||user_id
                         ||':'||utc_date||':'||concept_id
                         AND o.status='pending'
                     )"""
            ).rowcount
            vibe_comparisons = connection.execute(
                """DELETE FROM daily_vibe_comparisons
                   WHERE utc_date<date('now','-30 days')
                     AND NOT EXISTS (
                       SELECT 1 FROM outbox o
                       WHERE o.event_id LIKE 'daily-vibe:'||match_id||':%:'
                         ||utc_date||':'||concept_id
                         AND o.status='pending'
                     )"""
            ).rowcount
            connection.commit()
        self._checkpoint()
        removed = {
            "candidate_cache": max(0, candidates),
            "profile_cache": max(0, profiles),
            "compatibility_cache": max(0, compatibility),
            "daily_vibe_questions": max(0, vibe_questions),
            "daily_match_vibe_answers": max(0, vibe_answers),
            "daily_vibe_comparisons": max(0, vibe_comparisons),
        }
        if sum(removed.values()):
            _OPERATIONS_LOGGER.info(
                "expired feature caches pruned candidates=%d profiles=%d compatibility=%d daily_vibe_questions=%d daily_vibe_answers=%d daily_vibe_comparisons=%d",
                removed["candidate_cache"],
                removed["profile_cache"],
                removed["compatibility_cache"],
                removed["daily_vibe_questions"],
                removed["daily_match_vibe_answers"],
                removed["daily_vibe_comparisons"],
            )
        return removed

    def _ensure_capacity(self, estimated_write_bytes):
        estimated = max(0, int(estimated_write_bytes))
        current = self.footprint_bytes()
        if (
            current >= self.prune_threshold_bytes
            or current + estimated >= self.prune_threshold_bytes
        ):
            self.prune_expired_caches(force=True)
            current = self.footprint_bytes()
        reserve = min(LOCAL_DB_HEADROOM_BYTES, max(1, self.max_bytes // 100))
        if current + estimated + reserve > self.max_bytes:
            self.prune_expired_caches(force=True)
            current = self.footprint_bytes()
        if current + estimated + reserve > self.max_bytes:
            _ERROR_LOGGER.error("feature store hard storage cap reached")
            raise FeatureStoreFullError(
                "Feature storage is at its hard limit; optional feature writes are paused."
            )

    def _write(self, estimated_write_bytes, operation):
        self._ensure_initialized()
        self._ensure_capacity(estimated_write_bytes)
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                result = operation(connection)
                if self.footprint_bytes() > self.max_bytes:
                    raise FeatureStoreFullError(
                        "Feature storage reached its hard limit during a write."
                    )
                connection.commit()
        except Exception:
            self._checkpoint()
            raise
        self._checkpoint()
        if self.footprint_bytes() > self.max_bytes:
            self.prune_expired_caches(force=True)
            if self.footprint_bytes() > self.max_bytes:
                raise FeatureStoreFullError(
                    "Feature storage is at its hard limit; optional feature writes are paused."
                )
        return result

    def complete_step(
        self,
        user_id,
        step_key,
        state,
        event_id,
        event_type="step.completed",
        event_data=None,
    ):
        self._ensure_initialized()
        _validate_event_id(event_id)
        if not isinstance(step_key, str) or not step_key.strip() or len(step_key) > 120:
            raise ValueError("A valid step_key is required.")
        state_json = _canonical_json(state)
        payload_json = _canonical_json(
            {
                "user_id": int(user_id),
                "step_key": step_key,
                "state": state,
                "data": event_data or {},
            }
        )
        entity_id = f"{int(user_id)}:{step_key}"
        estimated = len(state_json.encode("utf-8")) + len(payload_json.encode("utf-8")) + 65536

        def persist(connection):
            existing = connection.execute(
                "SELECT entity_type,entity_id,payload_json FROM outbox WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if existing:
                if existing != (event_type, entity_id, payload_json):
                    raise OutboxConflictError(
                        "The event_id already identifies different step data."
                    )
                return event_id
            now = _utc_timestamp()
            connection.execute(
                """INSERT INTO step_state
                   (user_id,step_key,state_json,status,completion_event_id,
                    updated_at,completed_at)
                   VALUES (?,?,?,'completed',?,?,?)
                   ON CONFLICT(user_id,step_key) DO UPDATE SET
                     state_json=excluded.state_json,
                     status='completed',
                     completion_event_id=excluded.completion_event_id,
                     updated_at=excluded.updated_at,
                     completed_at=excluded.completed_at""",
                (int(user_id), step_key, state_json, event_id, now, now),
            )
            connection.execute(
                """INSERT INTO outbox
                   (event_id,entity_type,entity_id,payload_json,status,created_at)
                   VALUES (?,?,?,?,'pending',?)""",
                (event_id, event_type, entity_id, payload_json, now),
            )
            return event_id

        event = self._write(estimated, persist)
        _OPERATIONS_LOGGER.info("completed feature step queued for sync")
        return event

    def get_step(self, user_id, step_key):
        self._ensure_initialized()
        with self._connection() as connection:
            row = connection.execute(
                """SELECT state_json,status,completion_event_id,updated_at,completed_at
                   FROM step_state WHERE user_id=? AND step_key=?""",
                (int(user_id), step_key),
            ).fetchone()
        if not row:
            return None
        return {
            "state": json.loads(row[0]),
            "status": row[1],
            "event_id": row[2],
            "updated_at": row[3],
            "completed_at": row[4],
        }

    def seed_profile_vibe_questions(self, questions):
        self._ensure_initialized()
        encoded = []
        for question in questions:
            question_id = question.get("question_id")
            version = int(question.get("version", 0))
            prompt = question.get("prompt")
            if (
                not isinstance(question_id, str)
                or not question_id.strip()
                or len(question_id) > 80
                or version < 1
                or not isinstance(prompt, str)
                or not prompt.strip()
            ):
                raise ValueError("Invalid versioned profile vibe question.")
            encoded.append((
                question_id,
                version,
                prompt,
                _canonical_json(question.get("answer_options", [])),
                _canonical_json(question.get("tags", [])),
            ))
        estimated = sum(len(item[2].encode("utf-8")) + len(item[3]) + len(item[4])
                        for item in encoded) + 16384

        def persist(connection):
            now = _utc_timestamp()
            for item in encoded:
                connection.execute(
                    """UPDATE profile_vibe_questions SET active=0
                       WHERE question_id=? AND version<>? AND active=1""",
                    (item[0], item[1]),
                )
                connection.execute(
                    """INSERT OR IGNORE INTO profile_vibe_questions
                       (question_id,version,prompt,answer_options_json,tags_json,active,updated_at)
                       VALUES (?,?,?,?,?,1,?)""",
                    (*item, now),
                )
                connection.execute(
                    """UPDATE profile_vibe_questions SET active=1
                       WHERE question_id=? AND version=? AND active=0""",
                    (item[0], item[1]),
                )
            return len(encoded)

        return self._write(estimated, persist)

    def get_profile_vibe_questions(self):
        self._ensure_initialized()
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT question_id,version,prompt,answer_options_json,tags_json
                   FROM profile_vibe_questions WHERE active=1
                   ORDER BY question_id,version DESC"""
            ).fetchall()
        latest = {}
        for question_id, version, prompt, options_json, tags_json in rows:
            latest.setdefault(question_id, {
                "question_id": question_id,
                "version": version,
                "prompt": prompt,
                "answer_options": json.loads(options_json),
                "tags": json.loads(tags_json),
            })
        return list(latest.values())

    def save_profile_vibe_answer(
        self, user_id, question_id, version, answer_key, tags, event_id
    ):
        self._ensure_initialized()
        _validate_event_id(event_id)
        if not isinstance(question_id, str) or not question_id.strip():
            raise ValueError("A valid question_id is required.")
        if not isinstance(answer_key, str) or not answer_key.strip():
            raise ValueError("A valid answer_key is required.")
        user_id, version = int(user_id), int(version)
        tags_json = _canonical_json(sorted(set(tags)))
        step_key = f"profile-vibe:{question_id}:v{version}"
        state = {
            "question_id": question_id,
            "version": version,
            "answer_key": answer_key,
            "tags": json.loads(tags_json),
        }
        state_json = _canonical_json(state)
        entity_id = f"{user_id}:{question_id}:v{version}"
        payload_json = _canonical_json({"user_id": user_id, **state})
        estimated = len(state_json) + len(payload_json) + 32768

        def persist(connection):
            question = connection.execute(
                """SELECT answer_options_json FROM profile_vibe_questions
                   WHERE question_id=? AND version=? AND active=1""",
                (question_id, version),
            ).fetchone()
            if not question:
                raise ValueError("The selected profile vibe question is unavailable.")
            options = json.loads(question[0])
            option = next(
                (item for item in options if item.get("key") == answer_key),
                None,
            )
            if not option or sorted(set(option.get("tags", []))) != json.loads(tags_json):
                raise ValueError("The selected answer does not match the question.")
            existing = connection.execute(
                "SELECT entity_type,entity_id,payload_json FROM outbox WHERE event_id=?",
                (event_id,),
            ).fetchone()
            expected = ("profile_vibe.answer", entity_id, payload_json)
            if existing:
                if existing != expected:
                    raise OutboxConflictError(
                        "The event_id already identifies a different vibe answer."
                    )
                return event_id
            now = _utc_timestamp()
            connection.execute(
                """INSERT INTO profile_vibe_answers
                   (user_id,question_id,version,answer_key,tags_json,updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(user_id,question_id,version) DO UPDATE SET
                     answer_key=excluded.answer_key,tags_json=excluded.tags_json,
                     updated_at=excluded.updated_at""",
                (user_id, question_id, version, answer_key, tags_json, now),
            )
            connection.execute(
                """INSERT INTO step_state
                   (user_id,step_key,state_json,status,completion_event_id,
                    updated_at,completed_at)
                   VALUES (?,?,?,'completed',?,?,?)
                   ON CONFLICT(user_id,step_key) DO UPDATE SET
                     state_json=excluded.state_json,status='completed',
                     completion_event_id=excluded.completion_event_id,
                     updated_at=excluded.updated_at,completed_at=excluded.completed_at""",
                (user_id, step_key, state_json, event_id, now, now),
            )
            connection.execute(
                """INSERT INTO outbox
                   (event_id,entity_type,entity_id,payload_json,status,created_at)
                   VALUES (?,?,?,?,'pending',?)""",
                (event_id, *expected, now),
            )
            connection.execute(
                """DELETE FROM candidate_cache
                   WHERE user_id=? OR candidate_id=?""",
                (user_id, user_id),
            )
            connection.execute(
                """DELETE FROM compatibility_cache
                   WHERE user_low_id=? OR user_high_id=?""",
                (user_id, user_id),
            )
            return event_id

        result = self._write(estimated, persist)
        _OPERATIONS_LOGGER.info("profile vibe answer saved")
        return result

    def get_profile_vibe_answers(self, user_id):
        self._ensure_initialized()
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT a.question_id,a.version,a.answer_key,a.tags_json
                   FROM profile_vibe_answers a
                   JOIN profile_vibe_questions q
                     ON q.question_id=a.question_id AND q.version=a.version
                   WHERE a.user_id=? AND q.active=1""",
                (int(user_id),),
            ).fetchall()
        return {
            question_id: {
                "version": version,
                "answer_key": answer_key,
                "tags": json.loads(tags_json),
            }
            for question_id, version, answer_key, tags_json in rows
        }

    def get_daily_vibe_question(self, utc_date, concept_id, language, version):
        self._ensure_initialized()
        with self._connection() as connection:
            row = connection.execute(
                """SELECT category,content_language,question,option_a,option_b
                   FROM daily_vibe_questions
                   WHERE utc_date=? AND concept_id=? AND language=? AND version=?""",
                (str(utc_date), str(concept_id), str(language), int(version)),
            ).fetchone()
        if not row:
            return None
        return {
            "date": str(utc_date),
            "concept_id": str(concept_id),
            "requested_language": str(language),
            "version": int(version),
            "category": row[0],
            "language": row[1],
            "content_language": row[1],
            "question": row[2],
            "option_a": row[3],
            "option_b": row[4],
        }

    def cache_daily_vibe_question(self, question):
        self._ensure_initialized()
        required = (
            "utc_date", "concept_id", "language", "version", "category",
            "question", "option_a", "option_b",
        )
        if not isinstance(question, dict) or any(
            key not in question for key in required
        ):
            raise ValueError("A complete localized vibe question is required.")
        requested_language = str(
            question.get("requested_language", question["language"])
        )
        content_language = str(
            question.get("content_language", question["language"])
        )
        values = (
            str(question["utc_date"]),
            str(question["concept_id"]),
            requested_language,
            int(question["version"]),
            str(question["category"]),
            content_language,
            str(question["question"]).strip(),
            str(question["option_a"]).strip(),
            str(question["option_b"]).strip(),
        )
        if (
            len(values[1]) > 80
            or len(values[2]) > 16
            or len(values[4]) > 64
            or len(values[5]) > 16
            or any(not value or len(value) > 500 for value in values[6:])
        ):
            raise ValueError("Localized vibe question fields are invalid.")
        estimated = sum(
            len(str(value).encode("utf-8")) for value in values
        ) + 16384

        def persist(connection):
            connection.execute(
                """INSERT OR IGNORE INTO daily_vibe_questions
                   (utc_date,concept_id,language,version,category,content_language,
                    question,option_a,option_b,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (*values, _utc_timestamp()),
            )
            return connection.execute(
                """SELECT category,content_language,question,option_a,option_b
                   FROM daily_vibe_questions
                   WHERE utc_date=? AND concept_id=? AND language=? AND version=?""",
                values[:4],
            ).fetchone()

        row = self._write(estimated, persist)
        return {
            "date": values[0],
            "concept_id": values[1],
            "requested_language": values[2],
            "version": values[3],
            "category": row[0],
            "language": row[1],
            "content_language": row[1],
            "question": row[2],
            "option_a": row[3],
            "option_b": row[4],
        }

    def get_daily_vibe_profile_answers(self, user_id):
        self._ensure_initialized()
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT concept_id,version,answer_key,tags_json
                   FROM daily_vibe_profile_answers WHERE user_id=?""",
                (int(user_id),),
            ).fetchall()
        return {
            f"daily:{concept_id}": {
                "version": version,
                "answer_key": answer_key,
                "tags": json.loads(tags_json),
            }
            for concept_id, version, answer_key, tags_json in rows
        }

    def get_daily_match_vibe_answer(
        self, match_id, user_id, utc_date, concept_id
    ):
        self._ensure_initialized()
        with self._connection() as connection:
            row = connection.execute(
                """SELECT answer_key,language FROM daily_match_vibe_answers
                   WHERE match_id=? AND user_id=? AND utc_date=? AND concept_id=?""",
                (
                    int(match_id), int(user_id), str(utc_date), str(concept_id),
                ),
            ).fetchone()
        if not row:
            return None
        return {"answer_key": row[0], "language": row[1]}

    def get_daily_vibe_score(self, match_id):
        self._ensure_initialized()
        with self._connection() as connection:
            row = connection.execute(
                "SELECT asked,matched FROM daily_vibe_scores WHERE match_id=?",
                (int(match_id),),
            ).fetchone()
        return tuple(row) if row else None

    def seed_daily_vibe_score(self, match_id, asked, matched):
        self._ensure_initialized()
        match_id = int(match_id)
        asked = max(0, int(asked))
        matched = min(asked, max(0, int(matched)))

        def persist(connection):
            connection.execute(
                """INSERT OR IGNORE INTO daily_vibe_scores
                   (match_id,asked,matched) VALUES (?,?,?)""",
                (match_id, asked, matched),
            )

        self._write(8192, persist)

    def record_daily_match_vibe_answer(
        self,
        user_id,
        partner_id,
        match_id,
        utc_date,
        concept_id,
        version,
        answer_key,
        tags,
        language,
        event_id,
    ):
        self._ensure_initialized()
        _validate_event_id(event_id)
        user_id, partner_id, match_id = (
            int(user_id), int(partner_id), int(match_id)
        )
        utc_date, concept_id = str(utc_date), str(concept_id)
        language, answer_key = str(language), str(answer_key)
        version = int(version)
        tags_json = _canonical_json(sorted(set(tags)))
        if (
            user_id <= 0 or partner_id <= 0 or user_id == partner_id
            or match_id <= 0 or not concept_id or len(concept_id) > 80
            or not answer_key or len(answer_key) > 80 or len(language) > 16
            or version < 1
        ):
            raise ValueError("Daily vibe answer fields are invalid.")
        payload_json = _canonical_json({
            "user_id": user_id,
            "match_id": match_id,
            "utc_date": utc_date,
            "concept_id": concept_id,
            "version": version,
            "answer_key": answer_key,
            "tags": json.loads(tags_json),
            "language": language,
        })
        entity_id = f"{user_id}:{match_id}:{utc_date}:{concept_id}"
        estimated = len(payload_json.encode("utf-8")) + len(tags_json) + 32768

        def persist(connection):
            existing = connection.execute(
                """SELECT answer_key,language FROM daily_match_vibe_answers
                   WHERE match_id=? AND user_id=? AND utc_date=? AND concept_id=?""",
                (match_id, user_id, utc_date, concept_id),
            ).fetchone()
            if existing:
                return {
                    "already_answered": True,
                    "answer_key": existing[0],
                    "language": existing[1],
                }
            event = connection.execute(
                "SELECT entity_type,entity_id,payload_json FROM outbox WHERE event_id=?",
                (event_id,),
            ).fetchone()
            expected = ("daily_vibe.answer", entity_id, payload_json)
            if event and event != expected:
                raise OutboxConflictError(
                    "The event_id already identifies a different daily vibe answer."
                )
            now = _utc_timestamp()
            connection.execute(
                """INSERT INTO daily_match_vibe_answers
                   (match_id,user_id,utc_date,concept_id,version,answer_key,
                    language,created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    match_id, user_id, utc_date, concept_id, version,
                    answer_key, language, now,
                ),
            )
            connection.execute(
                """INSERT INTO daily_vibe_profile_answers
                   (user_id,concept_id,version,answer_key,tags_json,updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(user_id,concept_id) DO UPDATE SET
                     version=excluded.version,answer_key=excluded.answer_key,
                     tags_json=excluded.tags_json,updated_at=excluded.updated_at""",
                (user_id, concept_id, version, answer_key, tags_json, now),
            )
            if not event:
                connection.execute(
                    """INSERT INTO outbox
                       (event_id,entity_type,entity_id,payload_json,status,created_at)
                       VALUES (?,?,?,?,'pending',?)""",
                    (event_id, *expected, now),
                )
            partner = connection.execute(
                """SELECT answer_key FROM daily_match_vibe_answers
                   WHERE match_id=? AND user_id=? AND utc_date=? AND concept_id=?""",
                (match_id, partner_id, utc_date, concept_id),
            ).fetchone()
            connection.execute(
                """DELETE FROM candidate_cache
                   WHERE user_id=? OR candidate_id=?""",
                (user_id, user_id),
            )
            connection.execute(
                """DELETE FROM compatibility_cache
                   WHERE user_low_id=? OR user_high_id=?""",
                (user_id, user_id),
            )
            if not partner:
                return {"already_answered": False, "waiting": True}

            matched = int(answer_key == partner[0])
            comparison = connection.execute(
                """INSERT OR IGNORE INTO daily_vibe_comparisons
                   (match_id,utc_date,concept_id,matched,created_at)
                   VALUES (?,?,?,?,?)""",
                (match_id, utc_date, concept_id, matched, now),
            )
            if comparison.rowcount:
                connection.execute(
                    """INSERT INTO daily_vibe_scores (match_id,asked,matched)
                       VALUES (?,1,?)
                       ON CONFLICT(match_id) DO UPDATE SET
                         asked=asked+1,matched=matched+excluded.matched""",
                    (match_id, matched),
                )
            score = connection.execute(
                "SELECT asked,matched FROM daily_vibe_scores WHERE match_id=?",
                (match_id,),
            ).fetchone()
            return {
                "already_answered": False,
                "waiting": False,
                "matched": bool(matched),
                "partner_answer_key": partner[0],
                "asked": score[0],
                "matched_count": score[1],
            }

        result = self._write(estimated, persist)
        _OPERATIONS_LOGGER.info("daily match vibe answer saved")
        return result

    def apply_chat_feedback(
        self, target_id, actor_id, session_id, feedback_type, evaluation, event_id
    ):
        self._ensure_initialized()
        _validate_event_id(event_id)
        target_id, actor_id, session_id = (
            int(target_id), int(actor_id), int(session_id)
        )
        if target_id <= 0 or actor_id <= 0 or session_id <= 0 or target_id == actor_id:
            raise ValueError("Valid distinct users and a chat session are required.")
        if feedback_type not in {"awkward", "grateful"}:
            raise ValueError("Unsupported chat feedback signal.")
        if evaluation not in {
            "supportive",
            "neutral",
            "concerning",
            "partner_contributed",
            "reporter_misuse",
            "mutual_or_unclear",
        }:
            raise ValueError("Unsupported chat feedback evaluation.")
        if feedback_type != "awkward" and evaluation in {
            "partner_contributed",
            "reporter_misuse",
            "mutual_or_unclear",
        }:
            raise ValueError(
                "Attribution evaluations are only valid for awkward feedback."
            )

        score_subject_id = (
            actor_id
            if feedback_type == "awkward" and evaluation == "reporter_misuse"
            else target_id
        )
        if feedback_type == "grateful" and evaluation == "supportive":
            requested_delta = 2
        elif feedback_type == "grateful" and evaluation == "neutral":
            requested_delta = 1
        elif feedback_type == "awkward" and evaluation in {
            "concerning",
            "partner_contributed",
        }:
            requested_delta = -2
        elif evaluation == "reporter_misuse":
            requested_delta = -1
        else:
            requested_delta = 0
        reason = (
            "chat_feedback_misuse"
            if evaluation == "reporter_misuse"
            else f"chat_{feedback_type}"
        )

        def persist(connection):
            existing = connection.execute(
                """SELECT user_id,actor_id,session_id,feedback_type,evaluation
                   FROM trust_score_events WHERE event_id=?""",
                (event_id,),
            ).fetchone()
            expected = (
                score_subject_id,
                actor_id,
                session_id,
                feedback_type,
                evaluation,
            )
            if existing:
                if existing != expected:
                    raise OutboxConflictError(
                        "The event_id already identifies different chat feedback."
                    )
                current = connection.execute(
                    """SELECT score,reachability_adjustment FROM trust_scores
                       WHERE user_id=?""",
                    (score_subject_id,),
                ).fetchone()
                return {
                    "status": "duplicate",
                    "score": current[0] if current else 50,
                    "reachability_adjustment": current[1] if current else 0,
                    "delta": 0,
                }

            recent = connection.execute(
                """SELECT 1 FROM trust_score_events
                   WHERE actor_id=? AND session_id=?
                     AND created_at>=datetime('now','-6 hours')
                   LIMIT 1""",
                (actor_id, session_id),
            ).fetchone()
            if recent:
                return {"status": "cooldown", "score": None, "delta": 0}
            daily_count = connection.execute(
                """SELECT COUNT(*) FROM trust_score_events
                   WHERE actor_id=? AND created_at>=datetime('now','start of day')""",
                (actor_id,),
            ).fetchone()[0]
            if daily_count >= 3:
                return {"status": "rate_limited", "score": None, "delta": 0}

            connection.execute(
                """INSERT OR IGNORE INTO trust_scores
                   (user_id,score,reachability_adjustment,updated_at)
                   VALUES (?,50,0,?)""",
                (score_subject_id, _utc_timestamp()),
            )
            current_score, current_reachability = connection.execute(
                """SELECT score,reachability_adjustment FROM trust_scores
                   WHERE user_id=?""",
                (score_subject_id,),
            ).fetchone()
            updated_score = max(0, min(100, current_score + requested_delta))
            applied_delta = updated_score - current_score
            reachability_delta = (
                1 if applied_delta > 0 else -1 if applied_delta < 0 else 0
            )
            updated_reachability = max(
                -2, min(2, current_reachability + reachability_delta)
            )
            now = _utc_timestamp()
            connection.execute(
                """UPDATE trust_scores
                   SET score=?,reachability_adjustment=?,updated_at=?
                   WHERE user_id=?""",
                (updated_score, updated_reachability, now, score_subject_id),
            )
            connection.execute(
                """INSERT INTO trust_score_events
                   (event_id,user_id,delta,reason,actor_id,session_id,
                    feedback_type,evaluation,score_after,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    event_id, score_subject_id, applied_delta, reason, actor_id,
                    session_id, feedback_type, evaluation, updated_score, now,
                ),
            )
            connection.execute(
                """DELETE FROM candidate_cache
                   WHERE user_id IN (
                       SELECT user_id FROM candidate_cache WHERE candidate_id=?
                   )""",
                (score_subject_id,),
            )
            payload_json = _canonical_json({
                "user_id": score_subject_id,
                "score_subject_id": score_subject_id,
                "reported_target_id": target_id,
                "actor_id": actor_id,
                "session_id": session_id,
                "feedback_type": feedback_type,
                "evaluation": evaluation,
                "delta": applied_delta,
                "score": updated_score,
                "reachability_adjustment": updated_reachability,
            })
            connection.execute(
                """INSERT INTO outbox
                   (event_id,entity_type,entity_id,payload_json,status,created_at)
                   VALUES (?,'trust_score.update',?,?,'pending',?)""",
                (event_id, str(score_subject_id), payload_json, now),
            )
            return {
                "status": "applied",
                "score": updated_score,
                "reachability_adjustment": updated_reachability,
                "delta": applied_delta,
            }

        result = self._write(32768, persist)
        if result["status"] == "applied":
            _OPERATIONS_LOGGER.info("chat trust feedback applied")
        return result

    def check_chat_feedback_eligibility(self, actor_id, session_id, event_id):
        self._ensure_initialized()
        _validate_event_id(event_id)
        actor_id, session_id = int(actor_id), int(session_id)
        with self._connection() as connection:
            if connection.execute(
                "SELECT 1 FROM trust_score_events WHERE event_id=?",
                (event_id,),
            ).fetchone():
                return "duplicate"
            if connection.execute(
                """SELECT 1 FROM trust_score_events
                   WHERE actor_id=? AND session_id=?
                     AND created_at>=datetime('now','-6 hours') LIMIT 1""",
                (actor_id, session_id),
            ).fetchone():
                return "cooldown"
            count = connection.execute(
                """SELECT COUNT(*) FROM trust_score_events
                   WHERE actor_id=? AND created_at>=datetime('now','start of day')""",
                (actor_id,),
            ).fetchone()[0]
        return "rate_limited" if count >= 3 else "ready"

    def get_trust_scores(self, user_ids):
        self._ensure_initialized()
        ids = list(dict.fromkeys(int(user_id) for user_id in user_ids))
        if not ids:
            return {}
        scores = {
            user_id: {"score": 50, "reachability_adjustment": 0}
            for user_id in ids
        }
        with self._connection() as connection:
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = connection.execute(
                    f"""SELECT user_id,score,reachability_adjustment
                        FROM trust_scores WHERE user_id IN ({placeholders})""",
                    batch,
                ).fetchall()
                scores.update({
                    user_id: {
                        "score": max(0, min(100, int(score))),
                        "reachability_adjustment": max(
                            -2, min(2, int(adjustment))
                        ),
                    }
                    for user_id, score, adjustment in rows
                })
        return scores

    def get_trust_breakdown(self, user_id):
        self._ensure_initialized()
        user_id = int(user_id)
        with self._connection() as connection:
            row = connection.execute(
                """SELECT score,reachability_adjustment
                   FROM trust_scores WHERE user_id=?""",
                (user_id,),
            ).fetchone()
            counts = connection.execute(
                """SELECT feedback_type,COUNT(*) FROM trust_score_events
                   WHERE user_id=? GROUP BY feedback_type""",
                (user_id,),
            ).fetchall()
        feedback_counts = {kind: count for kind, count in counts}
        score = max(0, min(100, int(row[0]))) if row else 50
        reachability = (
            max(-2, min(2, int(row[1]))) if row else 0
        )
        return {
            "score": score,
            "reachability_adjustment": reachability,
            "grateful_count": int(feedback_counts.get("grateful", 0)),
            "awkward_count": int(feedback_counts.get("awkward", 0)),
        }

    def invalidate_candidate_cache(self, user_id=None, candidate_id=None):
        self._ensure_initialized()
        clauses = []
        params = []
        if user_id is not None:
            clauses.append("user_id=?")
            params.append(int(user_id))
        if candidate_id is not None:
            clauses.append("candidate_id=?")
            params.append(int(candidate_id))
        if not clauses:
            raise ValueError("At least one cache owner or candidate is required.")
        with self._connection() as connection:
            cursor = connection.execute(
                f"DELETE FROM candidate_cache WHERE {' OR '.join(clauses)}",
                params,
            )
            connection.commit()
        return max(0, cursor.rowcount)

    def invalidate_user_profile(self, user_id):
        self._ensure_initialized()
        user_id = int(user_id)
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM profile_cache WHERE user_id=?", (user_id,)
            )
            connection.execute(
                "DELETE FROM candidate_cache WHERE user_id=? OR candidate_id=?",
                (user_id, user_id),
            )
            connection.execute(
                "DELETE FROM compatibility_cache WHERE user_low_id=? OR user_high_id=?",
                (user_id, user_id),
            )
            connection.commit()

    def invalidate_profile_cache(self, user_id=None):
        self._ensure_initialized()
        with self._connection() as connection:
            if user_id is None:
                connection.execute("DELETE FROM profile_cache")
                connection.execute("DELETE FROM candidate_cache")
                connection.execute("DELETE FROM compatibility_cache")
            else:
                user_id = int(user_id)
                connection.execute(
                    "DELETE FROM profile_cache WHERE user_id=?", (user_id,)
                )
                connection.execute(
                    "DELETE FROM candidate_cache WHERE user_id=? OR candidate_id=?",
                    (user_id, user_id),
                )
                connection.execute(
                    "DELETE FROM compatibility_cache WHERE user_low_id=? OR user_high_id=?",
                    (user_id, user_id),
                )
            connection.commit()

    def cache_profiles(self, profiles, max_rows=MAX_CACHED_PROFILE_ROWS):
        self._ensure_initialized()
        if isinstance(max_rows, bool) or not 1 <= int(max_rows) <= MAX_CACHED_PROFILE_ROWS:
            raise ValueError(
                f"Profile cache row limit must be between 1 and {MAX_CACHED_PROFILE_ROWS}."
            )
        entries = [_sanitize_cached_profile(profile) for profile in profiles]
        if not entries:
            return 0
        estimated = sum(len(encoded.encode("utf-8")) for _, encoded in entries) + 65536

        def persist(connection):
            now = _utc_timestamp()
            connection.executemany(
                """INSERT INTO profile_cache
                   (user_id,profile_json,cached_at,last_accessed_at)
                   VALUES (?,?,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET
                     profile_json=excluded.profile_json,
                     cached_at=excluded.cached_at,
                     last_accessed_at=excluded.last_accessed_at""",
                [(user_id, encoded, now, now) for user_id, encoded in entries],
            )
            connection.execute(
                """DELETE FROM profile_cache
                   WHERE user_id IN (
                     SELECT user_id FROM profile_cache
                     ORDER BY last_accessed_at DESC,cached_at DESC,user_id DESC
                     LIMIT -1 OFFSET ?
                   )""",
                (int(max_rows),),
            )
            return len(entries)

        count = self._write(estimated, persist)
        _OPERATIONS_LOGGER.info("profile cache updated count=%d", count)
        return count

    def get_profile_cache(self, user_id, ttl_seconds=PROFILE_CACHE_TTL_SECONDS):
        self._ensure_initialized()
        if isinstance(ttl_seconds, bool) or not 1 <= int(ttl_seconds) <= 86_400:
            raise ValueError("Profile cache TTL must be between 1 second and 24 hours.")
        user_id = int(user_id)
        with self._connection() as connection:
            row = connection.execute(
                """SELECT profile_json,cached_at FROM profile_cache
                   WHERE user_id=? AND cached_at>datetime('now',?)""",
                (user_id, f"-{int(ttl_seconds)} seconds"),
            ).fetchone()
            if not row:
                return None
            connection.execute(
                "UPDATE profile_cache SET last_accessed_at=? WHERE user_id=?",
                (_utc_timestamp(), user_id),
            )
            connection.commit()
        profile = json.loads(row[0])
        profile["cached_at"] = row[1]
        return profile

    def get_cached_profiles(
        self,
        ttl_seconds=PROFILE_CACHE_TTL_SECONDS,
        limit=MAX_CACHED_PROFILE_ROWS,
    ):
        self._ensure_initialized()
        if isinstance(ttl_seconds, bool) or not 1 <= int(ttl_seconds) <= 86_400:
            raise ValueError("Profile cache TTL must be between 1 second and 24 hours.")
        if isinstance(limit, bool) or not 1 <= int(limit) <= MAX_CACHED_PROFILE_ROWS:
            raise ValueError(
                f"Profile cache read limit must be between 1 and {MAX_CACHED_PROFILE_ROWS}."
            )
        now = _utc_timestamp()
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT user_id,profile_json,cached_at FROM profile_cache
                   WHERE cached_at>datetime('now',?)
                   ORDER BY last_accessed_at DESC,cached_at DESC,user_id DESC
                   LIMIT ?""",
                (f"-{int(ttl_seconds)} seconds", int(limit)),
            ).fetchall()
            if rows:
                connection.executemany(
                    "UPDATE profile_cache SET last_accessed_at=? WHERE user_id=?",
                    [(now, row[0]) for row in rows],
                )
                connection.commit()
        profiles = []
        for user_id, encoded, cached_at in rows:
            profile = json.loads(encoded)
            profile["cached_at"] = cached_at
            profiles.append(profile)
        return profiles

    def invalidate_interaction(self, actor_id, target_id):
        self._ensure_initialized()
        actor_id, target_id = int(actor_id), int(target_id)
        with self._connection() as connection:
            cursor = connection.execute(
                """DELETE FROM candidate_cache
                   WHERE (user_id=? AND candidate_id=?)
                      OR (user_id=? AND candidate_id=?)""",
                (actor_id, target_id, target_id, actor_id),
            )
            connection.commit()
        return max(0, cursor.rowcount)

    def record_daily_swipe(
        self, user_id, utc_date, event_id, usage_type="included", target_id=None
    ):
        self._ensure_initialized()
        _validate_event_id(event_id)
        try:
            valid_date = isinstance(utc_date, str) and date.fromisoformat(
                utc_date
            ).isoformat() == utc_date
        except ValueError:
            valid_date = False
        if not valid_date:
            raise ValueError("utc_date must be an ISO UTC date.")
        if usage_type not in ("included", "bonus"):
            raise ValueError("usage_type must be 'included' or 'bonus'.")
        target_id = int(target_id) if target_id is not None else None
        metadata_json = _canonical_json({
            "usage_type": usage_type,
            "utc_date": utc_date,
        })
        estimated = len(metadata_json) + 8192

        def persist(connection):
            existing = connection.execute(
                """SELECT actor_id,target_id,event_type,metadata_json
                   FROM interaction_events WHERE event_id=?""",
                (event_id,),
            ).fetchone()
            expected = (int(user_id), target_id, "swipe", metadata_json)
            if existing:
                if existing != expected:
                    raise OutboxConflictError(
                        "The event_id already identifies a different interaction."
                    )
                return False
            inserted = connection.execute(
                """INSERT INTO interaction_events
                   (event_id,actor_id,target_id,event_type,metadata_json,occurred_at)
                   VALUES (?,?,?,'swipe',?,?)""",
                (event_id, int(user_id), target_id, metadata_json, _utc_timestamp()),
            ).rowcount
            if inserted:
                column = "included_used" if usage_type == "included" else "bonus_used"
                connection.execute(
                    f"""INSERT INTO daily_swipe_usage
                       (user_id,utc_date,{column},updated_at)
                       VALUES (?,?,1,?)
                       ON CONFLICT(user_id,utc_date) DO UPDATE SET
                         {column}={column}+1,updated_at=excluded.updated_at""",
                    (int(user_id), utc_date, _utc_timestamp()),
                )
            return bool(inserted)

        recorded = self._write(estimated, persist)
        if recorded:
            _OPERATIONS_LOGGER.info("daily swipe usage recorded")
        return recorded

    def cache_candidates(self, user_id, candidates, ttl_seconds=300, rules_version="1"):
        self._ensure_initialized()
        if not 1 <= int(ttl_seconds) <= 86400:
            raise ValueError("Candidate cache TTL must be between 1 second and 24 hours.")
        if len(candidates) > 10:
            raise ValueError("Candidate cache accepts at most 10 profiles.")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        expires_at = (now + timedelta(seconds=int(ttl_seconds))).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        encoded = [
            (rank, int(candidate["id"]), _canonical_json(candidate))
            for rank, candidate in enumerate(candidates)
        ]
        estimated = sum(len(item[2].encode("utf-8")) for item in encoded) + 65536

        def persist(connection):
            connection.execute("DELETE FROM candidate_cache WHERE user_id=?", (int(user_id),))
            connection.executemany(
                """INSERT INTO candidate_cache
                   (user_id,rank,candidate_id,profile_json,rules_version,cached_at,expires_at)
                   VALUES (?,?,?,?,?,?,?)""",
                [
                    (
                        int(user_id), rank, candidate_id, profile_json,
                        str(rules_version), _utc_timestamp(), expires_at,
                    )
                    for rank, candidate_id, profile_json in encoded
                ],
            )
            return len(encoded)

        count = self._write(estimated, persist)
        _OPERATIONS_LOGGER.info("candidate cache updated count=%d", count)
        return count

    def get_candidate_cache(self, user_id, rules_version=None):
        self._ensure_initialized()
        with self._connection() as connection:
            if rules_version is None:
                rows = connection.execute(
                    """SELECT profile_json FROM candidate_cache
                       WHERE user_id=? AND expires_at>datetime('now')
                       ORDER BY rank""",
                    (int(user_id),),
                ).fetchall()
            else:
                rows = connection.execute(
                    """SELECT profile_json FROM candidate_cache
                       WHERE user_id=? AND rules_version=?
                         AND expires_at>datetime('now')
                       ORDER BY rank""",
                    (int(user_id), str(rules_version)),
                ).fetchall()
        _OPERATIONS_LOGGER.info("candidate cache read count=%d", len(rows))
        return [json.loads(row[0]) for row in rows]

    def pop_candidate_cache(self, user_id, rules_version):
        self._ensure_initialized()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT rank,profile_json FROM candidate_cache
                   WHERE user_id=? AND rules_version=?
                     AND expires_at>datetime('now')
                   ORDER BY rank LIMIT 1""",
                (int(user_id), str(rules_version)),
            ).fetchone()
            if row:
                connection.execute(
                    "DELETE FROM candidate_cache WHERE user_id=? AND rank=?",
                    (int(user_id), row[0]),
                )
            connection.commit()
        return json.loads(row[1]) if row else None

    def cache_compatibility(
        self, user_a, user_b, score, rules_version, highlights, ttl_seconds=3600
    ):
        self._ensure_initialized()
        if not 0 <= float(score) <= 100:
            raise ValueError("Compatibility score must be between 0 and 100.")
        if not 1 <= int(ttl_seconds) <= 604800:
            raise ValueError("Compatibility cache TTL must be between 1 second and 7 days.")
        low, high = sorted((int(user_a), int(user_b)))
        expires_at = (
            datetime.now(timezone.utc).replace(tzinfo=None)
            + timedelta(seconds=int(ttl_seconds))
        ).strftime("%Y-%m-%d %H:%M:%S")
        highlights_json = _canonical_json(highlights)

        def persist(connection):
            connection.execute(
                """INSERT INTO compatibility_cache
                   (user_low_id,user_high_id,rules_version,score,highlights_json,
                    computed_at,expires_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(user_low_id,user_high_id,rules_version) DO UPDATE SET
                     score=excluded.score,highlights_json=excluded.highlights_json,
                     computed_at=excluded.computed_at,expires_at=excluded.expires_at""",
                (
                    low, high, str(rules_version), float(score), highlights_json,
                    _utc_timestamp(), expires_at,
                ),
            )

        self._write(len(highlights_json) + 8192, persist)

    def get_compatibility(self, user_a, user_b, rules_version):
        self._ensure_initialized()
        low, high = sorted((int(user_a), int(user_b)))
        with self._connection() as connection:
            row = connection.execute(
                """SELECT score,highlights_json FROM compatibility_cache
                   WHERE user_low_id=? AND user_high_id=? AND rules_version=?
                     AND expires_at>datetime('now')""",
                (low, high, str(rules_version)),
            ).fetchone()
        if not row:
            return None
        return {"score": row[0], "highlights": json.loads(row[1])}

    def pending_outbox_count(self):
        self._ensure_initialized()
        with self._connection() as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM outbox WHERE status='pending'"
            ).fetchone()[0]

    def _record_outbox_failure(self, event_ids, error_type):
        def persist(connection):
            now = _utc_timestamp()
            connection.executemany(
                """UPDATE outbox SET attempts=attempts+1,last_attempt_at=?,last_error=?
                   WHERE event_id=? AND status='pending'""",
                [(now, error_type[:80], event_id) for event_id in event_ids],
            )

        self._write(8192, persist)

    def sync_outbox_once(self, remote_connection=None, batch_size=MAX_OUTBOX_BATCH_SIZE):
        self._ensure_initialized()
        batch_size = int(batch_size)
        if not 1 <= batch_size <= MAX_OUTBOX_BATCH_SIZE:
            raise ValueError(
                f"batch_size must be between 1 and {MAX_OUTBOX_BATCH_SIZE}."
            )
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT event_id,entity_type,entity_id,payload_json,created_at
                   FROM outbox WHERE status='pending'
                   ORDER BY created_at,event_id LIMIT ?""",
                (batch_size,),
            ).fetchall()
        if not rows:
            return 0

        event_ids = [row[0] for row in rows]
        placeholders = ",".join(["(?,?,?,?,?)"] * len(rows))
        sql = (
            "INSERT INTO feature_events "
            "(event_id,entity_type,entity_id,payload_json,created_at) VALUES "
            + placeholders
            + """ ON CONFLICT(event_id) DO UPDATE SET
                 entity_type=excluded.entity_type,
                 entity_id=excluded.entity_id,
                 payload_json=excluded.payload_json,
                 created_at=excluded.created_at
               WHERE feature_events.entity_type=excluded.entity_type
                 AND feature_events.entity_id=excluded.entity_id
                 AND feature_events.payload_json=excluded.payload_json
                 AND feature_events.created_at=excluded.created_at
               RETURNING event_id"""
        )
        params = tuple(value for row in rows for value in row)
        owned_connection = remote_connection is None
        if owned_connection:
            from database import get_conn
            remote_connection = get_conn()
        try:
            try:
                returned_ids = {
                    row[0] for row in remote_connection.execute(sql, params).fetchall()
                }
                if returned_ids != set(event_ids):
                    raise OutboxConflictError(
                        "A remote event_id already contains different feature data."
                    )
                remote_connection.commit()
            except Exception as exc:
                self._record_outbox_failure(event_ids, type(exc).__name__)
                _ERROR_LOGGER.error(
                    "feature outbox batch sync failed (%s)", type(exc).__name__
                )
                raise

            try:
                def acknowledge(connection):
                    now = _utc_timestamp()
                    connection.executemany(
                        """UPDATE outbox SET status='synced',attempts=attempts+1,
                                  last_error='',last_attempt_at=?,synced_at=?
                           WHERE event_id=? AND status='pending'""",
                        [(now, now, event_id) for event_id in event_ids],
                    )
                self._write(8192, acknowledge)
            except Exception as exc:
                _ERROR_LOGGER.error(
                    "feature outbox acknowledgement failed (%s)", type(exc).__name__
                )
                raise
            self._checkpoint()
            _OPERATIONS_LOGGER.info("feature outbox batch synced count=%d", len(rows))
            return len(rows)
        finally:
            if owned_connection and remote_connection:
                remote_connection.close()


_default_store = None


def get_feature_store():
    global _default_store
    if _default_store is None:
        _default_store = FeatureStore()
    return _default_store
