import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import database
from database import USER_COLS
from tests.test_intro_messages import DatabaseWrapper


class ProfileMediaSetupTests(unittest.IsolatedAsyncioTestCase):
    def make_update(self, *, photo=None, video=None, voice=None):
        message = SimpleNamespace(
            photo=photo or [],
            video=video,
            voice=voice,
            delete=AsyncMock(),
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=9)),
        )
        return SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=123, first_name="User"),
            effective_chat=SimpleNamespace(id=123),
        )

    async def test_setup_accepts_photo_or_video_and_prompts_optional_voice(self):
        for media, expected_type, file_id, duration in (
            ("photo", "photo", "photo-main", 0),
            ("video", "video", "video-main", 10),
        ):
            with self.subTest(media=media):
                data = {"name": "User"}
                update = self.make_update(
                    photo=[SimpleNamespace(file_id=file_id)] if media == "photo" else None,
                    video=(
                        SimpleNamespace(file_id=file_id, duration=duration)
                        if media == "video" else None
                    ),
                )
                ctx = SimpleNamespace(
                    user_data={},
                    bot=SimpleNamespace(
                        send_message=AsyncMock(
                            return_value=SimpleNamespace(message_id=10)
                        )
                    ),
                )
                with (
                    patch("bot._get_setup_data", new=AsyncMock(return_value={"data": data})),
                    patch("bot._save_setup_data") as save_setup,
                    patch(
                        "storage.store_photo_from_file_id",
                        new=AsyncMock(return_value="photo-admin"),
                    ),
                    patch(
                        "storage.store_media_from_file_id",
                        new=AsyncMock(return_value="video-admin"),
                    ),
                ):
                    result = await bot.setup_photo(update, ctx)

                self.assertEqual(result, bot.SETUP_VOICE)
                saved_data = save_setup.call_args.kwargs["data"]
                self.assertEqual(saved_data["profile_media_type"], expected_type)
                self.assertEqual(saved_data["profile_media_id"], file_id)
                self.assertEqual(saved_data["profile_video_duration"], duration)
                markup = ctx.bot.send_message.await_args.kwargs["reply_markup"]
                self.assertEqual(
                    markup.inline_keyboard[0][0].callback_data,
                    "setupvoice:skip",
                )

    async def test_video_over_ten_seconds_is_rejected_without_storage_or_completion(self):
        update = self.make_update(
            video=SimpleNamespace(file_id="too-long", duration=11)
        )
        ctx = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(send_message=AsyncMock()),
        )
        with (
            patch("bot._get_setup_data", new=AsyncMock(return_value={"data": {}})),
            patch("storage.store_media_from_file_id", new=AsyncMock()) as store,
        ):
            result = await bot.setup_photo(update, ctx)
        self.assertEqual(result, bot.SETUP_PHOTO)
        store.assert_not_awaited()
        update.message.reply_text.assert_awaited_once()

    async def test_required_media_storage_failure_keeps_photo_step_open(self):
        update = self.make_update(
            photo=[SimpleNamespace(file_id="photo-main")]
        )
        ctx = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(send_message=AsyncMock()),
        )
        with (
            patch("bot._get_setup_data", new=AsyncMock(return_value={"data": {}})),
            patch("bot._save_setup_data") as save_setup,
            patch(
                "storage.store_photo_from_file_id",
                new=AsyncMock(side_effect=RuntimeError("storage unavailable")),
            ),
        ):
            result = await bot.setup_photo(update, ctx)
        self.assertEqual(result, bot.SETUP_PHOTO)
        save_setup.assert_not_called()
        update.message.reply_text.assert_awaited_once()

    async def test_voice_note_and_skip_both_finish_without_making_voice_required(self):
        for with_voice in (False, True):
            with self.subTest(with_voice=with_voice):
                data = {"profile_media_type": "photo"}
                update = self.make_update(
                    voice=SimpleNamespace(file_id="voice-main") if with_voice else None
                )
                ctx = SimpleNamespace(user_data={})
                with (
                    patch("bot._get_setup_data", new=AsyncMock(return_value={"data": data})),
                    patch("bot._save_setup_data") as save_setup,
                    patch(
                        "storage.store_media_from_file_id",
                        new=AsyncMock(return_value="voice-admin"),
                    ),
                    patch(
                        "bot._finish_profile_setup",
                        new=AsyncMock(return_value=bot.ConversationHandler.END),
                    ) as finish,
                ):
                    if with_voice:
                        result = await bot.setup_voice_note(update, ctx)
                        saved_data = save_setup.call_args.kwargs["data"]
                        self.assertEqual(saved_data["voice_note"], "voice-main")
                        self.assertEqual(
                            saved_data["voice_note_admin"], "voice-admin"
                        )
                    else:
                        update.callback_query = SimpleNamespace(
                            answer=AsyncMock(),
                            edit_message_reply_markup=AsyncMock(),
                        )
                        result = await bot.setup_voice_skip(update, ctx)
                        saved_data = save_setup.call_args.kwargs["data"]
                        self.assertEqual(saved_data["voice_note"], "")
                    self.assertEqual(result, bot.ConversationHandler.END)
                    finish.assert_awaited_once()

    async def test_voice_storage_failure_drops_optional_note_and_finishes(self):
        data = {"profile_media_type": "video"}
        update = self.make_update(voice=SimpleNamespace(file_id="voice-main"))
        ctx = SimpleNamespace(user_data={})
        with (
            patch("bot._get_setup_data", new=AsyncMock(return_value={"data": data})),
            patch("bot._save_setup_data") as save_setup,
            patch(
                "storage.store_media_from_file_id",
                new=AsyncMock(side_effect=RuntimeError("storage unavailable")),
            ),
            patch(
                "bot._finish_profile_setup",
                new=AsyncMock(return_value=bot.ConversationHandler.END),
            ) as finish,
        ):
            result = await bot.setup_voice_note(update, ctx)
        self.assertEqual(result, bot.ConversationHandler.END)
        saved = save_setup.call_args.kwargs["data"]
        self.assertEqual(saved["voice_note"], "")
        self.assertEqual(saved["voice_note_admin"], "")
        finish.assert_awaited_once()


class ProfileMediaPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_and_optional_voice_metadata_persist_in_user_record(self):
        for media_type, file_id, duration, voice_id in (
            ("photo", "photo-main", 0, ""),
            ("video", "video-main", 10, "voice-main"),
        ):
            with self.subTest(media_type=media_type):
                db = DatabaseWrapper()
                setup_data = {
                    "name": "Media user",
                    "age": 27,
                    "gender": "woman",
                    "interested_in": ["man"],
                    "city": "London",
                    "bio": "A sufficiently long profile bio",
                    "dating_intent": "long_term",
                    "profile_media_type": media_type,
                    "profile_media_id": file_id,
                    "profile_media_admin_id": f"admin-{file_id}",
                    "profile_video_duration": duration,
                    "voice_note": voice_id,
                    "voice_note_admin": "admin-voice" if voice_id else "",
                    "_edit_mode": True,
                }
                update = SimpleNamespace(
                    effective_user=SimpleNamespace(id=123, first_name="User"),
                    effective_chat=SimpleNamespace(id=123),
                )
                ctx = SimpleNamespace(
                    user_data={},
                    bot=SimpleNamespace(
                        send_message=AsyncMock(
                            return_value=SimpleNamespace(message_id=3)
                        )
                    ),
                )
                class GeoClient:
                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return None

                    async def get(self, *args, **kwargs):
                        return SimpleNamespace(
                            status_code=200, json=lambda: []
                        )

                try:
                    with (
                        patch("database.get_conn", return_value=db),
                        patch("database.cache_remote_profiles") as cache_profile,
                        patch("bot._invalidate_profile_cache"),
                        patch("bot._get_setup_data", new=AsyncMock(
                            return_value={"data": setup_data}
                        )),
                        patch("httpx.AsyncClient", return_value=GeoClient()),
                        patch("bot._track_bot_message", new=AsyncMock()),
                    ):
                        await bot._finish_profile_setup(update, ctx)

                    row = db.execute(
                        f"SELECT {', '.join(USER_COLS)} FROM users WHERE telegram_id=?",
                        ("123",),
                    ).fetchone()
                    profile = database.row_to_user(row)
                    self.assertEqual(profile.profile_media_type, media_type)
                    if media_type == "video":
                        self.assertEqual(profile.photo, "")
                        self.assertEqual(profile.profile_video, file_id)
                        self.assertEqual(profile.profile_video_duration, 10)
                        self.assertEqual(profile.voice_note, voice_id)
                    else:
                        self.assertEqual(profile.photo, file_id)
                        self.assertEqual(profile.profile_video, "")
                    cache_profile.assert_called_once()
                finally:
                    db.connection.close()


if __name__ == "__main__":
    unittest.main()
