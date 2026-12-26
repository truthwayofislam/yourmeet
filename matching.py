import json
import logging
import math
from datetime import datetime, timedelta, timezone


GENDER_CODES = frozenset({"man", "woman", "nonbinary", "self_describe"})
PREFERENCE_CODES = GENDER_CODES | {"everyone"}
DISCOVERY_FILTER_THRESHOLD = 15_000
DISCOVERY_RULES_VERSION = "discovery-v3"
_ERROR_LOGGER = logging.getLogger("vibely.errors")

_LEGACY_GENDERS = {"male": "man", "female": "woman"}


def normalize_gender(value: object) -> str:
    if not isinstance(value, str):
        return ""
    normalized = value.strip().lower()
    return _LEGACY_GENDERS.get(normalized, normalized)


def parse_preferences(value: object) -> set[str]:
    if isinstance(value, (list, tuple, set)):
        values = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return set()
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            decoded = [raw]
        values = decoded if isinstance(decoded, list) else [decoded]
    else:
        return set()

    preferences = set()
    for item in values:
        if not isinstance(item, str):
            continue
        preference = _LEGACY_GENDERS.get(item.strip().lower(), item.strip().lower())
        if preference in PREFERENCE_CODES:
            preferences.add(preference)

    if "everyone" in preferences:
        return set(GENDER_CODES)
    return preferences


def is_compatible(
    user_gender: object,
    user_preferences: object,
    candidate_gender: object,
    candidate_preferences: object,
) -> bool:
    user_gender_code = normalize_gender(user_gender)
    candidate_gender_code = normalize_gender(candidate_gender)
    if user_gender_code not in GENDER_CODES or candidate_gender_code not in GENDER_CODES:
        return False

    return (
        candidate_gender_code in parse_preferences(user_preferences)
        and user_gender_code in parse_preferences(candidate_preferences)
    )


def discovery_filters_enabled(db) -> bool:
    from database import DatabaseUnavailableError

    try:
        row = db.execute(
            """SELECT COUNT(*) FROM users
               WHERE is_approved=1
                 AND is_blocked=0
                 AND is_rejected=0
                 AND age>=18"""
        ).fetchone()
    except DatabaseUnavailableError as exc:
        _ERROR_LOGGER.warning(
            "discovery profile count unavailable; enforcing saved filters "
            "error_type=%s",
            type(exc).__name__,
        )
        return True
    if not row:
        raise RuntimeError("Could not determine eligible discovery profile count.")
    return int(row[0] or 0) > DISCOVERY_FILTER_THRESHOLD


def has_location_coordinates(latitude: object, longitude: object) -> bool:
    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(latitude) or not math.isfinite(longitude):
        return False
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return False
    # Older profiles use (0, 0) as the sentinel for an unresolved city.
    return not (latitude == 0 and longitude == 0)


def haversine_distance_km(lat1, lng1, lat2, lng2) -> float:
    if any(value is None or value == "" for value in (lat1, lng1, lat2, lng2)):
        return 0.0
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    )
    a = min(1.0, max(0.0, a))
    return 2 * radius * math.asin(math.sqrt(a))


def candidate_accepts_age(age: object, min_age: object, max_age: object) -> bool:
    try:
        age_value = int(age)
    except (TypeError, ValueError):
        return False

    def filter_value(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    minimum = filter_value(min_age)
    maximum = filter_value(max_age)
    return not (minimum and age_value < minimum) and not (
        maximum and age_value > maximum
    )


def parse_discovery_filters(
    min_age: object, max_age: object, max_distance: object
) -> tuple[int, int, int]:
    def parse(value, name, maximum):
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a whole number.")
        if isinstance(value, int):
            parsed = value
        elif (
            isinstance(value, str)
            and value.strip().isascii()
            and value.strip().isdigit()
        ):
            parsed = int(value.strip())
        else:
            raise ValueError(f"{name} must be a whole number.")
        if not 0 <= parsed <= maximum:
            raise ValueError(f"{name} must be between 0 and {maximum}.")
        if name in {"min_age", "max_age"} and parsed != 0 and parsed < 18:
            raise ValueError(f"{name} must be 0 (any) or at least 18.")
        return parsed

    minimum = parse(min_age, "min_age", 100)
    maximum = parse(max_age, "max_age", 100)
    distance = parse(max_distance, "max_distance", 500)
    if minimum and maximum and minimum > maximum:
        raise ValueError("min_age cannot be greater than max_age.")
    return minimum, maximum, distance


def interest_overlap_count(first: object, second: object) -> int:
    def values(value):
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return set()
            try:
                value = json.loads(raw)
            except json.JSONDecodeError:
                value = [raw]
        if not isinstance(value, (list, tuple, set)):
            return set()
        return {
            item.strip().casefold()
            for item in value
            if isinstance(item, str) and item.strip()
        }

    return len(values(first) & values(second))


def cached_discovery_rows(
    profiles,
    columns,
    excluded_ids,
    min_age,
    max_age,
    liked_me,
    boosted_ids=(),
    now=None,
):
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    recent_cutoff = now - timedelta(hours=72)
    excluded_ids = set(excluded_ids)
    liked_me = set(liked_me)
    boosted_ids = set(boosted_ids)
    rows = []
    for profile in profiles:
        try:
            profile_id = int(profile["id"])
            age = int(profile.get("age") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if (
            profile_id in excluded_ids
            or age < 18
            or profile.get("is_approved") != 1
            or profile.get("is_blocked") != 0
            or profile.get("is_rejected") != 0
            or not candidate_accepts_age(age, min_age, max_age)
        ):
            continue

        try:
            boosted = bool(
                profile.get("boosted_until")
                and datetime.strptime(
                    profile["boosted_until"], "%Y-%m-%d %H:%M:%S"
                ) > now
            )
        except (TypeError, ValueError):
            boosted = False
        try:
            active_at = datetime.strptime(
                profile.get("last_active", ""), "%Y-%m-%d %H:%M:%S"
            )
            activity_bucket = int(active_at < recent_cutoff)
        except (TypeError, ValueError):
            activity_bucket = 1
        priority = (
            0 if boosted or profile_id in boosted_ids
            else 1 if profile_id in liked_me
            else 2
        )
        rows.append(
            tuple(profile.get(column) for column in columns)
            + (priority, activity_bucket)
        )
    return rows


def discovery_rank(
    priority: int,
    activity_bucket: int,
    last_active: object,
    shared_interests: int,
    compatibility_score: int = 0,
    reachability_adjustment: int = 0,
) -> tuple[int, int, int, int, int, float]:
    try:
        active_at = datetime.fromisoformat(str(last_active))
        if active_at.tzinfo is None:
            active_at = active_at.replace(tzinfo=timezone.utc)
        active_timestamp = active_at.timestamp()
    except (TypeError, ValueError, OverflowError):
        active_timestamp = 0.0
    return (
        int(priority),
        int(activity_bucket),
        -max(0, int(shared_interests)),
        -max(0, min(100, int(compatibility_score))),
        -max(-2, min(2, int(reachability_adjustment))),
        -active_timestamp,
    )
