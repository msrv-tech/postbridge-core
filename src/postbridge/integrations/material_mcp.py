"""The Core side of the hosted, occurrence-scoped material probe protocol."""

from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from time import time
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5
import json
import re
import subprocess

import httpx
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from postbridge.config import get_settings
from postbridge.integrations.material_catalog import (
    CatalogError, CatalogItemRejected, CatalogueDate, CatalogueSubject, MaterialRecord,
)
from postbridge.integrations.open_material_http import MAX_IMAGE_BYTES, MAX_METADATA_BYTES

VERSION = "material_mcp_probe.v2"
SOURCE_OVERLOADED = "MATERIAL_PROBE_SOURCE_OVERLOADED"
OCCURRENCE_ERRORS = {
    "MATERIAL_PROBE_UNAUTHORIZED": 401, "MATERIAL_PROBE_INVALID_CONTEXT": 404,
    "MATERIAL_PROBE_STALE": 409, "MATERIAL_PROBE_EXPIRED": 409,
    "MATERIAL_ACTOR_REVOKED": 403, "MATERIAL_AUTH_SERVICE_UNAVAILABLE": 503,
}
SOURCE_ERRORS = {
    "CUSTOM_MCP_PAID_REQUIRED": 402, "CUSTOM_MCP_ACCESS_DENIED": 403, "CUSTOM_MCP_NOT_FOUND": 404,
    "CUSTOM_MCP_REVIEW_REQUIRED": 409, "CUSTOM_MCP_REVISION_CONFLICT": 409,
    "CUSTOM_MCP_ARGUMENTS_INVALID": 422, "CUSTOM_MCP_UNSAFE_ADDRESS": 422,
    "CUSTOM_MCP_BUSY": 503, "CUSTOM_MCP_SOURCE_FAILED": 502,
    SOURCE_OVERLOADED: 503, "MATERIAL_PROBE_SOURCE_BACKOFF": 503, "MATERIAL_PROBE_SOURCE_TIMEOUT": 504,
    "MATERIAL_PROBE_SOURCE_UNRESOLVED": 409, "MATERIAL_PROBE_EVIDENCE_INVALID": 422,
}
IMAGE_FORMATS = {
    "image/jpeg": ("jpeg_pipe", b"\xff\xd8\xff"),
    "image/png": ("png_pipe", b"\x89PNG\r\n\x1a\n"),
    "image/webp": ("webp_pipe", b"RIFF"),
}


class OccurrenceStopped(Exception):
    """Stop the complete occurrence before accepting more source data."""

    def __init__(self, code="MATERIAL_PROBE_STALE"):
        super().__init__(code)
        self.code = code


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@lru_cache
def schema_validator(name):
    schema = json.loads(Path(__file__).with_suffix(".schema.json").read_text())
    return Draft202012Validator({**schema, "$ref": f"#/$defs/{name}"},
                                format_checker=Draft202012Validator.FORMAT_CHECKER)


def is_mcp(source):
    return isinstance(source, str) and source.startswith("mcp:")


def valid_source_id(source):
    try:
        return is_mcp(source) and str(UUID(source[4:])) == source[4:]
    except ValueError:
        return False


def probe_id(identity):
    occurrence = identity["occurrence"]
    key = occurrence["run_id"] if occurrence["kind"] == "material_run" else [
        occurrence[name] for name in ("consumer_task_id", "refill_ticket_id", "lease_until_ms", "policy_epoch", "policy_hash")
    ]
    name = [VERSION, identity["tenant_id"], identity["source_task_id"], identity["source_revision"],
            key, identity["source_id"], identity["query_slot"]["phase"], identity["query_slot"]["index"]]
    return str(uuid5(NAMESPACE_URL, compact(name)))


def _ref(kind, *ids):
    return sha256(compact([kind, *ids]).encode()).hexdigest()


def _evidence_url(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment
            or any(ch.isspace() or ch in '<>\\' for ch in value)):
        raise ValueError("Invalid public evidence URL")


def _invalid_constant(_):
    raise ValueError("Non-finite material probe JSON")


def _max_read(response, limit, deadline):
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=65536):
        if time() >= deadline:
            raise httpx.ReadTimeout("Material probe read exceeded its deadline")
        if len(body) + len(chunk) > limit:
            raise ValueError("Response exceeds the material probe limit")
        body.extend(chunk)
    return bytes(body)


def _candidate_records(source, candidate, scope, rejected):
    files = candidate.get("files") if isinstance(candidate, dict) else None
    if not isinstance(files, list) or not 1 <= len(files) <= 6:
        rejected("MATERIAL_FACTS_UNVERIFIED")
        return
    valid_files = []
    for file in files:
        if schema_validator("File").is_valid(file):
            valid_files.append(file)
        else:
            rejected("MATERIAL_IMAGE_UNAVAILABLE")
    if not valid_files or not schema_validator("Candidate").is_valid({**candidate, "files": valid_files}):
        rejected("MATERIAL_FACTS_UNVERIFIED")
        return
    record_id = candidate["record_id"]
    record_ref = _ref("material-record.v2", source, record_id)
    if candidate["record_ref"] != record_ref:
        raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
    date, place = candidate["date"], candidate["place"]
    try:
        _evidence_url(candidate["record_url"])
        for evidence in [date["evidence"], *(fact["evidence"] for fact in candidate["facts"]),
                         *([place["evidence"]] if place else [])]:
            _evidence_url(evidence["url"])
        if any(fact["value"] != fact["evidence"]["value"] for fact in candidate["facts"]):
            raise ValueError("Unmatched candidate fact")
        if not all(any(fact["kind"] == name and fact["value"] == candidate[name] for fact in candidate["facts"])
                   for name in ("title", "creator")):
            raise ValueError("Missing catalogue attribution")
        if date["evidence"]["value"] != date["text"] or place and place["evidence"]["value"] != place["label"]:
            raise ValueError("Unmatched date or place")
        dating = CatalogueDate.model_validate({key: value for key, value in date.items() if key != "evidence"})
        archive = scope.material_type == "archival_photo"
        generic = scope.material_type == "verified"
        if generic and len({fact["kind"] for fact in candidate["facts"]}) != len(candidate["facts"]):
            raise ValueError("Verified facts must be unambiguous")
        if archive:
            exact_year = re.fullmatch(r"\s*([0-9]{1,4})(?:\s*(?:CE|AD))?\s*", dating.text, re.IGNORECASE)
            if (not place or not exact_year or not dating.start_year or dating.start_year < 1
                    or int(exact_year[1]) != dating.start_year or dating.start_year != dating.end_year
                    or dating.precision != "exact"):
                raise ValueError("An archival record needs verified place and exact CE year")
        subject = None if archive or generic else CatalogueSubject(
            id=record_ref, record_url=candidate["record_url"], fact_source_url=candidate["record_url"],
            title=candidate["title"], creator=candidate["creator"], object_type=candidate["object_type"], date=dating)
    except (ValueError, ValidationError):
        rejected("MATERIAL_FACTS_UNVERIFIED")
        return
    for file in valid_files:
        file_ref = _ref("material-file.v2", source, record_id, file["file_id"])
        if file["file_ref"] != file_ref:
            raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
        try:
            _evidence_url(file["rights_evidence"]["url"])
            _evidence_url(file["image_url"])
            if file["rights_evidence"]["value"] != file["license_url"]:
                raise ValueError("Unmatched file license")
            record = MaterialRecord(reference=file_ref, record_url=candidate["record_url"], image_url=file["image_url"],
                title=candidate["title"], creator=candidate["creator"], credit=file["credit"], license=file["license_url"],
                year=dating.start_year if archive else None, place=place["label"] if place else None,
                catalog_date=dating.text, subject=subject, origin_url=candidate["record_url"],
                rights_evidence=file["rights_evidence"]["url"][:240],
                verified_evidence={"record_id": record_id, "file_id": file["file_id"], "record_ref": record_ref,
                    "date": date, "place": place, "facts": candidate["facts"], "rights": file["rights_evidence"],
                    **({"object_type": candidate["object_type"]} if generic else {})})
        except (ValueError, ValidationError):
            rejected("MATERIAL_IMAGE_RIGHTS_UNVERIFIED")
            continue
        yield record, file


def _decodes_image(data, mime, deadline):
    demuxer, signature = IMAGE_FORMATS[mime]
    remaining = deadline - time()
    if (remaining <= 0 or not data.startswith(signature) or mime == "image/webp" and data[8:12] != b"WEBP"):
        return False
    try:
        # Force the known still-image demuxer on bytes already received from SaaS.
        # FFmpeg cannot open files or network protocols from the image decoder.
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output",
                        "-protocol_whitelist", "pipe", "-max_alloc", "67108864", "-max_pixels", "16777216",
                        "-err_detect", "explode", "-threads", "1", "-f", demuxer, "-i", "pipe:0",
                        "-frames:v", "1", "-f", "null", "-"],
                       input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                       timeout=min(remaining, 5))
    except (OSError, subprocess.SubprocessError):
        return False
    return True


class McpCatalogue:
    """One already committed query. The only network peer is configured SaaS."""

    def __init__(self, identity, deadline_ms, scope, rejected):
        self.identity, self.scope, self.rejected = identity, scope, rejected
        self.id = probe_id(identity)
        self.deadline_ms = deadline_ms
        self.read_until = min(deadline_ms / 1000, time() + 30)
        self.records = {}

    def _call(self, op, file=None):
        settings = get_settings()
        remaining = self.read_until - time()
        if remaining <= 0:
            if time() >= self.deadline_ms / 1000:
                raise OccurrenceStopped("MATERIAL_PROBE_EXPIRED")
            raise CatalogError("MATERIAL_PROBE_SOURCE_TIMEOUT", "The source response timed out")
        if settings.postbridge_app_mode != "saas" or not settings.saas_base_url or not settings.status_event_webhook_token:
            raise OccurrenceStopped("MATERIAL_PROBE_UNAUTHORIZED")
        body = {**self.identity, "op": op, "deadline_at_ms": self.deadline_ms}
        if file:
            body["asset_ref"] = file["asset_ref"]
        endpoint = f"{settings.saas_base_url.rstrip('/')}/internal/agent/material-source-probes/{self.id}"
        try:
            with httpx.Client(timeout=min(remaining, 30), follow_redirects=False) as client:
                with client.stream("POST", endpoint, json=body,
                    headers={"X-Core-Event-Token": settings.status_event_webhook_token}) as response:
                    if response.status_code != 200:
                        error = json.loads(_max_read(response, 4096, self.read_until), parse_constant=_invalid_constant)
                        if (not schema_validator("ProbeError").is_valid(error) or error["probe_id"] != self.id):
                            raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
                        code = error["code"]
                        if error["scope"] == "source" and SOURCE_ERRORS.get(code) == response.status_code:
                            if code == SOURCE_OVERLOADED and op != "search":
                                raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
                            raise CatalogError(code, "The selected source did not complete")
                        if error["scope"] == "occurrence" and OCCURRENCE_ERRORS.get(code) == response.status_code:
                            raise OccurrenceStopped(code)
                        raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
                    if op == "search":
                        return json.loads(_max_read(response, MAX_METADATA_BYTES, self.read_until),
                                          parse_constant=_invalid_constant)
                    return self._asset(response, file)
        except httpx.TimeoutException:
            raise CatalogError("MATERIAL_PROBE_SOURCE_TIMEOUT", "The source response timed out") from None
        except httpx.HTTPError:
            raise OccurrenceStopped("MATERIAL_AUTH_SERVICE_UNAVAILABLE") from None
        except ValueError as exc:
            if isinstance(exc, CatalogError):
                raise
            raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT") from None

    def _asset(self, response, file):
        try:
            receipt = {"content-type": response.headers["Content-Type"],
                       "content-length": int(response.headers["Content-Length"]),
                       "x-material-sha256": response.headers["X-Material-SHA256"]}
            mime = receipt["content-type"]
            if not schema_validator("AssetHeaders").is_valid(receipt) or mime != file["media_type"]:
                return b"", ""
            data = _max_read(response, MAX_IMAGE_BYTES, self.read_until)
        except (KeyError, ValueError):
            return b"", ""
        if (len(data) != receipt["content-length"] or sha256(data).hexdigest() != receipt["x-material-sha256"]
                or not _decodes_image(data, mime, self.read_until)):
            return b"", ""
        return data, mime

    def search(self, _query):
        response = self._call("search")
        if (not isinstance(response, dict) or set(response) != {"version", "probe_id", "status", "candidates"}
                or response["version"] != VERSION or response["probe_id"] != self.id
                or not isinstance(response["candidates"], list) or response["status"] not in ("ok", "insufficient")
                or (response["status"] == "ok") != bool(response["candidates"]) or len(response["candidates"]) > 6):
            raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
        for candidate in response["candidates"]:
            for record, file in _candidate_records(self.identity["source_id"], candidate, self.scope, self.rejected):
                self.records.setdefault(record.reference, (record, file))
        return [(reference, "") for reference in self.records]

    def photo(self, lookup):
        return self.records[lookup[0]][0]

    def download(self, record):
        try:
            return self._call("asset", self.records[record.reference][1])
        except CatalogError as exc:
            self.rejected(exc.code)
            return b"", ""
