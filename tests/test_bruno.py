"""Bruno runs: what is run, and that no secret is seen, printed or kept."""

from __future__ import annotations

import asyncio
import os
import stat

import pytest

from app import bruno, store

ENV = """vars {
  baseUrl: http://127.0.0.1:9
  clientId: example-client
}
vars:secret [
  clientSecret
]
"""
TOKEN = """meta {
  name: Get Token
  type: http
  seq: 1
}
post {
  url: {{baseUrl}}/token
}
body:form-urlencoded {
  client_secret: {{clientSecret}}
}
script:post-response {
  bru.setEnvVar("accessToken", res.body.access_token);
}
"""
CREATE = """meta {
  name: Create Booking
  type: http
  seq: 2
}
post {
  url: {{baseUrl}}/bookings
}
headers {
  Authorization: Bearer {{accessToken}}
}
"""


@pytest.fixture
def col(tmp_path):
    c = tmp_path / "Example"
    (c / "environments").mkdir(parents=True)
    (c / "bruno.json").write_text('{"name": "Example"}')
    (c / "environments" / "dev.bru").write_text(ENV)
    (c / "environments" / "prod.bru").write_text(ENV)
    (c / "Get Token.bru").write_text(TOKEN)
    (c / "Create Booking.bru").write_text(CREATE)
    (c / "List Ports.bru").write_text(CREATE.replace("Create Booking", "List Ports"))
    return c


def test_his_line_becomes_token_first_then_the_request(col):
    got = bruno.understand("open bruno, generate the token and trigger create booking in dev", [col])
    c, order, env, prod = got
    assert c == col and env == "dev" and not prod
    assert [r.name for r in order] == ["Get Token", "Create Booking"]


def test_no_request_named_is_a_question_listing_them(col):
    got = bruno.understand("open bruno, generate the token in Example dev and trigger the other curl", [col])
    assert isinstance(got, str) and "Which request in Example" in got and "Create Booking" in got


def test_no_env_named_is_a_question(col):
    got = bruno.understand("bruno: get the token and run create booking", [col])
    assert isinstance(got, str) and "Which environment" in got and "dev" in got


def test_only_lines_asking_to_run_are_bruno_asks():
    assert bruno.is_ask("open bruno and trigger create booking in dev")
    assert not bruno.is_ask("open bruno")
    assert not bruno.is_ask("generate the token for jira")


def test_prod_runs_only_when_he_says_prod(col):
    out = asyncio.run(bruno.run(col, bruno.requests(col)[:1], "prod"))
    assert out.startswith("Not run") and "only run prod when you say prod" in out


def test_a_missing_secret_says_how_to_store_it_and_runs_nothing(col):
    out = asyncio.run(bruno.run(col, bruno.requests(col)[:1], "dev"))
    assert "clientSecret" in out and 'python -m app.keychain set "bruno/Example/dev/clientSecret"' in out


def test_the_run_never_touches_his_env_file_nor_puts_a_secret_on_the_command_line(col, monkeypatch):
    monkeypatch.setattr(bruno, "_secret", lambda key: "s3cret-example" if key.endswith("clientSecret") else "")
    seen = {}

    async def fake_bru(args, cwd):
        env_file = args[args.index("--env-file") + 1]
        seen["args"] = args
        seen["cwd"] = cwd
        seen["text"] = open(env_file).read()
        seen["mode"] = stat.S_IMODE(os.stat(env_file).st_mode)
        seen["dir_mode"] = stat.S_IMODE(os.stat(os.path.dirname(env_file)).st_mode)
        seen["file"] = env_file
        with open(env_file, "a") as f:            # bru writes the token back
            f.write("accessToken: tok-example\n")
        return 0, ("Get Token (200 OK) - 6 ms\ntoken is tok-example\n"
                   "Create Booking (401 Unauthorized) - 2 ms\n│ Requests │ 2 (2 Passed) │\n")
    monkeypatch.setattr(bruno, "_bru", fake_bru)
    order = bruno.understand("bruno get the token and trigger create booking in dev", [col])[1]
    out = asyncio.run(bruno.run(col, order, "dev"))
    assert out == ("Bruno · Example / dev:\n✅ Get Token — 200 (6 ms)\n"
                   "❌ Create Booking — 401 (2 ms)")
    assert "tok-example" not in out and "s3cret" not in out
    assert not any("s3cret" in a for a in seen["args"])
    assert "clientSecret: s3cret-example" in seen["text"] and "vars:secret" not in seen["text"]
    assert seen["mode"] == 0o600 and seen["dir_mode"] == 0o700
    assert not os.path.exists(seen["file"])
    assert (col / "environments" / "dev.bru").read_text() == ENV
    assert seen["cwd"] == col and seen["args"][1:3] == ["Get Token.bru", "Create Booking.bru"]
    with store._connect() as conn:
        detail = conn.execute("SELECT detail FROM outcomes WHERE kind='bruno'").fetchone()[0]
    assert detail == "Get Token=200; Create Booking=401"


def test_a_token_request_that_saves_nothing_is_said_before_running(col, monkeypatch):
    (col / "Get Token.bru").write_text(TOKEN.replace('bru.setEnvVar("accessToken", res.body.access_token);', ""))
    monkeypatch.setattr(bruno, "collections", lambda: [col])
    out = asyncio.run(bruno.ask("bruno get the token and trigger create booking in dev"))
    assert out.startswith("Not run") and "doesn't save the token" in out


def test_only_status_lines_are_kept():
    printed = ("Get Token (200 OK) - 6 ms\n token is abc\n"
               "\x1b[32mList Ports (404 Not Found) - 12 ms\x1b[0m\n")
    assert bruno.results(printed) == [("Get Token", 200, 6), ("List Ports", 404, 12)]


def test_more_than_one_token_request_and_none_named_is_a_question(col):
    (col / "Partner Token.bru").write_text(TOKEN.replace("Get Token", "Partner Token"))
    got = bruno.understand("bruno get the token and trigger create booking in dev", [col])
    assert isinstance(got, str) and got.startswith("Which token request in Example?")
    assert "Get Token" in got and "Partner Token" in got
    named = bruno.understand("bruno run partner token then create booking in dev", [col])
    assert [r.name for r in named[1]] == ["Partner Token", "Create Booking"]
