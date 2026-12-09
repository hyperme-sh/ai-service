"""Installed AI matrix; fixtures are exclusively supplied by scheduled Infra CI."""
import asyncio
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest
from controlplane_accounting import AccountingError, Scope

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(params=['internal','none','http'])
async def owner(request, monkeypatch):
    path=Path(os.environ['AI_ACCOUNTING_FIXTURE_SCRIPT'])
    sys.path.insert(0,str(path.parent))
    spec=importlib.util.spec_from_file_location('infra_ai_accounting_fixture',path)
    fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
    fixture.environment(os.environ)
    subprocess.run([sys.executable,str(path),'reset-case'],check=True,timeout=90)
    try:
        async with fixture.runtime(request.param,monkeypatch) as runtime:
            yield runtime
    finally:
        subprocess.run([sys.executable,str(path),'reset-case'],check=True,timeout=90)
        sys.path.remove(str(path.parent))


def body(owner):
    return {'request_id':owner.config['request_id'],'model':owner.config['model'],'prompt':'hello','max_tokens':10}


async def test_inference_replay_commits_measured_tokens(owner):
    first=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert first.status_code==200,first.text
    assert first.json()['quantity']=={'amount':5,'unit':'tokens'}
    again=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert again.status_code==200 and again.json()==first.json()
    assert owner.model.calls()==1
    scope=Scope(owner.config['tenant_id'],owner.config['renter_id'])
    balance=await owner.owner.backend.balance(scope,'tokens')
    assert balance.consumed.amount==5 and balance.reserved.amount==0


async def test_interrupted_release_recovers_without_model_replay(owner, monkeypatch):
    original=owner.owner.backend.release
    async def unavailable(*args):raise AccountingError('unavailable')
    monkeypatch.setattr(owner.owner.backend,'release',unavailable)
    first=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert first.status_code==503,first.text
    monkeypatch.setattr(owner.owner.backend,'release',original)
    from ai_service.accounting import InferenceAccounting
    from ai_service.infrastructure.persistence.accounting_journal import PostgresJournal
    prior=owner.owner
    replica=InferenceAccounting(prior.backend,PostgresJournal(prior.journal.dsn),mode=prior.mode,model_resources=prior.model_resources,input_limits=prior.input_limits)
    owner.app.state.accounting=replica
    again=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert again.status_code==200,again.text
    assert owner.model.calls()==1
    scope=Scope(owner.config['tenant_id'],owner.config['renter_id'])
    balance=await replica.backend.balance(scope,'tokens')
    assert balance.consumed.amount==5 and balance.reserved.amount==0


async def test_unmeasured_stream_cannot_reexecute(owner):
    owner.model.scenario('cancel')
    task=asyncio.create_task(owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner)))
    try:
        for _ in range(100):
            if owner.model.calls():break
            await asyncio.sleep(.02)
        assert owner.model.calls()==1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
    finally:
        if not task.done():task.cancel()
    retry=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert retry.status_code==409,retry.text
    assert owner.model.calls()==1
    scope=Scope(owner.config['tenant_id'],owner.config['renter_id'])
    row=await owner.owner.journal.read(scope,uuid.UUID(owner.config['request_id']))
    assert row['stage']=='running' and 'result' not in row


async def test_cross_tenant_and_model_authorization(owner):
    wrong=dict(owner.headers,**{'X-Tenant-ID':owner.config['other_tenant_id']})
    response=await owner.client.post('/api/v1/ai/inference',headers=wrong,json=body(owner))
    assert response.status_code==403,response.text
    wrong_model=dict(body(owner),model='unrelated-model')
    response=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=wrong_model)
    assert response.status_code==403,response.text
    assert owner.model.calls()==0
    with pytest.raises(AccountingError,match='not_found'):
        await owner.owner.journal.read(Scope(owner.config['other_tenant_id'],owner.config['other_renter_id']),uuid.UUID(owner.config['request_id']))


@pytest.fixture
def outbox_database():
    import json
    from sqlalchemy import create_engine
    path=Path(os.environ['AI_ACCOUNTING_FIXTURE_SCRIPT'])
    spec=importlib.util.spec_from_file_location('infra_outbox_fixture',path)
    fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
    fixture.environment(os.environ)
    subprocess.run([sys.executable,str(path),'reset-case'],check=True,timeout=90)
    directory=Path(os.environ['AI_ACCOUNTING_FIXTURE_DIR'])
    engine=create_engine((directory/'owner-url').read_text().strip())
    config=json.loads(Path(os.environ['AI_ACCOUNTING_SCOPES']).read_text())
    try:yield engine,config
    finally:
        engine.dispose()
        subprocess.run([sys.executable,str(path),'reset-case'],check=True,timeout=90)


def outbox_business(session,config,kind):
    from decimal import Decimal
    tenant=uuid.UUID(config['tenant_id']);actor=uuid.UUID(config['renter_id'])
    from controlplane_db.models import AiInferenceRecord
    from controlplane_events.payloads.tokens_used import TokensUsedEvent
    identifier=uuid.UUID(config['request_id'])
    session.add(AiInferenceRecord(id=identifier,tenant_id=tenant,user_id=actor,model=config['model'],
        input_tokens=2,output_tokens=3,cost_usd=Decimal(0),billing_mode='none',budget_id=None))
    payload=TokensUsedEvent(user_id=actor,tenant_id=tenant,model=config['model'],input_tokens=2,output_tokens=3,cost_usd=Decimal(0)).to_envelope_payload()
    return AiInferenceRecord,identifier,'tokens.used.v1',payload


def outbox_case(kind,outcome):
    async def case(outbox_database,monkeypatch):
        from sqlalchemy import text,select,func
        from sqlalchemy.orm import Session
        from sqlalchemy.exc import DBAPIError
        from ai_service import outbox
        engine,config=outbox_database;tenant=uuid.UUID(config['tenant_id'])
        def scoped(session):session.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),{'tenant':str(tenant)})
        with Session(engine) as session:
            scoped(session)
            model,identifier,event_type,payload=outbox_business(session,config,kind)
            session.flush()
            if outcome=='insert_failure':
                def refused(sync,envelope,*,event_id):
                    sync.execute(text("INSERT INTO service_outbox(id,tenant_id,envelope) VALUES (:id,NULL,'{}'::jsonb)"),{'id':event_id})
                monkeypatch.setattr(outbox,'enqueue',refused)
                with pytest.raises(DBAPIError):
                    outbox.enqueue_in_session(session,tenant_id=tenant,business_id=identifier,event_type=event_type,payload=payload)
                session.rollback()
            else:
                first=outbox.enqueue_in_session(session,tenant_id=tenant,business_id=identifier,event_type=event_type,payload=payload)
                if outcome=='rollback':session.rollback()
                else:session.commit()
                if outcome=='retry':
                    scoped(session)
                    assert outbox.enqueue_in_session(session,tenant_id=tenant,business_id=identifier,event_type=event_type,payload=payload)==first
                    session.commit()
        with Session(engine) as session:
            scoped(session)
            count=1 if outcome in ('commit','retry') else 0
            assert session.scalar(select(func.count()).select_from(model).where(model.tenant_id==tenant))==count
            assert session.scalar(text('SELECT count(*) FROM service_outbox'))==count
            if count:
                stored=session.scalar(text('SELECT envelope FROM service_outbox'))
                assert stored['tenant_id']==str(tenant) and stored['payload']==payload
    return case


for _producer in ['neutral_inference']:
    for _outcome in ('commit','rollback','insert_failure','retry'):
        globals()[f'test_outbox_{_producer}_{_outcome}']=outbox_case(_producer,_outcome)


async def test_organization_members_share_quota_with_private_results(owner):
    from controlplane_accounting import organization_scope
    owner.enable_organization()
    original=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert original.status_code==200,original.text
    member_headers=dict(owner.headers,Authorization='Bearer '+owner.config['member_id'])
    member=await owner.client.post('/api/v1/ai/inference',headers=member_headers,json=body(owner))
    assert member.status_code==200,member.text
    assert original.json()['accounting_ref']!=member.json()['accounting_ref']
    for actor in (owner.config['renter_id'],owner.config['member_id']):
        row=await owner.owner.journal.read(Scope(owner.config['tenant_id'],actor),uuid.UUID(owner.config['request_id']))
        assert row['organization_id']==owner.config['organization_id'] and row['mode'].startswith('org:')
    quota=organization_scope(owner.config['tenant_id'],owner.config['organization_id'])
    assert (await owner.owner.backend.balance(quota,'tokens')).consumed.amount==10
    personal=Scope(owner.config['tenant_id'],owner.config['renter_id'])
    assert (await owner.owner.backend.balance(personal,'tokens')).consumed.amount==0
    assert owner.model.calls()==2


async def test_organization_switch_and_revocation_refuse_replay(owner):
    owner.enable_organization()
    first=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert first.status_code==200,first.text
    owner.authority.organization_id=owner.config['other_organization_id']
    changed=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert changed.status_code==403,changed.text
    owner.authority.organization_id=owner.config['organization_id']
    owner.authority.allowed=False
    revoked=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert revoked.status_code==403,revoked.text
    assert owner.model.calls()==1


async def test_historical_actor_intent_keeps_original_quota(owner):
    first=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert first.status_code==200,first.text
    owner.enable_organization()
    replay=await owner.client.post('/api/v1/ai/inference',headers=owner.headers,json=body(owner))
    assert replay.status_code==200 and replay.json()==first.json()
    from controlplane_accounting import organization_scope
    quota=organization_scope(owner.config['tenant_id'],owner.config['organization_id'])
    assert (await owner.owner.backend.balance(quota,'tokens')).consumed.amount==0
    assert (await owner.owner.backend.balance(Scope(owner.config['tenant_id'],owner.config['renter_id']),'tokens')).consumed.amount==5
    assert owner.model.calls()==1
