"""app.onchain.evm against published vectors: Keccak-256, Ethereum addresses and the EIP-712
specification's own example (Mail from Cow to Bob, signed with keccak256("cow"))."""
import pytest

from app.onchain import evm, rpc
from app.onchain.quotes import Quote


@pytest.fixture(autouse=True)
def no_quotes_from_before(monkeypatch):
    from app.onchain import quotes
    monkeypatch.setattr(quotes, "_known", {})


def test_keccak256_vectors():
    assert evm.keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert evm.keccak256(b"abc").hex() == "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"
    assert evm.keccak256(b"a" * 136).hex() != evm.keccak256(b"a" * 135).hex()     # padding across a block
    # one byte left to pad, so both markers share it (the agents' audit, 25 Dec 2026); values from Foundry's cast
    assert evm.keccak256(b"a" * 135).hex() == "34367dc248bbd832f4e3e69dfaac2f92638bd0bbd18f2912ba4ef454919cf446"
    assert evm.keccak256(bytes(271)).hex() == "3bb611e98ca876adc01436a582979ecfd012389033aca7dbf76dcb424fe02a0c"


def test_address_of_key_one():
    assert evm.address_of(1) == "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf"


def test_eip712_specification_example():
    key = int.from_bytes(evm.keccak256(b"cow"), "big")
    assert evm.address_of(key) == "0xCD2a3d9F938E13CD947Ec05AbC7FE734Df8DD826"
    dom = evm.domain_separator("Ether Mail", "1", 1, "0xCcCCccccCCCCcCCCCCCcCcCccCcCCCcCcccccccC")
    assert dom.hex() == "f2cee375fa42b42143804025fc449deafd50cc031ca257e0b194a650a912090f"
    person = evm.keccak256(b"Person(string name,address wallet)")
    mail_t = evm.keccak256(b"Mail(Person from,Person to,string contents)Person(string name,address wallet)")
    frm = evm.keccak256(person + evm.encode(("Cow", "string"), ("0xCD2a3d9F938E13CD947Ec05AbC7FE734Df8DD826", "address")))
    to = evm.keccak256(person + evm.encode(("Bob", "string"), ("0xbBbBBBBbbBBBbbbBbbBbbbbBBbBbbbbBbBbbBBbB", "address")))
    mail = evm.keccak256(mail_t + frm + to + evm.encode(("Hello, Bob!", "string")))
    digest = evm.typed_digest(dom, mail)
    assert digest.hex() == "be609aee343fb3c4b28e1df9e632fca64fcfaede20f02e86244efddf30957bd2"
    sig = evm.sign_digest(key, digest)
    assert sig.v == 28
    assert sig.r == 0x4355C47D63924E8A72E509B65029052EB6C299D53A04E167C5775FD466751C9D
    assert sig.s == 0x07299936D304C153F6443DFA05F40FF007D72911B6F72307F996231605B91562


def test_lombard_levels_must_be_ordered():
    import pytest
    with pytest.raises(ValueError):
        evm.levels_hash(6500, 6000, 5500)


def test_markets_terms_are_signed_by_the_configured_signer_and_ordered(monkeypatch):
    from app.onchain import terms
    key = 0xA11CE
    monkeypatch.setenv("CRI_MARKETS_RISK_SIGNER_KEY", hex(key))
    req = terms.build_request("robinhood-testnet", {
        "borrower": "0x85f2b87F17F8a9c911200E6364a1dd3dF229861F", "offer_id": 0,
        "assets": ["0xc9f9c86933092bbbfff3ccb4b105a4a94bf3bd4e"], "amounts": [str(2 * 10**18)],
        "amount": str(200 * 10**6)})
    assert req["holdings"] == [{"symbol": "TSLA", "market": "US", "quantity": 2.0}]
    lv = {"status": "LEVELS", "collateral_value": 700.0, "target_ltv": 0.55, "call_ltv": 0.66,
          "liquidation_ltv": 0.60, "approved_ltv": 0.55}
    out = terms.compute({**req, "as_of": "2026-12-10"}, lambda _r: lv)
    assert out["outcome"] == "SIGNED"
    assert out["signer"] == evm.address_of(key)
    L = out["terms"]["levels"]
    assert L["targetBps"] < L["callBps"] < L["liquidationBps"] < 10_000
    assert out["notes"]                                   # liquidation raised above the call level
    assert out["terms"]["maxLtvBps"] == 5500


def test_markets_terms_refuse_too_much_and_uninvited_wallets():
    import pytest

    from app.onchain import terms
    with pytest.raises(terms.TermsError):
        terms.build_request("robinhood-testnet", {"borrower": "0x" + "1" * 40, "assets": [
            "0xC9f9c86933092BbbfFF3CCb4b105A4A94bf3Bd4E"], "amounts": ["1"], "amount": "1"})
    req = terms.build_request("robinhood-testnet", {
        "borrower": "0x85f2b87F17F8a9c911200E6364a1dd3dF229861F", "assets": [
            "0xC9f9c86933092BbbfFF3CCb4b105A4A94bf3Bd4E"], "amounts": [str(10**18)], "amount": str(10**9 * 10**6)})
    out = terms.compute(req, lambda _r: {"status": "LEVELS", "collateral_value": 350.0, "target_ltv": 0.5,
                                         "call_ltv": 0.6, "liquidation_ltv": 0.7, "approved_ltv": 0.5})
    assert out["outcome"] == "DECLINED"


class _Chain:
    """A market contract as the RPC reader sees it: loan 0, $1,000 debt, 10 TSLA."""
    TSLA = "0xC9f9c86933092BbbfFF3CCb4b105A4A94bf3Bd4E"

    def loan_state(self, rpc, market, loan_id):
        return {"open": loan_id == 0, "debt": 1_000 * 10**6, "owner_or_vault": "0x" + "b0" * 20, "levels": (0, 0, 0)}

    def collateral(self, rpc, market, loan_id):
        return [self.TSLA], [10 * 10**18]


def test_a_withdrawal_is_judged_on_what_remains_and_signed_with_lombards_limit(monkeypatch):
    from app.onchain import terms
    monkeypatch.setenv("CRI_MARKETS_RISK_SIGNER_KEY", hex(0xA11CE))
    req = terms.build_withdrawal("robinhood-testnet", {"loan_id": 0, "asset": _Chain.TSLA,
                                                       "amount": str(2 * 10**18)}, reader=_Chain())
    assert req["holdings"] == [{"symbol": "TSLA", "market": "US", "quantity": 8.0}]
    ok = terms.compute_withdrawal(req, lambda _r: {"status": "LEVELS", "collateral_value": 2_800.0, "target_ltv": 0.5,
                                                   "call_ltv": 0.6, "liquidation_ltv": 0.7, "approved_ltv": 0.5})
    assert ok["outcome"] == "SIGNED" and ok["withdrawal"]["maxLtvBps"] == 5000
    no = terms.compute_withdrawal(req, lambda _r: {"status": "LEVELS", "collateral_value": 1_500.0, "target_ltv": 0.5,
                                                   "call_ltv": 0.6, "liquidation_ltv": 0.7, "approved_ltv": 0.5})
    assert no["outcome"] == "DECLINED" and "withdraw less" in no["reason"]


def test_a_withdrawal_of_more_than_the_loan_holds_or_everything_is_refused():
    import pytest

    from app.onchain import terms
    with pytest.raises(terms.TermsError):
        terms.build_withdrawal("robinhood-testnet", {"loan_id": 0, "asset": _Chain.TSLA, "amount": str(11 * 10**18)},
                               reader=_Chain())
    with pytest.raises(terms.TermsError):
        terms.build_withdrawal("robinhood-testnet", {"loan_id": 0, "asset": _Chain.TSLA, "amount": str(10 * 10**18)},
                               reader=_Chain())


def test_rpc_decoding_of_collateral_and_loan():
    from app.onchain import rpc
    a = ["0x00000000000000000000000000000000000000A1", "0x00000000000000000000000000000000000000A2"]
    raw = evm.encode((64, "uint256"), (64 + 32 * 3, "uint256"), (2, "uint256"), (a[0], "address"), (a[1], "address"),
                     (2, "uint256"), (5, "uint256"), (7, "uint256"))
    from unittest import mock
    with mock.patch.object(rpc, "call", return_value=raw):
        assets, amounts = rpc.collateral("x", "0x" + "0" * 40, 0)
    assert [x.lower() for x in assets] == [x.lower() for x in a] and amounts == [5, 7]
    head = [3, int("b0" * 20, 16), 0, 0, 0, 0, 1200, 1, 6500, 7500, 5500, 0, 0, 0, 123456]
    raw = evm.encode((32, "uint256"), *[(w, "uint256") for w in head])
    with mock.patch.object(rpc, "call", return_value=raw):
        st = rpc.loan_state("x", "0x" + "0" * 40, 0)
    assert st["open"] and st["debt"] == 123456 and st["levels"] == (6500, 7500, 5500)


def test_vault_terms_price_what_the_vault_holds_and_bind_the_vault(monkeypatch):
    from app.onchain import deployments, terms
    monkeypatch.setitem(deployments.DEPLOYMENTS, "test-v2", {
        **deployments.DEPLOYMENTS["robinhood-testnet"], "version": 2, "factory": "0x" + "fa" * 20,
        "market": "0x00000000000000000000000000000000000bEEF2", "chain_id": 31337})
    monkeypatch.setenv("CRI_MARKETS_RISK_SIGNER_KEY", hex(0xA11CE))
    vault = "0x000000000000000000000000000000000000c0de"

    class Chain:
        def vault_of(self, rpc, factory, owner):
            return vault

        def balance_of(self, rpc, token, holder):
            assert holder == vault
            return 3 * 10**18

    req = terms.build_request("test-v2", {"borrower": "0x85f2b87F17F8a9c911200E6364a1dd3dF229861F",
                                          "assets": [_Chain.TSLA], "amount": str(100 * 10**6)}, reader=Chain())
    assert req["holdings"] == [{"symbol": "TSLA", "market": "US", "quantity": 3.0}]
    out = terms.compute(req, lambda _r: {"status": "LEVELS", "collateral_value": 1_000.0, "target_ltv": 0.5,
                                         "call_ltv": 0.6, "liquidation_ltv": 0.7, "approved_ltv": 0.5})
    assert out["outcome"] == "SIGNED" and out["vault"] == vault and out["version"] == 2
    assert out["terms"]["portfolio"] == "0x" + evm.portfolio_hash_vault(vault, [_Chain.TSLA], [3 * 10**18]).hex()


def test_eip155_transaction_example():
    # The worked example in EIP-155.
    key = int("46" * 32, 16)
    raw = evm.sign_legacy_tx(key, nonce=9, gas_price=20 * 10**9, gas=21000, to="0x" + "35" * 20, value=10**18,
                             data=b"", chain_id=1)
    assert raw.hex() == ("f86c098504a817c800825208943535353535353535353535353535353535353535880de0b6b3a76400008025a028ef"
                         "61340bd939bc2195fe537567866003e1a15d3c71ff63e1590620aa636276a067cbe9d8997f761aecb703304b3800cc"
                         "f555c9f3dc64214b297fb1966a3b6d83")


def test_keeper_pushes_moved_or_stale_prices_and_calls_margins(monkeypatch):
    from app.onchain import keeper, rpc
    sent = []
    oracle = "0xDF3E197B05c559D6c3E2274AE909084517CE8765"
    now = 2_000_000_000

    def fake_call(url, to, data):
        if data[:4] == rpc.selector("latest()"):
            price = keeper.wanted_price(350.0) if to == oracle else keeper.wanted_price(100.0)
            return evm.encode((price, "uint256"), (now - 60, "uint256"))
        if data[:4] == rpc.selector("ltvBps(uint256)"):
            return evm.encode((7000, "uint256"))
        if data[:4] == rpc.selector("bounds()"):
            raise rpc.Reverted("execution reverted")       # a deployment from before the limits
        if data[:4] == rpc.selector("levelsNow(uint256)"):
            return evm.encode((6500, "uint256"), (7500, "uint256"), (5500, "uint256"))
        if data[:4] in (rpc.selector("loanCount()"), rpc.selector("assetConfig(address,address)")):
            raise rpc.Reverted("execution reverted")       # the first market can't say
        if data[:4] in (rpc.selector("offerCount()"), rpc.selector("requestCount()"), rpc.selector("loanCount()")):
            raise rpc.Reverted("a market from before the counts")
        raise AssertionError(data[:4].hex())

    loans = {0: {"open": True, "debt": 245 * 10**6, "owner_or_vault": "0x" + "0" * 40, "levels": (0, 0, 0), "call_deadline": 0}}

    def fake_loan_state(url, market, loan_id):
        if loan_id not in loans:
            raise rpc.Reverted("execution reverted")
        return loans[loan_id]

    monkeypatch.setattr(rpc, "call", fake_call)
    monkeypatch.setattr(rpc, "loan_state", fake_loan_state)
    monkeypatch.setattr(rpc, "send", lambda url, chain, key, to, data: sent.append((to, data[:4])) or "0xtx")
    monkeypatch.setattr(rpc, "collateral", lambda url, m, i: (["0xC9f9c86933092BbbfFF3CCb4b105A4A94bf3Bd4E"], [10**18]))
    monkeypatch.setattr(keeper, "decimals", lambda d, t: 6 if t in d["loan_tokens"] else 18)
    out = keeper.push_prices("robinhood-testnet", {"TSLA": Quote(351.0, now), "AMZN": Quote(100.2, now)}, key=1, now=now)
    assert [r["symbol"] for r in out] == []                         # 0.3% and 0.2%: within 0.5%, fresh
    out = keeper.push_prices("robinhood-testnet", {"TSLA": Quote(340.0, now)}, key=1, now=now)
    assert [r["symbol"] for r in out] == ["TSLA"]                   # 2.9% move
    later = now + 7 * 3600
    out = keeper.push_prices("robinhood-testnet", {"TSLA": Quote(350.0, later)}, key=1, now=later)
    assert [r["symbol"] for r in out] == ["TSLA"]                   # same price, but older than 6 hours
    rows = keeper.check_loans("robinhood-testnet", 1, {"TSLA": Quote(351.0, now)}, now)
    assert rows[0]["ltv_bps"] == 7000 and rows[0]["margin_call_tx"] == "0xtx"
    assert sent[-1][1] == rpc.selector("marginCall(uint256)")


def test_keeper_sale_size_matches_the_contract_ceiling():
    from app.onchain import keeper
    # debt 1,500, value 1,820, target 55%: raise 1,108.9 to get back to 55%
    r = keeper.sale_size(1_500_000_000, 1_820_000_000, 5500, matured=False)
    assert abs((1_500_000_000 - r) / (1_820_000_000 - r) - 0.55) < 1e-6
    assert keeper.sale_size(1_000, 5_000, 5500, matured=False) == 0
    assert keeper.sale_size(1_000, 5_000, 5500, matured=True) == 1_000


def test_keeper_sells_through_the_best_route_above_the_floor(monkeypatch):
    from app.onchain import keeper, rpc
    d = {**keeper.DEPLOYMENTS["robinhood-testnet-v2"], "max_slippage_bps": 500,
         "sale": {"quote": {"adapter": "0x" + "ad" * 20, "test_maker": True}}}
    tsla = "0xC9f9c86933092BbbfFF3CCb4b105A4A94bf3Bd4E"
    sent = []
    monkeypatch.setattr(rpc, "collateral", lambda url, m, i: ([tsla], [10 * 10**18]))
    monkeypatch.setattr(keeper, "oracle_price", lambda url, o: (keeper.wanted_price(182.0), 1_800_000_000 - 60))
    monkeypatch.setattr(keeper, "_ensure_maker_allowance", lambda *a: None)
    monkeypatch.setattr(keeper, "decimals", lambda d, t: 6 if t in d["loan_tokens"] else 18)
    monkeypatch.setattr(rpc, "call", lambda url, to, data: evm.encode((1, "uint256"), (4 * 86400, "uint256"), (500, "uint256"), (1, "uint256")))
    monkeypatch.setattr(rpc, "send", lambda url, chain, key, to, data: sent.append((to, data)) or "0xliq")
    live = {"TSLA": Quote(182.0, 1_800_000_000)}
    row = keeper.liquidate(d, 0x3A4E, 4, {"debt": 1_500_000_000}, 5500, False, 1_800_000_000, live)
    assert row["route"] == "market maker (test)" and row["liquidate_tx"] == "0xliq"
    assert abs(row["value"] - 1_108_888_888 * 995 // 1000) < 200_000   # back to the 55% target, less half a percent of room
    assert row["routes"][0]["out"] >= row["floor"]
    assert sent[0][0] == d["market"] and sent[0][1][:4] == rpc.selector("liquidate(uint256,address,uint256,address,bytes)")


def test_wallet_reads_offers_and_the_vault_from_the_chain(monkeypatch):
    from app.onchain import rpc, wallet
    from app.onchain.deployments import DEPLOYMENTS
    d = {**DEPLOYMENTS["robinhood-testnet-v2"], "name": "robinhood-testnet-v2"}
    tusd = next(iter(d["loan_tokens"]))
    pltr = "0x1FBE1a0e43594b3455993B5dE5Fd0A7A266298d0"
    vault = "0xF04f23B8600d9C39928596f052A024a06dC01301"
    owner = "0x85f2b87F17F8a9c911200E6364a1dd3dF229861F"
    holder = [owner]

    def fake_call(url, to, data):
        sel = data[:4]
        if sel == rpc.selector("offer(uint64)"):
            if int.from_bytes(data[4:36], "big") > 0:
                raise rpc.Reverted("execution reverted")
            return evm.encode((owner, "address"), (tusd, "address"), (1, "uint256"), (1, "uint256"), (1, "uint256"),
                              (0, "uint256"), (1200, "uint256"), (90 * 86400, "uint256"), (86400, "uint256"),
                              (499_900 * 10**6, "uint256"))
        if sel == rpc.selector("vaultOf(address)"):
            return evm.encode((vault, "address"))
        if sel == rpc.selector("latest()"):
            return evm.encode((150 * 10**6 * 10**36 // 10**18, "uint256"), (0, "uint256"))
        if sel in (rpc.selector("loanOf(address)"), rpc.selector("requestOf(address)")):
            return evm.encode((0, "uint256"))
        if sel == rpc.selector("owner()"):
            return evm.encode((holder[0], "address"))
        if sel in (rpc.selector("offerCount()"), rpc.selector("requestCount()"), rpc.selector("loanCount()")):
            raise rpc.Reverted("a market from before the counts")
        raise AssertionError(sel.hex())

    monkeypatch.setattr(rpc, "call", fake_call)
    monkeypatch.setattr(rpc, "balance_of", lambda url, token, who: 2 * 10**18 if token == pltr else 0)
    monkeypatch.setattr(rpc, "request", lambda url, m, p: "0x6080")
    o = wallet.offers(d)
    assert len(o) == 1 and o[0]["automatic"] and o[0]["rate_bps"] == 1200 and o[0]["available"] == 499_900
    v = wallet.vault(d, owner)
    assert v["vault"] == vault and v["exists"] and v["value"] == 300.0 and v["holdings"][0]["symbol"] == "PLTR"
    assert v["loan"] is None and "create_tx" not in v and v["transferred_to"] is None
    holder[0] = vault                                      # handed to someone else: it is no longer this wallet's
    assert wallet.vault(d, owner)["transferred_to"] == vault
    monkeypatch.setattr(rpc, "request", lambda url, m, p: "0x")
    v = wallet.vault(d, owner)
    assert not v["exists"] and v["create_tx"]["to"] == d["factory"]
    txs = wallet.repay_txs(d, 0, 100.5)
    assert txs[0]["to"] == tusd and txs[1]["to"] == d["market"] and txs[1]["data"].endswith(hex(100_500_000)[2:])


def test_defi_markets_from_aave_and_morpho_are_matched_by_asset_and_not_assessed(monkeypatch):
    from app.onchain import defi
    defi._cache.clear()
    monkeypatch.setattr(defi, "morpho_blue", lambda: [
        {"protocol": "Morpho", "collateral": "TSLAx", "loan": "USDC", "borrow_apy": 0.061, "lombard_view": defi.NOT_ASSESSED},
        {"protocol": "Morpho", "collateral": "WETH", "loan": "USDC", "borrow_apy": 0.05, "lombard_view": defi.NOT_ASSESSED}])

    def aave_down():
        raise OSError("timed out")
    monkeypatch.setattr(defi, "aave", aave_down)
    monkeypatch.setattr(defi, "aave_v4", list)          # no network in tests
    out = defi.markets(["TSLA"])
    assert [r["collateral"] for r in out["markets"]] == ["TSLAx"] and "aave" in out["errors"]
    assert out["markets"][0]["lombard_view"] == "not assessed yet"
    assert [defi._norm(x) for x in ("TSLAon", "GMX", "ETHx", "cbBTC")] == ["TSLA", "GMX", "ETHX", "BTC"]


def test_midnight_borrow_offers_are_labelled_defi_borrower(monkeypatch):
    from app.onchain import defi
    defi._cache.clear()
    monkeypatch.setattr(defi, "midnight_books", lambda: [
        {"chain_id": 8453, "chain": "Base", "market_id": "0xm", "loan_token": "0xusdc", "maturity": 1_800_000_000,
         "collaterals": [{"token": "0xcbbtc"}], "asks": [{"rate": "0.07", "size": "50000"}], "bids": []}])
    r = defi.borrow_requests()["requests"]
    assert r[0]["label"] == "DeFi borrower" and r[0]["collaterals"] == ["0xcbbtc"] and "KYC" not in str(r)


def test_allocator_tops_up_a_liquidity_vault_offer_from_idle_money(monkeypatch):
    from app.onchain import keeper, rpc
    d = keeper.DEPLOYMENTS["robinhood-testnet-v2"]
    lv = d["liquidity_vaults"][0]
    state = {"available": 50_000 * 10**6}
    sent = []

    def fake_call(url, to, data):
        words = [0] * 10
        words[4], words[9] = 1, state["available"]
        return b"".join(w.to_bytes(32, "big") for w in words)

    monkeypatch.setattr(rpc, "call", fake_call)
    idle = {"v": 1_000_000 * 10**6}
    monkeypatch.setattr(rpc, "balance_of", lambda url, token, who: idle["v"])
    monkeypatch.setattr(rpc, "send", lambda url, chain, key, to, data: sent.append((to, data)) or "0xfund")
    out = keeper.allocate(d, 1)
    assert out[0]["funded"] == lv["high"] - 50_000 * 10**6 and sent[0][0] == lv["vault"]
    idle["v"] = 300_000 * 10**6
    assert keeper.allocate(d, 1)[0]["funded"] == 300_000 * 10**6      # never more than the vault holds
    assert sent[0][1][:4] == rpc.selector("fundLombardOffer(address,address,uint64,uint256)")
    state["available"] = 200_000 * 10**6
    assert keeper.allocate(d, 1) == []                  # above the low mark: nothing to do


def test_solana_addresses_terms_and_signature(monkeypatch):
    import struct

    from app.onchain import solana as S
    # program addresses as devnet derived them
    assert S.vault_address("HVGMqbMo71t9EnTTEs2pwH7TapKDZD6n4yEtxmUVjTVD", "HjkMcxJk5DxZzKBpJmP6Br9WX431fsT5ZnjbFhtu5mtf") \
        == "Eq5g1mwKfxqCdFyda5QvkMLStdbPNdKAt4kHRL5CpNxD"
    assert S.find_program_address([b"offer", S.key("HjkMcxJk5DxZzKBpJmP6Br9WX431fsT5ZnjbFhtu5mtf"), struct.pack("<Q", 0)],
                                  "2MLx4myNoH4MbhJP3ErWVAW5bkK3B4GqaoMphYKuxE1X")[0] == "DiDwW3ZZanqdPLM6ToinvRMRJ1UjcBKmnWtKp22XKA7i"
    assert S.b58encode(S.b58decode("11111111111111111111111111111111")) == "11111111111111111111111111111111"
    t = {"program": "2MLx4myNoH4MbhJP3ErWVAW5bkK3B4GqaoMphYKuxE1X",
         "borrower": "HjkMcxJk5DxZzKBpJmP6Br9WX431fsT5ZnjbFhtu5mtf", "vault": "Eq5g1mwKfxqCdFyda5QvkMLStdbPNdKAt4kHRL5CpNxD",
         "offer": "DiDwW3ZZanqdPLM6ToinvRMRJ1UjcBKmnWtKp22XKA7i", "amount": 100_000_000, "max_ltv_bps": 6000,
         "levels": {"call_bps": 6500, "liquidation_bps": 7500, "target_bps": 5500},
         "collateral": [{"mint": "5Tyt4BbqCuVJEKmw7ENmKriofmDyiZnXs588ECpPG8Rw", "amount": 2_000_000}], "nonce": 7, "deadline": 1_800_000_000}
    b = S.terms_bytes(t)
    assert len(b) == 32 * 4 + 8 + 2 + 6 + 4 + 40 + 8 + 8
    seed = bytes(range(32))
    sig, pub = S.sign(seed, S.terms_message("2MLx4myNoH4MbhJP3ErWVAW5bkK3B4GqaoMphYKuxE1X", t))
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    Ed25519PublicKey.from_public_bytes(pub).verify(sig, S.terms_message("2MLx4myNoH4MbhJP3ErWVAW5bkK3B4GqaoMphYKuxE1X", t))
    from app.onchain.deployments import DEPLOYMENTS
    ixs = S.borrow_instructions(DEPLOYMENTS["solana-devnet"], t, sig, pub, "11111111111111111111111111111111",
                                ["11111111111111111111111111111111"])
    assert ixs[0]["program"] == S.ED25519_PROGRAM and len(ixs[1]["accounts"]) == 16


def test_solana_keeper_calls_and_sells_through_the_test_maker(monkeypatch):
    from app.onchain import solana as SOL
    from app.onchain import solana_keeper as K
    d = K.DEPLOYMENTS["solana-devnet"]
    stock = next(iter(d["assets"]))
    loan = {"vault": "Eq5g1mwKfxqCdFyda5QvkMLStdbPNdKAt4kHRL5CpNxD", "borrower": "HjkMcxJk5DxZzKBpJmP6Br9WX431fsT5ZnjbFhtu5mtf",
            "offer": d["offers"][0], "debt": 1_500 * 10**6, "accrued_at": 1_800_000_000, "maturity": 1_900_000_000, "rate_bps": 0,
            "levels": {"call_bps": 6500, "liquidation_bps": 7500, "target_bps": 5500}, "call_deadline": 0, "collateral": [stock],
            "open": True}
    price = {"v": 230 * 10**18}
    sent = []
    monkeypatch.setattr(K, "open_loans", lambda d: [("LoanAddr1111111111111111111111111111111111", dict(loan))])
    monkeypatch.setattr(SOL, "holdings", lambda url, owner: {stock: {"amount": 10 * 10**6, "decimals": 6, "token_program": SOL.TOKEN22,
                                                                      "account": "11111111111111111111111111111111"}})
    monkeypatch.setattr(SOL, "account_data", lambda url, a: (bytes(32) + price["v"].to_bytes(16, "little")
                                                             + (1_800_000_000).to_bytes(8, "little") + (500).to_bytes(2, "little") + b"\x01"))
    monkeypatch.setattr(SOL, "send", lambda url, seeds, payer, ixs: sent.append(ixs) or f"tx{len(sent)}")
    seed = bytes(range(32))
    rows = K.check_loans(d, seed, 1_800_000_100)                  # $2,300: LTV 65.2%
    assert rows[0]["margin_call_tx"] == "tx1" and "sale" not in rows[0]
    price["v"] = 190 * 10**18                                     # $1,900: LTV 78.9%
    rows = K.check_loans(d, seed, 1_800_000_200)
    sale = rows[0]["sale"]
    assert abs(sale["amount_out"] - 1_011_111_111 * 995 // 1000) < 2_000_000   # back to target, 0.5% under Lombard's price
    assert sale["amount_out"] >= sale["amount_in"] * 190 // 10**12 * 97 // 100   # above the 5% floor too
    assert sent[-1][-1]["data"] and base64_first(sent[-1][-1]["data"]) == 9


def base64_first(b64: str) -> int:
    import base64
    return base64.b64decode(b64)[0]


def test_lender_reads_requests_and_builds_transactions(monkeypatch):
    from app.onchain import lender, rpc
    d = {**lender.__dict__.get("DEPLOY", {}), **__import__("app.onchain.deployments", fromlist=["x"]).DEPLOYMENTS["robinhood-testnet-v2"]}
    vault = "0xF04f23B8600d9C39928596f052A024a06dC01301"
    pltr = "0x1FBE1a0e43594b3455993B5dE5Fd0A7A266298d0"

    def fake_call(url, to, data):
        if data[:4] == rpc.selector("request(uint256)"):
            if int.from_bytes(data[4:36], "big") > 0:
                raise rpc.Reverted("execution reverted")
            tup = evm.encode((2, "uint64"), (vault, "address"), (vault, "address"), (1_800_000_000, "uint64"), (1, "uint256"),
                             (6500, "uint16"), (7500, "uint16"), (5500, "uint16"), (250_000_000, "uint256"), (10 * 32, "uint256"),
                             (1, "uint256"), (pltr, "address"))
            return evm.encode((32, "uint256")) + tup
        if data[:4] in (rpc.selector("offerCount()"), rpc.selector("requestCount()"), rpc.selector("loanCount()")):
            raise rpc.Reverted("a market from before the counts")
        raise AssertionError(data[:4].hex())

    monkeypatch.setattr(rpc, "call", fake_call)
    r = lender.requests(d)
    assert r == [{"request_id": 0, "offer_id": 2, "vault": vault, "receiver": vault, "created_at": 1_800_000_000, "pending": True,
                  "levels": {"call_bps": 6500, "liquidation_bps": 7500, "target_bps": 5500}, "amount_raw": 250_000_000, "assets": [pltr]}]
    txs = lender.transactions(d, "approve_request", {"request_id": 0, "amount": 250})
    assert [t["label"] for t in txs] == ["Allow 250.00 tUSD", "Approve and pay"] and txs[1]["to"] == d["market"]
    assert lender.transactions(d, "close_offer", {"offer_id": 3})[0]["data"].endswith("03")


def test_keeper_takes_only_exact_unexpired_maker_quotes():
    from app.onchain import keeper
    d = {"chain_id": 46630, "sale": {"quote": {"makers": [{"name": "A", "url": "https://a.example/rfq", "address": "0x" + "aa" * 20},
                                                          {"name": "B", "url": "https://b.example/rfq", "address": "0x" + "bb" * 20},
                                                          {"name": "C", "url": "http://c.example/rfq", "address": "0x" + "cc" * 20}]}}}
    asset, usd = "0x" + "11" * 20, "0x" + "22" * 20

    def post(url, body):
        maker = "0x" + ("aa" if "a.example" in url else "bb") * 20
        amount_in = body["amount_in"] if "a.example" in url else "1"        # B quotes the wrong size
        return {"quote": {"maker": maker, "collateral": asset, "loan_token": usd, "amount_in": amount_in, "amount_out": "990",
                          "expiry": 2_000_000_000, "nonce": 5}, "signature": "0x" + "33" * 65}

    out = keeper.maker_quotes(d, "0x" + "ad" * 20, asset, usd, 10**18, 1_900_000_000, post=post)
    assert [r["route"] for r in out] == ["market maker (A)"] and out[0]["out"] == 990       # C is not https


def test_lombard_view_on_defi_markets():
    from app.onchain import defi
    assert defi.coverage("cbBTC") == ("CRYPTO", "BTC") and defi.coverage("WETH") == ("CRYPTO", "ETH")
    assert defi.coverage("TSLAx") == ("US", "TSLA") and defi.coverage("USDC") is None and defi.coverage("wstETH") is None
    rows = [{"collateral": "cbBTC", "liquidation_ltv": 0.86}, {"collateral": "wstETH", "liquidation_ltv": 0.945}]
    defi.apply_views(rows, {"CRYPTO:BTC": {"status": "assessed", "max_ltv": 0.62, "call_ltv": 0.74, "sale_ltv": 0.8}})
    assert rows[0]["lombard_view"]["max_ltv"] == 0.62 and "liquidates at 86%" in rows[0]["lombard_note"]
    assert rows[1]["lombard_view"] == "not assessed yet"


def test_allocator_moves_idle_money_into_morpho_within_the_rules_and_back(monkeypatch):
    from app.onchain import keeper, rpc
    mp = {"loan_token": "0x" + "a9" * 20, "collateral_token": "0x" + "b1" * 20, "oracle": "0x" + "0c" * 20, "irm": "0x" + "1e" * 20,
          "lltv": 86 * 10**16}
    d = {"rpc": "https://x", "chain_id": 1, "market": "0x" + "ee" * 20, "loan_tokens": {"0x" + "a9" * 20: {"decimals": 6}},
         "liquidity_vaults": [{"vault": "0x" + "fa" * 20, "offer_id": 1, "low": 100_000 * 10**6, "high": 600_000 * 10**6,
                               "defi": {"morpho": "0x" + "bb" * 20, "params": mp, "reserve": 200_000 * 10**6}}]}
    st = {"idle": 900_000 * 10**6, "cap": 300_000 * 10**6, "placed": 0, "available": 500_000 * 10**6}
    sent = []

    def read(to, sig, *a):
        if sig.startswith("defiCap"):
            return st["cap"].to_bytes(32, "big")
        if sig.startswith("inDefi"):
            return st["placed"].to_bytes(32, "big")
        words = [0] * 10
        words[9] = st["available"]
        return b"".join(w.to_bytes(32, "big") for w in words)

    monkeypatch.setattr(rpc, "balance_of", lambda url, token, who: st["idle"])
    monkeypatch.setattr(rpc, "send", lambda url, chain, key, to, data: sent.append(data[:4]) or "0xtx")
    out = keeper.allocate_defi(d, 1, read=read)
    assert out[0]["to_morpho"] == 300_000 * 10**6                       # the institution's cap, not all 700k above reserve
    assert sent[-1] == rpc.selector("supplyMorpho(address,(address,address,address,address,uint256),uint256)")
    st.update(idle=50_000 * 10**6, placed=300_000 * 10**6, available=60_000 * 10**6)   # the Lombard offer runs low
    out = keeper.allocate_defi(d, 1, read=read)
    assert out[0]["from_morpho"] == 300_000 * 10**6 and sent[-1] == rpc.selector(
        "withdrawMorpho(address,(address,address,address,address,uint256),uint256,uint256)")


def test_vault_morpho_position_rounds_the_debt_up_and_adds_a_margin() -> None:
    from app.onchain import wallet

    class R:
        selector = staticmethod(rpc.selector)

        @staticmethod
        def call(_url: str, _to: str, data: bytes) -> bytes:
            if data[:4] == rpc.selector("position(bytes32,address)"):
                return evm.encode((0, "uint256"), (20_000 * 10**6 * 10**6, "uint256"), (10**8, "uint256"))
            # totalSupplyAssets, totalSupplyShares, totalBorrowAssets, totalBorrowShares, lastUpdate, fee
            return evm.encode((0, "uint256"), (0, "uint256"), (40_002 * 10**6, "uint256"), (40_000 * 10**12, "uint256"),
                              (0, "uint256"), (0, "uint256"))

    mp = {"loan_token": "0x" + "a9" * 20, "collateral_token": "0x" + "b1" * 20, "oracle": "0x" + "c1" * 20,
          "irm": "0x" + "d1" * 20, "lltv": "860000000000000000"}
    p = wallet.morpho_position("u", "0x" + "be" * 20, mp, "0x" + "fa" * 20, reader=R)
    assert p["collateral"] == 10**8
    assert p["debt"] == 20_001 * 10**6                       # half the borrow shares of a 40,002 market
    assert p["debt_with_margin"] == 20_001 * 10**6 + 20_001_000


def test_recover_returns_the_signer_of_a_personal_message() -> None:
    key = 0x4C0883A69102937D6231471B5DBB6204FE5129617082792AE468D01A3F362318
    msg = "Lombard Markets lender settings"
    d = evm.personal_digest(msg)
    sig = evm.sign_digest(key, d)
    raw = sig.r.to_bytes(32, "big") + sig.s.to_bytes(32, "big") + bytes([sig.v])
    assert evm.recover(d, raw) == evm.address_of(key)
    # eth-account's documented example: this key's address
    assert evm.address_of(key) == "0x2c7536E3605D9C16a7a3D7b1898e529396a65c23"
    bad = raw[:64] + bytes([55 - sig.v])                      # the other parity: 27 <-> 28
    assert evm.recover(d, bad) != evm.address_of(key)


def test_lender_settings_need_the_lender_or_its_vault_owner_and_screening_fails_closed() -> None:
    import pytest

    from app.onchain import screening as SC

    key, other = 0x1111, 0x2222
    lender = evm.address_of(key)
    now = 1_800_000_000

    def signed(k: int, who: str, on: bool, t: int = now) -> str:
        s = evm.sign_digest(k, evm.personal_digest(SC.settings_message("robinhood-testnet-v2", who, on, t)))
        return (s.r.to_bytes(32, "big") + s.s.to_bytes(32, "big") + bytes([s.v])).hex()

    assert SC.verify("robinhood-testnet-v2", lender, True, now, signed(key, lender, True), now=now) == lender
    with pytest.raises(SC.ScreeningError):                    # someone else's signature
        SC.verify("robinhood-testnet-v2", lender, True, now, signed(other, lender, True), now=now)
    with pytest.raises(SC.ScreeningError):                    # signed "off", sent as "on"
        SC.verify("robinhood-testnet-v2", lender, True, now, signed(key, lender, False), now=now)
    with pytest.raises(SC.ScreeningError):                    # too old
        SC.verify("robinhood-testnet-v2", lender, True, now - 3600, signed(key, lender, True, now - 3600), now=now)
    vault = "0x" + "ab" * 20                                  # a liquidity vault owned by `other`
    assert SC.verify("robinhood-testnet-v2", vault, True, now, signed(other, vault, True), now=now,
                     owner_of=lambda a: evm.address_of(other)) == evm.address_of(other)

    class Clean:
        selector = staticmethod(rpc.selector)

        @staticmethod
        def call(_u: str, to: str, data: bytes) -> bytes:
            assert to == SC.ORACLE and data[:4] == rpc.selector("isSanctioned(address)")
            return evm.encode((int(data[-20:].hex() == "ee" * 20), "uint256"))

    class Down(Clean):
        @staticmethod
        def call(_u: str, _to: str, _d: bytes) -> bytes:
            raise OSError("unreachable")

    assert SC.check("0x" + "11" * 20, required=False, reader=Down) is None
    assert SC.check("0x" + "11" * 20, required=True, reader=Clean) is None
    assert "does not lend" in SC.check("0x" + "ee" * 20, required=True, reader=Clean)
    assert "could not be made" in SC.check("0x" + "11" * 20, required=True, reader=Down)
    assert "Solana" in SC.check("HVGMqbXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXjVD", required=True, reader=Clean)


def test_keeper_prices_crypto_collateral_from_live_quotes_or_coinbase() -> None:
    from app.onchain import keeper

    btc = {"symbol": "BTC", "market": "CRYPTO", "decimals": 8}
    q = Quote(90_000.0, 1_000.0)
    assert keeper.price_of({"symbol": "TSLA", "market": "US"}, {"TSLA": Quote(400.0, 1.0)}) == (400.0, 1.0)   # with its own time
    assert keeper.price_of(btc, {"CRYPTO:BTC": q}, fetch=lambda s, now: 1 / 0, now=1_100.0) == q
    assert keeper.price_of(btc, {"CRYPTO:BTC": q}, fetch=lambda s, now: Quote(91_000.0, now), now=9_000.0) == (91_000.0, 9_000.0)
    assert keeper.price_of(btc, {"BTC": Quote(50.0, 1_000.0)}, fetch=lambda s, now: q, now=1_100.0) == q        # not the US trust
    assert keeper.price_of(btc, {}, fetch=lambda s, now: 1 / 0) is not None        # what was seen before, with its own time
    keeper.Q._known.clear()
    assert keeper.price_of(btc, {}, fetch=lambda s, now: 1 / 0) is None
    # 1 BTC (8 decimals) at $90,000 in tUSD (6 decimals), scaled 1e36 per base unit
    assert keeper.wanted_price(90_000.0, 8) == 90_000 * 10**6 * 10**36 // 10**8


def test_solana_withdrawal_creates_the_owners_token_account_first() -> None:
    from app.onchain import solana as SOL
    from app.onchain.deployments import DEPLOYMENTS

    d = DEPLOYMENTS["solana-devnet"]
    owner, mint = "HjkMcxJk5DxZzKBpJmP6Br9WX431fsT5ZnjbFhtu5mtf", "5Tyt4BbqCuVJEKmw7ENmKriofmDyiZnXs588ECpPG8Rw"
    w = {"program": d["loan_program"], "loan": owner, "mint": mint, "amount": 5, "max_ltv_bps": 6000, "nonce": 7, "deadline": 1}
    mine = SOL.associated_token_address(owner, mint, SOL.TOKEN22)
    ixs = SOL.withdraw_instructions(d, w, b"\0" * 64, b"\0" * 32, owner, owner, owner, mine, SOL.TOKEN22, 6, [])
    assert [i["program"] for i in ixs] == [SOL.ATA_PROGRAM, SOL.ED25519_PROGRAM, d["loan_program"]]
    assert ixs[0]["accounts"][1] == {"pubkey": mine, "signer": False, "writable": True}
    other = SOL.associated_token_address(d["vault_program"], mint, SOL.TOKEN22)       # a saved address's account
    assert SOL.withdraw_instructions(d, w, b"\0" * 64, b"\0" * 32, owner, owner, owner, other, SOL.TOKEN22, 6, [])[0]["program"] \
        == SOL.ED25519_PROGRAM


def test_bridges_cctp_fee_attestation_and_usdt0_send() -> None:
    import pytest

    from app.onchain import bridges as B

    fees = [{"finalityThreshold": 1000, "minimumFee": 1.3}, {"finalityThreshold": 2000, "minimumFee": 0}]
    assert B.cctp_fee("ethereum", "base", True, get=lambda u: fees) == {"bps": 1.3, "finality": 1000}
    assert B.cctp_fee("ethereum", "base", False, get=lambda u: fees)["bps"] == 0
    txs = B.cctp_burn_txs("ethereum", "base", 1_000 * 10**6, "0x" + "0b" * 20, fast=True, fee_bps=1.3)
    assert [t["to"] for t in txs] == [B.USDC["ethereum"], B.CCTP_TOKEN_MESSENGER]
    assert int(txs[1]["data"][2 + 8 + 64 * 5: 2 + 8 + 64 * 6], 16) == 130_000          # max fee: 1.3 bps of 1,000 USDC
    with pytest.raises(ValueError):
        B.cctp_burn_txs("base", "base", 1, "0x" + "0b" * 20)
    pending = {"messages": [{"status": "pending_confirmations", "attestation": "PENDING"}]}
    done = {"messages": [{"status": "complete", "message": "0x01", "attestation": "0x02"}]}
    assert B.cctp_attestation("ethereum", "0xabc", get=lambda u: pending) is None
    assert B.cctp_attestation("ethereum", "0xabc", get=lambda u: done) == {"message": "0x01", "attestation": "0x02"}

    class R:
        selector = staticmethod(rpc.selector)

        @staticmethod
        def call(_u: str, _to: str, data: bytes) -> bytes:
            if data[:4] == rpc.selector("peers(uint32)"):
                return bytes(31) + b"\x01" if int.from_bytes(data[4:36], "big") == 30110 else bytes(32)
            return evm.encode((123_456, "uint256"), (0, "uint256"))                    # quoteSend

    txs = B.usdt0_send_txs("u", B.USDT0_ETHEREUM_ADAPTER, B.USDT_ETHEREUM, "arbitrum", 10**9, "0x" + "a1" * 20,
                           "0x" + "0b" * 20, reader=R)
    assert [t["label"].split()[0] for t in txs] == ["Reset", "Allow", "Send"]          # Tether's allowance rule
    assert txs[-1]["value"] == hex(123_456) and txs[-1]["to"] == B.USDT0_ETHEREUM_ADAPTER
    with pytest.raises(ValueError):
        B.usdt0_send_txs("u", B.USDT0_ETHEREUM_ADAPTER, B.USDT_ETHEREUM, "base", 10**9, "0x" + "a1" * 20, "0x" + "0b" * 20, reader=R)
    out = B.usdt0_send("monad", "arbitrum", 10**9, "0x" + "a1" * 20, "0x" + "0b" * 20, reader=R)
    assert [t["to"] for t in out] == [B.USDT0["monad"]["token"], B.USDT0["monad"]["oft"]]
    for src, dst in (("tempo", "arbitrum"), ("base", "arbitrum"), ("arbitrum", "arbitrum")):
        with pytest.raises(ValueError):
            B.usdt0_send(src, dst, 10**9, "0x" + "a1" * 20, "0x" + "0b" * 20, reader=R)


def test_kms_signers_produce_signatures_the_contracts_accept() -> None:
    import base64

    from app.onchain import kms_signer as K
    from app.onchain import solana as SOL

    key = 0x5EC12E7
    x, y = evm._mul(key, evm._G)

    def der(n: int) -> bytes:
        b = n.to_bytes(33, "big").lstrip(b"\0")
        b = b"\0" + b if b[0] & 0x80 else b
        return b"\x02" + bytes([len(b)]) + b

    pem = "-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(
        bytes.fromhex("3056301006072a8648ce3d020106052b8104000a034200") + b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")
    ).decode() + "\n-----END PUBLIC KEY-----\n"

    def kms_post(_url: str, body: dict) -> dict:                 # KMS returns DER, sometimes high-s
        sig = evm.sign_digest(key, base64.b64decode(body["digest"]["sha256"]))
        body_ = der(sig.r) + der(evm._N - sig.s)
        return {"signature": base64.b64encode(b"\x30" + bytes([len(body_)]) + body_).decode()}

    s = K.KmsEvmSigner("projects/p/locations/l/keyRings/r/cryptoKeys/k/cryptoKeyVersions/1", post=kms_post,
                       get=lambda u: {"pem": pem})
    assert s.address == evm.address_of(key)
    digest = evm.personal_digest("terms")
    sig = s.sign_digest(digest)
    assert sig.s <= evm._N // 2                                  # brought to low-s
    assert evm.recover(digest, bytes.fromhex(sig.hex()[2:])) == evm.address_of(key)

    seed = bytes(range(32))
    pub = SOL.key(SOL.address_of(seed))
    ed_pem = "-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(bytes.fromhex("302a300506032b6570032100") + pub).decode() + "\n-----END PUBLIC KEY-----"
    e = K.KmsEd25519Signer("n", post=lambda u, b: {"signature": base64.b64encode(SOL.sign(seed, base64.b64decode(b["data"]))[0]).decode()},
                           get=lambda u: {"pem": ed_pem})
    got, p = e.sign(b"withdrawal")
    assert p == pub and got == SOL.sign(seed, b"withdrawal")[0]


def test_solana_scaled_ui_amount_multiplier_is_read_from_the_mint() -> None:
    import struct

    from app.onchain import solana as SOL

    base = bytes(82) + bytes(165 - 82) + b"\x01"                   # mint, padding, account type = mint
    other = struct.pack("<HH", 12, 32) + bytes(32)                  # a permanent delegate before it
    scaled = struct.pack("<HH", 25, 56) + bytes(32) + struct.pack("<dqd", 1.0017, 1_900_000_000, 2.0)
    data = base + other + scaled
    assert SOL.multiplier_from_mint(data, 1_800_000_000) == 1.0017      # before the new multiplier's time
    assert SOL.multiplier_from_mint(data, 1_900_000_001) == 2.0         # a 2-for-1 split took effect
    assert SOL.multiplier_from_mint(base + other, 0) == 1.0
    assert SOL.multiplier_from_mint(bytes(82), 0) == 1.0                # classic SPL mint


def test_icons_only_allowed_names_and_bitmaps_and_defi_ranking() -> None:
    from app.onchain import defi, icons, lenders

    assert icons.url_for("protocol", "morpho").startswith("https://icons.llamao.fi/icons/protocols/morpho")
    assert icons.url_for("protocol", "../../etc") is None
    assert icons.url_for("token", "1", "0x" + "ab" * 20).startswith("https://token-icons.llamao.fi/icons/tokens/1/0x")
    assert icons.url_for("token", "1", "javascript:alert(1)") is None
    assert icons.icon("protocol", "aave", fetch=lambda u: (None, "")) == (None, "")          # an SVG or oversize is refused upstream
    assert icons.icon("protocol", "morpho", fetch=lambda u: (b"\x89PNG", "image/png")) == (b"\x89PNG", "image/png")
    rows = [{"loan": "EURC", "available_usd": 9e6, "borrow_apy": 0.0003}, {"loan": "USDC", "available_usd": 1e3, "borrow_apy": 0.01},
            {"loan": "USDC", "available_usd": 5e6, "borrow_apy": 0.05}, {"loan": "USDT", "available_usd": 2e6, "borrow_apy": 0.04}]
    order = sorted(rows, key=defi._relevance)
    assert [(r["loan"], r["available_usd"]) for r in order] == [("USDC", 5e6), ("USDT", 2e6), ("USDC", 1e3), ("EURC", 9e6)]
    assert lenders.profile("0xB5949A04ADfeF5dc7BFA2288FAfd6f107d9247eb")["name"] == "Lombard test liquidity vault"
    assert lenders.profile("0x" + "12" * 20)["name"] is None


def test_aave_v4_equities_hub_rows() -> None:
    from app.onchain import defi

    def r(sym, addr, coll, borr, cf="0.70", apy="3.47", avail="2766026.93", stock=True, spoke="s1"):
        return {"canBorrow": borr, "canUseAsCollateral": coll, "status": {"frozen": False, "paused": False, "active": True},
                "chain": {"chainId": 8453, "name": "Base"}, "spoke": {"id": spoke, "name": "Coinbase Stocks", "displayName": "Coinbase Stocks", "address": "0x17"},
                "settings": {"collateralFactor": {"value": cf, "normalized": str(float(cf) * 100)}, "borrowable": borr, "collateral": coll},
                "summary": {"borrowApy": {"value": str(float(apy) / 100), "normalized": apy}, "borrowable": {"exchange": {"value": avail}},
                            "borrowed": {"exchange": {"value": "1"}}},
                "asset": {"underlying": {"address": addr, "tokenizedStock": {"__typename": "TokenizedStock"} if stock else None, "info": {"symbol": sym, "decimals": 8}}}}
    raw = {"reserves": [r("NVDAc", "0xb2", True, False), r("USDC", "0x83", False, True, stock=False),
                        r("TSLAc", "0xb3", True, False, spoke="other")]}
    rows = defi.aave_v4(post=lambda *a: raw)
    assert [(x["collateral"], x["loan"]) for x in rows] == [("NVDAc", "USDC")]          # pairs only within one spoke
    x = rows[0]
    assert x["max_ltv"] == 0.70 and abs(x["borrow_apy"] - 0.0347) < 1e-9 and x["available_usd"] == 2766026.93
    assert defi.coverage("NVDAc") == ("US", "NVDA")


def test_offers_list_accepted_assets_and_moves_into_the_vault(monkeypatch) -> None:
    """Chosen-share offers list what they accept (read from offerAccepts); a move into the vault is a
    plain transfer to the owner's vault (EVM) or a token-account creation and a checked transfer (Solana)."""
    import base64
    import struct

    from app.onchain import solana as SOL
    from app.onchain import wallet
    tsla, btc = "0x" + "11" * 20, "0x" + "22" * 20
    d = {"rpc": "x", "market": "0x" + "33" * 20, "loan_tokens": {"0x" + "44" * 20: {"symbol": "tUSD", "decimals": 6}},
         "assets": {tsla: {"symbol": "TSLA", "decimals": 18}, btc: {"symbol": "BTC", "decimals": 8}}}
    sel_offer, sel_acc = rpc.selector("offer(uint64)"), rpc.selector("offerAccepts(uint64,address)")

    def fake_call(url, to, data):
        if data[:4] == sel_offer:
            i = int.from_bytes(data[4:36], "big")
            if i > 1:
                raise rpc.Reverted("no offer")
            w = [int("55" * 20, 16), int("44" * 20, 16), int(i == 0), 1, 1, 0, 900, 30 * 86_400, 24 * 3600, 1000 * 10**6]
            return b"".join(x.to_bytes(32, "big") for x in w)
        if data[:4] == sel_acc:
            return (1 if data[-20:].hex() == "22" * 20 else 0).to_bytes(32, "big")
        if data[:4] in (rpc.selector("offerCount()"), rpc.selector("requestCount()"), rpc.selector("loanCount()")):
            raise rpc.Reverted("a market from before the counts")
        raise AssertionError(data[:4])
    monkeypatch.setattr(rpc, "call", fake_call)
    offs = wallet.offers(d)
    assert offs[0]["accepts"] == ["TSLA", "BTC"] and offs[1]["accepts"] == ["BTC"]
    tx = wallet.move_tx(tsla, "0x" + "66" * 20, 5 * 10**18, "TSLA")
    assert tx["to"] == tsla and tx["data"][:10] == "0x" + rpc.selector("transfer(address,uint256)").hex()
    assert tx["data"].endswith((5 * 10**18).to_bytes(32, "big").hex()) and "66" * 20 in tx["data"]
    owner = "HjkMcxJk5DxZzKBpJmP6Br9WX431fsT5ZnjbFhtu5mtf"
    mint = "5Tyt4BbqCuVJEKmw7ENmKriofmDyiZnXs588ECpPG8Rw"
    vault = SOL.vault_address("9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin", owner)
    ix = SOL.move_instructions(owner, vault, mint, 2_000_000, 6, SOL.TOKEN22, "Src1111111111111111111111111111111111111111")
    assert ix[0]["program"] == SOL.ATA_PROGRAM and ix[0]["accounts"][2]["pubkey"] == vault
    dest = SOL.associated_token_address(vault, mint, SOL.TOKEN22)
    assert ix[1]["program"] == SOL.TOKEN22 and ix[1]["accounts"][2]["pubkey"] == dest and ix[1]["accounts"][3]["signer"]
    assert base64.b64decode(ix[1]["data"]) == bytes([12]) + struct.pack("<QB", 2_000_000, 6)


# ---------------------------------------------------------------------------- vault v2 (16 Dec 2026)

def test_vault_v2_native_coin_counts_as_the_wrapped_token(monkeypatch):
    from app.onchain import rpc as R
    monkeypatch.setattr(R, "balance_of", lambda rpc, token, holder: 5)
    monkeypatch.setattr(R, "native_balance", lambda rpc, holder: 7)
    assert R.held("https://x", "0xAa", "0xV", "0xaa") == 12
    assert R.held("https://x", "0xBb", "0xV", "0xaa") == 5
    assert R.held("https://x", "0xAa", "0xV", None) == 5


def test_vault_v2_cctp_route_standard_and_fast():
    from app.onchain import wallet as W
    assert W.cctp_route(6) == W.evm.encode((6, "uint32"), (0, "uint256"), (2000, "uint32"))
    assert W.cctp_route(3, fast=True, max_fee=12) == W.evm.encode((3, "uint32"), (12, "uint256"), (1000, "uint32"))


def test_deposits_from_bitcoin_land_in_the_vault_through_1click(monkeypatch):
    from app.onchain import deposits as D
    monkeypatch.setenv("ONECLICK_API_KEY", "test-key")
    calls = []
    toks = [{"assetId": "nep141:btc.omft.near", "blockchain": "btc", "symbol": "BTC", "decimals": 8},
            {"assetId": "nep141:base-0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf.omft.near", "blockchain": "base",
             "symbol": "cbBTC", "contractAddress": "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf", "decimals": 8}]

    def http(method, path, body=None, auth=True):
        calls.append((method, path, body))
        if path == "/tokens":
            return toks
        return {"correlationId": "c1", "signature": "s", "quote": {"depositAddress": "bc1qdeposit", "amountIn": "100000",
                "amountOut": "99500", "minAmountOut": "98500", "deadline": "2026-12-17T22:00:00Z", "timeEstimate": 1200}}

    q = D.quote("bitcoin", "BTC", 100000, "base", "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf", "0x" + "ab" * 20,
                "bc1qrefund", http=http, now=0)
    assert q["deposit_address"] == "bc1qdeposit" and q["recipient"] == "0x" + "ab" * 20
    body = calls[-1][2]
    assert body["originAsset"] == "nep141:btc.omft.near" and body["recipient"] == "0x" + "ab" * 20
    assert body["recipientType"] == "DESTINATION_CHAIN" and body["refundTo"] == "bc1qrefund" and body["dry"] is False
    import pytest
    with pytest.raises(D.DepositError):
        D.quote("bitcoin", "BTC", 100000, "base", "0x" + "00" * 20, "0x" + "ab" * 20, "bc1q", http=http)   # not convertible
    with pytest.raises(D.DepositError):
        D.quote("litecoin", "LTC", 1, "base", "0x" + "00" * 20, "0x" + "ab" * 20, "x", http=http)


def test_deposits_need_tivas_key(monkeypatch):
    from app.onchain import deposits as D
    monkeypatch.delenv("ONECLICK_API_KEY", raising=False)
    import pytest
    with pytest.raises(D.DepositError):
        D._key()
