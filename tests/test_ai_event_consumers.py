"""Unit tests for AI event consumers (agent entitlements)."""

from __future__ import annotations

import hashlib
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.common.event_types import PURCHASE_COMPLETED_V1
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.payloads.purchase_completed import PurchaseCompletedEvent

from ai_service.infrastructure.event_consumers import build_ai_event_consumers


@pytest.mark.asyncio
async def test_purchase_completed_inserts_entitlement_for_agent_listing():
    tid = uuid.uuid4()
    lid = uuid.uuid4()
    buyer = uuid.uuid4()
    pur = uuid.uuid4()
    lic = "secret-license"
    mock_listing = MagicMock()
    mock_listing.listing_type = "agent"

    mock_session = MagicMock()
    mock_session.commit = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_listing
    mock_session.execute = AsyncMock(side_effect=[MagicMock(), mock_result])
    mock_maker = MagicMock()
    mock_maker.return_value.__aenter__ = AsyncMock(return_value=mock_session)
    mock_maker.return_value.__aexit__ = AsyncMock(return_value=None)

    consumer = build_ai_event_consumers("postgresql://localhost/controlplane")

    with patch(
        "ai_service.infrastructure.event_consumers.get_session_maker",
        return_value=mock_maker,
    ):
        env = ControlPlaneEventEnvelope(
            event_type=PURCHASE_COMPLETED_V1,
            service="marketplace-service",
            tenant_id=tid,
            payload=PurchaseCompletedEvent(
                purchase_id=pur,
                listing_id=lid,
                buyer_id=buyer,
                tenant_id=tid,
                license_key=lic,
            ).to_envelope_payload(),
        )
        await consumer.handle_message(
            key=None,
            value=env.model_dump_json().encode("utf-8"),
            headers={},
        )

    mock_session.add.assert_called_once()
    added = mock_session.add.call_args[0][0]
    assert added.license_key_sha256 == hashlib.sha256(lic.encode("utf-8")).hexdigest()
    mock_session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_purchase_completed_skips_non_agent():
    tid = uuid.uuid4()
    mock_listing = MagicMock()
    mock_listing.listing_type = "plugin"

    mock_session = MagicMock()
    mock_session.commit = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_listing
    mock_session.execute = AsyncMock(side_effect=[MagicMock(), mock_result])
    mock_maker = MagicMock()
    mock_maker.return_value.__aenter__ = AsyncMock(return_value=mock_session)
    mock_maker.return_value.__aexit__ = AsyncMock(return_value=None)

    consumer = build_ai_event_consumers("postgresql://localhost/controlplane")

    with patch(
        "ai_service.infrastructure.event_consumers.get_session_maker",
        return_value=mock_maker,
    ):
        env = ControlPlaneEventEnvelope(
            event_type=PURCHASE_COMPLETED_V1,
            service="marketplace-service",
            tenant_id=tid,
            payload=PurchaseCompletedEvent(
                purchase_id=uuid.uuid4(),
                listing_id=uuid.uuid4(),
                buyer_id=uuid.uuid4(),
                tenant_id=tid,
                license_key="x",
            ).to_envelope_payload(),
        )
        await consumer.handle_message(
            key=None,
            value=env.model_dump_json().encode("utf-8"),
            headers={},
        )

    mock_session.add.assert_not_called()


@pytest.mark.parametrize("legacy_setting", [None, "retired-transport"])
def test_consumer_uses_postgres_delivery(monkeypatch, legacy_setting):
    from controlplane_api.config import settings
    from controlplane_events.routing_consumer import RoutingControlPlaneConsumer
    monkeypatch.setattr(settings, "azure_service_bus_connection_string", legacy_setting)
    consumer = build_ai_event_consumers("postgresql://fixture:fixture@localhost/fixture")
    assert isinstance(consumer, RoutingControlPlaneConsumer)
