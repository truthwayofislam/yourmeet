import json as jsonlib
import unittest
from unittest.mock import patch

import httpx

import ai_router


class MockResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://provider.test/api")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=request,
                response=response,
            )

    def json(self):
        return self.payload


class MockProviderClient:
    calls = []

    def __init__(self, timeout, trust_env):
        self.timeout = timeout
        self.trust_env = trust_env

    async def __aenter__(self):
        type(self).calls = []
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, url, headers, params=None):
        if "groq.test" in url:
            return MockResponse({
                "data": [{"id": "qwen/qwen3-32b"}, {"id": "llama/llama-70b"}]
            })
        if "openrouter.test" in url:
            return MockResponse({
                "data": [{"id": "qwen/qwen3-30b-a3b:free"}]
            })
        if "cloudflare.test" in url:
            return MockResponse({
                "result": [
                    {
                        "name": "@cf/qwen/qwen2.5-14b-instruct",
                        "task": {"name": "Text Generation"},
                    },
                    {
                        "name": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                        "task": {"name": "Text Generation"},
                    },
                    {
                        "name": "@cf/whisper/large-v3",
                        "task": {"name": "Automatic Speech Recognition"},
                    },
                ]
            })
        raise AssertionError("Unexpected provider model-list request")

    async def post(self, url, headers, json):
        type(self).calls.append((url, headers, json, self.trust_env))
        if "groq.test" in url:
            return MockResponse({}, status_code=429)
        if "openrouter.test" in url:
            content = jsonlib.dumps({
                "assessment": "concerning",
                "attribution": "partner",
                "confidence": "high",
                "report_misuse": False,
            })
            return MockResponse({
                "choices": [{"message": {"content": content}}]
            })
        if "cloudflare.test" in url:
            return MockResponse({
                "result": {
                    "response": jsonlib.dumps({
                        "assessment": "concerning",
                        "attribution": "partner",
                        "confidence": "high",
                        "report_misuse": False,
                    })
                }
            })
        raise AssertionError("Unexpected provider completion request")


class VibeQuestionClient(MockProviderClient):
    async def post(self, url, headers, json):
        type(self).calls.append((url, headers, json, self.trust_env))
        if "groq.test" in url:
            return MockResponse({
                "choices": [{
                    "message": {
                        "content": (
                            '{"question":"किस तरह का हास्य आपको हँसाता है?",'
                            '"option_a":"रोज़मर्रा के मीम्स",'
                            '"option_b":"चतुर शब्दों का खेल"}'
                        )
                    }
                }]
            })
        raise AssertionError("Unexpected provider completion request")


class ReengagementClient(MockProviderClient):
    async def post(self, url, headers, json):
        type(self).calls.append((url, headers, json, self.trust_env))
        return MockResponse({
            "choices": [{
                "message": {
                    "content": jsonlib.dumps({
                        "message": "किस छोटी-सी बात से आपका दिन बेहतर बनता है?"
                    })
                }
            }]
        })


class AIRouterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ai_router.clear_model_cache()
        MockProviderClient.calls = []

    def tearDown(self):
        ai_router.clear_model_cache()

    def test_reads_supported_provider_config_aliases_without_requiring_all_keys(self):
        providers = ai_router.configured_providers({
            "CLOUDFLARE_WORKER_API": "worker-api-token",
            "CLOUDFLARE_ACCOUNT_ID": "account-id",
            "GROQ_API_KEY": "",
            "OPEN_ROUTER_API": "openrouter-key",
        })

        self.assertEqual(
            [provider.name for provider in providers],
            ["cloudflare", "openrouter"],
        )
        self.assertEqual(providers[0].api_key, "worker-api-token")
        self.assertEqual(providers[1].api_key, "openrouter-key")

    def test_reads_existing_cloudflare_account_id_spelling_alias(self):
        providers = ai_router.configured_providers({
            "CLOUDFLARE_WORKER_API": "worker-api-token",
            "CLOUDFLARE_ACC_ID": "account-id",
        })

        self.assertEqual([provider.name for provider in providers], ["cloudflare"])
        self.assertEqual(providers[0].kind, "workers_ai")
        self.assertEqual(providers[0].account_id, "account-id")

    def test_model_discovery_excludes_guard_and_non_text_generation_models(self):
        groq = ai_router.Provider(
            name="groq",
            api_key="key",
            base_url="https://groq.test/v1",
            models_url="https://groq.test/v1/models",
            configured_models=(),
            fallback_models=(),
        )
        discovered = ai_router._model_items(
            {
                "data": [
                    {"id": "qwen/qwen3.8-27b"},
                    {"id": "openai/gpt-oss-120b"},
                    {"id": "openai/gpt-oss-safeguard-20b"},
                    {"id": "meta-llama/llama-prompt-guard-2-22m"},
                ]
            },
            groq,
        )

        self.assertEqual(
            [model for model, _ in discovered],
            ["qwen/qwen3.8-27b", "openai/gpt-oss-120b"],
        )

        openrouter = ai_router.Provider(
            name="openrouter",
            api_key="key",
            base_url="https://openrouter.test/api/v1",
            models_url="https://openrouter.test/api/v1/models",
            configured_models=(),
            fallback_models=(),
        )
        text_models = ai_router._model_items(
            {
                "data": [
                    {
                        "id": "google/gemini-nano-banana-3",
                        "architecture": {
                            "input_modalities": ["text", "image"],
                            "output_modalities": ["text", "image"],
                        },
                    },
                    {
                        "id": "qwen/qwen4-35b-a3b",
                        "architecture": {
                            "input_modalities": ["text", "image"],
                            "output_modalities": ["text"],
                        },
                    },
                    {
                        "id": "qwen/qwen4-35b-a3b:tee",
                        "architecture": {
                            "input_modalities": ["text"],
                            "output_modalities": ["text"],
                        },
                    },
                ]
            },
            openrouter,
        )
        self.assertEqual(
            [model for model, _ in text_models],
            ["qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b:tee"],
        )
        self.assertEqual(
            ai_router._model_candidates(openrouter, text_models),
            ["qwen/qwen4-35b-a3b"],
        )

        cloudflare = ai_router.Provider(
            name="cloudflare",
            api_key="key",
            base_url="https://cloudflare.test/accounts/account",
            models_url="https://cloudflare.test/accounts/account/ai/models/search",
            configured_models=(),
            fallback_models=(),
            kind="workers_ai",
        )
        cloudflare_models = ai_router._model_items(
            {
                "result": [
                    {
                        "id": "0f123456-1234-1234-1234-123456789abc",
                        "name": "@cf/qwen/qwen2.5-14b-instruct",
                        "task": {"name": "Text Generation"},
                    },
                    {
                        "id": "0f123456-1234-1234-1234-123456789abd",
                        "name": "@cf/whisper/large-v3",
                        "task": {"name": "Automatic Speech Recognition"},
                    },
                ]
            },
            cloudflare,
        )
        self.assertEqual(
            [model for model, _ in cloudflare_models],
            ["@cf/qwen/qwen2.5-14b-instruct"],
        )

    async def test_falls_back_after_rate_limit_and_sends_only_bounded_feedback(self):
        context = [
            {"speaker": "A", "text": "a" * 400},
            {"speaker": "B", "text": "hello"},
        ]
        env = {
            "GROQ_API_KEY": "groq-secret",
            "GROQ_BASE_URL": "https://groq.test/v1",
            "OPEN_ROUTER_API": "openrouter-secret",
            "OPENROUTER_BASE_URL": "https://openrouter.test/api/v1",
        }
        with patch("httpx.AsyncClient", MockProviderClient):
            result = await ai_router.evaluate_chat_feedback(
                "awkward",
                context,
                "A",
                env=env,
            )

        self.assertEqual(result, "partner_contributed")
        self.assertEqual(len(MockProviderClient.calls), 3)
        _, _, groq_request, trust_env = MockProviderClient.calls[0]
        _, _, openrouter_request, _ = MockProviderClient.calls[-1]
        self.assertFalse(trust_env)
        request_payload = jsonlib.loads(openrouter_request["messages"][1]["content"])
        self.assertEqual(
            set(request_payload),
            {"feedback_signal", "recent_messages", "reporter_speaker"},
        )
        self.assertEqual(request_payload["feedback_signal"], "awkward")
        self.assertEqual(request_payload["reporter_speaker"], "A")
        self.assertEqual(len(request_payload["recent_messages"]), 2)
        self.assertEqual(len(request_payload["recent_messages"][0]["text"]), 240)
        self.assertNotIn("groq-secret", str(groq_request))
        for _, _, request, _ in MockProviderClient.calls:
            self.assertNotIn("openrouter-secret", str(request))
            self.assertNotIn("account-id", str(request))

    async def test_cloudflare_workers_ai_uses_discovery_and_native_response_shape(self):
        env = {
            "CLOUDFLARE_WORKER_API": "cf-secret",
            "CLOUDFLARE_ACCOUNT_ID": "account-id",
            "CLOUDFLARE_API_BASE_URL": "https://cloudflare.test/client/v4",
        }
        with patch("httpx.AsyncClient", MockProviderClient):
            result = await ai_router.evaluate_chat_feedback(
                "awkward",
                [{"speaker": "A", "text": "No, thank you."}],
                "A",
                env=env,
            )

        self.assertEqual(result, "partner_contributed")
        self.assertEqual(len(MockProviderClient.calls), 1)
        url, headers, request, trust_env = MockProviderClient.calls[0]
        self.assertIn("/ai/run/@cf/qwen/qwen2.5-14b-instruct", url)
        self.assertEqual(headers["Authorization"], "Bearer cf-secret")
        self.assertFalse(trust_env)
        self.assertNotIn("model", request)
        self.assertEqual(
            request["chat_template_kwargs"],
            {"enable_thinking": False},
        )
        self.assertNotIn("cf-secret", str(request))

    async def test_generates_language_specific_question_via_discovered_multilingual_model(self):
        with patch("httpx.AsyncClient", VibeQuestionClient):
            question = await ai_router.generate_vibe_question(
                "Hindi",
                {
                    "question": "Which kind of humor makes you laugh?",
                    "option_a": "Relatable memes",
                    "option_b": "Clever wordplay",
                },
                env={
                    "GROQ_API_KEY": "groq-secret",
                    "GROQ_BASE_URL": "https://groq.test/v1",
                },
            )

        self.assertEqual(question["option_a"], "रोज़मर्रा के मीम्स")
        self.assertEqual(VibeQuestionClient.calls[0][2]["model"], "qwen/qwen3-32b")
        sent = str(VibeQuestionClient.calls[0][2])
        self.assertIn("Hindi", sent)
        self.assertNotIn("groq-secret", sent)

    async def test_generates_safe_reengagement_copy_without_user_data_or_question_bank(self):
        with patch("httpx.AsyncClient", ReengagementClient):
            message = await ai_router.generate_reengagement_message(
                "Hindi",
                "2026-12-26",
                "morning",
                creative_seed="unique-run-seed",
                env={
                    "GROQ_API_KEY": "groq-secret",
                    "GROQ_BASE_URL": "https://groq.test/v1",
                },
            )

        self.assertEqual(
            message,
            "किस छोटी-सी बात से आपका दिन बेहतर बनता है?",
        )
        request = ReengagementClient.calls[0][2]
        self.assertEqual(request["temperature"], 0.8)
        payload = jsonlib.loads(request["messages"][1]["content"])
        self.assertEqual(
            set(payload),
            {"language", "date", "delivery_window", "creative_seed"},
        )
        self.assertIn("fixed question bank", request["messages"][0]["content"])
        self.assertNotIn("groq-secret", str(request))
        self.assertNotIn("user_id", str(payload))

    def test_reengagement_message_parser_rejects_links_and_markup(self):
        self.assertEqual(
            ai_router._parse_reengagement_message(
                '{"message":"What little thing makes your day brighter?"}'
            ),
            "What little thing makes your day brighter?",
        )
        for unsafe in (
            '{"message":"Visit https://example.com"}',
            '{"message":"<b>New match!</b>"}',
            '{"message":"Use /start"}',
            '{"message":"Someone is waiting for you!"}',
            '{"message":"Te espera una nueva coincidencia"}',
            '{"message":"' + ("x" * 281) + '"}',
        ):
            with self.subTest(unsafe=unsafe[:30]):
                with self.assertRaises(ValueError):
                    ai_router._parse_reengagement_message(unsafe)

    async def test_reporter_misuse_requires_high_confidence_and_explicit_flag(self):
        self.assertEqual(
            ai_router._parse_assessment(
                '{"assessment":"concerning","attribution":"reporter",'
                '"confidence":"high","report_misuse":true}',
                "awkward",
            ),
            "reporter_misuse",
        )
        self.assertEqual(
            ai_router._parse_assessment(
                '{"assessment":"concerning","attribution":"reporter",'
                '"confidence":"medium","report_misuse":true}',
                "awkward",
            ),
            "mutual_or_unclear",
        )

    def test_extracts_chat_completion_nested_in_workers_ai_result(self):
        self.assertEqual(
            ai_router._response_text({
                "success": True,
                "result": {
                    "choices": [{
                        "message": {"content": '{"question":"Hola?"}'}
                    }]
                },
            }),
            '{"question":"Hola?"}',
        )

    async def test_unavailable_models_fall_back_to_discovered_multilingual_model(self):
        class NoGroqModelsClient(MockProviderClient):
            async def get(self, url, headers, params=None):
                if "groq.test" in url:
                    return MockResponse({"data": [{"id": "llama/fallback"}]})
                return await super().get(url, headers, params)

            async def post(self, url, headers, json):
                type(self).calls.append((url, headers, json, self.trust_env))
                if json.get("model") == "llama/fallback":
                    return MockResponse({
                        "choices": [{
                            "message": {
                                "content": '{"assessment":"supportive"}'
                            }
                        }]
                    })
                raise AssertionError("Configured unavailable model was attempted")

        with patch("httpx.AsyncClient", NoGroqModelsClient):
            result = await ai_router.evaluate_chat_feedback(
                "grateful",
                [{"speaker": "A", "text": "Gracias"}],
                env={
                    "GROQ_API_KEY": "groq-secret",
                    "GROQ_BASE_URL": "https://groq.test/v1",
                    "GROQ_MODEL": "removed/model",
                },
            )

        self.assertEqual(result, "supportive")
        self.assertEqual(
            NoGroqModelsClient.calls[0][2]["model"],
            "llama/fallback",
        )


if __name__ == "__main__":
    unittest.main()
