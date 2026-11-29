"""
FastAPI application - main entry point.
Webhook server để nhận events từ Plex/Tautulli.
"""

import asyncio
import uuid
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Any
from pathlib import Path

from fastapi import FastAPI, Request, HTTPException, Header, BackgroundTasks
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from app.config import settings
from app.models.runtime_config import RuntimeConfig
from app.models.webhook import PlexWebhookPayload, TautulliWebhookPayload
from app.models.settings import SubtitleSettings
from app.clients.subsource_client import LANGUAGE_MAP
from app.services.subtitle_service import SubtitleService, SubtitleServiceError
from app.services.config_store import ConfigStore
from app.utils.logger import setup_logging, get_logger
from app.routes import translation
from app.routes import setup
from app.routes import logs
from app.routes import sync
from app.routes import subtitles
from app.routes import telegram
from app.routes import library

# Setup logging
setup_logging()
logger = get_logger(__name__)

# Global service instance
subtitle_service: SubtitleService | None = None
runtime_config: RuntimeConfig | None = None
config_store: ConfigStore | None = None

# Templates
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

STATIC_DIR = Path(__file__).parent / "static"


def _static_version() -> str:
    """Cache-busting token cho CSS build sẵn (đổi khi file CSS thay đổi)."""
    try:
        return str(int(max(f.stat().st_mtime for f in (STATIC_DIR / "css").glob("*.css"))))
    except ValueError:
        return "0"


templates.env.globals["static_version"] = _static_version()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Lifespan context manager for startup/shutdown."""
    global subtitle_service, runtime_config, config_store

    # Startup
    logger.info("🚀 Starting Plex Subtitle Service")

    # Load runtime config from JSON (seed env if missing)
    config_store = ConfigStore(settings.config_file)
    runtime_config = config_store.load()

    logger.info(f"Default language: {runtime_config.default_language}")
    logger.info(f"Subsource API: {runtime_config.subsource_base_url}")

    try:
        subtitle_service = SubtitleService(runtime_config)
        logger.info("✓ Service initialized")
    except Exception as e:
        logger.warning(f"Service partially initialized — setup required: {e}")
        subtitle_service = None

    yield

    # Shutdown
    logger.info("Shutting down service...")
    if subtitle_service:
        await subtitle_service.close()
    logger.info("✓ Service stopped")


def reinit_service() -> SubtitleService | None:
    """Reinitialize SubtitleService after config changes (called by setup routes)."""
    global subtitle_service
    if runtime_config is None:
        return None
    try:
        subtitle_service = SubtitleService(runtime_config)
        logger.info("✓ Service reinitialized after config update")
        return subtitle_service
    except Exception as e:
        logger.warning(f"Service reinit failed: {e}")
        return None



def ensure_service_initialized() -> SubtitleService | None:
    """Ensure config_store, runtime_config, and subtitle_service are initialized (auto-heal on demand)."""
    global subtitle_service, runtime_config, config_store
    if subtitle_service is not None and runtime_config is not None:
        return subtitle_service
    try:
        if config_store is None:
            config_store = ConfigStore(settings.config_file)
        if runtime_config is None:
            runtime_config = config_store.load()
        if subtitle_service is None:
            return reinit_service()
    except Exception as e:
        logger.warning(f"Auto-initialization attempt failed: {e}")
    return subtitle_service

app = FastAPI(
    title="Plex Subtitle Service",
    description="Automated Vietnamese subtitle downloader and uploader for Plex",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS middleware (allow webhooks from Plex/Tautulli)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(translation.router)
app.include_router(setup.router)
app.include_router(logs.router)
app.include_router(sync.router)
app.include_router(subtitles.router)
app.include_router(telegram.router)
# CSS build sẵn (Tailwind + DaisyUI). Chỉ gzip riêng /static — không bật GZip toàn app
# vì Starlette 0.36 sẽ buffer SSE của /api/logs/stream.
app.mount("/static", GZipMiddleware(StaticFiles(directory=str(STATIC_DIR)), minimum_size=1024), name="static")
app.include_router(library.router)


@app.middleware("http")
async def add_request_id(request: Request, call_next: Any) -> Any:
    """Middleware để thêm request ID vào mọi request."""
    request_id = str(uuid.uuid4())[:8]
    request.state.request_id = request_id

    # Skip noisy polling endpoints to avoid log spam/infinite loops.
    path = request.url.path
    skip_log = path in {"/health", "/api/health"} or path.startswith("/api/logs")

    if not skip_log:
        logger.debug(
            f"→ {request.method} {path}",
            extra={"request_id": request_id},
        )

    response = await call_next(request)

    if not skip_log:
        message = f"← {request.method} {path} - {response.status_code}"
        extra = {"request_id": request_id}
        if response.status_code >= 500:
            logger.error(message, extra=extra)
        elif response.status_code >= 400:
            logger.warning(message, extra=extra)
        else:
            logger.debug(message, extra=extra)

    return response


def verify_webhook_secret(x_webhook_secret: str | None = Header(None)) -> None:
    """
    Verify webhook secret nếu được cấu hình.

    Plex/Tautulli có thể gửi custom header để authenticate.
    """
    if runtime_config and runtime_config.webhook_secret:
        if not x_webhook_secret or x_webhook_secret != runtime_config.webhook_secret:
            logger.warning("Webhook authentication failed - invalid secret")
            raise HTTPException(status_code=403, detail="Invalid webhook secret")


def _is_configured(rc: RuntimeConfig | None) -> bool:
    has_provider = bool(
        rc and (rc.subsource_api_key or rc.opensubtitles_api_key or rc.subdl_api_key)
    )
    return bool(rc and rc.plex_url and rc.plex_token and has_provider)


@app.get("/setup", response_class=HTMLResponse)
async def setup_ui(request: Request) -> HTMLResponse:
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/settings", status_code=307)


@app.get("/", response_class=HTMLResponse)
async def web_ui(request: Request) -> HTMLResponse:
    """Home page: unified subtitle workspace."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/workspace", status_code=307)


@app.get("/workspace", response_class=HTMLResponse)
async def workspace_ui(request: Request) -> HTMLResponse:
    """Unified subtitle workspace for search, translation and sync."""
    return await sync_ui(request)


@app.get("/library", response_class=HTMLResponse)
async def library_ui(request: Request) -> HTMLResponse:
    """Plex library manager UI."""
    configured = _is_configured(runtime_config)
    return templates.TemplateResponse(
        "library.html",
        {"request": request, "configured": configured},
    )

@app.get("/settings", response_class=HTMLResponse)
async def settings_ui(request: Request) -> HTMLResponse:
    """Unified setup and service settings page."""
    if not subtitle_service or not runtime_config:
        ensure_service_initialized()
    if not subtitle_service or not runtime_config:
        return HTMLResponse("Service not initialized", status_code=503)

    configured = _is_configured(runtime_config)

    if configured:
        stats = subtitle_service.stats.get_all()
        current_language = runtime_config.default_language
        selected_languages = runtime_config.subtitle_settings.languages or [current_language]
    else:
        stats = {"total_downloads": 0, "total_skipped": 0, "total_translations": 0, "total_syncs": 0, "success_rate": 0}
        current_language = "vi"
        selected_languages = ["vi"]

    return templates.TemplateResponse(
        "settings.html",
        {
            "request": request,
            "stats": stats,
            "languages_map": LANGUAGE_MAP,
            "current_language": current_language,
            "selected_languages": selected_languages,
            "configured": configured,
        },
    )


@app.get("/settings/preferences", response_class=HTMLResponse)
async def settings_preferences_ui(request: Request) -> HTMLResponse:
    """Preferences section embedded by the unified configuration page."""
    if not subtitle_service or not runtime_config:
        ensure_service_initialized()
    if not subtitle_service or not runtime_config:
        return HTMLResponse("Service not initialized", status_code=503)
    configured = _is_configured(runtime_config)
    stats = subtitle_service.stats.get_all() if configured else {"total_downloads": 0, "total_skipped": 0, "total_translations": 0, "total_syncs": 0, "success_rate": 0}
    current_language = runtime_config.default_language
    selected_languages = runtime_config.subtitle_settings.languages or [current_language]
    return templates.TemplateResponse("settings.html", {"request": request, "stats": stats, "languages_map": LANGUAGE_MAP, "current_language": current_language, "selected_languages": selected_languages, "configured": configured})


@app.get("/logs", response_class=HTMLResponse)
async def logs_ui(request: Request) -> HTMLResponse:
    """Log viewer UI."""
    configured = _is_configured(runtime_config)
    return templates.TemplateResponse(
        "logs.html",
        {"request": request, "configured": configured},
    )


@app.get("/translation", response_class=HTMLResponse)
async def translation_ui(request: Request) -> HTMLResponse:
    """Backward-compatible entry point; all subtitle actions live in /sync."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/sync", status_code=307)


@app.get("/sync", response_class=HTMLResponse)
async def sync_ui(request: Request) -> HTMLResponse:
    """Sync Timing UI."""
    if not subtitle_service or not runtime_config:
        ensure_service_initialized()
    if not subtitle_service or not runtime_config:
        return HTMLResponse("Service not initialized", status_code=503)
    configured = _is_configured(runtime_config)
    return templates.TemplateResponse(
        "sync.html",
        {"request": request, "configured": configured},
    )


@app.get("/api/info")
async def api_info() -> dict[str, Any]:
    """API info endpoint."""
    return {
        "service": "Plex Subtitle Service",
        "version": "0.2.0",
        "status": "running",
        "endpoints": {
            "web_ui": "/",
            "webhook": "/webhook",
            "health": "/health",
            "settings_api": "/api/settings",
            "subtitle_providers": "/api/subtitles/providers",
            "subtitle_search": "/api/subtitles/search",
            "subtitle_download": "/api/subtitles/download",
            "subtitle_upload": "/api/subtitles/upload",
            "sync_preview": "/api/sync/preview",
            "sync_execute": "/api/sync/execute",
            "docs": "/docs",
        },
    }


@app.get("/api/settings")
async def get_settings() -> dict[str, Any]:
    """Get current settings API."""
    if not subtitle_service or not runtime_config:
        ensure_service_initialized()
    if not subtitle_service or not runtime_config:
        raise HTTPException(status_code=503, detail="Service not initialized")

    config = subtitle_service.get_config()
    data = config.model_dump()
    data["default_language"] = runtime_config.default_language
    return data


@app.post("/api/settings")
async def update_settings(request: Request) -> dict[str, str]:
    """Update settings API."""
    if not subtitle_service or not config_store or not runtime_config:
        ensure_service_initialized()
    if not subtitle_service or not config_store or not runtime_config:
        raise HTTPException(status_code=503, detail="Service not initialized")

    body = await request.json()

    # Extract default_language (nếu có)
    new_lang = body.pop("default_language", None)

    # Merge vào settings hiện tại: form chỉ gửi một phần field, các field khác
    # (ignored_media, translation_skip_rating_keys, translation_context_*...) phải được giữ nguyên.
    current = subtitle_service.get_config().subtitle_settings.model_dump()
    settings_update = SubtitleSettings(**{**current, **body})
    subtitle_service.update_settings(settings_update)

    # Persist to disk so settings survive restart
    runtime_config.subtitle_settings = settings_update
    if new_lang and new_lang in LANGUAGE_MAP:
        runtime_config.default_language = new_lang
    config_store.save(runtime_config)

    return {
        "status": "success",
        "message": "Settings updated successfully",
    }


@app.get("/health", response_model=None)
async def health_check() -> dict[str, str] | JSONResponse:
    """Health check endpoint cho Docker — auto-heals or returns 503 if service cannot initialize."""
    if subtitle_service is None or runtime_config is None:
        ensure_service_initialized()
    if subtitle_service is None or runtime_config is None:
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "detail": "Service not initialized"},
        )
    return {"status": "healthy"}


@app.post("/webhook")
async def handle_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_webhook_secret: str | None = Header(None),
) -> JSONResponse:
    """
    Main webhook endpoint.

    Accepts webhooks từ:
    - Plex Media Server (multipart/form-data với JSON payload)
    - Tautulli (application/json)

    Events được xử lý:
    - library.new - Media mới thêm vào library
    - media.play - User bắt đầu xem (optional)
    - media.scrobble - User xem xong (optional)
    """
    # Verify webhook secret nếu configured
    verify_webhook_secret(x_webhook_secret)

    request_id = request.state.request_id
    logger.info(f"[{request_id}] Received webhook")

    try:
        # Parse payload based on content type
        content_type = request.headers.get("content-type", "")

        if "multipart/form-data" in content_type:
            # Plex webhook format
            payload = await _parse_plex_webhook(request)
        else:
            # Tautulli webhook format (JSON)
            payload = await _parse_tautulli_webhook(request)

        logger.info(
            f"[{request_id}] Webhook event: {payload.get('event')}",
            extra={"rating_key": payload.get("rating_key")},
        )

        # Extract rating_key and media_type
        rating_key = payload.get("rating_key")
        media_type = payload.get("media_type")

        if not rating_key:
            logger.warning(f"[{request_id}] No ratingKey in webhook payload")
            return JSONResponse(
                status_code=400,
                content={"error": "Missing ratingKey in payload"},
            )

        # Filter supported media types early: subtitles only apply to movies and episodes
        if media_type and media_type.lower() not in ("movie", "episode"):
            logger.info(f"[{request_id}] Ignoring unsupported media type for subtitles: {media_type}")
            return JSONResponse(
                status_code=200,
                content={"status": "ignored", "message": f"Skipping unsupported media type: {media_type}"},
            )

        # Filter events we care about
        event = payload.get("event", "")
        if not _should_process_event(event):
            logger.info(f"[{request_id}] Ignoring event: {event}")
            return JSONResponse(
                status_code=200,
                content={"status": "ignored", "message": f"Event not processed: {event}"},
            )
        # Check settings xem có nên process event này không
        if runtime_config and not runtime_config.subtitle_settings.should_download_on_event(event):
            logger.info(f"[{request_id}] Event {event} disabled in settings - skipping")
            return JSONResponse(
                status_code=200,
                content={"status": "skipped", "message": f"Auto-download disabled for event: {event}"},
            )

        # Process trong background để webhook return nhanh
        background_tasks.add_task(
            _process_subtitle_task,
            rating_key,
            event,
            request_id,
        )

        return JSONResponse(
            status_code=202,
            content={
                "status": "accepted",
                "message": "Subtitle task queued",
                "request_id": request_id,
            },
        )

    except ValueError as e:
        # Expected errors (empty body, missing fields) — log without traceback
        logger.debug(f"[{request_id}] Webhook skipped: {e}")
        return JSONResponse(
            status_code=200,
            content={"status": "ignored", "message": str(e)},
        )
    except Exception as e:
        logger.error(f"[{request_id}] Webhook error: {e}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content={"error": str(e)},
        )


async def _parse_plex_webhook(request: Request) -> dict[str, Any]:
    """
    Parse Plex webhook payload.

    Plex gửi multipart/form-data với field 'payload' chứa JSON.
    """
    form = await request.form()
    payload_str = form.get("payload")

    if not payload_str:
        raise ValueError("No 'payload' field in form data")

    import json
    payload_dict = json.loads(payload_str)

    # Validate với Pydantic model
    plex_payload = PlexWebhookPayload(**payload_dict)

    return {
        "event": plex_payload.event,
        "rating_key": plex_payload.rating_key,
        "media_type": plex_payload.media_type,
    }


async def _parse_tautulli_webhook(request: Request) -> dict[str, Any]:
    """Parse Tautulli webhook payload (JSON)."""
    body = await request.body()
    if not body or not body.strip():
        raise ValueError("Empty webhook body — likely a Plex health-check ping")

    payload_dict = await request.json()

    # Validate với Pydantic model
    tautulli_payload = TautulliWebhookPayload(**payload_dict)

    return {
        "event": tautulli_payload.event,
        "rating_key": tautulli_payload.rating_key,
        "media_type": tautulli_payload.media_type,
    }


def _should_process_event(event: str) -> bool:
    """
    Check xem event có nên được xử lý không.

    Process:
    - library.new - Media mới thêm vào library
    - library.on.deck - Media on deck
    - media.play - User bắt đầu xem (controlled by auto_download_on_play setting)

    Ignore:
    - media.pause, media.stop, media.resume - other playback events
    - media.scrobble - đã xem xong
    - admin.* - admin events
    """
    process_events = [
        "library.new",
        "library.on.deck",
        "media.play",
    ]

    return event in process_events


# ── Webhook deduplication ──────────────────────────────────
# Plex thường gửi nhiều webhook trùng cho cùng media (library.new × 2-3).
# Set này track rating_key đang xử lý để tránh duplicate download/upload.
_processing_keys: set[str] = set()
_processing_lock = asyncio.Lock()
_DEDUP_COOLDOWN_SECONDS = 300  # 5 phút cooldown sau khi xử lý xong


async def _process_subtitle_task(rating_key: str, event: str, request_id: str) -> None:
    """
    Background task để process subtitle.

    Args:
        rating_key: Plex ratingKey
        event: Webhook event type
        request_id: Request ID cho logging
    """
    if subtitle_service is None:
        ensure_service_initialized()
    if subtitle_service is None:
        logger.error(f"[{request_id}] Service not initialized — configure via /setup first")
        return

    # Dedup: skip nếu rating_key đang được xử lý hoặc vừa xử lý xong
    async with _processing_lock:
        if rating_key in _processing_keys:
            logger.info(f"[{request_id}] Skipping duplicate webhook for ratingKey: {rating_key}")
            return
        _processing_keys.add(rating_key)

    should_cooldown = False
    try:
        # Delay cho library.new để Plex có đủ thời gian index metadata đầy đủ.
        # Ngay sau khi thêm media, Plex fire event cho Show → Season → Episode liên tiếp;
        # nếu xử lý ngay, ratingKey có thể trả về type "Show" hoặc "Season" thay vì "episode".
        delay_setting = runtime_config.subtitle_settings.new_media_delay_seconds if runtime_config else 0
        if event == "library.new" and delay_setting > 0:
            delay = delay_setting
            logger.info(f"[{request_id}] Waiting {delay}s for Plex to finish indexing metadata...")
            await asyncio.sleep(delay)

        logger.info(f"[{request_id}] Starting subtitle task for ratingKey: {rating_key}")

        result = await subtitle_service.process_webhook(rating_key, event, request_id)

        if result.get("status") not in ("skipped", "ignored"):
            should_cooldown = True

        logger.info(
            f"[{request_id}] Task completed: {result['status']} — {result['message']}",
        )

    except SubtitleServiceError as e:
        logger.error(f"[{request_id}] Task failed: {e}", exc_info=True)
    except Exception as e:
        logger.error(f"[{request_id}] Unexpected error in task: {e}", exc_info=True)
    finally:
        if should_cooldown:
            # Xóa khỏi set sau cooldown để cho phép retry
            async def _remove_after_cooldown() -> None:
                await asyncio.sleep(_DEDUP_COOLDOWN_SECONDS)
                _processing_keys.discard(rating_key)
            asyncio.create_task(_remove_after_cooldown())
        else:
            _processing_keys.discard(rating_key)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=True,  # Development only
        log_level=settings.log_level.lower(),
    )
