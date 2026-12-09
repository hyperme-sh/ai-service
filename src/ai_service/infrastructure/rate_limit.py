"""Re-export shared limiter (implementation lives in controlplane-core)."""

from __future__ import annotations

from api.infrastructure.tenant_user_rate_limiter import TenantUserRateLimiter

__all__ = ["TenantUserRateLimiter"]
