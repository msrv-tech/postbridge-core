"""Bounded wire types shared by scheduled web research and the Hosted broker."""

from datetime import datetime
import json
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

VERSION = "web_evidence.v1"
RESEARCH = "research"
MAX_CANDIDATES = 40
ScopedSource = Annotated[str, StringConstraints(pattern=r"^(local:search|mcp:[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12})$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class AttemptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal["web_evidence.v1"] = VERSION
    tenant_id: UUID
    task_id: UUID
    task_revision: Digest
    occurrence_id: UUID
    source_id: ScopedSource
    query_slot: int = Field(strict=True, ge=0)
    deadline_at_ms: int = Field(strict=True, gt=0)

    @property
    def operation_id(self):
        value = [self.version, str(self.tenant_id), str(self.task_id), self.task_revision,
                 str(self.occurrence_id), self.source_id, self.query_slot]
        return uuid5(NAMESPACE_URL, json.dumps(value, separators=(",", ":")))


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    url: str = Field(strict=True, min_length=1, max_length=2048)
    title: str | None = Field(default=None, strict=True, max_length=240)
    snippet: str | None = Field(default=None, strict=True, max_length=1000)
    published_at: datetime | None = None

    @field_validator("url")
    @classmethod
    def require_https_authority(cls, value):
        # Wire-level syntax only. A trusted public reader must resolve and
        # validate the endpoint before network use and on every redirect.
        if any(character.isspace() or ord(character) < 33 for character in value):
            raise ValueError("Invalid candidate URL")
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.fragment:
            raise ValueError("Require an HTTPS candidate URL without credentials or fragment")
        return value


class AttemptReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal["web_evidence.v1"] = VERSION
    operation_id: UUID
    source_id: ScopedSource
    query_slot: int = Field(strict=True, ge=0)
    state: Literal["ready", "empty", "unavailable", "unknown", "blocked"]
    outbound: Literal["confirmed", "not_started", "unknown"]
    candidates: list[Candidate] = Field(default_factory=list, max_length=MAX_CANDIDATES)

    @model_validator(mode="after")
    def consistent_state(self):
        expected = {
            "ready": {"confirmed"},
            "empty": {"confirmed"},
            "unavailable": {"confirmed", "not_started"},
            "unknown": {"unknown"},
            "blocked": {"confirmed", "not_started"},
        }
        if self.outbound not in expected[self.state] or (self.state == "ready") != bool(self.candidates):
            raise ValueError("Inconsistent attempt outcome")
        if len({item.url for item in self.candidates}) != len(self.candidates):
            raise ValueError("Duplicate candidate URL")
        return self

    def assert_bound(self, request: AttemptRequest, *, candidate_limit: int, now_ms: int):
        if (self.operation_id != request.operation_id or self.source_id != request.source_id
                or self.query_slot != request.query_slot or len(self.candidates) > candidate_limit
                or now_ms >= request.deadline_at_ms):
            raise ValueError("Attempt receipt cannot be applied")

    @property
    def allows_fallback(self):
        # A confirmed unavailable receipt must already be qualified by the
        # authoritative broker as a terminal, nonbillable result.
        return self.state in {"empty", "unavailable"}


class ResearchPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    sources: list[ScopedSource] = Field(max_length=4)
    source_revisions: dict[ScopedSource, Digest] = Field(default_factory=dict, max_length=4)

    @model_validator(mode="after")
    def reviewed_order(self):
        if len(set(self.sources)) != len(self.sources):
            raise ValueError("Choose distinct research sources")
        if set(self.source_revisions) != {source for source in self.sources if source != "local:search"}:
            raise ValueError("Every Hosted source needs an exact reviewed revision")
        return self
