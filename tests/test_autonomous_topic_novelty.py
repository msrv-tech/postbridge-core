"""Novelty before durable video or editorial generation admission."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import json
from threading import Barrier, Lock
from uuid import uuid4

import pytest
from sqlalchemy import select

from postbridge.agent.providers.openai_compatible import OpenAICompatibleProvider
from postbridge.agent.tools import fingerprint_text, upsert_content_embedding
from postbridge.db import SESSION_LOCAL
from postbridge.infrastructure.crypto.credentials import encrypt_credential_secret
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, BridgeOrm, ChannelCredentialOrm, ChannelOrm, ContentCandidateOrm, ContentItemOrm,
    MaterialSelectionOrm, MediaGenerationJobOrm, VideoAgentExecutionOrm,
)
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import material_selections, ready_release_buffer as buffer
from postbridge.services.postbridge_workspace_content import _dump_extra
from postbridge.services.ready_release_refill import run_cycle
from postbridge.services.topic_novelty import INDEX_PENDING, Topic, TopicHistory
from postbridge.services.video_auto_publication import schedule_bridges
from tests.test_editorial_media_autopublish import _editorial
from tests.test_material_selections import Catalogue, selector, video_config
from tests.test_ready_release_buffer import ready_database  # noqa: F401


@pytest.fixture(autouse=True)
def active_embedding_index(monkeypatch):
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "https://embeddings.example.test")
    monkeypatch.setenv("AGENT_LLM_DEFAULT_MODEL", "fixture-chat")
    monkeypatch.setenv("AGENT_LLM_EMBEDDING_MODEL", "active-index")

    def unexpected_call(*args, **kwargs):
        pytest.fail("A buffer run cannot call the embedding provider without a metering contract")

    monkeypatch.setattr(OpenAICompatibleProvider, "invoke_embedding", unexpected_call)


class RecordedCatalogue(Catalogue):
    def __init__(self, subjects, *, before_download=None, namespace=""):
        super().__init__(subjects)
        self.downloads = []
        self.before_download = before_download
        self.namespace = namespace

    def photo(self, lookup):
        record = super().photo(lookup)
        return record.model_copy(update={"record_url": record.record_url.replace("/cards/", f"/cards/{self.namespace}/")})

    def download(self, photo):
        self.downloads.append(photo.title)
        if self.before_download:
            self.before_download()
        return super().download(photo)


def install_catalogue(monkeypatch, provider, subjects, **kwargs):
    catalogue = RecordedCatalogue(subjects, **kwargs)
    monkeypatch.setitem(material_selections.CATALOGUES, provider, catalogue)
    monkeypatch.setattr(material_selections, "open_catalogue",
                        lambda name, scope, deadline: nullcontext(material_selections.CATALOGUES[name]))
    return catalogue


def new_source(db, tenant, channel, provider, queries, place, *, editorial=False):
    value = selector(db, tenant, channel, provider=provider, queries=queries, place=place)
    if editorial:
        config = json.loads(value.task_config_json)
        config["materials"]["source"].update(min_frames=1, max_frames=1)
        value.task_config_json = json.dumps(config)
    db.flush()
    return value


def configure(db, task, source, provider, queries, *, image=False, max_attempts=None):
    settings = buffer.ReadyBufferSettings(horizon=1, max_attempts=max_attempts or len(queries),
        sources=[{"source_id": provider, "query": query} for query in queries],
        material_source_task_id=source.id, generate_image=image)
    buffer.configure_by_owner(db, task.tenant_id, task.id, task.created_by, settings)
    db.commit()


def create_candidate(db, task, headline, *, status, model=None, vector=None):
    run = AgentRunOrm(id=str(uuid4()), tenant_id=task.tenant_id, channel_id=task.channel_id, agent_task_id=task.id,
                       graph_name="topic_scout", status="awaiting_review")
    db.add(run)
    db.flush()
    row = ContentCandidateOrm(id=str(uuid4()), agent_run_id=run.id, tenant_id=task.tenant_id, channel_id=task.channel_id,
                              status=status, headline=headline, topic=headline)
    db.add(row)
    if vector:
        db.flush()
        upsert_content_embedding(db, tenant_id=task.tenant_id, channel_id=task.channel_id, entity_type="candidate",
            entity_id=row.id, model_name=model, vector=vector, text_hash=fingerprint_text(headline))
    return row


def read_audit(db, consumer_id, *, failed=False):
    status = "failed" if failed else "completed"
    runs = db.scalars(select(AgentRunOrm).where(
        AgentRunOrm.graph_name == material_selections.SOURCE_GRAPH, AgentRunOrm.status == status)).all()
    audit = [json.loads(run.trace_json)["result"] for run in runs
             if consumer_id in run.trace_json]
    return audit


def configure_video(db, task, source):
    task.mode, task.goal_text = "video_autopilot", "Stories from the archive"
    task.content_item_id = None
    bridge = db.scalar(select(BridgeOrm).where(BridgeOrm.source_channel_id == task.channel_id))
    target = db.get(ChannelOrm, bridge.target_channel_id)
    target.platform, target.external_id = "youtube", "verified-videos"
    bridge.settings_json = {"video_delivery": {"format": "short", "visibility": "private", "made_for_kids": False,
                                               "contains_synthetic_media": True}}
    db.add(ChannelCredentialOrm(id=str(uuid4()), tenant_id=task.tenant_id, channel_id=target.id, auth_type="oauth",
        status="active", encrypted_secret=encrypt_credential_secret(json.dumps(
            {"channel_id": target.external_id, "access_token": "fixture"}))))
    db.commit()
    available = schedule_bridges(db, task.tenant_id, task.channel_id)["items"]
    policy = {"confirmed": True, "bridge_ids": [bridge.id], "expected_bridges": {bridge.id: available[0]["settings_hash"]},
              "caption": "Archive series"}
    task.task_config_json = json.dumps(video_config(source, auto_publication=policy,
        variants=[{"language": "ru", "voice": "Charon"}], production_lead_minutes=5))


def test_video_rejects_rephrased_published_topic_before_downloading_and_reserves_fresh_one(ready_database, monkeypatch):
    tenant, task_id, *_ = _editorial("max")
    repeated = "rails carry freight far away"
    unindexed = "barns stand behind old shops"
    fresh = "harbor magazines illustrate painters"
    catalogue = install_catalogue(monkeypatch, "novelty-video", {repeated: (1900, "Paris"), unindexed: (1901, "Paris"), fresh: (1902, "Paris")})
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        source = new_source(db, tenant, task.channel_id, "novelty-video", [repeated, unindexed, fresh], "Paris")
        configure_video(db, task, source)
        published = ContentItemOrm(id=str(uuid4()), tenant_id=tenant, source_type="postbridge",
            title="Trains haul cargo between towns", status="published",
            body_structured_json=_dump_extra({"live_sync_source_core_channel_id": task.channel_id}))
        db.add(published)
        db.flush()
        upsert_content_embedding(db, tenant_id=tenant, channel_id=task.channel_id, entity_type="content_item",
            entity_id=published.id, model_name="active-index", vector=[1.0, 0.0], text_hash=fingerprint_text(published.title))
        create_candidate(db, task, repeated.title() + " 1", status="proposed", model="active-index", vector=[0.99, 0.01])
        create_candidate(db, task, fresh.title() + " 1", status="proposed", model="active-index", vector=[0.0, 1.0])
        configure(db, task, source, "novelty-video", [repeated, unindexed, fresh])
        published_id = published.id
        run_cycle(db, task_id, tenant)
        accepted = db.scalars(select(MaterialSelectionOrm).where(MaterialSelectionOrm.tenant_id == tenant)).all()
        assert len(accepted) == 1 and accepted[0].snapshot["topic"].startswith(fresh.title())
        execution = db.scalars(select(VideoAgentExecutionOrm).where(VideoAgentExecutionOrm.task_id == task_id)).one()
        assert execution.input_snapshot["material_selection"]["version"] == accepted[0].id
        assert len(execution.input_snapshot["variants"]) == 1
        audit, = read_audit(db, task_id)
        rejection = audit["catalogue_attempts"][0]
        assert rejection["status"] == "topic_repeat"
        assert rejection["topic_novelty"]["reason"] == "semantic_embedding"
        assert rejection["topic_novelty"]["matched_id"] == published_id and audit["topic_novelty"]["decision"] == "fresh"
        assert audit["catalogue_attempts"][1]["status"] == "topic_index_pending"
        assert db.scalars(select(MediaGenerationJobOrm)).all() == []
    assert catalogue.queries == [repeated, unindexed, fresh]
    assert catalogue.downloads and all(title.startswith(fresh.title()) for title in catalogue.downloads)


def test_editorial_paraphrase_exhaustion_and_fresh_fallback_with_channel_and_workspace_isolation(ready_database, monkeypatch):
    tenant, task_id, *_ = _editorial("max")
    foreign, foreign_task, *_ = _editorial("telegram")
    repeated = "market squares with traveling theatre"
    fresh = "workshops forge mirrored lamps"
    catalogue = install_catalogue(monkeypatch, "novelty-editor",
        {repeated: (1920, "Lisbon"), fresh: (1921, "Lisbon")})
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.content_item_id = None
        source = new_source(db, tenant, task.channel_id, "novelty-editor", [repeated, fresh], "Lisbon", editorial=True)
        prepared = create_candidate(db, task, "Traveling theatre visits market squares", status="approved",
                                    model="active-index", vector=[1.0, 0.0])
        create_candidate(db, task, fresh.title() + " 1", status="proposed", model="active-index", vector=[0.0, 1.0])
        create_candidate(db, db.get(AgentTaskOrm, foreign_task), fresh.title() + " 1", status="approved")
        other_channel = ChannelOrm(id=str(uuid4()), tenant_id=tenant, platform="postbridge", title="Separate channel",
                                   kind="source", status="connected", external_id=f"pb/{uuid4()}")
        db.add(other_channel)
        db.flush()
        other_draft = ContentItemOrm(id=str(uuid4()), tenant_id=tenant, source_type="postbridge", status="published",
            title=fresh.title() + " 1", body_structured_json=_dump_extra({"live_sync_source_core_channel_id": other_channel.id}))
        db.add(other_draft)
        configure(db, task, source, "novelty-editor", [repeated, fresh], max_attempts=1)
        clock = datetime.now(UTC)
        run_cycle(db, task_id, tenant, now=clock)
        status = buffer.status(db, tenant, task_id)
        assert status["last_shortage"]["code"] == "READY_BUFFER_TOPIC_EXHAUSTED"
        assert status["last_shortage"]["attempts"] == 1 and status["materials_ready"] == 0
        audit, = read_audit(db, task_id, failed=True)
        assert audit["topic_novelty"]["last_rejection"]["matched_id"] == prepared.id
        assert audit["topic_novelty"]["last_rejection"]["reason"] == "headline_or_topic_fingerprint"
        assert catalogue.queries == [repeated] and catalogue.downloads == []
        configure(db, task, source, "novelty-editor", [repeated, fresh])
        run_cycle(db, task_id, tenant, now=clock + timedelta(minutes=2))
        item = db.scalars(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == task_id)).one()
        assert item.status == "ready" and item.issue["snapshot"]["kind"] == "editorial"
        assert db.get(ContentItemOrm, item.issue["snapshot"]["content_item_id"]).title.startswith(fresh.title())
        assert db.get(ContentItemOrm, other_draft.id).tenant_id == tenant and foreign != tenant
        assert catalogue.queries == [repeated, repeated, fresh]
        assert len(catalogue.downloads) == 1


def test_concurrent_distinct_sources_cannot_reserve_same_topic_on_the_channel(ready_database, monkeypatch):
    tenant, first_id, *_ = _editorial("max")
    subject = "traveling exhibition opens riverside galleries"
    barrier = Barrier(2, timeout=15)
    entrants = []
    guard = Lock()

    def meet():
        with guard:
            entrants.append("download")
        barrier.wait()

    for provider in ("local-a", "local-b"):
        install_catalogue(monkeypatch, provider, {subject: (1925, "Lisbon")}, before_download=meet, namespace=provider)
    with SESSION_LOCAL() as db:
        first = db.get(AgentTaskOrm, first_id)
        first.content_item_id = None
        second = AgentTaskOrm(id=str(uuid4()), tenant_id=tenant, channel_id=first.channel_id, status="active",
            mode=first.mode, autonomy_mode=first.autonomy_mode, goal_text=first.goal_text, task_config_json=first.task_config_json,
            schedule_cron=first.schedule_cron, timezone=first.timezone, next_run_at=first.next_run_at, created_by=first.created_by)
        db.add(second)
        db.flush()
        second_id = second.id
        for task, provider in ((first, "local-a"), (second, "local-b")):
            source = new_source(db, tenant, task.channel_id, provider, [subject], "Lisbon", editorial=True)
            configure(db, task, source, provider, [subject])

    def replenish(task_id):
        with SESSION_LOCAL() as db:
            run_cycle(db, task_id, tenant)

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(replenish, [first_id, second_id]))
    assert len(entrants) == 2  # Both candidates reached verification before either acquired the channel lock.
    with SESSION_LOCAL() as db:
        selected = db.scalars(select(MaterialSelectionOrm).where(MaterialSelectionOrm.tenant_id == tenant)).one()
        ready = db.scalars(select(ReadyReleaseOrm)).one()
        assert selected.id == ready.material["evidence_id"] and ready.status == "ready"
        rejected = ({first_id, second_id} - {ready.task_id}).pop()
        audit, = read_audit(db, rejected, failed=True)
        assert audit["topic_novelty"]["last_rejection"]["matched_id"] == selected.id
        assert buffer.status(db, tenant, rejected)["last_shortage"]["code"] == "READY_BUFFER_TOPIC_EXHAUSTED"


def test_draft_index_comparison_requires_current_text_and_same_model(ready_database):
    tenant, task_id, *_ = _editorial("max")
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        current = create_candidate(db, task, "Passenger steamers transport goods", status="approved",
                                   model="active-index", vector=[1.0, 0.0])
        proposal = create_candidate(db, task, "Ships carry crates", status="proposed",
                                    model="old-index", vector=[1.0, 0.0])
        assert TopicHistory(db, tenant, task.channel_id).compare(Topic(proposal.headline))["decision"] == "pending"
        upsert_content_embedding(db, tenant_id=tenant, channel_id=task.channel_id, entity_type="candidate",
            entity_id=proposal.id, model_name="active-index", vector=[1.0, 0.0], text_hash=fingerprint_text(proposal.headline))
        assert TopicHistory(db, tenant, task.channel_id).compare(Topic(proposal.headline))["reason"] == "semantic_embedding"
        current.headline = "Artisans design lamp covers"
        db.flush()
        assert TopicHistory(db, tenant, task.channel_id).compare(Topic(proposal.headline))["decision"] == "pending"


def test_preproducer_recheck_prefers_newly_published_topic_to_older_unproduced_material(ready_database, monkeypatch):
    tenant, task_id, *_ = _editorial("max")
    subject = "harbor builders decorate sailing ships"
    catalogue = install_catalogue(monkeypatch, "novelty-reserved", {subject: (1920, "Lisbon")})
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.content_item_id = None
        source = new_source(db, tenant, task.channel_id, "novelty-reserved", [subject], "Lisbon", editorial=True)
        configure(db, task, source, "novelty-reserved", [subject])
        selected, _ = material_selections.verify_for_buffer(db, tenant, source.id,
            [buffer.SourceProbe(source_id="novelty-reserved", query=subject)], consumer_id=task_id,
            used_selection_ids=set(), image_only=True)
        probe, material = selected
        release_id, = buffer.refill(db, tenant, task_id, lambda key: [
            buffer.VerifiedMaterials(asset_ids=[frame["asset_id"] for frame in material["frames"]],
                                     evidence_id=material["version"], fingerprint=material["edition_key"])]
            if key == probe else [])
        create_candidate(db, task, material["topic"], status="proposed", model="active-index", vector=[1.0, 0.0])
        alias = "Naval craftsmen ornament offshore vessels"
        create_candidate(db, task, alias, status="proposed", model="active-index", vector=[1.0, 0.0])
        comparison = TopicHistory(db, tenant, task.channel_id).compare(Topic(alias))
        assert comparison["reason"] == "semantic_embedding" and comparison["matched_id"] == material["version"]
        published = ContentItemOrm(id=str(uuid4()), tenant_id=tenant, source_type="postbridge",
            title=material["topic"], status="published",
            body_structured_json=_dump_extra({"live_sync_source_core_channel_id": task.channel_id}))
        db.add(published)
        db.commit()
        run_cycle(db, task_id, tenant)
        item = db.get(ReadyReleaseOrm, release_id)
        assert item.status == "invalidated" and item.issue is None
        assert item.material["topic_novelty"]["matched_id"] == published.id
        assert buffer.status(db, tenant, task_id)["last_shortage"]["code"] == "READY_BUFFER_TOPIC_EXHAUSTED"
        assert len(catalogue.downloads) == 1


def test_cold_index_waits_for_current_vectors_and_refills_once(ready_database, monkeypatch):
    tenant, task_id, *_ = _editorial("max")
    subject = "carpenters construct bridges outside cities"
    catalogue = install_catalogue(monkeypatch, "novelty-cold", {subject: (1930, "Lisbon")})
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.content_item_id = None
        source = new_source(db, tenant, task.channel_id, "novelty-cold", [subject], "Lisbon", editorial=True)
        create_candidate(db, task, "Maritime boats transport goods", status="approved",
                         model="active-index", vector=[1.0, 0.0])
        changed = create_candidate(db, task, "Barge passengers carry bicycles", status="approved",
                                   model="active-index", vector=[1.0, 0.0])
        changed.headline = "Trekkers follow woodland avenues"
        configure(db, task, source, "novelty-cold", [subject])
        start = datetime.now(UTC)
        run_cycle(db, task_id, tenant, now=start)
        first, = read_audit(db, task_id, failed=True)
        assert first["topic_novelty"]["last_rejection"]["reason"] == "candidate_embedding_missing_or_stale"
        assert buffer.status(db, tenant, task_id)["last_shortage"]["code"] == INDEX_PENDING
        assert catalogue.downloads == []
        assert not db.scalars(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == task_id)).all()

        create_candidate(db, task, subject.title() + " 1", status="proposed", model="active-index", vector=[0.0, 1.0])
        db.commit()
        run_cycle(db, task_id, tenant, now=start + timedelta(minutes=2))
        pending = [row["topic_novelty"]["last_rejection"] for row in read_audit(db, task_id, failed=True)]
        assert any(row["reason"] == "history_embedding_missing_or_stale" and row["unchecked_history"] == 1
                   for row in pending)
        assert buffer.status(db, tenant, task_id)["last_shortage"]["code"] == INDEX_PENDING
        assert catalogue.downloads == []

        upsert_content_embedding(db, tenant_id=tenant, channel_id=task.channel_id, entity_type="candidate",
            entity_id=changed.id, model_name="active-index", vector=[1.0, 0.0], text_hash=fingerprint_text(changed.headline))
        db.commit()
        run_cycle(db, task_id, tenant, now=start + timedelta(minutes=4))
        run_cycle(db, task_id, tenant, now=start + timedelta(minutes=6))
        release, = db.scalars(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == task_id)).all()
        assert release.status == "ready" and release.issue["snapshot"]["kind"] == "editorial"
        assert buffer.status(db, tenant, task_id)["last_shortage"] is None
        assert len(db.scalars(select(MaterialSelectionOrm).where(MaterialSelectionOrm.tenant_id == tenant)).all()) == 1
        assert len(catalogue.downloads) == 1
        passed, = read_audit(db, task_id)
        assert passed["topic_novelty"] == {
            "decision": "fresh", "reason": "no_semantic_match", "semantic_checked": True,
        }


def test_materials_awaiting_index_keep_the_existing_release_for_safe_retry(ready_database, monkeypatch):
    tenant, task_id, *_ = _editorial("max")
    subject = "market traders assemble folding awnings"
    catalogue = install_catalogue(monkeypatch, "novelty-keep", {subject: (1928, "Lisbon")})
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.content_item_id = None
        source = new_source(db, tenant, task.channel_id, "novelty-keep", [subject], "Lisbon", editorial=True)
        configure(db, task, source, "novelty-keep", [subject])
        outcome, _ = material_selections.verify_for_buffer(db, tenant, source.id,
            [buffer.SourceProbe(source_id="novelty-keep", query=subject)], consumer_id=task_id,
            used_selection_ids=set(), image_only=True)
        probe, material = outcome
        release_id, = buffer.refill(db, tenant, task_id, lambda key: [
            buffer.VerifiedMaterials(asset_ids=[frame["asset_id"] for frame in material["frames"]],
                                     evidence_id=material["version"], fingerprint=material["edition_key"])]
            if key == probe else [])
        create_candidate(db, task, "Victorian athletes row upriver", status="approved",
                         model="active-index", vector=[1.0, 0.0])
        db.commit()
        start = datetime.now(UTC)
        run_cycle(db, task_id, tenant, now=start)
        release = db.get(ReadyReleaseOrm, release_id)
        assert release.status == "materials_ready" and release.issue is None
        assert release.material["topic_novelty"]["reason"] == "candidate_embedding_missing_or_stale"
        assert buffer.status(db, tenant, task_id)["last_shortage"]["code"] == INDEX_PENDING
        assert len(catalogue.downloads) == 1

        create_candidate(db, task, material["topic"], status="proposed", model="active-index", vector=[0.0, 1.0])
        db.commit()
        run_cycle(db, task_id, tenant, now=start + timedelta(minutes=2))
        run_cycle(db, task_id, tenant, now=start + timedelta(minutes=4))
        new_release, = db.scalars(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == task_id)).all()
        assert new_release.id == release_id and new_release.status == "ready"
        assert new_release.material["evidence_id"] == material["version"]
        assert buffer.status(db, tenant, task_id)["last_shortage"] is None
        assert len(catalogue.downloads) == 1
