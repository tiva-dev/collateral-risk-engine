"""Lombard's public domain: the root of each public host (11 Dec 2026)."""

import pytest

pytest.importorskip("fastapi")


def test_public_hosts_lead_to_lombard_and_markets() -> None:
    from app.platform.app import public_home
    assert public_home("uselombard.io") == "/lombard/"
    assert public_home("markets.uselombard.io") == "/lombard/markets.html"
    assert public_home("www.uselombard.io") == "https://uselombard.io/lombard/"
    assert public_home("cri-api-f7qusjye7a-ew.a.run.app") is None


def test_demo_hosts_lead_to_the_sample_data_preview() -> None:
    from app.platform.app import public_home
    assert public_home("demo.uselombard.io") == "/lombard/"
    assert public_home("demo-markets.uselombard.io") == "/lombard/markets.html"
