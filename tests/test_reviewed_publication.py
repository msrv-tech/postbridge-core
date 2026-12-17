"""Reviewed publication admission, replay, and durable dispatch on real tables."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from threading import Barrier, Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from postbridge.api.main import app
from postbridge.db import Base, ENGINE, PublishedPostOrm, SESSION_LOCAL, init_db
from postbridge.domain.errors import ExternalApiError
from postbridge.models.domain import (
    AgentRunOrm, BridgeOrm, ChannelOrm, ContentItemOrm, PublicationPlanOrm, PublicationTargetOrm, ReviewedPublicationOrm, TenantOrm,
)
from postbridge.services import publication_target_executor as executor
from postbridge.services import reviewed_publication
from postbridge.workers import tasks

POSTS = "/internal/service/content-items/postbridge"


def headers(tenant_id):
    return {"Authorization": "Bearer svc-test-secret", "X-Tenant-Id": tenant_id}


def digest(payload):
    value = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return sha256(value.encode()).hexdigest()


def new_post(client, tenant_id, **changes):
    response = client.post(POSTS, headers=headers(tenant_id), json={"content_md": "**Остатки**", **changes})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def case(monkeypatch):
    Base.metadata.drop_all(bind=ENGINE)
    init_db()
    tenant, foreign, source = (str(uuid4()) for _ in range(3))
    with SESSION_LOCAL() as db:
        db.add_all([TenantOrm(id=tenant), TenantOrm(id=foreign)])
        db.flush()
        db.add(ChannelOrm(id=source, tenant_id=tenant, platform="postbridge",
                           title="Source", external_id="pb/ws-fixture", kind="source", status="connected"))
        targets = []
        for number in range(3):
            channel_id = str(uuid4())
            external = f"-100000000000{number}"
            bridge_id = uuid4().hex
            db.add(ChannelOrm(id=channel_id, tenant_id=tenant, platform="telegram", title=f"Destination {number}",
                               external_id=external, kind="destination", status="connected"))
            db.flush()
            db.add(BridgeOrm(id=bridge_id, tenant_id=tenant, saas_user_id="owner-fixture", source_channel_id=source,
                             target_channel_id=channel_id, mode="live_sync", status="active"))
            targets.append({"bridge_id": bridge_id, "target_channel_id": channel_id, "platform": "telegram",
                            "external_id": external, "bridge_settings": None})
        db.commit()

    def unexpected_call(*args, **kwargs):
        pytest.fail("No network or dispatch should run during admission")

    def record_queue(target_id, correlation):
        with SESSION_LOCAL() as db:
            target = db.get(PublicationTargetOrm, target_id)
            receipt = db.get(ReviewedPublicationOrm, target.publication_plan_id)
            assert target.id in receipt.receipt["publication_target_ids"]

    monkeypatch.setattr(tasks.process_publication_target_task, "delay", record_queue)
    monkeypatch.setattr("postbridge.services.bridge_adaptation._default_generator", unexpected_call)
    monkeypatch.setattr(executor, "get_publisher", unexpected_call)
    client = TestClient(app)
    item = new_post(client, tenant, title="Проверка", link_url="https://example.invalid/stock")
    draft_get = client.get(f"{POSTS}/{item['id']}", headers=headers(tenant))
    assert draft_get.status_code == 200 and draft_get.json() == item, draft_get.text
    body = {"request_key": f"moysklad:object:{uuid4()}", "workspace_id": "ws-fixture",
            "source_channel_id": source, "expected_post_sha256": digest(draft_get.json()), "targets": targets[:2]}
    url = f"{POSTS}/{item['id']}/reviewed-publication"
    return client, tenant, foreign, targets, item, url, body


def test_two_of_three_admission_readback_and_normal_dispatch(case, monkeypatch):
    client, tenant, foreign, targets, item, url, body = case
    receipt_url = f"{url}/{body['request_key']}"
    assert client.get(receipt_url, headers=headers(tenant)).status_code == 404
    assert client.post(url, headers={"X-Tenant-Id": tenant}, json=body).status_code == 403
    submitted = client.post(url, headers=headers(tenant), json=body)
    assert submitted.status_code == 200, submitted.text
    receipt = submitted.json()
    assert receipt["item"]["status"] == "published"
    assert receipt["item"]["id"] == item["id"]
    assert client.get(receipt_url, headers=headers(tenant)).json() == receipt
    assert client.get(receipt_url, headers=headers(foreign)).status_code == 404
    assert client.get(receipt_url.replace(item["id"], str(uuid4())), headers=headers(tenant)).status_code == 404
    assert client.post(url, headers=headers(tenant), json=body).json() == receipt
    with SESSION_LOCAL() as db:
        plan, = db.scalars(select(PublicationPlanOrm)).all()
        assert plan.content_item_id == item["id"]
        assert [db.get(PublicationTargetOrm, tid).channel_id for tid in receipt["publication_target_ids"]] == [
            target["target_channel_id"] for target in targets[:2]
        ]

    queued = []
    calls = []

    class Publisher:
        def publish_post(self, channel_id, post, *, credentials):
            assert post.source_post_id == item["id"]
            assert "Остатки" in post.text and "https://example.invalid/stock" in post.text
            calls.append(channel_id)
            return str(100 + len(calls))

    def queue(target_id, correlation):
        with SESSION_LOCAL() as db:
            assert db.get(ReviewedPublicationOrm, plan.id).receipt == receipt
        queued.append((target_id, correlation))

    monkeypatch.setattr(tasks.process_publication_target_task, "delay", queue)
    monkeypatch.setattr(executor, "get_publisher", lambda platform: Publisher())
    monkeypatch.setattr(executor, "load_channel_credential_row", lambda *args: None)
    monkeypatch.setattr(executor, "decode_publish_credentials_for_platform", lambda *args: object())
    assert tasks.process_due_agent_tasks_task.run() == 0
    assert {tid for tid, _ in queued} == set(receipt["publication_target_ids"])
    for args in queued:
        assert tasks.process_publication_target_task.run(*args) == 1
        assert tasks.process_publication_target_task.run(*args) == 0
    assert sorted(calls) == sorted(target["external_id"] for target in targets[:2])
    with SESSION_LOCAL() as db:
        actual = {row.target_channel: row.max_message_id for row in db.scalars(select(PublishedPostOrm))}
        assert set(actual) == set(calls) and set(actual.values()) == {"101", "102"}


@pytest.mark.parametrize(("change", "code"), [
    ("stale", 409), ("workspace", 409), ("foreign", 409), ("inactive", 409), ("redirected", 409),
    ("paused_target", 409), ("different_settings", 409), ("paid_settings", 409), ("foreign_media", 422),
    ("empty", 422), ("duplicates", 422), ("platform", 422), ("scheduled", 409),
])
def test_rejection_leaves_draft_and_no_partial_plan(case, change, code):
    client, tenant, foreign, targets, item, url, body = case
    selected = targets[1]
    with SESSION_LOCAL() as db:
        bridge = db.get(BridgeOrm, selected["bridge_id"])
        channel = db.get(ChannelOrm, selected["target_channel_id"])
        if change == "foreign":
            bridge.tenant_id = foreign
        elif change == "inactive":
            bridge.status = "paused"
        elif change == "redirected":
            channel.config_json = '{"target_channel":"-1009999999999"}'
        elif change == "paused_target":
            channel.status = "paused"
        elif change in ("different_settings", "paid_settings"):
            bridge.settings_json = {"adaptation_mode": "ai_auto"}
            if change == "paid_settings":
                selected["bridge_settings"] = bridge.settings_json
        db.commit()
    if change == "workspace":
        body["workspace_id"] = "other-workspace"
    elif change == "empty":
        body["targets"] = []
    elif change == "duplicates":
        body["targets"] = [selected, selected]
    elif change == "platform":
        selected["platform"] = "youtube"
    elif change in ("stale", "foreign_media", "scheduled"):
        edits = {"content_md": "Changed"}
        if change == "foreign_media":
            edits = {"media_urls": ["https://untrusted.invalid/image.png"]}
        if change == "scheduled":
            at = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=2)
            edits = {"scheduled_publish_at": at.isoformat(),
                     "live_sync_source_core_channel_id": body["source_channel_id"]}
        edited = client.patch(f"{POSTS}/{item['id']}", headers=headers(tenant), json=edits)
        assert edited.status_code == 200, edited.text
        if change != "stale":
            body["expected_post_sha256"] = digest(edited.json())
    response = client.post(url, headers=headers(tenant), json=body)
    assert response.status_code == code, response.text
    with SESSION_LOCAL() as db:
        assert db.get(ContentItemOrm, item["id"]).status == "draft"
        assert not db.scalars(select(PublicationPlanOrm)).all()
        assert not db.scalars(select(PublicationTargetOrm)).all()
        assert not db.scalars(select(ReviewedPublicationOrm)).all()


def test_existing_second_delivery_claim_rolls_back_first_target_and_post(case):
    client, tenant, _, targets, item, url, body = case
    with SESSION_LOCAL() as db:
        db.add(PublishedPostOrm(source_channel="pb/ws-fixture", source_post_id=item["id"],
                                target_channel=targets[1]["external_id"], max_message_id="987"))
        db.commit()
    response = client.post(url, headers=headers(tenant), json=body)
    assert response.status_code == 409, response.text
    assert client.get(f"{url}/{body['request_key']}", headers=headers(tenant)).status_code == 404
    with SESSION_LOCAL() as db:
        assert db.get(ContentItemOrm, item["id"]).status == "draft"
        assert not db.scalars(select(PublicationPlanOrm)).all()
        assert not db.scalars(select(PublicationTargetOrm)).all()
        ledger, = db.scalars(select(PublishedPostOrm)).all()
        assert ledger.target_channel == targets[1]["external_id"]


def test_concurrent_replay_and_lost_ack(case):
    client, tenant, _, targets, item, url, body = case
    start = Barrier(2)

    def send():
        start.wait(timeout=10)
        response = client.post(url, headers=headers(tenant), json=body)
        assert response.status_code == 200, response.text
        return response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [pool.submit(send) for _ in range(2)]
        first, second = a.result(timeout=15), b.result(timeout=15)
    assert first == second
    changed = deepcopy(body)
    changed["targets"] = targets[1:]
    assert client.post(url, headers=headers(tenant), json=changed).status_code == 409
    different = new_post(client, tenant)
    assert client.post(url.replace(item["id"], different["id"]), headers=headers(tenant),
                       json={**body, "expected_post_sha256": digest(different)}).status_code == 409
    edited = client.patch(f"{POSTS}/{item['id']}", headers=headers(tenant), json={"content_md": "Updated after admission"})
    assert edited.status_code == 409
    assert client.delete(f"{POSTS}/{item['id']}", headers=headers(tenant)).status_code == 409
    assert client.get(f"{url}/{body['request_key']}", headers=headers(tenant)).json() == first
    with SESSION_LOCAL() as db:
        assert len(db.scalars(select(PublicationTargetOrm)).all()) == 2


def test_changed_binding_after_admission_stops_dispatch(case):
    client, tenant, _, targets, _, url, body = case
    response = client.post(url, headers=headers(tenant), json=body)
    assert response.status_code == 200, response.text
    target_id = response.json()["publication_target_ids"][0]
    with SESSION_LOCAL() as db:
        db.get(BridgeOrm, targets[0]["bridge_id"]).status = "paused"
        db.commit()
    with SESSION_LOCAL() as db, pytest.raises(reviewed_publication.ValidationError) as error:
        executor.PublicationTargetExecutor(db).run(target_id)
    assert error.value.code == "REVIEWED_PUBLICATION_CONFLICT"
    assert error.value.message == "A selected publication binding changed"


def test_unknown_provider_ack_preserves_receipt_without_second_dispatch(case, monkeypatch):
    client, tenant, _, _, _, url, body = case
    response = client.post(url, headers=headers(tenant), json=body)
    assert response.status_code == 200, response.text
    receipt = response.json()
    target = receipt["publication_target_ids"][0]
    calls = []

    class Publisher:
        def publish_post(self, channel_id, post, *, credentials):
            calls.append(channel_id)
            raise ExternalApiError(code="EXTERNAL_API_TELEGRAM_UNKNOWN_RESULT", message="Lost ACK",
                                   source="telegram", retryable=True)

    monkeypatch.setattr(executor, "get_publisher", lambda platform: Publisher())
    monkeypatch.setattr(executor, "load_channel_credential_row", lambda *args: None)
    monkeypatch.setattr(executor, "decode_publish_credentials_for_platform", lambda *args: object())
    with pytest.raises(ExternalApiError):
        tasks.process_publication_target_task.run(target, "synthetic-unknown")
    assert client.post(url, headers=headers(tenant), json=body).json() == receipt
    assert tasks.process_publication_target_task.run(target, "synthetic-replay") == 0
    assert len(calls) == 1


def _vk_adaptation(case, mode):
    client, tenant, foreign, targets, item, url, body = case
    selected = targets[1]
    settings = {"adaptation": {"mode": mode, "instructions": "Preserve the verified stock number."}}
    with SESSION_LOCAL() as db:
        channel = db.get(ChannelOrm, selected["target_channel_id"])
        channel.platform, channel.external_id = "vk", "vk/50601"
        db.get(BridgeOrm, selected["bridge_id"]).settings_json = settings
        db.commit()
    selected.update(platform="vk", external_id="vk/50601", bridge_settings=settings)
    key = "adapt:" + sha256(f"{body['request_key']}\0{selected['bridge_id']}".encode()).hexdigest()
    prepare_body = {**body, "bridge_id": selected["bridge_id"], "delivery_link_url": "https://example.invalid/prepared"}
    return client, tenant, foreign, item, url, body, selected, f"{url}/adaptations/{key}", key, prepare_body


def test_prepared_vk_with_telegram_persists_exact_mixed_targets_and_usage(case, monkeypatch):
    client, tenant, foreign, _, url, body, selected, adapt_url, key, prepared = _vk_adaptation(case, "ai_auto")
    calls = []
    started, release = Event(), Event()

    def generate(**options):
        with SESSION_LOCAL() as db:
            run, = db.scalars(select(AgentRunOrm)).all()
            assert run.status == "running"
            # A different transaction can lock the source binding during provider work.
            db.scalar(select(BridgeOrm).where(
                BridgeOrm.id == selected["bridge_id"],
            ).with_for_update(nowait=True))
        assert options["platform"] == "vk" and options["instructions"] == "Preserve the verified stock number."
        calls.append(options)
        started.set()
        assert release.wait(timeout=10)
        return "Точный остаток 2", {"total_tokens": 19}

    monkeypatch.setattr("postbridge.services.bridge_adaptation._default_generator", generate)
    assert client.get(adapt_url, headers=headers(tenant)).status_code == 404
    assert client.post(url, headers=headers(tenant), json=body).status_code == 409
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.post, adapt_url, headers=headers(tenant), json=prepared)
        try:
            assert started.wait(timeout=10)
            replay = client.post(adapt_url, headers=headers(tenant), json=prepared)
            assert replay.status_code == 200 and replay.json()["state"] == "pending", replay.text
        finally:
            release.set()
        response = future.result(timeout=10)
    assert response.status_code == 200, response.text
    render = response.json()
    assert render["gitsell_units"] == 19 and render["state"] == "ready" and render["adaptation_status"] == "ready"
    assert render["text"] == "Точный остаток 2\n\nhttps://example.invalid/prepared"
    assert client.get(adapt_url, headers=headers(foreign)).status_code == 404
    assert client.get(adapt_url, headers=headers(tenant)).json() == render
    assert client.post(adapt_url, headers=headers(tenant), json=prepared).json() == render
    assert client.post(adapt_url, headers=headers(tenant), json={**prepared, "delivery_text": "changed"}).status_code == 409
    selected["adaptation_key"] = key
    delivered = client.post(url, headers=headers(tenant), json=body)
    assert delivered.status_code == 200, delivered.text
    assert client.post(url, headers=headers(tenant), json=body).json() == delivered.json()
    with SESSION_LOCAL() as db:
        stored = [db.get(PublicationTargetOrm, ident) for ident in delivered.json()["publication_target_ids"]]
        assert [row.platform for row in stored] == ["telegram", "vk"]
        run, = db.scalars(select(AgentRunOrm)).all()
        assert run.id == render["run_id"] and json.loads(run.token_usage_json) == {"total_tokens": 19}
    assert len(calls) == 1

    dispatch = []

    class Publisher:
        def publish_post(self, channel_id, post, *, credentials):
            dispatch.append((channel_id, post.text, post.link_url))
            return str(len(dispatch))

    monkeypatch.setattr(executor, "get_publisher", lambda platform: Publisher())
    monkeypatch.setattr(executor, "load_channel_credential_row", lambda *args: None)
    monkeypatch.setattr(executor, "decode_publish_credentials_for_platform", lambda *args: object())
    for target_id in delivered.json()["publication_target_ids"]:
        assert tasks.process_publication_target_task.run(target_id) == 1
        assert tasks.process_publication_target_task.run(target_id) == 0
    assert dispatch[1] == ("vk/50601", render["text"], render["link_url"])


@pytest.mark.parametrize(("mode", "generated", "status"), [
    ("ai_review", "Please review this exact text", "needs_review"),
    ("ai_auto", "", "ready"),
])
def test_adaptation_review_and_snapshot_mismatch_keep_draft(case, monkeypatch, mode, generated, status):
    client, tenant, _, item, url, body, selected, adapt_url, key, prepared = _vk_adaptation(case, mode)
    monkeypatch.setattr("postbridge.services.bridge_adaptation._default_generator",
                        lambda **opts: (generated, {"total_tokens": 11}))
    result = client.post(adapt_url, headers=headers(tenant), json=prepared)
    assert result.status_code == 200, result.text
    assert result.json()["adaptation_status"] == status
    assert result.json()["fallback_used"] == (mode == "ai_auto")
    selected["adaptation_key"] = key
    assert client.post(url, headers=headers(tenant), json=body).status_code == 409
    selected["adaptation_preview_sha256"] = "a" * 64
    assert client.post(url, headers=headers(tenant), json=body).status_code == 409
    selected["adaptation_preview_sha256"] = result.json()["preview_sha256"]
    with SESSION_LOCAL() as db:
        db.get(BridgeOrm, selected["bridge_id"]).settings_json = {"adaptation_mode": "rule_only"}
        db.commit()
    assert client.post(url, headers=headers(tenant), json=body).status_code == 409
    with SESSION_LOCAL() as db:
        assert db.get(ContentItemOrm, item["id"]).status == "draft"
        assert not db.scalars(select(PublicationTargetOrm)).all()
        db.get(BridgeOrm, selected["bridge_id"]).settings_json = selected["bridge_settings"]
        db.commit()
    response = client.post(url, headers=headers(tenant), json=body)
    assert response.status_code == 200, response.text


def test_unknown_adaptation_never_repeats_or_publishes(case, monkeypatch):
    client, tenant, _, _, url, body, selected, adapt_url, key, prepared = _vk_adaptation(case, "ai_auto")
    calls = []

    def generate(**options):
        calls.append(options)
        raise TimeoutError("Synthetic lost answer after provider accepted the request")

    monkeypatch.setattr("postbridge.services.bridge_adaptation._default_generator", generate)
    response = client.post(adapt_url, headers=headers(tenant), json=prepared)
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["state"] == "unknown" and snapshot["gitsell_units"] is None
    assert client.get(adapt_url, headers=headers(tenant)).json() == snapshot
    assert client.post(adapt_url, headers=headers(tenant), json=prepared).json() == snapshot
    assert client.post(adapt_url.replace(key, "other-key"), headers=headers(tenant), json=prepared).status_code == 409
    selected["adaptation_key"] = key
    assert client.post(url, headers=headers(tenant), json=body).status_code == 409
    assert len(calls) == 1
    with SESSION_LOCAL() as db:
        assert not db.scalars(select(PublicationTargetOrm)).all()
