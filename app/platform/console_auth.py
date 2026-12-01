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
FLOW_COOKIE = "cri_oidc"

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


@dataclass
class ConsoleAuthSettings:
    client_id: str = field(default_factory=lambda: os.environ.get("CRI_CONSOLE_GOOGLE_CLIENT_ID", "").strip())
    allowed: frozenset[str] = field(default_factory=lambda: frozenset(
        e.strip().lower() for e in os.environ.get("CRI_CONSOLE_ALLOWED_EMAILS", "").split(",") if e.strip()))
    session_hours: float = field(default_factory=lambda: float(os.environ.get("CRI_CONSOLE_SESSION_HOURS", "8")))

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.allowed)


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


def verify_id_token(token: str, client_id: str, nonce: str, allowed: frozenset[str], now: float | None = None,
                    keys: Any = None) -> dict[str, Any]:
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
    if claims.get("email_verified") is not True or email not in allowed:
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
        return {"google": cfg.enabled}

    @r.get("/start")
    def start(request: Request) -> Any:
        if not cfg.enabled:
            return JSONResponse({"detail": "Google sign-in is not configured"}, status_code=404)
        url, flow = start_url(cfg, _redirect_uri(request))
        resp = RedirectResponse(url, status_code=302)
        # SameSite=None: Google returns with a cross-site POST, which must carry this cookie.
        resp.set_cookie(FLOW_COOKIE, flow, max_age=600, httponly=True, secure=True, samesite="none",
                        path="/console/auth")
        return resp

    @r.post("/callback")
    async def callback(request: Request) -> Any:
        from urllib.parse import parse_qs
        body = (await request.body())[:20000].decode("utf-8", "replace")
        form = parse_qs(body)
        id_token, state = (form.get("id_token") or [""])[0], (form.get("state") or [""])[0]
        flow = request.cookies.get(FLOW_COOKIE, "")
        exp_state, _, nonce = flow.partition(".")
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

    @r.post("/logout")
    def logout(request: Request) -> Any:
        revoke_session(platform.db, request.cookies.get(SESSION_COOKIE))
        resp = JSONResponse({"signed_out": True})
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    return r
