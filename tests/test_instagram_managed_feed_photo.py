"""Exercise the worker, public media proxy and Instagram request boundary together."""

from io import BytesIO
import subprocess
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select

from postbridge.api.main import app
from postbridge.db import PublicationStatusEventOutboxOrm, SESSION_LOCAL, init_db
from postbridge.domain.errors import ExternalApiError
from postbridge.models.domain import ChannelOrm, ContentItemOrm, MediaAssetOrm, PublicationTargetOrm, TenantOrm
from postbridge.services.live_sync_publish_service import ingest_live_sync_publication
from postbridge.services.media_assets import store_media_asset
from postbridge.services.publication_delivery_state import text_delivery_state
from postbridge.services.video_media import inspect_media
from postbridge.workers.tasks import process_publication_target_task


@pytest.fixture
def photo_delivery(monkeypatch):
    base = "https://postbridge.example.test/core/media"
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("POSTBRIDGE_DISABLED_PLATFORMS", "")
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", "s3")
    monkeypatch.setenv("MEDIA_BASE_URL", base)
    monkeypatch.setenv("S3_BUCKET", "fixture-bucket")
    monkeypatch.setenv("S3_ACCESS_KEY", "fixture-access")
    monkeypatch.setenv("S3_SECRET_KEY", "fixture-secret")
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", "fixture-token")
    objects = {}

    class FixtureStorage:
        def put_object(self, *, Bucket, Key, Body, ContentType):
            assert Bucket == "fixture-bucket"
            objects[Key] = (Body, ContentType)

        def generate_presigned_url(self, *args, **kwargs):
            return "https://private.example.test/attachment"

        def get_object(self, *, Bucket, Key):
            assert Bucket == "fixture-bucket"
            data, mime = objects[Key]
            return {"Body": BytesIO(data), "ContentLength": len(data), "ContentType": mime}

    monkeypatch.setattr("postbridge.infrastructure.media_storage._s3_client", lambda _: FixtureStorage())

    def forbidden_retry(*args, **kwargs):
        pytest.fail("A definite Instagram 400 must not be retried automatically")

    monkeypatch.setattr("postbridge.workers.tasks._schedule_process_target_retry_apply", forbidden_retry)
    init_db()

    def make_delivery(size):
        data = subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={size}",
             "-frames:v", "1", "-threads", "1", "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"],
            timeout=15,
        )
        tenant_id, source_id, channel_id = (str(uuid4()) for _ in range(3))
        with SESSION_LOCAL() as db:
            db.add(TenantOrm(id=tenant_id))
            db.flush()
            db.add(ChannelOrm(id=channel_id, tenant_id=tenant_id, platform="instagram",
                              kind="destination", title="Fixture", external_id=channel_id, status="connected"))
            stored = store_media_asset(db, tenant_id=tenant_id, data=data, content_type="image/jpeg")
            source_asset = db.get(MediaAssetOrm, stored["media_asset_id"])
            url = stored["url"]
            db.add(ContentItemOrm(id=source_id, tenant_id=tenant_id, source_type="postbridge",
                                  status="published", body_markdown="Synthetic article", media_url=url))
            db.commit()
            delivery = ingest_live_sync_publication(
                db, tenant_id=tenant_id, target_core_channel_id=channel_id, source_channel=f"pb/{tenant_id}",
                target_channel=channel_id, target_platform="instagram", correlation_id="instagram-photo-test",
                post={"source_post_id": source_id, "text": "Synthetic article", "media_url": url},
            )
            return delivery.target_id, tenant_id, source_id, source_asset.object_key, url, data

    return make_delivery, objects


@pytest.mark.parametrize(
    ("source_size", "expected_size"),
    [("1774x887", (1440, 754)), ("1080x1350", (1080, 1350)), ("640x1000", (800, 1000))],
)
def test_instagram_managed_photo_is_public_and_preserves_source(monkeypatch, tmp_path, photo_delivery,
                                                               source_size, expected_size):
    make_delivery, objects = photo_delivery
    target_id, tenant_id, source_id, original_key, original_url, original_bytes = make_delivery(source_size)
    expected_derivative = source_size != f"{expected_size[0]}x{expected_size[1]}"
    with TestClient(app, base_url="https://postbridge.example.test") as media_client:
        calls = []

        def meta(request):
            calls.append((request.method, request.url.path))
            if request.url.path.endswith("/media"):
                form = parse_qs(request.content.decode())
                image_url, = form["image_url"]
                assert "video_url" not in form
                assert image_url.startswith("https://postbridge.example.test/core/media/")
                assert (image_url != original_url) is expected_derivative
                path = urlsplit(image_url).path.removeprefix("/core")
                response = media_client.get(path)
                assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
                if not expected_derivative:
                    assert response.content == original_bytes
                image = tmp_path / "feed.jpg"
                image.write_bytes(response.content)
                probed = inspect_media(image)
                width, height = probed["width"], probed["height"]
                assert (width, height) == expected_size
                assert 4 * height <= 5 * width and 100 * width <= 191 * height
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(image),
                                "-frames:v", "1", "-f", "null", "-"], check=True, timeout=15)
                return httpx.Response(200, json={"id": "container"})
            if request.url.path.endswith("/container"):
                return httpx.Response(200, json={"status_code": "FINISHED"})
            assert request.url.path.endswith("/media_publish")
            return httpx.Response(200, json={"id": "published"})

        client = httpx.Client
        monkeypatch.setattr("postbridge.integrations.instagram.publisher.httpx.Client",
                            lambda **kw: client(transport=httpx.MockTransport(meta), **kw))
        assert process_publication_target_task.run(target_id) == 1
        assert process_publication_target_task.run(target_id) == 0

    assert [method for method, _ in calls] == ["POST", "GET", "POST"]
    assert objects[original_key] == (original_bytes, "image/jpeg")
    assert len(objects) == 1 + expected_derivative
    with SESSION_LOCAL() as db:
        assert db.get(ContentItemOrm, source_id).media_url == original_url
        assert db.get(PublicationTargetOrm, target_id).external_post_id == "published"
        assert len(db.scalars(select(MediaAssetOrm).where(MediaAssetOrm.tenant_id == tenant_id)).all()) == len(objects)


@pytest.mark.parametrize(
    ("provider_error", "headers", "expected_trace"),
    [
        pytest.param(
            {"code": 9004, "error_subcode": 2207052, "fbtrace_id": "FixtureBody_Trace-01"},
            {"X-FB-Trace-ID": "FixtureHeaderTrace02"}, "FixtureBody_Trace-01", id="body",
        ),
        pytest.param(
            {"code": 9004, "error_subcode": 2207052},
            {"X-FB-Trace-ID": "FixtureHeaderTrace02"}, "FixtureHeaderTrace02", id="header",
        ),
        pytest.param(
            {"code": True, "error_subcode": "36003-secret",
             "fbtrace_id": "https://private.example.test/?access_token=fixture-secret"},
            {"X-FB-Trace-ID": "invalid header"}, None, id="unsafe",
        ),
        pytest.param(
            {"code": 9004, "error_subcode": 2207052, "fbtrace_id": "x" * 65}, {}, None, id="oversized",
        ),
        pytest.param({"code": 9004, "error_subcode": 2207052}, {}, None, id="absent"),
    ],
)
def test_instagram_photo_400_retains_only_safe_diagnostics_and_does_not_retry(
    monkeypatch, photo_delivery, provider_error, headers, expected_trace,
):
    make_delivery, _ = photo_delivery
    target_id, tenant_id, *_ = make_delivery("1774x887")
    calls = []

    def meta(request):
        calls.append((request.method, request.url.path.rsplit("/", 1)[-1]))
        assert calls == [("POST", "media")]
        return httpx.Response(400, headers=headers, json={"error": {
            **provider_error, "message": "Must not persist fixture-secret",
        }})

    client = httpx.Client
    monkeypatch.setattr("postbridge.integrations.instagram.publisher.httpx.Client",
                        lambda **kw: client(transport=httpx.MockTransport(meta), **kw))
    with pytest.raises(ExternalApiError) as failure:
        process_publication_target_task.run(target_id)
    expected = {"publication_outcome": "not_sent", "stage": "create_container", "status_code": 400}
    if provider_error["code"] == 9004:
        expected.update(provider_code=9004, provider_subcode=2207052)
    if expected_trace is not None:
        expected["provider_trace_id"] = expected_trace
    assert failure.value.details == expected
    assert not failure.value.retryable
    assert process_publication_target_task.run(target_id) == 0
    assert calls == [("POST", "media")]
    with SESSION_LOCAL() as db:
        target = db.get(PublicationTargetOrm, target_id)
        assert (target.status, target.retry_count, target.external_post_id) == ("failed", 0, None)
        receipt = text_delivery_state(db, target_id)
        assert receipt["outcome"] == "not_sent"
        expected_keys = {"kind", "attempt_id", "outcome", "error_code"}
        if expected_trace is not None:
            expected_keys.add("provider_trace_id")
            assert receipt["provider_trace_id"] == expected_trace
        assert receipt.keys() == expected_keys
        assert "stage=create_container, status_code=400" in target.error_message
        if provider_error["code"] == 9004:
            assert "provider_code=9004, provider_subcode=2207052" in target.error_message
        else:
            assert "provider_code" not in target.error_message and "provider_subcode" not in target.error_message
        assert "secret" not in target.error_message and "provider_trace_id" not in target.error_message
        if expected_trace is not None:
            assert expected_trace not in target.error_message
            event = db.scalar(
                select(PublicationStatusEventOutboxOrm)
                .where(PublicationStatusEventOutboxOrm.publication_target_id == target_id)
                .order_by(PublicationStatusEventOutboxOrm.id.desc())
                .limit(1)
            )
            assert event is not None
            assert "provider_trace_id" not in event.payload_json and expected_trace not in event.payload_json
    if expected_trace is not None:
        with TestClient(app) as service_client:
            response = service_client.get(
                f"/internal/service/publication-targets/{target_id}",
                headers={"Authorization": "Bearer svc-test-secret", "X-Tenant-Id": tenant_id},
            )
        assert response.status_code == 200 and response.json()["delivery_outcome"] == "not_sent"
        assert "provider_trace_id" not in response.json() and expected_trace not in response.text
