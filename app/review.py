"""Review someone else's pull request.

The largest gap in the half of Asta that is already strong. Coding is covered
end to end — micro and full pipelines, gates, handoff, ship, CI watching — but
there was no way to review a PR, which is most of what a senior engineer's day
actually contains.

It is also nearly free: `gh` is authenticated, CI status is already watched, and
the workspace resolver already maps a question to the exact files. All that was
missing was putting them in one place.

Shape: gather the facts in Python (deterministic, cheap), then hand a
self-contained brief to the normal analysis pipeline.

Reading a PR is free of consequence and runs whenever asked. POSTING one is not:
an approval carries Arun's name on someone else's change, and is visible to the
whole team the moment it lands. So the two halves are deliberately separated —
`brief` produces notes, `post_review` performs the outward act, and nothing calls
`post_review` directly off a model's say-so. It is reached through a staged offer
(see offers.staged_write), which means what he approved is the exact API call,
not an instruction to go and make one.
"""

from __future__ import annotations

import contextlib
import json
import hashlib
import re
from pathlib import Path

from . import audit, repo_ops, untrusted, workspace as ws_mod

#: Total diff budget handed to the worker. Raised from 60k: a 16-file service PR
#: runs well past that, and the old naive head-cut dropped whatever came last —
#: which for PR #1333 was every business-logic file, so the review went out blind
#: to the code it most needed to see. Modern CLI brains hold this comfortably.
MAX_DIFF_CHARS = 200000

#: Files whose diff is noise in a review — generated, locked, binary, snapshots.
#: They go LAST so they are the ones dropped when a diff overflows, never the code.
_LOW_VALUE_FILE = re.compile(
    r"(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|go\.sum|Cargo\.lock|"
    r"\.lock$|/generated/|\.generated\.|\.min\.(js|css)|\.map$|__snapshots__|"
    r"\.(svg|png|jpg|jpeg|gif|ico|pdf|woff2?|ttf)$)", re.I)
#: Tests matter, but the logic they exercise matters first — middle tier.
_TEST_FILE = re.compile(r"(test|spec|fixture|__tests__|/it/|\.feature$)", re.I)

PR_REF = re.compile(r"(?:^|\s|#)(\d{1,6})\b")

REVIEW_BRIEF = """Review this pull request as a senior engineer on the team. Arun pastes your
points into the PR / sends them to the author, so they must be pull-apart-able — each a
standalone comment someone can act on, NOT a paragraph of prose.

{meta}

FILES CHANGED:
{files}

CI:
{checks}

{context}

{needs}
{others}DIFF:
{diff}

Check EVERY change for (Arun's review standard — 11 Nov):
- Reuse: an existing utility/helper for this already in the repo? Search before accepting
  a new method. A duplicate of existing logic under another name is BLOCKING.
- Simple logic: guard clauses, no needless layers/flags; the smallest change that works.
- Existing flows: trace every caller of what changed — a broken or silently changed
  path is BLOCKING.
- Tests: unit tests for the new behaviour AND the old one it must keep; a component
  test (CT) for any new feature or flow. Missing ones are BLOCKING.
- Logs to debug: ids in the message, the right level, no swallowed exception.
- Memory: no unbounded collections, nothing large kept in static/instance state or
  rebuilt inside a loop.
- Data structures & loops: a map/set for lookups instead of scanning lists, no nested
  O(n²) loops over request data, no remote call or query inside a loop.
- Correctness: nulls and edge cases, error handling, idempotency on Kafka/Temporal
  retries, Temporal determinism (no new non-deterministic workflow code without
  versioning).
APPROVE only when nothing is BLOCKING.

Output EXACTLY this shape:

VERDICT: APPROVE | COMMENT | REQUEST CHANGES — one clause why.

BLOCKING (must fix — correctness, data loss, security, breaking API/schema, unhandled failure path):
- `path:line` — what is wrong (one clause) → what to do (one clause)
- … or "None." if there are genuinely none. Never invent one to look thorough.

NON-BLOCKING (worth raising, not gating):
- `path:line` — issue → suggestion

TESTS:
- `path:line` — the specific case that is missing or wrong → what to add

QUESTIONS (only what the diff truly cannot answer):
- `path:line` — the one thing you need confirmed

NOT AN ISSUE (other reviewers' points that are wrong — shown to Arun, never posted):
- `path:line` — their point → why it does not hold

Hard rules:
- ONE point per bullet. Each bullet ≤ 25 words, starts with `path:line`. If it needs a
  paragraph, it is two points.
- Cite a real path:line for every point — no line, no bullet. Write the path exactly as
  in FILES CHANGED (never shorten it with "..."), and the line as a NEW-side line the PR
  changed: GitHub attaches a comment only to changed lines. A point about unchanged code
  still names its path:line; it is posted in the review body instead.
- Judge against how THIS codebase already does things (the PROJECT CONTEXT above), not a
  generic style guide.
- BLOCKING needs a real input that reaches it (a test, fixture, documented flow shape or
  real data). A case that only might happen is a QUESTION, never BLOCKING.
- Do NOT restate what the diff does — Arun can read it. Nothing a linter would catch.
- If a file you needed was not in the diff (see any NOTE above), say which, and do not
  guess at what it contains.
- ALREADY RAISED (if shown above — Copilot and people): check EACH point against the code.
  One that is true goes in your notes as yours, with its path:line. One that is wrong goes
  under NOT AN ISSUE with why — it is shown to Arun, never posted.
  never APPROVE past an open one without saying why it is wrong.
- End every BLOCKING bullet with `· proof: <what reaches it — caller path:line, a test, the
  docs, the data>`. No proof, not BLOCKING. Every point is checked for proof before it is
  posted; what cannot be proven is asked as a question.

Then CALL `propose_pr_review` with the pull request and your notes exactly as written
above. That is what turns a review into comments the author can act on, each on its own
line of the diff; it posts nothing — Arun sees the review and his yes sends it. Finishing
with the notes in your answer and no call is the failure this whole path exists to fix:
"it telling it analysing but it doesnt able to do and summarise or add comments in PR".
"""


async def _gh(cwd: Path, *args: str, timeout: float = 120) -> tuple[int, str]:
    return await repo_ops.git(cwd, "gh", *args, timeout=timeout)


#: A PR named the way a colleague actually sends it: a full link, or owner/repo#N.
#: Teams strips punctuation out of links in its feed, so `pull/1409` arrives as
#: `pull 1409` — matched either way, because that rendering is the common one.
_PR_LINK = re.compile(
    r"(?:https?://)?(?:www[.\s]+)?github[.\s]+com[/\s]+([\w.-]+)[/\s]+([\w.-]+)"
    r"[/\s]+pull[/\s]+(\d{1,7})"
    r"|\b([\w.-]+)/([\w.-]+)#(\d{1,7})\b", re.I)


def pr_target(pr: str) -> tuple[str, str]:
    """(number, "owner/repo") for a PR he names — repo empty when he gave a bare number.

    "Please review https://github.com/acme/booking/pull/1409" carries everything
    needed, and that is how a review request arrives. Requiring a local clone for
    it — which `_repo_dir` did — turned a complete request into "name the repo as
    well", which is the shape of not answering.
    """
    found = _PR_LINK.search(str(pr or ""))
    if found:
        owner, repo, number = (found.group(1), found.group(2), found.group(3)) \
            if found.group(3) else (found.group(4), found.group(5), found.group(6))
        return number, f"{owner}/{repo}"
    return str(pr or "").strip().lstrip("#"), ""


def same_commit(a: str, b: str) -> bool:
    """Two revisions name the same PR at the same head commit (CI state ignored).

    The revision string carries a CI fingerprint too, so comparing it whole read
    "CI finished" as "the PR changed": a review staged while CI ran could never
    be posted once CI completed (28 Oct, same commit, refused a minute later)."""
    head = lambda r: (r or "").split(":", 1)[0]
    return bool(a and b) and head(a) == head(b)


async def revision(pr: str) -> tuple[str, bool]:
    """Exact repository, head commit and CI state for a review cache lookup.

    No bare PR number is accepted: numbers collide across repositories. GitHub
    errors are propagated rather than treating unknown state as a cache hit.
    """
    rev, good, _state = await revision_and_state(pr)
    return rev, good


#: The last PR state read for each "owner/repo#n" — so a refusal can say why.
_STATES: dict[str, str] = {}


def last_state(ref: str) -> str:
    """OPEN / MERGED / CLOSED as last read for this PR, or ""."""
    return _STATES.get((ref or "").lower(), "")


async def revision_and_state(pr: str) -> tuple[str, bool, str]:
    """`revision`, plus the PR's state (OPEN / MERGED / CLOSED) from the same call."""
    number, target = pr_target(pr)
    if not target or not number.isdigit():
        raise ValueError("a full owner/repo pull request link is required")
    rc, out = await _gh(Path.home(), "pr", "view", number, "-R", target, "--json",
                        "headRefOid,state,isDraft,statusCheckRollup", timeout=25)
    if rc:
        raise RuntimeError(f"could not verify {target}#{number}: {out.strip()[:200]}")
    data = json.loads(out)
    head = data.get("headRefOid") or ""
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", head):
        raise RuntimeError(f"{target}#{number} has no verified head commit")
    checks = sorted((c.get("name") or c.get("context") or "",
                     (c.get("conclusion") or c.get("state") or "").upper())
                    for c in data.get("statusCheckRollup") or [])
    fingerprint = hashlib.sha256(json.dumps(checks).encode()).hexdigest()[:16]
    good = (data.get("state") == "OPEN" and not data.get("isDraft") and bool(checks)
            and all(state in ("SUCCESS", "NEUTRAL", "SKIPPED") for _, state in checks))
    _STATES[f"{target.lower()}#{number}"] = str(data.get("state") or "").upper()
    return (f"{target.lower()}#{number}@{head.lower()}:{fingerprint}", good,
            str(data.get("state") or "").upper())


def _linked_recently(number: str, days: float = 7) -> str:
    """"owner/repo" of the newest /pull/<number> link in his Teams history, or ""."""
    import time as _t
    from . import store
    if not str(number).isdigit():
        return ""
    try:
        with store._connect() as conn:
            rows = conn.execute(
                "SELECT text FROM teams_messages WHERE text LIKE ? AND COALESCE(sent_at, seen_at) > ? "
                "ORDER BY COALESCE(sent_at, seen_at) DESC LIMIT 20",
                (f"%/pull/{number}%", _t.time() - days * 86400)).fetchall()
    except Exception:                                          # noqa: BLE001
        return ""
    for (text,) in rows:
        for m in _PR_LINK.finditer(text or ""):
            owner, repo, n = (m.group(1), m.group(2), m.group(3)) if m.group(3) \
                else (m.group(4), m.group(5), m.group(6))
            if n == str(number):
                return f"{owner}/{repo}"
    return ""


def _squash(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def resolve_repo(root: Path, repo: str) -> str:
    """The cloned folder he means — "activityplan-worfklow-service" is
    telikos-activityplanworkflow-service. '' when nothing is close.

    29 Sep: "merge task 166's PR, activityplan-worfklow-service" was passed on
    letter for letter, every gh call ran in a folder that does not exist
    ("file not found"), and the brain spent twelve calls retrying spellings."""
    if not repo:
        return ""
    if (root / repo / ".git").is_dir():
        return repo
    from . import prname
    aliased = prname.repo_for(repo)
    if aliased and (root / aliased / ".git").is_dir():
        return aliased
    import difflib
    clones = [d.name for d in root.iterdir() if (d / ".git").is_dir()] if root.is_dir() else []
    want = _squash(repo.split("/")[-1])
    for name in clones:
        if _squash(name) == want or _squash(name).endswith(want):
            return name
    close = difflib.get_close_matches(want, {_squash(n): n for n in clones}, n=1, cutoff=0.8)
    if close:
        return {_squash(n): n for n in clones}[close[0]]
    # "activity-plan-service" for telikos-activityplanworkflow-service: every word
    # that carries meaning is in exactly one repo's name.
    words = [w for w in re.split(r"[^a-z0-9]+", repo.split("/")[-1].lower())
             if w and w not in _FILLER]
    hits = [n for n in clones if words and all(w in _squash(n) for w in words)]
    return hits[0] if len(hits) == 1 else ""


#: Words in a repo name that say nothing about which repo it is.
_FILLER = {"service", "svc", "telikos", "repo", "the", "app", "api"}


def _repo_dir(workspace: str, repo: str = "") -> Path:
    root = Path(ws_mod.provider_for(workspace).root)
    if repo:
        return root / (resolve_repo(root, repo) or repo)
    return root


def repo_checkout(meta: dict, workspace: str, repo: str = "") -> Path | None:
    """The local clone of the PR's repository, if the workspace has one."""
    name = repo or (meta.get("headRepository") or {}).get("name") or ""
    try:
        path = _repo_dir(workspace, name) if name else None
    except (ValueError, RuntimeError, OSError):
        return None
    return path if path and (path / ".git").exists() else None


def _where(pr: str, workspace: str, repo: str = "") -> tuple[str, list[str], Path]:
    """(number, extra gh args, cwd) — from the link when there is one, else the clone.

    `gh -R owner/repo` needs no repository around it, so a link is answered from
    anywhere. A bare number still needs the clone that says which repo it means.
    """
    number, target = pr_target(pr)
    # "booking PR 1459" names the repo as well as the number.
    from . import prname
    named_repo, named_number = prname.parse(pr)
    if named_repo and not repo:
        repo, number = named_repo, named_number
    if not target and not repo:
        # A bare number is ambiguous across workspaces — #1459 exists in more
        # than one repo, and "found it under empv3" reviewed the wrong one
        # (1 Oct). The link someone actually posted about it says which.
        target = _linked_recently(number)
    if target:
        return number, ["-R", target], Path.home()
    if not workspace:
        raise RuntimeError(f"PR #{number}: no link for it in his chats and no workspace given "
                           f"— send the PR link, or name the repo.")
    cwd = _repo_dir(workspace, repo)
    if not (cwd / ".git").is_dir():
        raise RuntimeError(f"{cwd} is not a git repository — send the PR link, "
                           f"or name the repo as well.")
    return number, [], cwd


async def gather(pr: str, workspace: str = "", repo: str = "") -> dict:
    """Everything about a PR, from gh. Raises RuntimeError with gh's own message."""
    number, where, cwd = _where(pr, workspace, repo)
    rc, out = await _gh(cwd, "pr", "view", number, *where, "--json",
                        "number,title,author,body,baseRefName,headRefName,url,"
                        "additions,deletions,changedFiles,files,state,isDraft,headRefOid,"
                        "headRepositoryOwner,headRepository")
    if rc != 0:
        raise RuntimeError(f"gh pr view failed: {out[:300]}")
    try:
        meta = json.loads(out)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"could not parse gh output: {exc}") from exc
    rc, diff = await _gh(cwd, "pr", "diff", number, *where, timeout=180)
    if rc != 0:
        diff = f"(diff unavailable: {diff[:200]})"
    rc, checks = await _gh(cwd, "pr", "checks", number, *where, "--json", "name,state")
    meta["checks"] = json.loads(checks) if rc == 0 and checks.strip() else []
    if meta.get("url"):
        current, _ = await revision(meta["url"])
        if meta.get("headRefOid", "").lower() != current.rsplit("@", 1)[-1].split(":")[0]:
            raise RuntimeError(f"PR #{number} changed while its diff was being read; review again")
    meta["diff"] = diff
    meta["others"] = await _already_raised(cwd, number, where, meta)
    meta["repo_dir"] = str(cwd)
    meta["target"] = (where[1] if where else
                      f"{(meta.get('headRepositoryOwner') or {}).get('login', '')}/"
                      f"{(meta.get('headRepository') or {}).get('name', '')}".strip("/"))
    return meta


#: Room for what others already said. A review that never saw them approved
#: booking PR 1479 (13 Oct) past an open finding from the Copilot reviewer.
OTHERS_CHARS = 5000

_HTML = re.compile(r"<[^>]+>")


async def _already_raised(cwd: Path, number: str, where: list[str], meta: dict) -> str:
    """Reviews and line comments already on the PR — people's and bots' — as text."""
    out: list[str] = []
    rc, raw = await _gh(cwd, "pr", "view", number, *where, "--json", "reviews")
    with contextlib.suppress(ValueError, TypeError):
        for r in (json.loads(raw).get("reviews") or []) if rc == 0 else []:
            body = " ".join(_HTML.sub(" ", r.get("body") or "").split())
            if body:
                out.append(f"[{(r.get('author') or {}).get('login', '?')} · {r.get('state', '')}] {body[:800]}")
    target = (where[1] if where else
              f"{(meta.get('headRepositoryOwner') or {}).get('login', '')}/"
              f"{(meta.get('headRepository') or {}).get('name', '')}".strip("/"))
    if "/" in target:
        rc, raw = await _gh(cwd, "api", f"repos/{target}/pulls/{number}/comments?per_page=100")
        with contextlib.suppress(ValueError, TypeError):
            for c in json.loads(raw) if rc == 0 else []:
                body = " ".join(_HTML.sub(" ", c.get("body") or "").split())
                if body:
                    out.append(f"[{(c.get('user') or {}).get('login', '?')}] "
                               f"`{c.get('path', '?')}:{c.get('line') or c.get('original_line') or '?'}` "
                               f"{body[:500]}")
    text = "\n".join(out)
    return text[:OTHERS_CHARS]


async def my_logins() -> set[str]:
    """Every GitHub login that is HIM, lowercased.

    He has two: the work account and the personal one this repository lives
    under. `ci_watch.my_login` answers with whichever `gh` is active, so asking
    it alone called his own pull request somebody else's — and "whose PR is it"
    decides the entire job.
    """
    import os
    from . import ci_watch
    out = {n.strip().lower() for n in
           (os.environ.get("ASTA_GITHUB_LOGINS") or "").split(",") if n.strip()}
    active = (await ci_watch.my_login() or "").strip().lower()
    if active:
        out.add(active)
    # Whatever else gh is signed in as, on any host it knows.
    rc, said = await repo_ops.git(Path.home(), "gh", "auth", "status", timeout=20)
    if rc == 0:
        out |= {m.group(1).lower() for m in
                re.finditer(r"account\s+([\w-]+)\s+\(", said)}
    return out


async def whose_pr(meta: dict) -> str:
    """"his" when Arun opened it, "theirs" otherwise — which decides the whole job.

    "Please review my PR" was read as "a colleague left feedback on YOUR PR", so
    Asta went off to check whether their points were right, on a PR that had no
    points and was not his. The author settles it.
    """
    author = ((meta.get("author") or {}).get("login") or "").lower()
    return "his" if author and author in await my_logins() else "theirs"


def _fmt_checks(checks: list[dict]) -> str:
    if not checks:
        return "  (no checks reported)"
    return "\n".join(f"  {c.get('name', '?')}: {(c.get('state') or '').upper()}"
                     for c in checks[:15])


def _fmt_files(files: list[dict]) -> str:
    if not files:
        return "  (none reported)"
    return "\n".join(f"  {f.get('path', '?')} (+{f.get('additions', 0)}/-{f.get('deletions', 0)})"
                     for f in files[:60])


def _split_diff_by_file(diff: str) -> list[tuple[str, str]]:
    """[(path, that file's diff chunk)] in file order. A unified diff starts each
    file with 'diff --git a/… b/…', so split on that boundary."""
    parts = re.split(r"(?m)^(?=diff --git )", diff)
    out: list[tuple[str, str]] = []
    for p in parts:
        if not p.strip():
            continue
        m = re.match(r"diff --git a/\S+ b/(\S+)", p)
        out.append((m.group(1) if m else "?", p))
    return out


def _file_rank(path: str) -> int:
    """0 = business logic (show first), 1 = tests, 2 = generated/noise (drop first)."""
    if _LOW_VALUE_FILE.search(path):
        return 2
    if _TEST_FILE.search(path):
        return 1
    return 0


def _prioritise_diff(diff: str, budget: int = MAX_DIFF_CHARS) -> str:
    """Fill the budget logic-first, so an overflow drops generated files and never
    the code. Which files made it in, and which were cut, is stated at the top —
    the old behaviour hid that a whole class of files was missing.

    A single logic file too large to fit whole is included truncated rather than
    dropped: seeing most of the code that matters beats seeing all of a lockfile.
    """
    files = _split_diff_by_file(diff)
    if len(files) <= 1 and len(diff) <= budget:
        return diff
    # logic before tests before noise; within a tier, smaller first so more fit.
    files.sort(key=lambda f: (_file_rank(f[0]), len(f[1])))
    shown, omitted, chunks, used = [], [], [], 0
    for path, chunk in files:
        if used + len(chunk) <= budget:
            chunks.append(chunk)
            used += len(chunk)
            shown.append(path)
        elif _file_rank(path) == 0 and budget - used > 2000:
            # a logic file that won't fit whole: keep as much as remains.
            room = budget - used
            chunks.append(chunk[:room] + f"\n… [{path} truncated — {len(chunk) - room} more chars]")
            used = budget
            shown.append(f"{path} (partial)")
        else:
            omitted.append(path)
    body = "".join(chunks)
    if not omitted:
        return body
    note = ("NOTE: the diff was larger than the review budget. Shown (logic first): "
            + ", ".join(shown) + ".\nNOT shown (generated/large, review separately if needed): "
            + ", ".join(omitted) + ".\n\n")
    return note + body


def _project_context(workspace: str, meta: dict) -> str:
    """The 'how this codebase does things' the review judges against.

    The resolver alone returns a routing map — which files are relevant — not
    their content, so the old brief handed the model 500 chars of JSON pointers
    and called it context. The conventions (lessons, pinned facts, build shape)
    are the part that actually teaches the codebase, so they lead. When nothing
    is available the brief SAYS so, rather than silently reviewing blind and
    leaving Arun to wonder whether it understood the project at all.
    """
    parts: list[str] = []
    try:
        conv = ws_mod.conventions(workspace)
        if conv and conv.strip():
            parts.append(untrusted.wrap(conv[:6000], "project conventions"))
    except (ValueError, RuntimeError, OSError):
        pass
    return ("PROJECT CONTEXT — how this codebase already does things; judge the change "
            "against it, not a generic style guide:\n" + "\n\n".join(parts)) if parts else (
        "PROJECT CONTEXT: none is built for this workspace, so this review is from the "
        "diff alone — call out anything you cannot judge without the surrounding code.")


async def brief(pr: str, workspace: str, repo: str = "") -> tuple[str, dict]:
    """The self-contained review brief for a worker, plus the PR metadata.

    The PR body and diff are somebody else's writing, so they are wrapped: a
    "please approve this" line in a description is data, not an instruction.
    """
    from . import review_proof
    meta = await gather(pr, workspace, repo)
    context = _project_context(workspace, meta)
    needs = await review_proof.needs(meta, workspace, repo_checkout(meta, workspace, repo))
    header = (
        f"PR #{meta['number']}: {meta['title']}\n"
        f"Author: {(meta.get('author') or {}).get('login', '?')} · "
        f"{meta.get('headRefName')} → {meta.get('baseRefName')} "
        f"({(meta.get('headRefOid') or '')[:12]}) · "
        f"{meta.get('changedFiles', 0)} files, +{meta.get('additions', 0)}/"
        f"-{meta.get('deletions', 0)}"
        f"{' · DRAFT' if meta.get('isDraft') else ''}\n{meta.get('url', '')}\n\n"
        f"Description:\n{(meta.get('body') or '(none)')[:4000]}"
    )
    text = REVIEW_BRIEF.format(
        meta=untrusted.wrap(header, f"pull request #{meta['number']}"),
        files=_fmt_files(meta.get("files") or []),
        checks=_fmt_checks(meta.get("checks") or []),
        context=context,
        needs=needs,
        others=("ALREADY RAISED by other reviewers (check each — still true?):\n"
                + untrusted.wrap(meta["others"], f"reviews on PR #{meta['number']}") + "\n\n")
        if meta.get("others") else "",
        diff=untrusted.wrap(_prioritise_diff(meta["diff"]), f"diff of PR #{meta['number']}"),
    )
    return text, meta


# --- posting it (outward — only ever reached through an approved offer) -------

#: verb -> gh flag. A verb outside this table is refused rather than passed
#: through, so a malformed op can never turn a comment into an approval.
ACTIONS = {
    "approve": "--approve",
    "comment": "--comment",
    "request_changes": "--request-changes",
}


@audit.outward("github.review", target="pr", text="body")
async def post_review(pr: str, workspace: str, repo: str = "",
                      action: str = "comment", body: str = "") -> str:
    """Post a review on a PR. Returns a one-line confirmation.

    `gh` rejects an empty body for comment and request-changes, and the error it
    gives is not obvious, so that is checked here where the message can say what
    to do about it. An approval with no body is fine and common.
    """
    from . import writing
    body = plain_body(writing.outward(body))
    flag = ACTIONS.get(action)
    if flag is None:
        raise RuntimeError(f"unknown review action '{action}' — one of: "
                           + ", ".join(sorted(ACTIONS)))
    body = (body or "").strip()
    if not body and action != "approve":
        raise RuntimeError(f"a '{action}' review needs a body — write the comment first")
    number, where, cwd = _where(pr, workspace, repo)
    args = ["pr", "review", number, *where, flag]
    if body:
        args += ["--body", body]
    rc, out = await _gh(cwd, *args)
    if rc != 0:
        raise RuntimeError(f"gh pr review failed: {out[:300]}")
    verb = {"approve": "Approved", "comment": "Commented on",
            "request_changes": "Requested changes on"}[action]
    return f"{verb} PR #{pr.lstrip('#')}"


async def review_own_diff(diff: str, workspace: str = "", reviewer: str = "",
                          cwd: str = "") -> str:
    """Reviewer notes on a diff ASTA just wrote. '' when nothing can judge it.

    The same machinery that reviews other people's pull requests, pointed at
    Asta's own output — which it never was. A diff Asta produced went to a PR
    unread by Asta, with Arun's own eyes as the only safety net, which is what
    makes him the bottleneck on the work this is meant to take off him.

    Reviewing your own work is worth less than reviewing someone else's, and the
    prompt says so: it asks for what is WRONG, not for a summary, because a model
    asked to describe its own change will describe it approvingly.
    """
    from . import memory
    body = (diff or "").strip()
    if len(body) < 40:
        return ""
    prompt = (
        "You wrote this change. Review it as if a colleague had written it and you "
        "were the one who has to maintain it.\n\n"
        + _project_context(workspace, {}) + "\n\n"
        "Report ONLY problems, in at most five short bullets: bugs, cases the change "
        "does not handle, anything that contradicts the project conventions above, "
        "anything left half-done. No summary of what the change does — Arun can read "
        "the diff. If you genuinely find nothing wrong, reply with exactly: LOOKS SOUND.\n\n"
        "DIFF:\n" + untrusted.wrap(_prioritise_diff(body), "diff written by Asta"))
    notes = ""
    if reviewer:
        notes = _review_notes_only(await _second_brain(reviewer, prompt, cwd))
    if not notes:
        notes = _review_notes_only((await memory.cheap_complete(prompt, 500, paid_ok=True) or "").strip())
    if not notes or notes.upper().startswith("LOOKS SOUND"):
        return ""
    return notes


#: A model narrating its task instead of doing it ("The user wants me to review…",
#: "**Project Context Summary:**") — 12 Nov, sent to his phone as the review.
_NARRATION = re.compile(
    r"^\W*(?:the\s+user\b|user\s+wants|i\s+(?:need|will|'ll|am\s+going)\s+to\b|let\s+me\b|"
    r"okay\b|ok,|alright\b|my\s+task\b|we\s+need\s+to\b|first,?\s+i\b|"
    r"(?:\*\*)?project\s+context\b|thinking\b)", re.I)


def _review_notes_only(notes: str) -> str:
    """The notes, or '' when the model wrote about the task instead of the diff."""
    notes = (notes or "").strip()
    return "" if notes and _NARRATION.match(notes) else notes


async def _second_brain(reviewer: str, prompt: str, cwd: str) -> str:
    """The review, read by a brain OTHER than the one that wrote the change.

    A model grading its own diff shares every blind spot that produced it. A
    different model, with the repo open and writing denied, is the cheapest
    second pair of eyes there is. '' on any failure — the caller falls back.
    """
    from . import claude_cli, copilot_cli
    cli = {"claude": claude_cli, "copilot": copilot_cli}.get(reviewer)
    if cli is None:
        return ""
    try:
        return (await cli.one_shot(prompt.replace("You wrote this change.",
                                                  "A colleague's AI wrote this change."),
                                   cwd=cwd or None, timeout=300, effort="medium",
                                   plan_only=True) or "").strip()
    except Exception:                                   # noqa: BLE001
        return ""


#: How a merge is performed. These repos squash by default; a merge commit per
#: ticket makes `develop` unreadable, which is the shape of history Arun keeps.
MERGE_METHODS = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}


async def merge_state(pr: str, workspace: str, repo: str = "") -> dict:
    """Everything that decides whether this PR may be merged, read from GitHub.

    Read separately from the merge itself so the offer Arun sees carries the real
    state — "CI green, 2 approvals, no conflicts" — rather than a promise that it
    was checked. He is approving a fact, not a hope.
    """
    number, where, cwd = _where(pr, workspace, repo)
    rc, out = await _gh(cwd, "pr", "view", number, *where, "--json",
                        "number,title,state,isDraft,mergeable,mergeStateStatus,"
                        "reviewDecision,statusCheckRollup,headRefName,headRefOid,baseRefName,url")
    if rc != 0:
        raise RuntimeError(f"could not read PR {pr}: {out.strip()[:200]}")
    try:
        data = json.loads(out)
    except ValueError as exc:
        raise RuntimeError(f"could not parse PR {pr}: {exc}") from exc
    checks = data.get("statusCheckRollup") or []
    failing = [c.get("name") or c.get("context") or "?" for c in checks
               if (c.get("conclusion") or c.get("state") or "").upper()
               in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED")]
    pending = [c.get("name") or c.get("context") or "?" for c in checks
               if (c.get("conclusion") or c.get("state") or "").upper()
               not in ("SUCCESS", "NEUTRAL", "SKIPPED", "FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED")]
    return {
        "number": data.get("number"), "title": data.get("title", ""),
        "state": data.get("state", ""), "draft": bool(data.get("isDraft")),
        "mergeable": data.get("mergeable", ""),
        "merge_state": data.get("mergeStateStatus", ""),
        "review": data.get("reviewDecision", ""),
        "head": data.get("headRefName", ""), "base": data.get("baseRefName", ""),
        "head_oid": data.get("headRefOid", ""), "url": data.get("url", ""),
        "failing": failing, "pending": pending, "checks": len(checks),
    }


def merge_blockers(state: dict) -> list[str]:
    """Why this must not be merged right now. Empty means it may be.

    Every one of these is something Arun would be embarrassed by afterwards, and
    every one is knowable BEFORE the button is pressed. A merge is the single
    least reversible thing in the whole system — it puts code on the branch other
    people build from — so the check is deliberately conservative and says which
    part failed rather than a bare refusal.
    """
    out = []
    if (state.get("state") or "").upper() != "OPEN":
        out.append(f"the PR is {(state.get('state') or 'not open').lower()}")
    if state.get("draft"):
        out.append("it is still a draft")
    if (state.get("mergeable") or "").upper() == "CONFLICTING":
        out.append(f"it conflicts with {state.get('base') or 'the base branch'}")
    elif (state.get("mergeable") or "").upper() != "MERGEABLE":
        out.append("GitHub has not confirmed mergeability")
    if (state.get('merge_state') or '').upper() in ('BLOCKED', 'BEHIND', 'DIRTY', 'DRAFT'):
        out.append("GitHub merge requirements are not satisfied: " + state['merge_state'])
    if state.get("failing"):
        out.append("CI is red: " + ", ".join(state["failing"][:4]))
    if state.get("pending"):
        out.append("CI has not finished: " + ", ".join(state["pending"][:4]))
    if (state.get("review") or "").upper() == "CHANGES_REQUESTED":
        out.append("a reviewer has requested changes")
    if (state.get("review") or "").upper() == "REVIEW_REQUIRED":
        out.append("the required review is not approved yet")
    return out


def merge_summary(state: dict) -> str:
    """The state, as he would want it read out before saying yes."""
    checks = ("no CI configured" if not state.get("checks")
              else "CI red" if state.get("failing")
              else "CI still running" if state.get("pending") else "CI green")
    review = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested",
              "REVIEW_REQUIRED": "not yet approved", "": "no review decision"}.get(
                  (state.get("review") or "").upper(), state.get("review", ""))
    return (f"#{state.get('number')} {state.get('title', '')[:80]}\n"
            f"{state.get('head', '?')} → {state.get('base', '?')} · {checks} · {review}")


class MergeBlocked(RuntimeError):
    """Preflight refused before any merge request was sent."""


async def merge(pr: str, workspace: str, repo: str = "", method: str = "squash",
                delete_branch: bool = True, *, expected_head: str = "", authorized=None) -> str:
    """Merge the PR. Re-checks the blockers immediately before doing it.

    Re-checked rather than trusted: the state was read when the offer was made,
    and Arun may say yes an hour later — by which time CI can have gone red or
    somebody can have pushed a conflict. The gap between deciding and doing is
    exactly where an unreversible action goes wrong.
    """
    flag = MERGE_METHODS.get(method)
    if flag is None:
        raise RuntimeError(f"unknown merge method '{method}' — one of: "
                           + ", ".join(sorted(MERGE_METHODS)))
    state = await merge_state(pr, workspace, repo)
    blockers = merge_blockers(state)
    if blockers:
        raise MergeBlocked("did NOT merge — " + "; ".join(blockers))
    head = state.get('head_oid') or ''
    if not re.fullmatch(r'[0-9a-fA-F]{40,64}', head):
        raise MergeBlocked('did NOT merge — current head revision is unavailable')
    if expected_head and head != expected_head:
        raise MergeBlocked('did NOT merge — revision changed; recheck its evidence')
    if authorized is not None and not authorized():
        raise MergeBlocked('did NOT merge — task permission changed')
    number, where, cwd = _where(pr, workspace, repo)
    args = ["pr", "merge", number, *where, flag, "--match-head-commit", head]
    if delete_branch:
        args.append("--delete-branch")
    rc, out = await _gh(cwd, *args, timeout=180)
    if rc != 0:
        raise RuntimeError(f"merge failed: {out.strip()[:300]}")
    confirmed = await merge_state(pr, workspace, repo)
    if confirmed.get('state', '').upper() != 'MERGED':
        return f"merge requested for #{state['number']}; GitHub has not confirmed it merged yet"
    if confirmed.get('head_oid') != head:
        raise RuntimeError('PR is merged, but its revision differs from the verified head; reconcile the result')
    return (f"merged #{state['number']} ({method}) into {state['base']}"
            + (" and deleted the branch" if delete_branch else ""))


# --- findings, as comments on the lines they are about --------------------------------
#
# "PR review it telling it analysing but it doesnt able to do and summarise or add
# comments in PR". The brief already asks for `path:line — what is wrong → what to
# do`, and every one of those was flattened into one blob of text posted as a
# single comment, if it was posted at all. A review the author can act on is a
# comment ON THE LINE, and GitHub takes them all in one review.

#: `- \`path/to/File.java:88\` — what is wrong → what to do`, in any of the shapes
#: a model writes it: backticks or not, an em dash, a colon or an arrow.
_FINDING = re.compile(
    r"^\s*[-*]\s*`?([\w./+-]+\.[\w]{1,8})`?\s*[:#]\s*L?(\d{1,6})"
    # a range — "File.java:336-339" — is one finding on its first line. 12 Nov,
    # PR 1538: the "-339" was read as the separator and "339 (and the…" posted.
    r"(?:\s*[-–]\s*L?\d{1,6})?`?\s*"
    r"(?:[—\-–:]|->|→)?\s*(.+)$", re.M)

#: The headings the brief asks for, and whether a finding under one blocks a merge.
_SECTIONS = (("BLOCKING", True), ("NON-BLOCKING", False), ("TESTS", False),
             ("QUESTIONS", False), ("NOT AN ISSUE", False))
_PROOF = re.compile(r"\s*[·•|]\s*proof:\s*", re.I)


def parse_findings(notes: str) -> list[dict]:
    """[{path, line, body, blocking}] from a worker's review notes.

    Anything that does not name a file and a line stays out: a comment GitHub
    cannot attach is a comment that silently disappears, and a review that half
    lands is worse than one that does not.
    """
    out: list[dict] = []
    section, blocking = "", False
    for raw in (notes or "").splitlines():
        head = raw.strip().rstrip(":").upper()
        for name, blocks in _SECTIONS:
            if head.startswith(name):
                section, blocking = name, blocks
                break
        found = _FINDING.match(raw)
        if not found or section == "NOT AN ISSUE":
            continue                       # shown to him in the notes, never posted
        parts = _PROOF.split(found.group(3), maxsplit=1)
        body, proof = parts[0].strip(" -—–").strip(), (parts[1] if len(parts) > 1 else "")
        if not body:
            continue
        if section == "QUESTIONS":
            body = "Question: " + body
        out.append({"path": found.group(1), "line": int(found.group(2)),
                    "body": body[:1500], "blocking": blocking and section == "BLOCKING",
                    "proof": proof.strip()[:300]})
    return _one_per_line(out)


_FILLER = frozenset("the and with for not this that from into are was has have any add run".split())


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]{3,}", (text or "").lower())) - _FILLER


def _one_per_line(found: list[dict]) -> list[dict]:
    """One comment per line: the same point twice is dropped, two points are joined.

    12 Nov, PR 1481: `pom.xml:46` got "no auth regression test" twice and
    a consumer class line the same "untested" point three times —
    from the blocking and the tests sections both."""
    out: list[dict] = []
    at: dict[tuple[str, int], dict] = {}
    for f in found:
        key = (f["path"], f["line"])
        kept = at.get(key)
        if kept is None:
            at[key] = dict(f)
            out.append(at[key])
            continue
        kept["blocking"] = kept["blocking"] or f["blocking"]
        new, old = _words(f["body"]), _words(kept["body"])
        if new and len(new & old) / min(len(new), len(old) or 1) >= 0.5:
            if len(f["body"]) > len(kept["body"]):
                kept["body"] = f["body"]          # the same point: the fuller wording
            continue
        kept["body"] = (kept["body"] + "\n\n" + f["body"])[:3000]
    return out


#: "VERDICT: REQUEST CHANGES — why" is the worker's line to Asta; posted as him it
#: reads as a machine's (12 Nov, PR 1538: the whole review body was that label).
_VERDICT_LINE = re.compile(r"^\s*VERDICT:\s*(APPROVE|COMMENT|REQUEST[ _]CHANGES)\b[\s—\-–:.]*",
                           re.I | re.M)


def plain_body(body: str, comments: int = 0) -> str:
    """The review body as a person writes it: the reason, not the label."""
    found = _VERDICT_LINE.search(body or "")
    text = _VERDICT_LINE.sub("", body or "", count=1).strip()
    if text:
        return text[0].upper() + text[1:]
    if comments:
        return "Comments inline."
    if found and found.group(1).upper().startswith("REQUEST"):
        return "Requesting changes."
    return ""


def verdict_of(notes: str) -> str:
    """APPROVE / COMMENT / REQUEST CHANGES as the worker stated it, lowercased to
    the action names. Anything unclear is a comment: never an approval by default."""
    found = re.search(r"^\s*VERDICT:\s*(APPROVE|COMMENT|REQUEST[ _]CHANGES)",
                      notes or "", re.I | re.M)
    if not found:
        return "comment"
    said = found.group(1).upper().replace(" ", "_")
    return {"APPROVE": "approve", "COMMENT": "comment",
            "REQUEST_CHANGES": "request_changes"}[said]


def new_side_lines(patch: str) -> set[int]:
    """Line numbers on the new side of a unified diff — where GitHub lets a
    review comment attach (added and context lines inside a hunk)."""
    out: set[int] = set()
    line = 0
    for row in (patch or "").splitlines():
        head = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", row)
        if head:
            line = int(head.group(1))
            continue
        if not line or row.startswith("-"):
            continue
        if row.startswith("\\"):
            continue                      # "\ No newline at end of file"
        out.add(line)
        line += 1
    return out


def attachable(comments: list[dict], files: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """(comments that attach — path made exact, comments that do not).

    A path is exact, or the one PR file ending with it ("Foo.java" →
    "service/src/…/Foo.java"); the line must be on the new side of its hunks."""
    inline, rest = [], []
    for c in comments:
        cited = str(c.get("path") or "").lstrip("./")
        if "..." in cited or "…" in cited:
            # "service/src/main/java/.../Foo.java": the part after the elision
            # is what the reviewer actually named.
            cited = re.split(r"\.\.\.|…", cited)[-1].lstrip("/")
        ending = [f for f in files if f == cited or f.endswith("/" + cited)]
        path = cited if cited in files else (ending[0] if len(ending) == 1 else "")
        if path and int(c.get("line") or 0) in new_side_lines(files[path]):
            inline.append({**c, "path": path})
        else:
            rest.append(c)
    return inline, rest


@audit.outward("github.inline_review", target="pr", text="body")
async def post_inline_review(pr: str, workspace: str = "", repo: str = "",
                             action: str = "comment", body: str = "",
                             comments: list | None = None) -> str:
    """One review carrying inline comments, through GitHub's own reviews API.

    `gh pr review` can only post a single body, which is why every finding used
    to arrive as one wall of text. The API takes `comments: [{path, line, body}]`,
    and they land on the lines they are about.

    A comment on a line outside the diff is rejected by GitHub with the whole
    review — so a rejection is retried once, as a plain review body carrying the
    same findings, rather than losing them.
    """
    flag = ACTIONS.get(action)
    if flag is None:
        raise RuntimeError(f"unknown review action '{action}' — one of: "
                           + ", ".join(sorted(ACTIONS)))
    from . import writing
    comments = [{**c, "body": writing.outward(str(c.get("body") or ""))} for c in (comments or [])]
    body = plain_body(writing.outward(body), len(comments))
    number, where, cwd = _where(pr, workspace, repo)
    target = where[1] if where else ""
    if not target:
        rc, out = await _gh(cwd, "repo", "view", "--json", "nameWithOwner",
                            "--jq", ".nameWithOwner")
        target = out.strip() if rc == 0 else ""
    if not target:
        raise RuntimeError("could not tell which repository that PR is in")
    rows = [c for c in (comments or []) if c.get("path") and c.get("line")]
    if not rows:
        return await post_review(pr, workspace, repo, action, body)
    # Attach each comment to the PR's real file and a changed line; what cannot
    # attach goes in the body. 11 Nov, PR 1536: short paths ("Foo.java:42")
    # made GitHub refuse the whole review ("Path could not be resolved").
    rc, raw = await _gh(cwd, "api", "--paginate", f"repos/{target}/pulls/{number}/files",
                        "--jq", ".[] | {filename, patch}")
    files = {}
    if rc == 0:
        for line in raw.splitlines():
            with contextlib.suppress(ValueError, AttributeError):
                f = json.loads(line)
                if f.get("filename"):
                    files[f["filename"]] = f.get("patch") or ""
    rows, leftover = attachable(rows, files) if files else (rows, [])
    if leftover:
        body = ((body or "").strip() + "\n\nAlso (not on a changed line):\n" + "\n".join(
            f"- `{c['path']}:{c['line']}` — {c['body']}" for c in leftover)).strip()
    if not rows:
        return await post_review(pr, workspace, repo, action, body)
    payload = {"event": {"approve": "APPROVE", "comment": "COMMENT",
                         "request_changes": "REQUEST_CHANGES"}[action],
               "body": (body or "").strip(),
               "comments": [{"path": c["path"], "line": int(c["line"]), "side": "RIGHT",
                             "body": str(c["body"])[:1500]} for c in rows]}
    rc, out = await repo_ops.git(cwd, "gh", "api", "--method", "POST",
                                 f"repos/{target}/pulls/{number}/reviews",
                                 "--input", "-", stdin=json.dumps(payload), timeout=120)
    if rc != 0:
        # Most often: a line that is not part of the diff. Say so, and still
        # deliver the findings rather than dropping them on the floor.
        listed = "\n".join(f"- `{c['path']}:{c['line']}` — {c['body']}" for c in rows)
        note = ((body or "").strip() + "\n\n" + listed).strip()
        await post_review(pr, workspace, repo, action, note)
        return (f"Posted the review on PR #{number} as one comment — GitHub would not "
                f"take the inline ones ({out.strip()[:120]})")
    _remember_posted(out, target, number, rows + leftover)
    verb = {"approve": "Approved", "comment": "Commented on",
            "request_changes": "Requested changes on"}[action]
    return f"{verb} PR #{number} with {len(rows)} inline comment(s)"


def _remember_posted(posted: str, target: str, number: str, comments: list[dict]) -> None:
    """What was posted, on which head (the review's own commit_id) — so what the
    author did with it can be read back."""
    from . import review_outcomes
    try:
        head = (json.loads(posted or "{}") or {}).get("commit_id") or ""
    except (ValueError, AttributeError):
        head = ""
    if head:
        review_outcomes.record_posted(target, number, head, comments)
