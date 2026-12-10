# pragma version 0.4.3
"""
@title LZOFTGasTokenBridger
@license MIT
@author Curve Finance
@notice LayerZero V2 OFT bridge wrapper for chains where the gas coin and the
        bridged token are one balance (Stable: USDT0). The messaging fee is
        taken out of the amount being bridged.
@dev Same call as LZOFTBridger, but nothing is attached to it: `bridge` is not
     payable and `cost()` is 0. It quotes the fee, pulls the caller's whole
     balance, pays the fee from it and sends the rest. Nobody has to know the
     fee beforehand and nothing is refunded to anyone.
@custom:kill Nothing to pause: holds no funds between calls and has no owner.
             Retire it by removing the hook from the Hooker.
@custom:security The OFT owner controls fees, peers, and enforced options:
                 `minAmountLD` is pinned to the sent amount so a fee-charging
                 upgrade reverts the bridge instead of shaving the transfer.
                 The messaging fee is set by the OFT's LayerZero executor and
                 DVNs, follows the gas price of the destination chain and is
                 paid from the caller's funds. Whoever calls picks the block,
                 so MAX_FEE_BPS bounds the share of a transfer one call may
                 pay: a smaller balance or a dearer block waits. One fee is
                 paid per call that bridges; hooks must pin `_to`. Assumes a
                 token without transfer fees or rebasing whose balances are
                 the balances of the gas coin.
"""


interface ERC20:
    def decimals() -> uint8: view
    def allowance(_owner: address, _spender: address) -> uint256: view
    def balanceOf(_owner: address) -> uint256: view
    def approve(_spender: address, _amount: uint256) -> bool: nonpayable
    def transferFrom(_from: address, _to: address, _amount: uint256) -> bool: nonpayable


struct SendParam:
    dstEid: uint32
    to: bytes32
    amountLD: uint256
    minAmountLD: uint256
    extraOptions: Bytes[1024]
    composeMsg: Bytes[1024]
    oftCmd: Bytes[1024]


struct MessagingFee:
    nativeFee: uint256
    lzTokenFee: uint256


interface OFT:
    def token() -> address: view
    def decimalConversionRate() -> uint256: view
    def approvalRequired() -> bool: view
    def peers(_eid: uint32) -> bytes32: view
    def quoteSend(_sendParam: SendParam, _payInLzToken: bool) -> MessagingFee: view
    def send(_sendParam: SendParam, _fee: MessagingFee, _refundAddress: address): payable


# OAppOptionsType3 message type of a plain OFT send.
SEND_MSG_TYPE: constant(uint16) = 1
MAX_OPTIONS: constant(uint256) = 256
NATIVE_DECIMALS: constant(uint256) = 18

OFT_CONTRACT: public(immutable(OFT))
DST_EID: public(immutable(uint32))
TOKEN: public(immutable(address))
# Executor options appended to every send; empty relies on the OFT's enforced
# options for DST_EID (checked at deployment).
EXTRA_OPTIONS: public(immutable(Bytes[MAX_OPTIONS]))

# Wei of the gas coin per raw unit of TOKEN.
NATIVE_SCALE: public(immutable(uint256))
# Largest share of the caller's balance one bridge may pay to LayerZero.
MAX_FEE_BPS: public(immutable(uint256))
BPS: constant(uint256) = 10_000

DECIMAL_CONVERSION_RATE: immutable(uint256)
APPROVAL_REQUIRED: immutable(bool)


@deploy
def __init__(
    _oft: OFT,
    _dst_eid: uint32,
    _extra_options: Bytes[MAX_OPTIONS],
    _max_fee_bps: uint256,
):
    """
    @param _oft OFT or OFTAdapter of the gas token on this chain
    @param _dst_eid LayerZero endpoint id of the destination chain; must be a peer of `_oft`
    @param _extra_options Executor options for every send (type-3 options bytes, b"" for none);
           empty requires the OFT to have enforced options for `_dst_eid`
    @param _max_fee_bps Largest share of the bridged balance the messaging fee may take, in 1/10000
    """
    assert _oft.address != empty(address), "Bad OFT"
    OFT_CONTRACT = _oft
    DST_EID = _dst_eid
    assert staticcall _oft.peers(_dst_eid) != empty(bytes32), "No peer"

    token: address = staticcall _oft.token()
    assert token != empty(address), "Bad token"
    TOKEN = token

    assert _max_fee_bps > 0 and _max_fee_bps <= BPS, "Bad max fee"
    MAX_FEE_BPS = _max_fee_bps

    decimal_conversion_rate: uint256 = staticcall _oft.decimalConversionRate()
    assert decimal_conversion_rate > 0, "Bad rate"
    DECIMAL_CONVERSION_RATE = decimal_conversion_rate
    APPROVAL_REQUIRED = staticcall _oft.approvalRequired()

    decimals: uint256 = convert(staticcall ERC20(token).decimals(), uint256)
    assert decimals <= NATIVE_DECIMALS, "Bad decimals"
    native_scale: uint256 = 10 ** (NATIVE_DECIMALS - decimals)
    NATIVE_SCALE = native_scale
    # The token must be the gas coin itself. The account that pays for this
    # deployment holds some, so its two balances are compared.
    paid_from: uint256 = staticcall ERC20(token).balanceOf(tx.origin)
    assert paid_from > 0 and paid_from == tx.origin.balance // native_scale, "Not the gas coin"

    EXTRA_OPTIONS = _extra_options
    if len(_extra_options) == 0:
        # Without own options the executor gas comes from the OFT's enforced
        # options; an OFT without them would deliver an unexecutable message.
        success: bool = False
        response: Bytes[MAX_OPTIONS + 64] = b""
        success, response = raw_call(
            _oft.address,
            abi_encode(_dst_eid, SEND_MSG_TYPE, method_id=method_id("enforcedOptions(uint32,uint16)")),
            max_outsize=MAX_OPTIONS + 64,
            is_static_call=True,
            revert_on_failure=False,
        )
        assert success, "No enforcedOptions"
        assert len(abi_decode(response, Bytes[MAX_OPTIONS])) > 0, "No options"


@internal
@view
def _remove_dust(_amount: uint256) -> uint256:
    return _amount // DECIMAL_CONVERSION_RATE * DECIMAL_CONVERSION_RATE


@internal
@view
def _send_param(_to: bytes32, _amount: uint256) -> SendParam:
    # The whole dust-free amount must arrive: no OFT fee is tolerated.
    return SendParam(
        dstEid=DST_EID,
        to=_to,
        amountLD=_amount,
        minAmountLD=_amount,
        extraOptions=EXTRA_OPTIONS,
        composeMsg=b"",
        oftCmd=b"",
    )


@internal
@view
def _quote(_to: bytes32, _amount: uint256) -> uint256:
    fee: MessagingFee = staticcall OFT_CONTRACT.quoteSend(self._send_param(_to, _amount), False)
    return fee.nativeFee


@view
@external
def cost(_amount: uint256 = 0) -> uint256:
    """
    @notice Amount of the gas coin to attach to `bridge`: none, the fee comes out of the bridged amount
    @param _amount Ignored. Kept so that keepers query it as for LZOFTBridger
    @return 0
    """
    return 0


@view
@external
def messaging_fee() -> uint256:
    """
    @notice LayerZero fee a bridge would take out of the bridged amount now
    @return Fee in wei of the gas coin
    """
    return self._quote(convert(self, bytes32), DECIMAL_CONVERSION_RATE)


@external
def bridge(
    _token: address,
    _to: address,
    _amount: uint256,
    _min_amount: uint256 = 0,
    _refund: address = msg.sender,
) -> uint256:
    """
    @notice Bridge the caller's whole balance of the gas token, less the LayerZero fee
    @dev Not payable. Leaves everything in place and returns 0 when the caller
         holds less than `_min_amount`, when the fee is a larger share of the
         balance than MAX_FEE_BPS, or when nothing would be left after the fee.
    @param _token OFT underlying token address
    @param _to The receiver on the destination chain
    @param _amount Must be 2^256-1: the fee is paid from the caller's balance,
           so it is paid once for all of it
    @param _min_amount Minimum balance of the caller (fee included) when to bridge
    @param _refund Ignored: nothing is refunded. Kept so that hooks and
           keepers encode the call as for LZOFTBridger
    @return Amount sent to the receiver
    """
    assert _token == TOKEN, "Unsupported token"
    assert _to != empty(address), "Bad receiver"
    # A partial amount would let a caller pay one fee per unit of the balance.
    assert _amount == max_value(uint256), "Whole balance only"

    token: ERC20 = ERC20(_token)
    held: uint256 = staticcall token.balanceOf(msg.sender)
    # Below the minimum the OFT is not called, so a failing quote cannot block
    # a caller that has nothing to bridge.
    if held < max(_min_amount, DECIMAL_CONVERSION_RATE):
        return 0

    to: bytes32 = convert(_to, bytes32)
    # The fee of an OFT send does not depend on the amount.
    fee: uint256 = self._quote(to, self._remove_dust(held))
    if fee * BPS > held * NATIVE_SCALE * MAX_FEE_BPS:
        return 0

    # Whole token units that cover the fee; wei left over from earlier
    # roundings is spent first.
    fee_units: uint256 = (fee - min(fee, self.balance) + NATIVE_SCALE - 1) // NATIVE_SCALE
    if held < fee_units + DECIMAL_CONVERSION_RATE:
        return 0
    amount: uint256 = self._remove_dust(held - fee_units)

    assert extcall token.transferFrom(msg.sender, self, amount + fee_units, default_return_value=True)

    if APPROVAL_REQUIRED and staticcall token.allowance(self, OFT_CONTRACT.address) < amount:
        assert extcall token.approve(OFT_CONTRACT.address, max_value(uint256), default_return_value=True)

    # The fee is the endpoint's own quote from this same call, so there is no
    # excess; this contract cannot be sent the gas coin, so a refund reverts.
    extcall OFT_CONTRACT.send(
        self._send_param(to, amount),
        MessagingFee(nativeFee=fee, lzTokenFee=0),
        self,
        value=fee,
    )
    return amount


@pure
@external
def check(_account: address) -> bool:
    """
    @notice Check if `_account` may bridge via `transmit_emissions`
    @param _account The account to check
    @return True if `_account` may bridge
    """
    return True
