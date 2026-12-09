"""Temporal certs moved into the login Keychain; Asta reads them from there,
as the Temporal MCP proxy does, and still from env vars and files."""

import base64
import os
import stat

from app import keychain, temporal


def _fake_items(monkeypatch, items: dict):
    monkeypatch.setattr(keychain, "enabled", lambda: True)
    monkeypatch.setattr(temporal, "_keychain_item", lambda item: items.get(item, ""))
    monkeypatch.setattr(temporal, "_KC_PAIRS", {})
    monkeypatch.setattr(temporal, "_KC_DIR", None)


def test_a_keychain_cert_is_written_privately_and_used(monkeypatch):
    _fake_items(monkeypatch, {"asta-temporal-prod-pem": base64.b64encode(b"PEM").decode(),
                              "asta-temporal-prod-key": base64.b64encode(b"KEY").decode()})
    monkeypatch.delenv("TEMPORAL_PROD_CERT", raising=False)
    monkeypatch.delenv("TEMPORAL_PROD_KEY", raising=False)
    pem, key = temporal.certs("prod")
    assert pem.read_bytes() == b"PEM" and key.read_bytes() == b"KEY"
    assert stat.S_IMODE(os.stat(pem).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(pem.parent).st_mode) == 0o700


def test_env_vars_still_win(monkeypatch, tmp_path):
    _fake_items(monkeypatch, {"asta-temporal-prod-pem": "UEVN", "asta-temporal-prod-key": "S0VZ"})
    monkeypatch.setenv("TEMPORAL_PROD_CERT", str(tmp_path / "a.pem"))
    monkeypatch.setenv("TEMPORAL_PROD_KEY", str(tmp_path / "a.key"))
    assert temporal.certs("prod") == (tmp_path / "a.pem", tmp_path / "a.key")


def test_no_keychain_item_falls_back_to_files(monkeypatch, tmp_path):
    _fake_items(monkeypatch, {})
    monkeypatch.setattr(temporal, "CONFIG_DIR", tmp_path)
    monkeypatch.delenv("TEMPORAL_DEV_CERT", raising=False)
    monkeypatch.delenv("TEMPORAL_DEV_KEY", raising=False)
    assert temporal.certs("dev") == (tmp_path / "dev.pem", tmp_path / "dev.key")


def test_tests_never_read_the_real_keychain():
    assert not keychain.enabled() and temporal._keychain_item("asta-temporal-prod-pem") == ""
