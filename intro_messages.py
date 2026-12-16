import re
import unicodedata


_URL_OR_DOMAIN = re.compile(
    r"(?:https?://|www\.|(?:[a-z0-9-]+\.)+[a-z]{2,}\b)",
    re.IGNORECASE,
)
_OBFUSCATED_EMAIL = re.compile(
    r"\b[a-z0-9._+-]{2,}\s+(?:at|\(at\)|\[at\])\s+"
    r"[a-z0-9-]{2,}\s+(?:dot|\(dot\)|\[dot\])\s*"
    r"(?:com|net|org|io|co|me|app|info|dev)\b",
    re.IGNORECASE,
)
_PLATFORM_HANDLE = re.compile(
    r"\b(?:telegram|whatsapp|whats\s*app|instagram|snapchat|discord|"
    r"signal|wechat|facebook|tiktok)\b\s*(?:[:/@]|\s+(?:id|username|at)\s+)"
    r"\s*[\w.-]+",
    re.IGNORECASE,
)
_HANDLE_INTRO = re.compile(
    r"\b(?:my\s+)?(?:username|user\s*name|handle|id)\s+(?:is\s+)?"
    r"[\w.-]{3,}\b",
    re.IGNORECASE,
)
_COMPACT_EMAIL = re.compile(
    r"[a-z0-9._+-]{2,}at[a-z0-9._+-]{2,}"
    r"(?:dot)?(?:com|net|org|info|biz|xyz|dev|online|site)\b",
    re.IGNORECASE,
)
_COMPACT_DOMAIN = re.compile(
    r"[a-z0-9]{3,}(?:dot)?(?:com|net|org|info|biz|xyz|dev|online|site)$",
    re.IGNORECASE,
)
_COMPACT_HANDLE = re.compile(r"(?=.*[a-z])(?=.*\d)[a-z0-9]{5,}", re.IGNORECASE)
_PLATFORM_NAMES = (
    "telegram",
    "whatsapp",
    "instagram",
    "snapchat",
    "discord",
    "signal",
    "wechat",
    "facebook",
    "tiktok",
)
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "ё": "e", "о": "o", "р": "p", "с": "c",
    "у": "y", "х": "x", "і": "i", "ј": "j", "к": "k", "м": "m",
    "т": "t", "в": "b", "н": "h",
    "α": "a", "ε": "e", "ι": "i", "κ": "k", "μ": "m", "ν": "v",
    "ο": "o", "ρ": "p", "τ": "t", "υ": "y", "χ": "x",
})


def _contains_compact_contact(normalized):
    confusable_normalized = unicodedata.normalize(
        "NFKD", normalized.translate(_CONFUSABLES)
    )
    confusable_normalized = "".join(
        char for char in confusable_normalized
        if unicodedata.category(char) not in {"Mn", "Mc", "Me"}
    )
    tokens = re.findall(r"[a-z0-9]+", confusable_normalized)
    for start in range(len(tokens)):
        compact = ""
        for token in tokens[start:]:
            compact += token
            variants = (compact, compact[::-1])
            if any(
                platform in variant
                for variant in variants
                for platform in _PLATFORM_NAMES
            ):
                return True
            if any(
                _COMPACT_EMAIL.search(variant)
                or _COMPACT_DOMAIN.search(variant)
                or _COMPACT_HANDLE.search(variant)
                for variant in variants
            ):
                return True
    return False


def validate_intro_message(value, max_length=40):
    if not isinstance(value, str):
        return "empty"
    message = value.strip()
    if not message:
        return "empty"
    if len(message) > max_length:
        return "too_long"

    normalized = unicodedata.normalize("NFKC", message).casefold()
    normalized = "".join(
        char for char in normalized
        if unicodedata.category(char) not in {"Cf", "Cc", "Cs"}
    )
    normalized = re.sub(r"[\[(]\s*at\s*[\])]", " at ", normalized)
    normalized = re.sub(r"[\[(]\s*dot\s*[\])]", " dot ", normalized)
    if (
        "@" in normalized
        or _URL_OR_DOMAIN.search(normalized)
        or _OBFUSCATED_EMAIL.search(normalized)
        or _PLATFORM_HANDLE.search(normalized)
        or _HANDLE_INTRO.search(normalized)
        or _contains_compact_contact(normalized)
    ):
        return "contact_info"
    digits = 0
    for char in normalized:
        try:
            unicodedata.digit(char)
        except (TypeError, ValueError):
            continue
        digits += 1
    if digits >= 7:
        return "contact_info"
    return None
