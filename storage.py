"""Telegram Bot API storage for profile media."""

import os

import httpx


_MAX_STORED_MEDIA_BYTES = 20 * 1024 * 1024
_MEDIA_METHODS = {
    "photo": ("sendPhoto", "photo", "photo.jpg", "image/jpeg"),
    "video": ("sendVideo", "video", "video.mp4", "video/mp4"),
    "voice": ("sendVoice", "voice", "voice.ogg", "audio/ogg"),
}


def _admin_token() -> str:
    return os.getenv("ADMIN_BOT_TOKEN", "").strip().strip("'\"")


def _main_token() -> str:
    return os.getenv("TELEGRAM_BOTS_KEY", "").strip().strip("'\"")


def _storage_chat_id() -> str:
    return (
        os.getenv("TELEGRAM_STORAGE_CHAT_ID", "").strip().strip("'\"")
        or os.getenv("ADMIN_TG_ID", "").strip().strip("'\"")
    )


def is_configured() -> bool:
    return bool(_admin_token() and _main_token() and _storage_chat_id())


async def _store_media_from_file_id(file_id: str, media_type: str) -> str:
    if media_type not in _MEDIA_METHODS:
        raise ValueError("Unsupported Telegram media type.")
    admin_token = _admin_token()
    main_token = _main_token()
    chat_id = _storage_chat_id()
    if not admin_token or not main_token or not chat_id:
        raise RuntimeError("Telegram media storage is not configured.")

    method, field, filename, content_type = _MEDIA_METHODS[media_type]
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(
                f"https://api.telegram.org/bot{main_token}/getFile",
                params={"file_id": file_id},
            )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise RuntimeError("Telegram could not retrieve the profile media.")
        file_info = payload.get("result") or {}
        if int(file_info.get("file_size") or 0) > _MAX_STORED_MEDIA_BYTES:
            raise ValueError("Profile media exceeds the storage size limit.")
        file_path = file_info.get("file_path")
        if not file_path:
            raise RuntimeError("Telegram did not return a media file path.")

        chunks = []
        size = 0
        async with httpx.AsyncClient(timeout=30) as client:
            async with client.stream(
                "GET",
                f"https://api.telegram.org/file/bot{main_token}/{file_path}",
            ) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > _MAX_STORED_MEDIA_BYTES:
                        raise ValueError("Profile media exceeds the storage size limit.")
                    chunks.append(chunk)

        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{admin_token}/{method}",
                data={"chat_id": chat_id},
                files={
                    field: (
                        filename,
                        b"".join(chunks),
                        content_type,
                    )
                },
            )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise RuntimeError("Telegram could not store the profile media.")
        media = payload.get("result") or {}
        if media_type == "photo":
            photos = media.get("photo") or []
            admin_file_id = photos[-1].get("file_id") if photos else None
        else:
            admin_file_id = (media.get(media_type) or {}).get("file_id")
        if not admin_file_id:
            raise RuntimeError("Telegram did not return a stored media reference.")
        return admin_file_id
    except Exception as exc:
        import logging
        logging.getLogger("vibely.errors").error(
            "telegram media storage failed error_type=%s",
            type(exc).__name__,
        )
        raise RuntimeError("Telegram profile media storage failed.") from exc


async def store_photo_from_file_id(bot, file_id: str) -> str:
    """Return a storage-chat photo id owned by the admin bot when available."""
    return await _store_media_from_file_id(file_id, "photo")


async def store_media_from_file_id(file_id: str, media_type: str) -> str:
    """Store a Telegram video or voice note and return its admin-bot file id."""
    if media_type not in {"video", "voice"}:
        raise ValueError("Only videos and voice notes use this storage helper.")
    return await _store_media_from_file_id(file_id, media_type)
