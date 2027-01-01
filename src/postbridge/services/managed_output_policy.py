"""Owner consent and immutable proof for the ordinary managed editorial slot."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from uuid import NAMESPACE_URL, uuid5

from pydantic import TypeAdapter, ValidationError as InvalidWire
from sqlalchemy import select

from postbridge.i18n.service import get_i18n
from postbridge.domain.errors import PostbridgeError
from postbridge.infrastructure.media_storage import managed_media_url, read_media_object
from postbridge.models.domain import AgentRunOrm, AgentTaskOrm, BridgeOrm, ChannelOrm, ContentItemOrm, MediaAssetOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services import editorial_media, managed_policy_contract as wire, ready_release_buffer as buffer
from postbridge.services.video_publication import fingerprint
from postbridge.services.video_schedules import utc

KEY = "producer_policy"
DECISION = "policy_approved"
SCOPE_BINDINGS = TypeAdapter(list[wire.ScopeBinding])
REVISION = "producer_policy_revision"
APPROVAL_GRAPH = "managed_producer_owner_consent"
MATERIAL_GRAPH = "managed_producer_materialization"


def _require(condition, code="CONSENT_REQUIRED", message="The managed producer policy is no longer authorized"):
    if not condition:
        raise buffer._error(code, message)


def _route(db, task, *, lock):
    config = json.loads(task.task_config_json or "{}").get(editorial_media.STRATEGY) or {}
    if lock:
        bridge = db.scalar(select(BridgeOrm).where(BridgeOrm.id == config.get("bridge_id"))
                           .with_for_update().execution_options(populate_existing=True))
        if bridge:
            db.scalar(select(ChannelOrm).where(ChannelOrm.id == bridge.target_channel_id)
                      .with_for_update().execution_options(populate_existing=True))
    return editorial_media._reviewed_route(db, task, allow_paused=True)


def _base(db, task, *, lock):
    row = db.get(ReadyReleaseBufferOrm, task.id, populate_existing=True, with_for_update=lock)
    try:
        consent, _, target = _route(db, task, lock=lock)
        route = [consent.model_dump(mode="json"), target.id, target.external_id]
    except PostbridgeError:
        route = None
    return fingerprint([
        task.tenant_id, task.id, task.channel_id, task.created_by, task.mode, task.status, task.autonomy_mode,
        task.goal_text, task.editorial_instructions, json.loads(task.task_config_json or "{}"),
        task.schedule_cron, task.timezone, task.max_candidates_per_run, task.content_item_id,
        [row.active, row.policy_epoch, row.settings] if row else None, route,
    ])


def _scope(db, task, settings, authority, *, lock):
    from postbridge.agent.storage import resolve_agent_policy, resolve_agent_workspace_policy
    from postbridge.services.prepared_editorial_stock import validate_schedule

    managed = settings.managed_output
    _require(managed and managed.policy and managed.producer and authority)
    validate_schedule(db, task, managed_output=managed, actor_verified=True, allow_paused=True)
    consent, bridge, target = _route(db, task, lock=lock)
    producer = managed.policy
    locales = [get_i18n().resolve_locale(explicit=value) for value in producer.languages]
    languages = [value.locale for value in locales]
    _require(all(value.source == "explicit" for value in locales) and len(languages) == len(set(languages)))
    _require(sorted(binding.scope_id for binding in authority) == sorted(producer.scope_ids))
    source_binding = None
    if isinstance(producer, wire.VerifiedMaterial):
        _require(producer.format == "native_photo")
        source_binding = _material_binding(db, task, producer, lock=lock)
    else:
        _require(producer.format == "native_album")
    producer_data = producer.model_dump(mode="json", exclude={"policy_consent"}, by_alias=True, exclude_none=True)
    producer_data["languages"] = languages
    if isinstance(producer, wire.RegisteredLocalRender) and not producer.recurring_input_source:
        _require(producer.input_inventory, "CONSENT_REQUIRED", "Choose a reviewed producer input inventory")
        arguments = set()
        for item, public in zip(producer.input_inventory, producer_data["input_inventory"], strict=True):
            copy_locale = get_i18n().resolve_locale(explicit=item.output_copy.language)
            _require(copy_locale.source == "explicit" and copy_locale.locale in languages)
            public["copy"]["language"] = copy_locale.locale
            label = managed.disclosure_by_language.get(copy_locale.locale)
            _require(not managed.disclosure_by_language or (label and item.output_copy.caption.partition("\n")[0] == label))
            digest = fingerprint(item.arguments)
            _require(digest not in arguments, "MATERIALS_CHANGED", "Inventory inputs must be distinct")
            arguments.add(digest)
    scope_args = {"tenant_id": task.tenant_id, "channel_id": task.channel_id}
    _, editorial = resolve_agent_policy(db, **scope_args, mode=task.autonomy_mode)
    _, workspace = resolve_agent_workspace_policy(db, **scope_args)
    expires = utc(producer.valid_until) if producer.valid_until else None
    return {
        "tenant_id": task.tenant_id, "task_id": task.id, "actor_user_id": task.created_by,
        "channel_id": task.channel_id, "bridge_id": bridge.id, "target_channel_id": target.id,
        "route": consent.model_dump(mode="json"), "cron": task.schedule_cron, "timezone": task.timezone,
        "task_configuration_sha256": fingerprint(json.loads(task.task_config_json or "{}")),
        "producer": producer_data, "authority_bindings": [binding.model_dump(mode="json") for binding in authority],
        "source_binding": source_binding, "languages": languages, "format": producer.format, "min_images": managed.min_images,
        "max_images": managed.max_images, "disclosure_by_language": managed.disclosure_by_language,
        "limits": producer.limits.model_dump(mode="json"), "effective_expiry": expires.isoformat() if expires else None,
        "editorial_policy_hash": fingerprint([editorial, workspace]),
    }


def _material_binding(db, task, producer, *, lock):
    from postbridge.services.material_selections import SelectionPolicy, _policy_revision

    source = db.get(AgentTaskOrm, str(producer.source_task_id), populate_existing=True, with_for_update=lock)
    _require(source and source.tenant_id == task.tenant_id and source.status == "active" and source.created_by)
    rules = (json.loads(source.task_config_json or "{}").get("materials") or {}).get("source")
    _require(isinstance(rules, dict) and (rules.get("rules") or {}).get("version") == "material_rules.v2")
    try:
        policy = SelectionPolicy.model_validate(rules)
    except InvalidWire:
        raise buffer._error("CONSENT_REQUIRED", "Choose a reviewed scheduled material source") from None
    desc = (policy.mcp_sources or {}).get(producer.source_descriptor_ref)
    _require(policy.verified_rules and desc and policy.min_frames == policy.max_frames == 1)
    return {"source_actor_id": source.created_by, "source_revision": _policy_revision(rules),
            "installation_revision": desc["installation_revision"], "search_tool": desc["search"]["tool"],
            "search_fingerprint": desc["search"]["fingerprint"], "evidence_profile_id": desc["evidence_profile_id"]}


def preview(db, tenant, task_id, actor, settings, bindings, *, lock=False):
    task = buffer._task(db, tenant, task_id, lock=lock)
    _require(task.created_by == actor and task.status != "archived")
    authority = SCOPE_BINDINGS.validate_python(bindings)
    base = _base(db, task, lock=lock)
    scope = _scope(db, task, settings, authority, lock=lock)
    return {"current_base_sha256": base, "proposed_scope_sha256": fingerprint(scope), "normalized_scope": scope}


def _id(*parts):
    return str(uuid5(NAMESPACE_URL, "postbridge:" + fingerprint(parts)))


def _receipt(db, task, key, graph):
    row = db.get(AgentRunOrm, key, populate_existing=True)
    if not row:
        return None
    _require(row.graph_name == graph and row.tenant_id == task.tenant_id and row.agent_task_id == task.id,
             "NOT_FOUND", "The operation does not belong to this schedule")
    return json.loads(row.trace_json)


def _save(db, task, key, graph, details, *, content_id=None):
    db.add(AgentRunOrm(id=key, tenant_id=task.tenant_id, channel_id=task.channel_id, agent_task_id=task.id,
        graph_name=graph, status="completed", trigger_type="api",
        trace_json=json.dumps(details), content_item_id=content_id, completed_at=datetime.now(UTC)))


def owner_update(db, tenant, task_id, actor, body, settings, authority, command):
    task = buffer._task(db, tenant, task_id, lock=True)
    _require(task.created_by == actor and task.status != "archived")
    key = _id(APPROVAL_GRAPH, tenant, task_id, command.request_key.hex)
    request_hash = fingerprint(body)
    prior = _receipt(db, task, key, APPROVAL_GRAPH)
    if prior:
        _require(prior["actor"] == actor and prior["request_sha256"] == request_hash, "POLICY_CHANGED",
                 "The same owner request key has other inputs")
        return prior["result"]
    base = _base(db, task, lock=True)
    _require(base == command.expected_base_sha256, "POLICY_CHANGED", "Reload the policy preview")
    if command.action == "revoke":
        row = db.get(ReadyReleaseBufferOrm, task.id)
        if row and row.settings.get(KEY):
            row.settings = {name: value for name, value in row.settings.items() if name != KEY}
            row.policy_epoch = _id("revoked", key)
            row.next_refill_at = None
        result = {**buffer.status(db, tenant, task_id), "policy_consent": None}
    else:
        scope = _scope(db, task, settings, authority, lock=True)
        _require(fingerprint(scope) == command.expected_scope_sha256, "POLICY_CHANGED", "Reload the policy preview")
        previous = db.get(ReadyReleaseBufferOrm, task.id)
        rev = previous.settings.get(REVISION, 0) if previous else 0
        _require(scope["effective_expiry"] is None or datetime.fromisoformat(scope["effective_expiry"]) > datetime.now(UTC))
        buffer.configure(db, tenant, task_id, settings)
        row = db.get(ReadyReleaseBufferOrm, task.id)
        receipt = {"consent_id": key, "policy_revision": rev + 1, "scope_sha256": fingerprint(scope),
                   "valid_until": scope["effective_expiry"]}
        row.settings = {**row.settings, KEY: {"receipt": receipt, "scope": scope}, REVISION: rev + 1}
        result = {**buffer.status(db, tenant, task_id), "policy_consent": receipt}
    if result.get("updated_at") is not None:
        result["updated_at"] = result["updated_at"].isoformat()
    _save(db, task, key, APPROVAL_GRAPH, {"actor": actor, "request_sha256": request_hash, "result": result})
    db.flush()
    return result


def read_owner_receipt(db, tenant, task_id, body):
    task = buffer._task(db, tenant, task_id, lock=False)
    _require(task.created_by == body.actor_user_id and task.status != "archived")
    key = _id(APPROVAL_GRAPH, tenant, task_id, body.request_key.hex)
    prior = _receipt(db, task, key, APPROVAL_GRAPH)
    _require(prior is not None, "NOT_FOUND", "The owner action receipt was not found")
    _require(prior["actor"] == body.actor_user_id and prior["request_sha256"] == body.owner_request_sha256,
             "POLICY_CHANGED", "The same owner request key has other inputs")
    return prior["result"]


def current(db, task, row, *, now=None, lock=False):
    grant = row.settings.get(KEY) if row else None
    _require(grant and task.status == "active")
    settings = buffer.PreparedEditorialSettings.model_validate({key: value for key, value in row.settings.items()
        if key in buffer.PreparedEditorialSettings.model_fields})
    receipt = wire.PolicyReceipt.model_validate(grant["receipt"])
    authority = SCOPE_BINDINGS.validate_python(grant["scope"]["authority_bindings"])
    scope = _scope(db, task, settings, authority, lock=lock)
    _require(scope == grant["scope"] and fingerprint(scope) == receipt.scope_sha256
             and (receipt.valid_until is None or utc(receipt.valid_until) > (now or datetime.now(UTC))))
    return receipt, scope


def occurrence_context(db, task, row, body, *, now=None, lock=False):
    from postbridge.services.prepared_editorial_stock import occurrence

    now = now or datetime.now(UTC)
    consent, scope = current(db, task, row, now=now, lock=lock)
    _require(task.next_run_at and utc(task.next_run_at) == utc(body.scheduled_for)
             and utc(task.next_run_at) - timedelta(minutes=row.settings["lead_minutes"]) <= now < utc(task.next_run_at),
             "DEADLINE_MISSED", "Choose the current preparation window")
    _require(body.policy_hash == buffer._policy(task, row) and body.consent_id == consent.consent_id
             and body.policy_revision == consent.policy_revision, "POLICY_CHANGED", "The producer consent has changed")
    _, release_id = occurrence(db, task.tenant_id, task.id, utc(body.scheduled_for).isoformat())
    return consent, scope, release_id


def materialize(db, tenant, task_id, body):
    from postbridge.services.postbridge_workspace_content import create_postbridge_content_item
    from postbridge.services.prepared_editorial_stock import draft_hash

    scheduled_for = utc(body.scheduled_for).isoformat()
    claim_id = str(uuid5(NAMESPACE_URL, f"postbridge:managed-producer:{tenant}:{task_id}:{scheduled_for}"))
    _require(str(body.claim_id) == claim_id)
    binding = body.model_dump(mode="json", by_alias=True, exclude_none=True)
    request_hash = fingerprint(binding)
    task = buffer._task(db, tenant, task_id, lock=False)
    prior = _receipt(db, task, claim_id, MATERIAL_GRAPH)
    if prior:
        return _materialization_replay(prior, request_hash)
    row = buffer._buffer(db, task)
    _, scope, release_id = occurrence_context(db, task, row, body)
    _require(str(body.release_id) == release_id)
    slot = db.get(ReadyReleaseOrm, release_id, populate_existing=True)
    _require(slot and slot.task_id == task_id and slot.status == "preparing" and slot.policy_hash == body.policy_hash
             and slot.issue["production_receipt"] == {"kind": "editorial"}, "ISSUE_CHANGED")
    frozen = _bound_context(slot)
    _require(not frozen.recurring_input or datetime.now(UTC) < frozen.recurring_input.valid_until, "DEADLINE_MISSED")
    _require(_input_digest(frozen) == body.input_sha256 and frozen.output_copy == body.output_copy,
             "ISSUE_CHANGED", "The materialization is outside the committed producer input")
    ids = list(map(str, body.ordered_asset_ids))
    if frozen.material_selection:
        _require(body.ordered_asset_ids == [frame.asset_id for frame in frozen.material_selection.frames],
                 "MATERIALS_CHANGED", "Use the managed assets from the verified source selection")
    _require(scope["min_images"] <= len(set(ids)) == len(ids) <= scope["max_images"]
             and body.output_copy.language in scope["languages"], "MATERIALS_CHANGED", "The managed output format changed")
    mime = "image/jpeg" if scope["format"] == "native_photo" else "image/png"
    assets = [db.get(MediaAssetOrm, asset, populate_existing=True) for asset in ids]
    _require(all(asset and asset.tenant_id == tenant and asset.content_type == mime and 0 < asset.byte_size <= 10 * 1024 * 1024
                 for asset in assets), "MATERIALS_CHANGED", "Choose the checked managed assets")
    stored = [(asset.id, asset.object_key, asset.byte_size, asset.content_type) for asset in assets]
    db.rollback()
    frames = []
    for asset_id, object_key, byte_size, content_type in stored:
        try:
            data = read_media_object(object_key, max_bytes=byte_size)
        except (OSError, ValueError):
            raise buffer._error("MATERIALS_CHANGED", "The managed image bytes are unavailable") from None
        _require(len(data) == byte_size, "MATERIALS_CHANGED", "The managed image size changed")
        frames.append(wire.StoredFrame(asset_id=asset_id, sha256=sha256(data).hexdigest(),
                                      byte_size=byte_size, content_type=content_type).model_dump(mode="json"))
    if frozen.material_selection:
        _require(frames == [frame.model_dump(mode="json", include=set(wire.StoredFrame.model_fields))
                            for frame in frozen.material_selection.frames],
                 "MATERIALS_CHANGED", "The verified source image changed before materialization")

    task = buffer._task(db, tenant, task_id, lock=True)
    prior = _receipt(db, task, claim_id, MATERIAL_GRAPH)
    if prior:
        return _materialization_replay(prior, request_hash)
    row = buffer._buffer(db, task)
    _, _, current_release = occurrence_context(db, task, row, body, lock=True)
    slot = db.get(ReadyReleaseOrm, release_id, populate_existing=True, with_for_update=True)
    _require(current_release == release_id and slot and slot.status == "preparing" and slot.policy_hash == body.policy_hash
             and slot.issue["production_receipt"] == {"kind": "editorial"} and _bound_context(slot) == frozen, "ISSUE_CHANGED")
    _require(not frozen.recurring_input or datetime.now(UTC) < frozen.recurring_input.valid_until, "DEADLINE_MISSED")
    for asset_id, key, size, mime in sorted(stored):
        asset = db.get(MediaAssetOrm, asset_id, populate_existing=True, with_for_update=True)
        _require(asset and (asset.tenant_id, asset.object_key, asset.byte_size, asset.content_type) ==
                 (tenant, key, size, mime), "MATERIALS_CHANGED", "The checked managed assets changed")
    urls = [managed_media_url(asset_id, key) for asset_id, key, _, _ in stored]
    content = create_postbridge_content_item(db, tenant_id=tenant, author_user_id=task.created_by,
        content_md=body.output_copy.caption, content_plain=None, media_url=urls[0], media_urls=urls, title=body.output_copy.title,
        summary=None, link_url=None, cta=None, tags=None, author=None, cover_image_url=None,
        status="draft", language=body.output_copy.language)
    result = {"claim_id": claim_id, "content_item_id": content.id, "draft_hash": draft_hash(content),
              "ordered_output_set": frames,
              "request_sha256": request_hash}
    _save(db, task, claim_id, MATERIAL_GRAPH, {**result, "binding": binding}, content_id=content.id)
    return result


def _materialization_replay(prior, request_hash):
    _require(prior["request_sha256"] == request_hash, "ISSUE_CHANGED", "The producer claim already has other material")
    return {key: value for key, value in prior.items() if key != "binding"}


def read_materialization(db, tenant, task_id, claim_id):
    task = buffer._task(db, tenant, task_id, lock=False)
    saved = _receipt(db, task, claim_id, MATERIAL_GRAPH)
    _require(saved is not None, "NOT_FOUND", "The materialized draft was not found")
    return {key: value for key, value in saved.items() if key != "binding"}


def proof_read(db, tenant, task_id, body, *, now):
    from postbridge.services.managed_editorial_output import _current
    from postbridge.services.managed_producer_hosted import _post

    task = buffer._task(db, tenant, task_id, lock=False)
    row, _ = _current(db, task)
    preparation = body.policy_preparation
    request = wire.Occurrence(scheduled_for=body.scheduled_for, policy_hash=body.expected_policy_hash,
        consent_id=preparation.consent_id, policy_revision=preparation.policy_revision)
    _, _, release_id = occurrence_context(db, task, row, request, now=now)
    item = db.get(ReadyReleaseOrm, release_id)
    context = _bound_context(item)
    context_sha = fingerprint(context.model_dump(mode="json", by_alias=True, exclude_none=True))
    db.rollback()
    proof = _post("/producer-proofs/read", {
        **request.model_dump(mode="json"), "purpose": "scheduled_policy", "tenant_id": tenant, "task_id": task_id, "release_id": release_id,
        "proof_id": str(preparation.proof_id), "proof_sha256": preparation.proof_sha256,
    }, timeout=4)
    try:
        verified = wire.ProofResponse.model_validate(proof)
    except InvalidWire:
        raise buffer._error("CONSENT_REQUIRED", "The trusted output proof is unavailable") from None
    _require(fingerprint(verified.binding.model_dump(mode="json", by_alias=True, exclude_none=True))
             == preparation.proof_sha256 and str(verified.binding.release_id) == release_id
             and verified.binding.context_binding_sha256 == context_sha
             and verified.binding.input_sha256 == _input_digest(context),
             "ISSUE_CHANGED", "The output proof digest or scope changed")
    return verified.binding


def check_proof(db, task, row, item, body, proof, snapshot, *, now):
    prepared = body.policy_preparation
    request = wire.Occurrence(scheduled_for=body.scheduled_for, policy_hash=body.expected_policy_hash,
        consent_id=prepared.consent_id, policy_revision=prepared.policy_revision)
    _, scope, release_id = occurrence_context(db, task, row, request, now=now)
    claim_id = str(uuid5(NAMESPACE_URL, f"postbridge:managed-producer:{task.tenant_id}:{task.id}:{utc(body.scheduled_for).isoformat()}"))
    materialized = _receipt(db, task, claim_id, MATERIAL_GRAPH)
    stored = (materialized or {}).get("binding") or {}
    context = _bound_context(item)
    _require(not context.recurring_input or now < context.recurring_input.valid_until, "DEADLINE_MISSED")
    _require(proof.input_sha256 == _input_digest(context) == stored.get("input_sha256")
             and proof.context_binding_sha256 == fingerprint(context.model_dump(mode="json", by_alias=True, exclude_none=True)),
             "ISSUE_CHANGED", "The proof belongs to another occurrence input")
    copy = proof.output_copy.model_dump(mode="json")
    file_docs = [file.model_dump(mode="json", exclude_none=True) for file in proof.files]
    _require(str(proof.release_id) == release_id == item.id and str(proof.claim_id) == claim_id
             and proof.artifact_sha256 == prepared.artifact_sha256 == stored.get("artifact_sha256")
             and proof.artifact_id == body.artifact_id and proof.content_item_id == body.content_item_id
             and str(proof.content_item_id) == (materialized or {}).get("content_item_id")
             and proof.draft_hash == snapshot["draft_hash"] == (materialized or {}).get("draft_hash")
             and copy == stored.get("copy") and fingerprint(file_docs) == stored.get("verified_file_set_sha256"),
             "ISSUE_CHANGED", "The trusted proof does not match the saved draft and approved scope")
    stored_files = [{key: value for key, value in file.items() if key in wire.StoredFrame.model_fields}
                    for file in file_docs]
    _require(stored_files == materialized["ordered_output_set"] and len(proof.files) == len(snapshot["managed_output"]),
             "MATERIALS_CHANGED", "The ordered file proof changed")
    revisions = {entry["scope_id"]: entry["scope_revision"] for entry in scope["authority_bindings"]}
    for file, output in zip(proof.files, snapshot["managed_output"], strict=True):
        _require(output == {"asset_id": str(file.asset_id), "sha256": file.sha256, "content_type": file.content_type}
                 and file.provenance_kind == scope["producer"]["kind"] and revisions.get(file.scope_id) == file.scope_revision
                 and file.credit.strip() and file.credit in copy["caption"],
                 "MATERIALS_CHANGED", "The asset, verified rights or credit do not match")
    if context.material_selection:
        from postbridge.models.domain import MaterialSelectionOrm
        from postbridge.services.verified_materials import is_verified

        selected = context.material_selection
        material = db.get(MaterialSelectionOrm, str(selected.material_selection_id), populate_existing=True)
        _require(material and material.tenant_id == task.tenant_id and material.source_task_id == str(selected.source_task_id)
                 and material.snapshot.get("source_revision") == selected.source_revision and is_verified(material.snapshot)
                 and len(proof.files) == len(material.snapshot["frames"]) == len(selected.frames), "MATERIALS_CHANGED")
        for file, frame, bound in zip(proof.files, material.snapshot["frames"], selected.frames, strict=True):
            authority = frame["verified_evidence"]
            _require(file.asset_id == bound.asset_id and file.sha256 == bound.sha256 and file.scope_id == bound.scope_id
                     and frame["asset_id"] == str(file.asset_id) and frame["sha256"] == file.sha256
                     and file.origin_file_ref == authority["file_id"] and file.canonical_record_url == frame["record_url"]
                     and file.credit == frame["credit"] and file.license_url == frame["license"]
                     and file.rights_url == authority["rights"]["url"], "MATERIALS_CHANGED",
                     "The approved archive file, licence or attribution changed")
    return scope


def reserve_origins(db, task, item, proof):
    from postbridge.services.topic_novelty import lock_channel

    lock_channel(db, task.tenant_id, task.channel_id)
    origins = [fingerprint([file.provenance_kind, file.origin_authority, file.origin_record_ref, file.origin_file_ref])
               for file in proof.files]
    _require(len(origins) == len(set(origins)), "MATERIALS_CHANGED", "The output repeats the same source frame")
    identity = set(origins)
    identity.update(key for file in proof.files for key in (file.canonical_record_url, file.sha256, file.original_sha256) if key)
    rows = db.scalars(select(ReadyReleaseOrm).join(ReadyReleaseBufferOrm).where(
        ReadyReleaseBufferOrm.tenant_id == task.tenant_id, ReadyReleaseBufferOrm.channel_id == task.channel_id,
        ReadyReleaseOrm.id != item.id, ReadyReleaseOrm.status.in_(("ready", "claimed"))))
    for other in rows:
        issue = other.issue or {}
        prior = set(issue.get("policy_origins", ()))
        prior.update(value["sha256"] for value in (issue.get("snapshot") or {}).get("managed_output", ()))
        _require(identity.isdisjoint(prior), "MATERIALS_CHANGED", "A prior slot already reserved the same source or file")
    return sorted(identity)


def admission_request(task, item, snapshot, *, target=None, attempt=None):
    preparation = item.issue["production_receipt"]["policy_preparation"]
    return wire.PolicyAdmission(purpose="scheduled_policy", tenant_id=task.tenant_id, task_id=task.id,
        scheduled_for=item.material["scheduled_for"], policy_hash=item.policy_hash,
        release_id=item.id, bridge_id=snapshot["bridge_id"], proof_id=preparation["proof_id"],
        proof_sha256=preparation["proof_sha256"], consent_id=preparation["consent_id"],
        policy_revision=preparation["policy_revision"], phase="dispatch" if attempt else "slot_claim",
        input_sha256=_input_digest(_bound_context(item)), target_id=target, attempt_id=attempt)


def _dispatch_scope(db, task, row, item, target, request, *, now, lock):
    from postbridge.models.domain import PublicationPlanOrm, RenderVariantOrm
    from postbridge.services.managed_editorial_output import _draft
    from postbridge.services.prepared_editorial_stock import draft_hash
    from postbridge.services.publication_delivery_state import text_delivery_state

    snapshot = item.issue["snapshot"]
    recurring = _bound_context(item).recurring_input
    _require(not recurring or now < recurring.valid_until, "DEADLINE_MISSED")
    receipt, _ = current(db, task, row, now=now, lock=lock)
    state = text_delivery_state(db, target.id)
    plan = db.get(PublicationPlanOrm, target.publication_plan_id, populate_existing=True, with_for_update=lock)
    _require(plan and plan.tenant_id == task.tenant_id and plan.strategy == editorial_media.STRATEGY)
    content = db.get(ContentItemOrm, plan.content_item_id, populate_existing=True, with_for_update=lock)
    render = db.get(RenderVariantOrm, target.render_variant_id, populate_existing=True, with_for_update=lock)
    bound = editorial_media._load_extra(content.body_structured_json).get(editorial_media.STRATEGY, {}) if content else {}
    _require(item.task_id == task.id and item.status == "claimed" and item.issue["decision"] == DECISION
             and item.slot_at and item.slot_deadline
             and utc(item.slot_at) == utc(request.scheduled_for) <= now < utc(item.slot_deadline)
             and item.policy_hash == buffer._policy(task, row) == request.policy_hash
             and receipt.consent_id == request.consent_id and receipt.policy_revision == request.policy_revision
             and target.tenant_id == task.tenant_id and target.channel_id == snapshot["target_channel_id"]
             and target.status == "publishing" and state.get("outcome") == "not_sent"
             and state.get("attempt_id") == request.attempt_id.hex
             and content and content.tenant_id == task.tenant_id and content.status == "draft"
             and snapshot["content_item_id"] == content.id and snapshot["draft_hash"] == draft_hash(content)
             and bound.get("plan_id") == plan.id and bound.get("ready_release_id") == item.id
             and bound.get("managed_output") == snapshot["managed_output"]
             and render and render.content_item_id == content.id and fingerprint(render.body_text) == bound.get("render_hash"),
             "ISSUE_CHANGED", "The committed publication target or approved draft changed")
    _, post = _draft(db, task, content.id, allow_plan=True)
    urls = content.media_urls or ([content.media_url] if content.media_url else [])
    files = [post.article_media.get(url) for url in urls]
    _require(editorial_media._content_fingerprint(content, post) == bound["content_hash"]
             and len(files) == len(snapshot["managed_output"])
             and all(file and file.asset_id == proof["asset_id"] and file.content_type == proof["content_type"]
                     for file, proof in zip(files, snapshot["managed_output"], strict=True)),
             "MATERIALS_CHANGED", "The approved ordered attachment set changed")


def _dispatch_rows(db, request, target=None, *, lock):
    from postbridge.models.domain import PublicationTargetOrm

    task = buffer._task(db, str(request.tenant_id), str(request.task_id), lock=lock)
    row = db.get(ReadyReleaseBufferOrm, task.id, populate_existing=True, with_for_update=lock)
    item = db.get(ReadyReleaseOrm, str(request.release_id), populate_existing=True, with_for_update=lock)
    if target is None:
        target = db.get(PublicationTargetOrm, request.target_id, populate_existing=True)
    _require(row and row.active and row.tenant_id == task.tenant_id and row.channel_id == task.channel_id
             and item and item.task_id == task.id and item.issue.get("decision") == DECISION
             and target and target.id == request.target_id and target.tenant_id == task.tenant_id)
    _require(request == admission_request(task, item, item.issue["snapshot"], target=target.id, attempt=request.attempt_id))
    return task, row, item, target


def authorize_dispatch(db, target, content, attempt_id):
    """Make one admission request for the committed attempt and return its final local check."""
    from postbridge.services.managed_producer_hosted import _post

    editorial = editorial_media._load_extra(content.body_structured_json).get(editorial_media.STRATEGY, {})
    item = db.get(ReadyReleaseOrm, editorial.get("ready_release_id")) if editorial.get("ready_release_id") else None
    if not item or item.issue.get("decision") != DECISION:
        return None
    task = buffer._task(db, target.tenant_id, item.task_id, lock=False)
    request = admission_request(task, item, item.issue["snapshot"], target=target.id, attempt=attempt_id)
    try:
        task, row, item, target = _dispatch_rows(db, request, lock=True)
        _dispatch_scope(db, task, row, item, target, request, now=datetime.now(UTC), lock=True)
        admission = request.model_dump(mode="json", exclude_none=True)
        _require(item.issue.get("policy_dispatch_attempt") is None, "ISSUE_CHANGED",
                 "The occurrence is already bound to a publication attempt")
        item.issue = {**item.issue, "policy_dispatch_attempt": admission}
        db.commit()
    except PostbridgeError:
        db.rollback()
        raise

    result = _post("/producer-admission", admission, timeout=4)
    try:
        receipt = wire.AdmissionReceipt.model_validate(result)
    except InvalidWire:
        raise buffer._error("CONSENT_REQUIRED", "No confirmed admission for this publication attempt") from None
    _require(receipt.model_dump(mode="json", include=set(wire.PolicyAdmission.model_fields), exclude_none=True) == admission)

    def verify(session, locked_target):
        task, row, item, target = _dispatch_rows(session, request, locked_target, lock=True)
        now = datetime.now(UTC)
        _require(now < utc(receipt.not_after) <= utc(item.slot_deadline)
                 and item.issue.get("policy_dispatch_attempt") == admission)
        _dispatch_scope(session, task, row, item, target, request, now=now, lock=True)

    return verify


def read_context(db, tenant, task_id, body, *, now=None):
    """Read the same committed occurrence through preparation and final admission."""
    from postbridge.services.prepared_editorial_stock import occurrence

    _require(str(body.tenant_id) == tenant and str(body.task_id) == task_id)
    now = now or datetime.now(UTC)
    task = buffer._task(db, tenant, task_id, lock=False)
    row = buffer._buffer(db, task)
    consent, scope = current(db, task, row, now=now)
    _require(body.policy_hash == buffer._policy(task, row) and body.consent_id == consent.consent_id
             and body.policy_revision == consent.policy_revision)
    _, release_id = occurrence(db, tenant, task_id, utc(body.scheduled_for).isoformat())
    _require(body.release_id is None or str(body.release_id) == release_id)
    item = db.get(ReadyReleaseOrm, release_id, populate_existing=True)
    _require(item and item.task_id == task_id and item.policy_hash == body.policy_hash)
    frozen = _bound_context(item)
    _require(all(getattr(frozen, field) == getattr(body, field) for field in wire.PolicyPreparation.model_fields)
             and str(frozen.release_id) == release_id and frozen.actor_user_id == task.created_by
             and frozen.source_channel_id == task.channel_id and frozen.bridge_id == scope["bridge_id"]
             and frozen.target_channel_id == scope["target_channel_id"] and frozen.scope_sha256 == consent.scope_sha256
             and frozen.editorial_policy_sha256 == scope["editorial_policy_hash"]
             and frozen.producer.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"policy_consent"}) == scope["producer"]
             and [binding.model_dump(mode="json") for binding in frozen.authority_bindings] == scope["authority_bindings"]
             and (frozen.min_images, frozen.max_images) == (scope["min_images"], scope["max_images"])
             and frozen.valid_until == consent.valid_until
             and (not frozen.recurring_input or now < frozen.recurring_input.valid_until)
             and (body.bridge_id is None or body.bridge_id == frozen.bridge_id) and now < utc(frozen.deadline_at)
             and frozen.target_id is None and frozen.attempt_id is None and frozen.dispatch_state is None,
             "ISSUE_CHANGED", "The active producer scope differs from the committed occurrence")
    if body.phase in {"prepare", "proof_read"}:
        occurrence_context(db, task, row, body, now=now)
    elif body.phase == "slot_claim":
        _require(item.status == "ready" and item.issue.get("decision") == DECISION)
        request = admission_request(task, item, item.issue["snapshot"])
        _require(request.proof_id == body.proof_id and request.proof_sha256 == body.proof_sha256 and request.input_sha256 == body.input_sha256)
    else:
        request = wire.PolicyAdmission.model_validate(body.model_dump(exclude_none=True))
        _require(item.issue.get("policy_dispatch_attempt") == request.model_dump(mode="json", exclude_none=True))
        task, row, item, target = _dispatch_rows(db, request, lock=False)
        _dispatch_scope(db, task, row, item, target, request, now=now, lock=False)
        frozen = frozen.model_copy(update={"target_id": target.id, "attempt_id": request.attempt_id, "dispatch_state": "not_sent"})
    return frozen.model_dump(mode="json", by_alias=True, exclude_none=True)


def _bound_context(item):
    raw = item.issue.get("policy_context") if item else None
    _require(raw, "PRODUCTION_PENDING", "The scheduled occurrence has no approved producer input")
    try:
        context = wire.PolicyContext.model_validate(raw)
    except InvalidWire:
        raise buffer._error("ISSUE_CHANGED", "The committed producer context is invalid") from None
    if context.recurring_input and context.recurring_input.photo_ingress_ack_sha256:
        from postbridge.services.managed_photo_ingress import check_source_ack, document
        from postbridge.services.managed_recurring_input import STATE

        ack = check_source_ack(item.issue.get(STATE))
        _require(fingerprint(document(ack)) == context.recurring_input.photo_ingress_ack_sha256,
                 "ISSUE_CHANGED", "The committed photo ingress acknowledgement has changed")
    return context


def _input_digest(context):
    if context.recurring_input:
        return context.recurring_input.input_sha256
    return context.occurrence_input.input_sha256 if context.occurrence_input else None


def _preparation_scope(db, tenant, task_id, *, now, lock=True):
    from postbridge.services.prepared_editorial_stock import occurrence
    from postbridge.services.video_schedules import next_run_at_from_cron

    task = buffer._task(db, tenant, task_id, lock=lock)
    row = buffer._buffer(db, task)
    consent, scope = current(db, task, row, now=now, lock=lock)
    _require(task.next_run_at is not None, "DEADLINE_MISSED")
    due = utc(task.next_run_at)
    policy_hash = buffer._policy(task, row)
    _, release_id = occurrence(db, tenant, task.id, due.isoformat())
    item = db.get(ReadyReleaseOrm, release_id, populate_existing=True, with_for_update=lock)
    _require(item and item.task_id == task_id and item.policy_hash == policy_hash
             and item.status in {"preparing", "ready"}, "PRODUCTION_PENDING", "No current producer occurrence")
    request = wire.PolicyPreparation(purpose="scheduled_policy", tenant_id=tenant, task_id=task_id,
        scheduled_for=due, policy_hash=policy_hash, consent_id=consent.consent_id, policy_revision=consent.policy_revision)
    occurrence_context(db, task, row, request, now=now)
    deadline = next_run_at_from_cron(task.schedule_cron, base=due, timezone=task.timezone)
    _require(deadline is not None and now < utc(deadline), "DEADLINE_MISSED")
    return task, item, consent, scope, request, deadline


def pin_preparation(db, tenant, task_id, *, now):
    task, item, consent, scope, request, deadline = _preparation_scope(db, tenant, task_id, now=now)
    if item.issue.get("policy_context"):
        context = _bound_context(item)
        _require(not context.recurring_input or now < context.recurring_input.valid_until, "DEADLINE_MISSED")
        return context.model_dump(mode="json", include=set(wire.PolicyPreparation.model_fields))

    recurring = None
    if scope["producer"].get("recurring_input_source"):
        from postbridge.services.managed_recurring_input import resolved_input

        chosen_input, material, copy, recurring = resolved_input(item, now=now)
    elif scope["producer"]["kind"] == "registered_local_render":
        chosen_input, copy = _inventory_input(db, task, item, consent, scope)
        material = None
    else:
        chosen_input = None
        material, copy = _verified_material_input(db, task, item, scope)
    context = wire.PolicyContext(**request.model_dump(), release_id=item.id, actor_user_id=task.created_by,
        source_channel_id=task.channel_id, bridge_id=scope["bridge_id"], target_channel_id=scope["target_channel_id"],
        deadline_at=deadline, scope_sha256=consent.scope_sha256, valid_until=consent.valid_until,
        authority_bindings=scope["authority_bindings"], producer=scope["producer"], copy=copy,
        editorial_policy_sha256=scope["editorial_policy_hash"], min_images=scope["min_images"], max_images=scope["max_images"],
        occurrence_input=chosen_input, material_selection=material, recurring_input=recurring)
    identity = ({"policy_input_arguments_sha256": fingerprint(chosen_input["arguments"])} if chosen_input
                else {"policy_material_selection_id": material["material_selection_id"]})
    item.issue = {**item.issue, **identity, "policy_context": context.model_dump(mode="json", by_alias=True, exclude_none=True)}
    db.flush()
    return request.model_dump(mode="json")


def _inventory_input(db, task, item, consent, scope):
    from postbridge.services.topic_novelty import lock_channel

    lock_channel(db, task.tenant_id, task.channel_id)
    candidates = [(entry, fingerprint(entry["arguments"])) for entry in scope["producer"]["input_inventory"]]
    argument_marker = ReadyReleaseOrm.issue["policy_input_arguments_sha256"].as_string()
    used = set(db.scalars(select(argument_marker).distinct().join(ReadyReleaseBufferOrm).where(
        ReadyReleaseBufferOrm.tenant_id == task.tenant_id, ReadyReleaseBufferOrm.channel_id == task.channel_id,
        ReadyReleaseOrm.id != item.id, argument_marker.in_([digest for _, digest in candidates]))))
    for entry, digest in candidates:
        if digest in used:
            continue
        inputs = {"input_id": entry["input_id"], "arguments": entry["arguments"],
                  "source_id": str(consent.consent_id), "source_revision": consent.policy_revision}
        return {**inputs, "input_sha256": fingerprint({**inputs, "copy": entry["copy"]})}, entry["copy"]
    raise buffer._error("PRODUCTION_PENDING", "No unused verified producer input is available")


def _verified_material_input(db, task, item, scope, *, derive_copy=True):
    from postbridge.models.domain import MaterialSelectionOrm
    from postbridge.services import material_selections, verified_materials
    from postbridge.services.topic_novelty import lock_channel

    source_id = scope["producer"]["source_descriptor_ref"]
    source_task_id = scope["producer"]["source_task_id"]
    binding = scope["source_binding"]
    lock_channel(db, task.tenant_id, task.channel_id)
    seen = ReadyReleaseOrm.issue["policy_material_selection_id"].as_string()
    reserved = select(ReadyReleaseOrm.id).join(ReadyReleaseBufferOrm).where(
        ReadyReleaseBufferOrm.tenant_id == task.tenant_id, ReadyReleaseBufferOrm.channel_id == task.channel_id,
        ReadyReleaseOrm.id != item.id, seen == MaterialSelectionOrm.id).exists()
    rows = db.execute(select(MaterialSelectionOrm, AgentRunOrm)
        .join(AgentRunOrm, AgentRunOrm.id == MaterialSelectionOrm.id)
        .where(MaterialSelectionOrm.tenant_id == task.tenant_id, MaterialSelectionOrm.source_task_id == source_task_id,
               AgentRunOrm.tenant_id == task.tenant_id, AgentRunOrm.agent_task_id == source_task_id,
               AgentRunOrm.graph_name == material_selections.SOURCE_GRAPH, AgentRunOrm.status == "completed", ~reserved)
        .order_by(AgentRunOrm.completed_at.desc(), MaterialSelectionOrm.id.desc()).limit(24))
    _require(len(scope["authority_bindings"]) == 1, "CONSENT_REQUIRED", "Bind one verified material source scope")
    for selection, run in rows:
        snapshot = selection.snapshot
        if (snapshot.get("provider") != source_id
                or snapshot.get("source_revision") != binding["source_revision"]
                or not verified_materials.is_verified(snapshot) or len(snapshot.get("frames", [])) != 1):
            continue
        frame = snapshot["frames"][0]
        grant = (json.loads(run.trace_json or "{}").get("private_material_asset_binding") or {}).get(frame["reference"])
        asset = db.get(MediaAssetOrm, frame["asset_id"])
        if (not grant or grant.get("deadline_at_ms", 0) <= int(datetime.now(UTC).timestamp() * 1000)
                or not asset or asset.tenant_id != task.tenant_id or asset.content_type != "image/jpeg"
                or not 1 <= asset.byte_size <= 10 * 1024 * 1024):
            continue
        copy = None
        if derive_copy:
            locale = get_i18n().resolve_locale(explicit=scope["languages"][0])
            language = locale.locale.split("-", 1)[0]
            _, text = verified_materials.verified_copy(snapshot, language)
            lines = [text["description"], material_selections.source_lines(snapshot, language)]
            if label := scope["disclosure_by_language"].get(locale.locale):
                lines.insert(0, label)
            copy = {"title": text["title"], "caption": "\n\n".join(lines), "language": locale.locale}
        return {
            "material_selection_id": selection.id, "source_task_id": source_task_id,
            "source_actor_id": binding["source_actor_id"], "source_revision": binding["source_revision"],
            "source_id": source_id,
            **{name: binding[name] for name in ("installation_revision", "search_tool", "search_fingerprint", "evidence_profile_id")},
            "frames": [{"asset_id": asset.id, "sha256": frame["sha256"], "content_type": asset.content_type,
                        "byte_size": asset.byte_size, "probe_id": grant["probe_id"], "asset_ref": grant["asset_ref"],
                        "file_ref": frame["reference"], "record_ref": frame["verified_evidence"]["record_ref"],
                        "scope_id": scope["authority_bindings"][0]["scope_id"]}],
        }, copy
    raise buffer._error("PRODUCTION_PENDING", "No current verified managed source selection is available")
