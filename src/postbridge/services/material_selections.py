"""Verified source selections for the existing search agent and content schedules."""
from collections import defaultdict
from datetime import UTC, datetime
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select

from postbridge.agent.scheduling import next_run_at_from_cron
from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError, ValidationError
from postbridge.infrastructure.media_storage import managed_media_url
from postbridge.integrations.material_catalog import CatalogError, CatalogItemRejected, CatalogueScope, mentions, normalize_text
from postbridge.integrations.open_material_http import CATALOGUE_BACKOFF
from postbridge.integrations.material_catalogues import CATALOGUES, open_catalogue
from postbridge.integrations.material_mcp import compact, is_mcp, schema_validator, valid_source_id
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, ChannelOrm, MaterialSelectionOrm, MaterialSelectionUseOrm, MediaAssetOrm,
)
from postbridge.services.media_assets import store_media_asset
from postbridge.services.material_history import FILE_REPEAT, MaterialHistory
from postbridge.services.topic_novelty import lock_channel
from postbridge.services import verified_materials
from postbridge.services.video_media import inspect_media
from postbridge.services.postbridge_workspace_content import _dump_extra, _load_extra, create_postbridge_content_item

logger = logging.getLogger(__name__)

SOURCE_GRAPH = "material_selection"
DRAFT_GRAPH = "material_draft"
MATERIAL_GRAPHS = (SOURCE_GRAPH, DRAFT_GRAPH)
REUSABLE_LICENSES = frozenset({
    "https://creativecommons.org/publicdomain/zero/1.0",
    "https://creativecommons.org/publicdomain/mark/1.0",
    "https://creativecommons.org/licenses/by/4.0",
})


Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class MaterialRules(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    material_type: Literal["archival_photo", "catalogued_object"]
    group_by: Literal["place_year", "object"]
    date_policy: Literal["exact_year", "catalogue_text"]
    place_policy: Literal["required", "optional"]
    repeat_policy: Literal["edition", "object"]

    @model_validator(mode="after")
    def compatible(self):
        expected = ("object", "catalogue_text", "optional", "object") if self.material_type == "catalogued_object" else (
            "place_year", "exact_year", "required", "edition")
        if (self.group_by, self.date_policy, self.place_policy, self.repeat_policy) != expected:
            raise ValueError("Material rules must describe one compatible verification profile")
        return self


LEGACY_RULES = MaterialRules(material_type="archival_photo", group_by="place_year",
                             date_policy="exact_year", place_policy="required", repeat_policy="edition")


def supports_material_type(provider, material_type):
    catalogue = CATALOGUES.get(provider)
    return catalogue is not None and material_type in getattr(catalogue, "material_types", ("archival_photo",))


class SelectionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    providers: list[str] = Field(min_length=1, max_length=4)
    mcp_sources: dict[str, dict] | None = None
    rules: MaterialRules | verified_materials.VerifiedMaterialRules = LEGACY_RULES
    queries: list[Query] = Field(min_length=1, max_length=8)
    places: list[Query] = Field(default_factory=list, max_length=12)
    year_from: int = Field(default=1, ge=1, le=9999)
    year_to: int = Field(default=9999, ge=1, le=9999)
    first_topic: str | None = Field(default=None, min_length=1, max_length=400)
    first_queries: list[Query] = Field(default_factory=list, max_length=4)
    first_place: Query | None = None
    first_year: int | None = Field(default=None, ge=1, le=9999)
    min_frames: int = Field(default=3, ge=1, le=6)
    max_frames: int = Field(default=5, ge=1, le=6)


    @model_validator(mode="before")
    @classmethod
    def previous_single_source(cls, values):
        if not isinstance(values, dict):
            return values
        values = values.copy()
        if "provider" in values and "providers" not in values:
            values["providers"] = [values.pop("provider")]
        rules = values.get("rules")
        if isinstance(rules, dict) and rules.get("material_type") == "catalogued_object":
            values.setdefault("min_frames", 1)
            values.setdefault("max_frames", 1)
        return values


    @model_validator(mode="after")
    def approved_mcp_descriptors(self):
        providers = {source for source in self.providers if is_mcp(source)}
        descriptors = self.mcp_sources or {}
        if providers != set(descriptors) or providers and self.first_topic and not self.first_queries:
            raise ValueError("Configure one approved MCP descriptor per source and explicit first queries")
        for source, descriptor in descriptors.items():
            if not valid_source_id(source) or not schema_validator("SourceDescriptor").is_valid(descriptor):
                raise ValueError("Invalid MCP source descriptor")
            compact(descriptor)
            search, record = descriptor["search"], descriptor.get("record")
            if search["constants"].keys() & search["bindings"].keys() or (
                    record and record["id_argument"] in record["constants"]):
                raise ValueError("An approved binding cannot override a stored constant")
        if self.verified_rules:
            if len(providers) != len(self.providers):
                raise ValueError("Verified rules require reviewed evidence for every material source")
            for descriptor in descriptors.values():
                if not self.verified_rules.fact_fields.issubset(descriptor.get("verified_fact_fields", ())):
                    raise ValueError("A material source does not support all verified fields")
        return self

    @property
    def verified_rules(self):
        return self.rules if isinstance(self.rules, verified_materials.VerifiedMaterialRules) else None

    @property
    def catalogue_type(self):
        return "verified" if self.verified_rules else self.rules.material_type

    @property
    def exact_year(self):
        return self.verified_rules.exact_year if self.verified_rules else self.rules.date_policy == "exact_year"

    def supports_source(self, provider):
        if is_mcp(provider):
            return bool(self.mcp_sources and provider in self.mcp_sources and get_settings().postbridge_app_mode == "saas")
        return supports_material_type(provider, self.catalogue_type)


class DraftPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_task_id: UUID
    language: str = Field(pattern="^(ru|en)$")


class MaterialTaskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: str = Field(min_length=8, max_length=80, pattern=r"^[A-Za-z0-9:_-]+$")
    source: SelectionPolicy | None = None
    draft: DraftPolicy | None = None
    replace_task_id: UUID | None = None
    expected_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def material_error(code, message):
    return ValidationError(code=code, message=message, details={})


def task_hash(task):
    values = [task.channel_id, task.goal_text, task.editorial_instructions, task.schedule_cron,
              task.timezone, json.loads(task.task_config_json)]
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def source_task(db, tenant_id, task_id):
    task = db.get(AgentTaskOrm, str(task_id))
    if (task and task.tenant_id == tenant_id and task.mode == "topic_scout"
            and task.status != "archived" and json.loads(task.task_config_json).get("materials", {}).get("source")):
        return task
    raise material_error("MATERIAL_SOURCE_INVALID", "Choose a material selection task from this workspace")


def save_task(db, *, tenant_id, channel_id, goal_text, editorial_instructions, schedule_cron,
              timezone, config, created_by, mode, autonomy_mode, content_item_id,
              preserve_editorial_instructions=False):
    try:
        settings = MaterialTaskConfig.model_validate(config)
        if settings.replace_task_id and settings.source and "rules" not in settings.source.model_fields_set:
            prior = db.scalar(select(AgentTaskOrm).where(
                AgentTaskOrm.id == str(settings.replace_task_id), AgentTaskOrm.tenant_id == tenant_id,
                AgentTaskOrm.created_by == created_by).with_for_update().execution_options(populate_existing=True))
            if prior and (rules := json.loads(prior.task_config_json).get("materials", {}).get("source", {}).get("rules")):
                settings = MaterialTaskConfig.model_validate({**config, "source": {**config["source"], "rules": rules}})
        if (mode != "topic_scout" or not created_by or content_item_id or autonomy_mode != "draft_approval"
                or bool(settings.source) == bool(settings.draft)):
            raise ValueError
        ZoneInfo(timezone)
        if schedule_cron and (len(schedule_cron.split()) != 5 or not croniter.is_valid(schedule_cron)):
            raise ValueError
        if settings.source:
            source = settings.source
            if (any(not source.supports_source(provider) for provider in source.providers)
                    or len(source.providers) != len(set(source.providers)) or source.year_from > source.year_to or source.min_frames > source.max_frames
                    or (source.first_queries or source.first_place or source.first_year) and not source.first_topic
                    or source.first_year is not None and not source.year_from <= source.first_year <= source.year_to
                    or not source.exact_year and (
                        source.first_year is not None or (source.year_from, source.year_to) != (1, 9999))):
                raise ValueError
        if bool(settings.replace_task_id) != bool(settings.expected_hash) or settings.replace_task_id and not settings.source:
            raise ValueError
    except (ValueError, ZoneInfoNotFoundError, TypeError):
        raise material_error("MATERIAL_SCHEDULE_INVALID", "Check catalogue, search bounds, schedule and draft settings") from None
    channel = db.get(ChannelOrm, channel_id)
    if not channel or channel.tenant_id != tenant_id or channel.platform != "postbridge":
        raise material_error("MATERIAL_SCHEDULE_INVALID", "Choose a Postbridge editorial context in this workspace")
    if settings.draft:
        source_task(db, tenant_id, settings.draft.source_task_id)
    task_id = str(settings.replace_task_id or uuid5(NAMESPACE_URL, f"postbridge-material-task:{tenant_id}:{settings.request_key}"))
    # Lock on the stable parent when creating; all existing-task edits and occurrences lock the task.
    if not settings.replace_task_id:
        db.scalar(select(ChannelOrm.id).where(ChannelOrm.id == channel_id).with_for_update())
    task = db.scalar(select(AgentTaskOrm).where(AgentTaskOrm.id == task_id)
                     .with_for_update().execution_options(populate_existing=True))
    canonical = {"materials": settings.model_dump(mode="json", exclude={"replace_task_id", "expected_hash"})}
    if settings.source:
        if settings.source.rules == LEGACY_RULES:
            canonical["materials"]["source"].pop("rules")
        if not settings.source.mcp_sources:
            canonical["materials"]["source"].pop("mcp_sources")
    if task:
        if task.tenant_id != tenant_id or task.created_by != created_by or task.status == "archived":
            raise material_error("MATERIAL_SCHEDULE_INVALID", "Choose a material task you manage in this workspace")
        current = (task.channel_id, task.goal_text, task.editorial_instructions, task.schedule_cron,
                   task.timezone, json.loads(task.task_config_json))
        if settings.replace_task_id:
            prior = current[-1].get("materials", {})
            if not prior.get("source") or not isinstance(prior.get("request_key"), str):
                raise material_error("MATERIAL_SOURCE_INVALID", "Choose an existing material source schedule")
            canonical["materials"]["request_key"] = prior["request_key"]
            if preserve_editorial_instructions:
                editorial_instructions = task.editorial_instructions
        wanted = (channel_id, goal_text, editorial_instructions, schedule_cron, timezone, canonical)
        if current == wanted:
            return task
        if not settings.replace_task_id or not current[-1].get("materials", {}).get("source") or task_hash(task) != settings.expected_hash:
            raise material_error("MATERIAL_SCHEDULE_CHANGED", "Reload the existing material schedule before editing")
        if task.channel_id != channel_id:
            raise material_error("MATERIAL_SCHEDULE_INVALID", "Keep the same editorial context when editing materials")
    elif settings.replace_task_id:
        raise material_error("MATERIAL_SOURCE_INVALID", "The material schedule is unavailable")
    else:
        task = AgentTaskOrm(id=task_id, tenant_id=tenant_id, channel_id=channel_id, mode=mode,
            max_candidates_per_run=1, autonomy_mode=autonomy_mode, created_by=created_by, status="active")
        db.add(task)
    task.goal_text, task.editorial_instructions = goal_text, editorial_instructions
    task.schedule_cron, task.timezone = schedule_cron, timezone
    task.task_config_json = json.dumps(canonical)
    task.next_run_at = next_run_at_from_cron(schedule_cron, timezone=timezone) if task.status == "active" else None
    db.flush()
    return task


def _utc(value):
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def enqueue(db, task_id, tenant_id, *, scheduled=False, occurrence_key=None, now=None):
    now = now or datetime.now(UTC)
    task = db.scalar(select(AgentTaskOrm).where(AgentTaskOrm.id == task_id, AgentTaskOrm.tenant_id == tenant_id)
                     .with_for_update(skip_locked=scheduled).execution_options(populate_existing=True))
    config = json.loads(task.task_config_json).get("materials") if task else None
    if not config or task.status == "archived":
        return None
    if scheduled and (task.status != "active" or not task.next_run_at or _utc(task.next_run_at) > now):
        return None
    key = f"slot:{_utc(task.next_run_at).isoformat()}" if scheduled else f"manual:{occurrence_key or uuid4()}"
    run_id = str(uuid5(NAMESPACE_URL, f"postbridge-material-run:{task.id}:{key}"))
    if existing := db.get(AgentRunOrm, run_id):
        return existing
    graph = SOURCE_GRAPH if config.get("source") else DRAFT_GRAPH
    active = db.scalar(select(AgentRunOrm.id).where(AgentRunOrm.agent_task_id == task.id,
        AgentRunOrm.status == "queued", AgentRunOrm.graph_name.in_(MATERIAL_GRAPHS)).limit(1))
    run = AgentRunOrm(id=run_id, tenant_id=tenant_id, channel_id=task.channel_id, agent_task_id=task.id,
        graph_name=graph, trigger_type="scheduled" if scheduled else "manual", user_request=task.goal_text,
        status="cancelled" if active else "queued", completed_at=now if active else None,
        error_code="MATERIAL_RUN_OVERLAP" if active else None,
        error_message="A material run is already pending" if active else None,
        trace_json=json.dumps({"material_request": config, "editorial_instructions": task.editorial_instructions}))
    db.add(run)
    db.flush()
    if not active and graph == DRAFT_GRAPH:
        try:
            bundle = claim(db, tenant_id, config["draft"]["source_task_id"], task.id, run.id)
            trace = json.loads(run.trace_json)
            run.trace_json = json.dumps({**trace, "material_selection": bundle})
        except PostbridgeError as exc:
            _finish(run, exc)
    task.last_run_at = now
    if scheduled:
        task.next_run_at = next_run_at_from_cron(task.schedule_cron, base=now, timezone=task.timezone)
    return run


def _policy_revision(config):
    if config.get("rules") == LEGACY_RULES.model_dump():
        config = {key: value for key, value in config.items() if key != "rules"}
    return sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def _ready(db, tenant_id, source_task_id):
    return select(MaterialSelectionOrm).join(AgentRunOrm, AgentRunOrm.id == MaterialSelectionOrm.id).where(
        MaterialSelectionOrm.tenant_id == tenant_id, MaterialSelectionOrm.source_task_id == source_task_id,
        AgentRunOrm.status == "completed")


def claim(db, tenant_id, source_task_id, task_id, run_id, *, for_video=False):
    previous = db.get(MaterialSelectionUseOrm, run_id)
    if previous:
        selected = db.get(MaterialSelectionOrm, previous.selection_id)
        if selected and selected.tenant_id == tenant_id and previous.task_id == task_id:
            return selected.snapshot
        raise material_error("MATERIAL_SOURCE_INVALID", "The selection does not belong to this run")
    source = source_task(db, tenant_id, source_task_id)
    source_config = json.loads(source.task_config_json)["materials"]["source"]
    revision = _policy_revision(source_config)
    seen = select(MaterialSelectionUseOrm.selection_id).where(MaterialSelectionUseOrm.task_id == task_id)
    ready = _ready(db, tenant_id, source_task_id).where(MaterialSelectionOrm.id.not_in(seen))
    authorized = {}
    verified_policy = (source_config.get("rules") or {}).get("version") == "material_rules.v2"
    if verified_policy:
        from postbridge.services.material_stock import source_authorizes_stock

        for provider in db.scalars(ready.with_only_columns(MaterialSelectionOrm.snapshot["provider"].as_string())
                                   .where(MaterialSelectionOrm.snapshot["source_revision"].as_string() == revision)
                                   .distinct()):
            try:
                authorized[provider] = source_authorizes_stock(source, {"provider": provider})
            except httpx.HTTPError:
                authorized[provider] = False
    lock_channel(db, tenant_id, source.channel_id)
    if verified_policy:
        db.refresh(source)
        current = (json.loads(source.task_config_json).get("materials") or {}).get("source")
        if source.status == "archived" or not current or _policy_revision(current) != revision:
            raise material_error("MATERIAL_NOT_READY", "The material selection settings changed")
    for selection in db.scalars(ready.order_by(AgentRunOrm.completed_at, MaterialSelectionOrm.id)
                                .execution_options(populate_existing=True)):
        if (selection.snapshot.get("source_revision") != revision or selection.snapshot.get("buffer_search")
                or (for_video and verified_materials.has_retired_video_source(selection.snapshot))):
            continue
        frames = selection.snapshot["frames"]
        ids = {frame["asset_id"] for frame in frames}
        managed = set(db.scalars(select(MediaAssetOrm.id).where(MediaAssetOrm.tenant_id == tenant_id,
                                                                  MediaAssetOrm.id.in_(ids))))
        if ids == managed and frames:
            if verified_materials.is_verified(selection.snapshot) and not authorized.get(selection.snapshot["provider"]):
                raise material_error("MATERIAL_ACTOR_REVOKED", "The verified material source is not authorized")
            db.add(MaterialSelectionUseOrm(run_id=run_id, task_id=task_id, selection_id=selection.id))
            db.flush()
            return selection.snapshot
    raise material_error("MATERIAL_NOT_READY", "No unused verified selection with available files is ready for this schedule")


def _rejection(record, policy, *, first=False):
    if (record.license.rstrip("/") not in REUSABLE_LICENSES
            or (record.subject or policy.verified_rules) and not record.rights_evidence):
        return "MATERIAL_IMAGE_RIGHTS_UNVERIFIED"
    rules = policy.rules
    if policy.verified_rules:
        evidence = record.verified_evidence or {}
        rights = evidence.get("rights") or {}
        if rights.get("value") != record.license or (rights.get("url") or "")[:240] != record.rights_evidence:
            return "MATERIAL_IMAGE_RIGHTS_UNVERIFIED"
        facts = verified_materials.evidence_facts(record)
        year = facts.get("date.year")
        if (not rules.fact_fields.issubset(facts)
                or rules.date_precision and (evidence.get("date") or {}).get("precision") not in rules.date_precision
                or rules.exact_year and (policy.year_from, policy.year_to) != (1, 9999)
                and not policy.year_from <= year <= policy.year_to
                or first and policy.first_year is not None and policy.first_year != year):
            return "MATERIAL_FACTS_UNVERIFIED"
    elif rules.material_type == "catalogued_object":
        if not record.subject or record.record_url != record.subject.record_url or (
                record.record_url != record.subject.fact_source_url):
            return "MATERIAL_FACTS_UNVERIFIED"
    elif record.subject or not record.year or not record.place or not (
            policy.year_from <= record.year <= min(policy.year_to, datetime.now(UTC).year)):
        return "MATERIAL_FACTS_UNVERIFIED"
    if (policy.places and not any(mentions(record.place or "", place) for place in policy.places)
            or first and policy.first_place and not mentions(record.place or "", policy.first_place)):
        return "MATERIAL_PLACE_UNVERIFIED"


def _first_year(policy):
    if not policy.exact_year:
        return None
    if policy.first_year or policy.verified_rules:
        return policy.first_year
    dates = set(re.findall(r"\b[1-9]\d{3}\b", policy.first_topic or ""))
    return int(dates.pop()) if len(dates) == 1 else None


def _verified_image(data, mime):
    suffixes = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
    if mime not in suffixes or not 0 < len(data) <= 10_000_000:
        return False
    with TemporaryDirectory(prefix="postbridge-catalogue-image-") as directory:
        image = Path(directory) / f"asset.{suffixes[mime]}"
        image.write_bytes(data)
        try:
            return inspect_media(image)["kind"] == "image"
        except PostbridgeError as exc:
            if exc.code != "VIDEO_INVALID_MEDIA":
                raise
            return False


def _choose(catalog, policy, ready, *, provider, material_history, first, deadline, check_topic=None, rejected=None):
    used_digests = material_history.digests
    used_topics = {row.snapshot["edition_key"] for row in ready}
    if policy.verified_rules:
        used_topics.update(material_history.editions)
    searches = [tuple(policy.first_queries or [policy.first_topic])] if first else [(query,) for query in policy.queries]
    first_year = _first_year(policy) if first else None
    lookup_cache = {}
    object_mode = not policy.verified_rules and policy.rules.group_by == "object"
    rejected = {} if rejected is None else rejected

    def reject(code):
        rejected[code] = rejected.get(code, 0) + 1

    for phrases in dict.fromkeys(searches):
        if monotonic() >= deadline:
            break
        candidates = (item for phrase in phrases for item in catalog.search(phrase)[:18])
        matches = list(dict.fromkeys(candidates))[:36]
        groups = defaultdict(dict)
        theme = policy.first_topic if first else phrases[0]
        for item in matches:
            if monotonic() >= deadline:
                break
            if item not in lookup_cache:
                try:
                    lookup_cache[item] = catalog.photo(item)
                except CatalogItemRejected as exc:
                    reject(exc.code)
                    lookup_cache[item] = None
            record = lookup_cache[item]
            if not record:
                continue
            code = _rejection(record, policy, first=first)
            if code or (first_year and not policy.verified_rules and record.year != first_year):
                reject(code or "MATERIAL_FACTS_UNVERIFIED")
                continue
            if material_history.known_source(provider, record):
                reject(FILE_REPEAT)
                if check_topic:
                    check_topic(record.title, [record], match_sources=True)
                continue
            if policy.verified_rules:
                facts = verified_materials.evidence_facts(record)
                group = verified_materials.grouping(policy.verified_rules, facts, theme)
                if used_topics.intersection(verified_materials.legacy_editions(record, facts, theme)):
                    reject("MATERIAL_TOPIC_REPEAT")
                    continue
            else:
                group = (record.subject.id,) if object_mode else (normalize_text(record.place), record.year)
            groups[group][record.reference] = record
        for group, records in sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0])):
            if len(records) < policy.min_frames or monotonic() >= deadline:
                continue
            if policy.verified_rules:
                topic_key = verified_materials.edition_key(group[1])
            elif object_mode:
                topic_key = sha256(f"object:{group[0]}".encode()).hexdigest()
            else:
                place, year = group
                topic_key = sha256(f"{normalize_text(policy.first_topic if first else phrases[0])}:{place}:{year}".encode()).hexdigest()
            if topic_key in used_topics:
                if policy.verified_rules:
                    reject("MATERIAL_TOPIC_REPEAT")
                continue
            ordered = sorted(records.values(), key=lambda item: item.reference)
            if check_topic and not check_topic(policy.first_topic if first else ordered[0].title, ordered):
                continue
            photos = []
            digests = set()
            for record in ordered:
                if monotonic() >= deadline or len(photos) == policy.max_frames:
                    break
                data, mime = catalog.download(record)
                if not _verified_image(data, mime):
                    reject("MATERIAL_IMAGE_UNAVAILABLE")
                    continue
                digest = sha256(data).hexdigest()
                if digest in used_digests or digest in digests:
                    reject(FILE_REPEAT)
                    continue
                photos.append((record, data, mime, digest))
                digests.add(digest)
            if len(photos) >= policy.min_frames:
                return topic_key, policy.first_topic if first else photos[0][0].title, photos, phrases
    return None


def find_selection(policy, ready, material_history=None):
    if material_history is None:
        material_history = MaterialHistory(ready)
    attempts = []
    unavailable = set()
    phases = (True, False) if not ready and policy.first_topic else (False,)
    deadline = monotonic() + 76
    for first in phases:
        first_year = _first_year(policy) if first else None
        places = (policy.first_place,) if first and policy.first_place else tuple(policy.places)
        scope = CatalogueScope(places, first_year or policy.year_from, first_year or policy.year_to, policy.catalogue_type)
        for catalogue_id in policy.providers:
            if catalogue_id in unavailable:
                continue
            result = None
            rejected = {}
            evidence = {}
            try:
                if not supports_material_type(catalogue_id, policy.catalogue_type):
                    raise CatalogError("MATERIAL_CATALOG_UNAVAILABLE", "Catalogue is unavailable")
                local_deadline = min(deadline, monotonic() + 30)
                with open_catalogue(catalogue_id, scope, local_deadline) as catalogue:
                    result = _choose(catalogue, policy, ready, provider=catalogue_id, material_history=material_history,
                                     first=first, deadline=local_deadline, rejected=rejected)
                status = "ready" if result else FILE_REPEAT if FILE_REPEAT in rejected else "insufficient"
            except CatalogError as exc:
                unavailable.add(catalogue_id)
                status = exc.code
                evidence = exc.backoff_evidence()
            attempt = {"provider": catalogue_id, "status": status, "first_topic": first, **evidence}
            if rejected:
                attempt["rejections"] = rejected
            attempts.append(attempt)
            if result:
                edition, topic, photos, queries = result
                attempt["queries"] = queries
                return catalogue_id, edition, topic, photos, attempts
    detail = ", ".join(f"{item['provider']} ({item['status']})" for item in attempts)
    code = "MATERIAL_NO_VERIFIED_SELECTION"
    if attempts and all(attempt["status"] == CATALOGUE_BACKOFF for attempt in attempts):
        code = CATALOGUE_BACKOFF
    elif len(unavailable) == len(policy.providers):
        code = "MATERIAL_CATALOG_UNAVAILABLE"
    elif attempts and all(attempt["status"] == FILE_REPEAT for attempt in attempts):
        code = FILE_REPEAT
    raise CatalogError(code, f"No verified material selection ({detail})", attempts=attempts)


def _finish(run, exc=None):
    run.completed_at = datetime.now(UTC)
    if exc:
        run.status = "failed"
        run.error_code = exc.code
        run.error_message = (exc.message if isinstance(exc, PostbridgeError) else str(exc))[:512]


def _prepare(db, task, run, config):
    policy = SelectionPolicy.model_validate(config)
    ready = db.scalars(_ready(db, task.tenant_id, task.id)).all()
    history = MaterialHistory.for_channel(db, task.tenant_id, task.channel_id, task.id)
    provider, edition_key, topic, photos, attempts = find_selection(policy, ready, history)
    lock_channel(db, task.tenant_id, task.channel_id)
    if MaterialHistory.for_channel(db, task.tenant_id, task.channel_id, task.id).repeats(provider, photos):
        attempts[-1]["status"] = FILE_REPEAT
        raise CatalogError(FILE_REPEAT, "The selected file is already reserved on this source", attempts=attempts)
    snapshot = _save_selection(db, task, run, config, provider, edition_key, topic, photos)
    winner = attempts[-1]
    if not winner["first_topic"] and len(winner["queries"]) == 1:
        snapshot["source_search"] = {"query": winner["queries"][0], "actor_id": task.created_by}
    return {"material_selection": snapshot, "catalogue_attempts": attempts}


def _save_selection(db, task, run, config, provider, edition_key, topic, photos, *, theme=None):
    policy = SelectionPolicy.model_validate(config)
    subject = photos[0][0].subject
    frames = []
    for record, data, mime, digest in photos:
        stored = store_media_asset(db, tenant_id=task.tenant_id, data=data, content_type=mime,
                                   deduplicate=True, library_name=record.title, commit=False)
        frames.append({**record.model_dump(exclude={"image_url", "subject"}, exclude_none=True), "provider": provider,
                       "sha256": digest, "asset_id": stored["media_asset_id"]})
        if record.subject:
            frames[-1]["subject_id"] = record.subject.id
    snapshot = {"version": run.id, "source_task_id": task.id, "provider": provider, "edition_key": edition_key,
                "source_revision": _policy_revision(config),
                "topic": subject.title if subject else topic, "place": frames[0].get("place"), "year": frames[0].get("year"),
                "frames": frames}
    if policy.verified_rules:
        snapshot["verified_materials"] = verified_materials.snapshot_data(policy.verified_rules, frames, photos, theme)
        snapshot["year"] = verified_materials.evidence_facts(photos[0][0]).get("date.year")
    if subject:
        snapshot.update(rules=policy.rules.model_dump(), subject=subject.model_dump())
    db.add(MaterialSelectionOrm(id=run.id, tenant_id=task.tenant_id, source_task_id=task.id,
                                edition_key=edition_key, snapshot=snapshot))
    run.status = "completed"
    return snapshot


def validate_buffer_probes(config, probes):
    policy = SelectionPolicy.model_validate(config)
    if any(probe.source_id not in policy.providers or not policy.supports_source(probe.source_id)
           or probe.query not in policy.queries for probe in probes):
        raise material_error("MATERIAL_SOURCE_INVALID", "Select source and query pairs from the material schedule")
    return policy


class _TopicBlocked(Exception):
    def __init__(self, decision):
        self.decision = decision


def _record_buffer_search(db, source, consumer_id, attempts, *, code=None):
    run = AgentRunOrm(id=str(uuid4()), tenant_id=source.tenant_id, channel_id=source.channel_id,
        agent_task_id=source.id, graph_name=SOURCE_GRAPH, trigger_type="scheduled",
        status="failed" if code else "running", error_code=code, user_request=source.goal_text,
        trace_json=json.dumps({"result": {"catalogue_attempts": attempts, "consumer_task_id": consumer_id}}))
    db.add(run)
    db.flush()
    return run


def verify_for_buffer(db, tenant_id, source_task_id, probes, *, consumer_id, used_selection_ids, image_only,
                      search_audit=None):
    """Run the ordinary catalogue verification within the configured probe budget."""
    from postbridge.models.ready_release import ReadyReleaseBufferOrm
    from postbridge.services import material_stock
    from postbridge.services.topic_novelty import INDEX_PENDING, Topic, TopicHistory, lock_channel, selection_topic

    task = db.scalar(select(AgentTaskOrm).where(AgentTaskOrm.id == source_task_id,
        AgentTaskOrm.tenant_id == tenant_id).with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if task is None:
        return None, 0
    source_task(db, tenant_id, task.id)
    _assert_actor(task)
    consumer = db.get(AgentTaskOrm, consumer_id)
    ready_buffer = db.get(ReadyReleaseBufferOrm, consumer_id)
    if (not consumer or consumer.tenant_id != tenant_id or consumer.channel_id != task.channel_id
            or not ready_buffer or not ready_buffer.active or ready_buffer.channel_id != task.channel_id
            or ready_buffer.tenant_id != tenant_id or consumer.status != "active"):
        raise material_error("MATERIAL_SOURCE_INVALID", "The ready buffer is outside the material source channel")
    config = json.loads(task.task_config_json)["materials"]["source"]
    policy = validate_buffer_probes(config, probes)
    if image_only and policy.min_frames != 1:
        raise material_error("MATERIAL_SOURCE_INVALID", "An editorial cover needs a source policy that permits one image")
    history = db.scalars(_ready(db, tenant_id, task.id)).all()
    revision = _policy_revision(config)
    attempts = []
    blocked = []
    # Roll back the short savepoint on a miss so no channel lock is held during search.
    try:
        with db.begin_nested():
            reserved = material_stock.reserve_existing(db, task, ready_buffer, probes, revision=revision,
                image_only=image_only, used=used_selection_ids, blocked=blocked)
            if reserved:
                return reserved, 0
            raise material_stock.StockMiss
    except material_stock.StockMiss:
        pass
    if material_stock.source_pending(db, task, datetime.now(UTC)) or material_stock.active_refill(
            db, task, int(datetime.now(UTC).timestamp() * 1000), except_task=consumer_id):
        if search_audit is not None:
            search_audit["reason"] = material_stock.SOURCE_PENDING
        return None, 0
    deadline = monotonic() + 76
    comparison = TopicHistory(db, tenant_id, task.channel_id)
    file_history = MaterialHistory.for_channel(db, tenant_id, task.channel_id, task.id)
    for probe in probes:
        if monotonic() >= deadline:
            break
        scope = CatalogueScope(tuple(policy.places), policy.year_from, policy.year_to, policy.catalogue_type)
        candidate = policy.model_copy(update={"queries": [probe.query], **({"max_frames": 1} if image_only else {})})
        local_deadline = min(deadline, monotonic() + 30)
        rejections = []
        rejected = {}

        def check_topic(headline, records, *, match_sources=False):
            subject = records[0].subject
            decision = comparison.compare(Topic(subject.title if subject else headline, place=records[0].place or "",
                year=records[0].year, object_id=subject.id if subject else None,
                urls=tuple(record.record_url for record in records) if match_sources or subject else ()))
            if decision["decision"] == "repeat" or (decision["decision"] == "pending" and not match_sources):
                rejections.append(decision)
            return decision["decision"] == "fresh"

        try:
            with open_catalogue(probe.source_id, scope, local_deadline) as catalogue:
                result = _choose(catalogue, candidate, history, provider=probe.source_id, material_history=file_history,
                                 first=False, deadline=local_deadline, check_topic=check_topic, rejected=rejected)
            code = "ready" if result else FILE_REPEAT if FILE_REPEAT in rejected else "insufficient"
            evidence = {}
        except CatalogError as exc:
            result, code = None, exc.code
            evidence = exc.backoff_evidence()
        attempt = {"provider": probe.source_id, "query": probe.query, "status": code, **evidence}
        if rejected:
            attempt["rejections"] = rejected
        attempts.append(attempt)
        if rejections:
            blocked.extend(rejections)
            rejection = next((item for item in rejections if item["decision"] == "pending"), rejections[0])
            if not result and code in {"insufficient", FILE_REPEAT}:
                attempt["status"] = "topic_index_pending" if rejection["decision"] == "pending" else "topic_repeat"
            attempt["topic_novelty"] = rejection
        if result:
            edition, headline, photos, _ = result
            record = photos[0][0]
            subject = record.subject
            topic = Topic(subject.title if subject else headline, place=record.place or "", year=record.year,
                          urls=tuple(photo[0].record_url for photo in photos), object_id=subject.id if subject else None)
            try:
                # The last comparison and durable reservation share a channel lock, but
                # search and image downloads run outside that lock.
                with db.begin_nested():
                    lock_channel(db, tenant_id, task.channel_id)
                    decision = TopicHistory(db, tenant_id, task.channel_id).compare(topic)
                    if decision["decision"] != "fresh":
                        raise _TopicBlocked(decision)
                    if MaterialHistory.for_channel(db, tenant_id, task.channel_id, task.id).repeats(probe.source_id, photos):
                        attempt["status"] = FILE_REPEAT
                        continue
                    run = _record_buffer_search(db, task, consumer_id, attempts)
                    snapshot = _save_selection(db, task, run, config, probe.source_id, edition, headline, photos)
                    snapshot["buffer_search"] = {"task_id": consumer_id, "query": probe.query}
                    snapshot["topic_novelty"] = {**decision, "channel_id": task.channel_id, "policy_epoch": ready_buffer.policy_epoch}
                    _finish(run)
                    run.trace_json = json.dumps({"result": {"catalogue_attempts": attempts,
                        "material_selection": snapshot, "topic_novelty": decision}})
                    db.flush()
                    return (probe, snapshot), len(attempts)
            except _TopicBlocked as exc:
                blocked.append(exc.decision)
                status = "topic_index_pending" if exc.decision["decision"] == "pending" else "topic_repeat"
                attempt.update(status=status, topic_novelty=exc.decision)
    if blocked:
        pending = [item for item in blocked if item["decision"] == "pending"]
        code = INDEX_PENDING if pending else "READY_BUFFER_TOPIC_EXHAUSTED"
        run = _record_buffer_search(db, task, consumer_id, attempts, code=code)
        run.completed_at = datetime.now(UTC)
        decision = {
            "decision": "pending" if pending else "exhausted", "reason": code,
            "repeated_candidates": len(blocked) - len(pending), "pending_candidates": len(pending),
            "last_rejection": (pending or blocked)[-1],
        }
        run.trace_json = json.dumps({"result": {"consumer_task_id": consumer_id, "catalogue_attempts": attempts,
                                               "topic_novelty": decision}})
        if search_audit is not None:
            search_audit["reason"] = code
    elif any(attempt.get("rejections") or attempt["status"] == FILE_REPEAT for attempt in attempts):
        code = FILE_REPEAT if any(attempt["status"] == FILE_REPEAT for attempt in attempts) else "MATERIAL_NO_VERIFIED_SELECTION"
        _finish(_record_buffer_search(db, task, consumer_id, attempts, code=code),
                material_error(code, "Catalogue evidence or file rights could not be verified"))
        if search_audit is not None:
            search_audit["reason"] = code
    elif pauses := [attempt for attempt in attempts if attempt["status"] == CATALOGUE_BACKOFF]:
        _finish(_record_buffer_search(db, task, consumer_id, attempts, code=CATALOGUE_BACKOFF),
                material_error(CATALOGUE_BACKOFF, "Catalogue requested a pause before retrying"))
        if search_audit is not None:
            stamps = [pause["next_read_at_ms"] for pause in pauses if pause.get("next_read_at_ms")]
            search_audit["reason"] = CATALOGUE_BACKOFF
            if stamps:
                search_audit["next_read_at_ms"] = min(stamps)
    return None, len(attempts)


def source_lines(bundle, language):
    heading = "Источники" if language == "ru" else "Sources"
    lines = [f"{frame['creator'][:100]} · {frame['credit'][:100]} · {frame['license']} · {frame['record_url']}"
             for frame in bundle["frames"]]
    return f"{heading}\n" + "\n".join(dict.fromkeys(lines))


def publication_caption(bundle, language, description, addition=""):
    if verified_materials.is_verified(bundle):
        return "\n\n".join(part for part in (description, addition, source_lines(bundle, language)) if part)
    labels = {"ru": "Сделано в Postbridge", "en": "Made with Postbridge"}
    attribution = labels.get(language, labels["en"])
    if addition in labels.values():
        addition = ""
    return "\n\n".join(part for part in (description, addition, source_lines(bundle, language), attribution) if part)


def uses_verified_year(bundle, title, *texts):
    year = str(bundle["year"])
    pattern = r"\b\d{4}\b"
    known = {year, year.zfill(4)}
    return (any(re.search(rf"\b{value}\b", title) for value in known)
            and all(value in known for text in (title, *texts) if text for value in re.findall(pattern, text)))


def create_verified_draft(db, task, bundle, language):
    urls = []
    for frame in bundle["frames"]:
        asset = db.get(MediaAssetOrm, frame["asset_id"])
        if not asset or asset.tenant_id != task.tenant_id:
            raise material_error("MATERIAL_NOT_READY", "A verified attachment is no longer available")
        urls.append(managed_media_url(asset.id, asset.object_key))
    subject = bundle.get("subject")
    if verified_materials.is_verified(bundle):
        _, publication = verified_materials.verified_copy(bundle, language)
        title = publication["title"]
        body = "\n\n".join((publication["description"], source_lines(bundle, language)))
    elif subject:
        from postbridge.services.material_object_copy import object_publication

        publication = object_publication(subject, language)
        title = publication["title"]
        body = publication_caption(bundle, language, publication["description"])
    else:
        title = bundle["topic"][:500]
        text = [f"{bundle['place']}, {bundle['year']}.", *(f"• {frame['title']}" for frame in bundle["frames"]),
                source_lines(bundle, language)]
        body = "\n\n".join(text)
    content = create_postbridge_content_item(db, tenant_id=task.tenant_id, author_user_id=task.created_by,
        title=title, content_md=body, content_plain=None, media_url=urls[0], media_urls=urls,
        summary=None, link_url=subject["record_url"] if subject else None, cta=None, tags=None, author=None,
        cover_image_url=None, status="draft")
    content.language = language
    extra = {**_load_extra(content.body_structured_json), "material_selection_version": bundle["version"]}
    if subject:
        extra["material_object_id"] = subject["id"]
    content.body_structured_json = _dump_extra(extra)
    return content


def _draft(db, task, run, config, bundle):
    content = create_verified_draft(db, task, bundle, DraftPolicy.model_validate(config).language)
    run.content_item_id, run.status = content.id, "awaiting_review"
    return {"material_selection": bundle, "content_item_id": content.id}


def _assert_actor(task):
    settings = get_settings()
    if settings.postbridge_app_mode != "saas":
        return
    with httpx.Client(timeout=10) as client:
        response = client.post(f"{settings.saas_base_url.rstrip('/')}/internal/agent/authorize-material-run",
            headers={"X-Core-Event-Token": settings.status_event_webhook_token},
            json={"tenant_id": task.tenant_id, "actor_id": task.created_by})
    if response.status_code == 401:
        raise material_error("MATERIAL_AUTH_SERVICE_UNAVAILABLE", "Workspace access could not be verified")
    if response.status_code in {403, 404}:
        raise material_error("MATERIAL_ACTOR_REVOKED", "The schedule owner no longer has workspace editing access")
    response.raise_for_status()


def process(db, run_id):
    run = db.get(AgentRunOrm, run_id)
    if not run or run.graph_name not in MATERIAL_GRAPHS or run.status != "queued":
        return
    if run.graph_name == SOURCE_GRAPH:
        from postbridge.services.material_mcp_context import has_mcp_source
        from postbridge.services.material_mcp_runs import process_source_run

        if has_mcp_source(json.loads(run.trace_json)["material_request"]["source"]):
            process_source_run(db, run)
            return
    task = db.scalar(select(AgentTaskOrm).where(AgentTaskOrm.id == run.agent_task_id,
        AgentTaskOrm.tenant_id == run.tenant_id).with_for_update(skip_locked=True))
    if not task:
        return
    db.refresh(run)
    if run.status != "queued":
        return
    run.started_at = datetime.now(UTC)
    trace = json.loads(run.trace_json)
    config = trace["material_request"]
    try:
        with db.begin_nested():
            if task.status == "archived":
                raise material_error("MATERIAL_SOURCE_INVALID", "The material schedule was archived before execution")
            if run.trigger_type == "scheduled" or run.graph_name == SOURCE_GRAPH:
                _assert_actor(task)
            if run.graph_name == SOURCE_GRAPH:
                result = _prepare(db, task, run, config["source"])
            else:
                result = _draft(db, task, run, config["draft"], trace["material_selection"])
        run.trace_json = json.dumps({"result": result})
        _finish(run)
    except (CatalogError, PostbridgeError) as exc:
        if isinstance(exc, CatalogError) and exc.attempts:
            run.trace_json = json.dumps({"result": {"catalogue_attempts": exc.attempts}})
        _finish(run, exc)
    except Exception as exc:
        attempts = trace.get("attempts", 0) + 1
        logger.warning("Material run %s attempt %d failed: %s", run.id, attempts, type(exc).__name__)
        run.trace_json = json.dumps({**trace, "attempts": attempts})
        if attempts >= 3:
            _finish(run, material_error("MATERIAL_PROCESSING_FAILED", "Material processing failed after three attempts"))
    db.commit()
