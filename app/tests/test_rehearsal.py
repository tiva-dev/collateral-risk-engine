"""The full rehearsal: a margin call, a sale, an outage and each stolen key, on a private chain with the stored contracts,
the real deploy script and the keeper's own loop. CI runs it (.github/workflows/contracts.yml); needs anvil and forge."""
from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.onchain import alarms, evm, keeper
from app.tests.rehearsal import RPC, Chain, as_json, available

pytestmark = pytest.mark.skipif(not available(), reason="needs Foundry and the contracts' dependencies")
DAY = 86_400


@pytest.fixture(scope="module")
def chain() -> Iterator[Chain]:
    with pytest.MonkeyPatch.context() as patch:
        c = Chain(patch)
        try:
            yield c
        finally:
            c.stop()


@pytest.fixture
def c(chain: Chain) -> Chain:
    chain.fresh()
    return chain


# ---------------------------------------------------------------------------- margin call and sale

def test_a_calm_market_does_nothing(c: Chain) -> None:
    i = c.borrow("calm", {"ETH": 2}, 2_240)
    out = c.tick(i)
    assert not out["errors"], as_json(out["errors"])
    assert not {"margin_call_tx", "sale"} & out["row"].keys()


def test_margin_call_ignored_then_sold_back_to_target(c: Chain) -> None:
    i = c.borrow("ignores", {"ETH": 2}, 2_240)                       # 70%
    lender = c.read(c.usd, "balanceOf(address)", (c.at("owner"), "address"))
    c.prices["ETH"] = 1_456                                          # -9%: 76.9%, past the call level, not the sale level
    out = c.until(i, "margin_call_tx")
    assert "sale" not in out["row"], as_json(out)
    c.note(f"ETH -9%: LTV {c.ltv(i):.1%}, margin call at once")
    c.wait(DAY - 3_600)
    assert "sale" not in c.tick(i)["row"], "sold before the borrower's day was over"
    c.wait(3_700)
    out = c.tick(i)
    assert out["row"]["sale"].get("liquidate_tx"), as_json(out)
    after = c.loan(i)
    assert after["open"] and 0.63 < c.ltv(i) <= 0.655, c.ltv(i)
    paid = c.read(c.usd, "balanceOf(address)", (c.at("owner"), "address")) - lender
    assert paid > 0 and after["debt"] < 2_240e6 and not after["call_deadline"]
    c.note(f"no answer in 24 h: sold ${paid / 1e6:,.0f}, LTV {c.ltv(i):.1%}, the rest stays the borrower's")
    assert "sale" not in c.tick(i)["row"], "sold twice"


def test_margin_call_answered_by_repaying(c: Chain) -> None:
    i = c.borrow("repays", {"ETH": 2}, 2_240)
    c.prices["ETH"] = 1_456
    c.until(i, "margin_call_tx")
    c.repay("repays", i, 300)
    assert not c.loan(i)["call_deadline"]
    c.wait(DAY + 60)
    assert "sale" not in c.tick(i)["row"]


def test_margin_call_answered_by_a_deposit(c: Chain) -> None:
    i = c.borrow("deposits", {"ETH": 2}, 2_240)
    c.prices["ETH"] = 1_456
    c.until(i, "margin_call_tx")
    c.send("owner", c.token["ETH"], "transfer(address,uint256)", c.loan(i)["owner_or_vault"], 10**17 * 3)
    assert c.tick(i)["row"].get("call_cleared_tx")                   # nobody has to ask: the keeper sees the deposit
    c.wait(DAY + 60)
    assert "sale" not in c.tick(i)["row"]


def test_a_crash_is_sold_without_waiting_a_day(c: Chain) -> None:
    i = c.borrow("crash", {"ETH": 2}, 2_240)
    c.prices["ETH"] = 1_248                                          # -22%: more than one price step on chain
    minutes, sold = 0, None
    while minutes < 60 and sold is None:
        row = c.tick(i)["row"]
        sold = (row.get("sale") or {}).get("liquidate_tx")
        if sold is None:
            c.wait(60)
            minutes += 1
    assert sold, "not sold within an hour"
    assert minutes <= 21
    c.note(f"ETH -22% at once: sold after {minutes} min, LTV {c.ltv(i):.1%}, debt ${c.loan(i)['debt'] / 1e6:,.0f}")
    assert c.ltv(i) < 0.75                                           # the last price step came after the sale: safe, not at target
    c.wait(1_201)
    for _ in range(2):
        c.tick(i)
    assert c.ltv(i) < 0.75 and c.loan(i)["open"]


def test_a_mixed_vault_and_the_end_of_the_loan(c: Chain) -> None:
    i = c.borrow("mixed", {"BTC": 0.05, "TSLA": 5}, 3_000)           # 4,500 of collateral, 66.7%
    c.wait(90 * DAY + 60)
    for _ in range(4):                                               # each pass sells from one holding
        c.tick(i)
        if not c.loan(i)["open"]:
            break
    st = c.loan(i)
    assert not st["open"], as_json(st)
    left = sum(c.read(c.token[s], "balanceOf(address)", (st["owner_or_vault"], "address")) for s in ("BTC", "TSLA"))
    assert left > 0
    c.note("90 days over and unpaid: the debt was cleared by sales, the rest stayed in the vault")


def test_nobody_buys(c: Chain) -> None:
    i = c.borrow("no-buyer", {"ETH": 2}, 2_240)
    adapter = c.d["sale"]["quote"]["adapter"]
    c.send("owner", adapter, "setMaker(address,bool)", c.at("keeper"), "false")
    c.prices["ETH"] = 1_376                                          # -14%: past the sale level
    for _ in range(3):
        out = c.tick(i)
    assert not (out["row"].get("sale") or {}).get("liquidate_tx") and c.loan(i)["debt"] >= 2_240e6
    assert any("should be sold and wasn't" in e for e in out["errors"]), as_json(out)
    c.send("owner", adapter, "setMaker(address,bool)", c.at("keeper"), "true")
    assert c.until(i, "sale")["row"]["sale"].get("liquidate_tx")
    c.note("no buyer: every pass tries again and says so; sold as soon as a buyer is back")


# ---------------------------------------------------------------------------- outages

def test_the_network_does_not_answer(c: Chain) -> None:
    i = c.borrow("offline", {"ETH": 2}, 2_240)
    c.prices["ETH"] = 1_456
    c.down = True
    out = c.tick()
    assert out["errors"] and not out["pushed"], as_json(out)
    c.down = False
    c.until(i, "margin_call_tx")
    c.note("network down: every pass says so, and the first one after it makes the margin call")


def test_prices_stop(c: Chain) -> None:
    i = c.borrow("no-feed", {"ETH": 2}, 2_240)
    c.tick(i)
    stopped = c.now()
    c.feed = False
    c.wait(6 * 3_600 + 60)
    out = c.tick(i)
    assert c.price_time("ETH") <= stopped, "an old price was pushed as if it were new"
    assert any("ETH has had no new one for 6.0 hours" in e for e in out["errors"]), "six hours without a price and nobody is told"
    told = [*alarms.due(out["errors"], c.now())]
    for _ in range(4):
        c.wait(240)
        told += alarms.due(c.tick()["errors"], c.now())
    assert sum("prices: ETH" in t for t in told) == 1, told          # once, not every minute
    c.note(f"prices stopped: the alarm says '{next(t for t in told if 'ETH' in t)}'")
    c.wait(4 * DAY)
    assert "margin_call_tx" not in c.tick(i)["row"]
    with pytest.raises(Exception, match=evm.keccak256(b"StaleOracle()")[:4].hex()):
        c.borrow("too-late", {"ETH": 2}, 1_000)                      # nobody borrows on an old price
    c.repay("no-feed", i, 50)                                       # a borrower can always pay
    c.feed, c.prices["ETH"] = True, 1_456
    c.until(i, "margin_call_tx")
    c.note("prices stopped for four days: no push, no call, no new loan, repayment works; it all resumes with the feed")


# ---------------------------------------------------------------------------- stolen keys

def test_the_price_key_is_stolen(c: Chain) -> None:
    i = c.borrow("p-victim", {"ETH": 2}, 2_240)
    c.key["thief"] = c.key["updater"]
    for _ in range(3):                                               # as fast as the oracle lets anyone
        low = c.read(c.oracle["ETH"], "bounds()")
        c.send("thief", c.oracle["ETH"], "setAt(uint256,uint256)", low, c.read_time())
        c.wait(1_201)
    assert c.ltv(i) > 0.80
    c.refused("thief", "NotAllowed()", c.market, "liquidate(uint256,address,uint256,address,bytes)", i, c.token["ETH"], 10**17,
              c.d["sale"]["quote"]["adapter"], "0x")
    out = c.tick(i)
    assert "margin_call_tx" not in out["row"] and "liquidate_tx" not in (out["row"].get("sale") or {}), as_json(out)
    assert any("held back" in e for e in out["errors"]), as_json(out["errors"])
    c.note(f"the keeper says: {next(e for e in out['errors'] if 'held back' in e)}")
    c.note("price key stolen, ETH pushed down 39% in an hour: the thief can't sell, and the keeper refuses to and says why")
    c.send("owner", c.oracle["ETH"], "pause()")                      # the owner's answer: stop the price, change the key, set it right
    c.refused("thief", "BadPrice()", c.oracle["ETH"], "set(uint256)", 1_000 * 10**24)
    for o in c.oracle.values():
        c.send("owner", o, "setUpdater(address)", c.at("new_updater"))
    c.send("owner", c.oracle["ETH"], "set(uint256)", 1_600 * 10**24)
    c.refused("thief", "NotUpdater()", c.oracle["ETH"], "set(uint256)", 10**24)
    with pytest.MonkeyPatch.context() as env:
        env.setenv("CRI_MARKETS_PRICE_KEY", hex(c.key["new_updater"]))
        c.prices["ETH"] = 1_590
        c.prices["BTC"] = 51_000
        c.wait(60)
        out = c.tick(i)
        assert not out["errors"] and {p["symbol"] for p in out["pushed"]} >= {"BTC", "ETH"}, as_json(out)
    for o in c.oracle.values():
        c.send("owner", o, "setUpdater(address)", c.at("updater"))
    c.note("new price key: the old one is refused and prices go on")


def test_the_keeper_key_is_stolen(c: Chain) -> None:
    i = c.borrow("k-victim", {"ETH": 2}, 2_240)
    c.key["thief"] = c.key["keeper"]
    adapter = c.d["sale"]["quote"]["adapter"]
    c.refused("thief", "NotLiquidatable()", c.market, "marginCall(uint256)", i)
    c.refused("thief", "NotLiquidatable()", c.market, "liquidate(uint256,address,uint256,address,bytes)", i, c.token["ETH"], 10**17, adapter, "0x")
    c.refused("thief", "NotUpdater()", c.oracle["ETH"], "set(uint256)", 10**27)
    c.send("owner", c.market, "setKeys(address,address)", c.at("signer"), c.at("new_keeper"))
    c.prices["ETH"] = 1_456
    out = c.until(i, "margin_call_refused")                          # the service still has the old key: prices go on, calls don't
    assert any("margin call refused" in e for e in out["errors"]), as_json(out)
    with pytest.MonkeyPatch.context() as env:
        env.setenv("CRI_MARKETS_KEEPER_KEY", hex(c.key["new_keeper"]))
        c.until(i, "margin_call_tx")
    c.send("owner", c.market, "setKeys(address,address)", c.at("signer"), c.at("keeper"))
    c.note("keeper key stolen: a healthy loan can't be called or sold; after setKeys the old key is refused and the new one works")


def test_the_signing_key_is_stolen(c: Chain) -> None:
    i = c.borrow("s-victim", {"ETH": 2}, 2_240)
    with pytest.raises(Exception, match=evm.keccak256(b"OverLtv()")[:4].hex()):   # the asset's own ceiling, whatever is signed
        c.borrow("s-greedy", {"ETH": 2}, 2_800, levels=(8900, 9000, 8800), cap=8800)
    c.set_levels("thief", i, (5600, 6100, 5000), signed_by="signer")            # the thief signs far tighter levels
    row = c.tick(i)["row"]
    assert "liquidate_tx" not in (row.get("sale") or {}), "sold at once on levels nobody was warned of"
    c.note(f"signing key stolen, tighter levels signed: no sale for the borrower's 24 h (call: {bool(row.get('margin_call_tx'))})")
    c.wait(20 * 3_600)
    c.send("owner", c.market, "setKeys(address,address)", c.at("new_signer"), c.at("keeper"))
    c.wait(5 * 3_600)
    row = c.tick(i)["row"]
    assert "liquidate_tx" not in (row.get("sale") or {}) and c.loan(i)["open"], as_json(row)
    assert not c.loan(i)["call_deadline"], "the thief's margin call still stands"
    with pytest.raises(Exception, match=evm.keccak256(b"BadSignature()")[:4].hex()):
        c.set_levels("thief", i, (5600, 6100, 5000), signed_by="signer")
    c.set_levels("owner", i, (7400, 7900, 6400), signed_by="new_signer")
    c.send("owner", c.market, "setKeys(address,address)", c.at("signer"), c.at("keeper"))
    c.note("new signing key within a day: the thief's levels never took effect, the old signature is refused")


def test_the_rehearsal_used_only_its_own_network(c: Chain) -> None:
    assert list(keeper.DEPLOYMENTS) == ["rehearsal"] and c.d["rpc"] == RPC
