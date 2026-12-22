"""Measure the final managed-article provider requests with local fixtures."""
from dataclasses import dataclass
import json
from urllib.parse import parse_qs

import httpx
import pytest
import regex
from twitter_text import parse_tweet

from postbridge.api.schemas import BlueskyCredentials, MastodonCredentials, XCredentials
from postbridge.domain.errors import ExternalApiError
from postbridge.domain.models import ManagedPostMedia, PostPayload
from postbridge.integrations.bluesky.publisher import BlueskyPublisher
from postbridge.integrations.mastodon.publisher import MastodonPublisher
from postbridge.integrations.registry import adapt_post_dict_for_platform
from postbridge.integrations.text_rule.publish_text import bluesky_text, mastodon_length, mastodon_text, x_text
from postbridge.integrations.x.publisher import XPublisher
from postbridge.services.publication_delivery_state import text_failure_outcome

MEDIA_URL = "https://example.com/media/fixture.jpg"
LINK = "https://example.com/news/post-22222222222222222222222222222222222"
ALT_LINK = "https://example.org/library/photo?language=ru&set=7#article"
GRAPHEMES = regex.compile(r"\X")
HTTPX_CLIENT = httpx.Client


@dataclass(frozen=True)
class Provider:
    publisher: type
    credentials: object
    upload: str
    publish: str
    success_body: dict


PROVIDERS = {
    "bluesky": Provider(BlueskyPublisher, BlueskyCredentials(identifier="author.test", app_password="fixture",
        service_url="https://bluesky.example.test"), "/xrpc/com.atproto.repo.uploadBlob",
        "/xrpc/com.atproto.repo.createRecord", {"uri": "at://fixture/publication"}),
    "x": Provider(XPublisher, XCredentials(access_token="fixture"), "/2/media/upload", "/2/tweets",
                  {"data": {"id": "post-fixture"}}),
    "mastodon": Provider(MastodonPublisher, MastodonCredentials(access_token="fixture",
        instance_url="https://mastodon.example.test"), "/api/v2/media", "/api/v1/statuses", {"id": "post-fixture"}),
}


def capture(monkeypatch, platform, jpeg, *, status_limit=500, url_cost=23, lost=False, legacy_instance=False, instance_response=None):
    spec = PROVIDERS[platform]
    requests = []
    outbound = {}

    def image(key, *, max_bytes):
        assert key == "fixture-jpeg" and max_bytes == len(jpeg)
        return jpeg

    def request(req):
        path = req.url.path
        requests.append((req.method, path))
        if path.endswith("/instance"):
            assert req.method == "GET" and "authorization" not in req.headers
            if instance_response is not None:
                return instance_response()
            if legacy_instance and path == "/api/v2/instance":
                return httpx.Response(404)
            return httpx.Response(200, json={"configuration": {"statuses": {
                "max_characters": status_limit, "characters_reserved_per_url": url_cost,
            }}})
        assert req.method == "POST"
        if path.endswith("createSession"):
            return httpx.Response(200, json={"did": "did:plc:fixture", "accessJwt": "fixture"})
        if path == spec.upload:
            assert jpeg in req.content
            upload = {"bluesky": {"blob": {"ref": "picture"}}, "x": {"data": {"id": "picture"}},
                      "mastodon": {"id": "picture"}}
            return httpx.Response(200, json=upload[platform])
        assert path == spec.publish
        if platform == "bluesky":
            record = json.loads(req.content)["record"]
            assert record["embed"]["images"][0]["image"]["ref"] == "picture"
            outbound.update(record)
        elif platform == "x":
            data = json.loads(req.content)
            assert data["media"]["media_ids"] == ["picture"]
            outbound.update(data)
        else:
            data = parse_qs(req.content.decode())
            assert data["media_ids[]"] == ["picture"]
            outbound.update(text=data["status"][0])
        if lost:
            raise httpx.ReadTimeout("fixture interrupted after final write")
        return httpx.Response(200, json=spec.success_body)

    monkeypatch.setattr("postbridge.integrations.media_download.read_media_object", image)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: HTTPX_CLIENT(
        transport=httpx.MockTransport(request), **kwargs))
    return spec, requests, outbound


def article(text, link, byte_size):
    return PostPayload("fixture-article", text, media_url=MEDIA_URL, link_url=link,
                       article_media={MEDIA_URL: ManagedPostMedia("fixture-jpeg", "image/jpeg", byte_size)})


@pytest.mark.parametrize(("platform", "stored", "old"), [("bluesky", 364, 301), ("x", 340, 282), ("mastodon", 565, 502)])
@pytest.mark.parametrize("second_profile", [False, True])
def test_final_wire_preserves_one_complete_link_and_native_photo(monkeypatch, platform, stored, old, second_profile):
    byte_size = 215673 if second_profile else 198765
    jpeg = b"\xff\xd8\xff" + b"\0" * (byte_size - 3)
    limit, cost = (140, 19) if second_profile else (500, 23)
    spec, requests, record = capture(monkeypatch, platform, jpeg, status_limit=limit, url_cost=cost,
                                     legacy_instance=second_profile)
    if second_profile:
        link = ALT_LINK
        text = f"Снимок 👨‍👩‍👧‍👦\n{link}\n" + ("照片 e\u0301 — архивный снимок " * 34) + f"\n{link}"
    else:
        link = LINK
        prefix = ("Workshop photo for readers. " * 21)[:stored - len(link)]
        prefix = prefix[:-1] + " "
        if platform == "bluesky":
            prefix = prefix[:298] + " " + prefix[299:]
        text = prefix + link
        cap = {"bluesky": 300, "x": 280, "mastodon": 500}[platform]
        broken = text[:cap - 1].rstrip() + "..."
        assert len(text) == stored and len(broken) == old and link not in broken
    payload = article(text, link, byte_size)
    assert spec.publisher().publish_post("fixture", payload, spec.credentials)
    assert requests.count(("POST", spec.upload)) == requests.count(("POST", spec.publish)) == 1
    final = record["text"]
    assert final.count(link) == 1 and final.endswith(link)
    assert payload.text == text
    if platform == "bluesky":
        assert len(GRAPHEMES.findall(final)) <= 300 and len(final.encode()) <= 3000
        facet, = record["facets"]
        start, end = facet["index"]["byteStart"], facet["index"]["byteEnd"]
        assert final.encode()[start:end].decode() == link
        assert facet["features"][0]["uri"] == link
        if second_profile:
            assert start > final.index(link)
    elif platform == "x":
        assert parse_tweet(final).valid and parse_tweet(final).weightedLength <= 280
    else:
        assert mastodon_length(final, cost) <= limit
        assert requests[0] == ("GET", "/api/v2/instance")
        if second_profile:
            assert requests[1] == ("GET", "/api/v1/instance")


@pytest.mark.parametrize("platform", PROVIDERS)
def test_unknown_publish_error_never_resends_inside_adapter(monkeypatch, platform):
    jpeg = b"\xff\xd8\xfffixture"
    spec, requests, record = capture(monkeypatch, platform, jpeg, lost=True)
    text = "Short unchanged caption\n\n" + ALT_LINK
    with pytest.raises(ExternalApiError) as raised:
        spec.publisher().publish_post("fixture", article(text, ALT_LINK, len(jpeg)), spec.credentials)
    assert text_failure_outcome(raised.value) == "unknown"
    assert record["text"] == text
    assert requests.count(("POST", spec.publish)) == 1


@pytest.mark.parametrize("platform", PROVIDERS)
def test_bad_canonical_link_blocks_before_any_provider_write(monkeypatch, platform):
    jpeg = b"\xff\xd8\xfffixture"
    spec, requests, _ = capture(monkeypatch, platform, jpeg)
    with pytest.raises(ExternalApiError) as raised:
        spec.publisher().publish_post("fixture", article("Caption", "file:///private", len(jpeg)), spec.credentials)
    assert text_failure_outcome(raised.value) == "not_sent"
    assert all(method != "POST" for method, _ in requests)


def test_provider_specific_budgets_handle_urls_nfc_emoji_and_bytes():
    family = "👨‍👩‍👧‍👦"
    expensive = family * 125 + "\n\n" + ALT_LINK
    assert len(GRAPHEMES.findall(expensive)) < 300 < len(expensive)
    assert len(expensive.encode()) > 3000
    candidate = bluesky_text(expensive, ALT_LINK)
    assert len(candidate.encode()) <= 3000 and candidate.endswith(ALT_LINK)
    assert candidate.split(" …")[0].removesuffix("\n\n").replace(family, "") in ("", ALT_LINK)

    x_boundary = "界" * 126 + family + "e\u0301\n\n" + ALT_LINK
    assert parse_tweet(x_boundary).weightedLength == 280
    assert x_text(x_boundary, ALT_LINK) == x_boundary
    assert parse_tweet(x_text("界" + x_boundary, ALT_LINK)).weightedLength <= 280

    mastodon_boundary = "x" * (500 - 23 - 2) + "\n\n" + ALT_LINK
    assert len(mastodon_boundary) > 500 and mastodon_length(mastodon_boundary, 23) == 500
    assert mastodon_text(mastodon_boundary, ALT_LINK) == mastodon_boundary
    assert mastodon_length("👩🏿‍💻 @reader@example.org " + ALT_LINK, 23) == 33


@pytest.mark.parametrize("platform", PROVIDERS)
def test_rule_adaptation_preserves_the_link_before_final_delivery(platform):
    long = "Read the photo handbook. " * 35 + ALT_LINK
    adapted = adapt_post_dict_for_platform({"text": long, "link_url": ALT_LINK}, platform)
    assert adapted.count(ALT_LINK) == 1 and adapted.endswith(ALT_LINK)
    assert adapt_post_dict_for_platform({"text": adapted, "link_url": ALT_LINK}, platform) == adapted


@pytest.mark.parametrize("instance_response,expected_gets", [
    (lambda: httpx.Response(200, json={"version": "3.3.0"}), 2),
    (lambda: httpx.Response(503), 1),
])
def test_mastodon_uses_standard_budget_when_instance_limits_are_unavailable(monkeypatch, instance_response, expected_gets):
    jpeg = b"\xff\xd8\xfffixture"
    spec, requests, record = capture(monkeypatch, "mastodon", jpeg, instance_response=instance_response)
    text = "Short unchanged caption\n\n" + ALT_LINK
    assert spec.publisher().publish_post("fixture", article(text, ALT_LINK, len(jpeg)), spec.credentials)
    assert record["text"] == text
    assert len([path for method, path in requests if method == "GET"]) == expected_gets
    assert requests[-1] == ("POST", spec.publish)


def test_mastodon_respects_smaller_advertised_limit_if_url_cost_is_missing(monkeypatch):
    jpeg = b"\xff\xd8\xfffixture"
    spec, _, record = capture(monkeypatch, "mastodon", jpeg, instance_response=lambda: httpx.Response(
        200, json={"configuration": {"statuses": {"max_characters": 90}}},
    ))
    text = "Caption " * 18
    assert spec.publisher().publish_post("fixture", article(text, ALT_LINK, len(jpeg)), spec.credentials)
    assert mastodon_length(record["text"], 23) == 90
    assert record["text"].endswith(ALT_LINK)
