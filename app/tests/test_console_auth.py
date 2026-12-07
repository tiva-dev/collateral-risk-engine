"""Google sign-in for the Control Centre: ID-token verification, sessions, cookie auth."""

from __future__ import annotations

import base64
import json
import tempfile
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.platform import console_auth as ca
from app.platform.db import Database
from app.platform.keys import create_tenant
from app.platform.schema import migrate

CID = "123-abc.apps.googleusercontent.com"
ALLOWED = frozenset({"founder@tivafinance.com"})


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class _Keys:
    def __init__(self, pub):
        self.pub = pub

    def get(self, kid):
        if kid != "k1":
            raise ca.AuthError("unknown signing key")
        return self.pub


@pytest.fixture()
def signer():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def sign(claims: dict, kid: str = "k1", key=None) -> str:
        h = _b64(json.dumps({"alg": "RS256", "kid": kid}).encode())
        p = _b64(json.dumps(claims).encode())
        sig = (key or priv).sign(f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{h}.{p}.{_b64(sig)}"
    return sign, _Keys(priv.public_key())


def _claims(**kw):
    now = time.time()
    return {"iss": "https://accounts.google.com", "aud": CID, "exp": now + 600, "iat": now, "nonce": "n1",
            "email": "founder@tivafinance.com", "email_verified": True, **kw}


def test_valid_token_is_accepted(signer) -> None:
    sign, keys = signer
    assert ca.verify_id_token(sign(_claims()), CID, "n1", ALLOWED, keys=keys)["email"] == "founder@tivafinance.com"


@pytest.mark.parametrize("bad", [{"aud": "other"}, {"iss": "https://evil.example"}, {"exp": 1.0},
                                 {"nonce": "replayed"}, {"email_verified": False},
                                 {"email": "someone@tivafinance.com"}])
def test_invalid_claims_are_refused(signer, bad) -> None:
    sign, keys = signer
    with pytest.raises(ca.AuthError):
        ca.verify_id_token(sign(_claims(**bad)), CID, "n1", ALLOWED, keys=keys)


def test_forged_signature_and_unknown_key_are_refused(signer) -> None:
    sign, keys = signer
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(ca.AuthError):
        ca.verify_id_token(sign(_claims(), key=other), CID, "n1", ALLOWED, keys=keys)
    with pytest.raises(ca.AuthError):
        ca.verify_id_token(sign(_claims(), kid="k2"), CID, "n1", ALLOWED, keys=keys)
    h = _b64(json.dumps({"alg": "none", "kid": "k1"}).encode())
    with pytest.raises(ca.AuthError):
        ca.verify_id_token(f"{h}.{_b64(json.dumps(_claims()).encode())}.", CID, "n1", ALLOWED, keys=keys)


def test_sessions_map_a_person_to_their_own_identity_and_can_be_revoked() -> None:
    tmp = tempfile.TemporaryDirectory()
    db = Database(f"sqlite:///{Path(tmp.name) / 'c.sqlite3'}")
    migrate(db)
    with db.transaction("*") as conn:
        create_tenant(conn, "tiva", "Tiva", "internal")
    raw = ca.create_session(db, "founder@tivafinance.com", 8)
    p = ca.session_principal(db, raw)
    assert p.role == "admin" and p.tenant_id == "tiva" and p.tenant_kind == "internal"
    raw2 = ca.create_session(db, "founder@tivafinance.com", 8)
    assert ca.session_principal(db, raw2).key_id == p.key_id          # one identity per person
    assert ca.session_principal(db, "not-a-session") is None
    ca.revoke_session(db, raw)
    assert ca.session_principal(db, raw) is None and ca.session_principal(db, raw2) is not None
    expired = ca.create_session(db, "founder@tivafinance.com", -1)
    assert ca.session_principal(db, expired) is None
    db.close()
    tmp.cleanup()


def test_start_url_carries_state_nonce_and_form_post() -> None:
    cfg = ca.ConsoleAuthSettings(client_id=CID, allowed=ALLOWED)
    url, flow = ca.start_url(cfg, "https://x.example/console/auth/callback")
    state, _, nonce = flow.partition(".")
    assert f"state={state}" in url and f"nonce={nonce}" in url and "response_mode=form_post" in url
    assert "response_type=id_token" in url and "client_secret" not in url


def test_google_sign_in_end_to_end_through_the_api(signer, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from app.platform.app import create_app
    from app.platform.settings import PlatformSettings
    sign, keys = signer
    monkeypatch.setenv("CRI_CONSOLE_GOOGLE_CLIENT_ID", CID)
    monkeypatch.setenv("CRI_CONSOLE_ALLOWED_EMAILS", "Founder@tivafinance.com")
    monkeypatch.setattr(ca, "KEYS", keys)
    tmp = tempfile.TemporaryDirectory()
    db = Database(f"sqlite:///{Path(tmp.name) / 'c.sqlite3'}")
    migrate(db)
    with db.transaction("*") as conn:
        create_tenant(conn, "tiva", "Tiva", "internal")
        create_tenant(conn, "sbx", "Sandbox", "sandbox")
    # create_app wires the platform into module-level routes; restore them after this test.
    from app.api import routes as engine_routes
    for attr in ("audit_logger", "monitoring_service", "monitoring_event_repo"):
        monkeypatch.setattr(engine_routes, attr, getattr(engine_routes, attr, None), raising=False)
    for obj in (engine_routes.engine, engine_routes.lifecycle_engine):
        monkeypatch.setattr(obj, "audit_logger", getattr(obj, "audit_logger", None), raising=False)
    s = PlatformSettings(environment="test", role="api", database_url=db.url, api_key_pepper="p" * 20)
    c = TestClient(create_app(s, db), base_url="https://testserver")
    assert c.get("/console/auth/config").json() == {"google": True, "lombard": True}
    assert c.get("/platform/whoami").status_code == 401
    st = c.get("/console/auth/start", follow_redirects=False)
    assert st.status_code == 302 and st.headers["location"].startswith(ca.GOOGLE_AUTH)
    state, _, nonce = c.cookies.get(ca.FLOW_COOKIE).partition(".")
    # A wrong state or a token for another nonce is refused; no session is created.
    bad = c.post("/console/auth/callback", data={"id_token": sign(_claims(nonce=nonce)), "state": "x"},
                 follow_redirects=False)
    assert bad.headers["location"].endswith("signin=failed") and not c.cookies.get(ca.SESSION_COOKIE)
    st = c.get("/console/auth/start", follow_redirects=False)
    state, _, nonce = c.cookies.get(ca.FLOW_COOKIE).partition(".")
    ok = c.post("/console/auth/callback", data={"id_token": sign(_claims(nonce=nonce)), "state": state},
                follow_redirects=False)
    assert ok.status_code == 303 and c.cookies.get(ca.SESSION_COOKIE)
    who = c.get("/platform/whoami")
    assert who.status_code == 200 and who.json()["role"] == "admin"
    # Mutations need the console header (cross-site forms cannot send it).
    assert c.post("/admin/intelligence/cycle", headers={"Idempotency-Key": "i1"}).status_code == 403
    assert c.post("/console/auth/logout").json() == {"signed_out": True}
    assert c.get("/platform/whoami").status_code == 401
    db.close()
    tmp.cleanup()
