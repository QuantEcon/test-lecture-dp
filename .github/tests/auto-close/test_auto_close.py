# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml"]
# ///
"""The decisions of .github/workflows/auto-close.yml, tested on recorded API responses.

Each test runs the workflow's own step: its `run:` script, read from the workflow
file, under `bash --noprofile --norc -eo pipefail` (as `shell: bash` runs it), with
the job's `env:` worked out from an event payload, and with a stand-in `gh` first
on PATH that answers each GET from fixtures and records every call. What the
script would write (a comment, a close) is read from that record. The job's `if:`
is evaluated against the same payload, by a small evaluator for the expression
syntax it uses.

The fixtures are QuantEcon/test-lecture-dp's API responses, recorded on
14 December 2026 (the pull requests' bodies left out, and `head.repo`,
`base.repo` and `_links` removed):
  fixtures/pull-9*.json   #9, the relay's probe, opened by quantecon-lectures[bot]
  fixtures/pull-13*.json  #13, a person's pull request
recorded with, for each N,
  gh api repos/QuantEcon/test-lecture-dp/pulls/N | jq 'del(.head.repo, .base.repo, ._links)'
  gh api --paginate --slurp 'repos/QuantEcon/test-lecture-dp/pulls/N/files?per_page=100'
  gh api --paginate --slurp 'repos/QuantEcon/test-lecture-dp/issues/N/comments?per_page=100'
Both were merged when recorded, so each test opens its copy again (`state: open`)
and sets the files and comments the case needs.

Run from anywhere, with bash and jq on PATH:
  uv run --script .github/tests/auto-close/test_auto_close.py
or, where PyYAML is installed, python3 .github/tests/auto-close/test_auto_close.py
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "auto-close.yml"
FIXTURES = HERE / "fixtures"
REPO = "QuantEcon/test-lecture-dp"
MARKER = "<!-- auto-close: lectures -->"


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


WF = yaml.safe_load(WORKFLOW.read_text())
ON = WF.get("on", WF.get(True))  # PyYAML reads the key `on` as true
JOB = WF["jobs"]["auto-close"]
STEP = JOB["steps"][0]

RELAY_PR = load("pull-9.json")
PERSON_PR = load("pull-13.json")
RELAY_BOT = RELAY_PR["user"]
PERSON = PERSON_PR["user"]
OTHER_BOT = {"login": "dependabot[bot]", "id": 49699333, "type": "Bot"}
ACTIONS_BOT = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}


# --- The expression syntax the job's `if:` and `env:` use ---------------------

TOKEN = re.compile(r"\s*(?:(\|\||&&|==|!=|!|\(|\))|'((?:[^']|'')*)'|(\d+)|([A-Za-z_][\w.-]*))")


def evaluate(expr: str, context: dict):
    """Evaluate a GitHub Actions expression of !, &&, ||, ==, !=, (), 'strings',
    integers and context paths. Anything else is refused, so the test cannot
    pass by misreading a construct it does not know."""
    tokens, pos = [], 0
    expr = expr.strip()
    while pos < len(expr):
        m = TOKEN.match(expr, pos)
        if not m or m.end() == pos:
            raise ValueError(f"cannot read {expr[pos:]!r}")
        op, s, n, path = m.groups()
        if op:
            tokens.append(("op", op))
        elif s is not None:
            tokens.append(("val", s.replace("''", "'")))
        elif n is not None:
            tokens.append(("val", int(n)))
        else:
            if path in ("true", "false", "null"):
                tokens.append(("val", {"true": True, "false": False, "null": None}[path]))
            else:
                value = context
                for part in path.split("."):
                    value = value.get(part) if isinstance(value, dict) else None
                tokens.append(("val", value))
        pos = m.end()
    tokens.append(("end", None))
    i = 0

    def peek():
        return tokens[i]

    def take():
        nonlocal i
        i += 1
        return tokens[i - 1]

    def primary():
        kind, v = take()
        if (kind, v) == ("op", "!"):
            return not truthy(primary())
        if (kind, v) == ("op", "("):
            r = disjunction()
            if take() != ("op", ")"):
                raise ValueError("unbalanced parentheses")
            return r
        if kind != "val":
            raise ValueError(f"unexpected {v!r}")
        return v

    def comparison():
        left = primary()
        while peek() in (("op", "=="), ("op", "!=")):
            op = take()[1]
            right = primary()
            left = loose_equal(left, right) if op == "==" else not loose_equal(left, right)
        return left

    def conjunction():
        left = comparison()
        while peek() == ("op", "&&"):
            take()
            right = comparison()
            left = right if truthy(left) else left
        return left

    def disjunction():
        left = conjunction()
        while peek() == ("op", "||"):
            take()
            right = conjunction()
            left = left if truthy(left) else right
        return left

    def truthy(v):
        return v not in (None, False, 0, "")

    result = disjunction()
    if peek()[0] != "end":
        raise ValueError(f"trailing {peek()!r}")
    return result


def loose_equal(a, b) -> bool:
    """GitHub's ==: strings compared ignoring case; values of other types coerced to
    numbers (null 0, a boolean 1 or 0, a string its number or NaN, '' 0)."""
    if isinstance(a, str) and isinstance(b, str):
        return a.casefold() == b.casefold()

    def number(v):
        if v is None:
            return 0.0
        if isinstance(v, bool):
            return float(v)
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v.strip()) if v.strip() else 0.0
            except ValueError:
                return float("nan")
        return float("nan")

    if type(a) is type(b) and not isinstance(a, (dict, list)):
        return a == b
    return number(a) == number(b)


def as_env(value) -> str:
    """An expression's value as `env:` receives it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def job_runs(payload: dict) -> bool:
    return bool(evaluate(JOB["if"], {"github": {"event": payload}}))


# --- The stand-in gh -----------------------------------------------------------

FAKE_GH = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys
    args = sys.argv[1:]
    if not args or args[0] != "api":
        sys.exit("stand-in gh: only `gh api` is known, not " + " ".join(args))
    method, paginate, slurp, body, fields, path = "GET", False, False, None, {{}}, None
    rest = iter(args[1:])
    for a in rest:
        if a in ("-X", "--method"):
            method = next(rest)
        elif a == "--paginate":
            paginate = True
        elif a == "--slurp":
            slurp = True
        elif a == "--input":
            src = next(rest)
            body = json.loads(sys.stdin.read() if src == "-" else open(src).read())
        elif a in ("-f", "--raw-field", "-F", "--field"):
            k, _, v = next(rest).partition("=")
            fields[k] = v
        elif a.startswith("-"):
            sys.exit("stand-in gh: unknown flag " + a)
        elif path is None:
            path = a
        else:
            sys.exit("stand-in gh: two paths")
    if paginate != slurp:
        sys.exit("stand-in gh: --paginate is used with --slurp alone here")
    route, _, query = path.partition("?")
    with open(os.environ["FAKE_GH_LOG"], "a") as log:
        log.write(json.dumps({{"method": method, "path": route, "query": query,
                               "paginate": paginate, "fields": fields, "body": body}}) + "\\n")
    state = json.load(open(os.environ["FAKE_GH_STATE"]))
    key = method + " " + route
    if key in state["fail"]:
        sys.exit("HTTP " + str(state["fail"][key]) + " (stand-in failure for " + key + ")")
    if method == "GET":
        if route not in state["get"]:
            sys.exit("stand-in gh: no fixture for GET " + route)
        print(json.dumps(state["get"][route]))
    else:
        print("{{}}")
    """
).format(python=sys.executable)


def file_entry(name: str, status: str = "modified", previous: str | None = None) -> dict:
    entry = {"filename": name, "status": status, "additions": 1, "deletions": 1, "changes": 2}
    if previous is not None:
        entry["previous_filename"] = previous
    return entry


def comment(user: dict, body: str) -> dict:
    return {"id": 1, "user": dict(user), "body": body}


def opened(pr: dict, **changes) -> dict:
    """The pull request as the API reads it while open."""
    pr = copy.deepcopy(pr)
    pr.update({"state": "open", "merged": False, "merged_at": None, "closed_at": None,
               "merge_commit_sha": None, "merged_by": None})
    pr.update(changes)
    return pr


class Run:
    def __init__(self, returncode, stdout, stderr, calls):
        self.returncode, self.stdout, self.stderr, self.calls = returncode, stdout, stderr, calls
        self.writes = [c for c in calls if c["method"] != "GET"]

    @property
    def commented(self):
        return [c for c in self.writes if c["method"] == "POST" and c["path"].endswith("/comments")]

    @property
    def closed(self):
        return [c for c in self.writes
                if c["method"] == "PATCH" and re.fullmatch(r"repos/[^/]+/[^/]+/pulls/\d+", c["path"])
                and c["fields"].get("state") == "closed"]


def run_step(pr: dict, files: list, *, action: str = "opened", sender: dict | None = None,
             comments: list | None = None, env: dict | None = None, fail: dict | None = None,
             files_pages: list | None = None, event_pr: dict | None = None,
             total: int | None = None) -> Run:
    """Run the workflow's step for one event: `pr` is the pull request as the API reads it
    when the step runs, `event_pr` as the event's payload holds it (the same by default).
    Its `changed_files` is the number of files served, or `total` when a test gives one
    (GitHub lists at most 3000)."""
    pages = files_pages if files_pages is not None else [files]
    pr = {**pr, "changed_files": total if total is not None else sum(len(p) for p in pages)}
    number = pr["number"]
    sender = sender if sender is not None else pr["user"]
    payload = {"action": action, "number": number, "pull_request": event_pr or pr, "sender": sender}
    state = {
        "get": {
            f"repos/{REPO}/pulls/{number}": pr,
            f"repos/{REPO}/pulls/{number}/files": pages,
            f"repos/{REPO}/issues/{number}/comments": [comments or []],
        },
        "fail": fail or {},
    }
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "bin").mkdir()
        gh = tmp / "bin" / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        (tmp / "state.json").write_text(json.dumps(state))
        (tmp / "log.jsonl").write_text("")
        (tmp / "runner").mkdir()
        script = tmp / "step.sh"
        script.write_text(STEP["run"])
        context = {"github": {"event": payload, "token": "stand-in-token"}}
        step_env = {}
        for key, value in JOB["env"].items():
            value = str(value)
            m = re.fullmatch(r"\$\{\{\s*(.+?)\s*\}\}", value)
            step_env[key] = as_env(evaluate(m.group(1), context)) if m else value
        step_env.update(env or {})
        proc_env = {
            "PATH": f"{tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp),
            "LC_ALL": "C",
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_RUN_ID": "4242",
            "GITHUB_SERVER_URL": "https://github.com",
            "RUNNER_TEMP": str(tmp / "runner"),
            "FAKE_GH_STATE": str(tmp / "state.json"),
            "FAKE_GH_LOG": str(tmp / "log.jsonl"),
            **step_env,
        }
        proc = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
                              env=proc_env, capture_output=True, text=True, timeout=60)
        calls = [json.loads(line) for line in (tmp / "log.jsonl").read_text().splitlines()]
    return Run(proc.returncode, proc.stdout, proc.stderr, calls)


LECTURE = [file_entry("lectures/intro.md")]
README = [file_entry("README.md")]


class TheRelaysDeliveryIsNeverClosed(unittest.TestCase):
    """The App's pull request: the job does not start for the App's own events, and
    the script never writes to it, whoever made the event."""

    def test_the_fixture_is_the_relays_bot(self):
        self.assertEqual(RELAY_BOT["login"], "quantecon-lectures[bot]")
        self.assertEqual(RELAY_BOT["type"], "Bot")
        self.assertEqual(str(RELAY_BOT["id"]), JOB["env"]["RELAY_BOT_ID"])
        self.assertEqual(RELAY_PR["head"]["ref"].split("/")[0], "relay")
        self.assertTrue(any(f["filename"].startswith("lectures/") for p in load("pull-9-files.json") for f in p))

    def test_the_job_does_not_start_for_the_apps_own_events(self):
        for action in ON["pull_request_target"]["types"]:
            with self.subTest(action=action):
                payload = {"action": action, "pull_request": opened(RELAY_PR), "sender": RELAY_BOT}
                self.assertFalse(job_runs(payload))

    def test_the_script_never_writes_to_it(self):
        files = [p for p in load("pull-9-files.json")]
        for action in ON["pull_request_target"]["types"]:
            for sender in (RELAY_BOT, PERSON, OTHER_BOT):
                with self.subTest(action=action, sender=sender["login"]):
                    r = run_step(opened(RELAY_PR), [], files_pages=files, action=action, sender=sender)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(r.writes, [])
                    self.assertEqual([c["path"] for c in r.calls], [f"repos/{REPO}/pulls/9"])
                    self.assertIn("the relay's delivery: left as it is", r.stdout)
                    # A warning for anyone but the bot itself: a person, or another bot.
                    self.assertEqual("::warning::" in r.stdout, sender is not RELAY_BOT, r.stdout)

    def test_a_push_by_a_person_to_it_is_reported_and_left(self):
        payload = {"action": "synchronize", "pull_request": opened(RELAY_PR), "sender": PERSON}
        self.assertTrue(job_runs(payload))
        r = run_step(opened(RELAY_PR), LECTURE, action="synchronize", sender=PERSON)
        self.assertEqual(r.writes, [])
        self.assertIn("::warning::#9 is the relay's delivery, and mmcky made this synchronize event on it", r.stdout)

    def test_the_apps_own_push_is_not_reported(self):
        r = run_step(opened(RELAY_PR), LECTURE, action="synchronize", sender=RELAY_BOT)
        self.assertEqual(r.writes, [])
        self.assertNotIn("::warning::", r.stdout)

    def test_even_on_a_failing_read_of_its_files(self):
        r = run_step(opened(RELAY_PR), LECTURE, fail={f"GET repos/{REPO}/pulls/9/files": 502})
        self.assertEqual((r.returncode, r.writes), (0, []))


class ThePersonsPullRequest(unittest.TestCase):
    def test_one_that_touches_lectures_is_commented_on_then_closed(self):
        pr = opened(PERSON_PR)
        self.assertTrue(job_runs({"action": "opened", "pull_request": pr, "sender": PERSON}))
        r = run_step(pr, [file_entry("lectures/intro.md"), file_entry("README.md")])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])
        self.assertEqual(r.commented[0]["path"], f"repos/{REPO}/issues/13/comments")
        self.assertEqual(r.closed[0]["path"], f"repos/{REPO}/pulls/13")
        self.assertIn("::notice::Closed #13 (changed files under lectures/ or .relay/: 1 of 2)", r.stdout)

    def test_the_comment(self):
        body = run_step(opened(PERSON_PR), LECTURE).commented[0]["body"]["body"]
        lines = body.splitlines()
        self.assertEqual(lines[0], MARKER)
        self.assertFalse([line for line in lines if line.startswith(" ")], "the YAML indentation is stripped")
        for text in (
            "[QuantEcon/lectures](https://github.com/QuantEcon/lectures)",
            f"[this repository's README](https://github.com/{REPO}#readme)",
            "(https://github.com/QuantEcon/lectures/blob/main/CONTRIBUTING.md#proposing-a-change-to-a-lecture)",
            f"`gh pr diff 13 --repo {REPO} | git apply -3`",
            f"(https://github.com/{REPO}/actions/runs/4242)",
            "what is under `lectures/` and `.relay/` changes only when QuantEcon/lectures delivers a new copy",
            "has been closed",
            "A lecture keeps its path there, `lectures/<name>.md`, so a change to a lecture's text",
            "The table of contents and the configuration are under `sites/` there, and figures may sit elsewhere, so port those by hand.",
        ):
            self.assertIn(text, body)
        self.assertNotIn("${", body)
        self.assertLess(len(body), 1500, "short")

    def test_one_that_touches_only_other_paths_is_left_open(self):
        for files in (README, [file_entry(".github/workflows/x.yml"), file_entry("environment.yml")]):
            with self.subTest(files=[f["filename"] for f in files]):
                r = run_step(opened(PERSON_PR), files)
                self.assertEqual((r.returncode, r.writes), (0, []), r.stderr)
                self.assertIn("none under lectures/ or .relay/: left open", r.stdout)
                self.assertNotIn(f"repos/{REPO}/issues/13/comments", [c["path"] for c in r.calls])

    def test_paths_that_only_look_like_lectures_or_the_record_are_left_open(self):
        near = [file_entry(p) for p in ("lectures_old/a.md", "docs/lectures/a.md", "Lectures/a.md",
                                        "lectures", ".relay", ".relayed/x.json", "relay/x.json",
                                        "docs/.relay/delivered.json")]
        r = run_step(opened(PERSON_PR), near)
        self.assertEqual((r.returncode, r.writes), (0, []), r.stderr)

    def test_a_later_push_that_reaches_lectures_closes_it(self):
        pr = opened(PERSON_PR)
        first = run_step(pr, README, action="opened")
        self.assertEqual(first.writes, [])
        later = run_step(pr, README + LECTURE, action="synchronize")
        self.assertEqual([c["method"] for c in later.writes], ["POST", "PATCH"])

    def test_reopened_it_is_closed_again_without_a_second_comment(self):
        ours = comment(ACTIONS_BOT, MARKER + "\nThank you for this pull request. ...")
        r = run_step(opened(PERSON_PR), LECTURE, action="reopened", sender=PERSON, comments=[ours])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c["method"] for c in r.writes], ["PATCH"])
        self.assertIn("has the comment already", r.stdout)

    def test_a_marker_someone_else_wrote_does_not_stop_the_comment(self):
        theirs = [comment(PERSON, MARKER), comment(OTHER_BOT, MARKER)]
        r = run_step(opened(PERSON_PR), LECTURE, action="reopened", comments=theirs)
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])

    def test_another_actions_comment_does_not_stop_the_comment(self):
        other = comment(ACTIONS_BOT, "A comment from another workflow, with no marker.")
        r = run_step(opened(PERSON_PR), LECTURE, action="reopened", comments=[other])
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])

    def test_retargeted_it_is_read_again(self):
        pr = opened(PERSON_PR)
        retarget = {"action": "edited", "pull_request": pr, "sender": PERSON,
                    "changes": {"base": {"ref": {"from": "an-old-branch"}, "sha": {"from": "0" * 40}}}}
        retitle = {"action": "edited", "pull_request": pr, "sender": PERSON, "changes": {"title": {"from": "x"}}}
        self.assertTrue(job_runs(retarget))
        self.assertFalse(job_runs(retitle))
        r = run_step(pr, README + LECTURE, action="edited")
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])

    def test_a_rename_out_of_lectures_closes_it(self):
        r = run_step(opened(PERSON_PR), [file_entry("notes/intro.md", "renamed", "lectures/intro.md")])
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])

    def test_a_copy_out_of_lectures_is_left_open(self):
        r = run_step(opened(PERSON_PR), [file_entry("notes/intro.md", "copied", "lectures/intro.md")])
        self.assertEqual((r.returncode, r.writes), (0, []), r.stderr)

    def test_a_draft_is_closed_and_so_is_one_marked_ready(self):
        for action in ("opened", "ready_for_review"):
            with self.subTest(action=action):
                r = run_step(opened(PERSON_PR, draft=action == "opened"), LECTURE, action=action)
                self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])

    def test_one_closed_already_is_left(self):
        pr = opened(PERSON_PR, state="closed")
        r = run_step(pr, LECTURE, action="synchronize", event_pr=opened(PERSON_PR))
        self.assertEqual((r.returncode, r.writes), (0, []))
        self.assertIn("is closed already", r.stdout)

    def test_from_a_fork(self):
        pr = opened(PERSON_PR, head={**PERSON_PR["head"], "repo": {"full_name": "a-contributor/test-lecture-dp", "fork": True}})
        r = run_step(pr, LECTURE)
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])


class TheExemptionIsTheAppAlone(unittest.TestCase):
    """Another bot, or a user that only looks like the App, is closed like a person."""

    CASES = {
        "another App's bot": OTHER_BOT,
        "the App's login with another id": {**RELAY_BOT, "id": 1},
        "the App's id with another type": {**RELAY_BOT, "type": "User"},
    }

    def test_others_are_closed(self):
        for name, user in self.CASES.items():
            with self.subTest(name):
                pr = opened(PERSON_PR, user=user)
                self.assertTrue(job_runs({"action": "opened", "pull_request": pr, "sender": user}))
                r = run_step(pr, LECTURE, sender=user)
                self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"], r.stderr)

    def test_a_deleted_account(self):
        pr = opened(PERSON_PR, user=None)
        r = run_step(pr, LECTURE, sender=PERSON)
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"], r.stderr)
        self.assertIn("the pull request is by a deleted account (no type, id none)", r.stdout)


class TheFileList(unittest.TestCase):
    def test_a_lecture_on_a_later_page(self):
        page1 = [file_entry(f"docs/{i}.md") for i in range(100)]
        r = run_step(opened(PERSON_PR), [], files_pages=[page1, LECTURE])
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])
        lists = [c for c in r.calls if c["method"] == "GET" and c["path"].endswith(("/files", "/comments"))]
        self.assertEqual(len(lists), 2)
        self.assertTrue(all(c["paginate"] and c["query"] == "per_page=100" for c in lists))

    def test_a_list_cut_short_with_no_lecture_in_it_fails_and_writes_nothing(self):
        pages = [[file_entry(f"docs/{p}-{i}.md") for i in range(100)] for p in range(30)]
        r = run_step(opened(PERSON_PR), [], files_pages=pages, total=3500)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.writes, [])
        self.assertIn("::error::GitHub lists 3000 of the 3500 files #13 changes (its API stops at 3000)", r.stdout)
        self.assertIn("close it by hand with the pointer to QuantEcon/lectures.", r.stdout)

    def test_a_list_cut_short_with_a_lecture_in_it_is_closed(self):
        pages = [[file_entry(f"docs/{p}-{i}.md") for i in range(100)] for p in range(29)] + [LECTURE * 100]
        r = run_step(opened(PERSON_PR), [], files_pages=pages, total=3500)
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])

    def test_the_relays_record_is_guarded_too(self):
        for files in ([file_entry(".relay/delivered.json")],
                      [file_entry(".relay/delivered.json", "removed")],
                      [file_entry("notes/delivered.json", "renamed", ".relay/delivered.json")]):
            with self.subTest(files=files):
                r = run_step(opened(PERSON_PR), files)
                self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"], r.stderr)
                self.assertIn("::notice::Closed #13 (changed files under lectures/ or .relay/: 1 of 1)", r.stdout)

    def test_the_prefixes_are_read_from_the_env(self):
        record = [file_entry(".relay/delivered.json")]
        self.assertEqual(run_step(opened(PERSON_PR), record, env={"PREFIXES": "lectures/"}).writes, [])
        r = run_step(opened(PERSON_PR), LECTURE, env={"PREFIXES": "lectures/"})
        body = r.commented[0]["body"]["body"]
        self.assertIn("what is under `lectures/` changes only when", body)
        self.assertIn("::notice::Closed #13 (changed files under lectures/: 1 of 1)", r.stdout)

    def test_a_path_cannot_write_a_workflow_command(self):
        files = [file_entry("::error::injected", "renamed", "lectures/a.md"),
                 file_entry("lectures/b\n::warning::injected.md")]
        r = run_step(opened(PERSON_PR), files)
        self.assertEqual([c["method"] for c in r.writes], ["POST", "PATCH"])
        commands = [line for line in r.stdout.splitlines() if line.lstrip().startswith("::")]
        self.assertEqual(commands, ["::notice::Closed #13 (changed files under lectures/ or .relay/: 2 of 2)"])


class WhenACallFails(unittest.TestCase):
    def test_a_failed_comment_stops_before_the_close(self):
        r = run_step(opened(PERSON_PR), LECTURE, fail={f"POST repos/{REPO}/issues/13/comments": 403})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.closed, [])

    def test_a_failed_close_fails_the_run(self):
        r = run_step(opened(PERSON_PR), LECTURE, fail={f"PATCH repos/{REPO}/pulls/13": 403})
        self.assertNotEqual(r.returncode, 0)

    def test_a_failed_read_writes_nothing(self):
        for route in (f"GET repos/{REPO}/pulls/13", f"GET repos/{REPO}/pulls/13/files",
                      f"GET repos/{REPO}/issues/13/comments"):
            with self.subTest(route):
                r = run_step(opened(PERSON_PR), LECTURE, fail={route: 502})
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(r.writes, [])


class TheWorkflowFile(unittest.TestCase):
    def test_the_trigger(self):
        self.assertEqual(list(ON), ["pull_request_target"])
        self.assertEqual(ON["pull_request_target"],
                         {"types": ["opened", "synchronize", "reopened", "ready_for_review", "edited"]})

    def test_one_run_at_a_time_for_each_pull_request(self):
        self.assertEqual(WF["concurrency"], {"group": "auto-close-${{ github.event.pull_request.number }}",
                                             "cancel-in-progress": False})

    def test_the_guarded_prefixes(self):
        self.assertEqual(JOB["env"]["PREFIXES"], "lectures/ .relay/")

    def test_the_permissions(self):
        self.assertEqual(WF["permissions"], {})
        self.assertEqual(JOB["permissions"], {"pull-requests": "write"})

    def test_nothing_is_checked_out_or_run_from_elsewhere(self):
        self.assertEqual(len(JOB["steps"]), 1)
        self.assertNotIn("uses", STEP)
        self.assertNotIn("uses", JOB)
        self.assertNotIn("actions/checkout", WORKFLOW.read_text())
        self.assertNotIn("secrets.", WORKFLOW.read_text())
        for fetch in ("git fetch", "git clone", "git checkout", "git switch", "gh pr checkout", "gh repo clone",
                      "head.sha", "head.ref", "head.repo", "curl", "wget"):
            self.assertNotIn(fetch, STEP["run"])

    def test_no_expression_in_the_script(self):
        self.assertNotIn("${{", STEP["run"])

    def test_the_ifs_id_is_the_relays_bot(self):
        self.assertEqual(re.findall(r"\b\d{5,}\b", JOB["if"]), [JOB["env"]["RELAY_BOT_ID"]] * 2)

    def test_the_evaluator(self):
        ctx = {"github": {"event": {"a": {"b": 3, "s": "Bot"}}}}
        self.assertIs(evaluate("!(github.event.a.b == 3 && github.event.a.s == 'Bot')", ctx), False)
        self.assertIs(evaluate("github.event.a.b == 4 || github.event.a.s != 'User'", ctx), True)
        self.assertIsNone(evaluate("github.event.missing.x", ctx))
        self.assertIs(evaluate("github.event.a.s == 'bot' && github.event.a.b == '3'", ctx), True)
        with self.assertRaises(ValueError):
            evaluate("contains(github.event.a.s, 'B')", ctx)


if __name__ == "__main__":
    if not shutil.which("jq"):
        sys.exit("jq is needed on PATH")
    unittest.main(verbosity=2)
