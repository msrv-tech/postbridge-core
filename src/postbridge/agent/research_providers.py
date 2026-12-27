"""Approved transport adapters for the explicit research policy."""

import json
from time import monotonic, time

import httpx
from pydantic import ValidationError as SchemaError

from postbridge.agent.research_wire import AttemptReceipt, AttemptRequest, Candidate
from postbridge.config import get_settings
from postbridge.domain.errors import ValidationError
from postbridge.integrations.material_mcp import _invalid_constant, _max_read

ATTEMPTS = "/internal/agent/web-evidence/attempts"
CONTEXT = "/internal/service/agent/web-evidence/attempts/{operation_id}/context"
MAX_TRANSPORT_SECONDS = 5
MAX_BODY = 128 * 1024


def stopped(code: str, description: str) -> ValidationError:
    return ValidationError(f"WEB_EVIDENCE_{code}", description)


def _timeout(deadline: float) -> float:
    return min(MAX_TRANSPORT_SECONDS, deadline - monotonic())


def _request(method, endpoint, *, deadline, headers=None, **options):
    remaining = _timeout(deadline)
    if remaining <= 0:
        return None, None
    headers = {"Accept-Encoding": "identity", **(headers or {})}
    try:
        # A redirect cannot safely transfer the configured service credential to
        # a different endpoint. Egress here is only to operator-configured hosts.
        with httpx.Client(timeout=remaining, follow_redirects=False, trust_env=False) as client:
            with client.stream(method, endpoint, headers=headers, **options) as response:
                if response.status_code != 200:
                    return response.status_code, None
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise stopped("INVALID_RECEIPT", "Research returned unsupported response encoding")
                raw = _max_read(response, MAX_BODY, time() + remaining)
                return response.status_code, json.loads(raw, parse_constant=_invalid_constant)
    except httpx.HTTPError:
        return None, None
    except (ValueError, RecursionError):
        raise stopped("INVALID_RECEIPT", "Research returned an invalid response") from None


def _local(request: AttemptRequest, *, start, query, deadline, max_candidates):
    settings = get_settings()
    if not start:
        return None  # The standalone adapter has no upstream readback.
    if not settings.agent_search_searxng_base_url:
        raise stopped("UNAVAILABLE", "The operator has not configured local research")
    headers = {"User-Agent": "Postbridge-Research/1"}
    if settings.agent_search_searxng_api_key:
        headers["Authorization"] = f"Bearer {settings.agent_search_searxng_api_key}"
    params = {"q": query, "format": "json"}
    if settings.agent_search_language:
        params["language"] = settings.agent_search_language
    status, payload = _request("GET", f"{settings.agent_search_searxng_base_url.rstrip('/')}/search",
                               deadline=deadline, params=params, headers=headers)
    if status != 200:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise stopped("INVALID_RECEIPT", "Local search returned an invalid response")
    if payload.get("unresponsive_engines"):
        raise stopped("UNAVAILABLE", "Local search did not return a definitive result")
    try:
        by_url: dict[str, Candidate] = {}
        for item in payload["results"][:max_candidates]:
            title = item.get("title")
            snippet = item.get("content")
            candidate = Candidate(url=item["url"], title=title[:240] if isinstance(title, str) else None,
                                  snippet=snippet[:1000] if isinstance(snippet, str) else None)
            by_url.setdefault(candidate.url, candidate)
    except (SchemaError, KeyError, TypeError, AttributeError):
        raise stopped("INVALID_RECEIPT", "Local search returned an invalid candidate") from None
    return AttemptReceipt(operation_id=request.operation_id, source_id=request.source_id,
                          query_slot=request.query_slot, state="ready" if by_url else "empty",
                          outbound="confirmed", candidates=list(by_url.values()))


def read_attempt(request: AttemptRequest, *, start: bool, query: str, deadline: float,
                 max_candidates: int) -> AttemptReceipt | None:
    if request.source_id == "local:search":
        return _local(request, start=start, query=query, deadline=deadline, max_candidates=max_candidates)
    settings = get_settings()
    if not settings.saas_base_url or not settings.status_event_webhook_token:
        raise stopped("UNAVAILABLE", "Hosted research is unavailable")
    endpoint = f"{settings.saas_base_url.rstrip('/')}{ATTEMPTS}"
    headers = {"X-Core-Event-Token": settings.status_event_webhook_token, "X-Tenant-Id": str(request.tenant_id)}
    if start:
        status, payload = _request("POST", endpoint, deadline=deadline, headers=headers,
                                   json=request.model_dump(mode="json"))
        if status in (400, 401, 403, 409, 422):
            raise stopped("BLOCKED", "Hosted research declined this attempt")
        if status == 200:
            try:
                return AttemptReceipt.model_validate(payload)
            except SchemaError:
                raise stopped("INVALID_RECEIPT", "Hosted research returned an invalid receipt") from None
    status, payload = _request("GET", f"{endpoint}/{request.operation_id}", deadline=deadline, headers=headers)
    if status in (400, 401, 403, 409, 422):
        raise stopped("BLOCKED", "Hosted research declined this receipt")
    if status == 200:
        try:
            return AttemptReceipt.model_validate(payload)
        except SchemaError:
            raise stopped("INVALID_RECEIPT", "Hosted research returned an invalid receipt") from None
    return None


def require_actor(tenant_id: str, actor_id: str, *, deadline: float) -> None:
    settings = get_settings()
    if settings.postbridge_app_mode != "saas":
        return
    if not settings.saas_base_url or not settings.status_event_webhook_token:
        raise stopped("UNAVAILABLE", "Hosted actor authorization is unavailable")
    status, payload = _request("POST", f"{settings.saas_base_url.rstrip('/')}/internal/agent/authorize-material-run",
                               deadline=deadline, headers={"X-Core-Event-Token": settings.status_event_webhook_token},
                               json={"tenant_id": tenant_id, "actor_id": actor_id})
    if status != 200 or payload != {"authorized": True}:
        raise stopped("BLOCKED", "Current research owner is not authorized")
