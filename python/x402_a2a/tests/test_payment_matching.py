# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Tests for payment requirement matching and tier metadata in x402ServerExecutor."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from a2a.types import Message, Task, TaskState, TaskStatus, TextPart

from x402_a2a.executors.server import x402ServerExecutor
from x402_a2a.types import (
    PaymentPayload,
    PaymentRequirements,
    PaymentStatus,
    SettleResponse,
    VerifyResponse,
    x402ErrorCode,
    x402Metadata,
)


def _requirement(
    amount: str,
    resource: str,
    pay_to: str = "0x1234567890abcdef",
    network: str = "base-sepolia",
) -> PaymentRequirements:
    return PaymentRequirements(
        scheme="exact",
        network=network,
        max_amount_required=amount,
        resource=resource,
        description=f"Tier {resource}",
        mime_type="application/json",
        pay_to=pay_to,
        max_timeout_seconds=600,
        asset="0x456",
    )


def _payload(
    value: str,
    to: str = "0x1234567890abcdef",
    network: str = "base-sepolia",
) -> PaymentPayload:
    return PaymentPayload(
        x402_version=1,
        scheme="exact",
        network=network,
        payload={
            "signature": "0xabc",
            "authorization": {
                "from": "0x789",
                "to": to,
                "value": value,
                "valid_after": "0",
                "valid_before": "9999999999",
                "nonce": "0xdef",
            },
        },
    )


def _new_task(task_id: str) -> Task:
    return Task(
        id=task_id,
        contextId="ctx",
        status=TaskStatus(state=TaskState.working),
        metadata={},
    )


def _paid_context(task: Task, payload: PaymentPayload) -> MagicMock:
    context = MagicMock()
    context.task_id = task.id
    context.context_id = task.context_id
    context.current_task = task
    context.message = Message(
        messageId="msg-1",
        role="user",
        parts=[TextPart(text="pay")],
        metadata={
            x402Metadata.STATUS_KEY: PaymentStatus.PAYMENT_SUBMITTED.value,
            x402Metadata.PAYLOAD_KEY: payload.model_dump(by_alias=True),
        },
    )
    return context


class RecordingDelegate:
    def __init__(self):
        self.seen_metadata: list[dict] = []

    async def execute(self, context, event_queue):
        self.seen_metadata.append(dict(context.current_task.metadata or {}))

    async def cancel(self, context, event_queue):
        pass


class FakeServerExecutor(x402ServerExecutor):
    def __init__(self, delegate):
        super().__init__(delegate=delegate, config=MagicMock())
        self.verify_payment = AsyncMock(
            return_value=VerifyResponse(is_valid=True, payer="0x789")
        )
        self.settle_payment = AsyncMock(return_value=SettleResponse(success=True))

    async def verify_payment(self, payload, requirements):
        raise NotImplementedError

    async def settle_payment(self, payload, requirements):
        raise NotImplementedError


@pytest.mark.asyncio
async def test_tiered_pricing_selects_highest_covered_tier_and_exposes_metadata():
    basic = _requirement("1000000", "/generate-image/basic")
    premium = _requirement("5000000", "/generate-image/premium")

    # Paying the premium price must match premium, not collapse to basic.
    delegate = RecordingDelegate()
    executor = FakeServerExecutor(delegate)
    task = _new_task("task-premium")
    executor._payment_requirements_store[task.id] = [basic, premium]

    await executor.execute(_paid_context(task, _payload("5000000")), AsyncMock())

    executor.verify_payment.assert_called_once()
    assert executor.verify_payment.call_args[0][1] == premium
    executor.settle_payment.assert_called_once()
    assert executor.settle_payment.call_args[0][1] == premium
    assert delegate.seen_metadata == [
        {
            "x402_payment_verified": True,
            "x402_payment_tier": "/generate-image/premium",
            "x402_payment_max_amount_required": "5000000",
        }
    ]


@pytest.mark.asyncio
async def test_tiered_pricing_basic_payment_exposes_basic_tier_to_delegate():
    basic = _requirement("1000000", "/generate-image/basic")
    premium = _requirement("5000000", "/generate-image/premium")

    delegate = RecordingDelegate()
    executor = FakeServerExecutor(delegate)
    task = _new_task("task-basic")
    executor._payment_requirements_store[task.id] = [basic, premium]

    # Paying between basic and premium still only qualifies for basic.
    await executor.execute(_paid_context(task, _payload("2500000")), AsyncMock())

    assert executor.verify_payment.call_args[0][1] == basic
    assert delegate.seen_metadata == [
        {
            "x402_payment_verified": True,
            "x402_payment_tier": "/generate-image/basic",
            "x402_payment_max_amount_required": "1000000",
        }
    ]


@pytest.mark.asyncio
async def test_underpayment_below_all_tiers_is_rejected():
    basic = _requirement("1000000", "/generate-image/basic")
    premium = _requirement("5000000", "/generate-image/premium")

    delegate = RecordingDelegate()
    executor = FakeServerExecutor(delegate)
    task = _new_task("task-underpay")
    executor._payment_requirements_store[task.id] = [basic, premium]

    await executor.execute(_paid_context(task, _payload("999999")), AsyncMock())

    executor.verify_payment.assert_not_called()
    executor.settle_payment.assert_not_called()
    assert delegate.seen_metadata == []
    assert task.status.message is not None
    assert task.status.message.metadata is not None
    assert (
        task.status.message.metadata.get(x402Metadata.ERROR_KEY)
        == x402ErrorCode.INVALID_SIGNATURE
    )


@pytest.mark.asyncio
async def test_matching_filters_by_pay_to_case_insensitively():
    merchant_a = _requirement("1000000", "/a", pay_to="0xAaAaAaAaAaAaAaAa")
    merchant_b = _requirement("1000000", "/b", pay_to="0xBbBbBbBbBbBbBbBb")

    delegate = RecordingDelegate()
    executor = FakeServerExecutor(delegate)
    task = _new_task("task-payto")
    executor._payment_requirements_store[task.id] = [merchant_a, merchant_b]

    await executor.execute(
        _paid_context(task, _payload("1000000", to="0xbbbbbbbbbbbbbbbb")),
        AsyncMock(),
    )

    assert executor.verify_payment.call_args[0][1] == merchant_b
    assert delegate.seen_metadata[0]["x402_payment_tier"] == "/b"


@pytest.mark.asyncio
async def test_mismatched_pay_to_is_rejected():
    option = _requirement("1000000", "/only", pay_to="0x1111111111111111")

    delegate = RecordingDelegate()
    executor = FakeServerExecutor(delegate)
    task = _new_task("task-wrong-to")
    executor._payment_requirements_store[task.id] = [option]

    await executor.execute(
        _paid_context(task, _payload("1000000", to="0x2222222222222222")),
        AsyncMock(),
    )

    executor.verify_payment.assert_not_called()
    executor.settle_payment.assert_not_called()
    assert delegate.seen_metadata == []
