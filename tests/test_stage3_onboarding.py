import os
import secrets
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))

import bot
from feature_store import FeatureStore
from vibe_matching import ONBOARDING_QUESTIONS, question_records


class Stage3OnboardingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.store = FeatureStore(
            path=root / "features.db",
            local_primary_path=root / "primary.db",
        )
        self.store.initialize()
        self.store.seed_profile_vibe_questions(question_records())
        self.user = SimpleNamespace(id=123, language="en")
        self.context = SimpleNamespace(user_data={})

    def tearDown(self):
        self.tempdir.cleanup()

    def make_update(self, data, callback_id):
        query = SimpleNamespace(
            data=data,
            id=callback_id,
            answer=AsyncMock(),
            message=SimpleNamespace(reply_text=AsyncMock()),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=456, language_code="en"),
            effective_chat=SimpleNamespace(id=456),
        )
        return update, query

    async def test_vibe_answer_is_saved_and_advances_interactive_flow(self):
        update, query = self.make_update(
            "vibeonboard:connect:deep", "callback-connect"
        )
        with (
            patch.object(bot, "_get_user", return_value=self.user),
            patch("feature_store.get_feature_store", return_value=self.store),
            patch.object(
                bot,
                "_show_onboarding_vibe_question",
                new_callable=AsyncMock,
            ) as show_next,
        ):
            state = await bot.setup_vibe_answer(update, self.context)

        self.assertEqual(state, bot.SETUP_VIBE)
        self.assertEqual(
            self.store.get_profile_vibe_answers(123)["connect"],
            {
                "version": 1,
                "answer_key": "deep",
                "tags": ["deep_talk"],
            },
        )
        self.assertEqual(self.store.pending_outbox_count(), 1)
        self.assertEqual(show_next.await_args.args[-1]["question_id"], "weekend")
        query.answer.assert_awaited_once()

    async def test_profile_setup_enters_versioned_vibe_questions_after_intent(self):
        query = SimpleNamespace(
            data="di:long_term",
            answer=AsyncMock(),
            message=SimpleNamespace(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=456, language_code="en"),
            effective_chat=SimpleNamespace(id=456),
        )
        with (
            patch.object(bot, "_get_user", return_value=self.user),
            patch.object(bot, "_get_setup_data", new_callable=AsyncMock,
                         return_value={"data": {}}),
            patch.object(bot, "_save_setup_data"),
            patch("feature_store.get_feature_store", return_value=self.store),
            patch.object(bot, "_show_onboarding_vibe_question",
                         new_callable=AsyncMock) as show_question,
        ):
            state = await bot.setup_dating_intent(update, self.context)

        self.assertEqual(state, bot.SETUP_VIBE)
        self.assertEqual(show_question.await_args.args[-1]["question_id"], "connect")

    async def test_unavailable_feature_store_does_not_block_profile_setup(self):
        query = SimpleNamespace(
            data="di:long_term",
            answer=AsyncMock(),
            message=SimpleNamespace(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=456, language_code="en"),
            effective_chat=SimpleNamespace(id=456),
        )
        with (
            patch.object(bot, "_get_user", return_value=self.user),
            patch.object(bot, "_get_setup_data", new_callable=AsyncMock,
                         return_value={"data": {}}),
            patch.object(bot, "_save_setup_data"),
            patch("feature_store.get_feature_store",
                  side_effect=RuntimeError("feature store unavailable")),
            patch.object(bot, "_edit_setup_msg", new_callable=AsyncMock) as edit,
        ):
            state = await bot.setup_dating_intent(update, self.context)

        self.assertEqual(state, bot.SETUP_PHOTO)
        self.assertIn("temporarily unavailable", edit.await_args.args[3])

    async def test_final_answer_advances_to_photo_and_duplicate_callback_is_idempotent(self):
        final_question = ONBOARDING_QUESTIONS[-1]
        data = f"vibeonboard:{final_question['question_id']}:big_crowd"
        update, query = self.make_update(data, "callback-final")
        with (
            patch.object(bot, "_get_user", return_value=self.user),
            patch("feature_store.get_feature_store", return_value=self.store),
            patch.object(bot, "_edit_setup_msg", new_callable=AsyncMock) as edit,
        ):
            state = await bot.setup_vibe_answer(update, self.context)
            replay_state = await bot.setup_vibe_answer(update, self.context)

        self.assertEqual(state, bot.SETUP_PHOTO)
        self.assertEqual(replay_state, bot.SETUP_PHOTO)
        self.assertEqual(self.store.pending_outbox_count(), 1)
        self.assertEqual(
            self.store.get_profile_vibe_answers(123)["energy"]["answer_key"],
            "big_crowd",
        )
        self.assertEqual(edit.await_count, 2)
        self.assertIn("profile photo", edit.await_args.args[3].lower())

    async def test_invalid_answer_is_rejected_without_writing(self):
        update, query = self.make_update(
            "vibeonboard:connect:unknown", "callback-invalid"
        )
        with (
            patch.object(bot, "_get_user", return_value=self.user),
            patch("feature_store.get_feature_store", return_value=self.store),
        ):
            state = await bot.setup_vibe_answer(update, self.context)

        self.assertEqual(state, bot.SETUP_VIBE)
        self.assertEqual(self.store.pending_outbox_count(), 0)
        query.answer.assert_awaited_once()
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])


if __name__ == "__main__":
    unittest.main()
