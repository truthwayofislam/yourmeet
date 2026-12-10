import json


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
