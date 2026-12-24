"""Exercise the sized derivative proxy against the lifecycle interface."""

from io import BytesIO
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL, init_db
from postbridge.infrastructure.media_storage import MEDIA_READ_CHUNK_BYTES, instagram_reel_object_key
from postbridge.models.domain import MediaAssetOrm, TenantOrm


@pytest.mark.parametrize("storage", ["local", "s3"])
def test_managed_reel_proxy_requires_active_ready_lease(monkeypatch, tmp_path, storage):
    init_db()
    tenant_id, asset_id = str(uuid4()), str(uuid4())
    key = instagram_reel_object_key(tenant_id, asset_id)
    data = b"x" * (MEDIA_READ_CHUNK_BYTES + 2)
    with SESSION_LOCAL() as db:
        db.add(TenantOrm(id=tenant_id))
        db.flush()
        db.add(MediaAssetOrm(id=asset_id, tenant_id=tenant_id, object_key=key,
                             content_type="video/mp4", byte_size=len(data)))
        db.commit()

    allowed = False
    checked = []

    def can_serve(session, *, tenant_id, asset_id):
        checked.append((tenant_id, asset_id))
        return allowed

    monkeypatch.setitem(sys.modules, "postbridge.services.publication_media_lifecycle",
                        SimpleNamespace(can_serve_publication_media=can_serve))
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", storage)
    if storage == "s3":
        reads = []

        class BoundedBody(BytesIO):
            def read(self, size):
                assert 0 < size <= MEDIA_READ_CHUNK_BYTES
                return super().read(size)

        class FixtureStorage:
            def get_object(self, *, Bucket, Key):
                assert Bucket == "fixture-bucket" and Key == key
                body = BoundedBody(data)
                reads.append(body)
                return {"Body": body, "ContentLength": len(data)}

        monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
        monkeypatch.setenv("S3_BUCKET", "fixture-bucket")
        monkeypatch.setenv("S3_ACCESS_KEY", "fixture-access")
        monkeypatch.setenv("S3_SECRET_KEY", "fixture-secret")
        monkeypatch.setattr("postbridge.infrastructure.media_storage._s3_client", lambda _: FixtureStorage())
        route = f"/media/{asset_id}"
    else:
        monkeypatch.setenv("MEDIA_STORAGE_PATH", str(tmp_path))
        local_file = Path(tmp_path) / key
        local_file.parent.mkdir(parents=True)
        local_file.write_bytes(data)
        route = f"/media/{key}"

    with TestClient(app) as client:
        assert client.get(route).status_code == 404
        if storage == "s3":
            assert not reads
        allowed = True
        response = client.get(route, params={"download": "true"})
        assert response.status_code == 200 and response.content == data
        assert response.headers["content-length"] == str(len(data))
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-disposition"] == 'attachment; filename="postbridge-video.mp4"'
        if storage == "s3":
            assert len(reads) == 1 and reads[0].closed
        allowed = False
        assert client.get(route).status_code == 404
    assert checked == [(tenant_id, asset_id)] * 3
