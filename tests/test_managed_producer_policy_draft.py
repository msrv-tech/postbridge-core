"""Local authorization and dispatch checks against an in-process Hosted test double."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import subprocess
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
import pytest
from fastapi.testclient import TestClient

from postbridge.api.main import app
from postbridge.api.ready_release import PreparedEditorialBufferUpdate
from postbridge.db import SESSION_LOCAL
from sqlalchemy import select
from postbridge.domain.errors import ValidationError
from postbridge.integrations.telegram.publisher import TelegramPublisher
from postbridge.models.domain import AgentTaskOrm, ContentItemOrm, PublicationTargetOrm
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import managed_output_policy as policy, managed_producer_hosted
from postbridge.services.media_assets import store_media_asset
from postbridge.services.prepared_editorial_stock import occurrence
from postbridge.services.publication_delivery_state import prepare_manual_dispatch, text_delivery_state
from postbridge.services.publication_target_executor import PublicationTargetExecutor
from postbridge.services.ready_release_refill import run_cycle
from postbridge.services.video_publication import fingerprint
from tests.test_managed_editorial_output import _due, _headers, _settings, _source, hosted
from tests.test_ready_release_buffer import ready_database  # noqa: F401


@pytest.mark.parametrize("change", ["none", "revoke", "reorder", "lost_admission"])
def test_owner_cas_and_one_committed_dispatch(hosted, monkeypatch, change):
    tenant, task, content_id, _, _, _, pictures = _source(2)
    due = (datetime.now(UTC) + timedelta(minutes=5)).replace(second=0, microsecond=0)
    client = TestClient(app)
    url = f"/internal/service/agent/tasks/{task}/ready-buffer"
    headers = _headers(tenant)
    body = _settings(2)
    body["authority_bindings"] = [{"scope_id": "rooms", "scope_revision": 1}]
    body["managed_output"]["producer"] = {
        "kind": "registered_local_render", "installation_id": str(uuid4()), "installation_revision": 1,
        "tool": "render_layout", "tool_fingerprint": "1" * 64,
        "input_inventory": [{"input_id": str(uuid4()), "arguments": {"width": 4},
                             "copy": {"title": "Room layout", "caption": "Two reviewed views of the arrangement.",
                                      "language": "en-GB"}},
                            {"input_id": str(uuid4()), "arguments": {"width": 6},
                             "copy": {"title": "A wider layout", "caption": "Two views of the second arrangement.",
                                      "language": "en-GB"}}],
        "scope_ids": ["rooms"], "languages": ["en-GB"], "format": "native_album",
    }

    class Clock(datetime):
        now_at = due - timedelta(minutes=2)

        @classmethod
        def now(cls, tz=None):
            return cls.now_at.astimezone(tz) if tz else cls.now_at.replace(tzinfo=None)

    monkeypatch.setattr(policy, "datetime", Clock)
    with SESSION_LOCAL() as db:
        db.get(AgentTaskOrm, task).next_run_at = due
        png = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=navy:s=32x32",
                              "-frames:v", "1", "-threads", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1"],
                             check=True, stdout=subprocess.PIPE).stdout
        pictures[0] = (png, "image/png")
        asset = store_media_asset(db, tenant_id=tenant, data=png, content_type="image/png", commit=False)
        draft = db.get(ContentItemOrm, content_id)
        draft.media_urls = [asset["url"], draft.media_urls[1]]
        draft.media_url = asset["url"]
        saved_asset_id = asset["media_asset_id"]
        db.commit()

    preview_response = client.post(url + "/policy-preview", headers=headers, json=body)
    assert preview_response.status_code == 200, preview_response.text
    preview = preview_response.json()
    assert client.get(url, headers=headers).json() == {"enabled": False}
    command = {"version": "managed_producer_policy.v1", "action": "approve", "request_key": str(uuid4()),
               "expected_base_sha256": preview["current_base_sha256"],
               "expected_scope_sha256": preview["proposed_scope_sha256"]}
    body["managed_output"]["producer"]["policy_consent"] = {**command, "expected_base_sha256": "0"*64}
    assert client.put(url, headers=headers, json=body).status_code == 409
    body["managed_output"]["producer"]["policy_consent"] = command
    accepted = client.put(url, headers=headers, json=body)
    assert accepted.status_code == 200, accepted.text
    assert client.put(url, headers=headers, json=body).json() == accepted.json()
    consent = accepted.json()["policy_consent"]
    owner_request = PreparedEditorialBufferUpdate.model_validate(body).model_dump(
        mode="json", by_alias=True, exclude={"actor_user_id", "authority_bindings"}, exclude_none=True)
    read_request = {"actor_user_id": "owner", "request_key": command["request_key"],
                    "owner_request_sha256": fingerprint(owner_request)}
    assert client.post(url + "/policy-receipts/read", headers=headers, json=read_request).json() == accepted.json()
    assert client.post(url + "/policy-receipts/read", headers=headers,
                       json={**read_request, "owner_request_sha256": "0"*64}).status_code == 409

    with SESSION_LOCAL() as db:
        run_cycle(db, task, tenant, now=Clock.now_at)
        db.commit()

    def pin():
        with SESSION_LOCAL() as db:
            result = policy.pin_preparation(db, tenant, task, now=Clock.now_at)
            db.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as workers:
        requests = list(workers.map(lambda _: pin(), range(2)))
    assert requests[0] == requests[1]
    request = requests[0]
    with SESSION_LOCAL() as db:
        _, release_id = occurrence(db, tenant, task, due.isoformat())
        slot = db.get(ReadyReleaseOrm, release_id)
        assert slot.status == "preparing"
        context = slot.issue["policy_context"]
        assert policy.pin_preparation(db, tenant, task, now=Clock.now_at) == request
        db.commit()
        policy_hash = request["policy_hash"]
        from postbridge.models.domain import MediaAssetOrm

        extra_id = db.scalar(select(MediaAssetOrm.id).where(
            MediaAssetOrm.tenant_id == tenant, MediaAssetOrm.content_type == "image/png", MediaAssetOrm.id != saved_asset_id))
        assert extra_id
    claim_id = str(uuid5(NAMESPACE_URL, f"postbridge:managed-producer:{tenant}:{task}:{due.isoformat()}"))
    path = url + "/producer-materialization"
    payload = {"claim_id": claim_id, "release_id": release_id, "scheduled_for": due.isoformat(),
               "policy_hash": policy_hash, "consent_id": consent["consent_id"], "policy_revision": consent["policy_revision"],
               "artifact_sha256": "3" * 64, "verified_file_set_sha256": "4" * 64, "ordered_asset_ids": [saved_asset_id, extra_id],
               "input_sha256": context["occurrence_input"]["input_sha256"], "copy": context["copy"]}
    created = client.post(path, headers=headers, json=payload)
    assert created.status_code == 200, created.text
    result = created.json()
    canonical_payload = policy.wire.Materialization.model_validate(payload).model_dump(
        mode="json", by_alias=True, exclude_none=True)
    assert result["request_sha256"] == fingerprint(canonical_payload)
    assert client.get(path + "/" + claim_id, headers=headers).json() == result
    assert client.get(path + "/" + claim_id, headers=_headers(str(uuid4()))).status_code == 404
    assert client.post(path, headers=headers, json=payload).json() == result
    changed = {**payload, "ordered_asset_ids": [extra_id, saved_asset_id]}
    assert client.post(path, headers=headers, json=changed).status_code == 409
    content_id = result["content_item_id"]
    with SESSION_LOCAL() as db:
        task_row = db.get(AgentTaskOrm, task)
        slot = db.get(ReadyReleaseOrm, release_id)
        assert db.scalar(select(PublicationTargetOrm.id)) is None
        from postbridge.services.managed_editorial_output import _snapshot
        preparation = {"consent_id": consent["consent_id"], "policy_revision": consent["policy_revision"],
                       "proof_id": str(uuid4()), "proof_sha256": "2" * 64, "artifact_sha256": "3" * 64}
        receipt = {"kind": "editorial", "managed_output": True, "content_item_id": content_id, "release_id": release_id,
                   "artifact_id": str(uuid4()), "policy_preparation": preparation}
        slot.material = {**slot.material, "managed_output": True}
        slot.issue = {"production_receipt": receipt}
        snapshot = _snapshot(db, task_row, slot)
        slot.material = {**slot.material, "asset_ids": [frame["asset_id"] for frame in snapshot["managed_output"]]}
        slot.issue = {**slot.issue, "snapshot": snapshot, "candidate": snapshot,
                      "hash": fingerprint(snapshot), "review_hash": fingerprint(snapshot), "decision": policy.DECISION,
                      "producer_acknowledged": True}
        slot.issue = {**slot.issue, "policy_context": context}
        slot.status = "ready"
        db.commit()

    events = []
    calls = []

    def authorize(path, payload, *, timeout):
        assert path == "/producer-admission" and timeout == 4
        events.append(payload)
        response = {**payload, "approved": True}
        read = client.post(url + "/producer-context", headers=headers, json=payload)
        assert read.status_code == 200, read.text
        actual = read.json()
        assert {k: v for k, v in actual.items() if k not in {"attempt_id", "target_id", "dispatch_state"}} == context
        if payload["phase"] == "dispatch":
            assert actual["dispatch_state"] == "not_sent" and actual["attempt_id"] == payload["attempt_id"]
            with SESSION_LOCAL() as db:
                state = text_delivery_state(db, payload["target_id"])
                assert state["outcome"] == "not_sent"
                assert state["attempt_id"] == payload["attempt_id"].replace("-", "")
                assert db.get(ReadyReleaseOrm, release_id).issue["policy_dispatch_attempt"] == payload
                if change == "revoke":
                    base = policy._base(db, db.get(AgentTaskOrm, task), lock=True)
                    revoke_command = policy.wire.ApprovalChange(version=policy.wire.VERSION, action="revoke",
                        request_key=uuid4(), expected_base_sha256=base)
                    policy.owner_update(db, tenant, task, "owner", revoke_command.model_dump(mode="json"), None, None, revoke_command)
                    db.commit()
                if change == "reorder":
                    draft = db.get(ContentItemOrm, content_id)
                    draft.media_urls = list(reversed(draft.media_urls))
                    draft.media_url = draft.media_urls[0]
                    db.commit()
            if change == "lost_admission":
                return None
            response.update(target_id=payload["target_id"], attempt_id=payload["attempt_id"],
                            admission_id=str(uuid4()), not_after=(Clock.now_at+timedelta(seconds=4)).isoformat())
        return response

    monkeypatch.setattr(managed_producer_hosted, "_post", authorize)
    Clock.now_at = due
    scheduled = _due(tenant, task, due, monkeypatch)
    target_id = scheduled["publication_target_id"]
    publisher = TelegramPublisher()

    def bot(method, url, *, data, files, allow_direct_fallback):
        calls.append(url.rsplit("/", 1)[-1])
        assert [(part[1], part[2]) for part in files.values()] == pictures
        return httpx.Response(200, json={"ok": True, "result": [
            {"message_id": index, "media_group_id": "fixture", "photo": [{"file_id": f"p-{index}"}]} for index in (801, 802)]},
            request=httpx.Request("POST", "https://telegram.test"))

    monkeypatch.setattr(publisher, "_request_bot_api", bot)
    with SESSION_LOCAL() as db:
        executor = PublicationTargetExecutor(db, publisher=publisher)
        if change != "none":
            with pytest.raises(ValidationError) as stopped:
                executor.run(target_id)
            assert stopped.value.code == ("READY_BUFFER_MATERIALS_CHANGED" if change == "reorder"
                                         else "READY_BUFFER_CONSENT_REQUIRED")
            assert text_delivery_state(db, target_id)["outcome"] == "not_sent"
            with pytest.raises(ValidationError) as held:
                prepare_manual_dispatch(db, db.get(PublicationTargetOrm, target_id))
            assert held.value.code == "VALIDATION_PUBLICATION_RECONCILIATION_REQUIRED"
            if change == "revoke":
                assert client.post(url + "/policy-receipts/read", headers=headers, json=read_request).json() == accepted.json()
                assert client.get(url, headers=headers).json().get("policy_consent") is None
        else:
            assert executor.run(target_id) == 1
            assert executor.run(target_id) == 0
            assert text_delivery_state(db, target_id)["outcome"] == "sent"
    assert calls == (["sendMediaGroup"] if change == "none" else [])
    assert [event["phase"] for event in events] == ["slot_claim", "dispatch"]


def test_durable_policy_receipts_survive_agent_trace_cleanup(hosted):
    from postbridge.agent.storage import cleanup_agent_runtime
    from postbridge.models.domain import AgentRunOrm

    tenant, task, _, _, _, _, _ = _source(2)
    receipt_ids = {policy.APPROVAL_GRAPH: str(uuid4()), policy.MATERIAL_GRAPH: str(uuid4())}
    with SESSION_LOCAL() as db:
        task_row = db.get(AgentTaskOrm, task)
        for graph, record_id in receipt_ids.items():
            policy._save(db, task_row, record_id, graph, {"request_sha256": "1" * 64})
        db.flush()
        for record_id in receipt_ids.values():
            db.get(AgentRunOrm, record_id).created_at = datetime.now(UTC) - timedelta(days=30)
        db.commit()
        cleanup_agent_runtime(db, tenant_id=tenant, retention_days=1)
        db.commit()
        for graph, record_id in receipt_ids.items():
            assert policy._receipt(db, task_row, record_id, graph) == {"request_sha256": "1" * 64}
