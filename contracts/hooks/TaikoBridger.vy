# pragma version 0.4.3
"""
@title TaikoBridger
@license MIT
@author Curve Finance
@notice Taiko native ERC20Vault wrapper for withdrawals to the chain of the
        token's origin
@dev Stateless: pulls a bridged token from the caller and has the vault burn
     it and send a bridge message that releases the original token on
     DST_CHAIN_ID. Whatever sits on the contract is swept along. The vault
     records this contract as the source owner of every message, so a
     recalled message pays its tokens back here and not to the caller: the
     receiver is therefore pinned at deployment and the next call, by anyone,
     can only send such a refund to it again. No processing fee is paid: the
     message carries GAS_LIMIT, so anyone may process it on the destination
     Bridge with a signal proof once Taiko checkpoints the source block.
@custom:kill Nothing to pause: holds no funds between calls and has no owner.
             Retire it by removing the hook from the Hooker.
@custom:security Trusts the ERC20Vault pinned at deployment. The vault accepts
                 any token: one native to this chain is locked here and comes
                 out on the destination as a bridged copy, so the hook must
                 name a token that was bridged from DST_CHAIN_ID. RECEIVER
                 is also the message owner: only it may make the last retry
                 of a message whose delivery failed or mark it failed. Once
                 failed, anyone may recall it on this chain, and the tokens
                 come back to this contract. A GAS_LIMIT below the Bridge
                 minimum makes `bridge` revert.
"""


interface ERC20:
    def allowance(_owner: address, _spender: address) -> uint256: view
    def balanceOf(_owner: address) -> uint256: view
    def approve(_spender: address, _amount: uint256) -> bool: nonpayable
    def transferFrom(_from: address, _to: address, _amount: uint256) -> bool: nonpayable


struct BridgeTransferOp:
    destChainId: uint64
    destOwner: address
    to: address
    fee: uint64
    token: address
    gasLimit: uint32
    amount: uint256


interface ERC20Vault:
    def sendToken(_op: BridgeTransferOp): payable


# Nobody is paid to process the message; the keeper does it on the destination.
PROCESSING_FEE: constant(uint64) = 0

VAULT: public(immutable(ERC20Vault))
DST_CHAIN_ID: public(immutable(uint64))
# Gas the destination Bridge passes to the vault; non-zero makes processing permissionless.
GAS_LIMIT: public(immutable(uint32))
# The only receiver and message owner on the destination chain.
RECEIVER: public(immutable(address))


@deploy
def __init__(_vault: ERC20Vault, _dst_chain_id: uint64, _gas_limit: uint32, _receiver: address):
    """
    @param _vault ERC20Vault of this chain
    @param _dst_chain_id Chain id of the destination (1 for Ethereum)
    @param _gas_limit Gas limit of the bridge message, above the Bridge minimum
    @param _receiver The receiver on the destination chain
    """
    assert _vault.address != empty(address), "Bad vault"
    assert _gas_limit > 0, "Bad gas limit"
    assert _receiver != empty(address), "Bad receiver"

    VAULT = _vault
    DST_CHAIN_ID = _dst_chain_id
    GAS_LIMIT = _gas_limit
    RECEIVER = _receiver


@external
def bridge(_token: address, _to: address, _amount: uint256, _min_amount: uint256 = 0) -> uint256:
    """
    @notice Bridge a token through the Taiko ERC20Vault
    @param _token Bridged token address
    @param _to The receiver on the destination chain, RECEIVER only
    @param _amount The amount of `_token` to bridge, 2^256-1 for the whole balance
    @param _min_amount Minimum amount when to bridge
    @return Bridged amount
    """
    assert _to == RECEIVER, "Bad receiver"

    token: ERC20 = ERC20(_token)
    amount: uint256 = _amount

    if amount == max_value(uint256):
        amount = staticcall token.balanceOf(msg.sender)

    if amount == 0 or amount < _min_amount:
        return 0

    assert extcall token.transferFrom(msg.sender, self, amount, default_return_value=True)

    if staticcall token.allowance(self, VAULT.address) < amount:
        assert extcall token.approve(VAULT.address, max_value(uint256), default_return_value=True)

    # Sweep whatever sits here, a recalled message's refund included.
    amount = staticcall token.balanceOf(self)
    extcall VAULT.sendToken(
        BridgeTransferOp(
            destChainId=DST_CHAIN_ID,
            destOwner=_to,
            to=_to,
            fee=PROCESSING_FEE,
            token=_token,
            gasLimit=GAS_LIMIT,
            amount=amount,
        )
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
