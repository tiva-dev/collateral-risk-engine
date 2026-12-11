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
