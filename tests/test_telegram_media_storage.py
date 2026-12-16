import unittest
from unittest.mock import patch

import storage


class TelegramMediaStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_storage_configuration_is_an_explicit_failure(self):
        with patch.dict(
            "os.environ",
            {
                "ADMIN_BOT_TOKEN": "",
                "TELEGRAM_BOTS_KEY": "",
                "TELEGRAM_STORAGE_CHAT_ID": "",
                "ADMIN_TG_ID": "",
            },
            clear=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "not configured"):
                await storage.store_media_from_file_id("main-file", "video")

    async def test_media_is_reuploaded_and_returns_admin_bot_file_id(self):
        class Response:
            def __init__(self, payload=None, body=b""):
                self.payload = payload
                self.body = body

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def aiter_bytes(self):
                yield self.body

        class Client:
            def __init__(self, responses):
                self.responses = responses
                self.post_arguments = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def get(self, *_args, **_kwargs):
                return self.responses.pop(0)

            def stream(self, *_args, **_kwargs):
                return self.responses.pop(0)

            async def post(self, *_args, **kwargs):
                self.post_arguments = kwargs
                return self.responses.pop(0)

        client = Client([
            Response({
                "ok": True,
                "result": {"file_size": 3, "file_path": "videos/source.mp4"},
            }),
            Response(body=b"vid"),
            Response({
                "ok": True,
                "result": {"video": {"file_id": "admin-video-file"}},
            }),
        ])
        with (
            patch.dict(
                "os.environ",
                {
                    "ADMIN_BOT_TOKEN": "admin-test-token",
                    "TELEGRAM_BOTS_KEY": "main-test-token",
                    "TELEGRAM_STORAGE_CHAT_ID": "",
                    "ADMIN_TG_ID": "12345",
                },
                clear=False,
            ),
            patch("storage.httpx.AsyncClient", return_value=client),
        ):
            admin_file_id = await storage.store_media_from_file_id(
                "main-video-file", "video"
            )

        self.assertEqual(admin_file_id, "admin-video-file")
        self.assertEqual(
            client.post_arguments["data"]["chat_id"],
            "12345",
        )


if __name__ == "__main__":
    unittest.main()
