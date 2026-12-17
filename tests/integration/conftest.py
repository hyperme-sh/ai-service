from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

from api.core import config as api_config
from api.infrastructure.security import keycloak_jwt as kc_jwt
from auth_service.deps import get_current_tenant, get_current_user
from auth_service.schemas import AuthMeResponse
from spanopticon_tests.fixtures.postgres import (
    normalize_sync_sqlalchemy_url,
)
from testcontainers.postgres import PostgresContainer


@pytest.fixture(autouse=True)
def _clear_keycloak_validator_cache() -> None:
    kc_jwt._validator_singleton.cache_clear()
    try:
        yield
    finally:
        kc_jwt._validator_singleton.cache_clear()


@pytest.fixture(scope="session")
def postgres_container():
    with PostgresContainer(
        "postgres:17.12-alpine@sha256:af0fdbc877fc571fd90e131fc083cd84b6ab35e2123a34192592c016cffb8428"
    ) as pg:
        yield pg


@pytest.fixture(scope="session")
def postgres_sync_url(postgres_container: PostgresContainer) -> str:
    return normalize_sync_sqlalchemy_url(postgres_container.get_connection_url())


@pytest.fixture(scope="session")
def migrated_sync_url(postgres_sync_url: str) -> str:
    # Schema provisioning is checked into the central fixture owner.
    import importlib.util
    import os
    from pathlib import Path

    setup = Path(os.environ["NIGHTLY_FRAMEWORK_ROOT"]) / "scripts/nightly/ai_sdk_fixture.py"
    spec = importlib.util.spec_from_file_location("ai_sdk_fixture", setup)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    engine = create_engine(postgres_sync_url)
    try:
        fixture.prepare(engine)
    finally:
        engine.dispose()
    return postgres_sync_url


@pytest.fixture(scope="session")
def seed(migrated_sync_url: str):
    ta = uuid.uuid4()
    actor_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    eng = create_engine(migrated_sync_url)
    with eng.begin() as cx:
        cx.execute(
            text("INSERT INTO tenants (id, name, is_active) VALUES (:id, :n, true)"),
            {"id": ta, "n": f"tenant-{ta.hex[:8]}"},
        )
        cx.execute(
            text(
                "INSERT INTO users (id, tenant_id, first_name, last_name, email, gender, is_active) "
                "VALUES (:id, :tid, 'Seller', 'One', 'seller@a.test', 'unspecified', true)"
            ),
            {"id": actor_id, "tid": ta},
        )
    eng.dispose()
    return SimpleNamespace(ta=ta, actor_id=actor_id)


@pytest.fixture
def event_sink() -> list:
    return []


@pytest.fixture
def app(event_sink: list, migrated_sync_url: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ACCOUNTING_BACKEND", "legacy")
    db_url = migrated_sync_url
    if "+psycopg" in db_url:
        db_url = db_url.replace("postgresql+psycopg://", "postgresql://", 1)
    monkeypatch.setattr(api_config.settings, "database_url", db_url)
    monkeypatch.setattr(api_config.settings, "service_name", "ai-service-test")
    monkeypatch.setattr(api_config.settings, "acl_service_base_url", None)
    monkeypatch.setattr(api_config.settings, "ai_upstream_base_url", "http://test-llm.invalid/v1")

    from ai_service.interfaces.api import routes as ai_routes

    async def _acl_allow(*_a: object, **_k: object) -> bool:
        return True

    monkeypatch.setattr(ai_routes, "enforce_rbac_http", _acl_allow)
    monkeypatch.setattr(ai_routes, "enforce_acl_http", _acl_allow)
    monkeypatch.setattr(api_config.settings, "ai_rate_limit_per_minute", 500)

    from ai_service.app import create_app

    return create_app(test_event_sink=event_sink)


@pytest.fixture
def auth_context(seed):
    async def _user() -> AuthMeResponse:
        return AuthMeResponse(
            sub=str(seed.actor_id),
            email="seller@a.test",
            tenant_id=seed.ta,
            roles=[],
            scopes=[],
        )

    async def _tenant() -> uuid.UUID:
        return seed.ta

    return _user, _tenant


@pytest.fixture
async def http_client(app, auth_context):
    _user, _tenant = auth_context
    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_current_tenant] = _tenant
    import httpx
    from asgi_lifespan import LifespanManager

    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_current_tenant, None)


@pytest.fixture
def tenant_headers(seed) -> dict[str, str]:
    return {
        "Authorization": "Bearer test-token",
        "X-Tenant-ID": str(seed.ta),
    }


def pytest_configure(config):
    config.addinivalue_line("markers", "integration: needs Docker (testcontainers)")
