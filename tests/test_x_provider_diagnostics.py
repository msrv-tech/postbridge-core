import logging

import httpx
import pytest

from postbridge.api.schemas import XCredentials
from postbridge.domain.errors import ExternalApiError
from postbridge.domain.models import PostPayload
from postbridge.integrations.x.publisher import XPublisher, _x_error
from postbridge.services.publication_delivery_state import text_failure_outcome


def test_x_create_403_keeps_only_safe_correlators_without_retry(monkeypatch, caplog):
    client = httpx.Client
    requests = []

    def reject(request):
        requests.append(request.url.path)
        return httpx.Response(403, headers={"x-transaction-id": "ee21ba900347bed8",
            "X-Request-ID": "Bearer credential", "Set-Cookie": "credential"},
            json={"type": "https://api.x.com/2/problems/client-forbidden", "title": "private text",
                  "detail": "Bearer credential", "errors": [{"code": 453, "message": "Other private text"}]})

    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(reject), **kw))
    with pytest.raises(ExternalApiError) as caught, caplog.at_level(logging.WARNING):
        XPublisher().publish_post("author", PostPayload("id", "Private draft"), XCredentials(access_token="credential"))
    assert text_failure_outcome(caught.value) == "unknown"
    assert caught.value.details == {"target_channel": "author", "status_code": 403,
        "provider_stage": "create_post", "provider_request_id": "ee21ba900347bed8",
        "provider_problem": "client-forbidden", "provider_codes": [453]}
    assert requests == ["/2/tweets"]
    assert "client-forbidden" in caplog.text and "ee21ba900347bed8" in caplog.text
    for private in ("Bearer", "credential", "private text", "Other private text", "Private draft"):
        assert private not in caplog.text and private not in repr(caught.value)


@pytest.mark.parametrize("body", [
    b"not-json",
    b'{"type":"https://external.example/2/problems/client-forbidden","code":true}',
    b'{"type":"https://api.x.com/2/problems/raw-value","code":"raw-value"}',
    b"x" * 17000,
])
def test_unrecognized_responses_keep_only_status_stage_and_retry_boundary(body, caplog):
    request = httpx.Request("POST", "https://api.x.com/2/media/upload")
    response = httpx.Response(400, headers={"x-request-id": "invalid value"}, content=body, request=request)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        response.raise_for_status()
    error = _x_error(caught.value, "author", before_dispatch=True)
    assert text_failure_outcome(error) == "not_sent"
    assert error.details == {"target_channel": "author", "status_code": 400,
                             "provider_stage": "media_upload", "publication_outcome": "not_sent"}
    assert "raw-value" not in caplog.text and "invalid value" not in caplog.text
