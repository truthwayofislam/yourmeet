import unittest

from telegram.ext import Application


class TelegramApplicationTests(unittest.TestCase):
    def test_application_builder_constructs_application(self):
        app = (
            Application.builder()
            .token("123456:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
            .build()
        )

        self.assertIsInstance(app, Application)


if __name__ == "__main__":
    unittest.main()
