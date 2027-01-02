"""AI service client for Plane's tenant-scoped operations."""
from dataclasses import dataclass
import asyncio
from uuid import uuid4
import hashlib
import os

import httpx
from controlplane_identity.security.service_tokens import configured_client
from fastapi import HTTPException
from controlplane_accounting import AccountingError
from controlplane_accounting.contract import ERROR_STATUS


async def call(tenant, path, *, body=None, params=None, method=None, purchase=False):
    base = os.getenv("HYPERMESH_PLANE_URL") or os.getenv("PLANE_SERVICE_URL")
    pilot = not purchase and os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test"
    if not base:
        raise HTTPException(503, "Plane is not configured")
    url = f"{base.rstrip('/')}/api/v1/hypermesh/internal/ai/{tenant}/{path}"
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            async def send(token, request_id):
                headers = {"Authorization": "Bearer " + token, "X-Tenant-ID": str(tenant)}
                if request_id:
                    headers["X-Request-ID"] = request_id
                return await client.request(method or ("POST" if body is not None else "GET"),
                                            url, params=params, json=body, headers=headers)

            if pilot:
                deadline = asyncio.get_running_loop().time() + 15
                caller = configured_client("svc-ai-service", "AI_SERVICE_PRIVATE_KEY")
                response = await caller.request(audience="plane", scopes=frozenset({"plane.ai"}),
                                                request_id=str(uuid4()), deadline=deadline, send=send)
            else:
                token = os.getenv("PLANE_AI_PURCHASE_TOKEN" if purchase else "PLANE_AI_TOKEN")
                if not token:
                    raise HTTPException(503, "Plane is not configured")
                response = await send(token, None)
        if response.is_error and path.startswith("accounting-requests/"):
            detail = response.json().get("detail")
            if isinstance(detail, str) and ERROR_STATUS.get(detail) == response.status_code:
                raise AccountingError(detail)
        if response.is_error and (
            path.startswith("review-requests/") or path == "model-rates"
        ):
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = None
            if isinstance(detail, str):
                raise HTTPException(response.status_code, detail)
        if response.status_code == 409:
            raise HTTPException(409, "Conflicting Plane operation")
        response.raise_for_status()
        try:
            data = response.json()
        except ValueError as exc:
            if path == "model-rates":
                raise HTTPException(503, "Invalid Plane model-rates response: expected JSON") from exc
            raise
        if isinstance(data, dict):
            return data
        if path == "model-rates":
            raise HTTPException(503, "Invalid Plane model-rates response: expected an object")
    except AccountingError:
        raise
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    raise HTTPException(503, "Plane unavailable")


@dataclass(frozen=True)
class PlaneAccounting:
    organization_id: str | None = None

    @property
    def journal(self):
        return self

    def for_organization(self, scope, organization_id, request_id):
        return PlaneAccounting(str(organization_id))

    @staticmethod
    def model_resource(model):
        return "model:" + hashlib.sha256(model.encode()).hexdigest()

    async def command(self, scope, operation, action, **values):
        return await call(scope.tenant_id, f"accounting-requests/{scope.subject_id}/{operation}",
                          body=dict(action=action, organization_id=self.organization_id, **values))

    async def read(self, scope, operation):
        return await self.command(scope, operation, "read")

    async def prepare(self, scope, operation, **values):
        return await self.command(scope, operation, "prepare", **values)

    async def claim(self, scope, operation):
        row = await self.command(scope, operation, "claim")
        if row.get("stage") != "running":
            raise AccountingError("conflict")

    async def measured(self, scope, operation, **values):
        await self.command(scope, operation, "measured", **values)

    async def finish(self, scope, operation):
        return await self.command(scope, operation, "finish")


async def verify_agent_entitlement(*, tenant_id, buyer_id, purchase_id, license_key):
    digest = hashlib.sha256(license_key.encode()).hexdigest()
    reply = await call(tenant_id, f"entitlements/{buyer_id}/{purchase_id}", body={"license_hash": digest})
    return reply.get("allowed") is True
