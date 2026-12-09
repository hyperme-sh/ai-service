"""Validate the actual producer's quantized cost representation."""
import uuid

import pytest

from decimal import Decimal
from controlplane_events.contracts import validate_event_payload
from controlplane_events.payloads.tokens_used import TokensUsedEvent


def test_neutral_zero_cost_wire_contract():
    cost = Decimal('0.00000000')
    assert str(cost) == '0E-8'
    payload = TokensUsedEvent(user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), model='test',
                              input_tokens=1, output_tokens=1, cost_usd=cost).to_envelope_payload()
    validate_event_payload('tokens.used.v1', payload)
