"""One governed index batch before ordinary or buffered material selection."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4
import json

import httpx
import pytest
from sqlalchemy import func, select

from postbridge.db import SESSION_LOCAL
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, ChannelOrm, ContentCandidateOrm, ContentEmbeddingOrm, ContentItemOrm,
    MaterialSelectionOrm, MediaAssetOrm,
)
from postbridge.services import material_selections as materials, material_topic_index
from postbridge.services.postbridge_workspace_content import _dump_extra
from postbridge.services.topic_novelty import INDEX_PENDING, TOPIC_INDEX_KIND, exact_text_digest
from tests.test_autonomous_topic_novelty import create_candidate
from tests.test_material_mcp_scheduling import Bridge, hosted, ordinary, _source  # noqa: F401
from tests.test_ready_release_buffer import ready_database  # noqa: F401

TOPIC = "Market traders assemble folding awnings"
PARAPHRASE = "Street vendors arrange collapsible canopies"
MODEL = "fixture-current-model"


class IndexPeer(Bridge):
    def __init__(self, monkeypatch, session, scenario):
        self.index_ops = []
        self.receipt = None
        self.last_index = None
        self.scenario = scenario
        self.after_ready = None
        self.model = MODEL
        super().__init__(monkeypatch, session, "archive")
        for record in self.example["search_result"]["candidates"]:
            record["title"] = TOPIC
            for fact in record["facts"]:
                if fact["kind"] == "title":
                    fact["value"] = fact["evidence"]["value"] = TOPIC

    def index_context(self, probe, body, *, tenant=None, token="fixture-service"):
        identity = body["identity"]
        return self.client.post(f"/internal/service/agent/tasks/{identity['source_task_id']}/"
            f"material-topic-index-context/{probe}", json={"identity": identity, "batch_id": body["batch_id"]},
            headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant or identity["tenant_id"]})

    def exchange(self, request):
        if not request.url.path.startswith("/internal/agent/material-topic-index/"):
            return super().exchange(request)
        assert request.url.host == "saas.fixture.test" and request.headers["X-Core-Event-Token"] == "fixture-event"
        payload = json.loads(request.content)
        assert set(payload) == {"version", "identity", "batch_id", "op"}
        probe = request.url.path.rsplit("/", 1)[-1]
        self.last_index = (probe, payload)
        identity = payload["identity"]
        with SESSION_LOCAL() as independent:
            for model, ident in ((AgentTaskOrm, identity["source_task_id"]),
                                 (AgentRunOrm, identity["occurrence"]["run_id"])):
                assert independent.scalar(select(model.id).where(model.id == ident).with_for_update(nowait=True)) == ident
            independent.rollback()
        result = self.index_context(probe, payload)
        assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store", result.text
        assert self.index_context(probe, payload, token="wrong").status_code == 401
        base = result.json()
        self.index_ops.append((payload["op"], base))
        batch = base["batch"]
        assert batch["id"] == payload["batch_id"] and batch["model"] == MODEL
        assert len(batch["entries"]) <= 9
        if payload["op"] == "read":
            assert self.receipt is not None
            return httpx.Response(200, json=self.receipt)
        assert self.receipt is None
        common = {"version": material_topic_index.VERSION, "batch_id": batch["id"]}
        conditions = {"budget": "BUDGET_DENIED", "unknown": "OUTCOME_UNKNOWN", "unavailable": "UNAVAILABLE"}
        if self.scenario in conditions:
            return httpx.Response(200, json={**common, "status": "pending",
                "code": "MATERIAL_TOPIC_INDEX_" + conditions[self.scenario]})
        assert all(entry["digest"] == exact_text_digest(entry["text"]) for entry in batch["entries"])
        vectors = [{"digest": entry["digest"], "vector": [0, 1] if entry["text"] == TOPIC else [1, 0]}
                   for entry in batch["entries"]]
        self.receipt = {**common, "status": "ready", "model": self.model, "vectors": vectors}
        if self.after_ready:
            self.after_ready()
        if self.scenario == "lost_ack":
            raise httpx.ReadTimeout("Lost response after commit")
        return httpx.Response(200, json=self.receipt)


@pytest.mark.parametrize("scenario", [
    "fresh", "lost_ack", "history_partial", "semantic_repeat", "exact_source",
    "budget", "unknown", "unavailable", "stale_model", "edited_history", "revoked",
])
def test_scheduled_material_index(ordinary, monkeypatch, scenario):
    db, tenant, other, channel = ordinary
    for name, value in {"AGENT_LLM_BASE_URL": "https://embeddings.example.test", "AGENT_LLM_DEFAULT_MODEL": "fixture-text",
                        "AGENT_LLM_EMBEDDING_MODEL": MODEL}.items():
        monkeypatch.setenv(name, value)
    broker = IndexPeer(monkeypatch, SESSION_LOCAL, scenario)
    source, _ = _source(db, tenant, channel, "archive", first_topic=TOPIC, first_queries=["approved first input"])
    history = create_candidate(db, source, PARAPHRASE if scenario == "semantic_repeat" else "Archived vessels unload crates",
        status="approved", model=MODEL if scenario == "semantic_repeat" else None,
        vector=[0, 1] if scenario == "semantic_repeat" else None)
    if scenario == "history_partial":
        # The candidate is admitted with at most eight more distinct history inputs.
        for n in range(10):
            create_candidate(db, source, f"Old waterfront calendar {n}", status="approved")
    if scenario == "semantic_repeat":
        create_candidate(db, source, "Unknown landscape composition", status="approved")
    if scenario == "exact_source":
        db.add(ContentItemOrm(id=str(uuid4()), tenant_id=tenant, source_type="postbridge",
            title="Early glass artisans", status="published",
            body_structured_json=_dump_extra({"live_sync_source_core_channel_id": channel,
                "material_record_url": broker.example["search_result"]["candidates"][0]["record_url"]})))
    if scenario == "stale_model":
        broker.model = "previous-model"
    if scenario == "revoked":
        broker.after_ready = lambda: broker.revoked.add("actor")
    if scenario == "edited_history":
        history_id = history.id

        def edit():
            with SESSION_LOCAL() as session:
                session.get(ContentCandidateOrm, history_id).headline = "A revised narrative"
                session.commit()

        broker.after_ready = edit
    now = datetime.now(UTC)
    source.next_run_at = now - timedelta(minutes=1)
    db.commit()
    run = materials.enqueue(db, source.id, tenant, scheduled=True, now=now)
    db.commit()
    run_id = run.id
    materials.process(db, run_id)
    db.expire_all()
    saved = db.get(AgentRunOrm, run_id)
    trace = json.loads(saved.trace_json)
    phases = trace["result"]["catalogue_attempts"]
    artifacts = db.scalars(select(ContentEmbeddingOrm).where(ContentEmbeddingOrm.entity_type == TOPIC_INDEX_KIND)).all()
    if scenario in {"fresh", "lost_ack"}:
        assert saved.status == "completed" and len(artifacts) == 2, trace
        assert db.get(MaterialSelectionOrm, run_id)
        assert trace["result"]["topic_novelty"]["semantic_checked"] is True
        assert [body["op"] for _, body, _ in broker.probes] == ["search", "asset", "asset"]
    elif scenario in {"semantic_repeat", "exact_source"}:
        assert saved.error_code == "READY_BUFFER_TOPIC_REPEAT", trace
        reasons = {phase["topic_novelty"]["reason"] for phase in phases}
        assert reasons == {"semantic_embedding" if scenario == "semantic_repeat" else "source_fingerprint"}
        assert all(body["op"] == "search" for _, body, _ in broker.probes)
    elif scenario in {"revoked", "edited_history"}:
        assert saved.error_code == ("MATERIAL_ACTOR_REVOKED" if scenario == "revoked" else "MATERIAL_PROBE_STALE"), trace
        assert not artifacts
    else:
        assert saved.error_code == INDEX_PENDING, trace
        assert not db.get(MaterialSelectionOrm, run_id)
        if scenario == "history_partial":
            assert len(artifacts) == 9
            assert phases[0]["topic_novelty"]["reason"] == "history_embedding_missing_or_stale"
        else:
            assert not artifacts
            assert phases[0]["topic_index_code"] in material_topic_index.PENDING_CODES
    if scenario not in {"fresh", "lost_ack"}:
        assert db.scalar(select(func.count()).select_from(MediaAssetOrm)) == 0
    expected = [] if scenario == "exact_source" else ["ensure", "read"] if scenario == "lost_ack" else ["ensure"]
    assert [op for op, _ in broker.index_ops] == expected
    assert "active_topic_index" not in trace["material_probe_state"]
    if broker.last_index:
        probe, payload = broker.last_index
        assert broker.index_context(probe, payload).status_code in {404, 409}
        assert broker.index_context(probe, payload, tenant=other).status_code == 404
    materials.process(db, run_id)
    assert [op for op, _ in broker.index_ops] == expected
