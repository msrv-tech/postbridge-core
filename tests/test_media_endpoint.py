"""Tests for GET /media/{path:path} endpoint (on-premise media serving)."""

from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from postbridge.api.main import app  # noqa: E402
from postbridge.db import Base, ENGINE, SESSION_LOCAL, init_db  # noqa: E402
from postbridge.models.domain import MediaAssetOrm, TenantOrm
from postbridge.observability.metrics import reset_for_tests  # noqa: E402


@pytest.fixture(autouse=True)
def reset_db():
    reset_for_tests()
    Base.metadata.drop_all(bind=ENGINE)
    init_db()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_serve_media_returns_file(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """GET /media/test.txt returns file content when file exists."""
    (tmp_path / "test.txt").write_text("hello media")
    monkeypatch.setattr("postbridge.api.main._media_storage_dir", lambda: tmp_path)

    response = client.get("/media/test.txt")
    assert response.status_code == 200
    assert response.content == b"hello media"


def test_serve_video_as_download(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "video.mp4").write_bytes(b"video bytes")
    monkeypatch.setattr("postbridge.api.main._media_storage_dir", lambda: tmp_path)
    response = client.get("/media/video.mp4?download=1")
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="postbridge-video.mp4"'


def test_internal_media_metadata_and_public_download_use_same_asset(client, monkeypatch):
    tenant, foreign_tenant, jpeg, mp4, foreign_id, missing = (str(uuid4()) for _ in range(6))
    data = {"cover": b"\xff\xd8\xffimage", "video": b"\x00\x00\x00\x10ftypmp42\x00\x00\x00\x00"}
    with SESSION_LOCAL() as db:
        db.add_all([TenantOrm(id=tenant, name="Owner"), TenantOrm(id=foreign_tenant, name="Other")])
        db.flush()
        db.add_all([
            MediaAssetOrm(id=jpeg, tenant_id=tenant, object_key="cover", content_type="image/jpeg", byte_size=len(data["cover"])),
            MediaAssetOrm(id=mp4, tenant_id=tenant, object_key="video", content_type="video/mp4", byte_size=len(data["video"])),
            MediaAssetOrm(id=foreign_id, tenant_id=foreign_tenant, object_key="cover", content_type="image/jpeg", byte_size=3),
        ])
        db.commit()
    monkeypatch.setattr("postbridge.api.main.get_settings", lambda: type("Settings", (), {"media_storage_type": "s3"})())
    reads = []
    def read(key):
        reads.append(key)
        return data[key]
    monkeypatch.setattr("postbridge.api.main.read_media_object", read)
    route = "/internal/service/media/metadata"
    ids = {"asset_ids": [jpeg, foreign_id, missing, mp4, jpeg]}
    unauthenticated = client.post(route, json=ids, headers={"X-Tenant-Id": tenant})
    assert unauthenticated.status_code in {401, 403}
    headers = {"Authorization": "Bearer svc-test-secret", "X-Tenant-Id": tenant}
    response = client.post(route, json=ids, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"items": [
        {"id": jpeg, "content_type": "image/jpeg", "byte_size": len(data["cover"])},
        {"id": mp4, "content_type": "video/mp4", "byte_size": len(data["video"])},
    ]}
    assert client.post(route, json={"asset_ids": [str(uuid4()) for _ in range(126)]}, headers=headers).status_code == 422
    assert client.post(route, json={"asset_ids": ["https://example.test/cover.jpg"]}, headers=headers).status_code == 422
    assert reads == []
    for asset_id, key, mime, filename in ((jpeg, "cover", "image/jpeg", "postbridge-image.jpg"),
                                         (mp4, "video", "video/mp4", "postbridge-video.mp4")):
        response = client.get(f"/media/{asset_id}?download=1")
        assert response.status_code == 200
        assert response.headers["content-type"] == mime
        assert response.headers["content-disposition"] == f'attachment; filename="{filename}"'
        assert response.content == data[key]


def test_media_path_cannot_escape_into_a_sibling_with_same_prefix(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "media"
    sibling = tmp_path / "media-private"
    root.mkdir()
    sibling.mkdir()
    (sibling / "secret.txt").write_text("private")
    monkeypatch.setattr("postbridge.api.main._media_storage_dir", lambda: root)
    response = client.get("/media/..%2Fmedia-private%2Fsecret.txt")
    assert response.status_code == 403


def test_serve_media_not_found(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """GET /media/nonexistent returns 404."""
    monkeypatch.setattr("postbridge.api.main._media_storage_dir", lambda: tmp_path)

    response = client.get("/media/nonexistent")
    assert response.status_code == 404
    payload = response.json()
    assert payload["code"] == "HTTP_ERROR"
    assert payload["message_key"] == "error.http.not_found"
    assert payload["message"] == "Not found."


def test_serve_media_path_traversal_forbidden(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """GET /media/..%2F..%2Fetc%2Fpasswd returns 403 (path traversal blocked)."""
    monkeypatch.setattr("postbridge.api.main._media_storage_dir", lambda: tmp_path)
    # Use encoded .. to avoid URL normalization; path becomes "../etc/passwd"
    response = client.get("/media/..%2F..%2Fetc%2Fpasswd")
    assert response.status_code == 403
    payload = response.json()
    assert payload["code"] == "HTTP_ERROR"
    assert payload["message_key"] == "error.http.invalid_path"
    assert payload["message"] == "Invalid path."
