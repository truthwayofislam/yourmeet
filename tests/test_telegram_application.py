import unittest
from unittest.mock import patch

from telegram.ext import Application

import bot


class TelegramApplicationTests(unittest.TestCase):
    def test_application_builder_constructs_application(self):
        app = (
            Application.builder()
            .token("123456:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
            .build()
        )

        self.assertIsInstance(app, Application)

    def test_chat_feedback_callback_is_registered(self):
        with patch.object(
            bot,
            "BOT_TOKEN",
            "123456:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
        ):
            app = bot.build_bot()

        handlers = [
            handler for group in app.handlers.values() for handler in group
        ]
        self.assertTrue(
            any(
                getattr(handler, "callback", None) is bot.cb_chat_feedback
                for handler in handlers
            )
        )

    def test_reengagement_command_and_opt_out_callback_are_registered(self):
        with patch.object(
            bot,
            "BOT_TOKEN",
            "123456:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
        ):
            app = bot.build_bot()

        handlers = [
            handler for group in app.handlers.values() for handler in group
        ]
        self.assertTrue(
            any(
                getattr(handler, "callback", None) is bot.cmd_engagement
                for handler in handlers
            )
        )
        self.assertTrue(
            any(
                getattr(handler, "callback", None) is bot.cb_engagement
                for handler in handlers
            )
        )


if __name__ == "__main__":
    unittest.main()
