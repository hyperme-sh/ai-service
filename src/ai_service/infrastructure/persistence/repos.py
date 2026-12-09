"""Async repository for ai_inference_records."""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from controlplane_db.models import AiInferenceRecord


class SqlAiInferenceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create_neutral(self, *, id, tenant_id, user_id, model, input_tokens, output_tokens):
        from sqlalchemy.dialects.postgresql import insert
        await self._s.execute(insert(AiInferenceRecord).values(
            id=id, tenant_id=tenant_id, user_id=user_id, model=model,
            input_tokens=input_tokens, output_tokens=output_tokens,
            cost_usd=Decimal(0), billing_mode='none', budget_id=None,
        ).on_conflict_do_nothing(index_elements=['id']))

    async def list_for_tenant(
        self,
        tenant_id: uuid.UUID,
        *,
        limit: int,
        offset: int,
        user_id: uuid.UUID | None = None,
    ) -> tuple[list[AiInferenceRecord], int]:
        conds = [AiInferenceRecord.tenant_id == tenant_id]
        if user_id is not None:
            conds.append(AiInferenceRecord.user_id == user_id)
        total = (
            await self._s.execute(
                select(func.count()).select_from(AiInferenceRecord).where(*conds)
            )
        ).scalar_one()
        q = (
            select(AiInferenceRecord)
            .where(*conds)
            .order_by(AiInferenceRecord.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        res = await self._s.execute(q)
        return list(res.scalars().all()), int(total)

    async def tenant_usage_summary(self, tenant_id: uuid.UUID) -> tuple[Decimal, int, int]:
        """Returns (total_cost_usd, total_input_tokens, total_output_tokens) for tenant."""
        row = (
            await self._s.execute(
                select(
                    func.coalesce(func.sum(AiInferenceRecord.cost_usd), 0),
                    func.coalesce(func.sum(AiInferenceRecord.input_tokens), 0),
                    func.coalesce(func.sum(AiInferenceRecord.output_tokens), 0),
                ).where(AiInferenceRecord.tenant_id == tenant_id)
            )
        ).one()
        cost = row[0] if isinstance(row[0], Decimal) else Decimal(str(row[0]))
        return cost, int(row[1]), int(row[2])
