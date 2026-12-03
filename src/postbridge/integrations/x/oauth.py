"""Refresh an existing X publishing grant before dispatch."""

import json
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from postbridge.api.schemas import XCredentials
from postbridge.config import get_settings
from postbridge.domain.errors import ExternalApiError
from postbridge.infrastructure.crypto.credentials import encrypt_credential_secret
from postbridge.integrations._credential_json import decode_json_object, optional_str, parse_optional_expires_at
from postbridge.integrations.x.credentials import decode_channel_credentials
from postbridge.models.domain import ChannelCredentialOrm, ChannelOrm

X_TOKEN_URL = "https://api.x.com/2/oauth2/token"


def _failure(reason: str, message: str, *, status_code: int | None = None) -> ExternalApiError:
    details = {"publication_outcome": "not_sent"}
    if status_code is not None:
        details["status_code"] = status_code
    return ExternalApiError(code=f"EXTERNAL_API_X_OAUTH_{reason}", message=message, source="x",
                            retryable=False, details=details)


def _refresh(secret: dict) -> tuple[dict, XCredentials]:
    token = optional_str(secret, "refresh_token")
    if not token:
        raise _failure("RECONNECT_REQUIRED", "Reconnect this X account to renew publishing access")
    settings = get_settings()
    if not settings.x_oauth_client_id:
        raise _failure("CLIENT_UNAVAILABLE", "The X OAuth client is not configured for this worker")

    data = {"grant_type": "refresh_token", "refresh_token": token}
    auth = None
    if settings.x_oauth_client_secret:
        auth = httpx.BasicAuth(settings.x_oauth_client_id, settings.x_oauth_client_secret)
    else:
        data["client_id"] = settings.x_oauth_client_id
    try:
        with httpx.Client(timeout=20, follow_redirects=False) as client:
            response = client.post(X_TOKEN_URL, data=data, auth=auth)
    except httpx.RequestError:
        raise _failure("REFRESH_UNCONFIRMED", "X did not confirm the OAuth refresh") from None
    if response.status_code == 408 or response.status_code >= 500:
        raise _failure("REFRESH_UNCONFIRMED", "X did not confirm the OAuth refresh",
                       status_code=response.status_code)
    if not response.is_success:
        raise _failure("REFRESH_REJECTED", "X rejected the OAuth refresh; check the connection",
                       status_code=response.status_code)
    try:
        result = response.json()
    except ValueError:
        result = None
    result = result if isinstance(result, dict) else {}
    access = optional_str(result, "access_token")
    rotated = optional_str(result, "refresh_token") if "refresh_token" in result else token
    lifetime = parse_optional_expires_at(result.get("expires_in"))
    expires = parse_optional_expires_at(int(datetime.now(UTC).timestamp()) + lifetime) if lifetime else None
    if not access or not rotated or expires is None:
        raise _failure("REFRESH_UNCONFIRMED", "X did not return a usable refreshed grant")
    return {**secret, "access_token": access, "refresh_token": rotated, "expires_at": expires}, XCredentials(
        access_token=access, expires_at=expires,
    )


def _read(row: ChannelCredentialOrm, channel: ChannelOrm) -> tuple[dict, XCredentials]:
    secret = decode_json_object(row) or {}
    access = optional_str(secret, "access_token")
    username = optional_str(secret, "username")
    if (row.status != "active" or not access
            or username and username.lstrip("@").casefold() != (channel.external_id or "").lstrip("@").casefold()):
        raise _failure("RECONNECT_REQUIRED", "Reconnect this X account to renew publishing access")
    stored_expiry = parse_optional_expires_at(secret.get("expires_at"))
    if stored_expiry is None and row.expires_at is not None:
        expiry = row.expires_at
        stored_expiry = int((expiry if expiry.tzinfo else expiry.replace(tzinfo=UTC)).timestamp())
    return secret, XCredentials(access_token=access, expires_at=stored_expiry)


def prepare_publish_credentials(
    session: Session, channel: ChannelOrm, row: ChannelCredentialOrm | None,
) -> XCredentials | None:
    if row is None or row.auth_type != "x_oauth":
        return decode_channel_credentials(row)
    _, credentials = _read(row, channel)
    if credentials.expires_at is None or credentials.expires_at > datetime.now(UTC).timestamp():
        return credentials

    # Match the reconnect path's channel-then-credential lock order. Re-read
    # after locking so a concurrent worker never spends the old refresh token.
    locked_channel = session.scalar(select(ChannelOrm).where(
        ChannelOrm.id == channel.id, ChannelOrm.tenant_id == channel.tenant_id, ChannelOrm.platform == "x",
    ).with_for_update().execution_options(populate_existing=True))
    if locked_channel is None or locked_channel.status != "connected":
        raise _failure("RECONNECT_REQUIRED", "The X connection is no longer active")
    locked_row = session.scalar(select(ChannelCredentialOrm).where(
        ChannelCredentialOrm.id == row.id, ChannelCredentialOrm.channel_id == locked_channel.id,
        ChannelCredentialOrm.tenant_id == locked_channel.tenant_id,
    ).with_for_update().execution_options(populate_existing=True))
    if locked_row is None or locked_row.auth_type != "x_oauth":
        raise _failure("RECONNECT_REQUIRED", "The X connection changed before the refresh")
    secret, credentials = _read(locked_row, locked_channel)
    if credentials.expires_at is None or credentials.expires_at > datetime.now(UTC).timestamp():
        return credentials
    updated, credentials = _refresh(secret)
    locked_row.encrypted_secret = encrypt_credential_secret(json.dumps(updated))
    session.commit()
    return credentials
