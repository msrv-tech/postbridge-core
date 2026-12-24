"""Verify the Meta adapter's materialization contract at the Core boundary."""

import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from postbridge.domain.models import PostPayload
from postbridge.domain.errors import ExternalApiError
from postbridge.infrastructure.media_storage import instagram_reel_object_key, managed_media_url
from postbridge.integrations.instagram import reel_preparation
from tests.test_instagram_reel_format import _make_mp4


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
