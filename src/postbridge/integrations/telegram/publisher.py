"""Publisher для публикации постов в Telegram-каналы через Bot API.

Используется только Bot API. Telethon — только для платных исторических переносов (TelegramFetcher).
"""

from __future__ import annotations

import logging
import json
from urllib.parse import urlparse

import httpx

from postbridge.api.schemas import TelegramCredentials
from postbridge.config import Settings, get_settings
from postbridge.domain.errors import ConfigurationError, ExternalApiError
from postbridge.domain.models import PostPayload, TelegramAlbumReceipt
from postbridge.integrations.media_download import (
    DownloadedMedia, article_media_error, article_media_type, media_urls, read_article_media,
)
from postbridge.integrations.telegram.photo_validation import is_valid_telegram_photo, static_webp_as_png
from postbridge.integrations.telegram.proxy_config import (
    httpx_proxy_arg,
    should_retry_telegram_bot_api_without_proxy,
)

TG_BOT_API = "https://api.telegram.org/bot"
_PHOTO_UPLOAD_MAX_BYTES = 10_000_000
_VIDEO_UPLOAD_MAX_BYTES = 50_000_000

logger = logging.getLogger(__name__)


def _chat_id_from_channel(target_channel: str) -> str:
    """Преобразует target_channel в chat_id для Bot API (@channel или -100...)."""
    s = target_channel.strip()
    if s.startswith("tg/"):
        s = s[3:]
    if s.startswith("@"):
        return s
    if s.lstrip("-").isdigit():
        return s
    return f"@{s}" if not s.startswith("@") else s


def _is_image_url(url: str) -> bool:
    path = (urlparse(url).path or "").lower()
    return any(path.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"))


def _caption(text: str, link_url: str | None) -> str:
    limit = 1024
    link = (link_url or "").strip()
    link_units = len(link.encode("utf-16-le")) // 2
    if link_units > limit:
        raise article_media_error("telegram", "CAPTION_LINK_TOO_LONG", "The article link exceeds the Telegram caption limit")
    body = text.replace(link, "").strip() if link else text.strip()
    budget = max(0, limit - link_units - (2 if link else 0))
    # Counting UTF-16 units is conservative for text containing astral characters.
    prefix = body.encode("utf-16-le")[:budget * 2].decode("utf-16-le", errors="ignore").rstrip()
    return "\n\n".join(part for part in (prefix, link) if part)


MAX_NATIVE_ARTICLE_ATTACHMENTS = 2


def validate_article_media(payload: PostPayload, urls: list[str]) -> tuple[list[str], str]:
    """Check article layout and trusted metadata without reading attachment bytes."""
    if len(urls) > MAX_NATIVE_ARTICLE_ATTACHMENTS:
        raise article_media_error("telegram", "UNSUPPORTED", "Use one native attachment or a two-photo album")
    types = [article_media_type(payload, url, source="telegram", allow_webp=True) for url in urls]
    if "video/mp4" in types and len(types) != 1:
        raise article_media_error("telegram", "UNSUPPORTED", "Use a single MP4 or a photo-only album")
    for url, content_type in zip(urls, types, strict=True):
        limit = _VIDEO_UPLOAD_MAX_BYTES if content_type == "video/mp4" else _PHOTO_UPLOAD_MAX_BYTES
        if not 0 < payload.article_media[url].byte_size <= limit:
            raise article_media_error("telegram", "TOO_LARGE", "The attachment exceeds the provider size limit")
    return types, _caption(payload.text or "", payload.link_url)


def _unknown_receipt(chat_id: str) -> ExternalApiError:
    return ExternalApiError(code="EXTERNAL_API_TELEGRAM_UNKNOWN_RESULT", message="Telegram returned an incomplete media receipt",
                            source="telegram", retryable=True, details={"target_channel": chat_id})


def _media_result(response: httpx.Response, chat_id: str) -> object:
    response.raise_for_status()
    try:
        body = response.json()
    except ValueError:
        raise _unknown_receipt(chat_id) from None
    return body.get("result") if isinstance(body, dict) and body.get("ok") is True else None


def _message_id(message: object) -> int | None:
    value = message.get("message_id") if isinstance(message, dict) else None
    return value if type(value) is int and value > 0 else None


def _file_id_present(media: object) -> bool:
    file_id = media.get("file_id") if isinstance(media, dict) else None
    return isinstance(file_id, str) and bool(file_id.strip())


class TelegramPublisher:
    """Клиент для публикации постов в Telegram через Bot API."""

    # Через SOCKS первый TLS к api.telegram.org может быть заметно дольше 30 с
    _BOT_API_TIMEOUT = 120.0

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()

    def _request_bot_api(
        self, method: str, url: str, *, allow_direct_fallback: bool = True, **kwargs: object,
    ) -> httpx.Response:
        """HTTP-запрос к Bot API с опциональным прокси и одним фолбэком на прямой."""
        proxy_url = httpx_proxy_arg(self.settings.telegram_proxy_url)
        timeout = httpx.Timeout(self._BOT_API_TIMEOUT)
        use_fallback = allow_direct_fallback and self.settings.telegram_proxy_fallback_direct

        def _once(proxy: str | None) -> httpx.Response:
            with httpx.Client(timeout=timeout, proxy=proxy) as client:
                return client.request(method, url, **kwargs)

        try:
            return _once(proxy_url)
        except Exception as exc:
            if (
                use_fallback
                and proxy_url is not None
                and should_retry_telegram_bot_api_without_proxy(exc)
            ):
                logger.warning(
                    "telegram_proxy_fallback_used reason=%s method=%s",
                    type(exc).__name__,
                    method,
                )
                return _once(None)
            raise

    def publish_post(
        self,
        target_channel: str,
        payload: PostPayload,
        credentials: TelegramCredentials | None = None,
    ) -> str | None:
        """Публикует пост в канал через Bot API. Возвращает message_id."""
        creds = credentials or self._credentials_from_env()
        token = creds.bot_token or ""
        if not token.strip():
            raise ConfigurationError(
                "Missing TELEGRAM_BOT_TOKEN for Telegram publishing. "
                "Use Bot API for publishing; Telethon is only for paid historical migrations."
            )

        chat_id = _chat_id_from_channel(target_channel)
        text = payload.text or ""

        try:
            if payload.telegram_album:
                photos = [DownloadedMedia("", data, "image/png", f"photo{index}.png")
                          for index, data in enumerate(payload.telegram_album)]
                messages = self._send_album(token, chat_id, photos, _caption(text, payload.link_url))
                return str(messages[0]["message_id"])
            if payload.article_media is not None:
                urls = media_urls(payload, limit=3)
                if urls:
                    return self._send_article_media(token, chat_id, payload, urls)
            if payload.media_type == "video":
                return self._send_video(token, chat_id, payload.media_url or "", _caption(text, payload.link_url))
            media_url = payload.media_url or (payload.media_urls[0] if payload.media_urls else None)
            if media_url is not None:
                caption = _caption(text, payload.link_url)
                if payload.media_type == "image" or _is_image_url(media_url):
                    return self._send_photo(token, chat_id, media_url, caption)
                return self._send_document(token, chat_id, media_url, caption)
            return self._send_message(token, chat_id, text)
        except httpx.HTTPStatusError as exc:
            raise ExternalApiError(
                code="EXTERNAL_API_TELEGRAM_PUBLISH_ERROR",
                message=f"Telegram Bot API error: {exc.response.text[:200]}",
                source="telegram",
                retryable=exc.response.status_code >= 500,
                details={
                    "target_channel": target_channel,
                    "status_code": exc.response.status_code,
                },
            ) from exc
        except httpx.RequestError as exc:
            raise ExternalApiError(
                code="EXTERNAL_API_TELEGRAM_PUBLISH_ERROR",
                message="Telegram Bot API request failed",
                source="telegram",
                retryable=True,
                details={"target_channel": target_channel, "reason": type(exc).__name__},
            ) from exc

    def _send_article_media(self, token: str, chat_id: str, payload: PostPayload, urls: list[str]) -> str | None:
        types, caption = validate_article_media(payload, urls)
        if types == ["video/mp4"]:
            video = read_article_media(payload, urls[0], source="telegram", max_bytes=_VIDEO_UPLOAD_MAX_BYTES)
            return self._send_uploaded_video(token, chat_id, video, caption)

        photos = []
        for url in urls:
            photo = read_article_media(
                payload, url, source="telegram", max_bytes=_PHOTO_UPLOAD_MAX_BYTES, allow_webp=True,
            )
            if photo.content_type == "image/webp":
                png = static_webp_as_png(photo.data, max_bytes=_PHOTO_UPLOAD_MAX_BYTES)
                if png is None:
                    raise article_media_error("telegram", "INVALID", "The WebP must be a static photo within Telegram limits")
                photo = DownloadedMedia(url, png, "image/png", "postbridge-media.png")
            if not is_valid_telegram_photo(photo.data, png=photo.content_type == "image/png"):
                raise article_media_error("telegram", "INVALID", "The managed photo does not meet Telegram image limits")
            photos.append(photo)
        if len(photos) == 1:
            return self._send_uploaded_photo(token, chat_id, photos[0], caption)

        messages = self._send_album(token, chat_id, photos, caption)
        group_id = messages[0].get("media_group_id")
        if not isinstance(group_id, str) or not group_id.strip():
            raise _unknown_receipt(chat_id)
        for message in messages:
            sizes = message.get("photo")
            if (message.get("media_group_id") != group_id or not isinstance(sizes, list)
                    or not any(_file_id_present(size) for size in sizes)):
                raise _unknown_receipt(chat_id)
        message_ids = tuple(message["message_id"] for message in messages)
        payload.telegram_album_receipt = TelegramAlbumReceipt(media_group_id=group_id, message_ids=message_ids)
        return str(message_ids[0])

    def _send_album(self, token: str, chat_id: str, photos: list[DownloadedMedia], caption: str) -> list[dict]:
        media = [{"type": "photo", "media": f"attach://photo{index}", **({"caption": caption} if index == 0 else {})}
                 for index in range(len(photos))]
        files = {f"photo{index}": (photo.filename, photo.data, photo.content_type) for index, photo in enumerate(photos)}
        # The ordinary delivery journal will hold an ambiguous POST. Do not
        # repeat the send through a different transport.
        response = self._request_bot_api(
            "POST", f"{TG_BOT_API}{token}/sendMediaGroup", allow_direct_fallback=False,
            data={"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)}, files=files,
        )
        results = _media_result(response, chat_id)
        if not isinstance(results, list) or len(results) != len(photos):
            raise _unknown_receipt(chat_id)
        ids = [_message_id(message) for message in results]
        if None in ids or len(set(ids)) != len(photos):
            raise _unknown_receipt(chat_id)
        return results

    def _send_uploaded_video(self, token: str, chat_id: str, video: DownloadedMedia, caption: str) -> str:
        response = self._request_bot_api(
            "POST", f"{TG_BOT_API}{token}/sendVideo", allow_direct_fallback=False,
            data={"chat_id": chat_id, "caption": caption, "supports_streaming": "true"},
            files={"video": (video.filename, video.data, video.content_type)},
        )
        message = _media_result(response, chat_id)
        message_id = _message_id(message)
        if message_id is None or not _file_id_present(message.get("video")):
            raise _unknown_receipt(chat_id)
        return str(message_id)

    def _send_video(self, token: str, chat_id: str, video_url: str, caption: str) -> str:
        # One attempt only. A timeout after POST may mean the video was already sent.
        with httpx.Client(timeout=httpx.Timeout(self._BOT_API_TIMEOUT),
                          proxy=httpx_proxy_arg(self.settings.telegram_proxy_url)) as client:
            response = client.post(f"{TG_BOT_API}{token}/sendVideo", json={
                "chat_id": chat_id, "video": video_url, "caption": caption, "supports_streaming": True})
            response.raise_for_status()
            data = response.json()
        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(result, dict) or not result.get("message_id"):
            raise ExternalApiError(code="EXTERNAL_API_TELEGRAM_UNKNOWN_RESULT", message="Telegram returned no message identifier",
                source="telegram", retryable=True, details={"target_channel": chat_id})
        return str(result["message_id"])

    def _send_message(self, token: str, chat_id: str, text: str) -> str | None:
        url = f"{TG_BOT_API}{token}/sendMessage"
        r = self._request_bot_api(
            "POST", url, json={"chat_id": chat_id, "text": text or "."}
        )
        r.raise_for_status()
        data = r.json()
        result = data.get("result")
        if isinstance(result, dict) and "message_id" in result:
            return str(result["message_id"])
        return None

    def _send_photo(
        self, token: str, chat_id: str, photo_url: str, caption: str = ""
    ) -> str | None:
        url = f"{TG_BOT_API}{token}/sendPhoto"
        payload = {"chat_id": chat_id, "photo": photo_url}
        if caption:
            payload["caption"] = caption
        r = self._request_bot_api("POST", url, json=payload)
        r.raise_for_status()
        data = r.json()
        result = data.get("result")
        if isinstance(result, dict) and "message_id" in result:
            return str(result["message_id"])
        return None

    def _send_uploaded_photo(self, token: str, chat_id: str, photo: DownloadedMedia, caption: str) -> str | None:
        response = self._request_bot_api(
            "POST", f"{TG_BOT_API}{token}/sendPhoto", allow_direct_fallback=False,
            data={"chat_id": chat_id, "caption": caption},
            files={"photo": (photo.filename, photo.data, photo.content_type)},
        )
        response.raise_for_status()
        body = response.json()
        result = body.get("result") if isinstance(body, dict) and body.get("ok") is True else None
        message_id = result.get("message_id") if isinstance(result, dict) else None
        return str(message_id) if type(message_id) is int and message_id > 0 else None

    def _send_document(
        self, token: str, chat_id: str, document_url: str, caption: str = ""
    ) -> str | None:
        url = f"{TG_BOT_API}{token}/sendDocument"
        payload = {"chat_id": chat_id, "document": document_url}
        if caption:
            payload["caption"] = caption
        r = self._request_bot_api("POST", url, json=payload)
        r.raise_for_status()
        data = r.json()
        result = data.get("result")
        if isinstance(result, dict) and "message_id" in result:
            return str(result["message_id"])
        return None

    def edit_message(
        self,
        message_id: str,
        text: str = "",
        media_url: str | None = None,
        media_urls: list[str] | None = None,
        credentials: TelegramCredentials | None = None,
        target_channel: str | None = None,
    ) -> None:
        """Редактирует текст сообщения (editMessageText). Медиа не поддерживается — только текст."""
        if not target_channel:
            raise ConfigurationError(
                "target_channel (chat_id) required for Telegram editMessageText"
            )
        creds = credentials or self._credentials_from_env()
        token = creds.bot_token or ""
        if not token.strip():
            raise ConfigurationError(
                "Missing TELEGRAM_BOT_TOKEN for Telegram edit."
            )
        chat_id = _chat_id_from_channel(target_channel)
        url = f"{TG_BOT_API}{token}/editMessageText"
        payload = {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "text": text or ".",
        }
        r = self._request_bot_api("POST", url, json=payload)
        r.raise_for_status()
        # Telegram returns edited Message or True on success

    def _credentials_from_env(self) -> TelegramCredentials:
        return TelegramCredentials(
            api_id=self.settings.telegram_api_id or "",
            api_hash=self.settings.telegram_api_hash or "",
            session_string=self.settings.telegram_session_string,
            bot_token=self.settings.telegram_bot_token,
        )
