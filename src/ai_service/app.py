from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from controlplane_api.exceptions import ForbiddenException, UnauthorizedException
from controlplane_api.logging import configure_logging
from controlplane_api.utils import get_logger
from controlplane_api.config import settings
from controlplane_api.service_cors import add_optional_service_cors
from controlplane_api.health import router as health_router
from controlplane_api.version import router as version_router

from ai_service.infrastructure.event_consumers import router as events_router
from ai_service.infrastructure.rate_limit import TenantUserRateLimiter
from ai_service.interfaces.api.routes import router as ai_router
from ai_service.interfaces.api.internal_reviews import router as internal_reviews_router
from ai_service.interfaces.api.internal_decisions import router as decisions_router

logger = get_logger(__name__)


def create_app(
    *,
    accounting=None,
) -> FastAPI:

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging()
        from ai_service.accounting_runtime import configured
        app.state.accounting = accounting if accounting is not None else configured()
        app.state.rate_limiter = TenantUserRateLimiter(
            per_minute=settings.ai_rate_limit_per_minute,
        )

        yield

    app = FastAPI(
        lifespan=lifespan,
        title="spanopticon AI Service",
        description="Metered OpenAI-compatible inference, budgets, and usage events.",
        version="0.1.0",
    )

    @app.exception_handler(UnauthorizedException)
    async def _unauthorized(_: Request, ex: UnauthorizedException) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"error": ex.message},
        )

    @app.exception_handler(ForbiddenException)
    async def _forbidden(_: Request, ex: ForbiddenException) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"error": ex.message},
        )

    def custom_openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        from fastapi.openapi.utils import get_openapi

        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description or "",
            routes=app.routes,
        )
        schema.setdefault("components", {}).setdefault("securitySchemes", {})[
            "BearerAuth"
        ] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
            "description": "Keycloak access token (tenant claim + X-Tenant-ID must match)",
        }
        app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = custom_openapi

    app.include_router(events_router)
    app.include_router(health_router, prefix="/api/v1")
    app.include_router(version_router)
    app.include_router(ai_router, prefix="/api/v1")
    app.include_router(internal_reviews_router, prefix="/internal/v1")
    app.include_router(decisions_router, prefix="/internal/v1")
    add_optional_service_cors(app, env_var="AI_SERVICE_CORS_ORIGINS")
    logger.info("AI service: /api/v1/ai + /internal/v1/reviews + optional CORS")
    from controlplane_api.metrics import install_http_metrics

    install_http_metrics(app)
    return app


app = create_app()
