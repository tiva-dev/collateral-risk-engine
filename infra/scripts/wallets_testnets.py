"""Tiva's wallet hub on the test networks (wallets/script/DeployWallets.s.sol), from the wallets workflow.

    PRIVATE_KEY=... TENANT=... python3 infra/scripts/wallets_testnets.py <network> ...

For each: enough test coins or it is left alone; the hub, opened with its roles; gas for the operator; and the record the
service needs (app/wallets/networks/<network>.json), printed as WALLETRECORD. Run again, it goes on where it stopped."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, ".")
from app.onchain import evm, rpc
from app.wallets import chain as C

SAY = "WALLETSNET"
REG = json.loads(Path("infra/markets/testnets.json").read_text())
CFG = json.loads(Path("infra/wallets/testnets.json").read_text())
COINS = {"ETH": "ETH", "POL": "POL", "AVAX": "AVAX", "BNB": "BNB", "MON": "MON", "XPL": "XPL", "OKB": "OKB"}      # a gas coin that isn't a dollar


def code(url: str, a: str) -> bool:
    return str(rpc.request(url, "eth_getCode", [a, "latest"])) not in ("0x", "")


def text(url: str, to: str, sig: str) -> int:
    return int.from_bytes(rpc.call(url, to, rpc.selector(sig))[:32], "big")


def one(n: str, key: int, tenant: str) -> None:
    d, w, roles = REG[n], CFG["networks"][n], CFG["roles"]
    url = next((u for u in [d["rpc"], *(d.get("rpc_fallbacks") or [])] if _is(u, d["chain_id"])), None)
    if not url:
        raise RuntimeError("no rpc answers for this chain")
    me = evm.address_of(key)
    have = rpc.native_balance(url, me)
    began = int(rpc.request(url, "eth_blockNumber", []), 16)
    print(SAY, f"[{n}] deployer has {have / 1e18:.6f} {d['gas']}", flush=True)
    env = {**os.environ, "CHAIN_ID": str(d["chain_id"]), "MASTER_REF": "0x" + C.onchain_ref(tenant, "master").hex(),
           "OPERATOR": roles["operator"], "SPARE_OPERATOR": roles["spare_operator"], "PRICE_SIGNER": roles["price_signer"],
           "SPARE_PRICE_SIGNER": roles["spare_price_signer"], "GUARDIAN": roles["guardian"]}
    if d.get("cctp_usdc"):
        if text(url, d["cctp_usdc"], "decimals()") != 6:
            raise RuntimeError("Circle's USDC has other decimals")
        env["USDC"] = d["cctp_usdc"]
    wrapped = w.get("wrapped_native")
    if wrapped:
        if text(url, wrapped, "decimals()") != 18:
            raise RuntimeError("the wrapped coin has other decimals")
        env["WRAPPED_NATIVE"] = wrapped
    router = w.get("router")
    if router:                                               # router and quoter must be of one and the same exchange
        try:
            same = text(url, router, "factory()") == text(url, w["quoter"], "factory()") != 0 and text(url, router, "WETH9()") == int(wrapped, 16)
        except (RuntimeError, OSError) as exc:
            same = False
            print(SAY, f"[{n}] router: {str(exc)[:120]}")
        if same:
            env["ROUTER"] = router
        else:
            router = None
            print(SAY, f"[{n}] the swap router doesn't check out: without it")
    price = [] if not d.get("gas_price_gwei") else ["--legacy", "--with-gas-price", f"{d['gas_price_gwei']}gwei"]
    if d.get("fork_lag"):
        price += ["--fork-block-number", str(int(rpc.request(url, "eth_blockNumber", []), 16) - int(d["fork_lag"]))]
    forge = ["forge", "script", "script/DeployWallets.s.sol", "--rpc-url", url, *price]
    sim = subprocess.run(forge, cwd="wallets", env=env, capture_output=True, text=True, timeout=900, check=False)
    need = re.search(r"Estimated amount required: ([0-9.]+)", sim.stdout)
    print(SAY, f"[{n}] needs about {need.group(1) if need else '0'} {d['gas']}", flush=True)
    if sim.returncode:
        raise RuntimeError("the dry run failed: " + (sim.stdout + sim.stderr)[-500:])
    if need and float(need.group(1)) * 1.1 * 1e18 > have:
        print(SAY, f"[{n}] not enough test coins; left alone", flush=True)
        return
    how = ["--skip-simulation", "--gas-estimate-multiplier", "115", "--timeout", "1800"] if d.get("network_gas") else ["--gas-estimate-multiplier", str(d.get("gas_multiplier") or 130)]
    out = subprocess.run([*forge, *how, "--broadcast", "--slow"], cwd="wallets", env=env, capture_output=True, text=True, timeout=3600, check=False)
    got = dict(re.findall(r"WALLETSDEPLOY (\w+) (\S+)", out.stdout))
    if out.returncode or "hub" not in got or not code(url, got["hub"]) or text(url, got["hub"], "opened()") != 1:
        raise RuntimeError("not finished: " + (out.stdout + out.stderr)[-700:])
    gas = int(float(w["operator_gas"]) * 1e18)
    if rpc.native_balance(url, roles["operator"]) < gas // 2 and rpc.native_balance(url, me) > gas * 2:
        gp = ["--legacy", *(["--gas-price", f"{d['gas_price_gwei']}gwei"] if d.get("gas_price_gwei") else [])]
        subprocess.run(["cast", "send", roles["operator"], "--value", str(gas), "--rpc-url", url, *gp, "--private-key", os.environ["PRIVATE_KEY"]],
                       capture_output=True, text=True, timeout=300, check=False)
    tokens: list[dict[str, Any]] = [{"symbol": "USDC", "token": got["usdc"], "decimals": 6, "least": 1_000_000}]
    if d["gas"] in COINS and wrapped:
        tokens.append({"symbol": d["gas"], "token": C.NATIVE, "decimals": 18, "least": 10**15, "price": COINS[d["gas"]]})
    record = {"rpc": d["rpc"], "chain_id": d["chain_id"], "test_network": True, "label": d["label"], "explorer": d["explorer"], "hub": got["hub"], "usdc": got["usdc"],
              "usdc_decimals": 6, "wrapped_native": wrapped or C.NATIVE, "master": got["master"], "connected": got["connected"],
              "start_block": began, "tokens": tokens,
              **({"sell": {"adapter": got["adapter"], "router": router, "quoter": w["quoter"]}} if router and got.get("adapter") else {})}
    print(SAY, f"[{n}] open; the operator has {rpc.native_balance(url, roles['operator']) / 1e18:.6f} {d['gas']}, the deployer {rpc.native_balance(url, me) / 1e18:.6f}")
    print("WALLETRECORD", n, json.dumps(record), flush=True)


def _is(url: str, chain_id: int) -> bool:
    try:
        return int(rpc.request(url, "eth_chainId", []), 16) == chain_id
    except (RuntimeError, OSError):
        return False


if __name__ == "__main__":
    if not all(CFG["roles"].values()):
        raise SystemExit("infra/wallets/testnets.json doesn't name every role yet")
    k, bad = evm.parse_private_key(os.environ["PRIVATE_KEY"]), 0
    for name in sys.argv[1:]:
        try:
            one(name, k, os.environ["TENANT"])
        except Exception as exc:  # noqa: BLE001 - the others still go on
            bad += 1
            print(SAY, f"[{name}] failed: {type(exc).__name__}: {str(exc)[:700]}", flush=True)
    sys.exit(1 if bad else 0)
