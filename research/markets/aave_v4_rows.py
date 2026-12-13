"""Aave V4 rows as Lombard lists them (checks units against the raw API). Prints AAVEV4ROW lines."""
import json
import sys

sys.path.insert(0, ".")
from app.onchain import defi  # noqa: E402

raw = defi._post(defi.AAVE_V4_GRAPHQL, defi.AAVE_V4_Q, {"chains": defi.AAVE_V4_CHAINS})
rs = raw.get("reserves") or []
print("AAVEV4ROW reserves", len(rs))
for r in rs[:2]:
    print("AAVEV4ROW raw", json.dumps(r)[:900])
rows = defi.aave_v4(post=lambda *a: raw)
print("AAVEV4ROW rows", len(rows))
for x in [r for r in rows if r["tokenized_stock"]][:10] + rows[:3]:
    print("AAVEV4ROW", json.dumps({k: x[k] for k in ("market", "chain", "collateral", "loan", "max_ltv", "borrow_apy", "available_usd", "borrowed_usd", "tokenized_stock")}))
