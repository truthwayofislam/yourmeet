import os
import secrets
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

import bot as telegram_bot
from feature_store import FeatureStore
from routers.vibe import ensure_today_question, send_vibe_question_to_match
from vibe_matching import normalize_language


class VibeQuestionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.store = FeatureStore(
            path=root / "features.db",
            local_primary_path=root / "primary.db",
        )
        self.store.initialize()
        self.question_date = date(2026, 12, 14)

    def tearDown(self):
        self.tempdir.cleanup()

    async def test_localized_question_is_cached_per_language_and_shared_slot(self):
        localize = AsyncMock(side_effect=[
            {
                "question": "¿Qué tipo de humor te hace reír?",
                "option_a": "Memes cotidianos",
                "option_b": "Juegos de palabras",
            },
            {
                "question": "किस तरह का हास्य आपको हँसाता है?",
                "option_a": "रोज़मर्रा के मीम्स",
                "option_b": "शब्दों का खेल",
            },
        ])
        with patch("ai_router.generate_vibe_question", localize):
            spanish = await ensure_today_question(
                language="es",
                store=self.store,
                when=self.question_date,
            )
            spanish_cached = await ensure_today_question(
                language="es",
                store=self.store,
                when=self.question_date,
            )
            hindi = await ensure_today_question(
                language="hi",
                store=self.store,
                when=self.question_date,
            )

        self.assertEqual(spanish, spanish_cached)
        self.assertEqual(spanish["concept_id"], hindi["concept_id"])
        self.assertEqual(spanish["date"], hindi["date"])
        self.assertEqual(spanish["language"], "es")
        self.assertEqual(hindi["language"], "hi")
        self.assertEqual(localize.await_count, 2)

    async def test_failed_localization_falls_back_to_cached_english(self):
        localize = AsyncMock(return_value=None)
        with patch("ai_router.generate_vibe_question", localize):
            first = await ensure_today_question(
                language="hi",
                store=self.store,
                when=self.question_date,
            )
            second = await ensure_today_question(
                language="hi",
                store=self.store,
                when=self.question_date,
            )

        self.assertEqual(first, second)
        self.assertEqual(first["language"], "en")
        self.assertEqual(first["requested_language"], "hi")
        self.assertEqual(localize.await_count, 1)

    async def test_detected_language_codes_and_fallback_are_normalized(self):
        self.assertEqual(normalize_language("pt-BR"), "pt")
        self.assertEqual(normalize_language("fr-CA,fr;q=0.9"), "fr")
        self.assertEqual(normalize_language("unsupported"), "en")

    async def test_old_unversioned_vibe_callback_is_rejected_as_expired(self):
        query = SimpleNamespace(
            data="vibe:33:a",
            answer=AsyncMock(),
        )

        await telegram_bot.cb_vibe(
            SimpleNamespace(callback_query=query),
            None,
        )

        query.answer.assert_awaited_once_with(
            "This vibe question expired. Please open the latest one.",
            show_alert=True,
        )

    async def test_matched_users_receive_localized_variants_of_same_question(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        users = (
            SimpleNamespace(
                telegram_id=101,
                language="hi",
                is_blocked=False,
            ),
            SimpleNamespace(
                telegram_id=202,
                language="es",
                is_blocked=False,
            ),
        )
        localize = AsyncMock(side_effect=[
            {
                "question": "किस तरह का हास्य आपको हँसाता है?",
                "option_a": "रोज़मर्रा के मीम्स",
                "option_b": "शब्दों का खेल",
            },
            {
                "question": "¿Qué tipo de humor te hace reír?",
                "option_a": "Memes cotidianos",
                "option_b": "Juegos de palabras",
            },
        ])
        with (
            patch("routers.vibe.get_feature_store", return_value=self.store),
            patch("routers.vibe._utc_today", return_value=self.question_date),
            patch("ai_router.generate_vibe_question", localize),
        ):
            await send_vibe_question_to_match(bot, 33, *users)

        self.assertEqual(bot.send_message.await_count, 2)
        first_call, second_call = bot.send_message.await_args_list
        self.assertIn("किस तरह का हास्य", first_call.kwargs["text"])
        self.assertIn("¿Qué tipo de humor", second_call.kwargs["text"])
        first_buttons = first_call.kwargs["reply_markup"].inline_keyboard[0]
        second_buttons = second_call.kwargs["reply_markup"].inline_keyboard[0]
        first_data = [button.callback_data for button in first_buttons]
        second_data = [button.callback_data for button in second_buttons]
        self.assertEqual(first_data[0].rsplit(":", 1)[0], second_data[0].rsplit(":", 1)[0])
        self.assertTrue(all(len(callback_data.encode("utf-8")) <= 64 for callback_data in first_data + second_data))
        self.assertEqual(localize.await_count, 2)


if __name__ == "__main__":
    unittest.main()
