import os
import secrets
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

import bot
from strings import NEW_STRINGS, STRINGS, get


class LocalizationTests(unittest.IsolatedAsyncioTestCase):
    def test_translation_catalog_covers_every_supported_language(self):
        supported = {code for _, code in bot.LANGUAGE_OPTIONS}
        self.assertEqual(supported, set(STRINGS))

        for key, translations in NEW_STRINGS.items():
            with self.subTest(key=key):
                self.assertEqual(set(translations), supported)

    def test_dynamic_translation_placeholders_are_complete(self):
        for lang in STRINGS:
            with self.subTest(language=lang):
                message = get(
                    lang,
                    "onboarding_terms",
                    app_name="Vibely",
                    terms_url="https://example.test/terms",
                    privacy_url="https://example.test/privacy",
                )
                self.assertIn("https://example.test/terms", message)
                self.assertIn("https://example.test/privacy", message)
                self.assertNotIn("{terms_url}", message)
                self.assertNotIn("{privacy_url}", message)

    def test_onboarding_vibe_prompts_are_available_in_every_language(self):
        for language in STRINGS:
            for key in (
                "vibe_connect_prompt",
                "vibe_weekend_prompt",
                "vibe_conversation_prompt",
                "vibe_energy_prompt",
                "vibe_all_done",
                "vibe_unavailable",
            ):
                with self.subTest(language=language, key=key):
                    self.assertTrue(get(language, key).strip())

    def test_chat_feedback_and_trust_strings_are_localized(self):
        for language in STRINGS:
            with self.subTest(language=language):
                for key in (
                    "chat_feedback_awkward",
                    "chat_feedback_grateful",
                    "chat_feedback_ai_notice",
                    "chat_feedback_saved",
                    "chat_feedback_cooldown",
                    "chat_feedback_rate_limited",
                    "chat_feedback_inactive",
                    "trust_unavailable",
                ):
                    self.assertTrue(get(language, key).strip())
                summary = get(
                    language,
                    "trust_profile_summary",
                    score=50,
                    grateful=1,
                    awkward=0,
                )
                self.assertIn("50", summary)
                self.assertNotIn("{score}", summary)
                self.assertNotIn("{grateful}", summary)
                self.assertNotIn("{awkward}", summary)

    def test_daily_vibe_result_strings_are_localized_and_formatted(self):
        for language in STRINGS:
            with self.subTest(language=language):
                matched = get(
                    language,
                    "vibe_result_matched",
                    name="Alex",
                    question="Question",
                    choice="Option",
                    percent=75,
                    matched=3,
                    asked=4,
                )
                different = get(
                    language,
                    "vibe_result_different",
                    name="Alex",
                    question="Question",
                    your_choice="Option A",
                    their_choice="Option B",
                    percent=50,
                    matched=2,
                    asked=4,
                )
                self.assertIn("Question", matched)
                self.assertIn("Question", different)
                self.assertNotIn("{name}", matched)
                self.assertNotIn("{your_choice}", different)

    async def test_onboarding_language_is_saved_before_terms_are_accepted(self):
        connection = sqlite3.connect(":memory:")
        connection.execute(
            """CREATE TABLE users (
                   id INTEGER PRIMARY KEY,
                   name TEXT,
                   telegram_id TEXT UNIQUE,
                   language TEXT DEFAULT 'en',
                   terms_accepted INTEGER DEFAULT 0
               )"""
        )

        class NonClosingConnection:
            def execute(self, *args, **kwargs):
                return connection.execute(*args, **kwargs)

            def commit(self):
                connection.commit()

            def close(self):
                pass

        query = SimpleNamespace(
            data="onboardlang:hi",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=123, first_name="Test"),
        )

        with patch("database.get_conn", return_value=NonClosingConnection()):
            await bot.cb_onboarding_language(update, SimpleNamespace())

        row = connection.execute(
            "SELECT language, terms_accepted FROM users WHERE telegram_id='123'"
        ).fetchone()
        self.assertEqual(row, ("hi", 0))
        query.edit_message_text.assert_awaited_once()
        self.assertIn("शर्तें", query.edit_message_text.await_args.args[0])
        connection.close()

    async def test_new_start_displays_language_picker_before_terms(self):
        message = SimpleNamespace(
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=7))
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=123, language_code="en"),
            effective_chat=SimpleNamespace(id=123),
            message=message,
        )
        context = SimpleNamespace(
            args=[],
            user_data={},
            bot=SimpleNamespace(send_chat_action=AsyncMock()),
        )

        with (
            patch.object(bot, "_get_user", return_value=None),
            patch.object(bot, "_cleanup_chat", new_callable=AsyncMock),
            patch.object(bot, "_track_bot_message", new_callable=AsyncMock),
        ):
            await bot.cmd_start(update, context)

        message.reply_text.assert_awaited_once()
        args = message.reply_text.await_args
        self.assertEqual(args.args[0], get("en", "choose_language"))
        callback_data = [
            button.callback_data
            for row in args.kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertTrue(callback_data)
        self.assertTrue(all(value.startswith("onboardlang:") for value in callback_data))


if __name__ == "__main__":
    unittest.main()
