import asyncio
import unittest
import os
from unittest.mock import AsyncMock, Mock, patch

from telegram.ext import Application

import bot
from bot_commands import MAIN_BOT_COMMANDS
import sync_bot_commands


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

    def test_random_letter_commands_and_report_callback_are_registered(self):
        with patch.object(
            bot,
            "BOT_TOKEN",
            "123456:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
        ):
            app = bot.build_bot()

        handlers = [
            handler for group in app.handlers.values() for handler in group
        ]
        callbacks = {
            getattr(handler, "callback", None) for handler in handlers
        }
        commands = {
            command
            for handler in handlers
            if hasattr(handler, "commands")
            for command in handler.commands
        }
        self.assertIn("letter", commands)
        self.assertIn("letters", commands)
        self.assertIn(bot.cmd_letter, callbacks)
        self.assertIn(bot.cmd_letters, callbacks)
        self.assertIn(bot.cb_report_random_letter, callbacks)

    def test_main_menu_contains_every_registered_user_command(self):
        with patch.object(
            bot,
            "BOT_TOKEN",
            "123456:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
        ):
            app = bot.build_bot()

        registered = {
            command
            for handlers in app.handlers.values()
            for handler in handlers
            if hasattr(handler, "commands")
            for command in handler.commands
        }
        menu = {command.command for command in MAIN_BOT_COMMANDS}
        self.assertLessEqual(registered, menu)

    def test_one_shot_sync_updates_menu_using_environment_token(self):
        telegram_bot = Mock()
        telegram_bot.initialize = AsyncMock()
        telegram_bot.set_my_commands = AsyncMock()
        telegram_bot.shutdown = AsyncMock()
        with (
            patch.dict(os.environ, {"TELEGRAM_BOTS_KEY": "test-token"}),
            patch.object(sync_bot_commands, "load_dotenv"),
            patch.object(sync_bot_commands, "Bot", return_value=telegram_bot) as bot_class,
        ):
            asyncio.run(sync_bot_commands.sync_commands())

        bot_class.assert_called_once_with(token="test-token")
        telegram_bot.initialize.assert_awaited_once()
        telegram_bot.set_my_commands.assert_awaited_once_with(
            list(MAIN_BOT_COMMANDS)
        )
        telegram_bot.shutdown.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
