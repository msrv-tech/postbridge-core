"""One source channel shares verified material history across schedule and provider IDs."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Barrier, Lock
from types import SimpleNamespace
from uuid import uuid4
import json

import pytest
from sqlalchemy import select

from postbridge.db import SESSION_LOCAL
from postbridge.models.domain import AgentRunOrm, ChannelOrm, MaterialSelectionOrm
from postbridge.services import material_selections as materials
from tests.test_material_mcp_scheduling import Bridge, hosted, ordinary, _queued, _source  # noqa: F401
from tests.test_material_selections import Catalogue, setup_catalogue, task
from tests.test_ready_release_buffer import ready_database  # noqa: F401


def _scheduled(db, source):
    now = datetime.now(UTC)
    source.next_run_at = now - timedelta(minutes=1)
    db.commit()
    run = materials.enqueue(db, source.id, source.tenant_id, scheduled=True, now=now)
    db.commit()
    key = run.id
    materials.process(db, key)
    db.expire_all()
    return db.get(AgentRunOrm, key)


def _other_catalogue(db, monkeypatch, tenant, channel, *, duplicate_bytes, next_query=False,
                     source_name="fixture-other-archive", query="industrial cranes", on_download=None):
    subjects = {query: (1920, "Example City")}
    if next_query:
        subjects["snowbound mills"] = (1921, "Example City")
    alternate = setup_catalogue(monkeypatch, source_name, subjects)
    authentic = alternate.download

    def download(photo):
        if photo.year == 1920:
            if on_download:
                on_download()
            return duplicate_bytes[int(photo.reference[-1]) % len(duplicate_bytes)], "image/png"
        return authentic(photo)

    monkeypatch.setattr(alternate, "download", download)
    return task(db, tenant, channel, config={"materials": {"request_key": uuid4().hex,
        "source": {"providers": [source_name], "queries": list(subjects), "places": ["Example City"],
                   "year_from": 1900, "year_to": 1940, "min_frames": 2, "max_frames": 2}}})


@pytest.mark.parametrize("scope", ["same", "other_channel", "other_tenant", "continue"])
def test_same_bytes_across_sources_and_tasks(ordinary, monkeypatch, scope):
    db, tenant, other_tenant, channel = ordinary
    source, _ = _source(db, tenant, channel, "archive")
    remote = Bridge(monkeypatch, SESSION_LOCAL, "archive")
    candidates = remote.example["search_result"]["candidates"]
    all_bytes = {}
    for candidate in candidates:
        for record in candidate["files"]:
            data, _ = Catalogue({}).download(SimpleNamespace(reference=record["asset_ref"]))
            all_bytes[sha256(data).hexdigest()] = data
    first_run = _scheduled(db, source)
    assert first_run.status == "completed", first_run.trace_json
    first = db.get(MaterialSelectionOrm, first_run.id)
    previous = {frame["sha256"] for frame in first.snapshot["frames"]}
    reused = [all_bytes[key] for key in sorted(previous)]
    target_tenant = other_tenant if scope == "other_tenant" else tenant
    target_channel = channel
    if scope in {"other_channel", "other_tenant"}:
        target_channel = str(uuid4())
        db.add(ChannelOrm(id=target_channel, tenant_id=target_tenant, platform="postbridge",
                          kind="source", title="Independent source", external_id="independent", status="connected"))
        db.commit()
    alternate = _other_catalogue(db, monkeypatch, target_tenant, target_channel,
                                 duplicate_bytes=reused, next_query=scope == "continue")
    second = _scheduled(db, alternate)
    selection = db.get(MaterialSelectionOrm, second.id)
    if scope == "same":
        assert second.error_code == "MATERIAL_FILE_REPEAT" and selection is None, second.trace_json
    else:
        assert second.status == "completed" and selection, second.trace_json
        digests = {frame["sha256"] for frame in selection.snapshot["frames"]}
        assert previous.isdisjoint(digests) if scope == "continue" else previous == digests
        assert first.snapshot["frames"][0]["record_url"] != selection.snapshot["frames"][0]["record_url"]
        assert first.snapshot["frames"][0]["reference"] != selection.snapshot["frames"][0]["reference"]
    before = len(db.scalars(select(MaterialSelectionOrm)).all())
    materials.process(db, second.id)
    assert len(db.scalars(select(MaterialSelectionOrm)).all()) == before


def test_legacy_preparation_keeps_file_history_after_source_is_archived(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    source, _ = _source(db, tenant, channel, "archive")
    remote = Bridge(monkeypatch, SESSION_LOCAL, "archive")
    files = remote.example["search_result"]["candidates"][0]["files"]
    bytes_by_file = [Catalogue({}).download(SimpleNamespace(reference=file["asset_ref"]))[0] for file in files]
    old = _other_catalogue(db, monkeypatch, tenant, channel, duplicate_bytes=bytes_by_file)
    old_run = _scheduled(db, old)
    assert old_run.status == "completed"
    old.status = "archived"
    db.commit()
    assert "topic_novelty" not in db.get(MaterialSelectionOrm, old_run.id).snapshot
    run = _scheduled(db, source)
    assert run.error_code == "MATERIAL_FILE_REPEAT" and db.get(MaterialSelectionOrm, run.id) is None
    attempts = json.loads(run.trace_json)["result"]["catalogue_attempts"]
    assert attempts[0]["status"] == "MATERIAL_FILE_REPEAT" and attempts[0]["rejections"]["MATERIAL_FILE_REPEAT"] == 2


def test_independent_tasks_cannot_reserve_the_same_file_concurrently(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    Bridge(monkeypatch, SESSION_LOCAL, "archive")
    gate = Barrier(2, timeout=10)
    calls = set()
    seen = Lock()

    def before_download(provider):
        with seen:
            first = provider not in calls
            calls.add(provider)
        if first:
            gate.wait()

    images = [Catalogue({}).download(SimpleNamespace(reference=f"image-{i}"))[0] for i in range(2)]
    ids = []
    for provider, query in (("fixture-cranes", "industrial cranes"), ("fixture-blueprints", "windmill blueprints")):
        row = _other_catalogue(db, monkeypatch, tenant, channel, duplicate_bytes=images, source_name=provider,
                               query=query, on_download=lambda provider=provider: before_download(provider))
        ids.append(row.id)
    db.commit()

    def run(source_id):
        from postbridge.models.domain import AgentTaskOrm

        with SESSION_LOCAL() as work:
            result = _scheduled(work, work.get(AgentTaskOrm, source_id))
            return result.status, result.error_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(run, ids))
    assert {item for item in outcomes} == {("completed", None), ("failed", "MATERIAL_FILE_REPEAT")}
    assert calls == {"fixture-cranes", "fixture-blueprints"}
    assert len(db.scalars(select(MaterialSelectionOrm)).all()) == 1


def test_stable_references_are_source_scoped_and_urls_keep_resource_case():
    from postbridge.services.material_history import MaterialHistory

    history = MaterialHistory([SimpleNamespace(snapshot={"provider": "one",
        "frames": [{"reference": "record-42", "record_url": "https://archive.example.test/Record",
                    "sha256": "a" * 64}]})])
    record = SimpleNamespace(reference="record-42", record_url="https://elsewhere.example.test/record")
    assert history.known_source("one", record)
    assert not history.known_source("two", record)
    record.record_url = "https://ARCHIVE.example.test:443/Record#credits"
    assert history.known_source("two", record)
    record.record_url = "https://archive.example.test/record"
    assert not history.known_source("two", record)
