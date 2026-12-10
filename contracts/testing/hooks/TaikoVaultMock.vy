# pragma version 0.5.0b1
# SPDX-License-Identifier: MIT
"""
@title TaikoVaultMock
@author Curve Finance
@license MIT
@notice Taiko ERC20Vault stand-in: pulls the tokens (the real vault burns
        bridged ones), enforces the Bridge's fee and gas limit rules and
        records the last transfer.
@custom:kill Testing-only contract, never deployed to production.
@custom:security Deliberately trusting test double.
"""

from ethereum.ercs import IERC20


struct BridgeTransferOp:
    destChainId: uint64
    destOwner: address
    to: address
    fee: uint64
    token: address
    gasLimit: uint32
    amount: uint256


min_gas_limit: public(uint32)
last_op: public(BridgeTransferOp)
last_value: public(uint256)
sends: public(uint256)


@deploy
def __init__(_min_gas_limit: uint32):
    self.min_gas_limit = _min_gas_limit


@external
def set_min_gas_limit(_min_gas_limit: uint32):
    self.min_gas_limit = _min_gas_limit


@external
@payable
def sendToken(_op: BridgeTransferOp):
    assert _op.to != empty(address), "VAULT_INVALID_TO"
    assert _op.token != empty(address), "VAULT_INVALID_TOKEN"
    assert _op.amount != 0, "VAULT_INVALID_AMOUNT"
    assert msg.value >= convert(_op.fee, uint256), "VAULT_INSUFFICIENT_FEE"
    if _op.gasLimit == 0:
        assert _op.fee == 0, "B_INVALID_FEE"
    else:
        assert _op.gasLimit > self.min_gas_limit, "B_INVALID_GAS_LIMIT"
    assert extcall IERC20(_op.token).transferFrom(msg.sender, self, _op.amount, default_return_value=True)

    self.last_op = _op
    self.last_value = msg.value
    self.sends += 1
