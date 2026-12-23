"""Normalized recording and rights information returned by a material catalogue."""
from dataclasses import dataclass
from html import unescape
import re
from typing import Literal, Protocol
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator


class CatalogueDate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(min_length=1, max_length=120)
    start_year: int | None = Field(default=None, ge=-12000, le=9999)
    end_year: int | None = Field(default=None, ge=-12000, le=9999)
    precision: Literal["exact", "range", "approximate", "stated"]

    @model_validator(mode="after")
    def ordered(self):
        if self.start_year is not None and self.end_year is not None and self.start_year > self.end_year:
            raise ValueError("Catalogue date bounds are inverted")
        return self


class CatalogueSubject(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=120)
    record_url: str
    title: str = Field(min_length=1, max_length=220)
    object_type: str = Field(min_length=1, max_length=100)
    creator: str | None = Field(default=None, max_length=150)
    date: CatalogueDate
    fact_source_url: str
    medium: str | None = Field(default=None, max_length=150)


def stated_date(text, start, end):
    """Retain the institution's language and order, including signed years."""
    if re.fullmatch(r"(?:unknown|undated|date unknown|n\.?\s*d\.?)[.!]?", text, re.I):
        raise ValueError("The catalogue does not state a date")
    start = start if type(start) is int and start else None
    end = end if type(end) is int and end else None
    if re.search(r"\b(?:ca|circa|around|about|approx|approximately|probably|possibly|before|after)\b", text, re.I):
        precision = "approximate"
    elif start is not None and end is not None and start != end:
        precision = "range"
    elif start is not None and start == end and re.fullmatch(r"\s*[0-9]{1,4}(?:\s*(?:BCE|BC|CE|AD))?\s*", text, re.I):
        precision = "exact"
    else:
        precision = "stated"
    return CatalogueDate(text=text, start_year=start, end_year=end, precision=precision)


class CatalogItemRejected(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class MaterialRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    reference: str = Field(min_length=1, max_length=512)
    record_url: str
    image_url: str
    title: str = Field(min_length=1, max_length=240)
    year: int | None = Field(default=None, ge=1, le=9999)
    catalog_date: str = Field(min_length=1, max_length=120)
    place: str | None = Field(default=None, min_length=1, max_length=100)
    creator: str = Field(min_length=1, max_length=150)
    credit: str = Field(min_length=1, max_length=180)
    license: str
    origin_url: str | None = None
    subject: CatalogueSubject | None = None
    location_evidence: str | None = Field(default=None, max_length=300)
    rights_evidence: str | None = Field(default=None, max_length=240)
    verified_evidence: dict | None = None

    @field_validator("record_url", "image_url", "license", "origin_url")
    @classmethod
    def evidence_url(cls, value):
        if value is None:
            return value
        url = HttpUrl(value)
        if (url.scheme != "https" or url.username or url.password or len(value) > 360
                or any(ch.isspace() or ch in '<>\\' for ch in value)):
            raise ValueError("Material evidence must use a public HTTPS URL")
        return value


class CatalogError(ValueError):
    def __init__(self, code: str, message: str, *, attempts=None, next_read_at_ms: int | None = None):
        super().__init__(message)
        self.code = code
        self.attempts = attempts
        self.next_read_at_ms = next_read_at_ms

    def backoff_evidence(self):
        return {"next_read_at_ms": self.next_read_at_ms} if self.next_read_at_ms is not None else {}


@dataclass(frozen=True)
class CatalogueScope:
    places: tuple[str, ...] = ()
    year_from: int = 1
    year_to: int = 9999
    material_type: str = "archival_photo"


def plain(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value)).split())[:limit]


def normalize_text(value):
    text = normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"\w+", "".join(ch for ch in text if not 0x300 <= ord(ch) <= 0x36f)))


def mentions(text, place):
    normalized = normalize_text(place)
    return bool(normalized and f" {normalized} " in f" {normalize_text(text)} ")


class MaterialCatalog(Protocol):
    search_language: str

    def search(self, phrase: str) -> list[tuple[str, str]]: ...
    def photo(self, lookup: tuple[str, str]) -> MaterialRecord | None: ...
    def download(self, photo: MaterialRecord) -> tuple[bytes, str]: ...
