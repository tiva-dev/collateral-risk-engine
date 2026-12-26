"""Lombard's new risk signer, a key in Google's hardware (Cloud KMS), named in every test market by the owner.

    PRIVATE_KEY=... python3 infra/scripts/markets_signer.py <public key .pem> [--check]

Prints addresses only. A market that already names it is left alone; the keeper stays as it is."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, ".")
from app.onchain import evm, rpc
from app.onchain.deployments import DEPLOYMENTS
from app.onchain.kms_signer import evm_address_from_pem

SAY = "MARKETSSIGNER"


def main(pem: str, check: bool) -> int:
    new, bad = evm_address_from_pem(Path(pem).read_text()), 0
    key = 0 if check else evm.parse_private_key(os.environ["PRIVATE_KEY"])
    print(SAY, "the key in Cloud KMS is", new)
    for n, d in DEPLOYMENTS.items():
        if not d.get("test_network") or d.get("chain") == "solana" or d.get("superseded"):
            continue

        def read(sig: str, d: dict = d) -> str:  # type: ignore[type-arg]
            for i in range(4):
                try:
                    return evm.checksum("0x" + rpc.call(d["rpc"], d["market"], rpc.selector(sig))[-20:].hex())
                except (RuntimeError, OSError):
                    if i == 3:
                        raise
                    time.sleep(3)
            raise AssertionError("unreachable")
        try:
            now, keeper = read("riskSigner()"), read("keeper()")
            if now != new and not check:
                rpc.send(d["rpc"], d["chain_id"], key, d["market"], rpc.selector("setKeys(address,address)") + evm.encode((new, "address"), (keeper, "address")))
                for _ in range(40):
                    time.sleep(3)
                    if (now := read("riskSigner()")) == new:
                        break
            ok = now == new and read("keeper()") == keeper
            print(SAY, f"[{n}]", "names the KMS key" if ok else f"still names {now}", "| keeper", keeper, flush=True)
            bad += not ok
        except Exception as exc:  # noqa: BLE001 - the others still go on
            print(SAY, f"[{n}] failed: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
            bad += 1
    return bad


if __name__ == "__main__":
    sys.exit(1 if main(sys.argv[1], "--check" in sys.argv) else 0)
