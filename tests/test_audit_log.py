"""P8: every outward act leaves one line in data/audit/, the words never do; and a
weekly pip-audit tells him about a known vulnerability in Asta's own packages."""

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from app import audit, notify, ops, store, task_fence, teams_bridge

SHIMS = Path(__file__).resolve().parents[1] / "app" / "shims"


def _lines() -> list[dict]:
    return audit.read()


def test_a_line_holds_what_and_where_never_the_words():
    audit.record("teams.message", "Pat Example", text="the secret plan", via="test")
    [row] = _lines()
    assert row["act"] == "teams.message" and row["target"] == "Pat Example" and row["ok"]
    assert row["chars"] == len("the secret plan") and len(row["sha"]) == 16
    raw = audit.path().read_text()
    assert "secret plan" not in raw


def test_the_log_is_readable_only_by_him():
    audit.record("x")
    assert stat.S_IMODE(os.stat(audit.path()).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(audit.directory()).st_mode) == 0o700


def test_a_failed_write_never_stops_the_send(monkeypatch):
    monkeypatch.setattr(audit, "directory", lambda: Path("/dev/null/nope"))
    audit.record("teams.message", "Pat Example")        # no raise


@pytest.mark.asyncio
async def test_the_decorator_records_landed_not_landed_and_raised():
    @audit.outward("t.act", target="to", text="body")
    async def act(to, body, result=True, boom=False):
        if boom:
            raise RuntimeError("down")
        return result

    assert await act("Pat Example", "hi") is True
    assert await act("Pat Example", "hi", result=False) is False
    with pytest.raises(RuntimeError):
        await act(to="Pat Example", body="hi", boom=True)
    rows = _lines()
    assert [r["ok"] for r in rows] == [True, False, False]
    assert rows[2]["detail"] == "RuntimeError"
    assert all(r["target"] == "Pat Example" and r["chars"] == 2 for r in rows)


@pytest.mark.asyncio
async def test_a_teams_send_refused_by_the_send_only_list_is_on_record(monkeypatch):
    monkeypatch.setenv("ASTA_TEAMS_SEND_ONLY_TO", "Asta")
    with pytest.raises(teams_bridge.SendHeld):
        await teams_bridge.send_message("Pat Example", "hello")
    [row] = _lines()
    assert row["act"] == "teams.message" and row["target"] == "Pat Example"
    assert row["ok"] is False and row["detail"] == "SendHeld"


@pytest.mark.asyncio
async def test_a_staged_op_he_said_yes_to_is_on_record(monkeypatch):
    async def run_it(**kw):
        return "done"
    monkeypatch.setitem(ops.REGISTRY, "fake_op", {"run": run_it})
    assert await ops.run({"name": "fake_op", "args": {}}) == "done"
    [row] = _lines()
    assert row["act"] == "op.fake_op" and row["via"] == "his yes" and row["ok"]


def test_a_task_carries_the_log_path_and_outside_a_task_nothing():
    env = task_fence.env(base={"PATH": "/usr/bin"}, mode="code")
    assert env[audit.ENV_KEY] == str(audit.path())
    assert audit.ENV_KEY not in task_fence.env(base={"PATH": "/usr/bin"}, mode="")


def _fake(tmp_path, name):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    f = bin_dir / name
    f.write_text("#!/bin/sh\nexit 0\n")
    f.chmod(0o755)
    return bin_dir


def _run_shim(tmp_path, name, args, mode="code"):
    log = tmp_path / "audit.jsonl"
    env = {"PATH": f"{SHIMS}:{_fake(tmp_path, name)}:/usr/bin:/bin",
           "ASTA_TASK_WRITES": mode, audit.ENV_KEY: str(log)}
    run = subprocess.run([str(SHIMS / name), *args], env=env, capture_output=True,
                         text=True, cwd=tmp_path)
    rows = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    return run, rows, log


def test_a_task_push_is_logged_and_a_read_is_not(tmp_path):
    run, rows, log = _run_shim(tmp_path, "git", ["push", "origin", "feature/x"])
    assert run.returncode == 0
    assert [(r["act"], r["ok"], r["via"]) for r in rows] == [("git.push", True, "task:code")]
    assert stat.S_IMODE(os.stat(log).st_mode) == 0o600
    _, rows, _ = _run_shim(tmp_path, "git", ["status"])
    assert len(rows) == 1


def test_a_task_pr_and_api_write_are_logged_without_their_arguments(tmp_path):
    _run_shim(tmp_path, "gh", ["pr", "create", "--title", "secret title"])
    _run_shim(tmp_path, "gh", ["api", "-X", "POST", "repos/o/r/issues"])
    _, rows, log = _run_shim(tmp_path, "gh", ["pr", "view", "1"])
    assert [r["act"] for r in rows] == ["gh.pr.create", "gh.api.POST"]
    assert "secret" not in log.read_text()


def test_pip_audit_report_is_read():
    raw = json.dumps({"dependencies": [
        {"name": "pkg", "version": "1.0", "vulns": [{"id": "GHSA-x", "fix_versions": ["1.1"]}]},
        {"name": "ok", "version": "2.0", "vulns": []}]})
    assert audit.parse(raw) == [{"name": "pkg", "version": "1.0", "id": "GHSA-x", "fix": "1.1"}]
    assert audit.parse("not json") is None


@pytest.mark.asyncio
async def test_weekly_pip_audit_tells_him_once_a_week(monkeypatch):
    found = [{"name": "pkg", "version": "1.0", "id": "GHSA-x", "fix": "1.1"}]

    async def fake_audit():
        return found
    told = []

    async def fake_notify(text, *a, **kw):
        told.append(text)
        return {}
    monkeypatch.setattr(audit, "pip_audit", fake_audit)
    monkeypatch.setattr(notify, "notify", fake_notify)
    store.kv_del(audit.PIP_AUDIT_KEY)
    assert await audit.check_once(now=1_000_000) == found
    assert await audit.check_once(now=1_000_000 + 86400) is None
    assert len(told) == 1 and "GHSA-x" in told[0] and "pkg 1.0" in told[0]
    assert await audit.check_once(now=1_000_000 + audit.WEEK) == found


@pytest.mark.asyncio
async def test_a_clean_week_stays_quiet(monkeypatch):
    async def clean():
        return []
    told = []

    async def fake_notify(text, *a, **kw):
        told.append(text)
    monkeypatch.setattr(audit, "pip_audit", clean)
    monkeypatch.setattr(notify, "notify", fake_notify)
    store.kv_del(audit.PIP_AUDIT_KEY)
    assert await audit.check_once(now=2_000_000) == []
    assert told == []
