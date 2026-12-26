import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest

import bot
from product import TERMS_VERSION


class TelegramBotUxTests(unittest.IsolatedAsyncioTestCase):
    async def test_approved_start_shows_quick_actions_and_reminder_opt_in(self):
        user = SimpleNamespace(
            id=5,
            name="Riya",
            language="en",
            terms_accepted=1,
            terms_version=TERMS_VERSION,
            photo="profile-photo",
            profile_video="",
            age=25,
            gender="woman",
            interested_in='["man"]',
            is_approved=True,
        )
        message = SimpleNamespace(
            message_id=10,
            reply_text=AsyncMock(
                return_value=SimpleNamespace(message_id=11)
            ),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=55, language_code="en"),
            effective_chat=SimpleNamespace(id=55),
            message=message,
        )
        ctx = SimpleNamespace(
            args=[],
            user_data={},
            bot=SimpleNamespace(send_chat_action=AsyncMock()),
        )

        with (
            patch.object(bot, "_get_user", return_value=user),
            patch.object(bot, "_cleanup_chat", new_callable=AsyncMock),
            patch.object(bot, "_track_bot_message", new_callable=AsyncMock),
            patch.object(bot, "_prefetch_candidates") as prefetch,
        ):
            result = await bot.cmd_start(update, ctx)

        self.assertEqual(result, bot.ConversationHandler.END)
        ctx.bot.send_chat_action.assert_awaited_once()
        prefetch.assert_not_called()
        text = message.reply_text.await_args.args[0]
        self.assertIn("Welcome back", text)
        self.assertNotEqual(text, bot.s("en", "welcome"))
        callbacks = [
            button.callback_data
            for row in message.reply_text.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            for button in row
        ]
        self.assertEqual(
            callbacks,
            ["next", "cmd:profile", "cmd:matches", "engagement:on"],
        )

    async def test_next_callback_double_tap_runs_search_once(self):
        query = SimpleNamespace(
            data="next",
            id="callback-1",
            answer=AsyncMock(),
            message=SimpleNamespace(
                message_id=20,
                chat_id=55,
                reply_text=AsyncMock(),
            ),
        )
        user = SimpleNamespace(id=5, is_approved=True)
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=55),
            effective_chat=SimpleNamespace(id=55),
        )
        ctx = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(send_chat_action=AsyncMock()),
        )

        with (
            patch.object(bot, "_get_user", return_value=user) as get_user,
            patch.object(
                bot, "_send_next_profile", new_callable=AsyncMock
            ) as send_next,
        ):
            await bot.cb_next(update, ctx)
            await bot.cb_next(update, ctx)

        self.assertEqual(get_user.call_count, 1)
        send_next.assert_awaited_once()
        self.assertEqual(query.answer.await_count, 2)

    async def test_pending_intro_callback_does_not_repeat_profile_read(self):
        query = SimpleNamespace(
            data="message:12",
            answer=AsyncMock(),
            message=SimpleNamespace(
                message_id=30,
                chat_id=55,
                reply_text=AsyncMock(),
            ),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=55),
            effective_chat=SimpleNamespace(id=55),
        )
        ctx = SimpleNamespace(
            user_data={
                "pending_intro": {
                    "target_id": 12,
                    "started_at": time.monotonic(),
                }
            },
            bot=SimpleNamespace(send_chat_action=AsyncMock()),
        )

        with patch.object(bot, "_get_user") as get_user:
            await bot.cb_message_intro(update, ctx)

        get_user.assert_not_called()
        query.answer.assert_awaited_once()
        query.message.reply_text.assert_not_awaited()

    async def test_transient_telegram_message_errors_are_non_fatal(self):
        bot_client = SimpleNamespace(
            delete_message=AsyncMock(
                side_effect=BadRequest("Message to delete not found")
            ),
            send_chat_action=AsyncMock(),
        )
        message = SimpleNamespace(
            edit_text=AsyncMock(
                side_effect=BadRequest("Message is not modified")
            ),
            edit_reply_markup=AsyncMock(
                side_effect=BadRequest("Message to edit not found")
            ),
        )

        self.assertFalse(
            await bot._safe_delete_message(bot_client, 55, 1)
        )
        self.assertTrue(
            await bot._safe_edit_message_text(message, "same")
        )
        self.assertFalse(
            await bot._safe_edit_message_reply_markup(message)
        )
        self.assertTrue(
            await bot._send_chat_action(bot_client, 55, "typing")
        )

    async def test_chat_action_failure_does_not_block_handler_progress(self):
        from telegram.error import NetworkError
        bot_client = SimpleNamespace(
            send_chat_action=AsyncMock(
                side_effect=NetworkError("temporarily unavailable")
            )
        )
        self.assertFalse(
            await bot._send_chat_action(bot_client, 55, "upload_video")
        )
