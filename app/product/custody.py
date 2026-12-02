"""Collateral ownership, reservation and liens (F28, F29) behind a custodian adapter.

CRI does not hold assets and does not create legal liens. It records, per custody account
and instrument, the position the custodian confirms and the liens CRI-assessed loans hold
on it, and it refuses any reservation that would exceed the unencumbered quantity
(double pledging), atomically: the account is locked for the check-and-reserve.

``SimulatedCustodian`` is the only adapter in this environment and is labelled as such:
the first registration of an account/instrument opens the simulated custody position; a
later registration of the same account and instrument does not create more shares. A real
adapter (custodian API: ownership, pledge/control status, settlement and release
acknowledgements) is an external prerequisite; nothing here claims an enforceable lien.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

ADAPTER = "simulated-custodian-v1 (sandbox; no legal lien)"
EPS = 1e-9


def account_for(portfolio: dict[str, Any]) -> str:
    return str(portfolio.get("custody_account") or f"SIM:{portfolio['borrower_ref']}")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def register(conn: Any, tenant: str, account: str, holdings: list[dict[str, Any]]) -> None:
    for h in holdings:
        if conn.fetchone("SELECT 1 AS x FROM product_custody_positions WHERE tenant_id=%s AND custody_account=%s "
                         "AND symbol=%s", (tenant, account, h["symbol"])) is None:
            conn.execute("INSERT INTO product_custody_positions (tenant_id, custody_account, symbol, quantity, "
                         "adapter, verified_at) VALUES (%s,%s,%s,%s,%s,%s)",
                         (tenant, account, h["symbol"], float(h["quantity"]), ADAPTER, _now()))


def available(conn: Any, tenant: str, account: str, symbol: str, exclude_loan: str | None = None) -> float:
    pos = conn.fetchone("SELECT quantity FROM product_custody_positions WHERE tenant_id=%s AND custody_account=%s AND "
                        "symbol=%s", (tenant, account, symbol))
    liens = conn.fetchone("SELECT COALESCE(SUM(quantity),0) AS q FROM product_collateral_liens WHERE tenant_id=%s AND "
                          "custody_account=%s AND symbol=%s AND status IN ('reserved','pledged') AND loan_id<>%s",
                          (tenant, account, symbol, exclude_loan or ""))
    return float(pos["quantity"] if pos else 0.0) - float(liens["q"] if liens else 0.0)


def reserve(conn: Any, tenant: str, account: str, holdings: list[dict[str, Any]], loan_id: str) -> list[str]:
    """Atomically reserve ``holdings`` for ``loan_id``. Raises ValueError naming the
    instrument when the unencumbered quantity is insufficient (double pledging)."""
    conn.advisory_lock(f"custody:{tenant}:{account}")
    for h in holdings:
        free = available(conn, tenant, account, h["symbol"], exclude_loan=loan_id)
        if float(h["quantity"]) > free + EPS:
            pos = conn.fetchone("SELECT quantity FROM product_custody_positions WHERE tenant_id=%s AND "
                                "custody_account=%s AND symbol=%s", (tenant, account, h["symbol"]))
            held = float(pos["quantity"]) if pos else 0.0
            why = ("the rest is pledged to another loan" if held + EPS >= float(h["quantity"])
                   else f"the custodian confirms only {held:,.4f} held, of which the rest is pledged to other loans"
                   if held - free > EPS else f"the custodian confirms only {held:,.4f} held")
            raise ValueError(f"{h['symbol']}: {float(h['quantity']):,.4f} requested but only {max(free, 0.0):,.4f} "
                             f"unencumbered in custody account {account} ({why})")
    conn.execute("UPDATE product_collateral_liens SET status='released', released_at=%s WHERE tenant_id=%s AND "
                 "loan_id=%s AND status IN ('reserved','pledged')", (_now(), tenant, loan_id))
    ids = []
    for h in holdings:
        lid = "lien_" + uuid.uuid4().hex[:16]
        conn.execute("INSERT INTO product_collateral_liens (tenant_id, lien_id, custody_account, symbol, quantity, "
                     "loan_id, status, adapter, created_at) VALUES (%s,%s,%s,%s,%s,%s,'reserved',%s,%s)",
                     (tenant, lid, account, h["symbol"], float(h["quantity"]), loan_id, ADAPTER, _now()))
        ids.append(lid)
    return ids


def set_status(conn: Any, tenant: str, loan_id: str, status: str) -> None:
    released = _now() if status == "released" else None
    conn.execute("UPDATE product_collateral_liens SET status=%s, released_at=COALESCE(%s, released_at) WHERE "
                 "tenant_id=%s AND loan_id=%s AND status IN ('reserved','pledged')", (status, released, tenant, loan_id))


def sync_after_change(conn: Any, tenant: str, account: str, loan_id: str | None, old: list[dict[str, Any]],
                      new: list[dict[str, Any]], sold: bool) -> None:
    """Holdings changed (an execution, an addition, a withdrawal): sold or withdrawn shares
    leave the custody position (sales) or the lien (withdrawals); the loan's liens follow
    the new pledged quantities."""
    o = {h["symbol"]: float(h["quantity"]) for h in old}
    n = {h["symbol"]: float(h["quantity"]) for h in new}
    for s_ in set(o) | set(n):
        d = n.get(s_, 0.0) - o.get(s_, 0.0)
        if abs(d) <= EPS:
            continue
        exists = conn.fetchone("SELECT 1 AS x FROM product_custody_positions WHERE tenant_id=%s AND custody_account=%s "
                               "AND symbol=%s", (tenant, account, s_)) is not None
        if sold and exists:
            # Traded through the account (a sale, or a purchase inside a pledged account):
            # the custody position itself changes.
            conn.execute("UPDATE product_custody_positions SET quantity=quantity+%s, verified_at=%s WHERE tenant_id=%s "
                         "AND custody_account=%s AND symbol=%s", (d, _now(), tenant, account, s_))
        elif d > 0:
            register(conn, tenant, account, [{"symbol": s_, "quantity": n[s_]}])
    if not loan_id:
        for s_ in set(o) | set(n):
            if available(conn, tenant, account, s_) < -EPS:
                raise ValueError(f"{s_}: the change would leave fewer shares in custody account {account} than are "
                                 "pledged to loans")
    if loan_id:
        st = conn.fetchone("SELECT status FROM product_collateral_liens WHERE tenant_id=%s AND loan_id=%s AND status IN "
                           "('reserved','pledged') LIMIT 1", (tenant, loan_id))
        status = st["status"] if st else "pledged"
        reserve(conn, tenant, account, [{"symbol": k, "quantity": v} for k, v in n.items() if v > EPS], loan_id)
        set_status(conn, tenant, loan_id, status)


def move_position(conn: Any, tenant: str, src: str, dst: str, holdings: list[dict[str, Any]]) -> None:
    """A transfer between custody accounts (simulated): the quantities leave ``src`` and
    enter ``dst``. Only unencumbered quantities can leave (the caller has already released
    the source loan's lien on them)."""
    if src == dst:
        return
    conn.advisory_lock(f"custody:{tenant}:{src}")
    for h in holdings:
        q = float(h["quantity"])
        if q > available(conn, tenant, src, h["symbol"]) + EPS:
            raise ValueError(f"{h['symbol']}: {q:,.4f} is not unencumbered in custody account {src}")
        conn.execute("UPDATE product_custody_positions SET quantity=quantity-%s, verified_at=%s WHERE tenant_id=%s AND "
                     "custody_account=%s AND symbol=%s", (q, _now(), tenant, src, h["symbol"]))
        if conn.fetchone("SELECT 1 AS x FROM product_custody_positions WHERE tenant_id=%s AND custody_account=%s AND "
                         "symbol=%s", (tenant, dst, h["symbol"])) is None:
            register(conn, tenant, dst, [{"symbol": h["symbol"], "quantity": q}])
        else:
            conn.execute("UPDATE product_custody_positions SET quantity=quantity+%s, verified_at=%s WHERE tenant_id=%s "
                         "AND custody_account=%s AND symbol=%s", (q, _now(), tenant, dst, h["symbol"]))


def liens(conn: Any, tenant: str, loan_id: str) -> list[dict[str, Any]]:
    return conn.fetchall("SELECT lien_id, custody_account, symbol, quantity, status, adapter, created_at, released_at "
                         "FROM product_collateral_liens WHERE tenant_id=%s AND loan_id=%s ORDER BY created_at",
                         (tenant, loan_id))
