"""Bounded preparation and one durable claim per approved schedule slot."""

from datetime import UTC, datetime
from itertools import islice
import json
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError, ValidationError
from postbridge.models.domain import AgentRunOrm, AgentTaskOrm, ChannelOrm, MediaAssetOrm, VideoAgentExecutionOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services.video_publication import fingerprint


class SourceProbe(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)
    source_id: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1, max_length=300)


class ReadyBufferSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    horizon: int = Field(ge=1, le=12)
    max_attempts: int = Field(ge=1, le=24)
    sources: list[SourceProbe] = Field(min_length=1, max_length=24)
    material_source_task_id: UUID | None = None
    generate_image: bool = False
    editorial_language: Literal["ru", "en"] = "en"


class PreparedVideoSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_mode: Literal["prepared_video"]
    horizon: int = Field(ge=1, le=12, strict=True)


class StandingOutputApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, str_strip_whitespace=True)

    rights_and_attribution_confirmed: Literal[True]
    scheduled_for: AwareDatetime = Field(strict=False)
    title: str = Field(min_length=1, max_length=512)
    caption: str = Field(min_length=1, max_length=4000)
    language: str = Field(min_length=1, max_length=36)
    artifact_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    file_sha256: list[Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]] = Field(min_length=1, max_length=8)

    @field_validator("rights_and_attribution_confirmed", mode="before")
    @classmethod
    def explicit_rights(cls, value):
        if value is not True:
            raise ValueError("Explicitly confirm the rights and attribution of the exact output")
        return value


class ManagedProducerScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    installation_id: UUID
    installation_revision: int = Field(strict=True, ge=1)
    tool: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    tool_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    arguments: dict
    standing_approval: StandingOutputApproval | None = None


class ManagedOutputPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_images: int = Field(default=1, ge=1, strict=True)
    max_images: int = Field(ge=1, strict=True)
    disclosure_by_language: dict[str, Annotated[str, Field(
        min_length=1, max_length=120, pattern=r"^[^\r\n]+$")]] = Field(default_factory=dict)

    producer: ManagedProducerScope | None = None

    @field_validator("disclosure_by_language")
    @classmethod
    def resolved_disclosures(cls, labels):
        from postbridge.i18n.service import get_i18n

        normalized = {}
        for language, label in labels.items():
            locale = get_i18n().resolve_locale(explicit=language)
            if locale.source != "explicit" or locale.locale in normalized or label != label.strip():
                raise ValueError("Choose distinct supported locales and nonempty disclosure labels")
            normalized[locale.locale] = label
        return normalized

    @model_validator(mode="after")
    def ordered_limits(self):
        if self.min_images > self.max_images:
            raise ValueError("The minimum number of images exceeds the maximum")
        approval = self.producer.standing_approval if self.producer else None
        if approval:
            from postbridge.i18n.service import get_i18n

            locale = get_i18n().resolve_locale(explicit=approval.language)
            label = self.disclosure_by_language.get(approval.language)
            if locale.source != "explicit" or locale.locale != approval.language:
                raise ValueError("Choose a supported canonical language for the approved output")
            if self.disclosure_by_language and (not label or approval.caption.partition("\n")[0] != label):
                raise ValueError("Include the configured disclosure in the approved caption")
            if (not self.min_images <= len(approval.file_sha256) <= self.max_images
                    or len(set(approval.file_sha256)) != len(approval.file_sha256)):
                raise ValueError("Approve the exact ordered files within the configured image count")
        return self


class AlbumWriterTransition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_next_slot: AwareDatetime
    paused_predecessors: list[UUID] = Field(max_length=32)


class EditorialOutputWithdrawal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replacement_scene_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    expected_caption_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class EditorialOutputTransition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_policy_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_next_slot: AwareDatetime
    retain_through: AwareDatetime
    withdrawal: EditorialOutputWithdrawal | None = None


class PreparedEditorialSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_mode: Literal["prepared_editorial"]
    horizon: int = Field(ge=1, le=1, strict=True)
    lead_minutes: int = Field(ge=5, le=1440, strict=True)
    expected_fiction_review_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    managed_output: ManagedOutputPolicy | None = None
    transition: EditorialOutputTransition | None = None
    album_transition: AlbumWriterTransition | None = None


class VerifiedMaterials(BaseModel):
    """Output of the authorized source verifier, never request JSON from an editor."""

    model_config = ConfigDict(extra="forbid")
    asset_ids: list[UUID] = Field(min_length=1, max_length=8)
    evidence_id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class ReleaseSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    opens_at: AwareDatetime
    slot_at: AwareDatetime
    deadline_at: AwareDatetime


def _error(code, message):
    return ValidationError(code=f"READY_BUFFER_{code}", message=message)


def _task(session, tenant_id, task_id, *, lock):
    stmt = select(AgentTaskOrm).where(AgentTaskOrm.tenant_id == tenant_id, AgentTaskOrm.id == task_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    task = session.scalar(stmt)
    if task is None:
        raise _error("NOT_FOUND", "Schedule not found")
    return task


def _buffer(session, task, *, refresh=True):
    row = session.get(ReadyReleaseBufferOrm, task.id, populate_existing=refresh)
    if row and row.active and row.tenant_id == task.tenant_id and row.channel_id == task.channel_id:
        return row
    return None


def configure(session: Session, tenant_id: str, task_id: str, settings: ReadyBufferSettings | PreparedVideoSettings | PreparedEditorialSettings):
    """Enable only after the schedule owner and existing source policy have been validated."""
    task = _task(session, tenant_id, task_id, lock=True)
    channel = session.get(ChannelOrm, task.channel_id)
    if not task.created_by or not task.schedule_cron or not channel or channel.tenant_id != tenant_id:
        raise _error("CONSENT_REQUIRED", "Choose an authorized workspace schedule")
    row = session.get(ReadyReleaseBufferOrm, task.id)
    from postbridge.services.editorial_writer_transition import RECEIPT

    payload = settings.model_dump(mode="json", exclude={"transition", "album_transition"})
    if row and RECEIPT in row.settings:
        payload[RECEIPT] = row.settings[RECEIPT]
    if isinstance(settings, PreparedEditorialSettings):
        if settings.expected_fiction_review_hash is None:
            payload.pop("expected_fiction_review_hash")
        if settings.managed_output is None:
            payload.pop("managed_output")
        elif settings.managed_output.producer is None:
            payload["managed_output"].pop("producer")
        elif settings.managed_output.producer.standing_approval is None:
            payload["managed_output"]["producer"].pop("standing_approval")
    if row and row.active and row.channel_id == task.channel_id and row.settings == payload:
        return
    if row is None:
        row = ReadyReleaseBufferOrm(task_id=task.id, tenant_id=tenant_id, channel_id=task.channel_id)
        session.add(row)
    row.channel_id = task.channel_id
    row.active = True
    row.policy_epoch = str(uuid4())
    row.settings = payload
    row.last_shortage = None
    row.next_refill_at = None
    row.updated_at = datetime.now(UTC)
    session.flush()


def _policy(task, row):
    return fingerprint([task.tenant_id, task.id, task.channel_id, task.created_by, task.mode, task.autonomy_mode,
                        task.goal_text, task.editorial_instructions, json.loads(task.task_config_json or "{}"), task.schedule_cron,
                        task.timezone, row.settings, row.policy_epoch])


def _eligible(session, row, policy):
    return list(session.scalars(select(ReadyReleaseOrm).where(
        ReadyReleaseOrm.task_id == row.task_id, ReadyReleaseOrm.policy_hash == policy,
        ReadyReleaseOrm.status.in_(("materials_ready", "preparing", "ready")),
    ).order_by(ReadyReleaseOrm.created_at, ReadyReleaseOrm.id)))


def enabled(session: Session, task: AgentTaskOrm) -> bool:
    return _buffer(session, task) is not None


def configure_by_owner(session, tenant_id, task_id, actor, settings):
    if isinstance(settings, PreparedEditorialSettings) and settings.album_transition:
        from postbridge.services.editorial_writer_transition import apply

        return apply(session, tenant_id, task_id, actor, settings)
    if isinstance(settings, PreparedEditorialSettings) and settings.transition:
        return transition_editorial_output(session, tenant_id, task_id, actor, settings)
    task = _task(session, tenant_id, task_id, lock=True)
    if task.created_by != actor or task.status == "archived":
        raise _error("CONSENT_REQUIRED", "The current schedule owner is required")
    if settings is None:
        row = _buffer(session, task)
        if row:
            row.active = False
            session.flush()
    else:
        from postbridge.services import prepared_editorial_stock
        from postbridge.services.ready_release_refill import configured_source

        original = json.loads(task.task_config_json or "{}").get(prepared_editorial_stock.INTENT) is True
        if original and not isinstance(settings, PreparedEditorialSettings):
            raise _error("ORIGINAL_EDITORIAL_REQUIRED", "Choose the original editorial buffer for this schedule")
        if isinstance(settings, PreparedVideoSettings):
            from postbridge.services.prepared_video_stock import validate_schedule

            validate_schedule(session, task)
        elif isinstance(settings, PreparedEditorialSettings):
            from postbridge.services import editorial_fiction

            managed = settings.managed_output
            prepared_editorial_stock.validate_schedule(session, task, managed_output=managed)
            approval = managed.producer.standing_approval if managed and managed.producer else None
            if approval:
                from postbridge.services.video_schedules import utc

                if not task.next_run_at or approval.scheduled_for != utc(task.next_run_at):
                    raise _error("CONSENT_REQUIRED", "Confirm the exact next occurrence for this output")
            expected = editorial_fiction.readback(task).get("fiction_review_hash")
            if expected != settings.expected_fiction_review_hash:
                raise editorial_fiction.failure("REVIEW_REQUIRED", "Review the exact scenes, image and bridge")
        else:
            configured_source(session, task, settings)
        configure(session, tenant_id, task_id, settings)
    return status(session, tenant_id, task_id)


def transition_editorial_output(session, tenant_id, task_id, actor, settings):
    """Replace a retired preparation policy only between untouched occurrences."""
    from postbridge.agent.scheduling import next_run_at_from_cron
    from postbridge.models.ready_release import ReadyReleaseOutcomeOrm
    from postbridge.services import editorial_fiction, editorial_media, prepared_editorial_stock
    from postbridge.services.ready_release_outcomes import outcome_key
    from postbridge.services.video_schedules import utc

    transition = settings.transition
    managed = settings.managed_output
    if not managed or settings.expected_fiction_review_hash or bool(managed.producer) == bool(transition.withdrawal):
        raise _error("SETTINGS_REQUIRED", "Choose the reviewed producer or the exact replacement draft")
    approval = managed.producer.standing_approval if managed.producer else None
    if approval and approval.scheduled_for != transition.expected_next_slot:
        raise _error("CONSENT_REQUIRED", "Confirm the exact next occurrence for this output")

    task = _task(session, tenant_id, task_id, lock=False)
    if task.created_by != actor:
        raise _error("CONSENT_REQUIRED", "The current schedule owner is required")
    editorial_media._route(session, task, allow_paused=transition.withdrawal is not None)
    task = _task(session, tenant_id, task_id, lock=True)
    row = _buffer(session, task)
    if task.created_by != actor:
        raise _error("CONSENT_REQUIRED", "The current schedule owner is required")
    now = datetime.now(UTC)
    held = task.status == "paused" and transition.withdrawal is not None
    next_slot = (next_run_at_from_cron(task.schedule_cron, base=now, timezone=task.timezone) if held and task.schedule_cron
                 else utc(task.next_run_at) if task.next_run_at else None)
    profile = editorial_fiction.profile_for(task)
    if ((task.status != "active" and not held) or not prepared_editorial_stock.is_prepared(row)
            or row.settings.get("managed_output") or profile is None
            or _policy(task, row) != transition.expected_policy_hash
            or next_slot != transition.expected_next_slot or next_slot <= now):
        raise _error("TRANSITION_CHANGED", "Reload the current editorial policy and its next occurrence")

    retained = session.get(ReadyReleaseOutcomeOrm, outcome_key(tenant_id, task_id, transition.retain_through))
    outstanding = session.scalar(select(ReadyReleaseOutcomeOrm.id).where(
        ReadyReleaseOutcomeOrm.task_id == task_id, ReadyReleaseOutcomeOrm.tenant_id == tenant_id,
        ReadyReleaseOutcomeOrm.release_id.is_not(None),
        ReadyReleaseOutcomeOrm.state.in_(("waiting", "recovering", "verification_required"))).limit(1))
    if (not retained or retained.state != "delivered" or not retained.release_id
            or retained.evidence.get("actor_user_id") != actor or utc(retained.slot_at) >= next_slot
            or outstanding):
        raise _error("TRANSITION_NOT_DRAINED", "Wait for the retained occurrence and in-flight deliveries")
    if not editorial_fiction.retained_delivery(
            session, task, row, profile, retained.release_id, require_all=transition.withdrawal is None):
        raise _error("TRANSITION_NOT_DRAINED", "An approved scene has no confirmed delivery")
    if transition.withdrawal is None and session.scalar(select(ReadyReleaseOrm.id).where(ReadyReleaseOrm.task_id == task_id,
            ReadyReleaseOrm.material["scheduled_for"].as_string() == next_slot.isoformat()).limit(1)):
        raise _error("TRANSITION_NOT_DRAINED", "Preparation already started for the next occurrence")

    with session.begin_nested():
        if transition.withdrawal:
            editorial_fiction.withdraw_occurrence(session, task, profile, row, next_slot, managed, transition.withdrawal)
        config = json.loads(task.task_config_json)
        config.pop(editorial_fiction.KEY)
        task.task_config_json = json.dumps(config, ensure_ascii=False)
        prepared_editorial_stock.validate_schedule(
            session, task, managed_output=managed, actor_verified=True, allow_paused=held)
        session.flush()
        configure(session, tenant_id, task_id, settings)
    return status(session, tenant_id, task_id)


def _media_available(session, task, asset_ids):
    from postbridge.services.ready_release_checks import stored_asset_available

    assets = session.scalars(select(MediaAssetOrm).where(
        MediaAssetOrm.id.in_(asset_ids), MediaAssetOrm.tenant_id == task.tenant_id, MediaAssetOrm.byte_size > 0)).all()
    return len(assets) == len(asset_ids) and all(stored_asset_available(asset) for asset in assets)


def _update_status(session, row, code, *, stage, attempts, slots_missing, now):
    row.last_shortage = {"stage": stage, "code": code, "attempts": attempts, "slots_missing": slots_missing} if code else None
    row.updated_at = now
    session.flush()


def status(session: Session, tenant_id: str, task_id: str, *, include_outcome=True) -> dict:
    task = _task(session, tenant_id, task_id, lock=False)
    row = _buffer(session, task, refresh=False)
    fiction = {}
    if include_outcome:
        from postbridge.services import editorial_fiction, editorial_writer_transition

        fiction = editorial_fiction.readback(task)
        if writer := editorial_writer_transition.source(session, task):
            fiction["writer_transition_source"] = writer
    if row is None:
        return {"enabled": False, **fiction}
    policy = _policy(task, row)
    eligible = _eligible(session, row, policy) if task.status == "active" else []
    if row.settings.get("source_mode") == "prepared_editorial":
        from postbridge.services.prepared_editorial_stock import matches_slot, scheduled_for

        eligible = [item for item in eligible if matches_slot(item, scheduled_for(task))]
    from postbridge.services.editorial_writer_transition import RECEIPT

    visible_settings = {key: value for key, value in row.settings.items() if key != RECEIPT}
    result = {**fiction, "enabled": True, "horizon": row.settings["horizon"], "settings": visible_settings, "materials_ready": len(eligible),
        "preparing": sum(item.status == "preparing" for item in eligible),
        "issues_ready": sum(item.status == "ready" for item in eligible),
        "last_shortage": row.last_shortage if task.status == "active" else None, "updated_at": row.updated_at}
    if include_outcome and RECEIPT in row.settings:
        result[RECEIPT] = row.settings[RECEIPT]
    if row.settings.get("source_mode") == "prepared_editorial":
        result["materials_ready"] = result["issues_ready"]
        if fiction and row.settings.get("expected_fiction_review_hash") == fiction["fiction_review_hash"]:
            from postbridge.agent.scheduling import next_run_at_from_cron
            from postbridge.services.prepared_editorial_stock import scheduled_for

            next_slot = scheduled_for(task)
            if task.status == "paused" and task.schedule_cron:
                due = next_run_at_from_cron(task.schedule_cron, base=datetime.now(UTC), timezone=task.timezone)
                next_slot = due.isoformat() if due else None
            if next_slot:
                result["transition_source"] = {"expected_policy_hash": policy, "expected_next_slot": next_slot}
        if row.settings.get("managed_output"):
            result["awaiting_review"] = sum(
                item.status == "preparing" and item.material.get("managed_output") is True for item in eligible)
    if row.settings.get("source_mode") == "prepared_video":
        result["awaiting_review"] = sum(item.status == "preparing" and
            (run := session.get(AgentRunOrm, item.material["run_id"])) is not None
            and run.status == "awaiting_review" for item in eligible)
    if include_outcome:
        from postbridge.services.ready_release_outcomes import latest_outcome, preparation_recovery

        if outcome := latest_outcome(session, task):
            result["last_outcome"] = outcome
        withdrawn = session.scalar(select(ReadyReleaseOrm).where(
            ReadyReleaseOrm.task_id == task.id, ReadyReleaseOrm.status == "withdrawn"
        ).order_by(ReadyReleaseOrm.created_at.desc(), ReadyReleaseOrm.id).limit(1))
        if withdrawn:
            outcome = withdrawn.issue["withdrawal_outcome"]
            result["last_withdrawal"] = {field: outcome[field] for field in
                ("release_id", "scheduled_for", "state", "target_count", "caption_sha256", "file_sha256")}
        if recovery := preparation_recovery(session, task, eligible):
            result["current_recovery"] = recovery
    return result


def record_shortage(session, tenant_id, task_id, code, *, stage, now):
    task = _task(session, tenant_id, task_id, lock=True)
    row = _buffer(session, task)
    if row:
        missing = max(1, row.settings["horizon"] - status(session, tenant_id, task_id, include_outcome=False)["issues_ready"])
        _update_status(session, row, code, stage=stage, attempts=0, slots_missing=missing, now=now)


def refill(session: Session, tenant_id: str, task_id: str, lookup, *, now=None):
    """Pick only verified source results. The lookup must read existing results, never produce them."""
    now = now or datetime.now(UTC)
    task = _task(session, tenant_id, task_id, lock=True)
    row = _buffer(session, task)
    if task.status != "active" or row is None:
        return []
    settings = ReadyBufferSettings.model_validate(row.settings)
    policy = _policy(task, row)
    current = _eligible(session, row, policy)
    pending = max(0, settings.horizon - len(current))
    known = set(session.scalars(select(ReadyReleaseOrm.material_fingerprint).where(ReadyReleaseOrm.task_id == task.id)))
    selected = []
    attempts = 0
    probes = dict.fromkeys(settings.sources)
    for probe in probes:
        if not pending or attempts == settings.max_attempts:
            break
        attempts += 1
        for materials in islice(lookup(probe), settings.max_attempts):
            asset_ids = list(map(str, materials.asset_ids))
            if materials.fingerprint in known or len(set(asset_ids)) != len(asset_ids) or not _media_available(session, task, asset_ids):
                continue
            item = ReadyReleaseOrm(id=str(uuid4()), task_id=task.id, policy_hash=policy, status="materials_ready",
                                   material_fingerprint=materials.fingerprint, created_at=now,
                                   material={"probe": probe.model_dump(), **materials.model_dump(mode="json")})
            session.add(item)
            selected.append(item.id)
            known.add(materials.fingerprint)
            pending -= 1
            if not pending:
                break
    issues = sum(item.status == "ready" for item in current)
    if pending:
        _update_status(session, row, "READY_BUFFER_MATERIALS_SHORT", stage="materials", attempts=attempts,
                       slots_missing=settings.horizon - issues, now=now)
    elif issues < settings.horizon:
        # Keep a specific preflight failure until new evidence or an explicit retry changes it.
        previous = row.last_shortage or {}
        code = previous.get("code") if previous.get("stage") in {"budget", "approval"} else "READY_BUFFER_PRODUCTION_PENDING"
        _update_status(session, row, code, stage=previous.get("stage") if previous.get("stage") in {"budget", "approval"}
                       else "production", attempts=attempts, slots_missing=settings.horizon - issues, now=now)
    else:
        _update_status(session, row, None, stage="production", attempts=attempts, slots_missing=0, now=now)
    session.flush()
    return selected


def _release(session, task, row, release_id):
    item = session.get(ReadyReleaseOrm, release_id, populate_existing=True)
    if item is None or item.task_id != task.id or item.policy_hash != _policy(task, row):
        raise _error("NOT_FOUND", "Ready release not found for this schedule")
    return item


def stage_production(session: Session, tenant_id: str, task_id: str, release_id: str, preflight):
    """Preflight is the existing producer's trusted authorization and budget gate."""
    task = _task(session, tenant_id, task_id, lock=True)
    row = _buffer(session, task)
    if row is None or task.status != "active":
        return False
    item = _release(session, task, row, release_id)
    if item.status == "preparing":
        return True
    if item.status != "materials_ready":
        return False
    if not _media_available(session, task, item.material["asset_ids"]):
        item.status = "invalidated"
        _update_status(session, row, "READY_BUFFER_MATERIALS_UNAVAILABLE", stage="materials", attempts=0,
                       slots_missing=max(1, row.settings["horizon"] - status(session, tenant_id, task_id, include_outcome=False)["issues_ready"]),
                       now=datetime.now(UTC))
        return False
    try:
        # Save only the durable receipt. This function never submits external production.
        receipt = preflight(task, item.material)
    except PostbridgeError as exc:
        _update_status(session, row, exc.code, stage="budget" if "BUDGET" in exc.code else "approval", attempts=0,
                       slots_missing=max(1, row.settings["horizon"] - status(session, tenant_id, task_id, include_outcome=False)["issues_ready"]),
                       now=datetime.now(UTC))
        return False
    if receipt.get("kind") == "video":
        execution = session.get(VideoAgentExecutionOrm, receipt.get("run_id"))
        if execution is None or execution.tenant_id != task.tenant_id or execution.task_id != task.id:
            raise _error("NOT_FOUND", "Video production does not belong to this schedule")
        execution.input_snapshot = {**execution.input_snapshot, "ready_buffer_preparation": True}
    item.issue = {"production_receipt": receipt}
    item.status = "preparing"
    session.flush()
    return True


def register_ready(session: Session, tenant_id: str, task_id: str, release_id: str, *, ready_before=None):
    """Record a full immutable output receipt only after the existing delivery validator accepts it."""
    from postbridge.services.ready_release_checks import inspect_existing_issue

    task = _task(session, tenant_id, task_id, lock=True)
    row = _buffer(session, task)
    if row is None or task.status != "active":
        return False
    item = _release(session, task, row, release_id)
    if item.status == "ready":
        return True
    if item.status != "preparing":
        return False
    try:
        snapshot = inspect_existing_issue(session, task, item.issue["production_receipt"], item.material)
    except PostbridgeError as exc:
        _update_status(session, row, exc.code, stage="production", attempts=0,
                       slots_missing=max(1, row.settings["horizon"] - status(session, tenant_id, task_id, include_outcome=False)["issues_ready"]),
                       now=datetime.now(UTC))
        return False
    if ready_before is not None and datetime.now(UTC) >= ready_before:
        return False
    issue_hash = fingerprint(snapshot)
    # A producer replay referring to the same rendered release must not create another usable entry.
    prior_issues = session.scalars(select(ReadyReleaseOrm).where(
        ReadyReleaseOrm.task_id == task.id, ReadyReleaseOrm.id != item.id,
        ReadyReleaseOrm.issue.is_not(None)))
    if any((other.issue or {}).get("hash") == issue_hash for other in prior_issues):
        item.status = "invalidated"
        _update_status(session, row, "READY_BUFFER_DUPLICATE_ISSUE", stage="production", attempts=0,
                       slots_missing=max(1, row.settings["horizon"] - status(session, tenant_id, task_id, include_outcome=False)["issues_ready"]),
                       now=datetime.now(UTC))
        session.flush()
        return False
    item.issue = {**item.issue, "snapshot": snapshot, "hash": issue_hash}
    item.status = "ready"
    session.flush()
    shortage = max(0, row.settings["horizon"] - status(session, tenant_id, task_id, include_outcome=False)["issues_ready"])
    _update_status(session, row, "READY_BUFFER_PRODUCTION_PENDING" if shortage else None, stage="production",
                   attempts=0, slots_missing=shortage, now=datetime.now(UTC))
    return True


def claim(session: Session, tenant_id: str, task_id: str, slot: ReleaseSlot, *, now=None) -> dict:
    """Bind one vetted release. Later stages use this receipt and still enforce the delivery window."""
    from postbridge.services.ready_release_checks import inspect_existing_issue

    now = now or datetime.now(UTC)
    task = _task(session, tenant_id, task_id, lock=True)
    row = _buffer(session, task)
    if row is None:
        return {"state": "disabled"}

    existing = session.scalar(select(ReadyReleaseOrm).where(
        ReadyReleaseOrm.task_id == task.id, ReadyReleaseOrm.slot_at == slot.slot_at))
    if existing is not None:
        if existing.policy_hash != _policy(task, row):
            return {"state": "revoked", "code": "READY_BUFFER_POLICY_CHANGED"}
        return {"state": "claimed", "release_id": existing.id, "issue": existing.issue["snapshot"], "replay": True}
    if task.status != "active":
        return {"state": "paused"}
    if not slot.opens_at <= slot.slot_at <= slot.deadline_at or now >= slot.deadline_at:
        return {"state": "missed", "code": "READY_BUFFER_DEADLINE_MISSED", "last_shortage": row.last_shortage}
    if now < slot.opens_at:
        return {"state": "not_due"}
    from postbridge.services.prepared_editorial_stock import matches_slot
    from postbridge.services.video_schedules import utc

    for item in _eligible(session, row, _policy(task, row)):
        if row.settings.get("source_mode") == "prepared_editorial" and not matches_slot(item, utc(slot.slot_at).isoformat()):
            continue
        if item.status != "ready":
            continue
        try:
            snapshot = inspect_existing_issue(session, task, item.issue["production_receipt"], item.material)
            if snapshot.get("publish_at") and datetime.fromisoformat(snapshot["publish_at"]) != slot.slot_at:
                continue
            if fingerprint(snapshot) != item.issue["hash"]:
                raise _error("ISSUE_CHANGED", "The ready release no longer matches its approved snapshot")
        except PostbridgeError as exc:
            item.status = "invalidated"
            _update_status(session, row, exc.code, stage="approval", attempts=0,
                           slots_missing=max(1, row.settings["horizon"] - status(session, tenant_id, task_id, include_outcome=False)["issues_ready"]),
                           now=now)
            continue
        item.status = "claimed"
        item.slot_at = slot.slot_at
        item.slot_deadline = slot.deadline_at
        if snapshot["kind"] == "video":
            # Freeze every locale's final request before handing it to hosted quota admission.
            deliverable = {
                **snapshot,
                "outputs": [{**output, "approval": {**output["approval"], "publish_at": slot.slot_at.isoformat(),
                                                      "timezone": task.timezone}} for output in snapshot["outputs"]],
            }
            item.issue = {**item.issue, "binding": {"actor_user_id": task.created_by,
                                                    "deliverable": deliverable}}
            if get_settings().postbridge_app_mode == "saas":
                item.next_admission_at = now
        session.flush()
        missing = max(0, row.settings["horizon"] - status(session, tenant_id, task_id, include_outcome=False)["issues_ready"])
        _update_status(session, row, "READY_BUFFER_REFILL_REQUIRED" if missing else None, stage="materials",
                       attempts=0, slots_missing=missing, now=now)
        return {"state": "claimed", "release_id": item.id, "issue": item.issue["snapshot"], "replay": False}
    return {"state": "empty", "last_shortage": row.last_shortage}


def permits_editorial_delivery(session, task, *, release_id, content_id, target_id, slot, now):
    row = _buffer(session, task)
    if row is None or not isinstance(slot, str):
        return False
    try:
        scheduled = datetime.fromisoformat(slot)
    except ValueError:
        return False
    item = session.get(ReadyReleaseOrm, release_id, populate_existing=True)
    if (item is None or item.task_id != task.id or item.status != "claimed" or item.policy_hash != _policy(task, row)
            or item.slot_at is None or item.slot_deadline is None):
        return False
    # SQLite represents timezone-aware timestamps as naive UTC.
    assigned = item.slot_at if item.slot_at.tzinfo else item.slot_at.replace(tzinfo=UTC)
    deadline = item.slot_deadline if item.slot_deadline.tzinfo else item.slot_deadline.replace(tzinfo=UTC)
    if item.material.get("managed_output") is True:
        from postbridge.services.managed_editorial_output import approved_snapshot

        try:
            approved_snapshot(session, task, item.issue["production_receipt"], item.material, dispatch=True)
        except PostbridgeError:
            return False
    elif item.material.get("source_mode") == "prepared_editorial":
        from postbridge.services.prepared_editorial_stock import editorial_policy_is_current

        if not editorial_policy_is_current(session, task, item.issue["production_receipt"]):
            return False
        from postbridge.services.editorial_fiction import current_scene
        from postbridge.models.domain import ContentItemOrm

        try:
            current_scene(session, task, row, item, session.get(ContentItemOrm, content_id, populate_existing=True))
        except PostbridgeError:
            return False
    issue = item.issue["snapshot"]
    return (assigned == scheduled and assigned <= now < deadline and issue["kind"] == "editorial"
            and issue["content_item_id"] == content_id and issue["target_channel_id"] == target_id)
