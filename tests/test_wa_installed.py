"""The WhatsApp bridge stays in the repo; a machine without its packages has it
off, and health does not call that broken."""

from __future__ import annotations

import asyncio

from app import health, notify, wa_bridge


def _point_at(monkeypatch, tmp_path, *, code: bool, packages: bool):
    d = tmp_path / "whatsapp"
    d.mkdir()
    if code:
        (d / "bridge.js").write_text("// bridge")
    if packages:
        (d / "node_modules").mkdir()
    monkeypatch.setattr(wa_bridge, "BRIDGE_DIR", d)
    monkeypatch.setattr(wa_bridge, "BRIDGE_JS", d / "bridge.js")
    monkeypatch.setattr(wa_bridge, "LAUNCHD_PLIST", tmp_path / "absent.plist")
    monkeypatch.delenv("ASTA_WA_SUPERVISE", raising=False)


def test_code_without_packages_is_not_installed(monkeypatch, tmp_path):
    _point_at(monkeypatch, tmp_path, code=True, packages=False)
    assert not wa_bridge.installed()
    assert not wa_bridge.enabled()


def test_code_with_packages_is_installed(monkeypatch, tmp_path):
    _point_at(monkeypatch, tmp_path, code=True, packages=True)
    assert wa_bridge.installed()
    assert wa_bridge.enabled()


def test_health_says_nothing_about_a_bridge_that_is_not_installed(monkeypatch, tmp_path):
    _point_at(monkeypatch, tmp_path, code=True, packages=False)

    async def must_not_be_asked():
        raise AssertionError("asked the bridge for status although it is not installed")

    monkeypatch.setattr(notify, "wa_status", must_not_be_asked)
    problems = asyncio.run(health.checks())
    assert "whatsapp" not in problems
