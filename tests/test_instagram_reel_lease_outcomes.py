"""Verify the provider's error evidence for a leased Reel before media_publish."""

from uuid import uuid4

import httpx
import pytest

from postbridge.api.schemas import InstagramCredentials
from postbridge.domain.errors import ExternalApiError
from postbridge.domain.models import ManagedPostMedia, PostPayload
from postbridge.infrastructure.media_storage import instagram_reel_object_key
from postbridge.integrations.instagram import publisher


@pytest.mark.parametrize(("scenario", "expected", "terminal"), [
    ("create-lost", "unknown", False),
    ("create-no-id", "unknown", False),
    ("create-rejected", "not_sent", False),
    ("poll-lost", "unknown", False),
    ("poll-502", "unknown", False),
    ("poll-pending", "unknown", False),
    ("poll-error", "not_sent", True),
    ("poll-expired", "not_sent", True),
])
def test_leased_reel_uses_only_verified_provider_terminal_evidence(monkeypatch, scenario, expected, terminal):
    tenant_id, asset_id = str(uuid4()), str(uuid4())
    url = f"https://media.example.test/core/media/{asset_id}"
    post = PostPayload("fixture", "caption", media_url=url, article_media={
        url: ManagedPostMedia(instagram_reel_object_key(tenant_id, asset_id), "video/mp4", 100),
    })
    calls = []

    def graph(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        calls.append(endpoint)
        if endpoint == "media":
            if scenario == "create-lost":
                raise httpx.ReadTimeout("unspecified create result", request=request)
            if scenario == "create-rejected":
                return httpx.Response(400, json={"error": {"message": "fixture rejected"}})
            return httpx.Response(200, json={} if scenario == "create-no-id" else {"id": "456"})
        assert endpoint == "456"
        if scenario == "poll-lost":
            raise httpx.ReadTimeout("unspecified poll result", request=request)
        if scenario == "poll-502":
            return httpx.Response(502)
        return httpx.Response(200, json={"status_code": {
            "poll-pending": "IN_PROGRESS", "poll-error": "ERROR", "poll-expired": "EXPIRED",
        }[scenario]})

    client = httpx.Client
    monkeypatch.setattr(publisher.httpx, "Client", lambda **options: client(transport=httpx.MockTransport(graph), **options))
    monkeypatch.setattr(publisher, "INSTAGRAM_CONTAINER_POLL_ATTEMPTS", 1)
    credentials = InstagramCredentials(access_token="fixture-token", instagram_user_id="123")
    with pytest.raises(ExternalApiError) as failure:
        publisher.InstagramPublisher().publish_post("123", post, credentials)
    assert failure.value.details["publication_outcome"] == expected
    assert (failure.value.details.get("provider_media_terminal") is True) is terminal
    assert not failure.value.retryable
    assert calls == (["media"] if scenario.startswith("create-") else ["media", "456"])
