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
import pytest
import pytest_asyncio
from unittest.mock import AsyncMock

from a2a.server.agent_execution import RequestContext
from a2a.types import Task, Message, MessageSendParams, TaskState, TaskStatus, TextPart
from x402_a2a.executors.server import x402ServerExecutor
from x402_a2a.types import (
    PaymentStatus,
    x402ErrorCode,
    x402ExtensionConfig,
    x402Metadata,
    x402PaymentRequiredException,
    x402PaymentRequiredResponse,
    PaymentPayload,
    PaymentRequirements,
    VerifyResponse,
    SettleResponse,
)
from x402_a2a.core.utils import x402Utils

# --- Fixtures ---


@pytest.fixture
def utils():
    """Returns an instance of x402Utils."""
    return x402Utils()


@pytest.fixture
def sample_task():
    """Returns a sample Task object."""
    return Task(
        id="task-123",
        contextId="context-456",
        status=TaskStatus(state=TaskState.working),
    )


@pytest.fixture
def sample_payment_requirements():
    """Returns a sample PaymentRequirements object."""
    return PaymentRequirements(
        scheme="exact",
        network="base-sepolia",
        pay_to="0x123",
        max_amount_required="100",
        asset="0x456",
        description="Test Payment",
        resource="/test",
        mime_type="application/json",
        max_timeout_seconds=600,
    )


@pytest.fixture
def sample_payment_payload():
    """Returns a sample PaymentPayload object."""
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
                "valid_before": "9999999999",
                "nonce": "0xdef",
            },
        },
    )


# --- Tests for x402Utils ---


def test_create_payment_required_task(utils, sample_task, sample_payment_requirements):
    """
    Tests that `create_payment_required_task` correctly updates the task's
    status and metadata.
    """
    payment_required_response = x402PaymentRequiredResponse(
        x402_version=1,
        accepts=[sample_payment_requirements],
        error="Payment is required",
    )

    updated_task = utils.create_payment_required_task(
        sample_task, payment_required_response
    )

    assert updated_task.status.state == TaskState.input_required
    assert (
        updated_task.status.message.metadata[x402Metadata.STATUS_KEY]
        == PaymentStatus.PAYMENT_REQUIRED.value
    )
    assert updated_task.status.message.metadata[x402Metadata.REQUIRED_KEY] is not None


def test_get_payment_payload_from_message(utils, sample_payment_payload):
    """
    Tests that `get_payment_payload_from_message` correctly parses a
    PaymentPayload from a message's metadata.
    """
    message = Message(
        messageId="msg-1",
        role="user",
        parts=[TextPart(text="test")],
        metadata={
            x402Metadata.PAYLOAD_KEY: sample_payment_payload.model_dump(by_alias=True)
        },
    )

    extracted_payload = utils.get_payment_payload_from_message(message)
    assert isinstance(extracted_payload, PaymentPayload)
    assert extracted_payload.scheme == "exact"
    assert extracted_payload.payload.signature == "0xabc"


# --- Tests for x402ServerExecutor ---


class MockConcreteExecutor(x402ServerExecutor):
    """A concrete implementation of the abstract x402ServerExecutor for testing."""

    async def verify_payment(self, payload, requirements):
        return VerifyResponse(is_valid=True, payer="0x789")

    async def settle_payment(self, payload, requirements):
        return SettleResponse(success=True)


@pytest_asyncio.fixture
async def submitted_payment(sample_payment_payload, sample_payment_requirements):
    delegate = AsyncMock()
    executor = MockConcreteExecutor(delegate=delegate, config=x402ExtensionConfig())
    executor.verify_payment = AsyncMock(
        return_value=VerifyResponse(is_valid=True, payer="0x789")
    )
    executor.settle_payment = AsyncMock(return_value=SettleResponse(success=True))

    event_queue = AsyncMock()

    payment_events = []

    def snapshot_task_event(event):
        if isinstance(event, Task):
            payment_events.append(event.model_copy(deep=True))

    event_queue.enqueue_event.side_effect = snapshot_task_event

    request = Message(
        messageId="request",
        role="user",
        parts=[TextPart(text="Request the paid service")],
    )
    delegate.execute.side_effect = x402PaymentRequiredException(
        "Payment required", sample_payment_requirements
    )
    await executor.execute(
        RequestContext(request=MessageSendParams(message=request)), event_queue
    )
    (payment_required_task,) = payment_events
    assert payment_required_task.status.state == TaskState.input_required
    metadata = payment_required_task.status.message.metadata
    assert metadata[x402Metadata.STATUS_KEY] == PaymentStatus.PAYMENT_REQUIRED.value
    assert metadata[x402Metadata.REQUIRED_KEY]["accepts"] == [
        sample_payment_requirements.model_dump(by_alias=True)
    ]

    delegate.execute.reset_mock(side_effect=True)
    payment_events.clear()
    payment = Message(
        messageId="payment",
        taskId=payment_required_task.id,
        contextId=payment_required_task.context_id,
        role="user",
        parts=[TextPart(text="Submit payment")],
        metadata={
            x402Metadata.STATUS_KEY: PaymentStatus.PAYMENT_SUBMITTED.value,
            x402Metadata.PAYLOAD_KEY: sample_payment_payload.model_dump(by_alias=True),
        },
    )
    context = RequestContext(
        request=MessageSendParams(message=payment), task=payment_required_task
    )
    return executor, delegate, context, event_queue, payment_events


@pytest.mark.asyncio
async def test_server_executor_payment_flow(submitted_payment):
    executor, delegate, context, event_queue, payment_events = submitted_payment
    await executor.execute(context, event_queue)

    executor.verify_payment.assert_awaited_once()
    delegate.execute.assert_awaited_once()
    executor.settle_payment.assert_awaited_once()
    _, completed_task = payment_events
    assert (
        completed_task.status.message.metadata[x402Metadata.STATUS_KEY]
        == PaymentStatus.PAYMENT_COMPLETED.value
    )


@pytest.mark.asyncio
async def test_server_executor_rejects_invalid_payment(submitted_payment):
    executor, delegate, context, event_queue, payment_events = submitted_payment
    reason = "Invalid signature"
    executor.verify_payment.return_value = VerifyResponse(
        is_valid=False, invalid_reason=reason, payer=None
    )

    await executor.execute(context, event_queue)

    executor.verify_payment.assert_awaited_once()
    delegate.execute.assert_not_called()
    executor.settle_payment.assert_not_called()
    (failed_task,) = payment_events
    metadata = failed_task.status.message.metadata
    assert metadata[x402Metadata.STATUS_KEY] == PaymentStatus.PAYMENT_FAILED.value
    assert metadata[x402Metadata.ERROR_KEY] == x402ErrorCode.INVALID_SIGNATURE
    (receipt,) = metadata[x402Metadata.RECEIPTS_KEY]
    assert receipt["success"] is False
    assert receipt["errorReason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "error_code"),
    [
        ("Transaction rejected", x402ErrorCode.SETTLEMENT_FAILED),
        ("Insufficient funds", x402ErrorCode.INSUFFICIENT_FUNDS),
    ],
)
async def test_server_executor_reports_failed_settlement(
    submitted_payment, reason, error_code
):
    executor, delegate, context, event_queue, payment_events = submitted_payment
    failed_receipt = SettleResponse(success=False, error_reason=reason)
    executor.settle_payment.return_value = failed_receipt

    await executor.execute(context, event_queue)

    executor.verify_payment.assert_awaited_once()
    delegate.execute.assert_awaited_once()
    executor.settle_payment.assert_awaited_once()
    verified_task, failed_task = payment_events
    assert (
        verified_task.status.message.metadata[x402Metadata.STATUS_KEY]
        == PaymentStatus.PAYMENT_VERIFIED.value
    )
    metadata = failed_task.status.message.metadata
    assert metadata[x402Metadata.STATUS_KEY] == PaymentStatus.PAYMENT_FAILED.value
    assert metadata[x402Metadata.ERROR_KEY] == error_code
    assert metadata[x402Metadata.RECEIPTS_KEY] == [
        failed_receipt.model_dump(by_alias=True)
    ]


@pytest.mark.asyncio
async def test_server_executor_reports_settlement_timeout(submitted_payment):
    executor, _, context, event_queue, payment_events = submitted_payment
    executor.settle_payment.side_effect = TimeoutError("facilitator timed out")

    await executor.execute(context, event_queue)

    executor.settle_payment.assert_awaited_once()
    _, failed_task = payment_events
    metadata = failed_task.status.message.metadata
    assert metadata[x402Metadata.STATUS_KEY] == PaymentStatus.PAYMENT_FAILED.value
    assert metadata[x402Metadata.ERROR_KEY] == x402ErrorCode.SETTLEMENT_FAILED
    (receipt,) = metadata[x402Metadata.RECEIPTS_KEY]
    assert receipt["success"] is False
    assert "facilitator timed out" in receipt["errorReason"]
