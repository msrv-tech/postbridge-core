"""Versioned owner and service wire for policy-owned editorial preparations."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

VERSION = "managed_producer_policy.v1"
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Revision = Annotated[int, Field(ge=1, strict=True)]
RouteID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
ActorID = Annotated[str, Field(min_length=1, max_length=128)]
Locale = Annotated[str, Field(min_length=2, max_length=36, pattern=r"^[A-Za-z0-9-]+$")]
ScopeID = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
NativeFormat = Literal["native_photo", "native_album"]
MediaType = Literal["image/jpeg", "image/png"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ApprovalChange(Model):
    version: Literal["managed_producer_policy.v1"]
    action: Literal["approve", "revoke"]
    expected_base_sha256: Digest
    expected_scope_sha256: Digest | None = None
    request_key: UUID

    @model_validator(mode="after")
    def check_scope(self):
        if (self.action == "approve") != (self.expected_scope_sha256 is not None):
            raise ValueError("Approval binds the proposed scope; revoke binds the existing base")
        return self


class Limits(Model):
    max_metered_actions_per_slot: Annotated[int, Field(ge=0, le=1, strict=True)] = 0
    hard_max_gt_per_slot: Annotated[int, Field(ge=1, strict=True)] | None = None


class ManagedProducerIdentity(Model):
    installation_id: UUID
    installation_revision: Revision
    tool: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
    tool_fingerprint: Digest


class RecurringInputSource(ManagedProducerIdentity):
    input_schema_sha256: Digest
    output_schema_sha256: Digest
    authority_scope_id: ScopeID
    authority_revision: Revision
    photo_ingress_scope_sha256: Digest | None = None


class ProducerPolicy(Model):
    scope_ids: Annotated[list[ScopeID], Field(min_length=1, max_length=8)]
    languages: Annotated[list[Locale], Field(min_length=1, max_length=4)]
    format: NativeFormat
    valid_until: AwareDatetime | None = None
    limits: Limits = Field(default_factory=Limits)
    policy_consent: ApprovalChange | None = None
    recurring_input_source: RecurringInputSource | None = None

    @model_validator(mode="after")
    def distinct(self):
        if len(set(self.scope_ids)) != len(self.scope_ids) or len(set(self.languages)) != len(self.languages):
            raise ValueError("Use distinct authority scopes and locales")
        if self.recurring_input_source and self.recurring_input_source.photo_ingress_scope_sha256 and self.format != "native_photo":
            raise ValueError("A photo ingress scope requires native_photo")
        return self


class VerifiedMaterial(ProducerPolicy):
    kind: Literal["verified_material"]
    source_task_id: UUID
    source_descriptor_ref: ScopeID


class OutputCopy(Model):
    title: Annotated[str, Field(min_length=1, max_length=512)]
    caption: Annotated[str, Field(min_length=1, max_length=4000)]
    language: Locale


class InventoryItem(Model):
    input_id: UUID
    arguments: dict
    output_copy: OutputCopy = Field(alias="copy")


class OccurrenceInput(Model):
    input_id: UUID
    source_id: UUID
    source_revision: Revision
    arguments: dict
    input_sha256: Digest


class RegisteredLocalRender(ProducerPolicy, ManagedProducerIdentity):
    kind: Literal["registered_local_render"]
    arguments: dict | None = None
    input_inventory: Annotated[list[InventoryItem], Field(min_length=1, max_length=12)] | None = None

    @model_validator(mode="after")
    def select_input_source(self):
        choices = (self.arguments, self.input_inventory, self.recurring_input_source)
        if sum(choice is not None for choice in choices) != 1:
            raise ValueError("Choose one fixed input, reviewed inventory or recurring source")
        if self.input_inventory and len({item.input_id for item in self.input_inventory}) != len(self.input_inventory):
            raise ValueError("Inventory entries need distinct identifiers")
        return self


PolicyProducer = Annotated[VerifiedMaterial | RegisteredLocalRender, Field(discriminator="kind")]


class ScopeBinding(Model):
    scope_id: ScopeID
    scope_revision: Revision


class PolicyPreparation(Model):
    purpose: Literal["scheduled_policy"]
    tenant_id: UUID
    task_id: UUID
    scheduled_for: AwareDatetime
    policy_hash: Digest
    consent_id: UUID
    policy_revision: Revision


class ProofRead(PolicyPreparation):
    purpose: Literal["scheduled_policy"] = "scheduled_policy"
    release_id: UUID
    proof_id: UUID
    proof_sha256: Digest


class PolicyAdmission(PolicyPreparation):
    phase: Literal["slot_claim", "dispatch"]
    release_id: UUID
    proof_id: UUID
    proof_sha256: Digest
    bridge_id: RouteID
    input_sha256: Digest | None = None
    target_id: RouteID | None = None
    attempt_id: UUID | None = None

    @model_validator(mode="after")
    def check_attempt(self):
        if self.phase == "dispatch" and (self.target_id is None or self.attempt_id is None):
            raise ValueError("Dispatch requires the committed target and attempt")
        if self.phase == "slot_claim" and self.attempt_id is not None:
            raise ValueError("Slot claim does not authorize an attempt")
        return self


class StoredFrame(Model):
    asset_id: UUID
    sha256: Digest
    content_type: MediaType
    byte_size: Annotated[int, Field(gt=0, le=10 * 1024 * 1024, strict=True)]


class MaterialFrame(StoredFrame):
    probe_id: UUID
    asset_ref: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32,120}$")]
    file_ref: Digest
    record_ref: Digest
    scope_id: ScopeID


class MaterialSelection(Model):
    material_selection_id: UUID
    source_task_id: UUID
    source_actor_id: ActorID
    source_revision: Digest
    source_id: Annotated[str, Field(pattern=r"^mcp:[a-f0-9-]{36}$")]
    installation_revision: Revision
    search_tool: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
    search_fingerprint: Digest
    evidence_profile_id: ScopeID
    frames: Annotated[list[MaterialFrame], Field(min_length=1, max_length=8)]


class RecurringInputBinding(Model):
    claim_id: UUID
    claim_sha256: Digest
    receipt_id: UUID
    receipt_sha256: Digest
    input_sha256: Digest
    valid_until: AwareDatetime
    photo_ingress_ack_sha256: Digest | None = None


class PolicyContext(PolicyPreparation):
    release_id: UUID
    actor_user_id: ActorID
    source_channel_id: RouteID
    bridge_id: RouteID
    target_channel_id: RouteID
    deadline_at: AwareDatetime
    scope_sha256: Digest
    valid_until: AwareDatetime | None = None
    authority_bindings: Annotated[list[ScopeBinding], Field(min_length=1, max_length=8)]
    producer: PolicyProducer
    output_copy: OutputCopy = Field(alias="copy")
    editorial_policy_sha256: Digest
    min_images: Annotated[int, Field(ge=1, le=8, strict=True)]
    max_images: Annotated[int, Field(ge=1, le=8, strict=True)]
    material_selection: MaterialSelection | None = None
    occurrence_input: OccurrenceInput | None = None
    recurring_input: RecurringInputBinding | None = None
    target_id: RouteID | None = None
    attempt_id: UUID | None = None
    dispatch_state: Literal["not_sent"] | None = None

    @model_validator(mode="after")
    def check_grant(self):
        if self.producer.policy_consent is not None or self.output_copy.language not in self.producer.languages:
            raise ValueError("Use an existing canonical consent and locale")
        if self.min_images > self.max_images:
            raise ValueError("Choose ordered image limits")
        if self.producer.format == "native_photo" and (self.min_images, self.max_images) != (1, 1):
            raise ValueError("One image is required in native photo")
        if self.producer.format == "native_album" and self.min_images < 2:
            raise ValueError("A native album needs multiple images")
        if sorted(self.producer.scope_ids) != sorted(binding.scope_id for binding in self.authority_bindings):
            raise ValueError("Bind all and only the approved authority scopes")
        if bool(self.recurring_input) != bool(self.producer.recurring_input_source):
            raise ValueError("A recurring producer requires its exact source receipt")
        if self.recurring_input:
            if bool(self.recurring_input.photo_ingress_ack_sha256) != bool(self.producer.recurring_input_source.photo_ingress_scope_sha256):
                raise ValueError("The occurrence must bind its reviewed photo ingress acknowledgement")
            if self.recurring_input.valid_until > self.deadline_at:
                raise ValueError("The source receipt cannot outlive the occurrence")
            if self.producer.format == "native_album" and (
                    self.occurrence_input is None or self.occurrence_input.input_sha256 != self.recurring_input.input_sha256):
                raise ValueError("The renderer requires the exact recurring input")
            if self.producer.format == "native_photo" and self.material_selection is None:
                raise ValueError("The recurring photo requires a verified selection")
        if self.occurrence_input is not None and not (
                isinstance(self.producer, RegisteredLocalRender) and (self.producer.input_inventory or self.recurring_input)):
            raise ValueError("A render input must come from an approved input source")
        if isinstance(self.producer, RegisteredLocalRender) and self.material_selection is not None:
            raise ValueError("A renderer cannot attach a material selection")
        return self


class FileProof(StoredFrame):
    scope_id: ScopeID
    scope_revision: Revision
    provenance_kind: Literal["verified_material", "registered_local_render"]
    origin_authority: ScopeID
    origin_record_ref: str
    origin_file_ref: str
    original_sha256: Digest
    rights_receipt_ref: str
    rights_status: Literal["approved"] = "approved"
    credit: Annotated[str, Field(min_length=1, max_length=180)]
    canonical_record_url: str | None = None
    rights_url: str | None = None
    rights_pointer: str | None = None
    license_url: str | None = None
    derivation_ref: str | None = None


class Materialized(Model):
    claim_id: UUID
    content_item_id: UUID
    draft_hash: Digest
    ordered_output_set: Annotated[list[StoredFrame], Field(min_length=1, max_length=8)]
    request_sha256: Digest


class PolicyProof(Model):
    context_binding_sha256: Digest
    input_sha256: Digest | None = None
    release_id: UUID
    claim_id: UUID
    artifact_id: UUID
    artifact_sha256: Digest
    content_item_id: UUID
    draft_hash: Digest
    output_copy: OutputCopy = Field(alias="copy")
    files: Annotated[list[FileProof], Field(min_length=1, max_length=8)]


class OwnerPreview(Model):
    current_base_sha256: Digest
    proposed_scope_sha256: Digest
    normalized_scope: dict


class PolicyReceipt(Model):
    consent_id: UUID
    policy_revision: int = Field(strict=True, ge=1)
    scope_sha256: Digest
    valid_until: AwareDatetime | None


class Occurrence(Model):
    scheduled_for: AwareDatetime
    policy_hash: Digest
    consent_id: UUID
    policy_revision: int = Field(strict=True, ge=1)


class Materialization(Occurrence):
    claim_id: UUID
    release_id: UUID
    artifact_sha256: Digest
    verified_file_set_sha256: Digest
    input_sha256: Digest | None = None
    output_copy: OutputCopy = Field(alias="copy")
    ordered_asset_ids: Annotated[list[UUID], Field(min_length=1, max_length=8)]


class StageProof(Model):
    consent_id: UUID
    policy_revision: int = Field(strict=True, ge=1)
    proof_id: UUID
    proof_sha256: Digest
    artifact_sha256: Digest




class ProofResponse(Model):
    state: Literal["verified"]
    binding: PolicyProof


class SlotAdmission(PolicyAdmission):
    approved: Literal[True]


class AdmissionReceipt(SlotAdmission):
    admission_id: UUID
    not_after: AwareDatetime


class OwnerReceiptRead(Model):
    actor_user_id: ActorID
    request_key: UUID
    owner_request_sha256: Digest


class ContextRead(PolicyPreparation):
    phase: Literal["prepare", "proof_read", "slot_claim", "dispatch"]
    release_id: UUID | None = None
    proof_id: UUID | None = None
    proof_sha256: Digest | None = None
    bridge_id: RouteID | None = None
    input_sha256: Digest | None = None
    target_id: RouteID | None = None
    attempt_id: UUID | None = None

    @model_validator(mode="after")
    def phase_identity(self):
        proof = (self.release_id, self.proof_id, self.proof_sha256)
        if self.phase != "prepare" and any(value is None for value in proof):
            raise ValueError("Provide the frozen release and proof")
        if self.phase in {"slot_claim", "dispatch"} and self.bridge_id is None:
            raise ValueError("Provide the approved bridge")
        if self.phase == "dispatch" and (self.target_id is None or self.attempt_id is None):
            raise ValueError("Provide the committed target and attempt")
        if self.phase != "dispatch" and (self.target_id is not None or self.attempt_id is not None):
            raise ValueError("An attempt belongs only to dispatch")
        return self
