"""LZWrappedTokenBridger against a wrapped asset bridge mock with the endpoint's fee rules."""

import boa
import pytest

USDC = 10**6
DST_CHAIN_ID = 101
NATIVE_FEE = 3 * 10**18
MIN_DST_GAS = 125_000
LIQUIDITY = 1_000_000 * USDC
REMOTE_TOKEN = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
BRIDGER = "contracts/hooks/LZWrappedTokenBridger.vy"

WRAPPED_TOKEN = """
# pragma version 0.5.0b1
balanceOf: public(HashMap[address, uint256])
allowance: public(HashMap[address, HashMap[address, uint256]])
totalSupply: public(uint256)
bridge: public(address)

@external
def set_bridge(_bridge: address):
    self.bridge = _bridge

@external
def mint(_to: address, _amount: uint256):
    self.balanceOf[_to] += _amount
    self.totalSupply += _amount

@external
def burn(_from: address, _amount: uint256):
    assert msg.sender == self.bridge, "WrappedERC20: caller is not the bridge"
    self.balanceOf[_from] -= _amount
    self.totalSupply -= _amount

@external
def approve(_spender: address, _amount: uint256) -> bool:
    self.allowance[msg.sender][_spender] = _amount
    return True

@external
def transferFrom(_from: address, _to: address, _amount: uint256) -> bool:
    self.allowance[_from][msg.sender] -= _amount
    self.balanceOf[_from] -= _amount
    self.balanceOf[_to] += _amount
    return True
"""

HOOKER = """
# pragma version 0.5.0b1
interface Token:
    def approve(_spender: address, _amount: uint256) -> bool: nonpayable

interface Bridger:
    def bridge(_token: address, _to: address, _amount: uint256, _min_amount: uint256, _refund: address) -> uint256: payable

@external
@payable
def call_bridge(_bridger: address, _token: address, _to: address, _amount: uint256, _min_amount: uint256, _refund: address) -> uint256:
    assert extcall Token(_token).approve(_bridger, max_value(uint256))
    return extcall Bridger(_bridger).bridge(_token, _to, _amount, _min_amount, _refund, value=msg.value)
"""


@pytest.fixture(autouse=True)
def anchor():
    with boa.env.anchor():
        yield


@pytest.fixture(scope="module")
def deployer():
    # Own deployer on purpose: every module deploys from the default account
    # inside a reverted anchor, so the mocks of different modules land on the
    # same addresses, and boa decodes one mock's storage with the mapping
    # traces left by another (it fails on mappings of different depth).
    return boa.env.generate_address("wrapped_bridge_deployer")


@pytest.fixture(scope="module")
def keeper():
    keeper = boa.env.generate_address("keeper")
    boa.env.set_balance(keeper, 100 * 10**18)
    return keeper


@pytest.fixture(scope="module")
def receiver():
    return boa.env.generate_address("receiver")


@pytest.fixture(scope="module")
def token(deployer):
    with boa.env.prank(deployer):
        return boa.loads(WRAPPED_TOKEN)


@pytest.fixture(scope="module")
def other_token(deployer):
    with boa.env.prank(deployer):
        return boa.loads(WRAPPED_TOKEN)


@pytest.fixture(scope="module")
def wrapped_bridge(token, deployer):
    with boa.env.prank(deployer):
        wrapped_bridge = boa.load("contracts/testing/hooks/WrappedTokenBridgeMock.vy", NATIVE_FEE)
    wrapped_bridge.register_token(token.address, DST_CHAIN_ID, REMOTE_TOKEN)
    wrapped_bridge.set_liquidity(DST_CHAIN_ID, REMOTE_TOKEN, LIQUIDITY)
    wrapped_bridge.set_min_dst_gas(DST_CHAIN_ID, MIN_DST_GAS)
    token.set_bridge(wrapped_bridge.address)
    return wrapped_bridge


@pytest.fixture(scope="module")
def bridger(wrapped_bridge, token, deployer):
    with boa.env.prank(deployer):
        return boa.load(BRIDGER, wrapped_bridge.address, token.address, DST_CHAIN_ID)


@pytest.fixture(scope="module")
def hooker(deployer):
    """A Hooker-like caller: forwards value to bridge() and cannot receive ETH."""
    with boa.env.prank(deployer):
        return boa.loads(HOOKER)


@pytest.fixture
def funded_hooker(hooker, token):
    token.mint(hooker.address, 8_000 * USDC)
    return hooker


def bridge(hooker, bridger, token, keeper, receiver, amount, min_amount=0, value=NATIVE_FEE):
    with boa.env.prank(keeper):
        return hooker.call_bridge(
            bridger.address, token.address, receiver, amount, min_amount, keeper, value=value
        )


# Deployment


def test_deploy_pins_the_token_pair(bridger, wrapped_bridge, token):
    assert bridger.TOKEN_BRIDGE() == wrapped_bridge.address
    assert bridger.DST_CHAIN_ID() == DST_CHAIN_ID
    assert bridger.TOKEN() == token.address
    assert bridger.REMOTE_TOKEN() == REMOTE_TOKEN
    assert bridger.cost() == NATIVE_FEE
    assert bridger.check(boa.env.generate_address("keeper"))


def test_deploy_rejects_bad_wiring(wrapped_bridge, token):
    with boa.reverts("Bad bridge"):
        boa.load(BRIDGER, "0x" + "00" * 20, token.address, DST_CHAIN_ID)
    with boa.reverts("Unsupported token"):
        boa.load(BRIDGER, wrapped_bridge.address, token.address, 184)


# Bridging


def test_bridge_burns_and_unlocks_on_destination(
    funded_hooker, bridger, wrapped_bridge, token, keeper, receiver
):
    sent = bridge(funded_hooker, bridger, token, keeper, receiver, 2**256 - 1)
    assert sent == 8_000 * USDC
    assert token.balanceOf(funded_hooker.address) == 0
    assert token.balanceOf(bridger.address) == 0
    assert token.totalSupply() == 0
    assert wrapped_bridge.last_token() == token.address
    assert wrapped_bridge.last_chain_id() == DST_CHAIN_ID
    assert wrapped_bridge.last_amount() == 8_000 * USDC
    assert wrapped_bridge.last_to() == receiver
    assert not wrapped_bridge.last_unwrap_weth()
    assert wrapped_bridge.last_call_params() == (keeper, "0x" + "00" * 20)
    # version 1 adapter parameters carrying exactly the bridge's minimum gas
    assert wrapped_bridge.last_adapter_params() == (1).to_bytes(2, "big") + MIN_DST_GAS.to_bytes(
        32, "big"
    )


def test_excess_native_fee_goes_to_refund(
    funded_hooker, bridger, wrapped_bridge, token, keeper, receiver
):
    before = boa.env.get_balance(keeper)
    bridge(funded_hooker, bridger, token, keeper, receiver, 100 * USDC, value=5 * NATIVE_FEE)
    assert boa.env.get_balance(keeper) == before - NATIVE_FEE
    assert boa.env.get_balance(bridger.address) == 0


def test_underpaid_fee_reverts(funded_hooker, bridger, token, keeper, receiver):
    with boa.reverts():
        bridge(funded_hooker, bridger, token, keeper, receiver, 100 * USDC, value=NATIVE_FEE - 1)
    assert token.balanceOf(funded_hooker.address) == 8_000 * USDC


def test_below_min_amount_and_zero_return_zero_and_the_value(
    funded_hooker, hooker, bridger, wrapped_bridge, token, keeper, receiver
):
    before = boa.env.get_balance(keeper)
    assert bridge(funded_hooker, bridger, token, keeper, receiver, 50 * USDC, 100 * USDC) == 0
    assert bridge(funded_hooker, bridger, token, keeper, receiver, 0) == 0
    assert boa.env.get_balance(keeper) == before
    assert wrapped_bridge.bridges() == 0


def test_bridge_caps_at_destination_liquidity(
    funded_hooker, bridger, wrapped_bridge, token, keeper, receiver
):
    wrapped_bridge.set_liquidity(DST_CHAIN_ID, REMOTE_TOKEN, 3_000 * USDC)
    sent = bridge(funded_hooker, bridger, token, keeper, receiver, 2**256 - 1, 3_000 * USDC)
    assert sent == 3_000 * USDC
    assert token.balanceOf(funded_hooker.address) == 5_000 * USDC


def test_liquidity_below_min_amount_reverts(
    funded_hooker, bridger, wrapped_bridge, token, keeper, receiver
):
    # Every message costs a native fee: a destination thinner than the hook's
    # threshold must not make the keeper pay it for a dust-sized transfer.
    wrapped_bridge.set_liquidity(DST_CHAIN_ID, REMOTE_TOKEN, 3_000 * USDC - 1)
    with boa.reverts("No liquidity"):
        bridge(funded_hooker, bridger, token, keeper, receiver, 2**256 - 1, 3_000 * USDC)
    assert token.balanceOf(funded_hooker.address) == 8_000 * USDC
    assert wrapped_bridge.bridges() == 0


def test_stray_balance_is_swept_within_the_liquidity(
    funded_hooker, bridger, wrapped_bridge, token, keeper, receiver
):
    token.mint(bridger.address, 5 * USDC)  # sent here by mistake
    sent = bridge(funded_hooker, bridger, token, keeper, receiver, 10 * USDC)
    assert sent == 15 * USDC
    assert token.balanceOf(bridger.address) == 0

    token.mint(bridger.address, 5 * USDC)
    wrapped_bridge.set_liquidity(DST_CHAIN_ID, REMOTE_TOKEN, 100 * USDC)
    sent = bridge(funded_hooker, bridger, token, keeper, receiver, 100 * USDC)
    assert sent == 100 * USDC
    assert token.balanceOf(bridger.address) == 5 * USDC


# Dependency failures: each must revert so `forward` keeps the tokens on the
# FeeCollector instead of stranding them on the Hooker.


def test_no_liquidity_reverts(funded_hooker, bridger, wrapped_bridge, token, keeper, receiver):
    wrapped_bridge.set_liquidity(DST_CHAIN_ID, REMOTE_TOKEN, 0)
    with boa.reverts("No liquidity"):
        bridge(funded_hooker, bridger, token, keeper, receiver, 100 * USDC)


def test_withdrawal_fee_reverts(funded_hooker, bridger, wrapped_bridge, token, keeper, receiver):
    wrapped_bridge.set_withdrawal_fee_bps(1)
    with boa.reverts("Withdrawal fee"):
        bridge(funded_hooker, bridger, token, keeper, receiver, 100 * USDC)
    assert token.balanceOf(funded_hooker.address) == 8_000 * USDC


def test_raised_destination_gas_is_followed(
    funded_hooker, bridger, wrapped_bridge, token, keeper, receiver
):
    wrapped_bridge.set_min_dst_gas(DST_CHAIN_ID, 400_000)
    bridge(funded_hooker, bridger, token, keeper, receiver, 100 * USDC)
    assert wrapped_bridge.last_adapter_params()[2:] == (400_000).to_bytes(32, "big")


def test_default_adapter_params_mode_is_followed(
    funded_hooker, bridger, wrapped_bridge, token, keeper, receiver
):
    # With custom parameters switched off the bridge accepts only empty ones.
    wrapped_bridge.set_use_custom_adapter_params(False)
    wrapped_bridge.set_min_dst_gas(DST_CHAIN_ID, 0)
    assert bridger.cost() == NATIVE_FEE
    assert bridge(funded_hooker, bridger, token, keeper, receiver, 100 * USDC) == 100 * USDC
    assert wrapped_bridge.last_adapter_params() == b""


def test_unset_destination_gas_reverts(
    funded_hooker, bridger, wrapped_bridge, token, keeper, receiver
):
    wrapped_bridge.set_min_dst_gas(DST_CHAIN_ID, 0)
    with boa.reverts("No destination gas"):
        bridge(funded_hooker, bridger, token, keeper, receiver, 100 * USDC)
    with boa.reverts("No destination gas"):
        bridger.cost()


# Input validation


def test_bad_inputs_rejected(funded_hooker, bridger, token, other_token, keeper, receiver):
    zero = "0x" + "00" * 20
    with boa.reverts("Unsupported token"):
        bridge(funded_hooker, bridger, other_token, keeper, receiver, 100 * USDC)
    with boa.reverts("Bad receiver"):
        bridge(funded_hooker, bridger, token, keeper, zero, 100 * USDC)
    with boa.env.prank(keeper), boa.reverts("Bad refund"):
        funded_hooker.call_bridge(
            bridger.address, token.address, receiver, 100 * USDC, 0, zero, value=NATIVE_FEE
        )
