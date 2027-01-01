"""Grouping and public copy based on already verified material evidence."""

from hashlib import sha256
import json
from urllib.parse import urlsplit, urlunsplit
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from postbridge.domain.errors import ValidationError
from postbridge.integrations.material_catalog import normalize_text
from postbridge.integrations.material_mcp import compact
from postbridge.services.video_media import MAX_SCENE_CAPTION_LENGTH

FactField = Annotated[str, Field(pattern=(
    r"^(?:record\.identity|title|creator|object_type|date\.(?:text|year)|place\.label|facts\.[a-z][a-z0-9_]{0,47})$"
))]
RepeatField = Annotated[str, Field(pattern=(
    r"^(?:episode\.theme|record\.identity|title|creator|object_type|date\.(?:text|year)|place\.label|facts\.[a-z][a-z0-9_]{0,47})$"
))]
Precision = Literal["exact", "range", "approximate", "stated"]
SNAPSHOT = "verified_materials.v2"


class VerifiedMaterialRules(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["material_rules.v2"]
    required_facts: tuple[FactField, ...] = Field(min_length=1, max_length=12)
    date_precision: tuple[Precision, ...] = Field(default=(), max_length=4)
    group_by: tuple[FactField, ...] = Field(min_length=1, max_length=3)
    repeat_key: tuple[RepeatField, ...] = Field(min_length=1, max_length=4)

    @property
    def fact_fields(self):
        return set((*self.required_facts, *self.group_by, *self.repeat_key)) - {"episode.theme"}

    @property
    def exact_year(self):
        return "date.year" in self.fact_fields

    @model_validator(mode="after")
    def consistent(self):
        for fields in (self.required_facts, self.date_precision, self.group_by, self.repeat_key):
            if len(set(fields)) != len(fields):
                raise ValueError("Material rule entries must be distinct")
        if self.exact_year and self.date_precision and self.date_precision != ("exact",):
            raise ValueError("A verified year requires exact date precision")
        return self


def canonical_record(url):
    parts = urlsplit(url)
    host = parts.hostname.lower()
    authority = host if parts.port in (None, 443) else f"{host}:{parts.port}"
    return urlunsplit(("https", authority, parts.path or "/", "", ""))


def evidence_facts(record):
    evidence = record.verified_evidence or {}
    fields = {
        "record.identity": canonical_record(record.record_url),
        "title": record.title,
        "creator": record.creator,
        "object_type": evidence.get("object_type"),
    }
    date = evidence.get("date") or {}
    if date:
        fields["date.text"] = date["text"]
        start = date.get("start_year")
        if date["precision"] == "exact" and type(start) is int and start == date.get("end_year"):
            fields["date.year"] = start
    if evidence.get("place"):
        fields["place.label"] = evidence["place"]["label"]
    for fact in evidence.get("facts") or []:
        kind, value = fact["kind"], fact["value"]
        if kind in {"title", "creator"} or value is None:
            continue
        fields[f"facts.{kind}"] = value
    return {name: value for name, value in fields.items()
            if value is not None and (not isinstance(value, str) or value.strip())}


def key_values(fields, facts, theme):
    values = []
    for field in fields:
        value = theme if field == "episode.theme" else facts[field]
        if isinstance(value, str) and field != "record.identity":
            value = normalize_text(value) or value.strip().casefold()
        values.append([field, value])
    return values


def grouping(rules, facts, theme):
    return compact(key_values(rules.group_by, facts, theme)), compact(key_values(rules.repeat_key, facts, theme))


def edition_key(repeat):
    return sha256(compact(["material-edition.v2", json.loads(repeat)]).encode()).hexdigest()


def legacy_editions(record, facts, theme):
    """Match the old recipes by authoritative values, without rewriting receipts."""
    if record.place and (year := facts.get("date.year")) is not None:
        place = normalize_text(record.place)
        yield sha256(f"{normalize_text(theme)}:{place}:{year}".encode()).hexdigest()


def is_verified(bundle):
    return (bundle.get("verified_materials") or {}).get("version") == SNAPSHOT if bundle else False


def has_retired_object(bundle):
    """Recognize preserved legacy metadata without treating it as executable input."""
    return bool(bundle and bundle.get("subject") and not is_verified(bundle))


def require_current_video_evidence(bundle):
    if has_retired_object(bundle):
        raise ValidationError(code="VIDEO_MATERIAL_REVIEW_REQUIRED",
                              message="Choose a new selection with verified material evidence")


def snapshot_data(rules, frames, photos, theme):
    facts = [evidence_facts(record) for record, _, _, _ in photos]
    return {
        "version": SNAPSHOT,
        "group": key_values(rules.group_by, facts[0], theme),
        "repeat": key_values(rules.repeat_key, facts[0], theme),
        "frame_facts": [{"asset_id": frame["asset_id"], "facts": fields}
                        for frame, fields in zip(frames, facts, strict=True)],
    }


def _descriptions(bundle, language):
    entries = bundle["verified_materials"]["frame_facts"]
    frames = bundle["frames"]
    if (not entries or [entry["asset_id"] for entry in entries] != [frame["asset_id"] for frame in frames]
            or any(not frame.get("sha256") or not frame.get("rights_evidence") for frame in frames)):
        raise ValidationError(code="MATERIAL_NOT_READY", message="Approved material evidence is incomplete")
    label = "Дата по источнику" if language == "ru" else "Date as recorded"
    result = {}
    for entry in entries:
        facts = entry["facts"]
        title = facts["title"]
        date = facts.get("date.text")
        date_note = f"{label} — {date}." if date else ""
        result[entry["asset_id"]] = title, date_note
    return result


def _scene_caption(title, date_note):
    caption = f"{title}. {date_note}" if date_note else title
    if len(caption) <= MAX_SCENE_CAPTION_LENGTH:
        return caption
    # Verified date text has its own 120-character limit. Keep the date legible
    # within the scene and leave the full title in narration and publication.
    suffix = f" {date_note}" if date_note else ""
    title_budget = MAX_SCENE_CAPTION_LENGTH - len(suffix) - 1
    return f"{title[:title_budget].rstrip()}…{suffix}"


def verified_copy(bundle, language, scenes=()):
    descriptions = _descriptions(bundle, language)
    title = next(iter(descriptions.values()))[0]
    description = "\n".join(dict.fromkeys(
        f"{name}. {date_note}" if date_note else name for name, date_note in descriptions.values()
    ))
    localized = [{**scene, "caption": _scene_caption(*descriptions[scene["asset_id"]]),
                  "narration_text": descriptions[scene["asset_id"]][0][:280]} for scene in scenes]
    return localized, {"title": title, "description": description}
