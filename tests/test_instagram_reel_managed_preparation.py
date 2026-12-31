"""Verify the Meta adapter's materialization contract at the Core boundary."""

import hashlib
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
import httpx
import pytest

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL, init_db
from postbridge.domain.models import PostPayload
from postbridge.domain.errors import ExternalApiError
from postbridge.infrastructure.media_storage import instagram_reel_object_key, managed_media_url
from postbridge.integrations.instagram import reel_format, reel_preparation
from postbridge.models.domain import ChannelOrm, ContentItemOrm, MediaAssetOrm, TenantOrm
from postbridge.services.publication_delivery_state import text_delivery_state
from postbridge.services.publication_planning import create_content_with_plan_and_targets
from postbridge.workers.tasks import process_publication_target_task
from tests.test_instagram_reel_format import _make_high_bitrate_aac, _make_mp4


def test_reel_preparation_gives_core_a_verified_materializer(monkeypatch, tmp_path):
    tenant_id, source_id, derived_id, target_id, attempt_id = [str(uuid4()) for _ in range(5)]
    source_key = f"tenants/{tenant_id}/media/{source_id}.mp4"
    derivative_key = instagram_reel_object_key(tenant_id, derived_id)
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", "local")
    monkeypatch.setenv("MEDIA_STORAGE_PATH", str(tmp_path))
    monkeypatch.setenv("MEDIA_BASE_URL", "https://media.example.test/core/media")
    source = tmp_path / source_key
    source.parent.mkdir(parents=True)
    _make_mp4(source)
    source_bytes = source.read_bytes()
    source_url = managed_media_url(source_id, source_key)
    derivative_url = managed_media_url(derived_id, derivative_key)
    derivative = tmp_path / derivative_key
    reservations = []
    session = object()

    def reserve(received_session, *, materialize, **data):
        assert received_session is session
        assert data["tenant_id"] == tenant_id and data["source_asset_id"] == source_id
        assert data["target_id"] == target_id and data["attempt_id"] == attempt_id
        materialize(derivative_key)
        assert derivative.stat().st_size == data["byte_size"]
        assert hashlib.sha256(derivative.read_bytes()).hexdigest() == data["digest"]
        reservations.append(data["digest"])
        return SimpleNamespace(asset_id=derived_id, object_key=derivative_key, byte_size=data["byte_size"])

    def media_with_asset_id(object_key, content_type, byte_size, *, asset_id):
        return SimpleNamespace(object_key=object_key, content_type=content_type, byte_size=byte_size, asset_id=asset_id)

    monkeypatch.setitem(sys.modules, "postbridge.services.publication_media_lifecycle",
                        SimpleNamespace(reserve_and_store_publication_media=reserve))
    monkeypatch.setattr(reel_preparation, "ManagedPostMedia", media_with_asset_id)
    upload = reel_preparation.upload_media_file
    uploads = []

    def upload_once(key: str, origin: Path, mime: str):
        assert not uploads
        uploads.append(key)
        upload(key, origin, mime)

    monkeypatch.setattr(reel_preparation, "upload_media_file", upload_once)

    def prepare():
        post = PostPayload("fixture", "caption", media_url=source_url, article_media={
            source_url: media_with_asset_id(source_key, "video/mp4", len(source_bytes), asset_id=source_id),
        })
        result = reel_preparation.prepare_managed_article_reel(
            session, tenant_id, post, target_id=target_id, attempt_id=attempt_id,
        )
        return result, post

    for _ in range(2):
        result, post = prepare()
        assert result == derived_id
        assert post.media_url == derivative_url
        assert post.article_media[derivative_url].asset_id == derived_id
        assert post.text == "caption"
    assert len(set(reservations)) == 1 and len(reservations) == 2
    assert uploads == [derivative_key]
    assert source.read_bytes() == source_bytes

    with derivative.open("r+b") as output:
        output.write(b"BAD")
    with pytest.raises(ExternalApiError) as failure:
        prepare()
    assert failure.value.details["publication_outcome"] == "not_sent"
    assert derivative.read_bytes().startswith(b"BAD")
    assert uploads == [derivative_key]


@pytest.mark.parametrize("scenario", ["normalized", "malformed", "timeout", "shifted"])
def test_managed_reel_worker_materializes_only_verified_aac(monkeypatch, tmp_path, scenario):
    for name, value in {
        "POSTBRIDGE_APP_MODE": "saas", "POSTBRIDGE_DISABLED_PLATFORMS": "",
        "MEDIA_STORAGE_TYPE": "s3", "MEDIA_BASE_URL": "https://fixture.invalid/core/media",
        "S3_BUCKET": "fixture-bucket", "S3_ACCESS_KEY": "fixture", "S3_SECRET_KEY": "fixture",
        "INSTAGRAM_ACCESS_TOKEN": "fixture-token",
    }.items():
        monkeypatch.setenv(name, value)
    init_db()
    source_file = tmp_path / "source.mp4"
    if scenario == "malformed":
        source_file.write_bytes(b"not an MP4")
    else:
        _make_high_bitrate_aac(source_file, channels=2, audio_offset="0.160" if scenario == "shifted" else "0")
    if scenario == "timeout":
        run = reel_format.subprocess.run

        def timeout_reencode(command, **kwargs):
            if command[0] == "ffmpeg":
                assert 0 < kwargs["timeout"] <= 60
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return run(command, **kwargs)

        monkeypatch.setattr(reel_format.subprocess, "run", timeout_reencode)

    tenant, channel, asset_id = (str(uuid4()) for _ in range(3))
    source_key = f"synthetic/{asset_id}.mp4"
    source_url = managed_media_url(asset_id, source_key)
    before = source_file.read_bytes()
    objects, uploads = {source_key: source_file}, []

    class Storage:
        def get_object(self, *, Bucket, Key, **kwargs):
            if Key not in objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            path = objects[Key]
            return {"Body": path.open("rb"), "ContentLength": path.stat().st_size, "ContentType": "video/mp4"}

        def upload_file(self, file, bucket, key, *, ExtraArgs):
            assert scenario == "normalized" and key not in objects
            derivative = tmp_path / f"stored-{len(uploads)}.mp4"
            derivative.write_bytes(Path(file).read_bytes())
            objects[key] = derivative
            uploads.append(key)

    monkeypatch.setattr("postbridge.infrastructure.media_storage._s3_client", lambda _: Storage())
    with SESSION_LOCAL() as db:
        db.add(TenantOrm(id=tenant))
        db.flush()
        db.add(ChannelOrm(id=channel, tenant_id=tenant, platform="instagram", kind="destination",
                          title="Fixture", status="connected", external_id=channel))
        db.add(MediaAssetOrm(id=asset_id, tenant_id=tenant, object_key=source_key,
                             byte_size=len(before), content_type="video/mp4"))
        db.flush()
        plans = [
            create_content_with_plan_and_targets(
                db, tenant_id=tenant, channel_ids=[channel], source_type="postbridge",
                media_url=source_url, body_markdown="Reviewed caption",
            ) for _ in range(2 if scenario == "normalized" else 1)
        ]
        db.commit()

    calls = []
    real_client = httpx.Client
    with TestClient(app) as proxy:
        def graph(request):
            assert scenario == "normalized"
            endpoint = request.url.path.rsplit("/", 1)[-1]
            calls.append(endpoint)
            if endpoint == "media":
                payload = parse_qs(request.content.decode())
                outgoing, = payload["video_url"]
                assert outgoing != source_url and payload["caption"] == ["Reviewed caption"]
                response = proxy.get(urlsplit(outgoing).path.removeprefix("/core"))
                assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
                assert response.content == objects[uploads[0]].read_bytes()
                return httpx.Response(200, json={"id": "456"})
            if endpoint == "456":
                return httpx.Response(200, json={"status_code": "FINISHED"})
            assert endpoint == "media_publish"
            return httpx.Response(200, json={"id": "789"})

        monkeypatch.setattr("postbridge.integrations.instagram.publisher.httpx.Client",
                            lambda **kw: real_client(transport=httpx.MockTransport(graph), **kw))
        for plan in plans:
            target, = plan.publication_target_ids
            if scenario == "normalized":
                assert process_publication_target_task.run(target) == 1
                assert process_publication_target_task.run(target) == 0
            else:
                with pytest.raises(ExternalApiError) as error:
                    process_publication_target_task.run(target)
                assert error.value.code == "EXTERNAL_API_INSTAGRAM_MEDIA_REEL_FORMAT_UNSUPPORTED"
                with SESSION_LOCAL() as db:
                    assert text_delivery_state(db, target)["outcome"] == "not_sent"
            with SESSION_LOCAL() as db:
                assert db.get(ContentItemOrm, plan.content_item_id).media_url == source_url
    assert source_file.read_bytes() == before
    assert calls == (["media", "456", "media_publish"] * 2 if scenario == "normalized" else [])
    assert len(uploads) == (1 if scenario == "normalized" else 0)
