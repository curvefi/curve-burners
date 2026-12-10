"""LZOFTGasTokenBridger: nothing is attached, the messaging fee comes out of the bridged amount.

Runs with the real FeeCollector and Hooker and a token implemented as a precompile whose balances
ARE the native balances (6 decimals over 18), as USDT0 on Stable.
"""

import boa
import pytest
from boa.vm.py_evm import deregister_raw_precompile, register_raw_precompile
from eth.exceptions import Revert
from eth_abi import decode, encode
from eth_utils import keccak, to_canonical_address, to_checksum_address

MAX = 2**256 - 1
DST_EID = 30101
OPTIONS = bytes.fromhex("0003010011010000000000000000000000000000030d40")
PEER = bytes(12) + bytes.fromhex("6c96de32cea08842dcc4058c14d3aaad7fa41dee")
FORWARD = 8
WEEK = 7 * 24 * 3600
START_TIME = 1600300800
EMPTY_COMPENSATION = (0, (0, 0, 0), 0, 0, False)
BRIDGER = "contracts/hooks/LZOFTGasTokenBridger.vy"


@pytest.fixture(autouse=True)
def anchor():
    with boa.env.anchor():
        yield


@pytest.fixture(scope="module")
def keeper():
    keeper = boa.env.generate_address("keeper")
    boa.env.set_balance(keeper, 10 * 10**18)
    return keeper


@pytest.fixture(scope="module")
def treasury():
    return boa.env.generate_address("treasury")


def bridge_call(token, to, min_amount, refund=None, open_tail=False) -> bytes:
    """bridge(token, to, MAX, min[, refund]) calldata.

    `open_tail` is the hook calldata of the rollout: the five-argument selector without the last
    word, which the keeper appends as the hook input.
    """
    words = encode(["address", "address", "uint256", "uint256"], [token, to, MAX, min_amount])
    if open_tail:
        assert refund is None
        return keccak(text="bridge(address,address,uint256,uint256,address)")[:4] + words
    if refund is None:
        return keccak(text="bridge(address,address,uint256,uint256)")[:4] + words
    words += encode(["address"], [refund])
    return keccak(text="bridge(address,address,uint256,uint256,address)")[:4] + words


# ---------------------------------------------------------------------------------------------
# A chain where the gas coin is the bridged token (Stable): real FeeCollector and Hooker
# ---------------------------------------------------------------------------------------------

UNIT = 10**6
SCALE = 10**12  # wei per token unit
GAS_TOKEN = to_checksum_address("0x779Ded0c9e1022225f8E0630b35a9b54bE713736")
LZ_FEE = 1_549_378_056_124_629_178  # ~1.55 USDT0, as quoted on Stable
LZ_FEE_UNITS = LZ_FEE // SCALE + 1
MINIMUM = 100 * UNIT
FEE_BPS = 200  # the fee may take 2 % of a transfer


def _selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def _gas_token(computation):
    """ERC-20 face of the native balance: balanceOf(a) == a.balance // SCALE."""
    message, state = computation.msg, computation.state
    me = message.code_address
    selector, args = bytes(message.data[:4]), bytes(message.data[4:])
    if message.value:
        raise Revert(b"")  # the real token refuses the gas coin

    def slot(owner: bytes, spender: bytes) -> int:
        return int.from_bytes(keccak(owner + spender), "big")

    def move(source: bytes, to: bytes, amount: int) -> None:
        if state.get_balance(source) < amount * SCALE:
            raise Revert(b"")
        state.delta_balance(source, -amount * SCALE)
        state.delta_balance(to, amount * SCALE)

    out = encode(["bool"], [True])
    if selector == _selector("balanceOf(address)"):
        (owner,) = decode(["address"], args)
        out = encode(["uint256"], [state.get_balance(to_canonical_address(owner)) // SCALE])
    elif selector == _selector("decimals()"):
        out = encode(["uint8"], [6])
    elif selector == _selector("allowance(address,address)"):
        owner, spender = map(to_canonical_address, decode(["address", "address"], args))
        out = encode(["uint256"], [state.get_storage(me, slot(owner, spender))])
    elif selector == _selector("approve(address,uint256)"):
        spender, amount = decode(["address", "uint256"], args)
        state.set_storage(me, slot(message.sender, to_canonical_address(spender)), amount)
    elif selector == _selector("transfer(address,uint256)"):
        to, amount = decode(["address", "uint256"], args)
        move(message.sender, to_canonical_address(to), amount)
    elif selector == _selector("transferFrom(address,address,uint256)"):
        source, to, amount = decode(["address", "address", "uint256"], args)
        source, to = to_canonical_address(source), to_canonical_address(to)
        allowed = state.get_storage(me, slot(source, message.sender))
        if allowed < amount:
            raise Revert(b"")
        if allowed != MAX:
            state.set_storage(me, slot(source, message.sender), allowed - amount)
        move(source, to, amount)
    else:
        raise Revert(b"")
    computation.output = out
    return computation


@pytest.fixture(scope="module")
def gas_token():
    register_raw_precompile(GAS_TOKEN, _gas_token, force=True)
    boa.env.set_code(GAS_TOKEN, b"\xfe")  # callers check that the token has code
    yield boa.load_partial("contracts/testing/ERC20Mock.vy").at(GAS_TOKEN)
    deregister_raw_precompile(GAS_TOKEN)


@pytest.fixture(scope="module")
def gas_oft(gas_token):
    # Rate 1 and no approval, as the USDT0 OFT; the mock pulls with transferFrom all the same.
    oft = boa.load("contracts/testing/hooks/OFTMock.vy", GAS_TOKEN, True, 1, LZ_FEE)
    oft.set_peer(DST_EID, PEER)
    oft.set_enforced_options(DST_EID, 1, OPTIONS)
    return oft


@pytest.fixture(scope="module")
def owner():
    return boa.env.generate_address("owner")


@pytest.fixture(scope="module")
def stack(gas_token, owner):
    """FeeCollector + Hooker; the hook is installed per test by `install`."""
    burner = boa.loads(
        """
# pragma version 0.4.3
@external
@view
def supportsInterface(_id: bytes4) -> bool:
    return True

@external
def push_target() -> uint256:
    return 0
"""
    )
    with boa.env.prank(owner):
        collector = boa.load("contracts/FeeCollector.vy", GAS_TOKEN, GAS_TOKEN, owner, owner)
        hooker = boa.load("contracts/hooks/Hooker.vy", collector.address, [], [], [])
        collector.set_burner(burner.address)
        collector.set_hooker(hooker.address)
        collector.set_max_fee(FORWARD, 10**15)
        collector.set_killed([("0x" + "00" * 20, 0)])
    return collector, hooker


@pytest.fixture(scope="module")
def install(stack, owner):
    def install(bridger, foreplay: bytes):
        _, hooker = stack
        approve = (
            GAS_TOKEN,
            _selector("approve(address,uint256)") + encode(["address", "uint256"], [bridger, MAX]),
            EMPTY_COMPENSATION,
            False,
        )
        with boa.env.prank(owner):
            hooker.one_time_hooks([approve], [(0, 0, b"")])
            hooker.set_hooks([(bridger, foreplay, EMPTY_COMPENSATION, True)])

    return install


@pytest.fixture(scope="module")
def new_bridger(gas_oft):
    boa.env.set_balance(boa.env.eoa, 7 * UNIT * SCALE + 1)  # the deployer pays gas in the token
    return boa.load(BRIDGER, gas_oft.address, DST_EID, b"", FEE_BPS)


@pytest.fixture(scope="module")
def old_bridger(gas_oft):
    return boa.load("contracts/hooks/LZOFTBridger.vy", gas_oft.address, DST_EID, 1000 * UNIT, b"")


def in_forward_epoch():
    now = boa.env.evm.patch.timestamp
    week_start = now - (now - START_TIME) % WEEK
    boa.env.time_travel(seconds=week_start + 2 * WEEK - 12 * 3600 - now)  # last day of a week


def fund(address: str, units: int) -> None:
    boa.env.set_balance(address, boa.env.get_balance(address) + units * SCALE)


def refund_word(address: str) -> bytes:
    return encode(["address"], [address])


def test_the_token_is_the_gas_coin(gas_token, keeper):
    someone = boa.env.generate_address("someone")
    fund(someone, 7 * UNIT)
    assert gas_token.balanceOf(someone) == 7 * UNIT
    with boa.env.prank(someone):
        gas_token.transfer(keeper, 2 * UNIT)
    assert boa.env.get_balance(someone) == 5 * UNIT * SCALE


def test_deployment(new_bridger, gas_oft):
    assert new_bridger.OFT_CONTRACT() == gas_oft.address
    assert new_bridger.DST_EID() == DST_EID
    assert new_bridger.TOKEN() == GAS_TOKEN
    assert new_bridger.NATIVE_SCALE() == SCALE
    assert new_bridger.MAX_FEE_BPS() == FEE_BPS
    assert new_bridger.cost() == 0 and new_bridger.cost(123) == 0
    assert new_bridger.messaging_fee() == LZ_FEE
    assert new_bridger.check(boa.env.generate_address("anyone"))
    with boa.reverts("No peer"):
        boa.load(BRIDGER, gas_oft.address, 30255, b"", FEE_BPS)
    for bps in (0, 10_001):
        with boa.reverts("Bad max fee"):
            boa.load(BRIDGER, gas_oft.address, DST_EID, b"", bps)


def test_deployment_refuses_a_token_that_is_not_the_gas_coin():
    boa.env.set_balance(boa.env.eoa, 7 * UNIT * SCALE)
    token = boa.load("contracts/testing/ERC20Mock.vy", "Tether", "USDT", 6)
    oft = boa.load("contracts/testing/hooks/OFTMock.vy", token.address, True, 1, LZ_FEE)
    oft.set_peer(DST_EID, PEER)
    oft.set_enforced_options(DST_EID, 1, OPTIONS)
    with boa.reverts("Not the gas coin"):
        boa.load(BRIDGER, oft.address, DST_EID, b"", FEE_BPS)
    token._mint_for_testing(boa.env.eoa, 5 * UNIT)  # holds the token, but another amount
    with boa.reverts("Not the gas coin"):
        boa.load(BRIDGER, oft.address, DST_EID, b"", FEE_BPS)


def test_old_bridger_lets_the_keeper_take_the_forwarded_fees(
    stack, install, old_bridger, gas_oft, gas_token, keeper, treasury
):
    """The finding: with LZOFTBridger the keeper names the value and the refund address."""
    collector, hooker = stack
    install(old_bridger.address, bridge_call(GAS_TOKEN, treasury, MINIMUM, open_tail=True))
    in_forward_epoch()
    fund(collector.address, 5_000 * UNIT)
    thief = boa.env.generate_address("thief")
    with boa.env.prank(keeper):
        collector.forward([(0, 4_950 * UNIT * SCALE, refund_word(thief))], keeper)
    assert gas_token.balanceOf(thief) == 4_950 * UNIT
    assert gas_oft.sends() == 0


def test_forward_needs_no_value_and_pays_the_fee_from_the_fees(
    stack, install, new_bridger, gas_oft, gas_token, keeper, treasury
):
    collector, hooker = stack
    install(new_bridger.address, bridge_call(GAS_TOKEN, treasury, MINIMUM, open_tail=True))
    in_forward_epoch()
    fund(collector.address, 5_000 * UNIT)
    keeper_before = boa.env.get_balance(keeper)
    with boa.env.prank(keeper):
        # What a keeper of any other network does: value = cost(), which is 0 here.
        collector.forward([(0, new_bridger.cost(), refund_word(keeper))], keeper)
    keeper_fee = (boa.env.get_balance(keeper) - keeper_before) // SCALE
    assert 0 < keeper_fee <= 5 * UNIT  # the forward fee only, at most 0.1 %
    bridged = gas_oft.last_send().amountLD
    assert bridged == 5_000 * UNIT - keeper_fee - LZ_FEE_UNITS  # the fee, once
    assert gas_oft.last_fee().nativeFee == LZ_FEE
    assert gas_token.balanceOf(gas_oft.address) == bridged + LZ_FEE // SCALE
    assert bytes(gas_oft.last_send().to) == bytes(12) + to_canonical_address(treasury)
    assert gas_oft.last_send().minAmountLD == bridged
    for address in (collector.address, hooker.address):
        assert boa.env.get_balance(address) == 0
    assert boa.env.get_balance(new_bridger.address) == LZ_FEE_UNITS * SCALE - LZ_FEE  # < 1 unit


def test_fee_moves_between_simulation_and_inclusion(
    stack, install, new_bridger, gas_oft, gas_token, keeper, treasury
):
    """The caller passes no number that could go stale: the fee is read in the same call."""
    collector, _ = stack
    install(new_bridger.address, bridge_call(GAS_TOKEN, treasury, MINIMUM, open_tail=True))
    in_forward_epoch()
    fund(collector.address, 5_000 * UNIT)
    hook_input = [(0, new_bridger.cost(), refund_word(keeper))]  # built at the old fee
    moved = LZ_FEE * 3  # 4.65 USDT0, as on a day of dear gas on Ethereum
    gas_oft.set_native_fee(moved)
    with boa.env.prank(keeper):
        collector.forward(hook_input, keeper)
    assert gas_oft.last_fee().nativeFee == moved
    assert gas_oft.sends() == 1


@pytest.mark.parametrize(
    "value",
    [
        1,
        LZ_FEE,
        500 * UNIT * SCALE,
        4_950 * UNIT * SCALE,  # the attack above
        4_999 * UNIT * SCALE,
    ],
)
def test_any_attached_value_reverts(
    stack, install, new_bridger, gas_oft, gas_token, keeper, treasury, value
):
    collector, hooker = stack
    install(new_bridger.address, bridge_call(GAS_TOKEN, treasury, MINIMUM, open_tail=True))
    in_forward_epoch()
    fund(collector.address, 5_000 * UNIT)
    thief = boa.env.generate_address("thief")
    with boa.env.prank(keeper), boa.reverts():
        collector.forward([(0, value, refund_word(thief))], keeper)
    assert gas_token.balanceOf(thief) == 0
    assert gas_token.balanceOf(collector.address) == 5_000 * UNIT
    assert gas_oft.sends() == 0


def test_bridge_is_not_payable(stack, new_bridger, gas_token, treasury):
    _, hooker = stack
    fund(hooker.address, 5_000 * UNIT)
    with boa.env.prank(hooker.address):
        gas_token.approve(new_bridger.address, MAX)
        with boa.reverts():
            new_bridger.bridge(GAS_TOKEN, treasury, MAX, MINIMUM, value=1)


def test_same_hook_twice_pays_one_fee(
    stack, install, new_bridger, gas_oft, gas_token, keeper, treasury
):
    collector, _ = stack
    install(new_bridger.address, bridge_call(GAS_TOKEN, treasury, MINIMUM, open_tail=True))
    in_forward_epoch()
    fund(collector.address, 5_000 * UNIT)
    with boa.env.prank(keeper):
        collector.forward([(0, 0, refund_word(keeper)), (0, 0, refund_word(keeper))], keeper)
    assert gas_oft.sends() == 1


def test_below_the_minimum_nothing_can_be_spent(
    stack, install, new_bridger, gas_oft, gas_token, keeper, treasury
):
    collector, hooker = stack
    install(new_bridger.address, bridge_call(GAS_TOKEN, treasury, MINIMUM, open_tail=True))
    in_forward_epoch()
    fund(collector.address, 60 * UNIT)
    with boa.env.prank(keeper):
        collector.forward([(0, 0, refund_word(keeper))], keeper)  # the tokens wait on the Hooker
    resting = gas_token.balanceOf(hooker.address)
    assert 59 * UNIT < resting <= 60 * UNIT and gas_oft.sends() == 0

    # Anyone may call Hooker.act at any time: it must not be able to burn fees or take anything.
    stranger = boa.env.generate_address("stranger")
    for value in (LZ_FEE, 1, 59 * UNIT * SCALE):
        with boa.env.prank(stranger), boa.reverts():
            hooker.act([(0, value, refund_word(stranger))], stranger)
    with boa.env.prank(stranger):
        hooker.act([(0, 0, refund_word(stranger))], stranger)  # a no-op
    assert gas_token.balanceOf(hooker.address) == resting
    assert gas_token.balanceOf(stranger) == 0

    # Once enough has gathered anyone can send it on: to the treasury, for one fee.
    fund(hooker.address, 45 * UNIT)
    with boa.env.prank(stranger):
        hooker.act([(0, 0, refund_word(stranger))], stranger)
    assert gas_token.balanceOf(hooker.address) == 0
    assert gas_token.balanceOf(stranger) == 0
    assert bytes(gas_oft.last_send().to) == bytes(12) + to_canonical_address(treasury)
    assert gas_oft.last_send().amountLD == resting + 45 * UNIT - LZ_FEE_UNITS


@pytest.mark.parametrize("held", [MINIMUM - 1, MINIMUM, MINIMUM + UNIT])
def test_at_the_threshold(stack, new_bridger, gas_oft, gas_token, keeper, treasury, held):
    _, hooker = stack
    fund(hooker.address, held)
    with boa.env.prank(hooker.address):
        gas_token.approve(new_bridger.address, MAX)
        sent = new_bridger.bridge(GAS_TOKEN, treasury, MAX, MINIMUM, keeper)
    assert sent == (held - LZ_FEE_UNITS if held >= MINIMUM else 0)
    assert gas_token.balanceOf(hooker.address) == (0 if held >= MINIMUM else held)


SMALLEST = -(-LZ_FEE * 10_000 // (FEE_BPS * SCALE))  # balance at which the fee is 2 %


@pytest.mark.parametrize("held", [0, 1, UNIT, LZ_FEE_UNITS + 1, SMALLEST - 1, SMALLEST, 90 * UNIT])
def test_fee_share_is_the_floor_without_a_minimum(
    stack, new_bridger, gas_token, keeper, treasury, held
):
    """No minimum at all: a balance the fee would eat too much of waits, the call never reverts."""
    _, hooker = stack
    fund(hooker.address, held)
    with boa.env.prank(hooker.address):
        gas_token.approve(new_bridger.address, MAX)
        sent = new_bridger.bridge(GAS_TOKEN, treasury, MAX, 0, keeper)
    assert sent == (held - LZ_FEE_UNITS if held >= SMALLEST else 0)
    if sent == 0:
        assert gas_token.balanceOf(hooker.address) == held


def test_whole_balance_may_go_to_the_fee_only_at_full_share(gas_oft, stack, gas_token, treasury):
    """At 100 % the remaining guard holds: something must be left to send."""
    _, hooker = stack
    boa.env.set_balance(boa.env.eoa, 7 * UNIT * SCALE)
    greedy = boa.load(BRIDGER, gas_oft.address, DST_EID, b"", 10_000)
    with boa.env.prank(hooker.address):
        gas_token.approve(greedy.address, MAX)
        fund(hooker.address, LZ_FEE_UNITS)
        assert greedy.bridge(GAS_TOKEN, treasury, MAX, 0) == 0
        fund(hooker.address, 1)
        assert greedy.bridge(GAS_TOKEN, treasury, MAX, 0) == 1


def test_rounding_wei_is_spent_by_the_next_bridge(stack, new_bridger, gas_oft, gas_token, treasury):
    _, hooker = stack
    left = LZ_FEE_UNITS * SCALE - LZ_FEE
    with boa.env.prank(hooker.address):
        gas_token.approve(new_bridger.address, MAX)
        fund(hooker.address, 500 * UNIT)
        assert new_bridger.bridge(GAS_TOKEN, treasury, MAX, MINIMUM) == 500 * UNIT - LZ_FEE_UNITS
        assert boa.env.get_balance(new_bridger.address) == left
        # A fee whose last digits are covered by what was left: one unit less is taken.
        gas_oft.set_native_fee(LZ_FEE_UNITS * SCALE - SCALE + left)
        fund(hooker.address, 500 * UNIT)
        assert new_bridger.bridge(GAS_TOKEN, treasury, MAX, MINIMUM) == 500 * UNIT - LZ_FEE_UNITS + 1
    assert boa.env.get_balance(new_bridger.address) == 0
    assert boa.env.get_balance(hooker.address) == 0


def test_coins_sent_to_the_bridger_only_lower_what_is_taken(
    stack, new_bridger, gas_oft, gas_token, treasury
):
    _, hooker = stack
    fund(new_bridger.address, 10 * UNIT)  # more than a fee
    fund(hooker.address, 500 * UNIT)
    with boa.env.prank(hooker.address):
        gas_token.approve(new_bridger.address, MAX)
        assert new_bridger.bridge(GAS_TOKEN, treasury, MAX, MINIMUM) == 500 * UNIT
    assert boa.env.get_balance(new_bridger.address) == 10 * UNIT * SCALE - LZ_FEE


def test_fee_above_the_share_is_never_paid(
    stack, install, new_bridger, gas_oft, gas_token, keeper, treasury
):
    collector, hooker = stack
    install(new_bridger.address, bridge_call(GAS_TOKEN, treasury, MINIMUM, open_tail=True))
    in_forward_epoch()
    fund(collector.address, 5_000 * UNIT)
    gas_oft.set_native_fee(101 * UNIT * SCALE)  # over 2 % of 5,000
    with boa.env.prank(keeper):
        collector.forward([(0, 0, refund_word(keeper))], keeper)  # the forward is not blocked
    assert gas_oft.sends() == 0
    resting = gas_token.balanceOf(hooker.address)
    assert resting > 4_990 * UNIT
    limit = resting * SCALE * FEE_BPS // 10_000
    gas_oft.set_native_fee(limit + 1)
    with boa.env.prank(keeper):
        hooker.act([(0, 0, refund_word(keeper))], keeper)
    assert gas_oft.sends() == 0
    gas_oft.set_native_fee(limit)
    with boa.env.prank(keeper):
        hooker.act([(0, 0, refund_word(keeper))], keeper)
    assert gas_oft.sends() == 1 and gas_oft.last_fee().nativeFee == limit


def test_whole_balance_only(stack, new_bridger, gas_oft, gas_token, treasury):
    """Otherwise a caller could spend one fee per unit out of the holding."""
    _, hooker = stack
    fund(hooker.address, 5_000 * UNIT)
    with boa.env.prank(hooker.address):
        gas_token.approve(new_bridger.address, MAX)
        for amount in (0, 1, UNIT, 5_000 * UNIT - LZ_FEE_UNITS, MAX - 1):
            with boa.reverts("Whole balance only"):
                new_bridger.bridge(GAS_TOKEN, treasury, amount, 0)
    assert gas_oft.sends() == 0


def test_never_bridge_minimum(stack, new_bridger, gas_oft, treasury):
    """2^256-1 as the minimum means never, as in LZOFTBridger: no overflow."""
    _, hooker = stack
    fund(hooker.address, 5_000 * UNIT)
    with boa.env.prank(hooker.address):
        assert new_bridger.bridge(GAS_TOKEN, treasury, MAX, MAX) == 0
    assert gas_oft.sends() == 0


def test_wrong_token_or_receiver(stack, new_bridger, gas_token, treasury):
    _, hooker = stack
    fund(hooker.address, 5_000 * UNIT)
    with boa.env.prank(hooker.address):
        with boa.reverts("Unsupported token"):
            new_bridger.bridge(boa.env.generate_address("other"), treasury, MAX, 0)
        with boa.reverts("Bad receiver"):
            new_bridger.bridge(GAS_TOKEN, "0x" + "00" * 20, MAX, 0)


def test_caller_pays_only_from_its_own_balance(stack, new_bridger, gas_oft, gas_token, treasury):
    """A direct call bridges the caller's own coins; the Hooker's are out of reach."""
    _, hooker = stack
    fund(hooker.address, 5_000 * UNIT)
    with boa.env.prank(hooker.address):
        gas_token.approve(new_bridger.address, MAX)
    stranger = boa.env.generate_address("stranger")
    fund(stranger, 200 * UNIT)
    with boa.env.prank(stranger):
        gas_token.approve(new_bridger.address, MAX)
        assert new_bridger.bridge(GAS_TOKEN, stranger, MAX, 0) == 200 * UNIT - LZ_FEE_UNITS
    assert gas_token.balanceOf(hooker.address) == 5_000 * UNIT


def test_broken_quote_does_not_block_below_the_minimum(
    stack, install, new_bridger, gas_oft, gas_token, keeper, treasury
):
    collector, hooker = stack
    install(new_bridger.address, bridge_call(GAS_TOKEN, treasury, MINIMUM, open_tail=True))
    in_forward_epoch()
    fund(collector.address, 60 * UNIT)
    gas_oft.set_peer(DST_EID, bytes(32))  # quoteSend reverts from here on
    with boa.env.prank(keeper):
        collector.forward([(0, 0, refund_word(keeper))], keeper)
    assert gas_token.balanceOf(hooker.address) > 59 * UNIT
