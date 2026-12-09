"""Transaction contracts use a staged session double, never a database server."""
import ast
import re
from copy import deepcopy
from contextlib import contextmanager
from pathlib import Path
import uuid
import pytest
from ai_service import outbox

T=uuid.UUID('00000000-0000-0000-0000-000000000001')
B=uuid.UUID('00000000-0000-0000-0000-000000000002')
U=uuid.UUID('00000000-0000-0000-0000-000000000003')


class Session:
    def __init__(self):
        self.committed={'state':{},'events':{}};self.staged=deepcopy(self.committed);self.fail=False
    async def run_sync(self,call):return call(self)
    def execute(self,statement,params):
        sql=str(statement)
        if 'pg_advisory_xact_lock' in sql:return None
        if sql.startswith('SELECT envelope'):
            from types import SimpleNamespace
            return SimpleNamespace(scalar_one_or_none=lambda:self.staged['events'].get(params['id']))
        assert 'INSERT INTO service_outbox' in sql
        if self.fail:raise RuntimeError('injected outbox refusal')
        self.staged['events'][params['id']]=deepcopy(params['envelope'])
    def commit(self):self.committed=deepcopy(self.staged)
    def rollback(self):self.staged=deepcopy(self.committed)


CASES=['neutral_inference']


def facts(case):
    return 'tokens.used.v1', dict(user_id=str(U), tenant_id=str(T), model='fixture',
        input_tokens=2, output_tokens=3, cost_usd='0')


@pytest.mark.asyncio
@pytest.mark.parametrize('case',CASES)
@pytest.mark.parametrize('outcome',['commit','rollback','insert_failure','retry'])
async def test_business_and_event_transaction(case,outcome):
    session=Session();kind,payload=facts(case)
    session.staged['state'][B]={'tenant_id':T,'case':case}
    session.fail=outcome=='insert_failure'
    event=dict(tenant_id=T,business_id=B,event_type=kind,payload=payload)
    if session.fail:
        with pytest.raises(RuntimeError,match='outbox refusal'):await outbox.publish_in_session(session,**event)
        session.rollback()
    else:
        first=await outbox.publish_in_session(session,**event)
        assert not session.committed['state'] and not session.committed['events']
        if outcome=='rollback':session.rollback()
        else:
            session.commit()
            if outcome=='retry':
                assert await outbox.publish_in_session(session,**event)==first
                session.commit()
    if outcome in ('commit','retry'):
        assert len(session.committed['state'])==len(session.committed['events'])==1
        envelope=next(iter(session.committed['events'].values()))
        assert envelope['tenant_id']==str(T) and envelope['payload']==payload
    else:assert session.committed=={'state':{},'events':{}}


@pytest.mark.asyncio
async def test_identity_cannot_republish_changed_facts():
    session=Session();kind,payload=facts(CASES[0])
    await outbox.publish_in_session(session,tenant_id=T,business_id=B,event_type=kind,payload=payload)
    session.commit()
    with pytest.raises(ValueError,match='different facts'):
        await outbox.publish_in_session(session,tenant_id=T,business_id=B,event_type=kind,payload=dict(payload,unexpected=True))
    session.rollback()
    assert len(session.committed['events'])==1
    assert outbox.event_id(T,B,kind)!=outbox.event_id(U,B,kind)


def test_production_publication_is_explicit_and_bound():
    root=Path(outbox.__file__).parent
    calls=[]
    for path in root.rglob('*.py'):
        source=path.read_text();tree=ast.parse(source)
        assert 'PostgresEventPublisher' not in source
        assert not re.search(r'(?i)\b(?:insert\s+into|update|delete\s+from)\s+(?:[a-z_]+\.)?controlplane_events\b', source), path
        for node in ast.walk(tree):
            if isinstance(node,ast.Call):
                assert not (isinstance(node.func,ast.Attribute) and node.func.attr=='publish'),path
                if isinstance(node.func,ast.Name) and node.func.id=='publish_in_session':
                    assert isinstance(node.args[0],ast.Name) and node.args[0].id=='session',path
                    assert {'business_id','tenant_id','event_type','payload'} <= {kw.arg for kw in node.keywords},path
                    calls.append(path.name)
    assert sorted(calls)==['accounting_runtime.py']

async def invoke(case,session,monkeypatch,request=None,expired=False):
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from ai_service import accounting_runtime as runtime
    from ai_service.infrastructure import acl_client
    from ai_service.infrastructure.persistence import repos
    from ai_service.domain.dtos import InferenceRequest
    async def create(**kw):
        session.staged['state'][B]=dict(tenant_id=T)
        return NS(id=B)
    repo=NS(create=create,create_neutral=create)
    monkeypatch.setattr(repos,'SqlAiInferenceRepository',lambda s:repo)
    monkeypatch.setattr(runtime.settings,'ai_upstream_base_url','https://unused.invalid')
    monkeypatch.setattr(acl_client,'enforce_rbac_http',AsyncMock(return_value=True))
    row=dict(accounting_status='expired_unfunded' if expired else 'complete',stage='complete',accounting_ref='reference',result=dict(text='answer',input_tokens=2,output_tokens=3,outcome='complete'))
    owner=NS(journal=NS(read=AsyncMock(return_value={'mode':'internal'})),prepare=AsyncMock(return_value=row),finish=AsyncMock(return_value=row),model_resource=lambda m:'model:fixture')
    request=request or NS(headers={},state=NS())
    if hasattr(request,'scope'):request.scope['app']=NS(state=NS(accounting=owner))
    if not hasattr(request,'scope'):request.app=NS(state=NS(accounting=owner))
    return await runtime.execute(request,InferenceRequest(request_id=B,prompt='unit input',model='fixture'),T,U,session)

@pytest.mark.asyncio
@pytest.mark.parametrize('case',CASES)
@pytest.mark.parametrize('outcome',['commit','rollback','insert_failure','retry'])
async def test_actual_callsite_uses_business_transaction(case,outcome,monkeypatch):
    session=Session();session.fail=outcome=='insert_failure'
    if session.fail:
        with pytest.raises(RuntimeError,match='outbox refusal'):await invoke(case,session,monkeypatch)
        session.rollback()
    else:
        await invoke(case,session,monkeypatch)
        assert not session.committed['state'] and not session.committed['events']
        if outcome=='rollback':session.rollback()
        else:
            session.commit()
            if outcome=='retry':
                await invoke(case,session,monkeypatch)
                session.commit()
    count=1 if outcome in ('commit','retry') else 0
    assert len(session.committed['state'])==len(session.committed['events'])==count
    if count:
        envelope=next(iter(session.committed['events'].values()))
        assert envelope['tenant_id']==str(T)
        from controlplane_events.contracts import validate_event_envelope
        from controlplane_events.envelope import ControlPlaneEventEnvelope
        validate_event_envelope(ControlPlaneEventEnvelope.model_validate(envelope))


@pytest.mark.asyncio
@pytest.mark.parametrize('status',[200,409])
async def test_request_error_rolls_back_state_and_outbox(monkeypatch,status):
    from unittest.mock import AsyncMock
    from starlette.requests import Request
    from starlette.responses import Response
    from ai_service import middleware
    session=Session()
    session.commit=AsyncMock(side_effect=session.commit)
    session.rollback=AsyncMock(side_effect=session.rollback)
    class Context:
        async def __aenter__(self):return session
        async def __aexit__(self,*args):return False
    monkeypatch.setattr(middleware,'get_session_maker',lambda:Context)
    monkeypatch.setattr(middleware,'set_current_tenant_id_guc',AsyncMock())
    async def handler(request):
        await invoke(CASES[0],session,monkeypatch)
        return Response(status_code=status)
    request=Request({'type':'http','headers':[(b'x-tenant-id',str(T).encode())]})
    await middleware.AiServiceDbMiddleware(None).dispatch(request,handler)
    assert len(session.committed['state'])==len(session.committed['events'])==(1 if status==200 else 0)
    assert session.commit.await_count==(1 if status==200 else 0)
    assert session.rollback.await_count==(0 if status==200 else 1)


@pytest.mark.asyncio
async def test_expired_measured_usage_commits_projection_with_reconciliation_error(monkeypatch):
    from unittest.mock import AsyncMock
    from starlette.requests import Request
    from starlette.responses import Response
    from fastapi import HTTPException
    from ai_service import middleware
    session=Session()
    session.commit=AsyncMock(side_effect=session.commit)
    session.rollback=AsyncMock(side_effect=session.rollback)
    class Context:
        async def __aenter__(self):return session
        async def __aexit__(self,*args):return False
    monkeypatch.setattr(middleware,'get_session_maker',lambda:Context)
    monkeypatch.setattr(middleware,'set_current_tenant_id_guc',AsyncMock())
    async def handler(request):
        with pytest.raises(HTTPException) as error:
            await invoke('neutral_inference',session,monkeypatch,request=request,expired=True)
        assert error.value.status_code==503
        return Response(status_code=503)
    for _ in range(2):
        request=Request({'type':'http','headers':[(b'x-tenant-id',str(T).encode())]})
        response=await middleware.AiServiceDbMiddleware(None).dispatch(request,handler)
        assert response.status_code==503
        assert len(session.committed['state'])==len(session.committed['events'])==1
    assert session.commit.await_count==2
    assert session.rollback.await_count==0
