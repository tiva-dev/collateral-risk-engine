"""Lombard sign-in for institution staff: Google identity, institution membership, access per
person (viewer, operator, approver), separate session cookie, removal revokes access."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from app.platform import console_auth as ca
from app.platform.db import Database
from app.platform.keys import create_tenant
from app.platform.schema import migrate
from app.tests.test_console_auth import CID, _claims, signer  # noqa: F401


@pytest.fixture()
def db():
    tmp = tempfile.TemporaryDirectory()
    d = Database(f"sqlite:///{Path(tmp.name) / 'm.sqlite3'}")
    migrate(d)
    with d.transaction("*") as conn:
        create_tenant(conn, "tiva", "Tiva", "internal")
        create_tenant(conn, "meridian", "Meridian Capital", "sandbox")
        create_tenant(conn, "other", "Other Bank", "client")
    yield d
    d.close()
    tmp.cleanup()


def _roles(db, tenant, key_id):
    with db.transaction("*") as conn:
        k = conn.fetchone("SELECT role FROM api_keys WHERE key_id=%s", (key_id,))
        r = conn.fetchall("SELECT product_role FROM product_key_roles WHERE tenant_id=%s AND key_id=%s", (tenant, key_id))
    return k["role"], {x["product_role"] for x in r}


def test_members_sign_in_to_their_institution_with_their_access(db) -> None:
    with db.transaction("*") as conn:
        ca.add_member(conn, "meridian", "Amaka@Meridian.example", "Amaka Obi", "approver", "admin:test")
        ca.add_member(conn, "meridian", "tunde@meridian.example", "Tunde Bakare", "viewer", "admin:test")
        with pytest.raises(ca.MemberError):
            ca.add_member(conn, "other", "amaka@meridian.example", "Amaka", "operator", "admin:test")
        with pytest.raises(ca.MemberError):
            ca.add_member(conn, "tiva", "x@tivafinance.com", "Staff", "operator", "admin:test")
        with pytest.raises(ca.MemberError):
            ca.add_member(conn, "meridian", "not-an-email", "X", "operator", "admin:test")
    raw, tenant = ca.create_member_session(db, "amaka@meridian.example", 8)
    p = ca.session_principal(db, raw)
    assert tenant == "meridian" and p.tenant_id == "meridian" and p.role == "client"
    assert p.person == "google:amaka@meridian.example"            # four-eyes counts this person
    assert _roles(db, "meridian", p.key_id) == ("client", {"approver"})
    raw_v, _ = ca.create_member_session(db, "tunde@meridian.example", 8)
    v = ca.session_principal(db, raw_v)
    assert _roles(db, "meridian", v.key_id) == ("readonly", set())
    # A second sign-in reuses the person's identity.
    raw2, _ = ca.create_member_session(db, "amaka@meridian.example", 8)
    assert ca.session_principal(db, raw2).key_id == p.key_id
    # Changing access applies at once; removing a member revokes the identity and every session.
    with db.transaction("*") as conn:
        ca.add_member(conn, "meridian", "amaka@meridian.example", "Amaka Obi", "operator", "admin:test")
    assert _roles(db, "meridian", p.key_id) == ("client", set())
    with db.transaction("*") as conn:
        ca.remove_member(conn, "meridian", "amaka@meridian.example", "admin:test")
        assert [m["status"] for m in ca.list_members(conn, "meridian") if m["email"].startswith("amaka")] == ["removed"]
    assert ca.session_principal(db, raw) is None and ca.session_principal(db, raw2) is None
    with pytest.raises(ca.AuthError):
        ca.create_member_session(db, "amaka@meridian.example", 8)
    with pytest.raises(ca.AuthError):
        ca.create_member_session(db, "stranger@example.com", 8)
    # Re-adding gives a fresh identity (the revoked one is never revived).
    with db.transaction("*") as conn:
        ca.add_member(conn, "meridian", "amaka@meridian.example", "Amaka Obi", "approver", "admin:test")
    raw3, _ = ca.create_member_session(db, "amaka@meridian.example", 8)
    assert ca.session_principal(db, raw3).key_id != p.key_id


def test_lombard_token_needs_only_a_verified_email(signer) -> None:  # noqa: F811
    sign, keys = signer
    claims = ca.verify_id_token(sign(_claims(email="amaka@meridian.example")), CID, "n1", None, keys=keys)
    assert claims["email"] == "amaka@meridian.example"
    with pytest.raises(ca.AuthError):
        ca.verify_id_token(sign(_claims(email="amaka@meridian.example", email_verified=False)), CID, "n1", None,
                           keys=keys)


def test_lombard_google_sign_in_through_the_api(signer, monkeypatch) -> None:  # noqa: F811
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from app.api import routes as engine_routes
    from app.platform.app import create_app
    from app.platform.settings import PlatformSettings
    for attr in ("audit_logger", "monitoring_service", "monitoring_event_repo"):
        monkeypatch.setattr(engine_routes, attr, getattr(engine_routes, attr, None), raising=False)
    for obj in (engine_routes.engine, engine_routes.lifecycle_engine):
        monkeypatch.setattr(obj, "audit_logger", getattr(obj, "audit_logger", None), raising=False)
    sign, keys = signer
    monkeypatch.setenv("CRI_CONSOLE_GOOGLE_CLIENT_ID", CID)
    monkeypatch.setenv("CRI_CONSOLE_ALLOWED_EMAILS", "founder@tivafinance.com")
    monkeypatch.setattr(ca, "KEYS", keys)
    tmp = tempfile.TemporaryDirectory()
    d = Database(f"sqlite:///{Path(tmp.name) / 'c.sqlite3'}")
    migrate(d)
    with d.transaction("*") as conn:
        create_tenant(conn, "tiva", "Tiva", "internal")
        create_tenant(conn, "meridian", "Meridian Capital", "sandbox")
        ca.add_member(conn, "meridian", "amaka@meridian.example", "Amaka Obi", "approver", "admin:test")
    s = PlatformSettings(environment="test", role="api", database_url=d.url, api_key_pepper="p" * 20)
    c = TestClient(create_app(s, d), base_url="https://testserver")
    assert c.get("/console/auth/config").json() == {"google": True, "lombard": True}

    def signin(email: str):
        c.get("/console/auth/start?app=lombard", follow_redirects=False)
        state, _, nonce = c.cookies.get(ca.FLOW_COOKIE).partition(".")
        return c.post("/console/auth/callback", data={"id_token": sign(_claims(nonce=nonce, email=email)),
                                                      "state": state}, follow_redirects=False)

    refused = signin("stranger@example.com")
    assert refused.headers["location"] == "/lombard/#/signin?error=not_member"
    assert not c.cookies.get(ca.LOMBARD_COOKIE)
    ok = signin("amaka@meridian.example")
    assert ok.status_code == 303 and ok.headers["location"] == "/lombard/#/overview"
    assert c.cookies.get(ca.LOMBARD_COOKIE) and not c.cookies.get(ca.SESSION_COOKIE)
    L = {"X-Lombard": "1"}
    who = c.get("/product/whoami", headers=L).json()
    assert who["tenant_id"] == "meridian" and who["person"] == "Amaka Obi" and "approver" in who["product_roles"]
    assert who["signed_in_with"] == "google" and who["institution"] == "Meridian Capital"
    assert c.get("/product/members", headers=L).json()["members"][0]["email"] == "amaka@meridian.example"
    # Without the Lombard header the member cookie is not used.
    assert c.get("/product/whoami").status_code == 401
    assert c.get("/admin/tenants", headers=L).status_code == 403
    assert c.post("/console/auth/logout?app=lombard").json() == {"signed_out": True}
    assert c.get("/product/whoami", headers=L).status_code == 401
    d.close()
    tmp.cleanup()


def test_invitations_need_a_second_person(db) -> None:
    with db.transaction("*") as conn:
        ca.add_member(conn, "meridian", "a@m.example", "A", "approver", "admin:test")
        inv = ca.invite(conn, "meridian", "new@m.example", "New Approver", "approver", "client:k1", "google:a@m.example")
        with pytest.raises(ca.MemberError):
            ca.invite(conn, "meridian", "new@m.example", "Again", "approver", "client:k1", "google:a@m.example")
        with pytest.raises(ca.MemberError):   # the inviter cannot confirm
            ca.decide_invitation(conn, "meridian", inv["invitation_id"], True, "client:k1", "google:a@m.example")
        with pytest.raises(ca.MemberError):   # nor the invitee
            ca.decide_invitation(conn, "meridian", inv["invitation_id"], True, "client:k3", "google:new@m.example")
        assert ca.member(conn, "new@m.example") is None
        ca.decide_invitation(conn, "meridian", inv["invitation_id"], True, "client:k2", "google:b@m.example")
        assert ca.member(conn, "new@m.example")["access"] == "approver"
        assert ca.list_invitations(conn, "meridian") == []
        inv2 = ca.invite(conn, "meridian", "x@m.example", "X", "viewer", "client:k1", "google:a@m.example")
        ca.decide_invitation(conn, "meridian", inv2["invitation_id"], False, "client:k1", "google:a@m.example")
        assert ca.member(conn, "x@m.example") is None
