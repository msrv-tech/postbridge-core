"""Private slot-bound handoff of the exact reviewed recurring photo."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, ValidationError as InvalidWire, model_validator

from postbridge.infrastructure.media_storage import read_media_object
from postbridge.models.domain import AgentRunOrm, MaterialSelectionOrm, MediaAssetOrm
from postbridge.services import managed_output_policy as policy, managed_policy_contract as wire
from postbridge.services.material_selections import SOURCE_GRAPH
from postbridge.services.verified_materials import is_verified
from postbridge.services.video_publication import fingerprint

KEY = "photo_ingress"
VERSION = "managed_photo_ingress.v1"


class PhotoEvidence(wire.Model):
    canonical_record: Annotated[str, Field(min_length=12, max_length=600)]
    file_ref: Annotated[str, Field(min_length=1, max_length=180)]
    title: Annotated[str, Field(min_length=1, max_length=240)]
    credit: Annotated[str, Field(min_length=1, max_length=180)]
    license_url: Annotated[str, Field(min_length=12, max_length=240)]
    rights_url: Annotated[str, Field(min_length=12, max_length=600)]
    evidence_sha256: wire.Digest


class PhotoIngressEntry(wire.Model):
    version: Literal["managed_photo_ingress.v1"] = VERSION
    entry_id: UUID
    claim_sha256: wire.Digest
    scheduled_for: AwareDatetime
    policy_scope_sha256: wire.Digest
    policy_revision: wire.Revision
    supplier_scope_sha256: wire.Digest
    selection_id: UUID
    selection_sha256: wire.Digest
    source_revision: wire.Digest
    file_sha256: wire.Digest
    byte_size: Annotated[int, Field(gt=0, le=10 * 1024 * 1024, strict=True)]
    evidence: PhotoEvidence
    created_at: AwareDatetime
    intake_deadline_at: AwareDatetime

    @model_validator(mode="after")
    def check_window(self):
        if (self.scheduled_for.utcoffset() != timedelta(0) or self.scheduled_for.second or self.scheduled_for.microsecond
                or not self.created_at < self.intake_deadline_at <= self.scheduled_for):
            raise ValueError("Bind the current UTC slot and its open intake window")
        return self


class EntryRequest(wire.Model):
    claim_sha256: wire.Digest
    entry_id: UUID
    entry_sha256: wire.Digest


class OfferRequest(EntryRequest):
    tenant_id: UUID
    task_id: UUID
    claim_id: UUID
    op: Literal["offer", "read"]


class PhotoIngressAck(wire.Model):
    entry_id: UUID
    entry_sha256: wire.Digest
    supplier_scope_sha256: wire.Digest
    scheduled_for: AwareDatetime
    selection_sha256: wire.Digest
    file_sha256: wire.Digest
    item_id: UUID
    copy_sha256: wire.Digest
    rights_proof_sha256: wire.Digest
    committed_at: AwareDatetime


class PhotoIngressResult(wire.Model):
    state: Literal["acknowledged", "pending", "unknown", "empty", "revoked", "expired", "rejected"]
    ack: PhotoIngressAck | None = None

    @model_validator(mode="after")
    def check_ack(self):
        if (self.state == "acknowledged") != (self.ack is not None):
            raise ValueError("Only acknowledged entries carry a receipt")
        return self


def document(model):
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


def _verified_frame(db, claim, material):
    """Read the exact completed selection and its own private file grant."""
    selection = db.get(MaterialSelectionOrm, str(claim.selection.selection_id), populate_existing=True)
    run = db.get(AgentRunOrm, str(claim.selection.selection_id), populate_existing=True)
    tenant = str(claim.tenant_id)
    valid = (selection and run and selection.tenant_id == tenant == run.tenant_id
             and selection.source_task_id == run.agent_task_id == material["source_task_id"]
             and run.graph_name == SOURCE_GRAPH and run.status == "completed" and run.trigger_type == "scheduled")
    policy._require(valid, "MATERIALS_CHANGED", "The scheduled photo selection is unavailable")
    snapshot = selection.snapshot
    frames = snapshot.get("frames", [])
    policy._require(snapshot.get("version") == selection.id and snapshot.get("source_revision") == claim.selection.source_revision
                    and snapshot.get("provider") == material["source_id"] and is_verified(snapshot) and len(frames) == 1,
                    "MATERIALS_CHANGED", "The scheduled photo evidence has changed")
    frame, = frames
    bound, = material["frames"]
    evidence = frame.get("verified_evidence") or {}
    rights = evidence.get("rights") or {}
    grants = json.loads(run.trace_json or "{}").get("private_material_asset_binding") or {}
    grant = grants.get(bound["file_ref"]) or {}
    asset = db.get(MediaAssetOrm, str(claim.selection.asset_id), populate_existing=True)
    policy._require(
        asset and asset.tenant_id == tenant and asset.content_type == bound["content_type"] == "image/jpeg"
        and asset.byte_size == bound["byte_size"] and frame.get("asset_id") == str(claim.selection.asset_id)
        and frame.get("sha256") == claim.selection.file_sha256 == bound["sha256"]
        and frame.get("reference") == bound["file_ref"] and evidence.get("record_ref") == bound["record_ref"]
        and grant.get("probe_id") == bound["probe_id"] and grant.get("asset_ref") == bound["asset_ref"]
        and isinstance(grant.get("deadline_at_ms"), int) and rights.get("value") == frame.get("license")
        and (rights.get("url") or "")[:240] == frame.get("rights_evidence"),
        "MATERIALS_CHANGED", "The approved JPEG or its rights evidence has changed",
    )
    try:
        reviewed = PhotoEvidence(canonical_record=frame.get("record_url"), title=frame.get("title"),
            file_ref=evidence.get("file_id"), credit=frame.get("credit"), license_url=frame.get("license"),
            rights_url=rights.get("url"), evidence_sha256=fingerprint(evidence))
    except InvalidWire:
        raise policy.buffer._error("MATERIALS_CHANGED", "The approved photo evidence is incomplete") from None
    return reviewed, asset, datetime.fromtimestamp(grant["deadline_at_ms"] / 1000, UTC)


def create_entry(db, claim, material, *, now):
    evidence, asset, proof_until = _verified_frame(db, claim, material)
    intake_deadline = min(claim.scheduled_for, claim.deadline_at, proof_until)
    policy._require(now < intake_deadline, "DEADLINE_MISSED", "The selected photo intake window has closed")
    scope = claim.source.photo_ingress_scope_sha256
    selected = claim.selection
    return PhotoIngressEntry(entry_id=policy._id(VERSION, str(claim.release_id), claim.policy_revision, selected.file_sha256, scope),
        claim_sha256=fingerprint(document(claim)), scheduled_for=claim.scheduled_for, policy_scope_sha256=claim.scope_sha256,
        policy_revision=claim.policy_revision, supplier_scope_sha256=scope, selection_id=selected.selection_id,
        selection_sha256=selected.selection_sha256, source_revision=selected.source_revision, file_sha256=selected.file_sha256,
        byte_size=asset.byte_size, evidence=evidence, created_at=now, intake_deadline_at=intake_deadline)


def read_entry(db, tenant, task_id, claim_id, body, *, jpeg=False):
    from postbridge.services.managed_recurring_input import PhotoIngressReadback, _authorized_context

    def current():
        _, issue, claim, context = _authorized_context(db, tenant, task_id, claim_id, body.claim_sha256)
        entry = _entry(issue)
        policy._require(issue[KEY].get("offered") and entry.entry_id == body.entry_id and fingerprint(document(entry)) == body.entry_sha256,
                        "ISSUE_CHANGED", "The committed photo entry differs")
        policy._require(datetime.now(UTC) < entry.intake_deadline_at, "DEADLINE_MISSED", "The photo intake window has closed")
        evidence, asset, proof_until = _verified_frame(db, claim, context["material_selection"])
        policy._require(evidence == entry.evidence and asset.byte_size == entry.byte_size
                        and entry.intake_deadline_at <= proof_until,
                        "MATERIALS_CHANGED", "The selected JPEG evidence changed before intake")
        return entry, asset.object_key, context

    entry, key, context = current()
    if not jpeg:
        return document(PhotoIngressReadback(**context, entry=entry))
    db.rollback()
    try:
        data = read_media_object(key, max_bytes=entry.byte_size)
    except (OSError, RuntimeError, ValueError):
        raise policy.buffer._error("MATERIALS_CHANGED", "The approved JPEG is unavailable") from None
    policy._require(len(data) == entry.byte_size and sha256(data).hexdigest() == entry.file_sha256,
                    "MATERIALS_CHANGED", "The approved JPEG bytes have changed")
    current_entry, current_key, _ = current()
    policy._require(entry == current_entry and key == current_key, "ISSUE_CHANGED", "The selected JPEG changed during intake")
    return data, entry.file_sha256


def _entry(issue):
    policy._require(issue and issue.get(KEY), "PRODUCTION_PENDING", "No current committed photo ingress")
    return PhotoIngressEntry.model_validate(issue[KEY]["entry"])


def _matches(ack, entry):
    return (ack.entry_id == entry.entry_id and ack.entry_sha256 == fingerprint(document(entry))
            and ack.supplier_scope_sha256 == entry.supplier_scope_sha256 and ack.scheduled_for == entry.scheduled_for
            and ack.selection_sha256 == entry.selection_sha256 and ack.file_sha256 == entry.file_sha256
            and entry.created_at <= ack.committed_at < entry.intake_deadline_at)


def check_source_ack(state):
    entry = _entry(state)
    ingress = state[KEY]
    policy._require(ingress.get("ack") and ingress.get("source_started"), "PRODUCTION_PENDING",
                    "The committed photo entry has no accepted acknowledgement")
    ack = PhotoIngressAck.model_validate(ingress["ack"])
    policy._require(_matches(ack, entry), "ISSUE_CHANGED", "The committed photo ingress acknowledgement changed")
    return ack


def _current_state(db, claim, *, now):
    from postbridge.services.managed_recurring_input import STATE

    _, slot, _, _, _, _ = policy._preparation_scope(db, str(claim.tenant_id), str(claim.task_id), now=now)
    state = slot.issue.get(STATE)
    policy._require(state and state["claim"] == document(claim), "ISSUE_CHANGED", "The current recurring input claim changed")
    entry = _entry(state)
    evidence, asset, proof_until = _verified_frame(db, claim, state["material"])
    policy._require(evidence == entry.evidence and asset.byte_size == entry.byte_size and entry.intake_deadline_at <= proof_until,
                    "MATERIALS_CHANGED", "The selected JPEG evidence changed before source admission")
    return slot, state, entry


def _save(slot, state, **changes):
    from postbridge.services.managed_recurring_input import STATE

    slot.issue = {**slot.issue, STATE: {**state, KEY: {**state[KEY], **changes}}}


def start_offer(db, claim, *, now):
    """Reserve the sole outbound offer before connecting to Hosted."""
    slot, state, entry = _current_state(db, claim, now=now)
    ingress = state[KEY]
    if ingress.get("ack"):
        return None
    policy._require(now < entry.intake_deadline_at, "DEADLINE_MISSED", "The photo intake window has closed")
    op = "read" if ingress.get("offered") else "offer"
    if op == "offer":
        _save(slot, state, offered=True)
    return OfferRequest(tenant_id=claim.tenant_id, task_id=claim.task_id, claim_id=claim.claim_id,
        claim_sha256=entry.claim_sha256, entry_id=entry.entry_id, entry_sha256=fingerprint(document(entry)), op=op)


def start_source(db, claim, ack=None, *, now):
    """Accept an exact immutable ACK and reserve the R5 source attempt atomically."""
    slot, state, entry = _current_state(db, claim, now=now)
    ingress = state[KEY]
    prior = ingress.get("ack")
    if prior:
        policy._require(ack is None or document(ack) == prior, "ISSUE_CHANGED", "The photo acknowledgement cannot be replaced")
        check_source_ack(state)
        return False

    policy._require(now < entry.intake_deadline_at, "DEADLINE_MISSED", "The photo intake window has closed")
    policy._require(ingress.get("offered") and ack is not None, "PRODUCTION_PENDING",
                    "The reviewed worker has not acknowledged the committed photo entry")
    policy._require(_matches(ack, entry), "MATERIALS_CHANGED", "The worker acknowledged a different photo or occurrence")
    _save(slot, state, ack=document(ack), source_started=True)
    return True
