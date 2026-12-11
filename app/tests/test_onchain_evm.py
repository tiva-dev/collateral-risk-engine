"""app.onchain.evm against published vectors: Keccak-256, Ethereum addresses and the EIP-712
specification's own example (Mail from Cow to Bob, signed with keccak256("cow"))."""
from app.onchain import evm


def test_keccak256_vectors():
    assert evm.keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert evm.keccak256(b"abc").hex() == "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"
    assert evm.keccak256(b"a" * 136).hex() != evm.keccak256(b"a" * 135).hex()     # padding across a block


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
