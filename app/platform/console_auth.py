"""Google sign-in for the Control Centre (staff only).

Flow (OpenID Connect, ``response_type=id_token``, ``response_mode=form_post``; no client
secret and no third-party script on the page):

1. ``GET /console/auth/start`` sets a short-lived, HttpOnly cookie holding a random
   ``state`` and ``nonce`` and redirects to Google.
2. Google posts the signed ID token to ``POST /console/auth/callback``. The platform checks
   the state, then the token: RS256 signature against Google's published keys, issuer,
   audience (this client), expiry, nonce, a verified email, and the email on the allow list
   (``CRI_CONSOLE_ALLOWED_EMAILS``). The consent screen is "Internal", so only accounts of
   the organisation's Google Workspace can sign in at all.
3. A server-side session is created (random id; only its SHA-256 is stored) and set as an
   HttpOnly, Secure, SameSite=Strict cookie for ``CRI_CONSOLE_SESSION_HOURS`` (default 8).
4. Requests from the console carry the cookie instead of an API key. A mutating request
   must also carry ``X-CRI-Console: 1`` (cross-site forms cannot set it), on top of
   SameSite=Strict.

Each allowed person gets their own identity record: an internal-tenant admin key row whose
secret is never generated (its hash is random), so it cannot be used as an API key and
every action is attributable to that person. ``POST /console/auth/logout`` ends the
session. API keys remain for machine-to-machine integrations only.

Lombard (the client product) uses the same Google flow and the same registered callback for
institution staff. ``GET /console/auth/start?app=lombard`` marks the flow; on the callback the
verified email must belong to an active **member** of an institution (``product_members``,
added by a Tiva administrator), not to the staff allow list. The member gets an identity key in
their institution's tenant (no secret; ``person_id = google:<email>`` so four-eyes counts people)
whose access (viewer, operator or approver) follows the membership, and a separate
``lombard_session`` cookie. Lombard's requests carry ``X-Lombard: 1`` (cross-site forms cannot
set it) on top of SameSite=Strict. Removing a member revokes the identity and its sessions.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

try:  # route annotations are resolved from this module's globals (``from __future__ import annotations``)
    from fastapi import Request
except ImportError:  # pragma: no cover - fastapi is a runtime dependency of the API service
    Request = Any  # type: ignore[misc,assignment]

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_CERTS = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
SESSION_COOKIE = "cri_session"
LOMBARD_COOKIE = "lombard_session"
FLOW_COOKIE = "cri_oidc"
FLOW_APP_COOKIE = "cri_oidc_app"
ACCESS = ("viewer", "operator", "approver")

M12 = """
CREATE TABLE IF NOT EXISTS console_identities (
  email TEXT PRIMARY KEY,
  key_id TEXT NOT NULL REFERENCES api_keys(key_id),
  created_at {TS} NOT NULL
);
CREATE TABLE IF NOT EXISTS console_sessions (
  session_hash TEXT PRIMARY KEY,
  email TEXT NOT NULL,
  key_id TEXT NOT NULL REFERENCES api_keys(key_id),
  created_at {TS} NOT NULL,
  expires_at {TS} NOT NULL,
  revoked_at {TS}
);
"""


M19 = """
CREATE TABLE IF NOT EXISTS product_members (
  email TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  display_name TEXT NOT NULL,
  access TEXT NOT NULL CHECK (access IN ('viewer','operator','approver')),
  key_id TEXT REFERENCES api_keys(key_id),
  status TEXT NOT NULL CHECK (status IN ('active','removed')),
  added_by TEXT NOT NULL,
  created_at {TS} NOT NULL,
  updated_at {TS} NOT NULL,
  last_signin_at {TS}
);
CREATE INDEX IF NOT EXISTS product_members_tenant ON product_members (tenant_id);
"""


M20 = """
CREATE TABLE IF NOT EXISTS product_member_invitations (
  invitation_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  email TEXT NOT NULL,
  display_name TEXT NOT NULL,
  access TEXT NOT NULL CHECK (access IN ('viewer','operator','approver')),
  status TEXT NOT NULL CHECK (status IN ('pending','confirmed','cancelled')),
  invited_by TEXT NOT NULL,
  invited_by_person TEXT,
  decided_by TEXT,
  created_at {TS} NOT NULL,
  decided_at {TS}
);
CREATE INDEX IF NOT EXISTS product_member_invitations_tenant ON product_member_invitations (tenant_id, status);
"""


def invitations_rls() -> str:
    return members_rls().replace("product_members", "product_member_invitations")


def members_rls() -> str:
    return ("ALTER TABLE product_members ENABLE ROW LEVEL SECURITY;\n"
            "DROP POLICY IF EXISTS tenant_isolation ON product_members;\n"
            "CREATE POLICY tenant_isolation ON product_members USING ("
            "current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true)) "
            "WITH CHECK (current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true));")


@dataclass
class ConsoleAuthSettings:
    client_id: str = field(default_factory=lambda: os.environ.get("CRI_CONSOLE_GOOGLE_CLIENT_ID", "").strip())
    allowed: frozenset[str] = field(default_factory=lambda: frozenset(
        e.strip().lower() for e in os.environ.get("CRI_CONSOLE_ALLOWED_EMAILS", "").split(",") if e.strip()))
    session_hours: float = field(default_factory=lambda: float(os.environ.get("CRI_CONSOLE_SESSION_HOURS", "8")))

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.allowed)

    @property
    def lombard_enabled(self) -> bool:
        return bool(self.client_id)


class AuthError(Exception):
    pass


def _b64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class _Keys:
    """Google's signing keys, cached for the response's max-age (at most 6 hours)."""

    def __init__(self) -> None:
        self._keys: dict[str, Any] = {}
        self._until = 0.0
        self._lock = threading.Lock()

    def get(self, kid: str, fetch: Any = None) -> Any:
        with self._lock:
            if kid not in self._keys or time.time() > self._until:
                self._refresh(fetch)
            if kid not in self._keys:
                raise AuthError("unknown signing key")
            return self._keys[kid]

    def _refresh(self, fetch: Any) -> None:
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
        if fetch is None:
            import httpx
            r = httpx.get(GOOGLE_CERTS, timeout=10)
            r.raise_for_status()
            jwks, cc = r.json(), r.headers.get("cache-control", "")
        else:
            jwks, cc = fetch()
        age = next((int(p.split("=")[1]) for p in cc.split(",") if p.strip().startswith("max-age=")), 3600)
        keys = {}
        for k in jwks.get("keys", []):
            if k.get("kty") == "RSA":
                keys[k["kid"]] = RSAPublicNumbers(int.from_bytes(_b64url(k["e"]), "big"),
                                                  int.from_bytes(_b64url(k["n"]), "big")).public_key()
        self._keys, self._until = keys, time.time() + min(age, 6 * 3600)


KEYS = _Keys()


def verify_id_token(token: str, client_id: str, nonce: str, allowed: frozenset[str] | None, now: float | None = None,
                    keys: Any = None) -> dict[str, Any]:
    """``allowed=None``: any verified email (Lombard checks institution membership instead)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    try:
        h_b64, p_b64, s_b64 = token.split(".")
        header, claims = json.loads(_b64url(h_b64)), json.loads(_b64url(p_b64))
    except Exception as exc:
        raise AuthError("malformed token") from exc
    if header.get("alg") != "RS256":
        raise AuthError("unexpected algorithm")
    key = (keys or KEYS).get(header.get("kid", ""))
    try:
        key.verify(_b64url(s_b64), f"{h_b64}.{p_b64}".encode(), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise AuthError("bad signature") from exc
    now = time.time() if now is None else now
    if claims.get("iss") not in ISSUERS:
        raise AuthError("wrong issuer")
    if claims.get("aud") != client_id:
        raise AuthError("wrong audience")
    if not (float(claims.get("exp", 0)) > now - 60 and float(claims.get("iat", 0)) < now + 300):
        raise AuthError("expired token")
    if not nonce or not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise AuthError("nonce mismatch")
    email = str(claims.get("email", "")).lower()
    if claims.get("email_verified") is not True:
        raise AuthError("the Google account's email is not verified")
    if allowed is not None and email not in allowed:
        raise AuthError("this Google account is not allowed to use the Control Centre")
    return claims


def start_url(cfg: ConsoleAuthSettings, redirect_uri: str) -> tuple[str, str]:
    """Returns (Google URL, flow cookie value)."""
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    url = GOOGLE_AUTH + "?" + urlencode({
        "client_id": cfg.client_id, "response_type": "id_token", "response_mode": "form_post",
        "scope": "openid email", "redirect_uri": redirect_uri, "state": state, "nonce": nonce,
        "prompt": "select_account"})
    return url, f"{state}.{nonce}"


def _identity(conn: Any, email: str) -> str:
    row = conn.fetchone("SELECT key_id FROM console_identities WHERE email=%s", (email,))
    if row:
        return str(row["key_id"])
    key_id = "key_" + uuid.uuid4().hex[:16]
    now = datetime.now(UTC).isoformat()
    # The key row has a random hash and no secret: it identifies the person, never authenticates.
    conn.execute("INSERT INTO api_keys (key_id, tenant_id, key_hash, role, label, created_at, person_id) "
                 "VALUES (%s,'tiva',%s,'admin',%s,%s,%s)",
                 (key_id, "console-identity:" + secrets.token_hex(32), f"console:{email}", now, f"google:{email}"))
    conn.execute("INSERT INTO console_identities (email, key_id, created_at) VALUES (%s,%s,%s)", (email, key_id, now))
    return key_id


# ------------------------------------------------------------------ institution members (Lombard)

_EMAIL = __import__("re").compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")


class MemberError(ValueError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _apply_access(conn: Any, tenant_id: str, key_id: str, access: str, actor: str) -> None:
    """Viewers hold a read-only identity; operators and approvers a client identity; approvers
    also hold the explicit approver product role (never implied by a key role)."""
    conn.execute("UPDATE api_keys SET role=%s WHERE key_id=%s AND tenant_id=%s",
                 ("readonly" if access == "viewer" else "client", key_id, tenant_id))
    if access == "approver":
        conn.execute("INSERT INTO product_key_roles (tenant_id, key_id, product_role, granted_by, granted_at) "
                     "VALUES (%s,%s,'approver',%s,%s) ON CONFLICT (tenant_id, key_id, product_role) DO NOTHING",
                     (tenant_id, key_id, actor, _now()))
    else:
        conn.execute("DELETE FROM product_key_roles WHERE tenant_id=%s AND key_id=%s AND product_role='approver'",
                     (tenant_id, key_id))


def add_member(conn: Any, tenant_id: str, email: str, display_name: str, access: str, actor: str) -> dict[str, Any]:
    from app.platform.audit import append_audit
    email = (email or "").strip().lower()
    name = (display_name or "").strip()
    if not _EMAIL.match(email):
        raise MemberError("a valid email address is required")
    if not 1 <= len(name) <= 120:
        raise MemberError("a display name (1-120 characters) is required")
    if access not in ACCESS:
        raise MemberError(f"access must be one of {list(ACCESS)}")
    t = conn.fetchone("SELECT kind, status FROM tenants WHERE tenant_id=%s", (tenant_id,))
    if t is None:
        raise MemberError("institution not found")
    if t["kind"] == "internal":
        raise MemberError("Tiva staff use the Control Centre; members belong to an institution")
    cur = conn.fetchone("SELECT tenant_id, key_id, status FROM product_members WHERE email=%s", (email,))
    now = _now()
    if cur and cur["status"] == "active" and cur["tenant_id"] != tenant_id:
        raise MemberError("this person is already a member of another institution")
    if cur is None:
        conn.execute("INSERT INTO product_members (email, tenant_id, display_name, access, key_id, status, added_by, "
                     "created_at, updated_at) VALUES (%s,%s,%s,%s,NULL,'active',%s,%s,%s)",
                     (email, tenant_id, name, access, actor, now, now))
    else:
        reuse = cur["status"] == "active" and cur["tenant_id"] == tenant_id
        conn.execute("UPDATE product_members SET tenant_id=%s, display_name=%s, access=%s, status='active', "
                     "key_id=%s, updated_at=%s WHERE email=%s",
                     (tenant_id, name, access, cur["key_id"] if reuse else None, now, email))
        if reuse and cur["key_id"]:
            _apply_access(conn, tenant_id, cur["key_id"], access, actor)
    append_audit("member_added", {"tenant_id": tenant_id, "email": email, "access": access}, tenant_id=tenant_id,
                 actor=actor)
    return member(conn, email) or {}


def remove_member(conn: Any, tenant_id: str, email: str, actor: str) -> dict[str, Any]:
    from app.platform.audit import append_audit
    email = (email or "").strip().lower()
    cur = conn.fetchone("SELECT key_id FROM product_members WHERE email=%s AND tenant_id=%s AND status='active'",
                        (email, tenant_id))
    if cur is None:
        raise MemberError("active member not found")
    now = _now()
    conn.execute("UPDATE product_members SET status='removed', updated_at=%s WHERE email=%s", (now, email))
    if cur["key_id"]:
        conn.execute("UPDATE api_keys SET revoked_at=%s WHERE key_id=%s AND revoked_at IS NULL", (now, cur["key_id"]))
        conn.execute("UPDATE console_sessions SET revoked_at=%s WHERE key_id=%s AND revoked_at IS NULL",
                     (now, cur["key_id"]))
    append_audit("member_removed", {"tenant_id": tenant_id, "email": email}, tenant_id=tenant_id, actor=actor)
    return {"email": email, "status": "removed"}


# Institution self-service (four-eyes): an approver invites, a different person confirms. A
# person cannot add a second approver alone, so four-eyes on sales cannot be bypassed.

def invite(conn: Any, tenant_id: str, email: str, display_name: str, access: str, actor: str,
           person: str | None) -> dict[str, Any]:
    from app.platform.audit import append_audit
    email = (email or "").strip().lower()
    if not _EMAIL.match(email):
        raise MemberError("a valid email address is required")
    if not 1 <= len((display_name or "").strip()) <= 120:
        raise MemberError("a display name (1-120 characters) is required")
    if access not in ACCESS:
        raise MemberError(f"access must be one of {list(ACCESS)}")
    if not person:
        raise MemberError("inviting people needs a sign-in bound to a person")
    cur = conn.fetchone("SELECT tenant_id, status FROM product_members WHERE email=%s", (email,))
    if cur and cur["status"] == "active" and cur["tenant_id"] != tenant_id:
        raise MemberError("this person is already a member of another institution")
    if conn.fetchone("SELECT 1 AS x FROM product_member_invitations WHERE tenant_id=%s AND email=%s AND status='pending'",
                     (tenant_id, email)):
        raise MemberError("an invitation for this person is already waiting for confirmation")
    iid = "inv_" + uuid.uuid4().hex[:16]
    conn.execute("INSERT INTO product_member_invitations (invitation_id, tenant_id, email, display_name, access, status, "
                 "invited_by, invited_by_person, created_at) VALUES (%s,%s,%s,%s,%s,'pending',%s,%s,%s)",
                 (iid, tenant_id, email, display_name.strip(), access, actor, person, _now()))
    append_audit("member_invited", {"invitation_id": iid, "email": email, "access": access}, tenant_id=tenant_id,
                 actor=actor)
    return {"invitation_id": iid, "email": email, "display_name": display_name.strip(), "access": access,
            "status": "pending"}


def decide_invitation(conn: Any, tenant_id: str, invitation_id: str, confirm: bool, actor: str,
                      person: str | None) -> dict[str, Any]:
    from app.platform.audit import append_audit
    r = conn.fetchone("SELECT * FROM product_member_invitations WHERE tenant_id=%s AND invitation_id=%s",
                      (tenant_id, invitation_id))
    if r is None or r["status"] != "pending":
        raise MemberError("pending invitation not found")
    if confirm:
        if not person:
            raise MemberError("confirming needs a sign-in bound to a person")
        if person == r["invited_by_person"]:
            raise MemberError("four-eyes: the person who invited cannot confirm; a different approver is required")
        if person == f"google:{r['email']}":
            raise MemberError("four-eyes: a person cannot confirm their own invitation")
        add_member(conn, tenant_id, r["email"], r["display_name"], r["access"], actor)
    conn.execute("UPDATE product_member_invitations SET status=%s, decided_by=%s, decided_at=%s WHERE invitation_id=%s",
                 ("confirmed" if confirm else "cancelled", actor, _now(), invitation_id))
    append_audit("member_invitation_" + ("confirmed" if confirm else "cancelled"),
                 {"invitation_id": invitation_id, "email": r["email"]}, tenant_id=tenant_id, actor=actor)
    return {"invitation_id": invitation_id, "status": "confirmed" if confirm else "cancelled"}


def list_invitations(conn: Any, tenant_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.fetchall(
        "SELECT invitation_id, email, display_name, access, status, invited_by, invited_by_person, created_at "
        "FROM product_member_invitations WHERE tenant_id=%s AND status='pending' ORDER BY created_at", (tenant_id,))]


def member(conn: Any, email: str) -> dict[str, Any] | None:
    r = conn.fetchone("SELECT email, tenant_id, display_name, access, key_id, status, added_by, created_at, "
                      "updated_at, last_signin_at FROM product_members WHERE email=%s", (email,))
    return dict(r) if r else None


def list_members(conn: Any, tenant_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.fetchall(
        "SELECT email, display_name, access, status, key_id, added_by, created_at, last_signin_at FROM product_members "
        "WHERE tenant_id=%s ORDER BY status, display_name", (tenant_id,))]


def member_for_key(conn: Any, tenant_id: str, key_id: str) -> dict[str, Any] | None:
    r = conn.fetchone("SELECT email, display_name, access FROM product_members WHERE tenant_id=%s AND key_id=%s "
                      "AND status='active'", (tenant_id, key_id))
    return dict(r) if r else None


def _member_identity(conn: Any, email: str) -> str:
    m = conn.fetchone("SELECT tenant_id, access, key_id FROM product_members WHERE email=%s AND status='active'",
                      (email,))
    if m is None:
        raise AuthError("this Google account is not a member of any institution on Lombard")
    t = conn.fetchone("SELECT status FROM tenants WHERE tenant_id=%s", (m["tenant_id"],))
    if t is None or t["status"] != "active":
        raise AuthError("this institution is not active")
    key_id = m["key_id"]
    if key_id:
        k = conn.fetchone("SELECT revoked_at FROM api_keys WHERE key_id=%s", (key_id,))
        if k is None or k["revoked_at"] is not None:
            key_id = None
    if not key_id:
        key_id = "key_" + uuid.uuid4().hex[:16]
        conn.execute("INSERT INTO api_keys (key_id, tenant_id, key_hash, role, label, created_at, person_id) "
                     "VALUES (%s,%s,%s,'readonly',%s,%s,%s)",
                     (key_id, m["tenant_id"], "member-identity:" + secrets.token_hex(32), f"lombard:{email}", _now(),
                      f"google:{email}"))
        conn.execute("UPDATE product_members SET key_id=%s WHERE email=%s", (key_id, email))
    _apply_access(conn, m["tenant_id"], key_id, m["access"], "lombard-signin")
    conn.execute("UPDATE product_members SET last_signin_at=%s WHERE email=%s", (_now(), email))
    return str(key_id)


def create_member_session(db: Any, email: str, hours: float) -> tuple[str, str]:
    """Returns (raw session id, tenant_id). Raises AuthError if the email is not an active member."""
    raw = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    with db.transaction("*") as conn:
        key_id = _member_identity(conn, email)
        tenant = conn.fetchone("SELECT tenant_id FROM api_keys WHERE key_id=%s", (key_id,))["tenant_id"]
        conn.execute("INSERT INTO console_sessions (session_hash, email, key_id, created_at, expires_at) "
                     "VALUES (%s,%s,%s,%s,%s)", (hashlib.sha256(raw.encode()).hexdigest(), email, key_id,
                                                 now.isoformat(), (now + timedelta(hours=hours)).isoformat()))
    return raw, str(tenant)


def create_session(db: Any, email: str, hours: float) -> str:
    raw = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    with db.transaction("*") as conn:
        key_id = _identity(conn, email)
        conn.execute("INSERT INTO console_sessions (session_hash, email, key_id, created_at, expires_at) "
                     "VALUES (%s,%s,%s,%s,%s)", (hashlib.sha256(raw.encode()).hexdigest(), email, key_id,
                                                 now.isoformat(), (now + timedelta(hours=hours)).isoformat()))
    return raw


def session_principal(db: Any, raw: str | None) -> Any:
    from app.platform.context import Principal
    if not raw or len(raw) > 100:
        return None
    with db.transaction("*") as conn:
        row = conn.fetchone(
            "SELECT s.key_id, s.email, s.expires_at, k.tenant_id, k.role, t.kind, t.status FROM console_sessions s "
            "JOIN api_keys k ON k.key_id=s.key_id JOIN tenants t ON t.tenant_id=k.tenant_id "
            "WHERE s.session_hash=%s AND s.revoked_at IS NULL AND k.revoked_at IS NULL",
            (hashlib.sha256(raw.encode()).hexdigest(),))
    if row is None or row["status"] != "active":
        return None
    exp = row["expires_at"]
    exp_dt = datetime.fromisoformat(exp) if isinstance(exp, str) else exp
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=UTC)
    if exp_dt <= datetime.now(UTC):
        return None
    return Principal(tenant_id=row["tenant_id"], role=row["role"], key_id=row["key_id"], tenant_kind=row["kind"],
                     person=f"google:{row['email']}")


def revoke_session(db: Any, raw: str | None) -> None:
    if not raw:
        return
    with db.transaction("*") as conn:
        conn.execute("UPDATE console_sessions SET revoked_at=%s WHERE session_hash=%s AND revoked_at IS NULL",
                     (datetime.now(UTC).isoformat(), hashlib.sha256(raw.encode()).hexdigest()))


def build_router(platform: Any, cfg: ConsoleAuthSettings | None = None) -> Any:
    from fastapi import APIRouter
    from fastapi.responses import JSONResponse, RedirectResponse

    from app.platform.audit import append_audit
    cfg = cfg or ConsoleAuthSettings()
    r = APIRouter(prefix="/console/auth", include_in_schema=False)

    def _redirect_uri(request: Request) -> str:
        return f"https://{request.url.netloc}/console/auth/callback"

    @r.get("/config")
    def config() -> dict[str, Any]:
        return {"google": cfg.enabled, "lombard": cfg.lombard_enabled}

    @r.get("/start")
    def start(request: Request) -> Any:
        lombard = request.query_params.get("app") == "lombard"
        if not (cfg.lombard_enabled if lombard else cfg.enabled):
            return JSONResponse({"detail": "Google sign-in is not configured"}, status_code=404)
        url, flow = start_url(cfg, _redirect_uri(request))
        resp = RedirectResponse(url, status_code=302)
        # SameSite=None: Google returns with a cross-site POST, which must carry this cookie.
        resp.set_cookie(FLOW_COOKIE, flow, max_age=600, httponly=True, secure=True, samesite="none",
                        path="/console/auth")
        resp.set_cookie(FLOW_APP_COOKIE, "lombard" if lombard else "console", max_age=600, httponly=True, secure=True,
                        samesite="none", path="/console/auth")
        return resp

    @r.post("/callback")
    async def callback(request: Request) -> Any:
        from urllib.parse import parse_qs
        body = (await request.body())[:20000].decode("utf-8", "replace")
        form = parse_qs(body)
        id_token, state = (form.get("id_token") or [""])[0], (form.get("state") or [""])[0]
        flow = request.cookies.get(FLOW_COOKIE, "")
        exp_state, _, nonce = flow.partition(".")
        if request.cookies.get(FLOW_APP_COOKIE) == "lombard":
            return _lombard_callback(id_token, state, exp_state, nonce)
        fail = RedirectResponse("/console/?signin=failed", status_code=303)
        fail.delete_cookie(FLOW_COOKIE, path="/console/auth")
        if not cfg.enabled or not exp_state or not secrets.compare_digest(state, exp_state):
            return fail
        try:
            claims = verify_id_token(id_token, cfg.client_id, nonce, cfg.allowed)
        except AuthError as exc:
            with platform.db.transaction("*"):
                append_audit("console_signin_refused", {"reason": str(exc)[:120]}, tenant_id="*", actor="console")
            return fail
        email = str(claims["email"]).lower()
        raw = create_session(platform.db, email, cfg.session_hours)
        with platform.db.transaction("*"):
            append_audit("console_signin", {"email": email, "hours": cfg.session_hours}, tenant_id="*",
                         actor=f"console:{email}")
        resp = RedirectResponse("/console/", status_code=303)
        resp.delete_cookie(FLOW_COOKIE, path="/console/auth")
        resp.set_cookie(SESSION_COOKIE, raw, max_age=int(cfg.session_hours * 3600), httponly=True, secure=True,
                        samesite="strict", path="/")
        return resp

    def _lombard_callback(id_token: str, state: str, exp_state: str, nonce: str) -> Any:
        def fail(reason: str) -> Any:
            resp = RedirectResponse(f"/lombard/#/signin?error={reason}", status_code=303)
            resp.delete_cookie(FLOW_COOKIE, path="/console/auth")
            resp.delete_cookie(FLOW_APP_COOKIE, path="/console/auth")
            return resp
        if not cfg.lombard_enabled or not exp_state or not secrets.compare_digest(state, exp_state):
            return fail("expired")
        try:
            claims = verify_id_token(id_token, cfg.client_id, nonce, None)
            email = str(claims["email"]).lower()
            raw, tenant = create_member_session(platform.db, email, cfg.session_hours)
        except AuthError as exc:
            with platform.db.transaction("*"):
                append_audit("lombard_signin_refused", {"reason": str(exc)[:120]}, tenant_id="*", actor="lombard")
            return fail("not_member" if "member" in str(exc) else "refused")
        with platform.db.transaction("*"):
            append_audit("lombard_signin", {"email": email, "tenant_id": tenant, "hours": cfg.session_hours},
                         tenant_id=tenant, actor=f"google:{email}")
        resp = RedirectResponse("/lombard/#/overview", status_code=303)
        resp.delete_cookie(FLOW_COOKIE, path="/console/auth")
        resp.delete_cookie(FLOW_APP_COOKIE, path="/console/auth")
        resp.set_cookie(LOMBARD_COOKIE, raw, max_age=int(cfg.session_hours * 3600), httponly=True, secure=True,
                        samesite="strict", path="/")
        return resp

    @r.post("/logout")
    def logout(request: Request) -> Any:
        cookie = LOMBARD_COOKIE if request.query_params.get("app") == "lombard" else SESSION_COOKIE
        revoke_session(platform.db, request.cookies.get(cookie))
        resp = JSONResponse({"signed_out": True})
        resp.delete_cookie(cookie, path="/")
        return resp

    return r
