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
"""Tests for per-instance isolation and bounding of _payment_requirements_store."""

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
    x402PaymentRequiredException,
)


def _requirements(amount: str = "100") -> PaymentRequirements:
    return PaymentRequirements(
        scheme="exact",
        network="base-sepolia",
        max_amount_required=amount,
        resource="/test",
        description="Test",
        mime_type="text/plain",
        pay_to="0x123",
        max_timeout_seconds=60,
        asset="0x456",
    )


def _payload(nonce: str = "0xdef", valid_before: str = "9999999999") -> PaymentPayload:
    return PaymentPayload(
        x402_version=1,
        scheme="exact",
        network="base-sepolia",
        payload={
            "signature": "0xabc",
            "authorization": {
                "from": "0x789",
                "to": "0x123",
                "value": "100",
                "valid_after": "0",
                "valid_before": valid_before,
                "nonce": nonce,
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


def _context(task: Task, metadata: dict) -> MagicMock:
    context = MagicMock()
    context.task_id = task.id
    context.context_id = task.context_id
    context.current_task = task
    context.message = Message(
        messageId="msg",
        role="user",
        parts=[TextPart(text="hello")],
        metadata=metadata,
    )
    return context


def _error_code(task: Task):
    assert task.status.message is not None
    assert task.status.message.metadata is not None
    return task.status.message.metadata.get(x402Metadata.ERROR_KEY)


class QuotingDelegate:
    """Delegate that always raises x402PaymentRequiredException."""

    def __init__(self, amount: str = "100"):
        self.amount = amount

    async def execute(self, context, event_queue):
        raise x402PaymentRequiredException(
            "payment required", _requirements(self.amount)
        )

    async def cancel(self, context, event_queue):
        pass


class FakeServerExecutor(x402ServerExecutor):
    def __init__(self, delegate, max_pending_quotes=None):
        super().__init__(
            delegate=delegate,
            config=MagicMock(),
            max_pending_quotes=max_pending_quotes,
        )
        self.verify_payment = AsyncMock(
            return_value=VerifyResponse(is_valid=True, payer="0x789")
        )
        self.settle_payment = AsyncMock(return_value=SettleResponse(success=True))

    async def verify_payment(self, payload, requirements):
        raise NotImplementedError

    async def settle_payment(self, payload, requirements):
        raise NotImplementedError


class OtherServerExecutor(FakeServerExecutor):
    """Distinct subclass to verify stores are not shared across subclasses."""


@pytest.mark.asyncio
async def test_payment_requirements_store_is_isolated_per_instance():
    assert not hasattr(x402ServerExecutor, "_payment_requirements_store")

    first = FakeServerExecutor(QuotingDelegate())
    second = FakeServerExecutor(QuotingDelegate())
    other = OtherServerExecutor(QuotingDelegate())

    assert first._payment_requirements_store is not second._payment_requirements_store
    assert first._payment_requirements_store is not other._payment_requirements_store

    await first.execute(_context(_new_task("task-isolated"), {}), AsyncMock())

    assert "task-isolated" in first._payment_requirements_store
    assert "task-isolated" not in second._payment_requirements_store
    assert "task-isolated" not in other._payment_requirements_store


@pytest.mark.asyncio
async def test_abandoned_quotes_evicted_fifo_at_default_cap():
    executor = FakeServerExecutor(QuotingDelegate())
    cap = x402ServerExecutor._MAX_PENDING_QUOTES

    for i in range(cap * 2):
        await executor.execute(_context(_new_task(f"abandoned-{i}"), {}), AsyncMock())

    assert len(executor._payment_requirements_store) == cap
    assert "abandoned-0" not in executor._payment_requirements_store
    assert f"abandoned-{cap - 1}" not in executor._payment_requirements_store
    assert f"abandoned-{cap}" in executor._payment_requirements_store
    assert f"abandoned-{cap * 2 - 1}" in executor._payment_requirements_store


@pytest.mark.asyncio
async def test_evicted_quote_fails_closed_without_verify_or_settle():
    executor = FakeServerExecutor(QuotingDelegate(), max_pending_quotes=2)

    tasks = [_new_task(f"q-{i}") for i in range(3)]
    for task in tasks:
        await executor.execute(_context(task, {}), AsyncMock())

    assert list(executor._payment_requirements_store.keys()) == ["q-1", "q-2"]

    # Paying for the evicted task fails before verify/delegate/settle.
    evicted_ctx = _context(
        tasks[0],
        {
            x402Metadata.STATUS_KEY: PaymentStatus.PAYMENT_SUBMITTED.value,
            x402Metadata.PAYLOAD_KEY: _payload("0x01").model_dump(by_alias=True),
        },
    )
    await executor.execute(evicted_ctx, AsyncMock())
    executor.verify_payment.assert_not_called()
    executor.settle_payment.assert_not_called()
    assert _error_code(tasks[0]) == x402ErrorCode.INVALID_SIGNATURE


@pytest.mark.asyncio
async def test_requoting_existing_task_at_capacity_refreshes_without_evicting_others():
    delegate = QuotingDelegate(amount="100")
    executor = FakeServerExecutor(delegate, max_pending_quotes=2)

    await executor.execute(_context(_new_task("t-1"), {}), AsyncMock())
    await executor.execute(_context(_new_task("t-2"), {}), AsyncMock())

    # Re-quoting t-1 updates its quote and refreshes recency without evicting t-2.
    delegate.amount = "250"
    await executor.execute(_context(_new_task("t-1"), {}), AsyncMock())

    assert list(executor._payment_requirements_store.keys()) == ["t-2", "t-1"]
    assert executor._payment_requirements_store["t-1"][0].max_amount_required == "250"

    # A new quote now evicts t-2 (oldest), keeping the refreshed t-1.
    await executor.execute(_context(_new_task("t-3"), {}), AsyncMock())
    assert list(executor._payment_requirements_store.keys()) == ["t-1", "t-3"]


def test_invalid_max_pending_quotes_raises():
    with pytest.raises(ValueError, match="max_pending_quotes must be positive"):
        FakeServerExecutor(QuotingDelegate(), max_pending_quotes=0)
    with pytest.raises(ValueError, match="max_pending_quotes must be positive"):
        FakeServerExecutor(QuotingDelegate(), max_pending_quotes=-5)
