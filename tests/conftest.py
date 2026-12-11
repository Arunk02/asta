"""No test ever touches the live database.

Most test files already pointed `store.DB_PATH` at a tmp file themselves, but that
is a rule enforced by everyone remembering it — and the one file that forgets does
not fail, it silently writes rows into `data/asta.db`. A stray `pending_offer`
left there is not a test problem: it is a question Asta will ask Arun on his phone
about work that never happened.

So the isolation is global and automatic. Files that set DB_PATH themselves still
work — they just override an already-safe default.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

import pytest

#: Features that are ON by default in production (1 Oct: "make it enable by
#: default and remove from .env"). Tests start with each of them OFF and turn on
#: what they test — the way the suites were written. Set before `app` is
#: imported, so neither the machine's .env nor a module-scoped fixture (the bench
#: runs before any function fixture) can switch one on behind a test's back.
OFF_IN_TESTS = ("ASTA_CI_AUTOFIX", "ASTA_CI_PREFETCH", "ASTA_CLI_MCP", "TEAMS_BRIDGE", "ASTA_ATTENTION", "ASTA_CONTACTS",
                "ASTA_DELIVERY", "ASTA_MEET2", "ASTA_VERIFY", "ASTA_GRAPH", "ASTA_ROUTING",
                "ASTA_EVOLVE", "ASTA_APPS", "ASTA_SCREEN", "ASTA_GRAPHS", "ASTA_RESPOND",
                "ASTA_CHATWATCH", "ASTA_INCOMING", "ASTA_BENCH_NIGHTLY", "ASTA_ASK_BACK",
                "ASTA_THREADS", "ASTA_THREAD_CHECKIN", "ASTA_BROWSER_NO_HTTP2", "ASTA_GRAFANA",
                # No test draws a plan in a real browser unless it asks to.
                "ASTA_PLAN_VISUAL")
for _name in OFF_IN_TESTS:
    os.environ[_name] = "0"
# Never his real secrets in a test: the Keychain is not read.
os.environ["ASTA_KEYCHAIN"] = "0"

from app import store  # noqa: E402


@pytest.fixture(autouse=True)
def _claude_cli_version_is_not_this_machines(monkeypatch):
    """Which flags a Claude command carries depends on the installed CLI
    (claude_cli.lean_flags). A test runs as on a machine without it — the old,
    safe command — unless it says which version it means."""
    from app import claude_cli
    monkeypatch.setattr(claude_cli, "_version", ())


@pytest.fixture(autouse=True)
def _no_repos_outside_the_workspace(monkeypatch):
    """This machine's ~/Projects is not a fixture: a test names the repos it has."""
    from app import worktrees
    monkeypatch.setattr(worktrees, "REPO_DIRS", "")


@pytest.fixture(autouse=True)
def _checkouts_in_the_test_folder(tmp_path, monkeypatch):
    """Task checkouts now live outside the workspace, under ~/.asta-worktrees by
    default — a test's checkout must land in its own temp folder, never there."""
    monkeypatch.setenv("ASTA_WORKTREES_DIR", str(tmp_path / "asta-worktrees"))


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "asta-test.db", raising=False)
    store.init()
    yield


@pytest.fixture(autouse=True)
def _isolated_memory(tmp_path, monkeypatch):
    """Memory notes are files under the checkout. Unpatched, a test that saved
    one wrote into the real memory folder of whichever checkout ran it — the
    live one included (found 17 Nov). Tests that set their own still can."""
    from app import memory
    root = tmp_path / "memory"
    for name, value in {"MEMORY_DIR": root, "FACTS_DIR": root / "facts",
                        "EPISODES_DIR": root / "episodes", "INDEX_FILE": root / "MEMORY.md"}.items():
        monkeypatch.setattr(memory, name, value)
    yield


#: Settings whose value depends on WHEN the suite runs, or on how this particular
#: machine is configured. Same argument as the database above: a rule everybody has
#: to remember is a rule that gets forgotten, and forgetting is silent.
#:
#: This one was found the hard way. `ASTA_QUIET_HOURS=22:00-07:00` is set in the
#: real .env, tests load it, and `flush_held` correctly refuses to push during quiet
#: hours — so three hold-window tests passed all day and failed at 23:42 with an
#: IndexError that says nothing about the clock. A suite that is green at noon and
#: red at midnight teaches people to re-run it rather than read it.
#:
#: Cleared for every test. A test that is ABOUT quiet hours sets the window itself
#: with monkeypatch.setenv, which still works and now states its intent out loud.
_TIME_DEPENDENT_ENV = ("ASTA_QUIET_HOURS",)

#: Settings that decide what a test's FIXTURES mean. Same argument as the clock
#: above, found the same way — by something failing where the real .env is absent.
#:
#: `ASTA_CONTEXT_DIRNAMES=.contmark` is set in Arun's .env, and the context tests
#: build workspaces containing a `.contmark/` directory. So they passed on his
#: laptop and, on the first CI run ever, failed on seven assertions that all said
#: some version of "the context is fine" — because with the default dirname the
#: provider looked for `.asta-context`, found nothing, and reported nothing stale.
#: A green suite that depends on one developer's .env is not a green suite.
#:
#: Cleared for every test. A test that is ABOUT a non-default context directory
#: sets it itself, which states the assumption instead of inheriting it.
_FIXTURE_SHAPING_ENV = ("ASTA_CONTEXT_DIRNAME", "ASTA_CONTEXT_DIRNAMES")

#: Settings this machine PINS that the code under test falls back to. Third
#: member of the same family, and the one that would have bitten next: the model
#: tier is "his stored choice, else the environment", and Arun's .env pins
#: ASTA_CLAUDE_CLI_MODEL=claude-sonnet-5. A test asserting what an unset tier
#: does would therefore pass here and fail on any machine that leaves it blank.
#:
#: `ASTA_RESPOND` joined them the day it was added. It is on in Arun's .env, so
#: with it inherited the responder fired inside attention tests and changed what
#: they observed — three failures whose messages were all about the ledger and
#: none about the responder. A behaviour switched on for one machine is not a
#: behaviour the suite should be silently exercising.
#:
#: `ASTA_GRAPH` chooses the task engine. Inherited, it would move every old-engine
#: task test onto the graph without saying so; the graph's own tests set it. The
#: P3 switches are the same kind of thing — routing, the front desk, the second
#: reviewer and the chat tool set are his machine's choices, not the code's.
_MACHINE_PINNED_ENV = ("ASTA_CLAUDE_CLI_MODEL", "ASTA_TURN_IDLE", "ASTA_RESPOND",
                       "ASTA_CHATWATCH", "ASTA_INCOMING", "ASTA_GRAPH", "ASTA_ROUTING",
                       "ASTA_FRONTDESK", "ASTA_CROSS_REVIEW", "ASTA_CLAUDE_CHAT_TOOLS",
                       "ASTA_CHAT_ALLOW", "ASTA_PUSH_BUDGET", "ASTA_ATTENTION_LEARN",
                       "ASTA_EVOLVE", "ASTA_EVOLVE_L3", "ASTA_COALESCE_SECONDS",
                       "ASTA_ON_DEMAND",
                       # The tunable knobs (app/settings.py). His shell exports
                       # some of these, and a test that pins the module constant
                       # then loses to the environment — machine-dependent, and
                       # silent about it.
                       "ASTA_MAX_PARALLEL_INVESTIGATIONS", "ASTA_ATTENTION_MIN_SEEN",
                       "ASTA_ATTENTION_IGNORE_SHARE")


#: What this machine's .env said, captured before it is cleared. A handful of
#: tests are genuinely ABOUT the live workspace — checking that eval ground truth
#: still matches the lessons it cites — and those need the real directory name
#: back. Handed over through a fixture so the need is declared rather than
#: inherited, and so a test that forgets to ask gets the default like everyone else.
_REAL_CONTEXT_DIRNAMES = {n: os.environ.get(n) for n in
                          ("ASTA_CONTEXT_DIRNAME", "ASTA_CONTEXT_DIRNAMES")}


@pytest.fixture(autouse=True)
def _no_machine_side_effects(monkeypatch):
    """No test touches this Mac's audio devices or its voice server.

    Found by CI on 12 September, and worse than a CI problem. Several call tests
    patched `meetings.set_call_mic`, but the code had moved to
    `call_audio.set_call_mic` — so on Arun's laptop the REAL one ran: the suite
    switched his microphone input to BlackHole and back, and asked the local
    Voicebox to synthesise speech, on every run. It passed here because the
    devices exist and failed on a runner that has neither. A test that passes
    only because it reached into the machine is not a test of the code.

    So both doors are pointed at nothing, for every test. A test ABOUT them
    patches the functions it needs, which states the dependency out loud.
    """
    from app import call_audio, guardrails, voice
    section = guardrails.section
    monkeypatch.setattr(guardrails, "section",
                        lambda name: "" if name == "automatic teams replies" else section(name))
    monkeypatch.setattr(call_audio, "SWITCH_AUDIO", "/nonexistent/SwitchAudioSource")
    monkeypatch.setattr(voice, "BASE", "http://127.0.0.1:9")    # nothing listens on 9
    # Bruno: never his collections, never a real request.
    from app import bruno as _bruno
    monkeypatch.setattr(_bruno, "PREFS", Path("/nonexistent/bruno-preferences.json"))

    async def _no_bru(args, cwd):
        raise AssertionError("a test reached the real bru")
    monkeypatch.setattr(_bruno, "_bru", _no_bru)
    monkeypatch.setattr(_bruno, "_secret", lambda key: "")
    # Posted credentials: a Keychain in memory, never his.
    from app import secrets_in as _secrets_in
    _vault: dict[str, str] = {}
    monkeypatch.setattr(_secrets_in, "_put", lambda n, v: _vault.__setitem__(n, v) is None)
    monkeypatch.setattr(_secrets_in, "_get", lambda n: _vault.get(n, ""))
    # Waking an app opens it on this Mac: every app answers at once in a test.
    from app import app_tasks as _app_tasks

    async def _answers(app):
        return True
    monkeypatch.setattr(_app_tasks, "_answers", _answers)

    async def _start_if_closed(app, path):
        return None
    monkeypatch.setattr(_app_tasks, "_start_if_closed", _start_if_closed)

    async def _classic_outlook():
        return False
    monkeypatch.setattr(_app_tasks, "new_outlook", _classic_outlook)
    # The third door, and the only one that reaches a PERSON: his phone. Five
    # tests once pushed real messages to him on every run of the suite (more
    # than two hundred in three days). The Teams channel is off in every test
    # unless the test turns it on: no chat named, no webhook.
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", "")
    monkeypatch.setenv("ASTA_TEAMS_WEBHOOK_URL", "")
    # The one limit message waits to gather tasks that pause together; a test
    # must not sleep 20 seconds for it.
    monkeypatch.setenv("ASTA_LIMIT_NOTICE_GATHER_SECONDS", "0")
    # The older suites were written when every plan waited for him and new
    # ground was offered before it was looked into. Those remain valid settings
    # and stay pinned here; tests/test_say_it_once.py turns the live defaults on.
    from app import agent as _agent, go as _go, responder as _responder, tasks as _tasks
    monkeypatch.setattr(_go, "APPROVAL_FROM_TIER", 1)
    monkeypatch.setattr(_responder, "LOOK_FOR_WAITING_COLLEAGUE", False)
    # A red CI is re-run once on its own in production; the older lifecycle
    # tests are about what he is told when it is NOT, and no test may reach gh.
    monkeypatch.setattr(_tasks, "CI_AUTO_RERUN", False)
    # The staging tests predate "a send he asked for is his yes"; they are about
    # the draft path, which is still what happens for anything he did not ask
    # for. tests/test_say_it_once.py turns it on.
    monkeypatch.setattr(_agent, "SEND_WHEN_ASKED", False)
    # Older conversation tests count every line sent to a colleague; the
    # "checking, will update you" acknowledgement has its own tests.
    from app import chat_watch as _chat_watch
    monkeypatch.setattr(_chat_watch, "ACKNOWLEDGE", False)
    # Messages in tests are written "now"; the wait for the rest of them has its
    # own tests (test_oct22_wait_till_they_finish).
    monkeypatch.setattr(_chat_watch, "QUIET_SECONDS", 0.0)
    # And the app doors (hands, layer two). These write to his REAL Reminders,
    # Calendar, Notes and Mail — the suite gets an interpreter that does not
    # exist, and a test about a recipe patches the runner it needs.
    from app import apps
    monkeypatch.setattr(apps, "OSASCRIPT", "/nonexistent/osascript")
    monkeypatch.setattr(apps, "SHORTCUTS", "/nonexistent/shortcuts")
    monkeypatch.setenv("ASTA_APPS", "0")
    monkeypatch.setenv("ASTA_SCREEN", "0")
    # The call tests were written against the device chain (BlackHole, the Mac's
    # input). Asta's in-browser microphone is the default live, and has its own
    # tests (test_call_rtc.py), which switch it on themselves.
    monkeypatch.setenv("ASTA_CALL_RTC", "0")
    # A call's warm brain is a real Claude process; tests get none.
    from app import call_mind
    monkeypatch.setattr(call_mind, "CLAUDE", "/nonexistent/claude")
    # His open PRs are read with the real office gh; tests get none.
    from app import prname
    monkeypatch.setattr(prname, "GH", "/nonexistent/gh")
    # The live Asta's Chrome runs on this Mac; its size is not the suite's.
    from app import teams_bridge as _tb
    monkeypatch.setattr(_tb, "profile_mb", lambda: 0.0)
    prname._OPEN.update(at=0.0, lines=[])
    yield


@pytest.fixture(autouse=True)
def _own_guardrails_file(tmp_path, monkeypatch):
    """Every test reads — and may write — a temp copy of the shipped example.

    His `guardrails.md` is real configuration, and the instruction compiler
    APPENDS to it on his yes. A test that exercised that path against the real
    file would edit his rules; one that merely read it would pass on his laptop
    and fail on a runner that only has the example.
    """
    from app import guardrails
    copy = tmp_path / "guardrails.md"
    copy.write_text(guardrails.EXAMPLE_PATH.read_text() if guardrails.EXAMPLE_PATH.exists() else "")
    monkeypatch.setenv("ASTA_GUARDRAILS", str(copy))
    yield


@pytest.fixture(autouse=True)
def _no_wall_clock_dependence(monkeypatch):
    for name in _TIME_DEPENDENT_ENV + _FIXTURE_SHAPING_ENV + _MACHINE_PINNED_ENV:
        if name in OFF_IN_TESTS:
            monkeypatch.setenv(name, "0")
        else:
            monkeypatch.delenv(name, raising=False)
    for name in OFF_IN_TESTS:
        if os.environ.get(name) is None:
            monkeypatch.setenv(name, "0")
    yield


@pytest.fixture
def live_workspace_context(monkeypatch):
    """Restore this machine's real context directory name.

    For the few tests that read Arun's actual workspace rather than a fixture.
    They skip where it is absent — which is every CI runner — so restoring the
    name costs nothing there and is the difference between measuring the real
    thing and measuring a default that matches no directory on disk.
    """
    restored = False
    for name, value in _REAL_CONTEXT_DIRNAMES.items():
        if value:
            monkeypatch.setenv(name, value)
            restored = True
    # Yields whether there was anything to restore, so a test can skip rather
    # than validate against a default that matches no directory on disk. Without
    # this the ground-truth test read the generic AGENTS.md fallback — non-empty,
    # so its "skip if empty" guard did not fire — and asserted against text that
    # was never going to contain the facts it was checking for.
    yield restored


@pytest.fixture(autouse=True)
def _a_workspace_to_run_code_in(request, tmp_path, monkeypatch):
    """A registered workspace for the whole suite.

    Code tasks now REFUSE to run without one — `tasks.code_cwd` raises rather
    than falling back to Asta's own root, because that fallback is how a task
    with no workspace once ran real git commands in this repository and moved a
    branch carrying five unpushed commits.

    Most task tests were written when the fallback existed and create their tasks
    with `workspace=None`. Rather than teach every one of them about workspaces,
    the suite gets a real registered one pointing at a tmp directory — which is
    also the right default: a test that runs a code task somewhere unspecified
    should land somewhere disposable, never in the working tree.
    """
    from app import workspace as workspace_mod, workspace_tools
    # The registry's OWN tests exercise this view — add/get/remove and the
    # "known workspaces" listing — so they must see the real thing, not a stub.
    if request.module.__name__.endswith("test_workspace"):
        yield None
        return
    root = tmp_path / "test-workspace"
    root.mkdir(parents=True, exist_ok=True)
    # BOTH modules, because `workspace_tools` re-exports the name at import time:
    # patching only `app.workspace` leaves `tasks` looking at the real registry,
    # and a code task resolving `None` would then land in Arun's actual booking
    # workspace. Same rule as the database — no test reaches live state.
    stub = {"test-workspace": root}
    monkeypatch.setattr(workspace_mod, "WORKSPACES", stub, raising=False)
    monkeypatch.setattr(workspace_tools, "WORKSPACES", stub, raising=False)
    yield root


@pytest.fixture(autouse=True)
def _no_carried_over_browser():
    """No test inherits another test's Teams browser.

    The bridge now keeps ONE context alive across operations — that is the whole
    2.49-seconds-per-operation fix. Module-level state, so a test that stubs the
    launcher leaves its fake in the pool and the next test silently reuses it,
    failing somewhere unrelated to the change that broke it. Same argument as the
    database and the speech cache.
    """
    from app import teams_bridge
    teams_bridge._POOL.clear()
    yield
    teams_bridge._POOL.clear()


@pytest.fixture(autouse=True)
def _no_carried_over_speech():
    """Each test synthesises its own audio.

    Speech is cached by (voice, text) so a call never pays to say "let me check
    that" twice — which is the whole latency fix, and exactly wrong between
    tests. A line one test spoke is served from memory in the next, the `speak`
    monkeypatch is never called, and the assertion fails somewhere unrelated to
    the change that broke it. Same argument as the database above.
    """
    from app import meetings
    meetings._VOICE_CACHE.clear()
    yield
    meetings._VOICE_CACHE.clear()


@pytest.fixture(autouse=True)
def _no_live_brains(monkeypatch):
    block_live_brains(monkeypatch)
    yield


def block_live_brains(monkeypatch) -> None:
    """No test may spend money or spawn a subprocess to reach a model.

    A plain function as well as the autouse fixture: a module-scoped fixture
    runs BEFORE every function-scoped guard, so it must call this itself. The
    workworld bench did not, and with LM Studio up it spent 9 minutes on real
    generations and wrote what they "learned" into the repo's skills/.

    `cheap_complete` escalates past the local model to an API key and then to a
    CLI subscription, which is the right behaviour in production and completely
    wrong in a test: one assertion quietly launched a real `copilot -p` and the
    suite went from 22 seconds to 76. Worse than the delay is what it means —
    tests that reach live brains bill real money, need network, and fail for
    reasons that have nothing to do with the code under test.

    Blocked here rather than per file, for the same reason DB_PATH is: a rule
    everyone has to remember is a rule that gets forgotten once. A test that
    genuinely wants the paid path patches these back itself.
    """
    from app import agent as agent_mod

    def _no_api():
        raise RuntimeError("tests must not reach a hosted model")

    async def _no_cli(*a, **k):
        raise RuntimeError("tests must not spawn a CLI brain")

    monkeypatch.setattr(agent_mod, "best_model_name", _no_api, raising=False)
    for mod in ("copilot_cli", "claude_cli"):
        with contextlib.suppress(ImportError, AttributeError):
            monkeypatch.setattr(f"app.{mod}.one_shot", _no_cli, raising=False)
    # The LOCAL model too, and it was the one gap in this rule. It costs nothing
    # per call, so it never looked like something to seal — but LM Studio is up
    # on this machine, so a test that reached it made a real HTTP request and
    # waited on a real generation. When the completion budget briefly rose from
    # 120s to 300s the whole suite wedged at 89% on one of them: no output, no
    # CPU, no failure. A test that reaches a live model is unbounded whether or
    # not anyone is billed for it.
    monkeypatch.setattr("app.memory.local_llm_model", lambda: None, raising=False)


# --- tests about THIS machine's install --------------------------------------
#
# A few tests assert facts about Arun's real setup rather than about code: that
# booking is the only registered workspace, that each of his repos has a verify
# command, that the eval cases are grounded in lessons that still say what they
# cited. They are worth having — they catch his configuration drifting — and they
# cannot hold anywhere else, because everything they read lives under `data/`,
# which is gitignored for holding the database, OAuth tokens and session cookies.
#
# So they SKIP off this machine instead of failing. That distinction matters: a
# red CI run that means "this is not Arun's laptop" trains people to ignore red
# runs, which is worth more than the tests are.

def _needs(path: str, why: str):
    from pathlib import Path as _P
    if not _P(path).exists():
        pytest.skip(f"{why} — {path} is gitignored and absent here")


@pytest.fixture
def live_verify_commands():
    """His per-repo verify commands. Local-only: they name work repos."""
    _needs("data/verify-commands.json", "no verify commands on this machine")
    yield


@pytest.fixture
def live_eval_cases():
    """The grounded eval cases. Local-only: they quote internal names."""
    from app import evals
    if not evals.load():
        pytest.skip("no eval cases on this machine — data/evals/ is gitignored")
    yield


@pytest.fixture
def live_workspaces():
    """His registered workspaces, which live in the gitignored data/ config."""
    from app.workspace import registry
    if not list(registry.all_workspaces()):
        pytest.skip("no workspaces registered on this machine")
    yield


#: The two edges a test must never actually cross.
#:
#: Found the way these always are. A test wrote a stub for `meetings` that did not
#: take — `from . import meetings` resolves the package ATTRIBUTE, not the
#: `sys.modules` entry a `setitem` had replaced — so the real call path ran:
#: `set_call_mic` switched Arun's system input to BlackHole and left it there, and
#: the next Teams call he takes has no working microphone. It got as far as opening
#: a browser before the test timed out. Nothing dialled, that time.
#:
#: `app.sandbox` already had this guarantee and the bench already used it. The test
#: suite — which runs two thousand times more often — did not.
#:
#: Guarding the EDGES rather than the named operations, because the first attempt
#: blocked `call_person`, `join` and `set_call_mic` themselves and broke twenty
#: tests whose whole subject is that machinery. Those tests mock the layer below;
#: this is that layer:
#:
#:   teams_bridge._launch   no browser, so nothing can be dialled or typed
#:   meetings.SWITCH_AUDIO  a path that does not exist, so his input cannot move
#:
#: A test about either patches it itself, which still works and says so out loud.
@pytest.fixture(autouse=True)
def _no_outward_moves(monkeypatch):
    from app import meetings, teams_bridge

    async def _no_browser(*_a, **_k):
        raise AssertionError(
            "teams_bridge._launch was called for real in a test — that opens a "
            "browser on Arun's machine and can dial a colleague. Patch it.")

    monkeypatch.setattr(teams_bridge, "_launch", _no_browser)
    monkeypatch.setattr(meetings, "SWITCH_AUDIO",
                        "/nonexistent/SwitchAudioSource-blocked-in-tests")


@pytest.fixture(autouse=True)
def _no_real_project_knowledge(monkeypatch, tmp_path):
    """Tests never read the live workspace's repo summaries: the project
    knowledge starts empty; a test that needs some brings its own."""
    from app import project_knowledge
    monkeypatch.setattr(project_knowledge, "_repo_files", lambda workspace: [])
    project_knowledge._REPOS.clear()
    project_knowledge._VOCAB.update(words=None, at=0.0)
    yield
    project_knowledge._REPOS.clear()
    project_knowledge._VOCAB.update(words=None, at=0.0)


@pytest.fixture(autouse=True)
def _proof_check_passes_through(request, monkeypatch):
    """The proof check (`review_proof.check_pr`) reads GitHub and asks a model; a test
    of staging or posting is not a test of that. It has its own tests, which mark
    themselves `real_proof_check`."""
    if request.node.get_closest_marker("real_proof_check"):
        return
    from app import review_proof

    async def passes(findings, action, pr, workspace, repo=""):
        return findings, action, []
    monkeypatch.setattr(review_proof, "check_pr", passes)

    async def no_needs(meta, workspace, repo_dir):
        return ""
    monkeypatch.setattr(review_proof, "needs", no_needs)


def pytest_configure(config):
    config.addinivalue_line("markers", "real_proof_check: run the real review proof check")
