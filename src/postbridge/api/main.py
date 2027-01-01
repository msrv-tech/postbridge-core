from postbridge.api.video_studio import router as video_router, selfhost_router as video_selfhost_router
from postbridge.api.agent_internal import router as agent_internal_router
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import json
from pathlib import Path
from xml.sax.saxutils import escape
from uuid import uuid4

import sentry_sdk
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse,
)
from postbridge.api.app_public import public_router as app_public_public_router
from postbridge.api.app_public import router as app_public_router
from postbridge.api.live_sync import router as live_sync_router
from postbridge.api.publication_internal import router as publication_internal_router
from postbridge.api.ready_release import router as ready_release_router
from postbridge.api.service_internal import router as service_internal_router
from postbridge.botkit.platforms.telegram.runtime import setup_telegram_bot_webhook
from postbridge.config import get_settings, validate_base_settings
from sqlalchemy import func, select

from postbridge.db import RssFeedItemOrm, SESSION_LOCAL, init_db
from postbridge.domain.errors import InternalError, PostbridgeError, ValidationError
from postbridge.i18n import get_i18n
from postbridge.infrastructure.media_storage import instagram_reel_key_identity, open_sized_media_object, read_media_object
from postbridge.models.domain import MediaAssetOrm, TenantOrm
from postbridge.observability.metrics import export_prometheus
from sentry_sdk.integrations.fastapi import FastApiIntegration


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Application lifespan context: validate settings and initialize the database."""
    settings = get_settings()
    if settings.sentry_dsn:
        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            environment=settings.app_env,
            traces_sample_rate=settings.sentry_traces_sample_rate,
            integrations=[FastApiIntegration()],
        )
    validate_base_settings(settings)
    init_db()
    yield


app = FastAPI(title="postbridge-core", version="0.1.2", lifespan=lifespan)
setup_telegram_bot_webhook(app)
app.include_router(app_public_public_router)
app.include_router(app_public_router)
app.include_router(live_sync_router)
app.include_router(publication_internal_router)
app.include_router(ready_release_router)
app.include_router(service_internal_router)
app.include_router(agent_internal_router)
app.include_router(video_router)
app.include_router(video_selfhost_router)


def _media_storage_dir() -> Path:
    """Local media directory aligned with get_settings().media_storage_path."""
    s = get_settings()
    raw = (s.media_storage_path or "").strip() or "/var/postbridge/media"
    return Path(raw)


class _ManagedMediaStream(StreamingResponse):
    def __init__(self, chunks, *, storage_reader, headers: dict[str, str]):
        super().__init__(chunks, media_type="video/mp4", headers=headers)
        self.storage_reader = storage_reader

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.storage_reader.__exit__(None, None, None)


def _read_reel_for_delivery(asset_id: str, *, local_key: str | None = None) -> tuple[str, int] | None:
    from postbridge.services.publication_media_lifecycle import can_serve_publication_media

    with SESSION_LOCAL() as session:
        asset = session.get(MediaAssetOrm, asset_id)
        if (asset is None or asset.content_type != "video/mp4"
                or instagram_reel_key_identity(asset.object_key) != (asset.tenant_id, asset.id)
                or (local_key is not None and asset.object_key != local_key)
                or not can_serve_publication_media(session, tenant_id=asset.tenant_id, asset_id=asset.id)):
            return None
        return asset.object_key, asset.byte_size


def _serve_reel(asset_id: str, *, download: bool, local_key: str | None = None) -> Response:
    reel = _read_reel_for_delivery(asset_id, local_key=local_key)
    if reel is None:
        raise HTTPException(status_code=404, detail="error.http.not_found")
    object_key, byte_size = reel
    storage_reader = open_sized_media_object(object_key, expected_bytes=byte_size)
    headers = {"Cache-Control": "no-store", "Content-Length": str(byte_size)}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="postbridge-video.mp4"'
    try:
        chunks = storage_reader.__enter__()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="error.http.not_found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail="error.http.media_unavailable") from exc
    return _ManagedMediaStream(chunks, storage_reader=storage_reader, headers=headers)


@app.get("/media/{path:path}", include_in_schema=False)
def serve_media(path: str, download: bool = False) -> Response:
    """Serve local media or proxy a managed S3 asset through Core."""
    settings = get_settings()
    if settings.media_storage_type == "s3":
        if not path or "/" in path:
            raise HTTPException(status_code=404, detail="error.http.not_found")
        session = SESSION_LOCAL()
        try:
            asset = session.get(MediaAssetOrm, path)
            if asset is None:
                raise HTTPException(status_code=404, detail="error.http.not_found")
            object_key = asset.object_key
            content_type = asset.content_type
        finally:
            session.close()
        if instagram_reel_key_identity(object_key) is not None:
            return _serve_reel(path, download=download)
        headers = {"Cache-Control": "public, max-age=31536000, immutable"}
        if download:
            filename = {
                "video/mp4": "postbridge-video.mp4",
                "image/jpeg": "postbridge-image.jpg",
                "image/jpg": "postbridge-image.jpg",
            }.get(content_type, "postbridge-media")
            headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        try:
            content = read_media_object(object_key)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="error.http.not_found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail="error.http.media_unavailable") from exc
        return Response(
            content=content,
            media_type=content_type,
            headers=headers,
        )
    media_root = _media_storage_dir()
    full = (media_root / path).resolve()
    if not full.is_relative_to(media_root.resolve()):
        raise HTTPException(status_code=403, detail="error.http.invalid_path")
    local_key = full.relative_to(media_root.resolve()).as_posix()
    reel_identity = instagram_reel_key_identity(local_key)
    if reel_identity is not None:
        return _serve_reel(reel_identity[1], download=download, local_key=local_key)
    if not full.is_file():
        raise HTTPException(status_code=404, detail="error.http.not_found")
    return FileResponse(full, filename="postbridge-video.mp4" if download and full.suffix == ".mp4" else full.name if download else None)


def _rss_item_media_urls(item: RssFeedItemOrm) -> list[str]:
    urls: list[str] = []
    if item.media_url:
        urls.append(item.media_url)
    if item.media_urls_json:
        try:
            parsed = json.loads(item.media_urls_json)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            urls.extend(str(url).strip() for url in parsed if str(url).strip())
    return list(dict.fromkeys(urls))


@app.get("/rss/{feed_id}.xml", include_in_schema=False)
def serve_selfhost_rss_feed(feed_id: str, request: Request) -> Response:
    """Serve the local self-host RSS target feed."""
    if get_settings().postbridge_app_mode != "selfhost":
        raise HTTPException(status_code=404, detail="error.http.not_found")
    if not feed_id or "/" in feed_id or len(feed_id) > 128:
        raise HTTPException(status_code=404, detail="error.http.not_found")
    session = SESSION_LOCAL()
    try:
        tenant_count = int(session.scalar(select(func.count()).select_from(TenantOrm)) or 0)
        if tenant_count > 1:
            raise HTTPException(status_code=404, detail="error.http.not_found")
        rows = list(
            session.scalars(
                select(RssFeedItemOrm)
                .where(RssFeedItemOrm.feed_id == feed_id)
                .order_by(RssFeedItemOrm.published_at.desc())
                .limit(100)
            ).all()
        )
    finally:
        session.close()

    feed_url = str(request.url)
    items: list[str] = []
    for item in rows:
        text = (item.text or "").strip()
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        title = first_line[:120] or "Postbridge post"
        media_links = "".join(
            f"<link>{escape(url)}</link>" for url in _rss_item_media_urls(item)
        )
        published_at = item.published_at or datetime.now(UTC)
        pub_date = published_at.astimezone(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
        guid = f"{feed_id}:item:{item.id}"
        items.append(
            "<item>"
            f"<title>{escape(title)}</title>"
            f"<description>{escape(item.text or '')}</description>"
            f"<guid isPermaLink=\"false\">{escape(guid)}</guid>"
            f"<pubDate>{escape(pub_date)}</pubDate>"
            f"{media_links}"
            "</item>"
        )
    body = (
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
        "<rss version=\"2.0\">"
        "<channel>"
        f"<title>{escape('Postbridge RSS')}</title>"
        f"<link>{escape(feed_url)}</link>"
        f"<description>{escape('Posts published by Postbridge self-host.')}</description>"
        f"{''.join(items)}"
        "</channel>"
        "</rss>"
    )
    return Response(content=body, media_type="application/rss+xml; charset=utf-8")


_ERROR_STATUS_BY_CODE = {
    "MATERIAL_SCHEDULE_CHANGED": 409,
    "MATERIAL_SOURCE_REVIEW_REQUIRED": 422,
    "REVIEWED_PUBLICATION_CONFLICT": 409,
    "REVIEWED_PUBLICATION_NOT_FOUND": 404,
    "REVIEWED_PUBLICATION_UNSUPPORTED": 422,
    "VIDEO_GENERATION_PROFILE_UNAVAILABLE": 409,
    "PLATFORM_DISABLED": 422,
    "VALIDATION_MIGRATION_RUN_NOT_FOUND": 404,
    "VALIDATION_CONTENT_ITEM_NOT_FOUND": 404,
    "MEDIA_STORAGE_NOT_CONFIGURED": 503,
    "MEDIA_GENERATION_JOB_REQUIRED": 409,
    "MEDIA_GENERATION_REQUEST_KEY_INVALID": 422,
    "MEDIA_GENERATION_REQUEST_KEY_CONFLICT": 409,
}


def _status_code_for_error(exc: PostbridgeError) -> int:
    """Resolve the HTTP response status from a Postbridge error code."""
    if exc.code in _ERROR_STATUS_BY_CODE:
        return _ERROR_STATUS_BY_CODE[exc.code]
    if exc.code.startswith("VIDEO_"):
        if exc.code.endswith("_NOT_FOUND"):
            return 404
        if any(part in exc.code for part in ("_CONFLICT", "_RECONCILIATION", "_REVOKED")):
            return 409
        if "_BUDGET" in exc.code:
            return 402
        if any(part in exc.code for part in ("_UNAVAILABLE", "_DISABLED")):
            return 503
        return 422
    if exc.code.startswith("WEB_EVIDENCE_"):
        return {"WEB_EVIDENCE_BLOCKED": 403, "WEB_EVIDENCE_NOT_FOUND": 404,
                "WEB_EVIDENCE_STALE": 409, "WEB_EVIDENCE_REQUEST_KEY_REQUIRED": 409}.get(exc.code, 422)
    if exc.code.startswith(("VALIDATION_", "EDITORIAL_FICTION_")):
        return 422
    if exc.code.startswith("AUTH_"):
        return 403
    if exc.code.startswith("EXTERNAL_API_") or exc.code.startswith("EXTERNAL_AI_"):
        return 502
    if exc.code.startswith("INTERNAL_"):
        return 500
    return 500


def _translate_message_key(key: str, *, default: str | None = None, params: dict | None = None) -> str:
    return get_i18n().translate(key, params=params or {}, default=default)


@app.middleware("http")
async def correlation_id_middleware(request: Request, call_next):
    """Propagate X-Correlation-Id through request handling and the response."""
    correlation_id = request.headers.get("X-Correlation-Id") or str(uuid4())
    request.state.correlation_id = correlation_id
    response = await call_next(request)
    response.headers["X-Correlation-Id"] = correlation_id
    return response


@app.exception_handler(PostbridgeError)
async def postbridge_error_handler(request: Request, exc: PostbridgeError):
    """Handle Postbridge domain errors with the unified JSON format."""
    return JSONResponse(
        status_code=_status_code_for_error(exc),
        content=exc.to_dict(correlation_id=request.state.correlation_id),
    )


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(request: Request, exc: RequestValidationError):
    """Map Pydantic validation errors into the Postbridge error format."""
    error = ValidationError(
        code="VALIDATION_REQUEST_INVALID",
        message="request payload validation failed",
        message_key="error.validation.request_invalid",
        details={"errors": exc.errors()},
    )
    return JSONResponse(
        status_code=422,
        content=error.to_dict(correlation_id=request.state.correlation_id),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Wrap unhandled exceptions as InternalError responses."""
    error = InternalError(
        "Unhandled API error",
        message_key="error.internal.unhandled_api_error",
        details={"exception_type": type(exc).__name__},
    )
    return JSONResponse(
        status_code=_status_code_for_error(error),
        content=error.to_dict(correlation_id=request.state.correlation_id),
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, str) and detail.startswith("error."):
        detail = _translate_message_key(detail, default=detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "code": "HTTP_ERROR",
            "message": detail,
            "message_key": exc.detail if isinstance(exc.detail, str) and exc.detail.startswith("error.") else None,
            "params": {},
            "details": {},
            "source": "core",
            "retryable": False,
            "correlation_id": request.state.correlation_id,
        },
    )


_PUBLIC_HOME_DOCUMENT = "public-home.html"


def _web_dist_dir() -> Path | None:
    """Return the built Core frontend directory when it is available."""
    candidates = [
        Path.cwd() / "web" / "dist",
        Path(__file__).resolve().parents[3] / "web" / "dist",
        Path(__file__).resolve().parent.parent / "web",
    ]
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    return None


@app.get("/web", response_class=HTMLResponse, include_in_schema=False)
@app.get("/web/", response_class=HTMLResponse, include_in_schema=False)
def web_ui():
    """Serve the Core frontend app."""
    web_dir = _web_dist_dir()
    if web_dir is None:
        title = _translate_message_key("web.core.title", default="Postbridge Core")
        body = _translate_message_key("web.core.not_found", default="Web UI not found")
        return HTMLResponse(f"<h1>{title}</h1><p>{body}</p>", status_code=404)
    return FileResponse(
        web_dir / "index.html",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@app.get("/web/{path:path}", include_in_schema=False)
def web_asset_or_route(path: str):
    """Serve built frontend assets and fall back to index.html for client routes."""
    web_dir = _web_dist_dir()
    if web_dir is None:
        raise HTTPException(status_code=404, detail="error.http.not_found")
    full = (web_dir / path).resolve()
    if str(full).startswith(str(web_dir.resolve())) and full.is_file() and full.name != _PUBLIC_HOME_DOCUMENT:
        return FileResponse(full)
    return FileResponse(
        web_dir / "index.html",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@app.get("/health")
def healthcheck() -> dict[str, str]:
    """Check Core API availability."""
    return {"status": "ok"}


@app.get("/metrics", response_class=PlainTextResponse)
def metrics() -> str:
    """Return Prometheus metrics."""
    return export_prometheus()


_ROOT_FRONTEND_API_PREFIXES = (
    "api",
    "core",
    "health",
    "internal",
    "media",
    "metrics",
)

_ROOT_FRONTEND_ROUTE_PREFIXES = (
    "admin",
    "agents",
    "cases",
    "connectors",
    "dashboard",
    "data-deletion",
    "home",
    "integrations",
    "login",
    "news",
    "pricing",
    "privacy",
    "settings",
    "setup",
    "terms",
    "workspaces",
)

_ROOT_FRONTEND_NOINDEX_PREFIXES = (
    "admin",
    "dashboard",
    "home",
    "login",
    "settings",
    "setup",
    "workspaces",
)


def _frontend_not_found() -> HTMLResponse:
    return HTMLResponse(
        """<!doctype html><html lang="en"><head><meta charset="utf-8" />
<meta name="robots" content="noindex, nofollow" /><title>Page not found | Postbridge</title>
</head><body><main><h1>Page not found</h1><p>The requested Postbridge page does not exist.</p>
<p><a href="/">Return to Postbridge</a></p></main></body></html>""",
        status_code=404,
        headers={"X-Robots-Tag": "noindex, nofollow"},
    )


def _root_frontend_response(path: str = ""):
    """Serve the shared frontend at root for hosted deployments."""
    first_segment = path.split("/", 1)[0]
    if first_segment in _ROOT_FRONTEND_API_PREFIXES:
        raise HTTPException(status_code=404, detail="error.http.not_found")
    web_dir = _web_dist_dir()
    if web_dir is None:
        raise HTTPException(status_code=404, detail="error.http.not_found")
    full = (web_dir / path).resolve()
    if path and str(full).startswith(str(web_dir.resolve())) and full.is_file() and full.name != _PUBLIC_HOME_DOCUMENT:
        return FileResponse(full)
    if path and first_segment not in _ROOT_FRONTEND_ROUTE_PREFIXES:
        return _frontend_not_found()
    headers = {"Cache-Control": "no-store"}
    if first_segment in _ROOT_FRONTEND_NOINDEX_PREFIXES:
        headers["X-Robots-Tag"] = "noindex, nofollow"
    public_home = web_dir / _PUBLIC_HOME_DOCUMENT
    if not path and public_home.is_file():
        return FileResponse(public_home, headers=headers)
    return FileResponse(web_dir / "index.html", headers=headers)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
@app.head("/", response_class=HTMLResponse, include_in_schema=False)
def root_web_ui():
    if get_settings().postbridge_app_mode == "selfhost":
        return RedirectResponse(url="/web", status_code=307)
    return _root_frontend_response()


@app.get("/{path:path}", include_in_schema=False)
@app.head("/{path:path}", include_in_schema=False)
def root_web_asset_or_route(path: str):
    return _root_frontend_response(path)
