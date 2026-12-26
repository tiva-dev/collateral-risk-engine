"""A private chain for rehearsals: anvil, the stored contracts put there by the real deploy script, and the keeper's own
loop (``keeper.tick``). Only three things are played: the market's prices, the clock, and the people. Nothing here touches
a real network, and every key is made for the run."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from app.onchain import alarms, deployments, evm, keeper, rpc
from app.onchain import quotes as Q

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
RPC = "https://rehearsal.invalid"
CHAIN_ID = 31337
START = {"BTC": 50_000.0, "ETH": 1_600.0, "TSLA": 400.0}
DECIMALS = {"BTC": 8, "ETH": 18, "TSLA": 18}


def available() -> bool:
    return bool(shutil.which("anvil") and shutil.which("forge") and (CONTRACTS / "lib/forge-std/src").is_dir())


class Chain:
    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.offset, self.down, self.log = 0.0, False, []  # type: float, bool, list[str]
        self._real = time.time
        self.names = ("owner", "signer", "keeper", "updater", "new_signer", "new_keeper", "new_updater", "thief")
        self.key = {n: secrets.randbits(250) + 1 for n in self.names}
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.proc = subprocess.Popen(["anvil", "--port", str(self.port), "--chain-id", str(CHAIN_ID), "--silent", "--gas-limit", "60000000"])
        self._patch(patch)
        for _ in range(100):
            try:
                rpc.request(RPC, "eth_chainId", [])
                break
            except OSError:
                time.sleep(0.1)
        for k in self.key.values():
            self.fund(evm.address_of(k))
        self.market_open()
        self.d = self._deploy()
        patch.setattr(keeper, "DEPLOYMENTS", {"rehearsal": self.d})

    # ---------------------------------------------------------------- the played parts

    def _patch(self, patch: pytest.MonkeyPatch) -> None:
        real_open = urllib.request.urlopen

        def urlopen(req: Any, timeout: float = 20, **kw: Any) -> Any:
            url = req if isinstance(req, str) else req.full_url
            if not url.startswith(RPC):
                raise urllib.error.URLError(f"the rehearsal reaches nothing outside: {url}")
            if self.down:
                raise urllib.error.URLError("connection refused")
            return real_open(urllib.request.Request(f"http://127.0.0.1:{self.port}", data=req.data, headers=dict(req.headers)), timeout=timeout)

        patch.setattr(urllib.request, "urlopen", urlopen)
        patch.setattr(time, "time", self.now)
        patch.setattr(Q, "live_coin", lambda sym, now: self.quote(sym))
        patch.setattr(Q, "last_trade", lambda sym, now: self.quote(sym))
        patch.setattr(Q, "second_source", lambda market, sym, now=None: self.prices.get(sym) if self.feed else None)
        patch.setenv("CRI_MARKETS_KEEPER_KEY", hex(self.key["keeper"]))
        patch.setenv("CRI_MARKETS_PRICE_KEY", hex(self.key["updater"]))
        patch.delenv("CRI_MARKETS_ROLE", raising=False)

    def now(self) -> float:
        return self._real() + self.offset

    def wait(self, seconds: float) -> None:
        rpc.request(RPC, "evm_increaseTime", [int(seconds)])
        rpc.request(RPC, "evm_mine", [])
        self.offset += int(seconds)

    def quote(self, sym: str) -> Q.Quote | None:
        return Q.Quote(self.prices[sym], self.now()) if self.feed and sym in self.prices else None

    def live(self) -> dict[str, Q.Quote]:
        """What the watcher's stream hands the keeper."""
        return {(s if s == "TSLA" else f"CRYPTO:{s}"): q for s in self.prices if (q := self.quote(s))}

    def market_open(self) -> None:
        self.prices, self.feed = dict(START), True

    # ---------------------------------------------------------------- deploy and send

    def _deploy(self) -> dict[str, Any]:
        env = {**os.environ, "PRIVATE_KEY": hex(self.key["owner"]), "KEEPER": self.at("keeper"), "PRICE_UPDATER": self.at("updater"),
               "RISK_SIGNER": self.at("signer"), "DEMO": "TSLA:1000000000000000000",
               "ASSETS": ",".join(f"{s}:{DECIMALS[s]}:{int(p * 1e6)}" for s, p in START.items())}
        solc = os.environ.get("REHEARSAL_SOLC")
        out = subprocess.run(["forge", "script", "script/DeployNetworkTestnet.s.sol", "--rpc-url", f"http://127.0.0.1:{self.port}",
                              "--broadcast", *(["--offline", "--use", solc] if solc else [])],
                             cwd=CONTRACTS, env=env, capture_output=True, text=True, timeout=1500, check=False)
        assert "ONCHAIN EXECUTION COMPLETE" in out.stdout, (out.stdout + out.stderr)[-3000:]
        rec: dict[str, Any] = {"key": "rehearsal", "label": "Rehearsal", "chain_id": CHAIN_ID, "rpc": RPC, "price_times": True}
        assets: dict[str, dict[str, Any]] = {}
        for what, addr in re.findall(r"MARKETSDEPLOY (.+?)\s+(0x[0-9a-fA-F]{40})\s*$", out.stdout, re.MULTILINE):
            p = what.split()
            if p[0] in ("asset", "oracle"):
                a = assets.setdefault(p[1], {"symbol": p[1]})
                a.update({"token": addr, "decimals": int(p[2])} if p[0] == "asset" else {"oracle": addr})
            else:
                rec[p[0]] = addr
        deployments.add_network({**rec, "assets": list(assets.values())})
        deployments.NETWORK_LABELS.pop("rehearsal")
        self.token = {s: a["token"] for s, a in assets.items()}
        self.oracle = {s: a["oracle"] for s, a in assets.items()}
        self.usd, self.market, self.factory = rec["tusd"], rec["market"], rec["factory"]
        return deployments.DEPLOYMENTS.pop("rehearsal")

    def at(self, who: str) -> str:
        return evm.address_of(self.key[who])

    def fund(self, addr: str) -> None:
        rpc.request(RPC, "anvil_setBalance", [addr, hex(10**21)])

    def send(self, who: str, to: str, sig: str, *args: Any) -> dict[str, Any]:
        data = subprocess.run(["cast", "calldata", sig, *(str(a) for a in args)], capture_output=True, text=True, check=True).stdout.strip()
        tx = rpc.send(RPC, CHAIN_ID, self.key[who], to, bytes.fromhex(data[2:]))
        assert self.mined(tx), f"{sig} failed"
        return {"tx": tx}

    def mined(self, tx: str) -> bool:
        for _ in range(200):
            if r := rpc.request(RPC, "eth_getTransactionReceipt", [tx]):
                return int(r["status"], 16) == 1
            time.sleep(0.02)
        raise AssertionError(f"{tx} was never mined")

    def refused(self, who: str, error: str, to: str, sig: str, *args: Any) -> None:
        with pytest.raises(rpc.Reverted) as e:
            self.send(who, to, sig, *args)
        assert rpc.selector(error).hex() in str(e.value) or error.split("(")[0] in str(e.value), str(e.value)

    def read(self, to: str, sig: str, *pairs: tuple[Any, str]) -> int:
        return int.from_bytes(rpc.call(RPC, to, rpc.selector(sig) + evm.encode(*pairs))[:32], "big")

    def read_time(self) -> int:
        return int(rpc.request(RPC, "eth_getBlockByNumber", ["latest", False])["timestamp"], 16)

    # ---------------------------------------------------------------- Lombard's borrowers and keeper

    def borrow(self, name: str, holds: dict[str, float], dollars: float, levels: tuple[int, int, int] = (7500, 8000, 6500),
               cap: int = 7200, signed_by: str = "signer") -> int:
        """A new customer: a vault with ``holds``, terms signed as the API signs them, and the loan paid out."""
        if name not in self.key:
            self.key[name] = secrets.randbits(250) + 1
            self.fund(self.at(name))
            self.send(name, self.factory, "create(address)", self.at(name))
            vault = rpc.vault_of(RPC, self.factory, self.at(name))
            for s, n in holds.items():
                self.send("owner", self.token[s], "transfer(address,uint256)", vault, int(n * 10 ** DECIMALS[s]))
        vault = rpc.vault_of(RPC, self.factory, self.at(name))
        assets, amounts = [self.token[s] for s in holds], [int(n * 10 ** DECIMALS[s]) for s, n in holds.items()]
        nonce, deadline, amount = secrets.randbits(60), int(self.now()) + 600, int(dollars * 1e6)
        ph = evm.portfolio_hash_vault(vault, assets, amounts)
        sig = self.sign(signed_by, evm.loan_terms_digest(CHAIN_ID, self.market, borrower=self.at(name), offer_id=0, portfolio=ph, amount=amount,
                                                         max_ltv_bps=cap, levels=levels, nonce=nonce, deadline=deadline, version=2))
        terms = f"({self.at(name)},0,0x{ph.hex()},{amount},{cap},({levels[0]},{levels[1]},{levels[2]}),{nonce},{deadline})"
        self.send(name, self.market, "borrow((address,uint64,bytes32,uint256,uint16,(uint16,uint16,uint16),uint64,uint64),bytes,address,address[],uint256[],address)",
                  terms, sig, vault, f"[{','.join(assets)}]", f"[{','.join(map(str, amounts))}]", self.at(name))
        return self.read(self.market, "loanCount()") - 1

    def sign(self, who: str, digest: bytes) -> str:
        s = evm.sign_digest(self.key[who], digest)
        return "0x" + (s.r.to_bytes(32, "big") + s.s.to_bytes(32, "big") + bytes([s.v])).hex()

    def set_levels(self, who: str, loan: int, levels: tuple[int, int, int], signed_by: str) -> None:
        nonce, deadline = secrets.randbits(60), int(self.now()) + 600
        sig = self.sign(signed_by, evm.level_update_digest(CHAIN_ID, self.market, loan_id=loan, levels=levels, nonce=nonce, deadline=deadline, version=2))
        self.send(who, self.market, "updateLevels(uint256,(uint16,uint16,uint16),uint64,uint64,bytes)", loan,
                  f"({levels[0]},{levels[1]},{levels[2]})", nonce, deadline, sig)

    def repay(self, name: str, loan: int, dollars: float) -> None:
        self.send("owner", self.usd, "mint(address,uint256)", self.at(name), int(dollars * 1e6))
        self.send(name, self.usd, "approve(address,uint256)", self.market, 2**256 - 1)
        self.send(name, self.market, "repay(uint256,uint256)", loan, int(dollars * 1e6))

    def loan(self, i: int) -> dict[str, Any]:
        return rpc.loan_state(RPC, self.market, i)

    def ltv(self, i: int) -> float:
        return self.read(self.market, "callLtvBps(uint256)", (i, "uint256")) / 10_000

    def price(self, sym: str) -> float:
        return self.read(self.oracle[sym], "latest()") * 10 ** DECIMALS[sym] / 1e36 / 1e6

    def price_time(self, sym: str) -> int:
        return keeper.oracle_price(RPC, self.oracle[sym])[1]

    def tick(self, loan: int | None = None) -> dict[str, Any]:
        """One pass of the keeper, as the watcher runs it. With ``loan``: only that loan's row, under ``row``."""
        ahead = 0.0 if self.down else self.read_time() + 2 - self.now()
        self.offset += max(0.0, ahead)                    # many transactions in a second push the chain's clock on
        out = keeper.tick(self.live())
        sent = [p["tx"] for p in out["pushed"]] + [r[f] for r in out["loans"] for f in ("margin_call_tx", "call_cleared_tx") if r.get(f)]
        sent += [r["sale"]["liquidate_tx"] for r in out["loans"] if (r.get("sale") or {}).get("liquidate_tx")]
        assert all(self.mined(t) for t in sent), as_json(out)
        return {**out, "row": next((r for r in out["loans"] if r["loan_id"] == loan), {})}

    def until(self, loan: int, field: str, passes: int = 3) -> dict[str, Any]:
        """Passes until the loan's row has ``field`` (a price sent in one pass may be mined after its loans were read)."""
        for _ in range(passes):
            if (out := self.tick(loan))["row"].get(field):
                return out
        raise AssertionError(f"no {field} in {passes} passes: {as_json(out)}")

    def note(self, line: str) -> None:
        self.log.append(line)
        print("REHEARSAL", line, flush=True)

    def fresh(self) -> None:
        """Between drills: every loan repaid by us, the market calm, the keeper just started."""
        for i in range(self.read(self.market, "loanCount()")):
            if self.loan(i)["open"]:
                self.send("owner", self.market, "writeOff(uint256)", i)
        self.market_open()
        self.down = False
        for s, p in START.items():
            self.send("owner", self.oracle[s], "set(uint256)", int(p * 1e6) * 10 ** (36 - DECIMALS[s]))
        for cache in (keeper._compared, keeper._done, keeper._wanted_now, Q._known, rpc._waiting, rpc._sent, alarms._since):
            cache.clear()

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(10)
        log = CONTRACTS / "broadcast/DeployNetworkTestnet.s.sol" / str(CHAIN_ID)
        shutil.rmtree(log, ignore_errors=True)


def as_json(x: Any) -> str:
    return json.dumps(x, default=str)[:600]
