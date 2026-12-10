# pragma version 0.4.3
"""
@title LZWrappedTokenBridger
@license MIT
@author Curve Finance
@notice LayerZero V1 wrapped asset bridge (WrappedTokenBridge) wrapper
@dev Stateless: pulls the wrapped token from the caller and has the bridge burn
     it here and unlock the original token on DST_CHAIN_ID, capped by what the
     bridge holds locked there; when less than `_min_amount` is locked the call
     reverts instead of paying a message fee for dust. Tokens sent to the
     contract by mistake are
     swept along within the same cap, to the receiver of whoever calls next.
     The endpoint refunds the unused native fee to `_refund`. The caller
     (Hooker) usually cannot receive ETH, so keepers pass their own refund
     address as the last `bridge` argument; a below-threshold call returns the
     whole msg.value to it as well.
@custom:kill Nothing to pause: holds no funds between calls and has no owner.
             Retire it by removing the hook from the Hooker.
@custom:security The bridge owner controls the withdrawal fee, the minimum
                 destination gas and the LayerZero configuration. A non-zero
                 withdrawal fee reverts the bridge instead of shaving the
                 transfer; the adapter parameters mode and the destination gas
                 are read live, so changing them only changes the native fee
                 the keeper has to attach.
"""


interface ERC20:
    def balanceOf(_owner: address) -> uint256: view
    def transferFrom(_from: address, _to: address, _amount: uint256) -> bool: nonpayable


struct CallParams:
    refundAddress: address
    zroPaymentAddress: address


interface WrappedTokenBridge:
    def localToRemote(_local_token: address, _remote_chain_id: uint16) -> address: view
    def totalValueLocked(_remote_chain_id: uint16, _remote_token: address) -> uint256: view
    def withdrawalFeeBps() -> uint16: view
    def useCustomAdapterParams() -> bool: view
    def minDstGasLookup(_remote_chain_id: uint16, _packet_type: uint16) -> uint256: view
    def estimateBridgeFee(
        _remote_chain_id: uint16, _use_zro: bool, _adapter_params: Bytes[ADAPTER_PARAMS_SIZE]
    ) -> (uint256, uint256): view
    def bridge(
        _local_token: address,
        _remote_chain_id: uint16,
        _amount: uint256,
        _to: address,
        _unwrap_weth: bool,
        _call_params: CallParams,
        _adapter_params: Bytes[ADAPTER_PARAMS_SIZE],
    ): payable


# Packet type of a burn-and-unlock message in the wrapped asset bridge.
PT_UNLOCK: constant(uint16) = 1
# LayerZero V1 adapter parameters, version 1: uint16 version ++ uint256 gas.
ADAPTER_PARAMS_VERSION: constant(uint16) = 1
ADAPTER_PARAMS_SIZE: constant(uint256) = 34

TOKEN_BRIDGE: public(immutable(WrappedTokenBridge))
DST_CHAIN_ID: public(immutable(uint16))  # LayerZero V1 chain id, 101 for Ethereum
TOKEN: public(immutable(address))
REMOTE_TOKEN: public(immutable(address))


@deploy
def __init__(_bridge: WrappedTokenBridge, _token: address, _dst_chain_id: uint16):
    """
    @param _bridge WrappedTokenBridge of this chain
    @param _token Wrapped token minted by `_bridge`
    @param _dst_chain_id LayerZero V1 chain id of the chain holding the original token
    """
    assert _bridge.address != empty(address), "Bad bridge"
    TOKEN_BRIDGE = _bridge
    DST_CHAIN_ID = _dst_chain_id

    # A registered pair cannot be re-pointed by the bridge owner.
    remote_token: address = staticcall _bridge.localToRemote(_token, _dst_chain_id)
    assert remote_token != empty(address), "Unsupported token"
    TOKEN = _token
    REMOTE_TOKEN = remote_token


@internal
@view
def _adapter_params() -> Bytes[ADAPTER_PARAMS_SIZE]:
    if not staticcall TOKEN_BRIDGE.useCustomAdapterParams():
        # The bridge then accepts only empty parameters and applies the
        # endpoint's default gas.
        return b""

    # The bridge rejects anything below its own minimum, so use exactly that.
    dst_gas: uint256 = staticcall TOKEN_BRIDGE.minDstGasLookup(DST_CHAIN_ID, PT_UNLOCK)
    assert dst_gas > 0, "No destination gas"
    return concat(convert(ADAPTER_PARAMS_VERSION, bytes2), convert(dst_gas, bytes32))


@payable
@external
def bridge(
    _token: address,
    _to: address,
    _amount: uint256,
    _min_amount: uint256 = 0,
    _refund: address = msg.sender,
) -> uint256:
    """
    @notice Bridge a wrapped token back to the chain of its original
    @param _token Wrapped token address
    @param _to The receiver on the destination chain
    @param _amount The amount of `_token` to bridge, 2^256-1 for the whole balance
    @param _min_amount Minimum amount when to bridge
    @param _refund Receiver of the unused native fee (the whole msg.value when
           nothing is bridged); must accept ETH
    @return Bridged amount
    """
    assert _token == TOKEN, "Unsupported token"
    assert _to != empty(address), "Bad receiver"
    assert _refund != empty(address), "Bad refund"

    token: ERC20 = ERC20(_token)
    amount: uint256 = _amount

    if amount == max_value(uint256):
        amount = staticcall token.balanceOf(msg.sender)

    if amount == 0 or amount < _min_amount:
        if msg.value > 0:
            raw_call(_refund, b"", value=msg.value)
        return 0

    # The whole amount must arrive: no bridge fee is tolerated.
    assert staticcall TOKEN_BRIDGE.withdrawalFeeBps() == 0, "Withdrawal fee"

    # Only what is locked on the destination can be unlocked there. Every
    # message costs a native fee, so a destination too thin for the threshold
    # reverts: the caller keeps the tokens instead of paying to move dust.
    liquidity: uint256 = staticcall TOKEN_BRIDGE.totalValueLocked(DST_CHAIN_ID, REMOTE_TOKEN)
    amount = min(amount, liquidity)
    assert amount > 0 and amount >= _min_amount, "No liquidity"

    assert extcall token.transferFrom(msg.sender, self, amount, default_return_value=True)

    # Sweep whatever sits here, but never above the destination liquidity. The
    # bridge burns from this contract's balance, no approval is involved.
    amount = min(staticcall token.balanceOf(self), liquidity)
    # The endpoint charges the live fee and refunds the rest to `_refund`.
    extcall TOKEN_BRIDGE.bridge(
        _token,
        DST_CHAIN_ID,
        amount,
        _to,
        False,
        CallParams(refundAddress=_refund, zroPaymentAddress=empty(address)),
        self._adapter_params(),
        value=msg.value,
    )
    return amount


@view
@external
def cost() -> uint256:
    """
    @notice Cost in ETH to bridge
    @return Amount of ETH to include
    """
    native_fee: uint256 = 0
    zro_fee: uint256 = 0
    native_fee, zro_fee = staticcall TOKEN_BRIDGE.estimateBridgeFee(DST_CHAIN_ID, False, self._adapter_params())
    return native_fee


@pure
@external
def check(_account: address) -> bool:
    """
    @notice Check if `_account` may bridge via `transmit_emissions`
    @param _account The account to check
    @return True if `_account` may bridge
    """
    return True
