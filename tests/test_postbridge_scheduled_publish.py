"""Отложенная публикация Postbridge в Core: сервис и постановка live-sync в очередь."""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from threading import Event
from uuid import uuid4

import httpx
import pytest
import requests
from sqlalchemy import select

from postbridge.db import Base, ENGINE, SESSION_LOCAL, init_db
from postbridge.domain.errors import ExternalApiError, ValidationError
from postbridge.models.domain import AgentRunOrm, BridgeOrm, ChannelOrm, ContentItemOrm, MediaAssetOrm, PublicationTargetOrm, TenantOrm
from postbridge.services import postbridge_scheduled_publish as sched_mod
from postbridge.services.postbridge_scheduled_publish import (
    process_due_scheduled_postbridge_publishes,
    try_publish_scheduled_postbridge_item,
)
from postbridge.services.live_sync_publish_service import ingest_live_sync_publication
from postbridge.services.publication_target_executor import PublicationTargetExecutor
from postbridge.services.postbridge_workspace_content import _load_extra
from postbridge.workers.tasks import process_publication_target_task, process_scheduled_postbridge_publishes_task


@pytest.fixture(autouse=True)
def reset_db() -> None:
    Base.metadata.drop_all(bind=ENGINE)
    init_db()
    yield


def _past_schedule_iso(now: datetime) -> str:
    t = (now - timedelta(hours=2)).replace(microsecond=0, second=0)
    m = t.minute % 5
    if m:
        t = t.replace(minute=t.minute - m)
    return t.astimezone(UTC).isoformat()


def _seed_scheduled_draft(
    *,
    with_source_channel: bool = True,
    with_bridge: bool = True,
    bridge_settings: dict | None = None,
) -> tuple[str, str, str | None, str | None]:
    session = SESSION_LOCAL()
    tenant_id = str(uuid4())
    session.add(TenantOrm(id=tenant_id, name="t"))
    session.flush()
    src_id = str(uuid4())
    tgt_id = str(uuid4())
    post_id = str(uuid4())
    session.add(
        ChannelOrm(
            id=src_id,
            tenant_id=tenant_id,
            platform="postbridge",
            kind="source",
            title="PB",
            external_id="pb/ws-test",
            status="connected",
        )
    )
    session.add(
        ChannelOrm(
            id=tgt_id,
            tenant_id=tenant_id,
            platform="max",
            kind="destination",
            title="MAX",
            external_id="max-ext-1",
            status="connected",
        )
    )
    session.flush()
    if with_bridge:
        session.add(
            BridgeOrm(
                id=str(uuid4()),
                tenant_id=tenant_id,
                saas_user_id="u1",
                source_channel_id=src_id,
                target_channel_id=tgt_id,
                status="active",
                mode="live_sync",
                settings_json=bridge_settings,
            )
        )
    now = datetime.now(UTC)
    extra: dict = {
        "scheduled_publish_at": _past_schedule_iso(now),
        "saas_workspace_id": "ws-saas",
        "content_plain": "plain body",
        "summary": "S",
        "cta": "Go",
        "link_url": "https://x.test",
    }
    if with_source_channel:
        extra["live_sync_source_core_channel_id"] = src_id
    body = json.dumps({"postbridge_extra": extra}, ensure_ascii=True)
    session.add(
        ContentItemOrm(
            id=post_id,
            tenant_id=tenant_id,
            source_type="postbridge",
            title="T",
            body_markdown="# md",
            body_structured_json=body,
            status="draft",
        )
    )
    session.commit()
    session.close()
    return tenant_id, post_id, src_id if with_source_channel else None, tgt_id


def test_try_publish_makes_published_and_builds_jobs() -> None:
    _tenant_id, post_id, _src, _tgt = _seed_scheduled_draft()
    session = SESSION_LOCAL()
    try:
        now = datetime.now(UTC)
        ok, jobs = try_publish_scheduled_postbridge_item(
            session, content_id=post_id, now_utc=now
        )
        assert ok is True
        assert len(jobs) == 1
        assert jobs[0].source_channel == "pb/ws-test"
        assert jobs[0].target_channel == "max-ext-1"
        assert jobs[0].workspace_id == "ws-saas"
        assert jobs[0].post["text"]
        assert jobs[0].post["source_post_id"] == post_id
        session.commit()
    finally:
        session.close()

    session = SESSION_LOCAL()
    try:
        row = session.get(ContentItemOrm, post_id)
        assert row is not None
        assert row.status == "published"
        ex = _load_extra(row.body_structured_json)
        assert "scheduled_publish_at" not in ex
        assert ex.get("published_at")
    finally:
        session.close()


def test_process_due_publishes_and_enqueues(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_scheduled_draft()
    queued: list[dict] = []
    monkeypatch.setattr(
        sched_mod,
        "queue_live_sync_publish",
        lambda **kw: queued.append(dict(kw)),
    )
    session = SESSION_LOCAL()
    try:
        n = process_due_scheduled_postbridge_publishes(session, batch_size=10)
        assert n == 1
    finally:
        session.close()
    assert len(queued) == 1


def test_process_due_commits_bridge_adaptation_agent_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, _post_id, _src, tgt_id = _seed_scheduled_draft(
        bridge_settings={"adaptation_mode": "ai_auto"},
    )
    monkeypatch.setattr(
        "postbridge.services.bridge_adaptation._default_generator",
        lambda **_kw: ("Adapted MAX text", {"total_tokens": 9}),
    )
    monkeypatch.setattr(sched_mod, "queue_live_sync_publish", lambda **_kw: None)

    session = SESSION_LOCAL()
    try:
        assert process_due_scheduled_postbridge_publishes(session, batch_size=10) == 1
    finally:
        session.close()

    session = SESSION_LOCAL()
    try:
        rows = list(
            session.scalars(
                select(AgentRunOrm).where(
                    AgentRunOrm.tenant_id == tenant_id,
                    AgentRunOrm.channel_id == tgt_id,
                    AgentRunOrm.graph_name == "bridge_adapt",
                )
            ).all()
        )
        assert len(rows) == 1
        assert rows[0].status == "completed"
        assert rows[0].token_usage_json == '{"total_tokens": 9}'
    finally:
        session.close()


def test_process_due_uses_ai_settings_from_json_string_and_preserves_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, _post_id, _src, tgt_id = _seed_scheduled_draft(
        bridge_settings=json.dumps({"adaptation_mode": "ai_auto"}, ensure_ascii=True),
    )
    monkeypatch.setattr(
        "postbridge.services.bridge_adaptation._default_generator",
        lambda **_kw: ("Adapted MAX text", {"total_tokens": 9}),
    )
    queued: list[dict] = []
    monkeypatch.setattr(
        sched_mod,
        "queue_live_sync_publish",
        lambda **kw: queued.append(dict(kw)),
    )

    session = SESSION_LOCAL()
    try:
        assert process_due_scheduled_postbridge_publishes(session, batch_size=10) == 1
    finally:
        session.close()

    assert len(queued) == 1
    assert queued[0]["post"]["text"] == "Adapted MAX text\n\nhttps://x.test"
    assert queued[0]["post"]["link_url"] == "https://x.test"

    session = SESSION_LOCAL()
    try:
        rows = list(
            session.scalars(
                select(AgentRunOrm).where(
                    AgentRunOrm.tenant_id == tenant_id,
                    AgentRunOrm.channel_id == tgt_id,
                    AgentRunOrm.graph_name == "bridge_adapt",
                )
            ).all()
        )
        assert len(rows) == 1
        assert rows[0].status == "completed"
    finally:
        session.close()


def test_scheduled_ai_text_survives_live_sync_ingest_and_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, _post_id, _src, tgt_id = _seed_scheduled_draft(
        bridge_settings={"adaptation": {"mode": "ai_auto"}},
    )
    monkeypatch.setattr(
        "postbridge.services.bridge_adaptation._default_generator",
        lambda **_kw: ("Adapted MAX text", {"total_tokens": 9}),
    )
    queued: list[dict] = []
    monkeypatch.setattr(
        sched_mod,
        "queue_live_sync_publish",
        lambda **kw: queued.append(dict(kw)),
    )

    session = SESSION_LOCAL()
    try:
        assert process_due_scheduled_postbridge_publishes(session, batch_size=10) == 1
    finally:
        session.close()

    assert len(queued) == 1
    job = queued[0]

    session = SESSION_LOCAL()
    try:
        ing = ingest_live_sync_publication(
            session,
            tenant_id=tenant_id,
            target_core_channel_id=tgt_id,
            source_channel=job["source_channel"],
            target_channel=job["target_channel"],
            target_platform=job["target_platform"],
            post=job["post"],
            correlation_id="test-scheduled",
        )
    finally:
        session.close()

    class _CapturingPublisher:
        def __init__(self) -> None:
            self.posts = []

        def publish_post(self, target_channel, post, credentials=None):
            self.posts.append(post)
            return "msg-1"

    fake = _CapturingPublisher()
    session = SESSION_LOCAL()
    try:
        assert ing.target_id is not None
        assert PublicationTargetExecutor(session=session, publisher=fake).run(ing.target_id) == 1
    finally:
        session.close()

    assert len(fake.posts) == 1
    assert fake.posts[0].text == "Adapted MAX text\n\nhttps://x.test"


@pytest.fixture(scope="module")
def telegram_article_files(tmp_path_factory):
    from tests.test_telegram_managed_photo_integrity import _fixture_image

    album_cover = subprocess.check_output(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "smptebars=size=320x240",
         "-frames:v", "1", "-threads", "1", "-vcodec", "mjpeg", "-f", "image2pipe", "pipe:1"],
        timeout=15,
    )
    path = tmp_path_factory.mktemp("telegram-mp4") / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
         "-t", "1", "-an", "-threads", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", str(path)],
        check=True, timeout=15,
    )
    return {"cover": (_fixture_image("mjpeg"), "image/jpeg"), "other": (album_cover, "image/jpeg"),
            "clip": (path.read_bytes(), "video/mp4"), "webp": (_fixture_image("libwebp"), "image/webp")}


@pytest.mark.parametrize(("kind", "ai_failure", "outcome"), [
    ("photo", False, "sent"),
    ("photo", True, "sent"),
    ("photo", True, "timeout"),
    ("webp", False, "sent"),
    ("webp", False, "timeout"),
    ("video", False, "sent"),
    ("video", True, "timeout"),
    ("video", False, "wrong_type"),
    ("video", False, "http_400"),
    ("video", False, "invalid_bytes"),
    ("video", False, "oversize"),
    ("album", True, "sent"),
    ("album", False, "concurrent"),
    ("album", False, "timeout"),
    ("album", False, "proxy_error"),
    ("album", False, "partial_ack"),
    ("album", False, "duplicate_ids"),
    ("album", False, "wrong_group"),
    ("album", False, "wrong_type"),
    ("album", False, "foreign_object"),
    ("album", False, "corrupt_second"),
    ("album", False, "non_managed_url"),
    ("mixed", False, "unsupported"),
    ("too_many", False, "unsupported"),
])
def test_scheduled_native_telegram_uses_managed_media_and_never_resends(
    monkeypatch, telegram_article_files, kind, ai_failure, outcome,
):
    from postbridge.services.publication_delivery_state import prepare_manual_dispatch, text_delivery_state

    tenant, content_id, source_id, target_id = _seed_scheduled_draft(
        bridge_settings={"adaptation": {"mode": "ai_auto"}},
    )
    youtube_id = str(uuid4())
    base = "https://postbridge.example.test/core/media"
    objects = {}
    urls = []
    attachments = {
        "photo": ("cover",), "webp": ("webp",), "video": ("clip",), "album": ("cover", "other"),
        "mixed": ("cover", "clip"), "too_many": ("cover", "other", "cover"),
    }[kind]
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", "s3")
    monkeypatch.setenv("MEDIA_BASE_URL", base)
    monkeypatch.setenv("S3_BUCKET", "fixture-bucket")
    monkeypatch.setenv("S3_ACCESS_KEY", "fixture-access")
    monkeypatch.setenv("S3_SECRET_KEY", "fixture-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_PROXY_URL", "socks5://proxy.example.test:1080")
    monkeypatch.setenv("TELEGRAM_PROXY_FALLBACK_DIRECT", "true")
    with SESSION_LOCAL() as db:
        target = db.get(ChannelOrm, target_id)
        target.platform, target.external_id = "telegram", "@native_fixture"
        foreign_tenant = str(uuid4())
        if outcome == "foreign_object":
            db.add(TenantOrm(id=foreign_tenant, name="Other workspace"))
            db.flush()
        for index, name in enumerate(attachments):
            asset_id = str(uuid4())
            data, mime = telegram_article_files[name]
            if outcome == "invalid_bytes":
                data = b"bogus MP4" + data[9:]
            if outcome == "corrupt_second" and index == 1:
                data = data[:-2]
            key = f"fixture/{asset_id}"
            objects[key] = data
            urls.append(f"{base}/{asset_id}")
            db.add(MediaAssetOrm(id=asset_id, tenant_id=foreign_tenant if index == 1 and outcome == "foreign_object" else tenant,
                                 object_key=key, content_type=mime, byte_size=50_000_001 if outcome == "oversize" else len(data)))
        if outcome == "non_managed_url":
            urls[1] = "https://other.example.test/cover.jpg"
        row = db.get(ContentItemOrm, content_id)
        extra = _load_extra(row.body_structured_json)
        extra["content_plain"] = ("fallback 🚀 " * 460).strip()
        row.body_structured_json = json.dumps({"postbridge_extra": extra})
        # The primary URL is also the first entry in the attachment array.
        row.media_url, row.media_urls = urls[0], urls
        db.add(ChannelOrm(id=youtube_id, tenant_id=tenant, platform="youtube", kind="destination",
                          external_id="UCfixtures", title="Video only", status="connected"))
        db.flush()
        db.add(BridgeOrm(id=str(uuid4()), tenant_id=tenant, saas_user_id="u1", source_channel_id=source_id,
                         target_channel_id=youtube_id, status="active", mode="live_sync"))
        db.commit()

    def generate(**_):
        if ai_failure:
            raise RuntimeError("Injected AI failure")
        return "Generated 🚀 " * 145, {"total_tokens": 9}

    queued, requests, object_reads, proxies = [], [], [], []
    monkeypatch.setattr("postbridge.services.bridge_adaptation._default_generator", generate)
    monkeypatch.setattr(sched_mod, "queue_live_sync_publish", lambda **job: queued.append(job))
    pre_dispatch_error = outcome in {"invalid_bytes", "oversize", "foreign_object", "corrupt_second", "non_managed_url", "unsupported"}
    sent = outcome in {"sent", "concurrent"}
    bot_entered, finish_ack = Event(), Event()

    def read(key, *, max_bytes):
        object_reads.append(key)
        assert max_bytes == len(objects[key])
        return objects[key]

    def bot(request):
        requests.append(request)
        assert not pre_dispatch_error
        method = {"photo": "sendPhoto", "webp": "sendPhoto", "video": "sendVideo", "album": "sendMediaGroup"}[kind]
        assert request.method == "POST" and request.url.host == "api.telegram.org"
        assert request.url.path.endswith("/" + method)
        multipart = request.headers["Content-Type"]
        assert multipart.startswith("multipart/form-data;")
        parts = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {multipart}\r\nMIME-Version: 1.0\r\n\r\n".encode() + request.content
        )
        fields = {part.get_param("name", header="content-disposition"): part for part in parts.iter_parts()}
        assert fields["chat_id"].get_payload(decode=True) == b"@native_fixture"
        if kind == "album":
            media = json.loads(fields["media"].get_payload(decode=True))
            assert [(item["type"], item["media"]) for item in media] == [
                ("photo", "attach://photo0"), ("photo", "attach://photo1"),
            ]
            assert "caption" not in media[1]
            caption = media[0]["caption"]
            file_fields = ["photo0", "photo1"]
            receipt = [{"message_id": message_id, "media_group_id": "group-42", "photo": [{"file_id": file_id}]}
                       for message_id, file_id in ((5321, "photo-a"), (5322, "photo-b"))]
            if outcome == "partial_ack":
                receipt.pop()
            elif outcome == "duplicate_ids":
                receipt[1]["message_id"] = receipt[0]["message_id"]
            elif outcome == "wrong_group":
                receipt[1]["media_group_id"] = "group-43"
            elif outcome == "wrong_type":
                receipt[1]["document"] = receipt[1].pop("photo")
        else:
            caption = fields["caption"].get_payload(decode=True).decode()
            file_fields = ["photo" if kind == "webp" else kind]
            receipt = {"message_id": 5321}
            if kind == "video":
                assert fields["supports_streaming"].get_payload(decode=True) == b"true"
                receipt["document" if outcome == "wrong_type" else "video"] = {"file_id": "video-a"}
        assert len(caption.encode("utf-16-le")) // 2 <= 1024
        assert caption.endswith("https://x.test") and caption.count("https://x.test") == 1
        assert ("fallback" if ai_failure else "Generated") in caption
        for field, asset in zip(file_fields, attachments, strict=True):
            data, mime = telegram_article_files[asset]
            if mime == "image/webp":
                assert fields[field].get_content_type() == "image/png"
                assert fields[field].get_filename() == "postbridge-media.png"
                assert fields[field].get_payload(decode=True).startswith(b"\x89PNG\r\n\x1a\n")
            else:
                assert fields[field].get_content_type() == mime
                assert fields[field].get_filename() == "postbridge-media." + ("mp4" if mime == "video/mp4" else "jpg")
                assert fields[field].get_payload(decode=True) == data
        assert all(url.encode() not in request.content for url in urls)
        if outcome == "timeout":
            raise httpx.ReadTimeout("Stub lost final response", request=request)
        if outcome == "proxy_error":
            raise httpx.ProxyError("Stub could not confirm proxy outcome", request=request)
        if outcome == "http_400":
            return httpx.Response(400, json={"ok": False, "description": "Fixture rejected upload"})
        if outcome == "concurrent":
            bot_entered.set()
            assert finish_ack.wait(timeout=10)
        return httpx.Response(200, json={"ok": True, "result": receipt})

    httpx_client = httpx.Client

    def bot_client(*, proxy, **kwargs):
        proxies.append(proxy)
        return httpx_client(transport=httpx.MockTransport(bot), **kwargs)

    monkeypatch.setattr("postbridge.integrations.media_download.read_media_object", read)
    monkeypatch.setattr(httpx, "Client", bot_client)
    with SESSION_LOCAL() as db:
        assert process_due_scheduled_postbridge_publishes(db) == 1
        assert process_due_scheduled_postbridge_publishes(db) == 0
    assert [job["target_platform"] for job in queued] == ["telegram"]
    job = queued[0]
    with SESSION_LOCAL() as db:
        def ingest():
            return ingest_live_sync_publication(db, tenant_id=tenant, target_core_channel_id=target_id,
                source_channel=job["source_channel"], target_channel=job["target_channel"], target_platform="telegram",
                post=job["post"], correlation_id="native-media-test")
        result = ingest()
        assert not result.skipped and result.target_id
        assert ingest().skipped

    if outcome == "concurrent":
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(process_publication_target_task.run, result.target_id)
            try:
                assert bot_entered.wait(timeout=10)
                assert process_publication_target_task.run(result.target_id) == 0
            finally:
                finish_ack.set()
            assert first.result(timeout=10) == 1
    elif not sent:
        with pytest.raises(ExternalApiError) as failed:
            process_publication_target_task.run(result.target_id)
        if pre_dispatch_error:
            assert failed.value.details["publication_outcome"] == "not_sent"
    else:
        assert process_publication_target_task.run(result.target_id) == 1
    assert process_publication_target_task.run(result.target_id) == 0
    with SESSION_LOCAL() as db:
        target = db.get(PublicationTargetOrm, result.target_id)
        delivery = text_delivery_state(db, target.id)
        if sent:
            assert (target.status, target.external_post_id, delivery["outcome"]) == ("published", "5321", "sent")
            if kind == "album":
                assert delivery["telegram_album"] == {"media_group_id": "group-42", "message_ids": [5321, 5322]}
        elif pre_dispatch_error:
            assert (target.status, target.external_post_id, delivery["outcome"]) == ("failed", None, "not_sent")
        else:
            assert (target.status, target.external_post_id, delivery["outcome"]) == ("unknown", None, "unknown")
            assert "telegram_album" not in delivery
            with pytest.raises(ValidationError) as manual:
                prepare_manual_dispatch(db, target)
            assert manual.value.code == "VALIDATION_PUBLICATION_RECONCILIATION_REQUIRED"
    if pre_dispatch_error:
        assert requests == [] and proxies == []
        if outcome in {"foreign_object", "non_managed_url", "oversize", "unsupported"}:
            assert object_reads == []
    else:
        assert len(requests) == 1 and proxies == ["socks5://proxy.example.test:1080"]
        assert object_reads == list(objects)


@pytest.mark.parametrize("lose_ack", [False, True])
def test_scheduled_max_image_upload_has_one_final_send(monkeypatch, lose_ack):
    from tests.test_telegram_managed_photo_integrity import _fixture_image

    tenant, content_id, _, channel_id = _seed_scheduled_draft()
    photo = _fixture_image("mjpeg")
    asset_id = str(uuid4())
    base = "https://postbridge.example.test/core/media"
    url = f"{base}/{asset_id}"
    for key, value in {
        "MEDIA_STORAGE_TYPE": "s3", "MEDIA_BASE_URL": base, "S3_BUCKET": "fixture",
        "S3_ACCESS_KEY": "fixture", "S3_SECRET_KEY": "fixture",
        "MAX_API_BASE_URL": "https://max.example.test", "MAX_API_TOKEN": "fixture",
    }.items():
        monkeypatch.setenv(key, value)
    with SESSION_LOCAL() as db:
        db.get(ChannelOrm, channel_id).external_id = "-1234"
        row = db.get(ContentItemOrm, content_id)
        row.media_url, row.media_urls = url, [url]
        db.add(MediaAssetOrm(id=asset_id, tenant_id=tenant, object_key="owned-jpeg",
                            content_type="image/jpeg", byte_size=len(photo)))
        db.commit()
    queued, requests_sent = [], []
    monkeypatch.setattr(sched_mod, "queue_live_sync_publish", lambda **job: queued.append(job))

    def read(key, *, max_bytes):
        assert (key, max_bytes) == ("owned-jpeg", len(photo))
        return photo

    def post(endpoint, **kwargs):
        requests_sent.append(endpoint)
        assert kwargs["allow_redirects"] is False
        if endpoint.endswith("/uploads"):
            assert kwargs["params"] == {"type": "image"}
            body = {"url": "https://iu.oneme.ru/uploadImage?r=fixture"}
        elif "/uploadImage?" in endpoint:
            assert kwargs["files"]["data"] == ("postbridge-media.jpg", photo, "image/jpeg")
            body = {"photos": {"photo-id": {"token": "image-token"}}}
        else:
            assert endpoint.endswith("/messages") and kwargs["params"] == {"chat_id": -1234}
            assert kwargs["json"]["attachments"] == [{"type": "image", "payload": {"token": "image-token"}}]
            assert "https://x.test" in kwargs["json"]["text"]
            if lose_ack:
                raise requests.ReadTimeout("Stub lost final response")
            body = {"message": {"recipient": {"chat_id": -1234},
                                "body": {"mid": "mx-123", "attachments": [{"type": "image"}]}}}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr("postbridge.integrations.media_download.read_media_object", read)
    monkeypatch.setattr("postbridge.integrations.max.publisher.requests.post", post)
    with SESSION_LOCAL() as db:
        assert process_due_scheduled_postbridge_publishes(db) == 1
        assert process_due_scheduled_postbridge_publishes(db) == 0
    job = queued[0]
    with SESSION_LOCAL() as db:
        def ingest():
            return ingest_live_sync_publication(db, tenant_id=tenant, target_core_channel_id=channel_id,
                source_channel=job["source_channel"], target_channel=job["target_channel"], target_platform="max",
                post=job["post"], correlation_id="native-max-test")
        delivery = ingest()
        assert delivery.target_id and not delivery.skipped
        assert ingest().skipped

    if lose_ack:
        with pytest.raises(ExternalApiError):
            process_publication_target_task.run(delivery.target_id)
    else:
        assert process_publication_target_task.run(delivery.target_id) == 1
    assert process_publication_target_task.run(delivery.target_id) == 0
    with SESSION_LOCAL() as db:
        target = db.get(PublicationTargetOrm, delivery.target_id)
        assert (target.status, target.external_post_id) == (("unknown", None) if lose_ack else ("published", "mx-123"))
    assert requests_sent == [
        "https://max.example.test/uploads", "https://iu.oneme.ru/uploadImage?r=fixture", "https://max.example.test/messages",
    ]


def test_process_due_idempotent_second_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_scheduled_draft()
    queued: list[dict] = []
    monkeypatch.setattr(
        sched_mod,
        "queue_live_sync_publish",
        lambda **kw: queued.append(dict(kw)),
    )
    session = SESSION_LOCAL()
    try:
        assert process_due_scheduled_postbridge_publishes(session, batch_size=10) == 1
        assert process_due_scheduled_postbridge_publishes(session, batch_size=10) == 0
    finally:
        session.close()
    assert len(queued) == 1


def test_publish_without_source_skips_fanout(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_scheduled_draft(with_source_channel=False)
    queued: list[dict] = []
    monkeypatch.setattr(
        sched_mod,
        "queue_live_sync_publish",
        lambda **kw: queued.append(dict(kw)),
    )
    session = SESSION_LOCAL()
    try:
        n = process_due_scheduled_postbridge_publishes(session, batch_size=10)
        assert n == 1
    finally:
        session.close()
    assert queued == []


def test_celery_task_invokes_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_scheduled_draft()
    queued: list[dict] = []
    monkeypatch.setattr(
        sched_mod,
        "queue_live_sync_publish",
        lambda **kw: queued.append(dict(kw)),
    )
    assert process_scheduled_postbridge_publishes_task() == 1
    assert len(queued) == 1


def test_process_due_rolls_back_when_live_sync_queue_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _tenant_id, post_id, _src, _tgt = _seed_scheduled_draft()

    def fail_queue(**kwargs):
        _ = kwargs
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(sched_mod, "queue_live_sync_publish", fail_queue)
    session = SESSION_LOCAL()
    try:
        assert process_due_scheduled_postbridge_publishes(session, batch_size=10) == 0
    finally:
        session.close()

    session = SESSION_LOCAL()
    try:
        row = session.get(ContentItemOrm, post_id)
        assert row is not None
        assert row.status == "draft"
        ex = _load_extra(row.body_structured_json)
        assert ex.get("scheduled_publish_at")
        assert "published_at" not in ex
    finally:
        session.close()
