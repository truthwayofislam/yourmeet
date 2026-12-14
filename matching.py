import json
from datetime import datetime, timezone


GENDER_CODES = frozenset({"man", "woman", "nonbinary", "self_describe"})
PREFERENCE_CODES = GENDER_CODES | {"everyone"}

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
