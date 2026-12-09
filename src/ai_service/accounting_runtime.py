"""Inference with scoped accounting and measured token usage."""
from decimal import Decimal
import asyncio
import os
import json
import uuid
import httpx

from fastapi import HTTPException
from controlplane_accounting import AccountingError, Scope
from controlplane_accounting.config import configured_backend
from controlplane_api.config import settings

from ai_service.accounting import InferenceAccounting
from ai_service.infrastructure.persistence.accounting_journal import PostgresJournal
from ai_service.domain.dtos import InferenceResponse


def configured():
    mode = os.environ.get('ACCOUNTING_BACKEND')
    config = dict(os.environ)
    dsn = config.get('ACCOUNTING_DATABASE_URL') or settings.database_url
    dsn = dsn.replace('postgresql+asyncpg://', 'postgresql://').replace('postgresql+psycopg://', 'postgresql://')
    config['ACCOUNTING_DATABASE_URL'] = dsn
    backend = configured_backend(config, authorize=lambda scope, operation: operation != 'grant', units=('tokens',))
    resources = json.loads(config.get('AI_ACCOUNTING_MODEL_RESOURCES_JSON', '{}'))
    if not isinstance(resources, dict): raise ValueError('Invalid model accounting map')
    for model, resource in resources.items():
        if not isinstance(model, str) or not model or not isinstance(resource, str) or not resource.startswith('listing:'):
            raise ValueError('Invalid model accounting map')
        if resource != 'listing:' + str(uuid.UUID(resource[8:])):
            raise ValueError('Noncanonical model funding resource')
    limits = json.loads(config.get('AI_ACCOUNTING_MODEL_INPUT_LIMITS_JSON', '{}'))
    if not isinstance(limits, dict) or any(not isinstance(k,str) or not k or type(v) is not int or not 1 <= v <= 2**31-1 for k,v in limits.items()):
        raise ValueError('Invalid model input limits')
    return InferenceAccounting(backend, PostgresJournal(dsn), mode=mode or 'internal', model_resources=resources, input_limits=limits)


async def execute(request, body, tenant_id, actor, session):
    if body.billing_mode != 'none' or body.budget_id is not None:
        raise HTTPException(409, 'The configured inference backend uses its own funding scope')
    owner = request.app.state.accounting
    if owner is None:
        raise HTTPException(503, 'Accounting backend is unavailable')
    from ai_service.infrastructure.acl_client import enforce_rbac_http
    resource = owner.model_resource(body.model)
    if not await enforce_rbac_http(request, sub=f'user:{actor}', obj=resource, act='invoke'):
        raise HTTPException(403, 'Model access denied')
    base = settings.ai_upstream_base_url
    if not base:
        raise HTTPException(503, 'AI upstream is not configured')
    if body.request_id is None:
        raise HTTPException(400, 'request_id is required for neutral accounting')
    request_id = body.request_id
    scope = Scope(str(tenant_id), str(actor))
    max_tokens = body.max_tokens if body.max_tokens is not None else settings.ai_default_max_tokens
    try:
        owner = await bind_organization(owner, request, scope, request_id)
        row = await owner.prepare(scope, request_id, model=body.model, prompt=body.prompt, max_tokens=max_tokens)
        if row['stage'] == 'reserved':
            await owner.claim(scope, request_id)
            from ai_service.infrastructure.metered_llm import completion
            # Unknown transport/cancellation outcomes remain running; replay cannot
            # re-execute the model or release unmeasured work as if it were free.
            async def measured(text, inp, out):
                await asyncio.shield(owner.measured(scope, request_id, text=text, input_tokens=inp, output_tokens=out))
            try:
                async with asyncio.timeout(120):
                    await completion(base_url=base, api_key=settings.ai_upstream_api_key,
                        model=body.model, prompt=body.prompt, max_tokens=max_tokens, on_usage=measured)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # Connection establishment failed before the request was sent.
                await owner.measured(scope, request_id, text='', input_tokens=0, output_tokens=0, outcome='connection_failed')
                await owner.finish(scope, request_id)
                raise HTTPException(503, 'Model connection failed') from None
            except (httpx.HTTPError, ValueError, TimeoutError):
                raise HTTPException(502, 'Model outcome is unknown; retry cannot repeat inference') from None
        row = await owner.finish(scope, request_id)
    except AccountingError as exc:
        raise HTTPException(exc.status_code, 'Accounting ' + exc.code) from None
    result = row['result']
    if result['outcome'] == 'usage_exceeded_bound':
        raise HTTPException(502, 'Authoritative model usage exceeded its configured bound; usage retained for reconciliation')
    if result['outcome'] != 'complete':
        raise HTTPException(503, 'Model connection failed')
    inference_id = uuid.uuid5(uuid.NAMESPACE_URL, f'ai:{tenant_id}:{actor}:{request_id}')
    from ai_service.infrastructure.persistence.repos import SqlAiInferenceRepository
    await SqlAiInferenceRepository(session).create_neutral(id=inference_id, tenant_id=tenant_id,
        user_id=actor, model=body.model, input_tokens=result['input_tokens'], output_tokens=result['output_tokens'])
    from ai_service.outbox import publish_in_session
    from controlplane_events.payloads.tokens_used import TokensUsedEvent
    await publish_in_session(session,tenant_id=tenant_id,business_id=inference_id,event_type='tokens.used.v1',
        payload=TokensUsedEvent(user_id=actor,tenant_id=tenant_id,model=body.model,
            input_tokens=result['input_tokens'],output_tokens=result['output_tokens'],cost_usd=Decimal(0)).to_envelope_payload())
    if row.get('accounting_status') == 'expired_unfunded':
        request.state.commit_measured_usage = True
        raise HTTPException(503, 'Measured usage retained; expired reservation requires reconciliation')
    return InferenceResponse(text=result['text'], model=body.model, input_tokens=result['input_tokens'],
        output_tokens=result['output_tokens'], cost_usd=Decimal(0), inference_id=inference_id,
        accounting_ref=row['accounting_ref'], quantity={'amount':result['input_tokens'] + result['output_tokens'], 'unit':'tokens'})


async def bind_organization(owner, request, scope, request_id):
    """Keep original actor intents; bind new org intents before quota mutations."""
    try:
        saved = await owner.journal.read(scope, request_id)
    except AccountingError as exc:
        if exc.code != 'not_found':
            raise
        saved = None
    required = os.environ.get('USER_SCOPED_AUTHORITY_REQUIRED') == '1'
    org_intent = saved is not None and saved['mode'].startswith('org:')
    if not required and not org_intent:
        return owner
    from ai_service.organization_authority import billing_context
    fact = await billing_context(request.headers.get('authorization', ''),
        uuid.UUID(scope.tenant_id), scope.subject_id)
    if saved is not None and not org_intent:
        # Historical references retain their original actor principal.
        return owner
    if org_intent and saved.get('organization_id') != str(fact.organization_id):
        raise AccountingError('forbidden')
    return owner.for_organization(scope, fact.organization_id, request_id)
