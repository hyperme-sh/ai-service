"""Request and legacy configuration contracts with injected owner boundaries."""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from ai_service import accounting_runtime as runtime
from ai_service.domain.dtos import InferenceRequest


@pytest.mark.parametrize('mode', ['internal', 'none'])
def test_configured_neutral_mode_is_explicit_and_does_not_fallback(monkeypatch, mode):
    monkeypatch.setenv('ACCOUNTING_BACKEND', mode)
    monkeypatch.setenv('ACCOUNTING_DATABASE_URL', 'postgresql://unit:only@127.0.0.1:1/unused')
    service = runtime.configured()
    assert service.mode == mode


@pytest.mark.asyncio
async def test_http_funding_map_is_specific_and_missing_model_is_denied():
    from ai_service.accounting import InferenceAccounting
    from controlplane_accounting import AccountingError
    service = InferenceAccounting(None, None, mode='http', model_resources={'a':'listing:'+str(uuid.uuid4())})
    assert service.resource('a').startswith('listing:')
    with pytest.raises(AccountingError, match='forbidden'): service.resource('b')
    assert service.model_resource('a') != service.model_resource('b')


@pytest.mark.asyncio
async def test_missing_accounting_backend_refuses_inference():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(accounting=None)))
    with pytest.raises(HTTPException) as refusal:
        await runtime.execute(request, InferenceRequest(model='fixture', prompt='example'),
                              uuid.uuid4(), uuid.uuid4(), object())
    assert refusal.value.status_code == 503


@pytest.mark.asyncio
async def test_org_binding_requires_fresh_authority_and_preserves_historical_scope(monkeypatch):
    from controlplane_accounting import AccountingError, Scope
    from ai_service import organization_authority
    scope = Scope(str(uuid.uuid4()), str(uuid.uuid4()))
    org = uuid.uuid4()
    fresh = AsyncMock(return_value=SimpleNamespace(organization_id=org))
    monkeypatch.setattr(organization_authority, 'billing_context', fresh)
    monkeypatch.setenv('USER_SCOPED_AUTHORITY_REQUIRED', '1')
    read = AsyncMock(side_effect=AccountingError('not_found'))
    owner = SimpleNamespace(journal=SimpleNamespace(read=read), for_organization=lambda s,o,k: (s,o))
    request = SimpleNamespace(headers={'authorization':'Bearer unit-test'})
    key = uuid.uuid4()
    assert await runtime.bind_organization(owner, request, scope, key) == (scope, org)
    fresh.assert_awaited_once_with('Bearer unit-test', uuid.UUID(scope.tenant_id), scope.subject_id)
    read.side_effect = None
    read.return_value = {'mode':'internal'}
    assert await runtime.bind_organization(owner, request, scope, key) is owner
    read.return_value = {'mode':'org:internal', 'organization_id':str(uuid.uuid4())}
    with pytest.raises(AccountingError, match='forbidden'):
        await runtime.bind_organization(owner, request, scope, key)
    monkeypatch.delenv('USER_SCOPED_AUTHORITY_REQUIRED')
    read.return_value = {'mode':'org:internal', 'organization_id':str(org)}
    assert await runtime.bind_organization(owner, request, scope, key) == (scope, org)
    fresh.side_effect = HTTPException(403, 'Membership revoked')
    with pytest.raises(HTTPException) as error:
        await runtime.bind_organization(owner, request, scope, key)
    assert error.value.status_code == 403
