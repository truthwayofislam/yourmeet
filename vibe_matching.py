import logging
from datetime import date, datetime

from strings import STRINGS, get


VIBE_RULES_VERSION = "vibe-v2"
VIBE_QUESTION_VERSION = 1
DAILY_QUESTION_VERSION = 1
_ERROR_LOGGER = logging.getLogger("vibely.errors")

_LANGUAGE_NAMES = {
    "ar": "Arabic",
    "de": "German",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "hi": "Hindi",
    "id": "Indonesian",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "pt": "Portuguese",
    "ru": "Russian",
    "tr": "Turkish",
    "zh": "Chinese",
}

DAILY_QUESTION_SLOTS = (
    {
        "concept_id": "values_security_growth",
        "category": "personality_values",
        "question": "When life gets uncertain, what matters more to you?",
        "option_a": {
            "key": "security",
            "label": "A steady, predictable path",
            "tags": ("security", "stability"),
        },
        "option_b": {
            "key": "growth",
            "label": "A chance to learn and grow",
            "tags": ("growth", "curiosity"),
        },
    },
    {
        "concept_id": "humor_memes_wordplay",
        "category": "humor_vibe",
        "question": "Which kind of humor usually makes you laugh?",
        "option_a": {
            "key": "memes",
            "label": "Relatable memes",
            "tags": ("memes", "visual_humor"),
        },
        "option_b": {
            "key": "wordplay",
            "label": "Clever wordplay",
            "tags": ("wordplay", "clever_humor"),
        },
    },
    {
        "concept_id": "communication_direct_gentle",
        "category": "communication_style",
        "question": "How do you prefer someone to bring up a difficult topic?",
        "option_a": {
            "key": "direct",
            "label": "Be clear and direct",
            "tags": ("direct", "clarity"),
        },
        "option_b": {
            "key": "gentle",
            "label": "Start gently and ease into it",
            "tags": ("gentle", "tact"),
        },
    },
    {
        "concept_id": "lifestyle_slow_spontaneous",
        "category": "lifestyle",
        "question": "Your ideal free Saturday looks more like…",
        "option_a": {
            "key": "slow_day",
            "label": "A calm day with no packed schedule",
            "tags": ("relaxed", "unhurried"),
        },
        "option_b": {
            "key": "spontaneous_day",
            "label": "A spontaneous plan or outing",
            "tags": ("spontaneous", "adventure"),
        },
    },
    {
        "concept_id": "scenario_map_detour",
        "category": "fun_scenario",
        "question": "You take a wrong turn on a day trip. What sounds better?",
        "option_a": {
            "key": "find_route",
            "label": "Find the route and get back on plan",
            "tags": ("planning", "reliability"),
        },
        "option_b": {
            "key": "explore_detour",
            "label": "Explore the unexpected detour",
            "tags": ("adaptable", "adventurous"),
        },
    },
    {
        "concept_id": "values_community_independence",
        "category": "personality_values",
        "question": "What makes a place feel most like home?",
        "option_a": {
            "key": "community",
            "label": "A close, supportive community",
            "tags": ("community", "belonging"),
        },
        "option_b": {
            "key": "independence",
            "label": "Space to do things your own way",
            "tags": ("independence", "autonomy"),
        },
    },
    {
        "concept_id": "humor_silly_dry",
        "category": "humor_vibe",
        "question": "Which would you rather have in a conversation?",
        "option_a": {
            "key": "silly",
            "label": "Playful, silly jokes",
            "tags": ("playful", "silly_humor"),
        },
        "option_b": {
            "key": "dry",
            "label": "Witty, dry humor",
            "tags": ("witty", "dry_humor"),
        },
    },
    {
        "concept_id": "communication_voice_text",
        "category": "communication_style",
        "question": "When catching up with someone, what do you enjoy more?",
        "option_a": {
            "key": "voice",
            "label": "A proper voice or video call",
            "tags": ("voice", "real_time"),
        },
        "option_b": {
            "key": "text",
            "label": "Thoughtful messages at your own pace",
            "tags": ("text", "reflective"),
        },
    },
    {
        "concept_id": "lifestyle_small_gathering",
        "category": "lifestyle",
        "question": "For a celebration, which setting feels more like you?",
        "option_a": {
            "key": "small_gathering",
            "label": "A few close people and good conversation",
            "tags": ("intimate", "close_friends"),
        },
        "option_b": {
            "key": "big_gathering",
            "label": "A lively gathering with lots of people",
            "tags": ("lively", "social"),
        },
    },
    {
        "concept_id": "scenario_free_trip",
        "category": "fun_scenario",
        "question": "You get a surprise free day in a new city. First choice?",
        "option_a": {
            "key": "local_food",
            "label": "Find a local food spot",
            "tags": ("food", "local_culture"),
        },
        "option_b": {
            "key": "hidden_place",
            "label": "Explore a quiet hidden place",
            "tags": ("exploration", "quiet"),
        },
    },
)

ONBOARDING_QUESTIONS = (
    {
        "question_id": "connect",
        "version": VIBE_QUESTION_VERSION,
        "prompt_key": "vibe_connect_prompt",
        "options": (
            {"key": "deep", "label": "Deep talks", "button": "🌙", "tags": ("deep_talk",)},
            {"key": "memes", "label": "Memes and jokes", "button": "😂", "tags": ("humor",)},
        ),
    },
    {
        "question_id": "weekend",
        "version": VIBE_QUESTION_VERSION,
        "prompt_key": "vibe_weekend_prompt",
        "options": (
            {"key": "cozy", "label": "Cozy plans", "button": "🛋", "tags": ("cozy",)},
            {"key": "spontaneous", "label": "Spontaneous plans", "button": "🏕", "tags": ("adventure",)},
        ),
    },
    {
        "question_id": "conversation",
        "version": VIBE_QUESTION_VERSION,
        "prompt_key": "vibe_conversation_prompt",
        "options": (
            {"key": "thoughtful", "label": "Thoughtful messages", "button": "📝", "tags": ("thoughtful",)},
            {"key": "banter", "label": "Playful banter", "button": "😄", "tags": ("banter",)},
        ),
    },
    {
        "question_id": "energy",
        "version": VIBE_QUESTION_VERSION,
        "prompt_key": "vibe_energy_prompt",
        "options": (
            {"key": "small_group", "label": "Small relaxed group", "button": "☕", "tags": ("low_key",)},
            {"key": "big_crowd", "label": "Lively big crowd", "button": "🎉", "tags": ("social",)},
        ),
    },
)


def normalize_language(value):
    if not isinstance(value, str):
        return "en"
    for candidate in value.replace("_", "-").split(","):
        language = candidate.strip().split(";", 1)[0].split("-", 1)[0].lower()
        if language in STRINGS:
            return language
    return "en"


def language_name(language):
    return _LANGUAGE_NAMES.get(normalize_language(language), "English")


def daily_question_for_date(value=None):
    if value is None:
        value = datetime.utcnow().date()
    elif isinstance(value, datetime):
        value = value.date()
    elif isinstance(value, str):
        value = date.fromisoformat(value)
    if not isinstance(value, date):
        raise ValueError("A valid UTC date is required for a daily vibe question.")
    slot = DAILY_QUESTION_SLOTS[value.toordinal() % len(DAILY_QUESTION_SLOTS)]
    return {
        **slot,
        "version": DAILY_QUESTION_VERSION,
        "date": value.isoformat(),
    }


def question_records():
    records = []
    for question in ONBOARDING_QUESTIONS:
        options = [
            {
                "key": option["key"],
                "label": option["label"],
                "tags": list(option["tags"]),
            }
            for option in question["options"]
        ]
        records.append({
            "question_id": question["question_id"],
            "version": question["version"],
            "prompt": get("en", question["prompt_key"]),
            "answer_options": options,
            "tags": sorted({tag for option in options for tag in option["tags"]}),
        })
    return records


def get_question(question_id):
    return next(
        (question for question in ONBOARDING_QUESTIONS
         if question["question_id"] == question_id),
        None,
    )


def compatibility_score(answers_a, answers_b):
    shared_questions = []
    for question_id, answer_a in answers_a.items():
        answer_b = answers_b.get(question_id)
        if not answer_b or answer_a["version"] != answer_b["version"]:
            continue
        tags_a = set(answer_a["tags"])
        tags_b = set(answer_b["tags"])
        union = tags_a | tags_b
        overlap = len(tags_a & tags_b) / len(union) if union else 0.0
        if answer_a["answer_key"] == answer_b["answer_key"]:
            overlap = 1.0
        shared_questions.append((question_id, overlap, tags_a & tags_b))

    if not shared_questions:
        return 0, []
    score = round(100 * sum(item[1] for item in shared_questions) / len(shared_questions))
    highlights = sorted({tag for item in shared_questions for tag in item[2]})
    return score, highlights


def cached_compatibility(store, user_a, user_b):
    try:
        cached = store.get_compatibility(user_a, user_b, VIBE_RULES_VERSION)
        if cached is not None:
            return cached["score"], cached["highlights"]
        answers_a = {
            **store.get_profile_vibe_answers(user_a),
            **store.get_daily_vibe_profile_answers(user_a),
        }
        answers_b = {
            **store.get_profile_vibe_answers(user_b),
            **store.get_daily_vibe_profile_answers(user_b),
        }
        if not answers_a or not answers_b:
            return 0, []
        score, highlights = compatibility_score(answers_a, answers_b)
        try:
            store.cache_compatibility(
                user_a,
                user_b,
                score,
                VIBE_RULES_VERSION,
                highlights,
                ttl_seconds=3600,
            )
        except Exception as exc:
            _ERROR_LOGGER.error(
                "local vibe compatibility cache unavailable error_type=%s",
                type(exc).__name__,
            )
        return score, highlights
    except Exception as exc:
        _ERROR_LOGGER.error(
            "local vibe compatibility unavailable error_type=%s",
            type(exc).__name__,
        )
        return 0, []


def answer_tags(question_id, answer_key):
    question = get_question(question_id)
    if not question:
        raise ValueError("Unknown onboarding vibe question.")
    for option in question["options"]:
        if option["key"] == answer_key:
            return list(option["tags"])
    raise ValueError("Unknown answer for onboarding vibe question.")


def question_prompt_key(question_id):
    question = get_question(question_id)
    if not question:
        raise ValueError("Unknown onboarding vibe question.")
    return question["prompt_key"]


def answer_options(question_id):
    question = get_question(question_id)
    if not question:
        raise ValueError("Unknown onboarding vibe question.")
    return question["options"]
