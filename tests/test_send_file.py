"""A file he asks for arrives in his Asta chat — never as a path (9 Dec)."""

from __future__ import annotations

import asyncio

import pytest

from app import agent, consent, main, notify, store, tasks, tool_index


@pytest.fixture
def sent(monkeypatch):
    got: list[tuple[str, str]] = []

    async def phone_file(path, caption=""):
        got.append((path, caption))
        return True
    monkeypatch.setattr(notify, "phone_file", phone_file)
    return got


def test_an_existing_file_is_attached_not_named(tmp_path, monkeypatch, sent):
    monkeypatch.setenv("HOME", str(tmp_path))
    f = tmp_path / "work" / "report.pdf"
    f.parent.mkdir()
    f.write_bytes(b"%PDF-1.4 example")
    out = asyncio.run(agent.send_file(str(f)))
    assert out == "📎 Sent report.pdf to your Asta chat."
    assert sent == [(str(f), "report.pdf")]
    assert str(tmp_path) not in out


@pytest.mark.parametrize("name", [".env", "prod.pem", "client-secret.txt", "values-prod.yaml",
                                  "helm-values.txt"])
def test_secrets_and_config_are_never_sent(tmp_path, monkeypatch, sent, name):
    monkeypatch.setenv("HOME", str(tmp_path))
    f = tmp_path / name
    f.write_text("example")
    out = asyncio.run(agent.send_file(str(f)))
    assert out.startswith("Not sent") and sent == []


def test_a_task_plan_goes_as_its_newest_pdf(monkeypatch, sent):
    import os
    t = store.create_task("Example change", "code", "do the example", "example")
    tid = t["id"]
    rev = store.DB_PATH.parent / "task-plans" / str(tid)
    (rev / "a").mkdir(parents=True)
    (rev / "b").mkdir(parents=True)
    old, new, md = rev / "a" / f"plan-{tid}.pdf", rev / "b" / f"plan-{tid}.pdf", rev / "b" / f"plan-{tid}.md"
    for f, at in ((old, 100), (new, 200), (md, 300)):
        f.write_bytes(b"%PDF-1.4 example")
        os.utime(f, (at, at))
    monkeypatch.setattr("app.attachments.check", lambda paths, home=None: list(paths))
    out = asyncio.run(agent.send_file(task=tid))
    assert out == f"📎 Sent plan-{tid}.pdf to your Asta chat."
    assert sent == [(str(new), f"Plan #{tid} — Example change")]


def test_a_task_without_a_plan_says_so(sent):
    t = store.create_task("Example change", "code", "do the example", "example")
    out = asyncio.run(agent.send_file(task=t["id"]))
    assert out == f"Not sent — task #{t['id']} has no plan yet." and sent == []


def test_teams_refusing_twice_is_said_plainly(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    f = tmp_path / "notes.md"
    f.write_text("example")
    calls = []

    async def phone_file(path, caption=""):
        calls.append(path)
        return False

    async def no_wait(s):
        return None
    monkeypatch.setattr(notify, "phone_file", phone_file)
    monkeypatch.setattr(agent, "SEND_FILE_RETRY_SECONDS", 0)
    out = asyncio.run(agent.send_file(str(f)))
    assert len(calls) == 2 and out.startswith("Not sent — Teams did not take notes.md, twice")
    assert str(tmp_path) not in out


@pytest.mark.parametrize("said,yes", [
    ("send me the plan.md", True),
    ("share the report with me", True),
    ("can you send me the plan file", True),
    ("send report.pdf", True),
    ("send a message to Alex", False),
    ("the plan looks good", False),
])
def test_asking_for_an_existing_file_is_seen(said, yes):
    assert consent.asked_to_send_a_file(said) is yes
    assert ("send_file" in tool_index.required_for(said)) is yes


@pytest.mark.parametrize("said,task", [
    ("send me the plan of task 745", "745"), ("share plan.md for #745", "745"),
    ("send the plan for 12 please", "12"), ("please send me the whole plan of #9", "9"),
])
def test_send_the_plan_of_a_task_is_recognised(said, task):
    m = main._PLAN_ASK.match(said)
    assert m and m.group(1) == task


def test_a_plan_that_did_not_attach_never_names_a_path():
    import inspect
    src = inspect.getsource(tasks._send_full_plan)
    assert "is at {path}" not in src and "send the plan of" in src


def test_send_me_the_plan_goes_straight_to_the_file(monkeypatch):
    asked = []

    async def send_file(path="", task=0, caption=""):
        asked.append(task)
        return "📎 Sent plan-9.pdf to your Asta chat."
    monkeypatch.setattr(agent, "send_file", send_file)
    monkeypatch.setattr(main, "_start_turn", lambda *a, **k: (_ for _ in ()).throw(AssertionError("brain")))

    class Sink:
        def __init__(self):
            self.sent = []

        async def send(self, payload):
            self.sent.append(payload)
    conv = store.create_conversation(model="claude_cli", workspace=None)
    sink = Sink()
    asyncio.run(main._dispatch(conv, "send me the plan of task 9", sink, "teams"))
    assert asked == [9]
    assert {"type": "note", "text": "📎 Sent plan-9.pdf to your Asta chat."} in sink.sent
