"""Exercise the actual X live-sync target worker with a managed JPEG."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
import json
from threading import Event, Lock, get_ident
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event

from postbridge.api.service_internal import ChannelEnsureBody, ensure_channel
from postbridge.db import Base, ENGINE, SESSION_LOCAL, init_db
from postbridge.domain.errors import ExternalApiError, InternalError, ValidationError
from postbridge.infrastructure.crypto.credentials import encrypt_credential_secret
from postbridge.integrations._credential_json import decode_json_object
from postbridge.integrations.x import oauth
from postbridge.models.domain import ChannelCredentialOrm, ChannelOrm, ContentItemOrm, PublicationTargetOrm, TenantOrm
from postbridge.services.live_sync_publish_service import ingest_live_sync_publication, live_sync_executor_task_kwargs
from postbridge.services.media_assets import store_media_asset
from postbridge.services.publication_delivery_state import delivery_view, prepare_manual_dispatch
from postbridge.workers import tasks
from tests.test_article_native_publishers import _fixture_image

CLIENT = httpx.Client
UPLOAD = "/2/media/upload"
TWEETS = "/2/tweets"
TOKEN = "/2/oauth2/token"


@pytest.fixture
def photo_worker(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", "local")
    monkeypatch.setenv("MEDIA_STORAGE_PATH", str(tmp_path))
    monkeypatch.setenv("MEDIA_BASE_URL", "https://managed.example.test/core/media")
    monkeypatch.setenv("X_OAUTH_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("X_OAUTH_CLIENT_SECRET", "fixture-client-secret")
    monkeypatch.delenv("X_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(tasks, "_schedule_process_target_retry_apply",
                        lambda *a, **kw: pytest.fail("Unexpected queued replay"))
    Base.metadata.drop_all(bind=ENGINE)
    init_db()
    tenant, channel, credential = (str(uuid4()) for _ in range(3))
    jpeg = _fixture_image("mjpeg")
    with SESSION_LOCAL() as db:
        db.add(TenantOrm(id=tenant, name="Test photo workspace"))
        db.flush()
        db.add(ChannelOrm(id=channel, tenant_id=tenant, platform="x", kind="destination",
                          title="Photo channel", external_id="fixture_profile", status="connected"))
        db.flush()
        url = store_media_asset(db, tenant_id=tenant, data=jpeg, content_type="image/jpeg")["url"]

    def grant(*, auth_type="x_oauth", expired=False):
        body = {"access_token": "fixture-original", "username": "fixture_profile"}
        if auth_type == "x_oauth":
            expires = datetime.now(UTC) + timedelta(hours=-1 if expired else 1)
            body.update(expires_at=int(expires.timestamp()), refresh_token="fixture-refresh", extra_flag="keep")
        else:
            # A static-token row retains its existing behavior even with legacy expiry metadata.
            body["expires_at"] = 1
        with SESSION_LOCAL() as db:
            db.add(ChannelCredentialOrm(id=credential, tenant_id=tenant, channel_id=channel, auth_type=auth_type,
                encrypted_secret=encrypt_credential_secret(json.dumps(body)), status="active"))
            db.commit()
        return body

    def ingest():
        with SESSION_LOCAL() as db:
            article = str(uuid4())
            db.add(ContentItemOrm(id=article, tenant_id=tenant, source_type="postbridge",
                                  status="published", body_markdown="One photo", media_url=url, media_urls=[url]))
            db.commit()
        arguments = {
            "tenant_id": tenant, "target_core_channel_id": channel, "source_channel": f"pb/{tenant}",
            "target_channel": "fixture_profile", "target_platform": "x",
            "post": {"source_post_id": article, "text": "One photo", "media_url": url},
        }
        with SESSION_LOCAL() as db:
            result = ingest_live_sync_publication(db, correlation_id="x-fixture", **arguments)
        kwargs = live_sync_executor_task_kwargs(source_post_id=article, **arguments)
        return result.target_id, kwargs, arguments

    return grant, ingest, tenant, channel, credential, jpeg


def _transport(monkeypatch, handler):
    def exchange(request):
        assert request.url.host == "api.x.com"
        assert request.method == "POST"
        return handler(request)

    monkeypatch.setattr(httpx, "Client", lambda **kw: CLIENT(transport=httpx.MockTransport(exchange), **kw))


def _assert_multipart(request, jpeg):
    content_type = request.headers["Content-Type"]
    assert content_type.startswith("multipart/form-data; boundary=")
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
    )
    fields = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
    assert fields["media_category"].get_payload(decode=True) == b"tweet_image"
    assert fields["media"].get_content_type() == "image/jpeg"
    assert fields["media"].get_filename() == "postbridge-media.jpg"
    assert fields["media"].get_payload(decode=True) == jpeg


@pytest.mark.parametrize("auth", ["x_oauth", "x_token", "environment"])
def test_fresh_oauth_and_static_tokens_publish_one_photo(photo_worker, monkeypatch, auth):
    grant, ingest, _, _, credential, jpeg = photo_worker
    if auth == "environment":
        monkeypatch.setenv("X_ACCESS_TOKEN", "fixture-original")
    else:
        original = grant(auth_type=auth)
    target, kwargs, arguments = ingest()
    seen = []

    def handle(request):
        seen.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer fixture-original"
        if request.url.path == UPLOAD:
            _assert_multipart(request, jpeg)
            return httpx.Response(200, json={"data": {"id": "9001"}})
        assert request.url.path == TWEETS
        assert json.loads(request.content) == {"text": "One photo", "media": {"media_ids": ["9001"]}}
        return httpx.Response(201, json={"data": {"id": "9201"}})

    _transport(monkeypatch, handle)
    assert tasks.process_publication_target_task.run(target, **kwargs) == 1
    assert tasks.process_publication_target_task.run(target, **kwargs) == 0
    with SESSION_LOCAL() as db:
        row = db.get(PublicationTargetOrm, target)
        assert row.external_post_id == "9201" and delivery_view(db, row)["delivery_outcome"] == "sent"
        assert ingest_live_sync_publication(db, correlation_id="replay", **arguments).skipped
        if auth != "environment":
            assert decode_json_object(db.get(ChannelCredentialOrm, credential)) == original
    assert seen == [UPLOAD, TWEETS]


@pytest.mark.parametrize("outcome", ["upload_400", "missing_media_id", "tweet_timeout", "tweet_503", "tweet_missing_id"])
def test_upload_refusal_and_uncertain_tweet_stay_on_the_right_side_of_dispatch(photo_worker, monkeypatch, outcome):
    grant, ingest, _, _, _, _ = photo_worker
    grant()
    target_id, kwargs, arguments = ingest()
    seen = []

    def handle(request):
        seen.append(request.url.path)
        if request.url.path == UPLOAD:
            if outcome == "upload_400":
                return httpx.Response(400, json={"detail": "Provider rejected media"})
            if outcome == "missing_media_id":
                return httpx.Response(200, json={"data": {"media_key": "temporary"}})
            return httpx.Response(200, json={"data": {"id": "9001"}})
        assert request.url.path == TWEETS and outcome.startswith("tweet")
        if outcome == "tweet_timeout":
            raise httpx.ReadTimeout("Lost tweet acknowledgement", request=request)
        if outcome == "tweet_503":
            return httpx.Response(503)
        return httpx.Response(201, json={"data": {}})

    _transport(monkeypatch, handle)
    with pytest.raises((ExternalApiError, InternalError)):
        tasks.process_publication_target_task.run(target_id, **kwargs)
    with SESSION_LOCAL() as db:
        target = db.get(PublicationTargetOrm, target_id)
        if outcome.startswith("tweet"):
            assert target.status == "unknown" and delivery_view(db, target)["reconciliation_required"]
            assert ingest_live_sync_publication(db, correlation_id="replay", **arguments).skipped
            with pytest.raises(ValidationError) as error:
                prepare_manual_dispatch(db, target)
            assert error.value.code == "VALIDATION_PUBLICATION_RECONCILIATION_REQUIRED"
        else:
            assert target.status == "failed" and delivery_view(db, target)["delivery_outcome"] == "not_sent"
        assert target.external_post_id is None and target.retry_count == 0
    assert tasks.process_publication_target_task.run(target_id, **kwargs) == 0
    assert seen == ([UPLOAD, TWEETS] if outcome.startswith("tweet") else [UPLOAD])


def test_concurrent_expired_targets_share_one_committed_refresh(photo_worker, monkeypatch):
    grant, ingest, _, _, credential, _ = photo_worker
    grant(expired=True)
    first, first_args, _ = ingest()
    second, second_args, _ = ingest()
    refreshing, resume, both_read_expired = Event(), Event(), Event()
    expired_thread_ids = set()
    read_lock = Lock()
    original_read = oauth._read
    calls = []

    def observe_read(row, channel):
        snapshot, credentials = original_read(row, channel)
        if credentials.access_token == "fixture-original":
            with read_lock:
                expired_thread_ids.add(get_ident())
                if len(expired_thread_ids) == 2:
                    both_read_expired.set()
        return snapshot, credentials

    monkeypatch.setattr(oauth, "_read", observe_read)

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == TOKEN:
            assert request.headers["Authorization"].startswith("Basic ")
            assert parse_qs(request.content.decode()) == {
                "grant_type": ["refresh_token"], "refresh_token": ["fixture-refresh"],
            }
            refreshing.set()
            assert resume.wait(8)
            return httpx.Response(200, json={
                "access_token": "fixture-updated", "refresh_token": "fixture-rotated", "expires_in": 7200,
            })
        assert request.headers["Authorization"] == "Bearer fixture-updated"
        with SESSION_LOCAL() as db:
            saved = db.get(ChannelCredentialOrm, credential)
            raw = decode_json_object(saved)
            assert raw["refresh_token"] == "fixture-rotated" and raw["extra_flag"] == "keep"
            assert raw["expires_at"] > datetime.now(UTC).timestamp()
        if request.url.path == UPLOAD:
            return httpx.Response(200, json={"data": {"id": "9001"}})
        assert request.url.path == TWEETS
        return httpx.Response(201, json={"data": {"id": "9201"}})

    _transport(monkeypatch, handle)
    with ThreadPoolExecutor(max_workers=2) as workers:
        a = workers.submit(tasks.process_publication_target_task.run, first, **first_args)
        try:
            assert refreshing.wait(8)
            b = workers.submit(tasks.process_publication_target_task.run, second, **second_args)
            assert both_read_expired.wait(8)
            assert calls == [TOKEN]
        finally:
            resume.set()
        assert a.result(timeout=12) == b.result(timeout=12) == 1
    assert calls.count(TOKEN) == 1
    assert calls.count(UPLOAD) == calls.count(TWEETS) == 2


def test_public_oauth_client_preserves_refresh_token_if_omitted(photo_worker, monkeypatch):
    grant, ingest, _, _, credential, _ = photo_worker
    grant(expired=True)
    target, kwargs, _ = ingest()
    monkeypatch.delenv("X_OAUTH_CLIENT_SECRET")

    def handle(request):
        if request.url.path == TOKEN:
            assert "Authorization" not in request.headers
            assert parse_qs(request.content.decode())["client_id"] == ["fixture-client"]
            return httpx.Response(200, json={"access_token": "fixture-updated", "expires_in": 7200})
        assert request.headers["Authorization"] == "Bearer fixture-updated"
        return httpx.Response(200, json={"data": {"id": "123"}})

    _transport(monkeypatch, handle)
    assert tasks.process_publication_target_task.run(target, **kwargs) == 1
    with SESSION_LOCAL() as db:
        assert decode_json_object(db.get(ChannelCredentialOrm, credential))["refresh_token"] == "fixture-refresh"


def test_expired_oauth_refresh_failure_is_not_sent_without_grant_overwrite(photo_worker, monkeypatch):
    grant, ingest, _, _, credential, _ = photo_worker
    original = grant(expired=True)
    target_id, kwargs, _ = ingest()
    seen = []

    def handle(request):
        seen.append(request.url.path)
        assert request.url.path == TOKEN
        raise httpx.ReadTimeout("Lost refresh acknowledgement", request=request)

    _transport(monkeypatch, handle)
    with pytest.raises(ExternalApiError) as error:
        tasks.process_publication_target_task.run(target_id, **kwargs)
    assert error.value.code == "EXTERNAL_API_X_OAUTH_REFRESH_UNCONFIRMED"
    with SESSION_LOCAL() as db:
        target = db.get(PublicationTargetOrm, target_id)
        assert target.status == "failed" and delivery_view(db, target)["delivery_outcome"] == "not_sent"
        assert decode_json_object(db.get(ChannelCredentialOrm, credential)) == original
    assert seen == [TOKEN]


def test_reconnect_waits_for_refresh_and_keeps_its_new_grant(photo_worker, monkeypatch):
    grant, ingest, tenant, channel, credential, _ = photo_worker
    grant(expired=True)
    target, kwargs, _ = ingest()
    refreshing, reconnect_update, release = Event(), Event(), Event()
    replacement = {
        "access_token": "fixture-reconnected", "refresh_token": "fixture-reconnected-refresh",
        "expires_at": int((datetime.now(UTC) + timedelta(hours=2)).timestamp()), "username": "fixture_profile",
    }

    def handle(request):
        if request.url.path == TOKEN:
            refreshing.set()
            assert release.wait(8)
            return httpx.Response(200, json={
                "access_token": "fixture-updated", "refresh_token": "fixture-rotated", "expires_in": 7200,
            })
        assert request.headers["Authorization"] == "Bearer fixture-updated"
        return httpx.Response(200, json={"data": {"id": "123"}})

    def see_update(conn, cursor, statement, params, context, executemany):
        if statement.startswith("UPDATE channels"):
            reconnect_update.set()

    def reconnect():
        with SESSION_LOCAL() as db:
            return ensure_channel(ChannelEnsureBody(
                channel_id=channel, platform="x", title="Reconnected", external_id="fixture_profile", credential={
                    "auth_type": "x_oauth", "encrypted_secret": json.dumps(replacement), "status": "active",
                },
            ), None, tenant_id=tenant, session=db)

    _transport(monkeypatch, handle)
    event.listen(ENGINE, "before_cursor_execute", see_update)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            original = workers.submit(tasks.process_publication_target_task.run, target, **kwargs)
            try:
                assert refreshing.wait(8)
                reconnected = workers.submit(reconnect)
                assert reconnect_update.wait(8) and not reconnected.done()
            finally:
                release.set()
            assert original.result(timeout=12) == 1
            assert reconnected.result(timeout=12)["channel_id"] == channel
    finally:
        event.remove(ENGINE, "before_cursor_execute", see_update)
    with SESSION_LOCAL() as db:
        assert decode_json_object(db.get(ChannelCredentialOrm, credential)) == replacement
