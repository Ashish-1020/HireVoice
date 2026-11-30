from __future__ import annotations

import asyncio
import hmac
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.routing import Match

from app.api.routes import auth, calls, campaigns, candidates, health, interviews, voice, webhooks
from app.core.config import get_settings
from app.core.errors import DomainError
from app.core.logging import configure_logging, get_logger, request_id_ctx
from app.core.metrics import HTTP_LATENCY, HTTP_REQUESTS, REGISTRY
from app.database.session import dispose_engine
from app.utils.redis_client import close_redis

log = get_logger("hirevoice")

SHUTDOWN_DRAIN_SECONDS = 20
WEB_DIR = Path(__file__).resolve().parent / "web"
_UI_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
           "connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    log.info(
        "starting",
        extra={"environment": settings.environment, "telephony": settings.telephony_provider,
               "integrations": settings.integration_status()},
    )
    yield
    # Live calls still running at shutdown: ask each agent to wrap up, then wait
    # briefly. Anything left is finalized as incomplete by the bridge itself
    # (retry policy applies), never silently lost.
    bridges = list(app.state.active_bridges)
    if bridges:
        log.warning("shutdown with live calls", extra={"live_calls": len(bridges)})
        for b in bridges:
            b.request_hangup("server shutting down")
        deadline = time.monotonic() + SHUTDOWN_DRAIN_SECONDS
        while app.state.active_bridges and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
    await close_redis()
    await dispose_engine()
    log.info("stopped")


def _route_template(request: Request) -> str:
    """Route template (e.g. /api/v1/calls/{call_id}) for bounded metric labels.
    Resolved from the router because the matched route is not always in the
    middleware's scope (e.g. when a dependency rejects the request)."""
    template = None
    route = request.scope.get("route")
    if route is not None:
        template = route.path
    else:
        for candidate in request.app.router.routes:
            match, _ = candidate.matches(request.scope)
            if match == Match.FULL:
                template = getattr(candidate, "path", None)
                break
    if template is None:
        return "unmatched"
    # Routers included with a prefix may report the template without it.
    prefix = get_settings().api_v1_prefix
    if request.url.path.startswith(prefix + "/") and not template.startswith(prefix):
        template = prefix + template
    return template


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )
    app.state.active_bridges = set()

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
    )
    if settings.allowed_host_list != ["*"]:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_host_list)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        rid = rid[:64]
        token = request_id_ctx.set(rid)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled error", extra={"path": request.url.path})
            response = JSONResponse({"detail": "Internal server error", "request_id": rid}, status_code=500)
        finally:
            request_id_ctx.reset(token)
        elapsed = time.perf_counter() - start
        route = _route_template(request)
        HTTP_REQUESTS.labels(request.method, route, str(response.status_code)).inc()
        HTTP_LATENCY.labels(request.method, route).observe(elapsed)

        response.headers["X-Request-ID"] = rid
        for k, v in _SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if settings.is_production:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.url.path.startswith(settings.api_v1_prefix):
            response.headers.setdefault("Cache-Control", "no-store")
        if request.url.path.startswith("/ui"):
            # Dashboard: only our own scripts/styles; nothing can be injected or framed.
            response.headers.setdefault("Content-Security-Policy", _UI_CSP)
        if route != "/metrics":
            log.info("request", extra={"request_id": rid, "method": request.method, "path": request.url.path,
                                       "status": response.status_code, "duration_ms": round(elapsed * 1000, 1)})
        return response

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse({"detail": exc.message, "code": exc.code}, status_code=exc.status_code)

    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> Response:
        expected = settings.metrics_token.get_secret_value() if settings.metrics_token else ""
        if expected:
            supplied = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            if not hmac.compare_digest(supplied, expected):
                return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)

    # Recruiter dashboard (static, no build step): /ui/ ; / redirects there.
    app.mount("/ui", StaticFiles(directory=WEB_DIR, html=True), name="ui")

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse("/ui/")

    app.include_router(health.router)
    prefix = settings.api_v1_prefix
    app.include_router(health.router, prefix=prefix)
    for router in (auth.router, campaigns.router, candidates.router, calls.router, interviews.campaign_router,
                   interviews.router, webhooks.router, voice.router):
        app.include_router(router, prefix=prefix)
    # Swappable so tests can use a mock speech model (no API spend).
    app.state.realtime_factory = voice.realtime_factory
    return app


app = create_app()
