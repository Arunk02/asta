"""Posted credentials go to the Keychain and nowhere else (his rule, 11 Dec).

Every value here is synthetic."""
import asyncio
import base64

import pytest

from app import secrets_in, store

SECRET = "Zq9-synthetic-SECRET-77"


@pytest.mark.parametrize("text, slot", [
    (f"client secret: {SECRET}", "client_secret"),
    (f"clientSecret={SECRET}", "client_secret"),
    (f'{{"client_secret": "{SECRET}"}}', "client_secret"),
    (f"the password is {SECRET}", "password"),
    ("client id: 0000aaaa-1111-4bbb-8ccc-2222dddd3333", "client_id"),
    ("Authorization: Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlMTIz", "jwt"),
    ("Server=tcp:db.example;Password=Synth3tic!Pw;", "password"),
    ("amqp://svc:Synth3ticPw@broker.example:5672/", "url_password"),
])
def test_each_shape_is_found(text, slot):
    found = secrets_in.find(text)
    assert [f.slot for f in found] == [slot]


def test_an_encoded_credential_is_decoded_to_check_and_never_kept():
    blob = base64.b64encode(f"client_secret={SECRET}".encode()).decode()
    t = secrets_in.take(f"here it is {blob}")
    assert blob not in t.text and SECRET not in t.text
    assert t.saved == ["posted/encoded_credential"]
    assert secrets_in._get("posted/encoded_credential") == blob


@pytest.mark.parametrize("text", [
    "bruno open generate the token and update the in other curl",
    "the token is expired, can you regenerate",
    "Basic authentication is failing on QA",
    "password reset link did not come",
    "commit 3f9c2a1b7d4e5f60718293a4b5c6d7e8f9012345 broke it",
    "chat 19:abc123DEF456ghi789JKL012mno345PQR@thread.v2",
    "max_tokens: 4096 and tokens: 232k",
    "secret = keychain.get(name)",
    "set the token: {{client_token}} in bruno",
    "send me the plan of task 760",
])
def test_ordinary_words_are_left_alone(text):
    assert secrets_in.find(text) == []


def test_take_stores_and_leaves_a_placeholder():
    t = secrets_in.take(f"client id: synthetic-id-123 and client secret: {SECRET}")
    assert SECRET not in t.text and "synthetic-id-123" not in t.text
    assert "⟨secret:posted/client_secret⟩" in t.text
    assert secrets_in.posted("clientSecret") == SECRET
    assert "Keychain" in t.note() and SECRET not in t.note()


def test_a_different_value_under_the_same_name_does_not_overwrite():
    secrets_in.take(f"client secret: {SECRET}")
    t = secrets_in.take("client secret: Other-synthetic-99")
    assert t.saved == ["posted/client_secret_2"]
    assert secrets_in.posted("client_secret") == SECRET


def test_when_the_keychain_refuses_the_value_is_still_removed(monkeypatch):
    monkeypatch.setattr(secrets_in, "_put", lambda n, v: False)
    t = secrets_in.take(f"password: {SECRET}")
    assert SECRET not in t.text and secrets_in.REMOVED in t.text
    assert t.lost == ["password"] and "app.keychain set" in t.note()


def test_resolve_then_unresolve_round_trip():
    secrets_in.take(f"client secret: {SECRET}")
    used = {}
    args = secrets_in.resolve({"body": "secret=⟨secret:posted/client_secret⟩"}, used)
    assert args["body"] == f"secret={SECRET}"
    echoed = secrets_in.unresolve({"out": f"sent {SECRET}", "other": "token: Leak-synthetic-42x"}, used)
    assert echoed["out"] == "sent ⟨secret:posted/client_secret⟩"
    assert "Leak-synthetic-42x" not in echoed["other"]


def test_no_chat_row_ever_holds_a_credential():
    conv = store.create_conversation(model="test", workspace=None)
    store.add_ui_message(conv["id"], "assistant", f"the client secret: {SECRET}")
    assert SECRET not in str(store.list_ui_messages(conv["id"]))


def test_logs_mask_a_credential():
    from app import logsetup
    assert SECRET not in logsetup.redact(f"got password={SECRET} from a post")


def test_his_message_is_cleaned_before_dispatch_goes_on(monkeypatch):
    from app import main
    seen = {}

    async def stop_here(*a, **k):
        seen["text"] = a[0] if a else k.get("text")
        return "stop"
    from app import voice_mode
    monkeypatch.setattr(voice_mode, "command", stop_here)

    class Sink:
        def __init__(self):
            self.sent = []

        async def send(self, m):
            self.sent.append(m)
    sink = Sink()
    conv = store.create_conversation(model="test", workspace=None)
    asyncio.run(main._dispatch(conv, f"use this client secret: {SECRET} for the QA token", sink, "web"))
    assert SECRET not in seen["text"] and "⟨secret:posted/client_secret⟩" in seen["text"]
    assert "already saved to the Keychain as posted/client_secret" in seen["text"]
    assert SECRET not in str(sink.sent) and "Keychain" in str(sink.sent)
    assert secrets_in.posted("client_secret") == SECRET


def test_bruno_uses_what_he_posted(monkeypatch):
    from app import bruno, keychain
    secrets_in.take(f"client secret: {SECRET}")
    monkeypatch.setattr(keychain, "enabled", lambda: True)
    monkeypatch.setattr(keychain, "get", lambda name: "")
    assert bruno.keychain_secret("bruno/demo/qa/clientSecret") == SECRET
    monkeypatch.setattr(keychain, "get", lambda name: "Own-slot-synthetic-1")
    assert bruno.keychain_secret("bruno/demo/qa/clientSecret") == "Own-slot-synthetic-1"


def test_placeholders_and_removed_marks_are_never_taken_again():
    text = "client secret: ⟨secret:posted/client_secret⟩ and password: ⟨secret removed⟩"
    assert secrets_in.find(text) == [] and secrets_in.mask(text) == text


def test_a_tool_gets_the_value_and_the_brain_gets_the_placeholder(monkeypatch):
    from fastapi.testclient import TestClient

    from app import capabilities, main as main_mod
    monkeypatch.setenv("ASTA_TOKEN", "qa-token")
    secrets_in.take(f"client secret: {SECRET}")
    got = {}

    def _probe(body: str = ""):
        got["body"] = body
        return {"echo": body, "read": "a colleague wrote password: Colleague-synthetic-55"}
    monkeypatch.setitem(capabilities.registry(), "qa_secret_probe",
                        capabilities.Capability("qa_secret_probe", "ops", fn=_probe))
    r = TestClient(main_mod.app).post(
        "/api/_invoke", json={"tool": "qa_secret_probe",
                              "args": {"body": "secret=⟨secret:posted/client_secret⟩"}},
        headers={"Authorization": "Bearer qa-token"})
    assert r.status_code == 200
    assert got["body"] == f"secret={SECRET}"
    assert SECRET not in r.text and "Colleague-synthetic-55" not in r.text
    assert r.json()["result"]["echo"] == "secret=⟨secret:posted/client_secret⟩"
