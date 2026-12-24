"""Native article delivery tests with no real provider or media network calls."""

from email import policy
from email.parser import BytesParser
import json
import subprocess
from urllib.parse import parse_qs

import httpx
import pytest
import requests

from postbridge.api.schemas import (
    BlueskyCredentials, FacebookCredentials, InstagramCredentials, MastodonCredentials, MaxCredentials,
    TelegramCredentials, VKCredentials, XCredentials,
)
from postbridge.domain.errors import ExternalApiError
from postbridge.domain.models import ManagedPostMedia, PostPayload
from postbridge.integrations.bluesky.publisher import BlueskyPublisher
from postbridge.integrations.facebook.publisher import FacebookPublisher
from postbridge.integrations.instagram.publisher import InstagramPublisher
from postbridge.integrations.mastodon.publisher import MastodonPublisher
from postbridge.integrations.max.publisher import MaxPublisher
from postbridge.integrations.media_download import article_media_type
from postbridge.integrations.telegram.photo_validation import is_valid_telegram_photo
from postbridge.integrations.telegram.publisher import TelegramPublisher
from postbridge.integrations.vk.publisher import VKPublisher
from postbridge.integrations.x.publisher import XPublisher
from tests.test_telegram_managed_photo_integrity import _fixture_image

MEDIA_URL = "https://postbridge.example.test/core/media/ee90a563-d6b0-4fe5-9f04-96a619bd98bd"
JPEG = b"\xff\xd8\xffimage"
MP4 = b"\x00\x00\x00\x10ftypmp42\x00\x00\x00\x00"
HTTPX_CLIENT = httpx.Client


@pytest.fixture
def payload(monkeypatch):
    objects = {"cover": JPEG, "video": MP4}
    reads = []

    def read(key, *, max_bytes):
        reads.append((key, max_bytes))
        return objects[key]

    monkeypatch.setattr("postbridge.integrations.media_download.read_media_object", read)

    def make(kind):
        mime = "image/jpeg" if kind == "cover" else "video/mp4"
        return PostPayload("article", "Caption", media_url=MEDIA_URL,
                           article_media={MEDIA_URL: ManagedPostMedia(kind, mime, len(objects[kind]))})

    return make, reads


def mock_httpx(monkeypatch, provider, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(f"postbridge.integrations.{provider}.publisher.httpx.Client",
                        lambda **kw: HTTPX_CLIENT(transport=transport, **kw))
    monkeypatch.setattr("time.sleep", lambda _: None)


def test_instagram_native_video_waits_for_reel_container(monkeypatch, payload):
    make, reads = payload
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/media"):
            form = parse_qs(request.content.decode())
            assert form["media_type"] == ["REELS"]
            assert form["video_url"] == [MEDIA_URL]
            assert "image_url" not in form
            return httpx.Response(200, json={"id": "creation"})
        if request.url.path.endswith("/creation"):
            return httpx.Response(200, json={"status_code": "IN_PROGRESS" if len(calls) == 2 else "FINISHED"})
        assert request.url.path.endswith("/media_publish")
        assert len(calls) == 4
        return httpx.Response(200, json={"id": "published"})

    mock_httpx(monkeypatch, "instagram", handle)
    creds = InstagramCredentials(access_token="test-token", instagram_user_id="123", graph_api_version="v25.0")
    assert InstagramPublisher().publish_post("123", make("video"), creds) == "published"
    assert reads == []
    assert [method for method, _ in calls] == ["POST", "GET", "GET", "POST"]


@pytest.mark.parametrize("status", [200, 400])
def test_facebook_sends_managed_article_jpeg_as_one_multipart_photo(monkeypatch, payload, status):
    make, reads = payload
    calls = []

    def handle(request):
        calls.append(request)
        assert request.method == "POST"
        assert request.url.path == "/v25.0/123/photos"
        content_type = request.headers["Content-Type"]
        assert content_type.startswith("multipart/form-data;")
        wire = f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
        parts = {
            part.get_param("name", header="content-disposition"): part
            for part in BytesParser(policy=policy.default).parsebytes(wire).iter_parts()
        }
        assert set(parts) == {"source", "caption", "published", "access_token"}
        assert parts["source"].get_filename() == "postbridge-media.jpg"
        assert parts["source"].get_content_type() == "image/jpeg"
        assert parts["source"].get_payload(decode=True) == JPEG
        assert parts["published"].get_payload(decode=True) == b"true"
        assert parts["caption"].get_payload(decode=True) == b"Caption"
        if status == 400:
            return httpx.Response(status, json={"error": {"code": 324, "error_subcode": 2069019}})
        return httpx.Response(status, json={"id": "456", "post_id": "123_456"})

    mock_httpx(monkeypatch, "facebook", handle)
    publisher = FacebookPublisher()
    credentials = FacebookCredentials(page_access_token="test-token", graph_api_version="v25.0")
    post = make("cover")
    if status == 400:
        with pytest.raises(ExternalApiError) as error:
            publisher.publish_post("123", post, credentials)
        assert error.value.code == "EXTERNAL_API_FACEBOOK_HTTP_ERROR"
        assert "publication_outcome" not in error.value.details
    else:
        assert publisher.publish_post("123", post, credentials) == "456"
    assert len(calls) == 1
    assert reads == [("cover", len(JPEG))]


@pytest.mark.parametrize(("byte_size", "error_suffix"), [(10_000_001, "TOO_LARGE"), (1, "INVALID")])
def test_facebook_managed_article_jpeg_validation_fails_before_upload(monkeypatch, payload, byte_size, error_suffix):
    make, reads = payload

    def handle(request):
        pytest.fail(f"Unexpected provider request: {request.method} {request.url.path}")

    mock_httpx(monkeypatch, "facebook", handle)
    post = make("cover")
    post.article_media[MEDIA_URL] = ManagedPostMedia("cover", "image/jpeg", byte_size)
    with pytest.raises(ExternalApiError) as error:
        FacebookPublisher().publish_post("123", post, FacebookCredentials(page_access_token="test-token"))
    assert error.value.code == f"EXTERNAL_API_FACEBOOK_MEDIA_{error_suffix}"
    assert error.value.details["publication_outcome"] == "not_sent"
    assert reads == ([] if error_suffix == "TOO_LARGE" else [("cover", 1)])


def test_facebook_article_waits_for_playable_video(monkeypatch, payload):
    make, reads = payload
    calls, accepted = [], []

    def handle(request):
        calls.append(request)
        if request.method == "POST":
            form = parse_qs(request.content.decode())
            assert request.url.path.endswith("/videos") and form["file_url"] == [MEDIA_URL]
            return httpx.Response(200, json={"id": "123"})
        assert accepted == ["123"] and request.url.path.endswith("/123")
        return httpx.Response(200, json={"status": {"video_status": "processing" if len(calls) == 2 else "ready"}})

    mock_httpx(monkeypatch, "facebook", handle)
    post = make("video")
    post.on_provider_acceptance = accepted.append
    assert FacebookPublisher().publish_post("123", post, FacebookCredentials(page_access_token="test-token")) == "123"
    assert [request.method for request in calls] == ["POST", "GET", "GET"]
    assert reads == []


@pytest.mark.parametrize("status", [202, 403])
def test_mastodon_waits_or_reports_missing_media_scope(monkeypatch, payload, status):
    make, reads = payload
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/v2/media":
            assert b'filename="postbridge-media.mp4"' in request.content
            assert b"video/mp4" in request.content
            return httpx.Response(status, json={"id": "12"} if status == 202 else {"error": "scope"})
        if request.url.path == "/api/v1/media/12":
            return httpx.Response(206 if len(calls) == 2 else 200, json={"id": "12"})
        assert request.url.path == "/api/v1/statuses"
        assert b"media_ids%5B%5D=12" in request.content
        return httpx.Response(200, json={"id": "345"})

    mock_httpx(monkeypatch, "mastodon", handle)
    creds = MastodonCredentials(access_token="test-token", instance_url="https://mastodon.example.test")
    publisher = MastodonPublisher()
    if status == 403:
        with pytest.raises(ExternalApiError) as error:
            publisher.publish_post("mastodon", make("video"), creds)
        assert error.value.code == "EXTERNAL_API_MASTODON_MEDIA_PERMISSION_REQUIRED"
        assert error.value.details["publication_outcome"] == "not_sent"
        assert calls == [("POST", "/api/v2/media")]
    else:
        assert publisher.publish_post("mastodon", make("video"), creds) == "345"
        assert calls == [("POST", "/api/v2/media"), ("GET", "/api/v1/media/12"),
                         ("GET", "/api/v1/media/12"), ("POST", "/api/v1/statuses")]
    assert reads == [("video", len(MP4))]


@pytest.mark.parametrize("case", ["slow_ready", "transient", "expired", "provider_rejected", "rate_limit", "status_ack_lost"])
def test_mastodon_video_reuses_one_attachment_during_bounded_processing(monkeypatch, payload, case):
    from types import SimpleNamespace
    from postbridge.services.publication_delivery_state import text_failure_outcome

    make, reads = payload
    calls = []
    poll_times = []
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/v2/media":
            assert b"video/mp4" in request.content
            return httpx.Response(202, json={"id": "m-original"})
        if request.url.path == "/api/v1/media/m-original":
            poll_times.append(now)
            poll = len(poll_times)
            if case == "transient" and poll == 7:
                return httpx.Response(503)
            if case == "transient" and poll == 8:
                raise httpx.ReadTimeout("synthetic readiness timeout", request=request)
            if case == "provider_rejected" and poll == 7:
                return httpx.Response(422)
            if case == "rate_limit" and poll == 7:
                return httpx.Response(429)
            if case != "expired" and poll > 6:
                return httpx.Response(200, json={"id": "m-original", "type": "video"})
            return httpx.Response(206)
        assert request.url.path == "/api/v1/statuses"
        assert b"media_ids%5B%5D=m-original" in request.content
        if case == "status_ack_lost":
            raise httpx.ReadTimeout("synthetic status acknowledgement lost", request=request)
        return httpx.Response(200, json={"id": "one-status"})

    mock_httpx(monkeypatch, "mastodon", handle)
    monkeypatch.setattr("postbridge.integrations.mastodon.publisher.time",
                        SimpleNamespace(sleep=sleep, monotonic=lambda: now))
    creds = MastodonCredentials(access_token="test-token", instance_url="https://mastodon.example.test")
    publisher = MastodonPublisher()
    if case in {"slow_ready", "transient"}:
        assert publisher.publish_post("mastodon", make("video"), creds) == "one-status"
        assert calls.count(("POST", "/api/v1/statuses")) == 1
        assert len(poll_times) == (9 if case == "transient" else 7)
    else:
        with pytest.raises(ExternalApiError) as error:
            publisher.publish_post("mastodon", make("video"), creds)
        if case == "status_ack_lost":
            assert calls.count(("POST", "/api/v1/statuses")) == 1
            assert text_failure_outcome(error.value) == "unknown"
        else:
            assert ("POST", "/api/v1/statuses") not in calls
            assert text_failure_outcome(error.value) == "not_sent"
            assert not error.value.retryable
            expected = "NOT_READY" if case == "expired" else "UPLOAD_ERROR"
            assert error.value.code == f"EXTERNAL_API_MASTODON_MEDIA_{expected}"
    assert calls.count(("POST", "/api/v2/media")) == 1
    assert reads == [("video", len(MP4))]
    if case in {"provider_rejected", "rate_limit"}:
        assert len(poll_times) == 7
    if case == "expired":
        assert len(poll_times) > 6
        assert poll_times[-1] < 60
        assert now == 60


def test_mastodon_async_photo_keeps_existing_six_read_budget(monkeypatch, payload):
    make, reads = payload
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/v2/media":
            return httpx.Response(202, json={"id": "photo"})
        assert request.url.path == "/api/v1/media/photo"
        return httpx.Response(206)

    mock_httpx(monkeypatch, "mastodon", handle)
    creds = MastodonCredentials(access_token="test-token", instance_url="https://mastodon.example.test")
    with pytest.raises(ExternalApiError) as error:
        MastodonPublisher().publish_post("mastodon", make("cover"), creds)
    assert error.value.code == "EXTERNAL_API_MASTODON_MEDIA_NOT_READY"
    assert calls == [("POST", "/api/v2/media")] + [("GET", "/api/v1/media/photo")] * 6
    assert reads == [("cover", len(JPEG))]


@pytest.mark.parametrize("kind", ["cover", "video"])
def test_max_native_attachment_and_bounded_not_ready_retry(monkeypatch, payload, kind):
    make, reads = payload
    calls = []

    class Reply:
        def __init__(self, status, body=None, text=""):
            self.status_code, self.body, self.text = status, body, text

        def json(self):
            return self.body

        def raise_for_status(self):
            assert 200 <= self.status_code < 300

    def send(url, **kw):
        calls.append(url)
        assert kw["allow_redirects"] is False
        if url.endswith("/uploads"):
            if kind == "cover":
                assert kw["params"] == {"type": "image"}
                return Reply(200, {"url": "https://iu.oneme.ru/uploadImage?r=fixture"})
            assert kw["params"] == {"type": "video"}
            return Reply(200, {"url": "https://omub.okcdn.ru/upload.do?sig=fixture", "token": "video-token"})
        if "/uploadImage" in url:
            assert kw["files"] == {"data": ("postbridge-media.jpg", JPEG, "image/jpeg")}
            assert kw["headers"] == {"Authorization": "test-token"}
            return Reply(200, {"photos": {"photo-id": {"token": "image-token"}}})
        if "/upload.do" in url:
            assert kw["files"] == {"data": ("postbridge-media.mp4", MP4, "video/mp4")}
            return Reply(200, text="<retval>1</retval>")
        assert url.endswith("/messages")
        if kind == "cover":
            assert kw["json"]["attachments"] == [{"type": "image", "payload": {"token": "image-token"}}]
            return Reply(200, {"message": {"recipient": {"chat_id": -1234},
                                          "body": {"mid": "mx-123", "attachments": [{"type": "image"}]}}})
        else:
            assert kw["json"]["attachments"] == [{"type": "video", "payload": {"token": "video-token"}}]
            if calls.count(url) == 1:
                return Reply(400, {"code": "attachment.not.ready"})
        return Reply(200, {"message": {"body": {"mid": "mx-123"}}})

    monkeypatch.setattr("postbridge.integrations.max.publisher.requests.post", send)
    monkeypatch.setattr("postbridge.integrations.max.publisher.time.sleep", lambda _: None)
    creds = MaxCredentials(base_url="https://platform-api2.max.ru", token="test-token")
    assert MaxPublisher().publish_post("-1234", make(kind), creds) == "mx-123"
    assert sum(url.endswith("/messages") for url in calls) == (1 if kind == "cover" else 2)
    assert reads == ([("cover", len(JPEG))] if kind == "cover" else [("video", len(MP4))])


@pytest.mark.parametrize("outcome", ["lost_ack", "not_ready", "wrong_chat", "wrong_attachment", "missing_mid"])
def test_max_image_sends_final_message_at_most_once(monkeypatch, payload, outcome):
    make, _ = payload
    calls = []

    def send(url, **kw):
        calls.append(url)
        response = requests.Response()
        response.status_code = 200
        if url.endswith("/uploads"):
            body = {"url": "https://iu.oneme.ru/uploadImage?apiToken=fixture"}
        elif "/uploadImage?" in url:
            body = {"photos": {"fixture-photo": {"token": "image-token"}}}
        elif outcome == "lost_ack":
            raise requests.ReadTimeout("Stub lost final ACK")
        elif outcome == "not_ready":
            response.status_code = 400
            body = {"code": "attachment.not.ready"}
        else:
            body = {"message": {
                "recipient": {"chat_id": -9999 if outcome == "wrong_chat" else -1234},
                "body": {"mid": None if outcome == "missing_mid" else "mid-123",
                         "attachments": [{"type": "file" if outcome == "wrong_attachment" else "image"}]},
            }}
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr("postbridge.integrations.max.publisher.requests.post", send)
    publisher, creds = MaxPublisher(), MaxCredentials(base_url="https://max.test", token="test")
    if outcome in {"lost_ack", "not_ready"}:
        with pytest.raises(ExternalApiError) as error:
            publisher.publish_post("-1234", make("cover"), creds)
        if outcome == "lost_ack":
            assert "publication_outcome" not in error.value.details
        else:
            assert error.value.code == "EXTERNAL_API_MAX_MEDIA_NOT_READY"
            assert error.value.details["publication_outcome"] == "not_sent"
    else:
        assert publisher.publish_post("-1234", make("cover"), creds) is None
    assert calls == ["https://max.test/uploads", "https://iu.oneme.ru/uploadImage?apiToken=fixture", "https://max.test/messages"]


@pytest.mark.parametrize(("upload_url", "upload_status", "body", "count"), [
    ("https://iu.oneme.ru.example.test/uploadImage?r=fixture", 200, {}, 1),
    ("http://iu.oneme.ru/uploadImage?r=fixture", 200, {}, 1),
    ("https://iu.oneme.ru/other?r=fixture", 200, {}, 1),
    ("https://iu.oneme.ru/uploadImage?r=fixture", 302, {"photos": {"id": {"token": "image"}}}, 2),
    ("https://iu.oneme.ru/uploadImage?r=fixture", 200, {"token": "not-an-image-upload-receipt"}, 2),
    ("https://iu.oneme.ru/uploadImage?r=fixture", 200, {"photos": {"id": {}, "other": {"token": "ambiguous"}}}, 2),
])
def test_max_image_rejects_bad_upload_session_or_receipt_without_posting(
    monkeypatch, payload, upload_url, upload_status, body, count,
):
    make, _ = payload
    calls = []

    def send(url, **kw):
        assert kw["allow_redirects"] is False
        calls.append(url)
        response = requests.Response()
        if url.endswith("/uploads"):
            response.status_code = 200
            response._content = json.dumps({"url": upload_url}).encode()
        else:
            assert url == upload_url
            response.status_code = upload_status
            response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr("postbridge.integrations.max.publisher.requests.post", send)
    with pytest.raises(ExternalApiError) as error:
        MaxPublisher().publish_post("-1234", make("cover"), MaxCredentials(base_url="https://max.test", token="test"))
    assert error.value.code == "EXTERNAL_API_MAX_MEDIA_UPLOAD_ERROR"
    assert error.value.details["publication_outcome"] == "not_sent"
    assert len(calls) == count
    assert not any(url.endswith("/messages") for url in calls)


@pytest.mark.parametrize("kind", ["cover", "video"])
def test_bluesky_embeds_only_ready_native_blob(monkeypatch, payload, kind):
    make, reads = payload
    calls = []
    did = "did:plc:fixture"
    blob = {"$type": "blob", "mimeType": "video/mp4" if kind == "video" else "image/jpeg",
            "ref": {"$link": "blob-cid"}, "size": len(MP4 if kind == "video" else JPEG)}

    def handle(request):
        endpoint = request.url.path.split("/")[-1]
        calls.append(endpoint)
        if endpoint == "com.atproto.server.createSession":
            return httpx.Response(200, json={"did": did, "accessJwt": "session", "didDoc": {
                "id": did, "service": [{"id": "#atproto_pds", "type": "AtprotoPersonalDataServer",
                                        "serviceEndpoint": "https://pds.example.test"}],
            }})
        if endpoint == "com.atproto.server.getServiceAuth":
            lxm = request.url.params["lxm"]
            assert request.headers["authorization"] == "Bearer session"
            assert request.url.params["aud"] == (
                "did:web:pds.example.test" if lxm == "com.atproto.repo.uploadBlob" else "did:web:video.bsky.app"
            )
            return httpx.Response(200, json={"token": lxm})
        if endpoint == "app.bsky.video.uploadVideo":
            assert request.url.host == "video.bsky.app"
            assert request.headers["authorization"] == "Bearer com.atproto.repo.uploadBlob"
            assert request.content == MP4 and request.headers["content-type"] == "video/mp4"
            return httpx.Response(200, json={"jobStatus": {"did": did, "jobId": "job", "state": "JOB_STATE_ENCODING"}})
        if endpoint == "app.bsky.video.getJobStatus":
            assert request.url.params["jobId"] == "job"
            assert request.headers["authorization"] == "Bearer app.bsky.video.getJobStatus"
            return httpx.Response(200, json={"jobStatus": {
                "did": did, "jobId": "job", "state": "JOB_STATE_COMPLETED", "blob": blob,
            }})
        if endpoint == "com.atproto.repo.uploadBlob":
            assert request.content == JPEG and request.headers["content-type"] == "image/jpeg"
            return httpx.Response(200, json={"blob": blob})
        assert endpoint == "com.atproto.repo.createRecord"
        embed = json.loads(request.content)["record"]["embed"]
        assert embed == ({"$type": "app.bsky.embed.video", "video": blob} if kind == "video"
                         else {"$type": "app.bsky.embed.images", "images": [{"alt": "", "image": blob}]})
        return httpx.Response(200, json={"uri": f"at://{did}/app.bsky.feed.post/123"})

    mock_httpx(monkeypatch, "bluesky", handle)
    creds = BlueskyCredentials(identifier="stub.test", app_password="test-token", service_url="https://pds.example.test")
    assert BlueskyPublisher().publish_post("stub.test", make(kind), creds) == f"at://{did}/app.bsky.feed.post/123"
    assert calls.count("com.atproto.repo.createRecord") == 1
    assert reads == [(kind, len(MP4 if kind == "video" else JPEG))]


def test_no_native_media_url_fetch_or_fallback_for_unmanaged_attachment(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("No network reads or sends for unverified article media")

    monkeypatch.setattr(TelegramPublisher, "_request_bot_api", fail)
    monkeypatch.setattr("postbridge.integrations.media_download.read_media_object", fail)
    post = PostPayload("article", "Caption", media_url="http://169.254.169.254/cover.jpg", article_media={})
    with pytest.raises(ExternalApiError) as error:
        TelegramPublisher().publish_post("@stub", post, TelegramCredentials(bot_token="test"))
    assert error.value.details["publication_outcome"] == "not_sent"


@pytest.mark.parametrize(("codec", "mime", "extension"), [
    ("mjpeg", "image/jpeg", "jpg"), ("png", "image/png", "png"), ("libwebp", "image/webp", "png"),
])
def test_telegram_article_photo_is_a_native_multipart_upload(monkeypatch, codec, mime, extension):
    photo = _fixture_image(codec)
    calls = []

    def handle(request):
        calls.append(request.url.path)
        assert request.method == "POST"
        assert request.url.host == "api.telegram.org" and request.url.path.endswith("/sendPhoto")
        content_type = request.headers["content-type"]
        wire = f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
        parts = {part.get_param("name", header="content-disposition"): part
                 for part in BytesParser(policy=policy.default).parsebytes(wire).iter_parts()}
        assert set(parts) == {"chat_id", "caption", "photo"}
        assert parts["chat_id"].get_payload(decode=True) == b"@stub"
        assert parts["caption"].get_payload(decode=True) == b"Caption\n\nhttps://article.example.test"
        assert parts["photo"].get_filename() == f"postbridge-media.{extension}"
        outgoing = parts["photo"].get_payload(decode=True)
        if mime == "image/webp":
            assert parts["photo"].get_content_type() == "image/png"
            assert outgoing.startswith(b"\x89PNG\r\n\x1a\n")
            assert is_valid_telegram_photo(outgoing, png=True)
        else:
            assert parts["photo"].get_content_type() == mime
            assert outgoing == photo
        assert MEDIA_URL.encode() not in request.content
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 12}})

    mock_httpx(monkeypatch, "telegram", handle)
    def read(key, *, max_bytes):
        assert (key, max_bytes) == ("managed-cover", len(photo))
        return photo
    monkeypatch.setattr("postbridge.integrations.media_download.read_media_object", read)
    post = PostPayload("article", "Caption", media_url=MEDIA_URL, link_url="https://article.example.test",
                       article_media={MEDIA_URL: ManagedPostMedia("managed-cover", mime, len(photo))})
    assert TelegramPublisher().publish_post("@stub", post, TelegramCredentials(bot_token="test")) == "12"
    assert len(calls) == 1
    assert post.article_media[MEDIA_URL].content_type == mime


@pytest.mark.parametrize("kind", ["corrupt", "animated"])
def test_telegram_rejects_non_static_or_invalid_webp_before_sending(monkeypatch, kind):
    if kind == "animated":
        data = subprocess.check_output(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64",
             "-frames:v", "2", "-threads", "1", "-c:v", "libwebp_anim", "-f", "webp", "pipe:1"],
            timeout=15,
        )
        assert data[12:16] == b"VP8X" and data[20] & 0x02
    else:
        # Keep a valid RIFF envelope so the decoder, not just the signature check, rejects it.
        original = _fixture_image("libwebp")
        tail = original[8:len(original) // 2]
        data = b"RIFF" + len(tail).to_bytes(4, "little") + tail

    monkeypatch.setattr("postbridge.integrations.media_download.read_media_object",
                        lambda key, *, max_bytes: data)
    monkeypatch.setattr(TelegramPublisher, "_request_bot_api",
                        lambda *args, **kwargs: pytest.fail("Invalid WebP must not reach Telegram"))
    post = PostPayload("article", "Caption", media_url=MEDIA_URL,
                       article_media={MEDIA_URL: ManagedPostMedia("cover", "image/webp", len(data))})
    with pytest.raises(ExternalApiError) as error:
        TelegramPublisher().publish_post("@stub", post, TelegramCredentials(bot_token="test"))
    assert error.value.code == "EXTERNAL_API_TELEGRAM_MEDIA_INVALID"
    assert error.value.details["publication_outcome"] == "not_sent"


def test_other_article_publishers_keep_default_webp_rejection():
    post = PostPayload("article", "Caption", media_url=MEDIA_URL,
                       article_media={MEDIA_URL: ManagedPostMedia("cover", "image/webp", 32)})
    with pytest.raises(ExternalApiError) as error:
        article_media_type(post, MEDIA_URL, source="vk")
    assert error.value.code == "EXTERNAL_API_VK_MEDIA_UNSUPPORTED"


@pytest.mark.parametrize("damage", ["oversize", "truncated"])
def test_telegram_rejects_bad_managed_photo_before_sending(monkeypatch, damage):
    thumbnail = _fixture_image("mjpeg")[:-2]
    size = 10_000_001 if damage == "oversize" else len(thumbnail)
    reads = []
    def read(key, *, max_bytes):
        reads.append(max_bytes)
        return thumbnail
    monkeypatch.setattr("postbridge.integrations.media_download.read_media_object", read)
    monkeypatch.setattr(TelegramPublisher, "_request_bot_api",
                        lambda *args, **kwargs: pytest.fail("A bad managed photo must not reach Telegram"))
    post = PostPayload("article", "Caption", media_url=MEDIA_URL,
                       article_media={MEDIA_URL: ManagedPostMedia("cover", "image/jpeg", size)})
    with pytest.raises(ExternalApiError) as error:
        TelegramPublisher().publish_post("@stub", post, TelegramCredentials(bot_token="test"))
    suffix = "TOO_LARGE" if damage == "oversize" else "INVALID"
    assert error.value.code == f"EXTERNAL_API_TELEGRAM_MEDIA_{suffix}"
    assert error.value.details["publication_outcome"] == "not_sent"
    assert reads == ([] if damage == "oversize" else [len(thumbnail)])


def test_vk_without_user_upload_token_and_x_media_scope_do_not_send_text(monkeypatch, payload):
    make, _ = payload

    def handle(request):
        assert request.url.path == "/2/media/upload"
        return httpx.Response(401, json={"title": "Unauthorized"})

    mock_httpx(monkeypatch, "x", handle)
    with pytest.raises(ExternalApiError) as x_error:
        XPublisher().publish_post("stub", make("cover"), XCredentials(access_token="test-token"))
    with pytest.raises(ExternalApiError) as vk_error:
        VKPublisher().publish_post("1234", make("cover"), VKCredentials(access_token="group-token"))
    assert x_error.value.code == "EXTERNAL_API_X_MEDIA_PERMISSION_REQUIRED"
    assert vk_error.value.code == "EXTERNAL_API_VK_MEDIA_PERMISSION_REQUIRED"
    assert all(error.value.details["publication_outcome"] == "not_sent" for error in (x_error, vk_error))
