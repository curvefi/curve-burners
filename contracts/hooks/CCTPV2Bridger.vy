# pragma version 0.4.3
"""
@title CCTPV2Bridger
@license MIT
@author Curve Finance
@notice Circle CCTP v2 (TokenMessengerV2) bridge wrapper
@dev Stateless: pulls the burn token from the caller and deposits it for burn
     toward DESTINATION_DOMAIN, capped by the minter's per-message burn limit.
     Tokens sent to the contract by mistake are swept along within the same
     cap, to the receiver of whoever calls next. The transfer is a Standard
     Transfer: finalized source blocks, no fee, nobody privileged on the
     destination. Delivery needs Circle's attestation plus a permissionless
     `receiveMessage` on the destination MessageTransmitterV2.
@custom:kill Nothing to pause: holds no funds between calls and has no owner.
             Retire it by removing the hook from the Hooker.
@custom:security Trusts the TokenMessengerV2 pinned at deployment. The fee is
                 pinned to zero: if Circle starts charging Standard Transfers
                 on this route, `bridge` reverts instead of paying.
"""


interface ERC20:
    def allowance(_owner: address, _spender: address) -> uint256: view
    def balanceOf(_owner: address) -> uint256: view
    def approve(_spender: address, _amount: uint256) -> bool: nonpayable
    def transferFrom(_from: address, _to: address, _amount: uint256) -> bool: nonpayable


interface TokenMinter:
    def burnLimitsPerMessage(_token: address) -> uint256: view


interface TokenMessengerV2:
    def localMinter() -> TokenMinter: view
    def depositForBurn(
        _amount: uint256,
        _destinationDomain: uint32,
        _mintRecipient: bytes32,
        _burnToken: address,
        _destinationCaller: bytes32,
        _maxFee: uint256,
        _minFinalityThreshold: uint32,
    ): nonpayable


# Standard Transfer: attested only after hard finality of the source chain.
FINALITY_THRESHOLD_FINALIZED: constant(uint32) = 2000
# Standard Transfers are free; a non-zero minimum fee must stop the bridge.
MAX_FEE: constant(uint256) = 0
# Anyone may relay the attested message on the destination.
ANY_DESTINATION_CALLER: constant(bytes32) = empty(bytes32)

TOKEN_MESSENGER: public(immutable(TokenMessengerV2))
DESTINATION_DOMAIN: public(immutable(uint32))


@deploy
def __init__(_token_messenger: TokenMessengerV2, _destination_domain: uint32):
    """
    @param _token_messenger TokenMessengerV2 of this chain
    @param _destination_domain CCTP domain of the destination chain (0 for Ethereum)
    """
    assert _token_messenger.address != empty(address), "Bad messenger"

    TOKEN_MESSENGER = _token_messenger
    DESTINATION_DOMAIN = _destination_domain


@external
def bridge(_token: address, _to: address, _amount: uint256, _min_amount: uint256 = 0) -> uint256:
    """
    @notice Bridge a CCTP burn token
    @param _token CCTP burn token address
    @param _to The receiver on the destination chain
    @param _amount The amount of `_token` to bridge, 2^256-1 for the whole balance
    @param _min_amount Minimum amount when to bridge
    @return Bridged amount
    """
    assert _to != empty(address), "Bad receiver"

    token: ERC20 = ERC20(_token)
    amount: uint256 = _amount

    if amount == max_value(uint256):
        amount = staticcall token.balanceOf(msg.sender)

    # The threshold applies to what the caller holds, not to what fits in one
    # message: a burn limit lowered below `_min_amount` must keep bridging in
    # limit-sized parts instead of silently skipping every call.
    if amount == 0 or amount < _min_amount:
        return 0

    minter: TokenMinter = staticcall TOKEN_MESSENGER.localMinter()
    burn_limit: uint256 = staticcall minter.burnLimitsPerMessage(_token)
    assert burn_limit > 0, "Unsupported token"
    amount = min(amount, burn_limit)

    assert extcall token.transferFrom(msg.sender, self, amount, default_return_value=True)

    if staticcall token.allowance(self, TOKEN_MESSENGER.address) < amount:
        assert extcall token.approve(TOKEN_MESSENGER.address, max_value(uint256), default_return_value=True)

    # Sweep whatever sits here, but never above the per-message limit: a
    # donation must not be able to push the deposit over it.
    amount = min(staticcall token.balanceOf(self), burn_limit)
    extcall TOKEN_MESSENGER.depositForBurn(
        amount,
        DESTINATION_DOMAIN,
        convert(_to, bytes32),
        _token,
        ANY_DESTINATION_CALLER,
        MAX_FEE,
        FINALITY_THRESHOLD_FINALIZED,
    )
    return amount


@pure
@external
def cost() -> uint256:
    """
    @notice Cost in ETH to bridge
    @return Amount of ETH to include
    """
    return 0


@pure
@external
def check(_account: address) -> bool:
    """
    @notice Check if `_account` may bridge via `transmit_emissions`
    @param _account The account to check
    @return True if `_account` may bridge
    """
    return True
