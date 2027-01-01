"""Core's recurring source seam against a synthetic Hosted receipt broker."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import subprocess
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import ValidationError
from postbridge.integrations.material_catalog import MaterialRecord
from postbridge.models.domain import AgentRunOrm, AgentTaskOrm, PublicationTargetOrm
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import managed_output_policy as policy
from postbridge.services import managed_recurring_input as recurring
from postbridge.services import material_selections as materials
from postbridge.services.media_assets import store_media_asset
from postbridge.services.prepared_editorial_stock import occurrence
from postbridge.services.ready_release_refill import run_cycle
from postbridge.services.video_publication import fingerprint
from tests.test_managed_editorial_output import _due, _headers, _settings, _source, hosted
from tests.test_material_mcp_scheduling import _source as material_source
from tests.test_ready_release_buffer import ready_database  # noqa: F401


def _frame(color, extension):
    return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"color={color}:s=32x32",
        "-frames:v", "1", "-threads", "1", "-c:v", "mjpeg" if extension == "jpeg" else "png",
        "-f", "image2pipe", "pipe:1"], check=True, stdout=subprocess.PIPE).stdout


def _verified_photo(db, task, source, ordinal, now):
    config = json.loads(task.task_config_json)["materials"]["source"]
    record_url = f"https://collection.example.test/records/{ordinal}"
    rights = {"url": record_url, "value": "https://creativecommons.org/publicdomain/mark/1.0/"}
    record = MaterialRecord(reference=f"{ordinal:x}" * 64, record_url=record_url, image_url=f"{record_url}/frame.jpg",
        title=f"Catalogue entry {ordinal}", catalog_date="1901–1905", creator="Fixture photographer",
        credit="Fixture collection", license=rights["value"], rights_evidence=rights["url"],
        verified_evidence={"record_ref": "b" * 64, "record_id": str(ordinal), "file_id": "original", "rights": rights,
                           "object_type": "photograph"})
    data = _frame(["navy", "olive", "purple", "maroon"][ordinal - 1], "jpeg")
    checksum = sha256(data).hexdigest()
    run = AgentRunOrm(id=str(uuid4()), tenant_id=task.tenant_id, channel_id=task.channel_id, agent_task_id=task.id,
        graph_name=materials.SOURCE_GRAPH, status="running", trigger_type="scheduled", completed_at=now,
        trace_json=json.dumps({"private_material_asset_binding": {record.reference: {
            "deadline_at_ms": int((now + timedelta(minutes=3)).timestamp() * 1000),
            "probe_id": str(uuid4()), "asset_ref": "9" * 40,
        }}}))
    db.add(run)
    db.flush()
    snapshot = materials._save_selection(db, task, run, config, source, f"fixture-{ordinal}", record.title,
        [(record, data, "image/jpeg", checksum)])
    return snapshot["frames"][0]["asset_id"], checksum


class RefillBroker:
    """Two initially prepared items, then automatic fixture replenishment."""

    def __init__(self):
        self.items = [1, 2]
        self.claims = {}
        self.refills = 0

    def ensure(self, claim):
        if claim.claim_id not in self.claims:
            if not self.items:
                self.refills += 1
                self.items.append(2 + self.refills)
            ordinal = self.items.pop(0)
            content = {"input": ordinal, "density": "low"}
            candidate = {"format": claim.format, "item_id": str(uuid4()), "copy": {
                "title": f"Reviewed entry {ordinal}", "caption": f"Fixture series\nEntry {ordinal}\nFixture collection",
                "language": "en",
            }}
            candidate.update({"selection": recurring._json(claim.selection)} if claim.selection else {"arguments": content})
            record = recurring.RecurringReceipt(claim_id=claim.claim_id, claim_sha256=fingerprint(recurring._json(claim)),
                receipt_id=uuid4(), verification_receipt_sha256=fingerprint([claim.source.authority_scope_id, ordinal]),
                valid_until=claim.scheduled_for + timedelta(minutes=1), item=candidate)
            self.claims[claim.claim_id] = record

    def read(self, claim):
        return self.claims.get(claim.claim_id)


@pytest.fixture
def configured(hosted, monkeypatch):
    def create(count, *, photo_ingress_scope=None, disclosure="Fixture series"):
        tenant, task, _, _, _, _, _ = _source(count)
        due = (datetime.now(UTC) + timedelta(minutes=10)).replace(second=0, microsecond=0)
        due += timedelta(minutes=(-due.minute) % 5)
        client = TestClient(app)
        url = f"/internal/service/agent/tasks/{task}/ready-buffer"
        body = _settings(count)
        body["managed_output"]["disclosure_by_language"] = {"en": disclosure}
        recurring_source = {"installation_id": str(uuid4()), "installation_revision": 5, "tool": "next_editorial_input",
            "tool_fingerprint": "1" * 64, "input_schema_sha256": "2" * 64, "output_schema_sha256": "3" * 64,
            "authority_scope_id": "fixture-reviewed-input", "authority_revision": 3}
        if photo_ingress_scope is not None:
            recurring_source["photo_ingress_scope_sha256"] = photo_ingress_scope
        owner_source_task = catalogue_id = None
        with SESSION_LOCAL() as db:
            task_row = db.get(AgentTaskOrm, task)
            task_row.next_run_at = due
            if count == 1:
                archive, catalogue_id = material_source(db, tenant, task_row.channel_id, "objects")
                owner_source_task = archive.id
            db.commit()
        format = "native_photo" if count == 1 else "native_album"
        producer = {"scope_ids": ["fixture"], "format": format, "languages": ["en"], "recurring_input_source": recurring_source}
        if count == 1:
            producer.update(kind="verified_material", source_task_id=owner_source_task, source_descriptor_ref=catalogue_id)
        else:
            producer.update(kind="registered_local_render", installation_id=str(uuid4()), installation_revision=2,
                            tool="render_view", tool_fingerprint="7" * 64)
        body["managed_output"]["producer"] = producer
        body["authority_bindings"] = [{"scope_id": "fixture", "scope_revision": 2}]
        headers = _headers(tenant)
        reviewed = client.post(url + "/policy-preview", headers=headers, json=body)
        assert reviewed.status_code == 200, reviewed.text
        preview = reviewed.json()
        producer["policy_consent"] = {"version": "managed_producer_policy.v1", "action": "approve", "request_key": str(uuid4()),
            "expected_base_sha256": preview["current_base_sha256"], "expected_scope_sha256": preview["proposed_scope_sha256"]}
        approved = client.put(url, headers=headers, json=body)
        assert approved.status_code == 200, approved.text
        return tenant, task, due, owner_source_task, catalogue_id, approved.json()["policy_consent"]
    return create


@pytest.mark.parametrize("count", [1, 2])
def test_three_scheduled_windows_share_one_recurring_source(configured, monkeypatch, count):
    tenant, task, first_due, archive_id, catalogue, consent = configured(count)
    broker = RefillBroker()
    claims = set()
    hashes = set()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr(policy, "datetime", Clock)
    for index in range(3):
        due = first_due + timedelta(minutes=5 * index)
        instant = due - timedelta(minutes=1)
        with SESSION_LOCAL() as db:
            assert policy.utc(db.get(AgentTaskOrm, task).next_run_at) == due
            if archive_id:
                jpeg = _verified_photo(db, db.get(AgentTaskOrm, archive_id), catalogue, index + 1, instant)
            else:
                jpeg = None
            db.commit()
            run_cycle(db, task, tenant, now=instant)
            db.commit()

        def reserve():
            with SESSION_LOCAL() as db:
                held = recurring.claim_preparation(db, tenant, task, now=instant)
                db.commit()
                return held

        with ThreadPoolExecutor(max_workers=2) as workers:
            versions = list(workers.map(lambda _: reserve(), range(2)))
        assert sorted(started for _, started in versions) == [False, True]
        claim = versions[0][0]
        assert claim == versions[1][0] and claim.consent_id == UUID(consent["consent_id"])
        assert claim.claim_id not in claims
        claims.add(claim.claim_id)
        assert "asset_ref" not in json.dumps(recurring._json(claim))
        with SESSION_LOCAL() as db:
            with pytest.raises(ValidationError) as pending:
                policy.pin_preparation(db, tenant, task, now=instant)
            assert pending.value.code == "READY_BUFFER_PRODUCTION_PENDING"
            db.rollback()
        assert broker.read(claim) is None
        broker.ensure(claim)  # Deliberately discard the first acknowledgement.
        assert reserve() == (claim, False)
        receipt = broker.read(claim)
        assert receipt is not None
        with SESSION_LOCAL() as db:
            binding = recurring.accept_verified_receipt(db, tenant, task, receipt, now=instant)
            db.commit()
        with SESSION_LOCAL() as db:
            assert recurring.accept_verified_receipt(db, tenant, task, receipt, now=instant) == binding
            command = policy.pin_preparation(db, tenant, task, now=instant)
            db.commit()
            release = db.get(ReadyReleaseOrm, str(claim.release_id))
            context = policy._bound_context(release)
            assert context.recurring_input == binding
            assert context.output_copy == receipt.item.output_copy
            assert policy._input_digest(context) not in hashes
            hashes.add(policy._input_digest(context))
            if jpeg:
                frame, = context.material_selection.frames
                assert (str(frame.asset_id), frame.sha256) == jpeg
                assert context.output_copy.title != f"Catalogue entry {index + 1}"
                asset_ids = [jpeg[0]]
            else:
                assert context.occurrence_input.arguments == receipt.item.arguments
                asset_ids = [store_media_asset(db, tenant_id=tenant, data=_frame(color, "png"),
                    content_type="image/png", commit=False)["media_asset_id"]
                    for color in [f"0x{20 + index:02x}4455", f"0x{40 + index:02x}4455"]]
                db.commit()
            material_claim_id = uuid5(NAMESPACE_URL, f"postbridge:managed-producer:{tenant}:{task}:{due.isoformat()}")
            material = policy.wire.Materialization(claim_id=material_claim_id, release_id=claim.release_id,
                scheduled_for=due, policy_hash=command["policy_hash"], consent_id=claim.consent_id,
                policy_revision=claim.policy_revision, artifact_sha256=fingerprint(["fixture-artifact", index]),
                verified_file_set_sha256=fingerprint(asset_ids), input_sha256=binding.input_sha256,
                copy=receipt.item.output_copy, ordered_asset_ids=asset_ids)
            recorded = policy.materialize(db, tenant, task, material)
            db.commit()
        with SESSION_LOCAL() as db:
            assert policy.read_materialization(db, tenant, task, str(material_claim_id)) == recorded
            assert policy.materialize(db, tenant, task, material) == recorded
            assert db.scalar(select(PublicationTargetOrm.id)) is None
        # The local seam never synthesizes the final Hosted proof. The actual
        # scheduled attempt advances the ordinary clock without creating a target.
        instant = due
        assert not _due(tenant, task, due, monkeypatch).get("publication_target_id")
    assert len(broker.claims) == 3 and broker.refills == 1
    assert len(claims) == len(hashes) == 3


@pytest.mark.parametrize("fault", ["wrong_selection", "wrong_claim", "copy", "expired", "revoked", "duplicate_item", "duplicate_data"])
def test_recurring_receipt_rejects_unsafe_replacements(configured, monkeypatch, fault):
    count = 1 if fault == "wrong_selection" else 2
    tenant, task, due, archive_id, catalogue, _ = configured(count)
    now = due - timedelta(minutes=1)
    broker = RefillBroker()

    def claim_at(start, ordinal):
        with SESSION_LOCAL() as db:
            if archive_id:
                _verified_photo(db, db.get(AgentTaskOrm, archive_id), catalogue, ordinal, start)
            db.commit()
            run_cycle(db, task, tenant, now=start)
            db.commit()
            claim, fresh = recurring.claim_preparation(db, tenant, task, now=start)
            assert fresh
            db.commit()
            return claim

    claim = claim_at(now, 1)
    broker.ensure(claim)
    receipt = broker.read(claim)
    if fault == "wrong_selection":
        replaced = receipt.item.selection.model_copy(update={"asset_id": uuid4()})
        receipt = receipt.model_copy(update={"item": receipt.item.model_copy(update={"selection": replaced})})
    elif fault == "wrong_claim":
        receipt = receipt.model_copy(update={"claim_id": uuid4()})
    elif fault == "copy":
        changed = receipt.item.output_copy.model_copy(update={"caption": "No configured disclosure"})
        receipt = receipt.model_copy(update={"item": receipt.item.model_copy(update={"output_copy": changed})})
    elif fault == "expired":
        receipt = receipt.model_copy(update={"valid_until": now})
    elif fault == "revoked":
        with SESSION_LOCAL() as db:
            task_row = db.get(AgentTaskOrm, task)
            revoke = policy.wire.ApprovalChange(action="revoke", version=policy.wire.VERSION,
                request_key=uuid4(), expected_base_sha256=policy._base(db, task_row, lock=True))
            policy.owner_update(db, tenant, task, "owner", revoke.model_dump(mode="json"), None, None, revoke)
            db.commit()
    elif fault.startswith("duplicate"):
        with SESSION_LOCAL() as db:
            recurring.accept_verified_receipt(db, tenant, task, receipt, now=now)
            db.commit()
        _due(tenant, task, due, monkeypatch)
        now = due + timedelta(minutes=4)
        successor = claim_at(now, 2)
        broker.ensure(successor)
        later = broker.read(successor)
        update = {"item_id": receipt.item.item_id} if fault == "duplicate_item" else {"arguments": receipt.item.arguments}
        receipt = later.model_copy(update={"item": later.item.model_copy(update=update)})
        claim = successor
    with SESSION_LOCAL() as db:
        with pytest.raises(ValidationError):
            recurring.accept_verified_receipt(db, tenant, task, receipt, now=now)
        db.rollback()
        assert db.get(ReadyReleaseOrm, str(claim.release_id)).issue[recurring.STATE].get("receipt") is None
        assert db.scalar(select(PublicationTargetOrm.id)) is None


def test_accepted_recurring_receipt_expires_before_draft_creation(configured, monkeypatch):
    tenant, task, due, _, _, _ = configured(2)
    instant = due - timedelta(minutes=1)
    broker = RefillBroker()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr(policy, "datetime", Clock)
    with SESSION_LOCAL() as db:
        run_cycle(db, task, tenant, now=instant)
        db.commit()
        claim, _ = recurring.claim_preparation(db, tenant, task, now=instant)
        db.commit()
        broker.ensure(claim)
        receipt = broker.read(claim).model_copy(update={"valid_until": instant + timedelta(seconds=1)})
        binding = recurring.accept_verified_receipt(db, tenant, task, receipt, now=instant)
        policy.pin_preparation(db, tenant, task, now=instant)
        db.commit()

    instant += timedelta(seconds=2)
    material_claim = uuid5(NAMESPACE_URL, f"postbridge:managed-producer:{tenant}:{task}:{due.isoformat()}")
    materialize = policy.wire.Materialization(claim_id=material_claim, release_id=claim.release_id,
        scheduled_for=due, policy_hash=claim.policy_hash, consent_id=claim.consent_id, policy_revision=claim.policy_revision,
        artifact_sha256="1" * 64, verified_file_set_sha256="2" * 64, input_sha256=binding.input_sha256,
        copy=receipt.item.output_copy, ordered_asset_ids=[uuid4(), uuid4()])
    with SESSION_LOCAL() as db:
        with pytest.raises(ValidationError) as expired:
            policy.materialize(db, tenant, task, materialize)
        assert expired.value.code == "READY_BUFFER_DEADLINE_MISSED"
        db.rollback()
        assert db.get(AgentRunOrm, str(material_claim)) is None
