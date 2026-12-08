"""An empty NAME= in .env means "use the default", never an empty string."""

import os

from app import load_env, memory


def test_an_empty_value_leaves_the_default(tmp_path):
    f = tmp_path / ".env"
    f.write_text("ASTA_LMS_CLI=\nASTA_X_SET=on\nASTA_X_SPACES=   \n")
    env = {}
    load_env(f, env)
    assert env == {"ASTA_X_SET": "on"}
    assert env.get("ASTA_LMS_CLI", "/default/lms") == "/default/lms"


def test_the_real_environment_wins(tmp_path):
    f = tmp_path / ".env"
    f.write_text("ASTA_X_SET=from-file\n")
    env = {"ASTA_X_SET": "from-env"}
    load_env(f, env)
    assert env["ASTA_X_SET"] == "from-env"


def test_the_lms_path_is_never_empty():
    assert memory.LMS_CLI and os.path.basename(memory.LMS_CLI) == "lms"


def test_dotenv_is_loaded_in_one_place():
    from pathlib import Path
    app_dir = Path(__file__).resolve().parents[1] / "app"
    loaders = [p.name for p in app_dir.rglob("*.py") if "load_dotenv(" in p.read_text()]
    assert loaders == []
