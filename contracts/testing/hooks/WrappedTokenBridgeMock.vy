# pragma version 0.5.0b1
# SPDX-License-Identifier: MIT
"""
@title WrappedTokenBridgeMock
@author Curve Finance
@license MIT
@notice LayerZero V1 wrapped asset bridge stand-in with the endpoint's fee
        behaviour folded in: token pairs, destination liquidity, a settable
        withdrawal fee, adapter parameters mode and minimum destination gas,
        a fixed native quote, and
        the refund of the excess value to the caller's refund address.
@dev `bridge` burns from the caller without an allowance, as the real bridge
     does through the wrapped token's bridge-only `burn`. Records the last
     call for assertions.
@custom:kill Testing-only contract, never deployed to production.
@custom:security Deliberately trusting test double.
"""


interface WrappedERC20:
    def burn(_from: address, _amount: uint256): nonpayable


struct CallParams:
    refundAddress: address
    zroPaymentAddress: address


PT_UNLOCK: constant(uint16) = 1

localToRemote: public(HashMap[address, HashMap[uint16, address]])
totalValueLocked: public(HashMap[uint16, HashMap[address, uint256]])
minDstGasLookup: public(HashMap[uint16, HashMap[uint16, uint256]])
withdrawalFeeBps: public(uint16)
useCustomAdapterParams: public(bool)
native_fee: public(uint256)

last_token: public(address)
last_chain_id: public(uint16)
last_amount: public(uint256)
last_to: public(address)
last_unwrap_weth: public(bool)
last_call_params: public(CallParams)
last_adapter_params: public(Bytes[66])
bridges: public(uint256)


@deploy
def __init__(_native_fee: uint256):
    self.native_fee = _native_fee
    self.useCustomAdapterParams = True


# Configuration


@external
def register_token(_local_token: address, _remote_chain_id: uint16, _remote_token: address):
    self.localToRemote[_local_token][_remote_chain_id] = _remote_token


@external
def set_liquidity(_remote_chain_id: uint16, _remote_token: address, _amount: uint256):
    self.totalValueLocked[_remote_chain_id][_remote_token] = _amount


@external
def set_min_dst_gas(_remote_chain_id: uint16, _gas: uint256):
    self.minDstGasLookup[_remote_chain_id][PT_UNLOCK] = _gas


@external
def set_withdrawal_fee_bps(_bps: uint16):
    self.withdrawalFeeBps = _bps


@external
def set_use_custom_adapter_params(_use: bool):
    self.useCustomAdapterParams = _use


@external
def set_native_fee(_fee: uint256):
    self.native_fee = _fee


# Bridge surface


@internal
@view
def _check_adapter_params(_remote_chain_id: uint16, _adapter_params: Bytes[66]):
    if not self.useCustomAdapterParams:
        assert len(_adapter_params) == 0, "TokenBridgeBase: adapterParams must be empty"
        return

    min_gas: uint256 = self.minDstGasLookup[_remote_chain_id][PT_UNLOCK]
    assert min_gas > 0, "LzApp: minGasLimit not set"
    assert len(_adapter_params) >= 34, "LzApp: invalid adapterParams"
    assert convert(slice(_adapter_params, 2, 32), uint256) >= min_gas, "LzApp: gas limit is too low"


@external
@view
def estimateBridgeFee(
    _remote_chain_id: uint16, _use_zro: bool, _adapter_params: Bytes[66]
) -> (uint256, uint256):
    return self.native_fee, 0


@external
@payable
def bridge(
    _local_token: address,
    _remote_chain_id: uint16,
    _amount: uint256,
    _to: address,
    _unwrap_weth: bool,
    _call_params: CallParams,
    _adapter_params: Bytes[66],
):
    assert _amount > 0, "WrappedTokenBridge: invalid amount"
    self._check_adapter_params(_remote_chain_id, _adapter_params)
    remote_token: address = self.localToRemote[_local_token][_remote_chain_id]
    assert remote_token != empty(address), "WrappedTokenBridge: token is not supported"
    assert self.totalValueLocked[_remote_chain_id][remote_token] >= _amount, "WrappedTokenBridge: insufficient liquidity on the destination"
    self.totalValueLocked[_remote_chain_id][remote_token] -= _amount
    extcall WrappedERC20(_local_token).burn(msg.sender, _amount)

    assert msg.value >= self.native_fee, "LayerZero: not enough native for fees"
    if msg.value > self.native_fee:
        # The endpoint refunds the excess and reverts when the receiver rejects ETH.
        raw_call(_call_params.refundAddress, b"", value=msg.value - self.native_fee)

    self.last_token = _local_token
    self.last_chain_id = _remote_chain_id
    self.last_amount = _amount
    self.last_to = _to
    self.last_unwrap_weth = _unwrap_weth
    self.last_call_params = _call_params
    self.last_adapter_params = _adapter_params
    self.bridges += 1
