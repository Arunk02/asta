"""P3: secrets come from the macOS Keychain; .env keeps only their names."""

import os
import stat

from app import keychain


def _fake_store(monkeypatch, held: dict):
    monkeypatch.setattr(keychain, "enabled", lambda: True)
    monkeypatch.setattr(keychain, "get", lambda name: held.get(name, ""))

    def put(name, value):
        held[name] = value
        return True
    monkeypatch.setattr(keychain, "put", put)


def test_an_empty_name_is_filled_from_the_keychain(monkeypatch):
    _fake_store(monkeypatch, {"JIRA_API_TOKEN": "kc-value"})
    env = {"JIRA_API_TOKEN": ""}
    assert keychain.fill_env(env) == ["JIRA_API_TOKEN"]
    assert env["JIRA_API_TOKEN"] == "kc-value"


def test_a_value_already_set_wins(monkeypatch):
    _fake_store(monkeypatch, {"JIRA_API_TOKEN": "kc-value"})
    env = {"JIRA_API_TOKEN": "from-env"}
    assert keychain.fill_env(env) == []
    assert env["JIRA_API_TOKEN"] == "from-env"


def test_only_secret_names_are_looked_up(monkeypatch):
    _fake_store(monkeypatch, {"ASSISTANT_NAME": "x"})
    env = {}
    keychain.fill_env(env)
    assert "ASSISTANT_NAME" not in env


def test_off_means_no_lookup(monkeypatch):
    monkeypatch.setenv("ASTA_KEYCHAIN", "0")
    called = []
    monkeypatch.setattr(keychain, "get", lambda n: called.append(n) or "v")
    assert keychain.fill_env({}) == [] and called == []


def test_tests_never_read_the_real_keychain():
    assert os.environ.get("ASTA_KEYCHAIN") == "0" and not keychain.enabled()


def test_migrate_moves_filled_secrets_and_blanks_only_them(monkeypatch, tmp_path):
    held = {}
    _fake_store(monkeypatch, held)
    env_file = tmp_path / ".env"
    env_file.write_text("ASSISTANT_NAME=Asta\nJIRA_API_TOKEN=tok-1\nASTA_TOKEN=\n"
                        "# JIRA_API_TOKEN=comment stays\nASTA_TEAMS_WEBHOOK_URL=https://h/x?a=1&b=2\n")
    env_file.chmod(0o644)
    moved, failed = keychain.migrate(env_file)
    assert sorted(moved) == ["ASTA_TEAMS_WEBHOOK_URL", "JIRA_API_TOKEN"] and failed == []
    assert held == {"JIRA_API_TOKEN": "tok-1", "ASTA_TEAMS_WEBHOOK_URL": "https://h/x?a=1&b=2"}
    assert env_file.read_text() == ("ASSISTANT_NAME=Asta\nJIRA_API_TOKEN=\nASTA_TOKEN=\n"
                                    "# JIRA_API_TOKEN=comment stays\nASTA_TEAMS_WEBHOOK_URL=\n")
    assert stat.S_IMODE(os.stat(env_file).st_mode) == 0o600


def test_a_failed_store_leaves_the_value_in_env(monkeypatch, tmp_path):
    monkeypatch.setattr(keychain, "put", lambda n, v: False)
    env_file = tmp_path / ".env"
    env_file.write_text("JIRA_API_TOKEN=tok-1\n")
    moved, failed = keychain.migrate(env_file)
    assert moved == [] and failed == ["JIRA_API_TOKEN"]
    assert env_file.read_text() == "JIRA_API_TOKEN=tok-1\n"


def test_every_server_only_secret_is_kept_in_the_keychain():
    from app import task_fence
    assert set(task_fence.SERVER_ONLY_SECRETS) - {"TELEGRAM_BOT_TOKEN"} <= set(keychain.SECRETS)


def test_the_cli_runs_without_a_double_import_warning():
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-W", "error::RuntimeWarning", "-m", "app.keychain", "nope"],
                       capture_output=True, text=True, env={**os.environ, "ASTA_KEYCHAIN": "0"})
    assert "RuntimeWarning" not in r.stderr
