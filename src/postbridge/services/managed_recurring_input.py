"""Private Core claim and readback seam for a reviewed recurring producer."""

from datetime import UTC, datetime
import json
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import AwareDatetime, Field, JsonValue, model_validator
from sqlalchemy import or_, select

from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services import managed_output_policy as policy
from postbridge.services import managed_photo_ingress as ingress
from postbridge.services import managed_policy_contract as wire
from postbridge.services.topic_novelty import lock_channel
from postbridge.services.video_publication import fingerprint

STATE = "recurring_input_state"


class PhotoBinding(wire.Model):
    selection_id: UUID
    source_revision: wire.Digest
    asset_id: UUID
    file_sha256: wire.Digest
    selection_sha256: wire.Digest


class RecurringClaim(wire.PolicyPreparation):
    version: Literal["managed_recurring_input.v1"] = "managed_recurring_input.v1"
    claim_id: UUID
    release_id: UUID
    source_channel_id: wire.RouteID
    actor_user_id: wire.ActorID
    scope_sha256: wire.Digest
    source: wire.RecurringInputSource
    format: wire.NativeFormat
    deadline_at: AwareDatetime
    selection: PhotoBinding | None = None

    @model_validator(mode="after")
    def check_selection(self):
        if (self.format == "native_photo") != (self.selection is not None):
            raise ValueError("A recurring photo claim requires its exact verified selection")
        return self


class ContextRequest(wire.Model):
    claim_sha256: wire.Digest


class PhotoIngressReadback(wire.Model):
    claim: RecurringClaim
    producer: wire.PolicyProducer
    authority_bindings: Annotated[list[wire.ScopeBinding], Field(min_length=1, max_length=8)]
    material_selection: wire.MaterialSelection
    disclosure_by_language: dict[wire.Locale, str]
    entry: ingress.PhotoIngressEntry


class RenderInput(wire.Model):
    format: Literal["native_album"]
    item_id: UUID
    output_copy: wire.OutputCopy = Field(alias="copy")
    arguments: dict[str, JsonValue]


class PhotoInput(wire.Model):
    format: Literal["native_photo"]
    item_id: UUID
    output_copy: wire.OutputCopy = Field(alias="copy")
    selection: PhotoBinding


class RecurringReceipt(wire.Model):
    version: Literal["managed_recurring_input.v1"] = "managed_recurring_input.v1"
    claim_id: UUID
    claim_sha256: wire.Digest
    receipt_id: UUID
    verification_receipt_sha256: wire.Digest
    valid_until: AwareDatetime
    item: Annotated[RenderInput | PhotoInput, Field(discriminator="format")]
    photo_ingress_ack_sha256: wire.Digest | None = None


class InputResult(wire.Model):
    state: Literal["verified", "pending", "unknown", "empty", "revoked", "expired", "rejected"]
    receipt: RecurringReceipt | None = None

    @model_validator(mode="after")
    def check_receipt(self):
        if (self.state == "verified") != (self.receipt is not None):
            raise ValueError("Only verified results carry a receipt")
        return self


def _json(model):
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


def claim_preparation(db, tenant, task_id, *, now):
    """Persist the request before I/O. Repeated polls only receive the same claim."""
    task, item, consent, scope, request, deadline = policy._preparation_scope(db, tenant, task_id, now=now)
    source = scope["producer"].get("recurring_input_source")
    policy._require(source, "CONSENT_REQUIRED", "Choose a reviewed recurring input source")
    if prior := item.issue.get(STATE):
        return RecurringClaim.model_validate(prior["claim"]), False

    material = selection = None
    if scope["format"] == "native_photo":
        material, _ = policy._verified_material_input(db, task, item, scope, derive_copy=False)
        frame, = material["frames"]
        selection = PhotoBinding(selection_id=material["material_selection_id"], source_revision=material["source_revision"],
            asset_id=frame["asset_id"], file_sha256=frame["sha256"],
            selection_sha256=fingerprint(_json(wire.MaterialSelection.model_validate(material))))
    claim = RecurringClaim(**request.model_dump(), claim_id=policy._id(STATE, item.id, request.policy_hash),
        release_id=item.id, source_channel_id=task.channel_id, actor_user_id=task.created_by, scope_sha256=consent.scope_sha256,
        source=source, format=scope["format"], deadline_at=min(deadline, consent.valid_until or deadline), selection=selection)
    reserved = {"policy_material_selection_id": material["material_selection_id"]} if material else {}
    local = {"claim": _json(claim), "material": material}
    if claim.source.photo_ingress_scope_sha256:
        entry = ingress.create_entry(db, claim, material, now=now)
        local[ingress.KEY] = {"entry": _json(entry)}
    item.issue = {**item.issue, **reserved, STATE: local}
    db.flush()
    return claim, True


def _context(db, tenant, task_id, claim_id, claim_sha256, *, lock):
    now = datetime.now(UTC)
    task, item, consent, scope, request, deadline = policy._preparation_scope(db, tenant, task_id, now=now, lock=lock)
    state = item.issue.get(STATE)
    policy._require(state, "PRODUCTION_PENDING", "No current recurring input claim")
    claim = RecurringClaim.model_validate(state["claim"])
    policy._require(
        claim.claim_id == claim_id and fingerprint(_json(claim)) == claim_sha256
        and all(getattr(claim, field) == getattr(request, field) for field in wire.PolicyPreparation.model_fields)
        and claim.release_id == UUID(item.id) and claim.actor_user_id == task.created_by
        and claim.source_channel_id == task.channel_id and claim.scope_sha256 == consent.scope_sha256
        and claim.format == scope["format"] and _json(claim.source) == scope["producer"].get("recurring_input_source")
        and now < claim.deadline_at == min(deadline, consent.valid_until or deadline),
        "ISSUE_CHANGED", "The committed recurring input claim has changed",
    )
    material = state["material"]
    if claim.selection:
        policy._require(material and fingerprint(_json(wire.MaterialSelection.model_validate(material)))
                        == claim.selection.selection_sha256, "MATERIALS_CHANGED", "The committed photo proof has changed")
    return task, state, claim, {"claim": _json(claim), "producer": scope["producer"], "authority_bindings": scope["authority_bindings"],
                                "material_selection": material, "disclosure_by_language": scope["disclosure_by_language"]}


def _authorized_context(db, tenant, task_id, claim_id, claim_sha256):
    from postbridge.services.material_selections import _assert_actor, material_error

    task, _, claim, context = _context(db, tenant, task_id, claim_id, claim_sha256, lock=False)
    material = context["material_selection"]
    db.expunge(task)
    db.rollback()
    try:
        _assert_actor(task)
        if claim.source.photo_ingress_scope_sha256 and material["source_actor_id"] != task.created_by:
            _assert_actor(SimpleNamespace(tenant_id=tenant, created_by=material["source_actor_id"]))
    except httpx.HTTPError:
        raise material_error("MATERIAL_AUTH_SERVICE_UNAVAILABLE", "Workspace access could not be verified") from None
    # Authorization took place outside the database transaction. Check for local drift again.
    return _context(db, tenant, task_id, claim_id, claim_sha256, lock=True)


def read_context(db, tenant, task_id, claim_id, body):
    """Return a current committed claim only to the scoped Hosted peer."""
    _, state, claim, context = _authorized_context(db, tenant, task_id, claim_id, body.claim_sha256)
    if claim.source.photo_ingress_scope_sha256:
        context["photo_ingress_ack"] = _json(ingress.check_source_ack(state))
    return context


def accept_verified_receipt(db, tenant, task_id, receipt, *, now):
    """The caller is the authenticated Hosted peer, never MCP or an owner payload."""
    task, release, consent, scope, request, deadline = policy._preparation_scope(db, tenant, task_id, now=now)
    state = release.issue.get(STATE)
    policy._require(state is not None, "PRODUCTION_PENDING", "No current recurring input claim")
    claim = RecurringClaim.model_validate(state["claim"])
    current_source = scope["producer"].get("recurring_input_source")
    policy._require(receipt.claim_id == claim.claim_id and receipt.claim_sha256 == fingerprint(_json(claim))
        and claim.release_id == UUID(release.id) and claim.scope_sha256 == consent.scope_sha256
        and claim.policy_hash == request.policy_hash and claim.actor_user_id == task.created_by
        and current_source == _json(claim.source) and now < receipt.valid_until <= min(deadline, claim.deadline_at),
        "ISSUE_CHANGED", "Recurring input receipt is stale or outside the current claim")

    payload = _json(receipt)
    expected_ack = None
    if claim.source.photo_ingress_scope_sha256:
        ack = ingress.check_source_ack(state)
        policy._require(ack.item_id == receipt.item.item_id and ack.copy_sha256 == fingerprint(_json(receipt.item.output_copy)),
                        "MATERIALS_CHANGED", "The source result differs from the acknowledged photo and copy")
        expected_ack = fingerprint(_json(ack))
    policy._require(receipt.photo_ingress_ack_sha256 == expected_ack, "ISSUE_CHANGED", "The photo acknowledgement differs")
    if prior := state.get("receipt"):
        policy._require(prior == payload, "ISSUE_CHANGED", "The recurring input receipt cannot be replaced")
        return wire.RecurringInputBinding.model_validate(state["binding"])

    candidate = receipt.item
    policy._require(candidate.format == claim.format, "MATERIALS_CHANGED", "The recurring input format changed")
    label = scope["disclosure_by_language"].get(candidate.output_copy.language)
    policy._require(candidate.output_copy.language in scope["languages"]
        and (not scope["disclosure_by_language"] or label and candidate.output_copy.caption.partition("\n")[0] == label),
        "ISSUE_CHANGED", "Use the approved locale and exact disclosure")
    if isinstance(candidate, PhotoInput):
        policy._require(candidate.selection == claim.selection, "MATERIALS_CHANGED",
            "The reviewed caption belongs to another verified photo")
        material = wire.MaterialSelection.model_validate(state["material"])
        policy._require(fingerprint(_json(material)) == candidate.selection.selection_sha256,
            "MATERIALS_CHANGED", "The verified photo provenance changed")
        data_sha256 = candidate.selection.file_sha256
    else:
        try:
            canonical_arguments = json.dumps(candidate.arguments, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            raise policy.buffer._error("MATERIALS_CHANGED", "Use finite typed renderer arguments") from None
        data_sha256 = fingerprint(json.loads(canonical_arguments))

    item_key = fingerprint([str(claim.source.installation_id), claim.source.tool, str(candidate.item_id)])
    lock_channel(db, tenant, task.channel_id)
    row = ReadyReleaseOrm.issue[STATE]
    duplicates = db.scalar(select(ReadyReleaseOrm.id).join(ReadyReleaseBufferOrm).where(
        ReadyReleaseBufferOrm.tenant_id == tenant, ReadyReleaseBufferOrm.channel_id == task.channel_id,
        ReadyReleaseOrm.id != release.id,
        or_(row["item_key"].as_string() == item_key, row["data_sha256"].as_string() == data_sha256)).limit(1))
    policy._require(duplicates is None, "MATERIALS_CHANGED", "The recurring input or its material was already used")

    binding = wire.RecurringInputBinding(claim_id=claim.claim_id, claim_sha256=receipt.claim_sha256,
        receipt_id=receipt.receipt_id, receipt_sha256=fingerprint(payload), input_sha256=fingerprint([receipt.claim_sha256, _json(candidate)]),
        valid_until=receipt.valid_until, photo_ingress_ack_sha256=expected_ack)
    release.issue = {**release.issue, STATE: {**state, "receipt": payload, "binding": _json(binding),
        "item_key": item_key, "data_sha256": data_sha256}}
    db.flush()
    return binding


def resolved_input(release, *, now):
    state = release.issue.get(STATE) or {}
    policy._require(state.get("receipt"), "PRODUCTION_PENDING", "No verified recurring input receipt")
    receipt = RecurringReceipt.model_validate(state["receipt"])
    binding = wire.RecurringInputBinding.model_validate(state["binding"])
    policy._require(now < binding.valid_until and fingerprint(_json(receipt)) == binding.receipt_sha256,
        "DEADLINE_MISSED", "The verified recurring input receipt is unavailable")
    chosen = None
    if isinstance(receipt.item, RenderInput):
        claim = RecurringClaim.model_validate(state["claim"])
        chosen = _json(wire.OccurrenceInput(input_id=receipt.item.item_id, source_id=claim.source.installation_id,
            source_revision=claim.source.installation_revision, arguments=receipt.item.arguments,
            input_sha256=binding.input_sha256))
    return chosen, state["material"], _json(receipt.item.output_copy), binding
