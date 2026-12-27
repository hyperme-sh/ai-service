"""Inference with scoped accounting and measured token usage."""
from decimal import Decimal
import asyncio
import os
import uuid
import httpx

from fastapi import HTTPException
from controlplane_accounting import AccountingError, Scope
from controlplane_api.config import settings
from ai_service.plane import PlaneAccounting
from ai_service.domain.dtos import InferenceResponse


def configured():
    return PlaneAccounting()


async def execute(request, body, tenant_id, actor):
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
            except AccountingError:
                raise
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
    from ai_service.outbox import deliver
    await deliver(tenant_id, inference_id)
    if row.get('accounting_status') == 'expired_unfunded':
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
