import asyncio
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse


_LOGGER = logging.getLogger("vibely.errors")
_MODEL_CACHE_TTL = 600
_MODEL_CACHE = {}
_MODEL_CACHE_LOCK = threading.Lock()
_MAX_MODELS_PER_PROVIDER = 2
_MAX_PROVIDER_SECONDS = 12
_MAX_QUESTION_PROVIDER_SECONDS = 22
_MAX_REENGAGEMENT_PROVIDER_SECONDS = 22
_UNSAFE_REENGAGEMENT_PHRASES = (
    "new like",
    "new match",
    "someone is waiting",
    "waiting for you",
    "someone likes you",
    "you've been liked",
    "last chance",
    "limited time",
    "hurry",
    "nuevo like",
    "nuevo match",
    "nueva coincidencia",
    "te espera",
    "última oportunidad",
    "новый лайк",
    "новый мэтч",
    "вас жд",
    "последний шанс",
    "नया लाइक",
    "नया मैच",
    "इंतज़ार कर रहा",
    "आखिरी मौका",
    "إعجاب جديد",
    "تطابق جديد",
    "بانتظارك",
    "آخر فرصة",
    "like baru",
    "match baru",
    "menunggumu",
    "kesempatan terakhir",
    "nouveau like",
    "nouveau match",
    "vous attend",
    "dernière chance",
    "neues like",
    "neues match",
    "wartet auf dich",
    "letzte chance",
    "yeni beğeni",
    "yeni eşleşme",
    "seni bekliyor",
    "son şans",
    "novo like",
    "novo match",
    "esperando por você",
    "última chance",
    "新的喜欢",
    "新匹配",
    "等着你",
    "最后机会",
    "새로운 좋아요",
    "새 매칭",
    "마지막 기회",
    "新しいいいね",
    "新しいマッチ",
    "最後のチャンス",
    "nuovo like",
    "nuovo match",
    "ti aspetta",
    "ultima occasione",
)

_MULTILINGUAL_HINTS = (
    "qwen",
    "gemini",
    "glm",
    "llama",
    "mistral",
    "deepseek",
    "command-r",
    "aya",
    "claude",
    "gpt-4o",
    "gpt-oss",
)
_UNSUITABLE_MODEL_HINTS = (
    "guard",
    "safeguard",
    "prompt-guard",
    "prompt_guard",
    "moderation",
    "embedding",
    "embed-",
    "rerank",
    "whisper",
    "transcribe",
    "text-to-speech",
    "text_to_speech",
    "nano-banana",
    "image-gen",
    "image_gen",
    "text-to-image",
    "text_to_image",
    "stable-diffusion",
    "flux",
    "coder",
    "lora",
    ":batch",
)

_FALLBACK_MODELS = {
    "cloudflare": (
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        "@cf/qwen/qwen1.5-14b-chat-awq",
        "@cf/meta/llama-3.1-8b-instruct",
    ),
    "groq": (
        "openai/gpt-oss-120b",
        "llama-3.3-70b-versatile",
        "qwen/qwen3-32b",
    ),
    "openrouter": (
        "google/gemini-2.0-flash-001",
        "qwen/qwen3-30b-a3b:free",
        "meta-llama/llama-4-scout",
    ),
}

_SYSTEM_PROMPT = (
    "You are a careful, culturally humble conversation mediator. Review only "
    "the supplied short chat excerpt and the feedback signal. Do not infer "
    "identity, intent, danger, or facts not shown. For awkward feedback, decide "
    "whether the reporter, their partner, both, or neither/unclear contributed "
    "to the awkwardness. Mark report_misuse true only when the excerpt gives "
    "clear evidence that the reporter deliberately provoked or insulted their "
    "partner and then used awkward feedback against them; do not infer this "
    "from a single disagreement or language/cultural difference. Use low "
    "confidence and unclear attribution whenever evidence is incomplete. "
    "Return only JSON with assessment supportive|neutral|concerning, "
    "attribution reporter|partner|both|unclear, confidence high|medium|low, "
    "and report_misuse true|false."
)


@dataclass(frozen=True)
class Provider:
    name: str
    api_key: str
    base_url: str
    models_url: str
    configured_models: tuple[str, ...]
    fallback_models: tuple[str, ...]
    kind: str = "openai"
    account_id: str = ""


def _first_env(env, *names):
    for name in names:
        value = env.get(name, "").strip().strip("'\"")
        if value:
            return value
    return ""


def _model_list(env, *names):
    value = _first_env(env, *names)
    return tuple(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))


def _valid_http_url(value):
    parsed = urlparse(value)
    return parsed.scheme == "https" and bool(parsed.netloc) and not (
        parsed.username or parsed.password
    )


def configured_providers(env=None):
    env = os.environ if env is None else env
    providers = []

    worker_endpoint = _first_env(
        env, "CLOUDFLARE_WORKER_URL", "CLOUDFLARE_WORKER_API_URL"
    )
    worker_api = _first_env(env, "CLOUDFLARE_WORKER_API")
    if not worker_endpoint and _valid_http_url(worker_api):
        worker_endpoint, worker_api = worker_api, ""
    if worker_endpoint and _valid_http_url(worker_endpoint):
        providers.append(
            Provider(
                name="cloudflare",
                api_key=_first_env(
                    env,
                    "CLOUDFLARE_WORKER_API_KEY",
                    "CLOUDFLARE_API_TOKEN",
                ) or worker_api,
                base_url=worker_endpoint.rstrip("/"),
                models_url="",
                configured_models=_model_list(
                    env,
                    "CLOUDFLARE_WORKER_MODELS",
                    "CLOUDFLARE_WORKER_MODEL",
                    "CLOUDFLARE_MODEL",
                ),
                fallback_models=_FALLBACK_MODELS["cloudflare"],
                kind="worker",
            )
        )
    else:
        account_id = _first_env(env, "CLOUDFLARE_ACCOUNT_ID", "CF_ACCOUNT_ID")
        account_id = account_id or _first_env(env, "CLOUDFLARE_ACC_ID")
        cloudflare_token = _first_env(
            env, "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_WORKER_API_KEY"
        ) or worker_api
        if (
            account_id
            and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", account_id)
            and cloudflare_token
        ):
            base_url = _first_env(
                env, "CLOUDFLARE_API_BASE_URL"
            ) or "https://api.cloudflare.com/client/v4"
            base_url = base_url.rstrip("/")
            if _valid_http_url(base_url):
                account_root = f"{base_url}/accounts/{account_id}"
                providers.append(
                    Provider(
                        name="cloudflare",
                        api_key=cloudflare_token,
                        base_url=account_root,
                        models_url=f"{account_root}/ai/models/search",
                        configured_models=_model_list(
                            env,
                            "CLOUDFLARE_WORKER_MODELS",
                            "CLOUDFLARE_WORKER_MODEL",
                            "CLOUDFLARE_MODEL",
                        ),
                        fallback_models=_FALLBACK_MODELS["cloudflare"],
                        kind="workers_ai",
                        account_id=account_id,
                    )
                )

    groq_key = _first_env(env, "GROQ_API_KEY")
    if groq_key:
        base_url = _first_env(
            env,
            "GROQ_BASE_URL",
        ) or "https://api.groq.com/openai/v1"
        if _valid_http_url(base_url):
            base_url = base_url.rstrip("/")
            providers.append(
                Provider(
                    name="groq",
                    api_key=groq_key,
                    base_url=base_url,
                    models_url=f"{base_url}/models",
                    configured_models=_model_list(
                        env, "GROQ_MODELS", "GROQ_MODEL"
                    ),
                    fallback_models=_FALLBACK_MODELS["groq"],
                )
            )

    openrouter_key = _first_env(
        env, "OPENROUTER_API_KEY", "OPEN_ROUTER_API"
    )
    if openrouter_key:
        base_url = _first_env(
            env,
            "OPENROUTER_BASE_URL",
            "OPEN_ROUTER_BASE_URL",
        ) or "https://openrouter.ai/api/v1"
        if _valid_http_url(base_url):
            base_url = base_url.rstrip("/")
            providers.append(
                Provider(
                    name="openrouter",
                    api_key=openrouter_key,
                    base_url=base_url,
                    models_url=f"{base_url}/models",
                    configured_models=_model_list(
                        env,
                        "OPENROUTER_MODELS",
                        "OPENROUTER_MODEL",
                        "OPEN_ROUTER_MODEL",
                    ),
                    fallback_models=_FALLBACK_MODELS["openrouter"],
                )
            )

    return providers


def _model_items(payload, provider):
    if not isinstance(payload, dict):
        return []
    items = payload.get("data") or payload.get("result") or payload.get("models")
    if isinstance(items, dict):
        items = items.get("data") or items.get("models") or []
    if not isinstance(items, list):
        return []
    result = []
    for item in items:
        if isinstance(item, str):
            result.append((item, ""))
            continue
        if not isinstance(item, dict):
            continue
        if provider.name == "cloudflare":
            model_id = item.get("name") or item.get("model") or item.get("id")
        else:
            model_id = item.get("id") or item.get("name") or item.get("model")
        if not isinstance(model_id, str) or not model_id:
            continue
        searchable_id = model_id.lower()
        if any(hint in searchable_id for hint in _UNSUITABLE_MODEL_HINTS):
            continue
        task = item.get("task") or item.get("task_name") or ""
        if isinstance(task, dict):
            task = task.get("name", "")
        if provider.name == "cloudflare" and task:
            if "text generation" not in str(task).lower():
                continue
        description = " ".join(
            str(item.get(key, ""))
            for key in ("description", "name", "id", "model")
        )
        properties = item.get("properties")
        if isinstance(properties, dict):
            languages = properties.get("languages") or []
            if isinstance(languages, (list, tuple)):
                description += " " + " ".join(map(str, languages))
        architecture = item.get("architecture")
        if isinstance(architecture, dict):
            input_modalities = architecture.get("input_modalities")
            output_modalities = architecture.get("output_modalities")
            if isinstance(input_modalities, list) and "text" not in input_modalities:
                continue
            if isinstance(output_modalities, list) and "text" not in output_modalities:
                continue
            description += " " + str(architecture.get("modality", ""))
        result.append((model_id, description.lower()))
    return result


def _is_multilingual(model_id, description=""):
    searchable = f"{model_id} {description}".lower()
    if any(hint in searchable for hint in _UNSUITABLE_MODEL_HINTS):
        return False
    return any(hint in searchable for hint in _MULTILINGUAL_HINTS) or any(
        term in searchable
        for term in ("multilingual", "multi-lingual", "many languages")
    )


def _model_candidates(provider, discovered):
    discovered_map = {}
    for model_id, description in discovered:
        discovered_map.setdefault(model_id, description)

    if discovered_map:
        multilingual = [
            model_id
            for model_id, description in discovered_map.items()
            if _is_multilingual(model_id, description)
        ]
        multilingual.sort(
            key=lambda model_id: (
                0 if model_id.startswith(("~", "@")) else 1,
                next(
                    (
                        priority
                        for priority, hint in enumerate(_MULTILINGUAL_HINTS)
                        if hint in model_id.lower()
                    ),
                    len(_MULTILINGUAL_HINTS),
                ),
            )
        )
        configured = [
            model for model in provider.configured_models
            if model in discovered_map
            and _is_multilingual(model, discovered_map[model])
        ]
        candidates = configured + multilingual
        candidates.extend(
            model for model in provider.fallback_models
            if model in discovered_map
        )
    else:
        configured_multilingual = [
            model for model in provider.configured_models
            if _is_multilingual(model)
        ]
        candidates = configured_multilingual + [
            model for model in provider.fallback_models
            if _is_multilingual(model)
        ]
    unique = []
    seen = set()
    for model in candidates:
        if model.startswith("~"):
            continue
        canonical = model.lstrip("~").split(":", 1)[0]
        if canonical in seen:
            continue
        seen.add(canonical)
        unique.append(model)
    return unique


async def _discover_models(client, provider):
    cache_key = (provider.name, provider.base_url, provider.models_url)
    now = time.monotonic()
    with _MODEL_CACHE_LOCK:
        cached = _MODEL_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]

    if not provider.models_url:
        discovered = []
    else:
        try:
            headers = {}
            if provider.api_key:
                headers["Authorization"] = f"Bearer {provider.api_key}"
            params = {"task": "Text Generation"} if provider.kind == "workers_ai" else None
            response = await client.get(
                provider.models_url,
                headers=headers,
                params=params,
            )
            response.raise_for_status()
            discovered = _model_items(response.json(), provider)
        except Exception as exc:
            _LOGGER.warning(
                "AI model discovery failed provider=%s error_type=%s",
                provider.name,
                type(exc).__name__,
            )
            discovered = []

    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE[cache_key] = (
            time.monotonic() + _MODEL_CACHE_TTL,
            discovered,
        )
    return discovered


def _messages(signal, recent_messages, reporter_speaker):
    request_data = {
        "feedback_signal": signal,
        "recent_messages": recent_messages,
    }
    if reporter_speaker in {"A", "B"}:
        request_data["reporter_speaker"] = reporter_speaker
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(
            request_data,
            ensure_ascii=False,
            separators=(",", ":"),
        )},
    ]


def _response_text(payload):
    if not isinstance(payload, dict):
        raise ValueError("AI response must be an object")
    result = payload.get("result")
    for envelope in (payload, result):
        if not isinstance(envelope, dict):
            continue
        choices = envelope.get("choices")
        if isinstance(choices, list) and choices:
            message = choices[0].get("message", {})
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                return content
        for key in ("response", "output", "content"):
            if isinstance(envelope.get(key), str):
                return envelope[key]
    raise ValueError("AI response did not contain text")


def _parse_assessment(content, signal):
    start, end = content.find("{"), content.rfind("}") + 1
    if start < 0 or end <= start:
        raise ValueError("AI response did not contain JSON")
    result = json.loads(content[start:end])
    assessment = result.get("assessment")
    if assessment not in {"supportive", "neutral", "concerning"}:
        raise ValueError("AI assessment was not recognized")
    if signal != "awkward":
        return assessment

    attribution = result.get("attribution")
    confidence = result.get("confidence")
    if (
        assessment == "concerning"
        and attribution == "partner"
        and confidence == "high"
    ):
        return "partner_contributed"
    if (
        assessment == "concerning"
        and attribution == "reporter"
        and confidence == "high"
        and result.get("report_misuse") is True
    ):
        return "reporter_misuse"
    return "mutual_or_unclear"


def _parse_vibe_question(content):
    start, end = content.find("{"), content.rfind("}") + 1
    if start < 0 or end <= start:
        raise ValueError("AI response did not contain JSON")
    result = json.loads(content[start:end])
    question = {
        key: result.get(key)
        for key in ("question", "option_a", "option_b")
    }
    if any(
        not isinstance(value, str) or not value.strip() or len(value) > limit
        for value, limit in (
            (question["question"], 240),
            (question["option_a"], 64),
            (question["option_b"], 64),
        )
    ):
        raise ValueError("AI response did not contain a valid localized question")
    return {key: value.strip() for key, value in question.items()}


def _parse_reengagement_message(content):
    start, end = content.find("{"), content.rfind("}") + 1
    if start < 0 or end <= start:
        raise ValueError("AI response did not contain JSON")
    result = json.loads(content[start:end])
    message = result.get("message")
    if (
        not isinstance(message, str)
        or not message.strip()
        or len(message.strip()) > 280
        or "\n" in message
        or "\r" in message
        or any(marker in message for marker in ("<", ">", "`"))
        or re.search(
            r"(?:https?://|www\.|t\.me/|\[[^\]]+\]\([^)]+\)|"
            r"(?:^|\s)/(?:start|browse|engagement)\b)",
            message,
            re.I,
        )
        or any(
            phrase in message.casefold()
            for phrase in _UNSAFE_REENGAGEMENT_PHRASES
        )
    ):
        raise ValueError("AI response did not contain a safe short message")
    return message.strip()


async def _evaluate_provider(client, provider, request_messages, signal):
    discovered = await _discover_models(client, provider)
    models = _model_candidates(provider, discovered)
    for model in models[:_MAX_MODELS_PER_PROVIDER]:
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        if provider.kind == "workers_ai":
            url = f"{provider.base_url}/ai/run/{model}"
            body = {
                "messages": request_messages,
                "temperature": 0,
                "max_tokens": 256,
                "chat_template_kwargs": {"enable_thinking": False},
            }
        elif provider.kind == "worker":
            url = provider.base_url
            body = {
                "model": model,
                "messages": request_messages,
                "temperature": 0,
                "max_tokens": 120,
            }
        else:
            url = f"{provider.base_url}/chat/completions"
            body = {
                "model": model,
                "messages": request_messages,
                "temperature": 0,
                "max_tokens": 120,
            }
        try:
            response = await client.post(url, headers=headers, json=body)
            response.raise_for_status()
            return _parse_assessment(_response_text(response.json()), signal), model
        except Exception as exc:
            _LOGGER.warning(
                "AI model attempt failed provider=%s error_type=%s",
                provider.name,
                type(exc).__name__,
            )
    return None, None


async def _generate_vibe_question_provider(
    client, provider, request_messages
):
    discovered = await _discover_models(client, provider)
    models = _model_candidates(provider, discovered)
    for model in models[:_MAX_MODELS_PER_PROVIDER]:
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        if provider.kind == "workers_ai":
            url = f"{provider.base_url}/ai/run/{model}"
            body = {
                "messages": request_messages,
                "temperature": 0.2,
                "max_tokens": 256,
                "chat_template_kwargs": {"enable_thinking": False},
            }
        elif provider.kind == "worker":
            url = provider.base_url
            body = {
                "model": model,
                "messages": request_messages,
                "temperature": 0.2,
                "max_tokens": 180,
            }
        else:
            url = f"{provider.base_url}/chat/completions"
            body = {
                "model": model,
                "messages": request_messages,
                "temperature": 0.2,
                "max_tokens": 180,
            }
        try:
            response = await client.post(url, headers=headers, json=body)
            response.raise_for_status()
            question = _parse_vibe_question(_response_text(response.json()))
            return question, model
        except Exception as exc:
            _LOGGER.warning(
                "vibe question localization failed provider=%s error_type=%s",
                provider.name,
                type(exc).__name__,
            )
    return None, None


async def generate_vibe_question(language, canonical_question, *, env=None):
    if (
        not isinstance(language, str)
        or not language.strip()
        or not isinstance(canonical_question, dict)
        or any(
            not isinstance(canonical_question.get(key), str)
            or not canonical_question[key].strip()
            or len(canonical_question[key]) > 500
            for key in ("question", "option_a", "option_b")
        )
    ):
        return None
    providers = configured_providers(env)
    if not providers:
        return None

    messages = [
        {
            "role": "system",
            "content": (
                "You are a careful multilingual localization editor. Translate "
                "the supplied question and its two options into the requested "
                "language. Preserve the exact meaning and A/B order; do not "
                "change, add, remove, or reverse either choice. Keep the question "
                "short, respectful, culturally neutral, and suitable for adults "
                "getting to know each other. Return only JSON with string fields "
                "question, option_a, and option_b."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "target_language": language.strip()[:80],
                    **canonical_question,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        },
    ]
    import httpx

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(12.0, connect=2.0),
        trust_env=False,
    ) as client:
        for provider in providers:
            try:
                question, model = await asyncio.wait_for(
                    _generate_vibe_question_provider(
                        client, provider, messages
                    ),
                    timeout=_MAX_QUESTION_PROVIDER_SECONDS,
                )
                if question:
                    _LOGGER.info(
                        "vibe question localized provider=%s model=%s",
                        provider.name,
                        model,
                    )
                    return question
            except Exception as exc:
                _LOGGER.warning(
                    "vibe question provider failed provider=%s error_type=%s",
                    provider.name,
                    type(exc).__name__,
                )
    return None


async def _generate_reengagement_provider(client, provider, request_messages):
    discovered = await _discover_models(client, provider)
    models = _model_candidates(provider, discovered)
    for model in models[:_MAX_MODELS_PER_PROVIDER]:
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        if provider.kind == "workers_ai":
            url = f"{provider.base_url}/ai/run/{model}"
            body = {
                "messages": request_messages,
                "temperature": 0.8,
                "max_tokens": 160,
                "chat_template_kwargs": {"enable_thinking": False},
            }
        elif provider.kind == "worker":
            url = provider.base_url
            body = {
                "model": model,
                "messages": request_messages,
                "temperature": 0.8,
                "max_tokens": 160,
            }
        else:
            url = f"{provider.base_url}/chat/completions"
            body = {
                "model": model,
                "messages": request_messages,
                "temperature": 0.8,
                "max_tokens": 160,
            }
        try:
            response = await client.post(url, headers=headers, json=body)
            response.raise_for_status()
            return _parse_reengagement_message(_response_text(response.json())), model
        except Exception as exc:
            _LOGGER.warning(
                "AI re-engagement generation failed provider=%s error_type=%s",
                provider.name,
                type(exc).__name__,
            )
    return None, None


async def generate_reengagement_message(
    language,
    delivery_date,
    delivery_slot,
    *,
    creative_seed,
    env=None,
):
    if (
        not isinstance(language, str)
        or not language.strip()
        or not isinstance(delivery_date, str)
        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", delivery_date)
        or delivery_slot not in {"morning", "evening"}
        or not isinstance(creative_seed, str)
        or not creative_seed.strip()
    ):
        return None
    providers = configured_providers(env)
    if not providers:
        return None

    messages = [
        {
            "role": "system",
            "content": (
                "Create exactly one original, warm, respectful, optional "
                "open-ended question for an adult dating and connection app. "
                "Ask only about everyday interests or how someone likes to "
                "connect. The message has a separate Browse button, so output "
                "only the question, with no CTA or other statement. Make the "
                "wording fresh for this delivery; do not use a fixed question "
                "bank or a canned template. Keep it under 240 characters, in "
                "the requested language, as one line. Never claim or imply "
                "that the recipient has a new like, match, message, or someone "
                "waiting. Do not use urgency, guilt, fear of missing out, "
                "sexual content, religious assumptions, sensitive personal "
                "questions, names, private facts, links, commands, HTML, or "
                "markdown. Do not request contact details. Return only JSON "
                "with one string field named message."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "language": language.strip()[:80],
                    "date": delivery_date,
                    "delivery_window": delivery_slot,
                    "creative_seed": creative_seed[:80],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        },
    ]
    import httpx

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(12.0, connect=2.0),
        trust_env=False,
    ) as client:
        for provider in providers:
            try:
                message, model = await asyncio.wait_for(
                    _generate_reengagement_provider(
                        client, provider, messages
                    ),
                    timeout=_MAX_REENGAGEMENT_PROVIDER_SECONDS,
                )
                if message:
                    _LOGGER.info(
                        "AI re-engagement generated provider=%s model=%s",
                        provider.name,
                        model,
                    )
                    return message
            except Exception as exc:
                _LOGGER.warning(
                    "AI re-engagement provider failed provider=%s error_type=%s",
                    provider.name,
                    type(exc).__name__,
                )
    return None


async def evaluate_chat_feedback(
    signal,
    recent_messages,
    reporter_speaker=None,
    *,
    env=None,
):
    if signal not in {"awkward", "grateful"}:
        return "neutral"
    if not isinstance(recent_messages, list):
        return "neutral"
    bounded_messages = []
    for message in recent_messages[:4]:
        if not isinstance(message, dict):
            continue
        speaker, text = message.get("speaker"), message.get("text")
        if speaker not in {"A", "B"} or not isinstance(text, str):
            continue
        bounded_messages.append({"speaker": speaker, "text": text[:240]})
    if not bounded_messages:
        return "mutual_or_unclear" if signal == "awkward" else "neutral"

    providers = configured_providers(env)
    if not providers:
        return "mutual_or_unclear" if signal == "awkward" else "neutral"

    import httpx

    request_messages = _messages(
        signal, bounded_messages, reporter_speaker
    )
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(4.0, connect=2.0),
        trust_env=False,
    ) as client:
        for provider in providers:
            try:
                assessment, model = await asyncio.wait_for(
                    _evaluate_provider(
                        client,
                        provider,
                        request_messages,
                        signal,
                    ),
                    timeout=_MAX_PROVIDER_SECONDS,
                )
                if assessment is not None:
                    _LOGGER.info(
                        "chat feedback evaluated provider=%s model=%s",
                        provider.name,
                        model,
                    )
                    return assessment
            except Exception as exc:
                _LOGGER.warning(
                    "AI provider timed out or failed provider=%s error_type=%s",
                    provider.name,
                    type(exc).__name__,
                )
    return "mutual_or_unclear" if signal == "awkward" else "neutral"


def clear_model_cache():
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE.clear()
