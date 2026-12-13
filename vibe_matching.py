import logging

from strings import get


VIBE_RULES_VERSION = "vibe-v1"
VIBE_QUESTION_VERSION = 1
_ERROR_LOGGER = logging.getLogger("vibely.errors")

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
        answers_a = store.get_profile_vibe_answers(user_a)
        answers_b = store.get_profile_vibe_answers(user_b)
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
