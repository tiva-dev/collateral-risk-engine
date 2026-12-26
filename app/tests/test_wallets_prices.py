"""The figures behind what a coin can pay for (app/wallets/prices.py), without a network."""
from __future__ import annotations

import math
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from app.onchain import evm, quotes, rpc
from app.wallets import chain as C
from app.wallets import prices as P
from app.wallets import spendable as S

HUB, USDC, WETH, MEME, MID = ("0x" + c * 40 for c in "12345")
NOW = 1_800_000_000.0


def history(minutes: int, step: float, price: float = 100.0) -> list[tuple[float, float]]:
    return [(NOW - 60 * (minutes - i), price * (1 + step * (i % 2))) for i in range(minutes)]


def test_volatility_is_the_wilder_of_the_day_and_the_hour() -> None:
    calm = P.daily_vol(history(1_440, 0.0), NOW, True)
    assert calm == P.FLOOR_VOL
    v = P.daily_vol(history(1_440, 0.001), NOW, True)
    assert v == pytest.approx(0.001 * math.sqrt(1_440), rel=0.02)
    crash = [*history(1_440, 0.0)[:-3], (NOW - 120, 80.0), (NOW - 60, 80.0)]
    assert P.daily_vol(crash, NOW, True) > 1.0                                    # a fall of a fifth just now: nothing for a while


def test_a_coin_nobody_watched_yet_counts_as_nervous() -> None:
    assert P.daily_vol([], NOW, True) == P.START_VOL and P.daily_vol(history(60, 0.0), NOW, False) == P.NEW_VOL
    assert P.daily_vol([(NOW - 0.9 * 86_400, 100.0), (NOW, 100.0)], NOW, False) == P.NEW_VOL     # a day with two prices is no day


def test_depth_is_the_steepest_of_the_sizes_and_never_beyond_what_was_asked() -> None:
    def pool(x: float) -> float:                                                 # $1m a side, a dollar each
        return 1e6 * x / (1e6 + x)
    depth, rate = P.depth_and_rate([(s, pool(s)) for s in P.SIZES])
    assert rate == pytest.approx(1, rel=1e-3) and 18_000 < depth < 22_000
    assert P.depth_and_rate([(s, s) for s in P.SIZES])[0] == 2 * P.SIZES[-1]             # endless as far as we saw: twice the largest
    cliff = [(100.0, 100.0), (1_000.0, 1_000.0), (10_000.0, 5_000.0), (50_000.0, 5_000.0)]
    assert P.depth_and_rate(cliff)[0] == pytest.approx(400)
    assert P.depth_and_rate([(100.0, 100.0), (1_000.0, None), (10_000.0, 9_000.0), (50_000.0, None)])[0] == 200
    assert P.depth_and_rate([(100.0, None)]) == (0.0, 0.0) == P.depth_and_rate([])


def test_many_questions_in_one_call_and_their_answers() -> None:
    calls = [b"\x01\x02", b"\x03" * 40]
    raw = P.many_calldata(MID, calls)
    assert raw[:4].hex() == "82ad56cb"                                           # Multicall3's aggregate3
    items = [evm.encode((1, "uint256"), (64, "uint256")) + C._dyn(b"\x07" * 32), evm.encode((0, "uint256"), (64, "uint256")) + C._dyn(b"why")]
    back = evm.encode((32, "uint256"), (2, "uint256"), (64, "uint256"), (64 + len(items[0]), "uint256")) + b"".join(items)
    assert P.many_results(back) == [b"\x07" * 32, None]


# ---------------------------------------------------------------------------- the worker, on made-up pools

class Pools:
    def __init__(self) -> None:
        self.price = {WETH: 4_000.0, MEME: 0.002}
        self.asked = 0
        self.record: dict[str, Any] = {"chain_id": 1, "hub": HUB, "usdc": USDC, "usdc_decimals": 6, "wrapped_native": WETH, "sell": {"adapter": MID, "router": MID, "quoter": MID},
                                       "tokens": [{"symbol": "USDC", "token": USDC, "decimals": 6}, {"symbol": "ETH", "token": C.NATIVE, "decimals": 18, "price": "ETH"},
                                                  {"symbol": "WETH", "token": WETH, "decimals": 18, "price": "ETH"}, {"symbol": "MEME", "token": MEME, "decimals": 18}]}

    def networks(self) -> dict[str, dict[str, Any]]:
        return {"net": self.record}

    def pool_quotes(self, n: str, asks: list[tuple[bytes, int]]) -> list[int | None]:
        self.asked += 1
        out: list[int | None] = []
        for path, units in asks:
            token, fee = "0x" + path[:20].hex(), int.from_bytes(path[20:23], "big")
            known = {WETH: (500, 43), MEME: (3_000, 66)}[token]                   # ether straight for dollars, the memecoin by way of ether
            good = (fee, len(path)) == known and (len(path) == 43 or int.from_bytes(path[43:46], "big") == 500)
            out.append(int(self.price[token] * units / 1e18 * 0.999 * 1e6) if good and self.price[token] else None)
        return out

    def sign_price(self, n: str, token: str, per_unit: int, at: int) -> bytes:
        return b"\x01" * 65


@pytest.fixture
def looked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[P.Prices, Pools, Any, dict[str, float]]:
    from app.platform.db import Database
    from app.platform.schema import migrate
    said = {"ETH": 4_000.0}
    monkeypatch.setattr(quotes, "live_coin", lambda s, now: quotes.Quote(said[s], now) if said.get(s) else None)
    monkeypatch.setattr(quotes, "second_source", lambda *a, **k: None)
    db = Database(f"sqlite:///{tmp_path / 'cri.sqlite3'}")
    migrate(db)
    pools = Pools()
    return P.Prices(pools), pools, db, said


def rows(db: Any) -> dict[str, dict[str, Any]]:
    with db.transaction("*"):
        return {t: r for (_, t), r in P.latest().items()}


def test_prices_routes_and_what_goes_wrong(looked: tuple[P.Prices, Pools, Any, dict[str, float]], monkeypatch: pytest.MonkeyPatch) -> None:
    p, pools, db, said = looked
    assert p.look(db) == 2                                                       # the coin and its wrapped form are one
    got = rows(db)
    assert set(got) == {WETH, MEME}
    assert got[WETH]["price"] == 4_000 and len(got[WETH]["sig"]) == 130 and got[WETH]["fee"] == pytest.approx(0.001, abs=1e-6)
    assert got[MEME]["price"] == pytest.approx(0.002 * 0.999) and got[MEME]["fee"] == 0
    assert got[WETH]["path"] == WETH[2:] + "0001f4" + USDC[2:] and got[MEME]["path"] == MEME[2:] + "000bb8" + WETH[2:] + "0001f4" + USDC[2:]
    assert int(got[WETH]["per_unit"]) == pytest.approx(4_000e6 / 1e18 * 1e36, rel=1e-9)

    before = pools.asked
    assert p.look(db) == 0 and pools.asked == before                             # nobody holds any: not again for five minutes
    p._used.add("net")
    clock = [time.time()]
    monkeypatch.setattr(P.time, "time", lambda: clock[0])

    def later(seconds: float = 20) -> dict[str, dict[str, Any]]:
        clock[0] += seconds
        p.look(db)
        return {t: r for t, r in rows(db).items() if r["at"] == int(clock[0])}
    assert set(later()) == {WETH, MEME}
    said["ETH"] = 5_000.0                                                        # the exchange and the pools disagree
    assert set(later()) == {MEME}
    said.clear()                                                                 # no exchange answers
    assert set(later()) == {MEME}
    said["ETH"] = 4_000.0
    pools.price[MEME] = 0.0                                                      # its pool is empty
    assert set(later()) == {WETH}
    pools.price[MEME] = 0.0009                                                   # back, at less than half
    got = later()
    assert got[MEME]["daily_vol"] > 1 and got[MEME]["sig"] == ""                 # and neither used nor signed until it is calm


def test_a_sale_goes_through_the_adapter_and_comes_back_to_it() -> None:
    d = {"sell": {"adapter": HUB, "router": MID}}
    path = bytes.fromhex(WETH[2:] + "0001f4" + USDC[2:])
    new, old = P.sale_data(d, path, 5, NOW), P.sale_data({"sell": {**d["sell"], "legacy": True}}, path, 5, NOW)
    call = new[96:]
    assert call[:4] == rpc.selector("exactInput((bytes,address,uint256,uint256))") and call[4 + 64:4 + 96] == evm.encode((HUB, "address"))
    assert old[96:100] == rpc.selector("exactInput((bytes,address,uint256,uint256,uint256))") and evm.encode((int(NOW) + 600, "uint256")) in old
    assert path in new and path in old


def test_a_price_is_never_signed_after_a_push(looked: tuple[P.Prices, Pools, Any, dict[str, float]], monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's key alone must not be worth anything: whoever has it can move a pool, and write to the database."""
    p, pools, db, _ = looked
    clock = [time.time()]
    monkeypatch.setattr(P.time, "time", lambda: clock[0])
    p._used.add("net")
    for _ in range(4):
        clock[0] += 20
        p.look(db)
    fair = int(rows(db)[MEME]["per_unit"])
    for price in (0.00186, 0.0015, 0.0011, 0.00002):                             # down by seven in a hundred, a quarter, and much more
        pools.price[MEME] = price
        clock[0] += 20
        with db.transaction("*") as c:                                           # and the history is gone, or says what the thief likes
            c.execute("DELETE FROM wallet_price_history", ())
            c.execute("UPDATE wallet_prices SET price=1e-14 WHERE token=%s", (MEME,))
        p.look(db)
        r = rows(db)[MEME]
        assert r["sig"] == "" or int(r["per_unit"]) == fair, (price, r)


def _watched(p: P.Prices, db: Any, monkeypatch: pytest.MonkeyPatch, token: str, price: float) -> list[float]:
    """A calm day behind us, and a clock to turn."""
    clock = [time.time()]
    monkeypatch.setattr(P.time, "time", lambda: clock[0])
    p._used.add("net")
    with db.transaction("*") as c:
        for i in range(1_440):
            c.execute("INSERT INTO wallet_price_history (network, token, at, price) VALUES (%s,%s,%s,%s)", ("net", token, int(clock[0]) - 60 * (1_440 - i), price))
    return clock


def test_a_price_walked_down_step_by_step_is_not_signed_far(looked: tuple[P.Prices, Pools, Any, dict[str, float]], monkeypatch: pytest.MonkeyPatch) -> None:
    p, pools, db, _ = looked
    clock = _watched(p, db, monkeypatch, MEME, 0.002 * 0.999)
    signed = []
    for _ in range(400):                                                         # a quarter of a per cent at each look, for over two hours
        clock[0] += 20
        p.look(db)
        r = rows(db)[MEME]
        signed += [r["price"]] if r["sig"] else []
        pools.price[MEME] *= 0.9975
    assert pools.price[MEME] < 0.0008 and 0.0014 < min(signed) < 0.0016          # no lower than a quarter under the day's high


def test_a_coin_only_its_pool_prices_waits_a_day_and_a_calm_one_is_calm(looked: tuple[P.Prices, Pools, Any, dict[str, float]], monkeypatch: pytest.MonkeyPatch) -> None:
    p, _, db, _ = looked
    p.look(db)
    assert rows(db)[MEME]["sig"] == "" and rows(db)[WETH]["sig"]                  # an exchange speaks for ether
    clock = _watched(p, db, monkeypatch, MEME, 0.002 * 0.999)
    for _ in range(5):
        clock[0] += 20
        p.look(db)
    assert rows(db)[MEME]["sig"] and rows(db)[MEME]["daily_vol"] == P.FLOOR_VOL


def test_both_exchanges_hanging_take_nothing_from_coins_that_need_none(looked: tuple[P.Prices, Pools, Any, dict[str, float]], monkeypatch: pytest.MonkeyPatch) -> None:
    p, pools, db, _ = looked
    monkeypatch.setattr(P, "FIRST_TIME", 0.05)
    monkeypatch.setattr(P, "EXCHANGE_TIME", 0.3)
    monkeypatch.setattr(quotes, "live_coin", lambda s, now: time.sleep(1.5))
    monkeypatch.setattr(quotes, "second_source", lambda *a, **k: time.sleep(1.5))
    pools.record["tokens"] += [{"symbol": f"C{i}", "token": "0x" + f"{i + 16:040x}", "decimals": 18, "price": f"C{i}"} for i in range(20)]
    began = time.monotonic()
    assert p.look(db) == 1 and set(rows(db)) == {MEME} and time.monotonic() - began < 1.4


def test_the_second_exchange_is_asked_one_by_one(looked: tuple[P.Prices, Pools, Any, dict[str, float]], monkeypatch: pytest.MonkeyPatch) -> None:
    p, _, _, said = looked
    said.clear()
    asked: list[float] = []
    monkeypatch.setattr(P, "ONE_BY_ONE", 0.1)
    monkeypatch.setattr(quotes, "second_source", lambda *a, **k: asked.append(time.monotonic()) or 1.0)
    with ThreadPoolExecutor(8) as pool:
        assert all(q and q.price == 1 for q in pool.map(p._outside, [f"C{i}" for i in range(5)]))
    assert min(b - a for a, b in pairwise(asked)) > 0.08
    assert p._outside("C0") and len(asked) == 5                                  # and not again for a while


def test_a_small_pool_that_pays_a_hair_more_is_not_everybodys_route(looked: tuple[P.Prices, Pools, Any, dict[str, float]], monkeypatch: pytest.MonkeyPatch) -> None:
    p, pools, db, _ = looked

    def quotes_(n: str, asks: list[tuple[bytes, int]]) -> list[int | None]:
        out: list[int | None] = []
        for path, units in asks:
            fee, dollars = int.from_bytes(path[20:23], "big"), units / 1e18 * 4_000
            deep = {100: 3e5, 500: 1e7}.get(fee) if len(path) == 43 and "0x" + path[:20].hex() == WETH else None
            out.append(int(dollars * (1 - fee / 1e6) * deep / (deep + dollars) * 1e6) if deep else None)
        return out
    monkeypatch.setattr(pools, "pool_quotes", quotes_)
    p.look(db)
    r = rows(db)[WETH]
    assert r["path"][40:46] == "0001f4" and r["depth"] > 50_000


def test_an_exchange_that_hangs_costs_no_other_coin_its_price(looked: tuple[P.Prices, Pools, Any, dict[str, float]], monkeypatch: pytest.MonkeyPatch) -> None:
    p, _, db, _ = looked
    monkeypatch.setattr(P, "FIRST_TIME", 0.05)
    monkeypatch.setattr(quotes, "live_coin", lambda s, now: time.sleep(1))
    assert p.look(db) == 1 and set(rows(db)) == {MEME}
    monkeypatch.setattr(quotes, "second_source", lambda *a, **k: 4_001.0)             # the other exchange
    p._last.clear()
    p.look(db)
    r = rows(db)[WETH]
    assert r["price"] == 4_001 and time.time() - r["at"] < 5


def test_prices_are_not_signed_next_to_the_operators_key(looked: tuple[P.Prices, Pools, Any, dict[str, float]], monkeypatch: pytest.MonkeyPatch) -> None:
    p, pools, db, _ = looked
    monkeypatch.setenv("CRI_WALLETS_OPERATOR_KEY", "0x1")
    assert p.run(db) == 0 and not pools.asked
    pools.record["test_network"] = True                                          # where the money is not real
    assert p.run(db) == 2


def test_what_is_said_to_be_spendable_can_be_spent() -> None:
    """Two balances sold into one market: whatever the order, the plan covers what ``together`` promised."""
    for vol in (0.02, 0.0303, 0.1):
        for units in ((20, 20), (3, 40), (2, 3), (200, 1)):
            two = [S.Asset("n", s, t, u, 4_000, 1, 40_603, vol, 0.00055, pool=WETH) for s, t, u in zip(("ETH", "WETH"), (C.NATIVE, WETH), units, strict=True)]
            most = min(sum(S.together(two)), sum(S.together(two[::-1])))
            for part in (0.3, 0.7, 0.98, 0.9999):
                p = S.plan(most * part, two)
                assert p.approved, (vol, units, part, p.reason)
                assert sum(u.worth for u in p.uses) <= 40_603 * S.MAX_DEPTH_SHARE * 1.001
