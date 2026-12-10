"""TaikoBridger against an ERC20Vault mock that enforces the Bridge's gas limit rule."""

import boa
import pytest

CRVUSD = 10**18
ETHEREUM = 1
GAS_LIMIT = 1_000_000
MIN_GAS_LIMIT = 820_000
ZERO = "0x" + "00" * 20


@pytest.fixture(autouse=True)
def anchor():
    with boa.env.anchor():
        yield


@pytest.fixture(scope="module")
def deployer():
    # A dedicated deployer keeps this module's addresses apart from the other bridger tests.
    return boa.env.generate_address("taiko-deployer")


@pytest.fixture(scope="module")
def hooker():
    return boa.env.generate_address("hooker")


@pytest.fixture(scope="module")
def receiver():
    return boa.env.generate_address("receiver")


@pytest.fixture(scope="module")
def token(deployer):
    with boa.env.prank(deployer):
        return boa.load("contracts/testing/ERC20Mock.vy", "Curve.Fi USD Stablecoin", "crvUSD", 18)


@pytest.fixture(scope="module")
def vault(deployer):
    with boa.env.prank(deployer):
        return boa.load("contracts/testing/hooks/TaikoVaultMock.vy", MIN_GAS_LIMIT)


@pytest.fixture(scope="module")
def bridger(deployer, vault, receiver):
    with boa.env.prank(deployer):
        return boa.load(
            "contracts/hooks/TaikoBridger.vy", vault.address, ETHEREUM, GAS_LIMIT, receiver
        )


@pytest.fixture
def funded(hooker, token, bridger):
    token._mint_for_testing(hooker, 1_000 * CRVUSD)
    with boa.env.prank(hooker):
        token.approve(bridger.address, 2**256 - 1)


def test_deploy(bridger, vault, receiver):
    assert bridger.VAULT() == vault.address
    assert bridger.DST_CHAIN_ID() == ETHEREUM
    assert bridger.GAS_LIMIT() == GAS_LIMIT
    assert bridger.RECEIVER() == receiver
    assert bridger.cost() == 0
    assert bridger.check(boa.env.generate_address())
    with boa.reverts("Bad vault"):
        boa.load("contracts/hooks/TaikoBridger.vy", ZERO, ETHEREUM, GAS_LIMIT, receiver)
    with boa.reverts("Bad gas limit"):
        boa.load("contracts/hooks/TaikoBridger.vy", vault.address, ETHEREUM, 0, receiver)
    with boa.reverts("Bad receiver"):
        boa.load("contracts/hooks/TaikoBridger.vy", vault.address, ETHEREUM, GAS_LIMIT, ZERO)


def test_bridge_sends_through_the_vault(funded, bridger, vault, token, hooker, receiver):
    with boa.env.prank(hooker):
        sent = bridger.bridge(token.address, receiver, 100 * CRVUSD, 0)
    assert sent == 100 * CRVUSD
    op = vault.last_op()
    assert op.destChainId == ETHEREUM
    assert op.destOwner == receiver and op.to == receiver
    assert op.fee == 0 and vault.last_value() == 0
    assert op.token == token.address
    assert op.gasLimit == GAS_LIMIT
    assert op.amount == 100 * CRVUSD
    assert token.balanceOf(vault.address) == 100 * CRVUSD
    assert token.balanceOf(hooker) == 900 * CRVUSD
    assert token.balanceOf(bridger.address) == 0


def test_whole_balance(funded, bridger, vault, token, hooker, receiver):
    with boa.env.prank(hooker):
        assert bridger.bridge(token.address, receiver, 2**256 - 1, 100 * CRVUSD) == 1_000 * CRVUSD
    assert token.balanceOf(hooker) == 0
    assert vault.last_op().amount == 1_000 * CRVUSD


def test_below_min_amount_returns_zero(funded, bridger, vault, token, hooker, receiver):
    with boa.env.prank(hooker):
        assert bridger.bridge(token.address, receiver, 99 * CRVUSD, 100 * CRVUSD) == 0
    assert vault.sends() == 0
    assert token.balanceOf(hooker) == 1_000 * CRVUSD


def test_zero_amount_returns_zero(bridger, vault, token, receiver):
    with boa.env.prank(boa.env.generate_address("empty")):
        assert bridger.bridge(token.address, receiver, 2**256 - 1, 0) == 0
    assert vault.sends() == 0


def test_stray_balance_is_swept(funded, bridger, vault, token, hooker, receiver):
    token._mint_for_testing(bridger.address, 7 * CRVUSD)
    with boa.env.prank(hooker):
        assert bridger.bridge(token.address, receiver, 100 * CRVUSD, 0) == 107 * CRVUSD
    assert vault.last_op().amount == 107 * CRVUSD
    assert token.balanceOf(bridger.address) == 0


def test_approval_is_set_once(funded, bridger, vault, token, hooker, receiver):
    with boa.env.prank(hooker):
        bridger.bridge(token.address, receiver, 100 * CRVUSD, 0)
        allowance = token.allowance(bridger.address, vault.address)
        assert allowance >= 2**255
        bridger.bridge(token.address, receiver, 100 * CRVUSD, 0)
    assert vault.sends() == 2


def test_bad_receiver_reverts(funded, bridger, token, hooker):
    with boa.env.prank(hooker):
        with boa.reverts("Bad receiver"):
            bridger.bridge(token.address, ZERO, 100 * CRVUSD, 0)


def test_recalled_refund_cannot_be_redirected(funded, bridger, vault, token, hooker, receiver):
    # The vault pays a recalled message back to the bridger; nobody may take it elsewhere.
    token._mint_for_testing(bridger.address, 500 * CRVUSD)
    thief = boa.env.generate_address("thief")
    token._mint_for_testing(thief, 1)
    with boa.env.prank(thief):
        token.approve(bridger.address, 1)
        with boa.reverts("Bad receiver"):
            bridger.bridge(token.address, thief, 1, 0)
        assert bridger.bridge(token.address, receiver, 1, 0) == 500 * CRVUSD + 1
    assert vault.last_op().to == receiver and vault.last_op().destOwner == receiver


def test_gas_limit_below_the_bridge_minimum_reverts(
    funded, bridger, vault, token, hooker, receiver
):
    # A raised Bridge minimum must stop the hook, so the tokens stay with the caller.
    vault.set_min_gas_limit(GAS_LIMIT)
    with boa.env.prank(hooker):
        with boa.reverts():
            bridger.bridge(token.address, receiver, 100 * CRVUSD, 0)
    assert token.balanceOf(hooker) == 1_000 * CRVUSD
