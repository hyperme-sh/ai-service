"""Read deterministic policy without entering the AIuditor review flow."""
import os
from typing import Literal

import httpx
from pydantic import BaseModel, StrictBool

from ai_service.domain.decision_dtos import Candidate, Decision, PricingInput


class Locality(BaseModel):
    require_local: StrictBool


class Verdict(BaseModel):
    action: Literal["allow", "deny", "hold", "reroute"]
    permitted_models: set[str]
    avoid_providers: set[str]
    locality: Locality

    def permits(self, item: Candidate, local_only: bool) -> bool:
        return (
            self.action in ("allow", "reroute")
            and item.model_id in self.permitted_models
            and item.provider not in self.avoid_providers
            and (item.locality == "local" or not (local_only or self.locality.require_local))
        )


async def read(body: Decision, candidates: list[Candidate]) -> Verdict:
    headers = {
        "X-Internal-Token": os.environ["AIUDITOR_AI_SERVICE_READER_TOKEN"],
        "X-Caller-Tenant-ID": os.environ["AIUDITOR_AI_SERVICE_READER_TENANT_ID"],
        "X-Tenant-ID": str(body.subject.tenant_id),
    }
    payload = body.input.model_dump(mode="json", include={"purpose", "connection_id", "prompt_class"})
    if isinstance(body.input, PricingInput):
        payload = {"purpose": "service", "prompt_class": body.decision_class}
    payload["subject"] = body.subject.model_dump(mode="json", exclude={"task_id"})
    payload["candidates"] = [item.model_dump() for item in candidates]
    url = os.environ["AIUDITOR_URL"].rstrip("/") + "/api/v1/aiuditor/deterministic-policy"
    async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
        response = await client.post(url, headers=headers, json=payload)
        response.raise_for_status()
        return Verdict.model_validate(response.json())
