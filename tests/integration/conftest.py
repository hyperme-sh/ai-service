from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest


from api.core import config as api_config
from api.infrastructure.security import keycloak_jwt as kc_jwt
from auth_service.deps import get_current_tenant, get_current_user
from auth_service.schemas import AuthMeResponse


@pytest.fixture(autouse=True)
def _clear_keycloak_validator_cache() -> None:
    kc_jwt._validator_singleton.cache_clear()
    try:
        yield
    finally:
        kc_jwt._validator_singleton.cache_clear()


@pytest.fixture
def seed():
    return SimpleNamespace(ta=uuid.uuid4(), actor_id=uuid.uuid4())


@pytest.fixture
def app(monkeypatch):
    from ai_service.infrastructure import acl_client
    monkeypatch.setenv("HYPERMESH_PLANE_URL", "http://plane.invalid")
    monkeypatch.setenv("PLANE_AI_TOKEN", "test")
    monkeypatch.setattr(api_config.settings, "service_name", "ai-service-test")
    monkeypatch.setattr(api_config.settings, "acl_service_base_url", None)
    monkeypatch.setattr(api_config.settings, "ai_upstream_base_url", "http://test-llm.invalid/v1")

    from ai_service.interfaces.api import routes as ai_routes

    async def _acl_allow(*_a: object, **_k: object) -> bool:
        return True

    monkeypatch.setattr(acl_client, "enforce_rbac_http", _acl_allow)
    monkeypatch.setattr(ai_routes, "enforce_rbac_http", _acl_allow)
    monkeypatch.setattr(ai_routes, "enforce_acl_http", _acl_allow)
    monkeypatch.setattr(api_config.settings, "ai_rate_limit_per_minute", 500)

    from ai_service.app import create_app

    return create_app()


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
    config.addinivalue_line("markers", "integration: SDK and HTTP contracts")
