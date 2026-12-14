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
"""Tests for client-side payment signing and max_value enforcement."""

from unittest.mock import MagicMock, patch

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data

from x402_a2a.core.wallet import get_transfer_with_auth_typed_data, process_payment
from x402_a2a.types import PaymentRequirements

_ASSET_ADDRESS = "0x0000000000000000000000000000000000000002"
_PAY_TO_ADDRESS = "0x000000000000000000000000000000000000dEaD"


def _requirements(amount: str) -> PaymentRequirements:
    return PaymentRequirements(
        scheme="exact",
        network="base-sepolia",
        max_amount_required=amount,
        resource="/test",
        description="Test payment",
        mime_type="application/json",
        pay_to=_PAY_TO_ADDRESS,
        max_timeout_seconds=600,
        asset=_ASSET_ADDRESS,
    )


def _mock_web3() -> MagicMock:
    contract = MagicMock()
    contract.functions.nonces.return_value.call.return_value = 7
    contract.functions.name.return_value.call.return_value = "USD Coin"
    contract.functions.version.return_value.call.return_value = "2"

    w3_instance = MagicMock()
    w3_instance.eth.chain_id = 84532
    w3_instance.eth.contract.return_value = contract

    web3_cls = MagicMock(return_value=w3_instance)
    web3_cls.to_checksum_address.side_effect = lambda addr: addr
    return web3_cls


def test_process_payment_rejects_amount_exceeding_max_value():
    account = Account.create()
    web3_cls = _mock_web3()

    with patch("x402_a2a.core.wallet.Web3", web3_cls):
        with pytest.raises(ValueError, match="exceeds client max_value cap"):
            process_payment(
                _requirements("999999999999999999"),
                account,
                max_value=100,
            )

    web3_cls.assert_not_called()


def test_process_payment_enforces_zero_max_value():
    account = Account.create()
    web3_cls = _mock_web3()

    with patch("x402_a2a.core.wallet.Web3", web3_cls):
        with pytest.raises(ValueError, match="exceeds client max_value cap"):
            process_payment(_requirements("1"), account, max_value=0)

        payload = process_payment(
            _requirements("0"),
            account,
            max_value=0,
            valid_after=0,
            valid_before=2000000000,
        )

    assert payload.payload.authorization.value == "0"


@pytest.mark.parametrize("amount,cap", [("50", 100), ("100", 100)])
def test_process_payment_allows_amount_at_or_below_max_value(amount: str, cap: int):
    account = Account.create()
    web3_cls = _mock_web3()

    with patch("x402_a2a.core.wallet.Web3", web3_cls):
        payload = process_payment(
            _requirements(amount),
            account,
            max_value=cap,
            valid_after=0,
            valid_before=2000000000,
        )

    auth = payload.payload.authorization
    assert auth.value == amount
    assert auth.to == _PAY_TO_ADDRESS

    typed_data = get_transfer_with_auth_typed_data(
        from_=auth.from_,
        to=auth.to,
        value=int(auth.value),
        valid_after=int(auth.valid_after),
        valid_before=int(auth.valid_before),
        nonce=bytes.fromhex(auth.nonce.removeprefix("0x")),
        chain_id=84532,
        contract_address=_ASSET_ADDRESS,
        token_name="USD Coin",
        token_version="2",
    )
    recovered = Account.recover_message(
        encode_typed_data(full_message=typed_data),
        signature=payload.payload.signature,
    )
    assert recovered == account.address


def test_process_payment_allows_unbounded_when_max_value_is_none():
    account = Account.create()
    web3_cls = _mock_web3()

    with patch("x402_a2a.core.wallet.Web3", web3_cls):
        payload = process_payment(
            _requirements("1000000000"),
            account,
            max_value=None,
            valid_after=0,
            valid_before=2000000000,
        )

    assert payload.payload.authorization.value == "1000000000"


@pytest.mark.parametrize(
    "amount,cap",
    [("-1", 100), ("-1", None), ("10", -1), ("not-a-number", 100)],
)
def test_process_payment_rejects_invalid_amounts_and_caps(amount: str, cap):
    account = Account.create()
    web3_cls = _mock_web3()

    with patch("x402_a2a.core.wallet.Web3", web3_cls):
        with pytest.raises(ValueError):
            process_payment(_requirements(amount), account, max_value=cap)

    web3_cls.assert_not_called()
