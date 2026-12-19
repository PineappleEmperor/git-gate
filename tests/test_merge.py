"""pr_merge: the gate's checks before a merge, GitHub's async merge call, and what the reply says."""

import json

import pytest

from conftest import CLAUDE, RELEASE_FLOW, TOKEN, FakeGitHub, call, commit, git
from git_gate import Refused
from git_gate.ci import when
from git_gate.github import Answer, NoAnswer
from git_gate.merge import OFF, Merges, lock_key
from test_ci import FakeTime, check_run

UUID = "0a1b2c3d-0000-4000-8000-123456789abc"
MERGED = "c" * 40
OTHER = "d" * 40
WF = ".github/workflows/ci.yml"


def answer(status: int, state: str | None = None, *, said: str = "", limited: bool = False, **details) -> Answer:
    data = {"status": state, "details": details} if state else {"message": said}
    return Answer(status, data, limited, said)


PENDING = answer(202, "pending", uuid=UUID, message="merging")
POLL_PENDING = answer(200, "pending", uuid=UUID)
POLL_MERGED = answer(200, "merged", sha=MERGED)


class MergeApi(FakeGitHub):
    """me/app's pull request 7, from `topic` into main. `put` and `polls` are GitHub's answers."""

    def __init__(self, env, sha: str):
        super().__init__(env.remote)
        self.private = True
        self.sha = sha
        self.put = PENDING
        self.polls = [POLL_MERGED]
        self.sent: list[tuple] = []
        self.polled: list[str] = []
        self.before_put = lambda: None  # runs once, when the checks are read for the last time
        self.when_polled = lambda: None
        self.runs = [check_run(started_at="2000-01-01T00:00:00Z")]
        self.pr = {
            "number": 7, "state": "open", "draft": False, "merged": False, "merged_at": None, "mergeable": True,
            "created_at": "2000-01-01T00:00:00Z", "html_url": "https://github.com/me/app/pull/7",
            "user": {"login": "me"}, "merge_commit_sha": None,
            "head": {"sha": sha, "ref": "topic", "repo": {"full_name": "Me/App"}}, "base": {"ref": "main"},
        }  # fmt: skip
        self.fail_pull: Exception | None = None

    def finish(self, sha: str | None = None) -> None:
        """GitHub has merged it."""
        self.pr |= {"state": "closed", "merged": True, "merged_at": "x", "merge_commit_sha": MERGED}
        self.pulls["topic"] = [
            {"number": 7, "state": "closed", "closed_at": "x", "head_sha": sha or self.pr["head"]["sha"]}
        ]

    def is_private(self, repo):
        return self.private

    def pull(self, repo, number):
        if self.fail_pull:
            raise self.fail_pull
        return json.loads(json.dumps(self.pr)) if number == 7 else None

    def check_runs(self, repo, sha):
        return self.runs

    def statuses(self, repo, sha):
        hook, self.before_put = self.before_put, lambda: None
        hook()
        return []

    def merge_async(self, repo, number, sha, title, body):
        self.sent.append((repo, number, sha, title, body))
        if isinstance(self.put, Exception):
            raise self.put
        if self.put.data.get("status") == "merged":
            self.finish()
        return self.put

    def merge_request(self, repo, number, uuid):
        self.polled.append(uuid)
        self.when_polled()
        got = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if isinstance(got, Exception):
            raise got
        if got.data.get("status") == "merged":
            self.finish()
        return got

    def edit(self, repo, number, **fields):
        self.sent.append(("edit", fields))
        return self.pr["html_url"]


@pytest.fixture
def m(env, monkeypatch):
    """The session of env.ws may merge in me/app, whose branch `topic` is one commit ahead of main."""
    monkeypatch.chdir(env.ws)
    write_rules(env)
    seed = env.tmp / "seed"
    git("switch", "-q", "-c", "topic", cwd=seed)
    sha = commit(seed, "ok.txt")
    git("push", "-q", env.url, "topic", cwd=seed)
    env.sha = sha
    env.api = env.gate.github = MergeApi(env, sha)
    env.time = FakeTime()
    env.time.now = when("2026-12-02T12:00:00Z")
    env.gate.sleep, env.gate.monotonic, env.gate.clock = env.time.sleep, env.time.clock, env.time.clock
    return env


def write_rules(env, session: str = 'repo = "me/app"\nmerge = ["me/app"]\n', options: str = "") -> None:
    (env.cfg / "rules.toml").write_text(
        f'[sessions."{env.ws}"]\n{session}' + (f'[repos."me/app"]\n{options}' if options else "")
    )


def merge(env, **kwargs) -> str:
    args = {"repo": "me/app", "number": 7, "sha": env.sha, "title": "feat: x"} | kwargs
    return call(env, "pr_merge", **args)


def refused(env, match: str, **kwargs) -> str:
    """A refusal before anything was sent to GitHub."""
    with pytest.raises(Refused, match=match) as e:
        merge(env, **kwargs)
    assert env.api.sent == []
    return str(e.value)


def topic(env, files: dict[str, str]) -> None:
    """Add commits to the pull request."""
    for path, content in files.items():
        env.sha = commit(env.tmp / "seed", path, content)
    git("push", "-q", env.url, "topic", cwd=env.tmp / "seed")
    env.api.pr["head"]["sha"] = env.sha


def on_main(env, files: dict[str, str]) -> None:
    seed = env.tmp / "seed"
    git("switch", "-q", "main", cwd=seed)
    for path, content in files.items():
        commit(seed, path, content)
    git("push", "-q", env.url, "main", cwd=seed)
    git("switch", "-q", "topic", cwd=seed)


def audit(env) -> dict:
    return json.loads((env.state / "audit.log").read_text().splitlines()[-1])


# --- refused, and nothing is sent ---------------------------------------------------------------


@pytest.mark.parametrize(
    "session",
    [
        'repo = "me/app"\n',
        'repo = "me/app"\nmerge = ["me/other"]\n',
        'read = ["me/app"]\nmerge = ["me/app"]\n',
    ],
)
def test_merging_is_the_users_unless_switched_on(m, session):
    write_rules(m, session)
    assert OFF in refused(m, "Merging is the user's in this repo")
    assert OFF == "Merging is the user's in this repo: ask them to merge on GitHub. Do not retry."


def test_v1_rules_never_merge(m):
    (m.cfg / "rules.toml").write_text(f'workspaces = ["{m.ws}"]\n[repos]\n"me/app" = "write"\n')
    refused(m, "Merging is the user's")


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"sha": "abc1234"}, "40 hex digits, or 64"),
        ({"sha": "A" * 40}, "40 hex digits, or 64"),
        ({"sha": "a" * 50}, "40 hex digits, or 64"),
        ({"sha": "A" * 64}, "40 hex digits, or 64"),
        ({"sha": None}, "40 hex digits, or 64"),
        ({"number": 0}, "number"),
        ({"number": "7"}, "number"),
        ({"title": "a\nb"}, "title"),
        ({"title": " "}, "title"),
        ({"title": None}, "title"),
        ({"deploys": "yes"}, "deploys"),
        ({"delete_branch": 1}, "delete_branch"),
        ({"body_file": "/etc/passwd"}, "passwd"),
    ],
)
def test_bad_arguments(m, kwargs, match):
    refused(m, match, **kwargs)


def test_a_full_sha256_commit_passes_the_argument_check(m):
    with pytest.raises(Refused) as e:
        merge(m, sha="a" * 64)
    assert "hex digits" not in str(e.value)
    assert f"not {'a' * 12}" in str(e.value)  # refused later: the pull request's head is another commit


@pytest.mark.parametrize(
    "text", ["[skip ci]", "[CI Skip]", "[no ci]", "[skip actions]", "[Actions Skip]", "skip-checks: true"]
)
def test_text_that_stops_workflows_is_refused(m, text):
    refused(m, "skip", title=f"{text} x")
    body = m.ws / "body.md"
    body.write_text(f"why\n\n{text}\n")
    refused(m, "skip", body_file=str(body))


def refused_before_github(env, match: str, **kwargs) -> str:
    """A refusal that came before the gate asked GitHub anything."""
    env.api.private = None  # is_private would be answered falsely, so reaching it fails with another message
    text = refused(env, match, **kwargs)
    env.api.private = True
    return text


@pytest.mark.parametrize(
    ("title", "match"),
    [("revert: x", 'type "revert" is not one of'), ("fix: " + "x" * 68, "longer than 72"), ("Fix it", "not the shape")],
)
def test_merge_title_must_follow_the_style(m, styled, title, match):
    styled(merge=True)
    calls = []
    m.api.is_private = lambda repo: calls.append(repo) or True
    text = refused(m, match, title=title)
    assert 'me/app\'s commit style "release-flow"' in text
    assert calls == []


def test_merge_body_follows_body_and_breaking(m, styled):
    styled(merge=True)
    path = m.ws / "body.md"
    for text, match in (
        ("A narrative line\n", "narrative body line"),
        ("# Summary\n", "narrative body line"),  # GitHub keeps `#` lines in a squash commit
        ("Refs #3\nBREAKING CHANGE: gone\n", "BREAKING CHANGE footer"),
    ):
        path.write_text(text)
        refused_before_github(m, match, body_file=str(path))
    path.write_text("Refs #3\nReviewed-by: me\n")
    assert "Merged" in merge(m, body_file=str(path))
    assert [s[3:] for s in m.api.sent] == [("feat: x", "Refs #3\nReviewed-by: me\n")]


def test_merge_title_warnings_follow_the_reply(m, styled):
    styled(merge=True)
    out = merge(m, title="fix: a, b")
    assert out.splitlines()[-1] == "Warning: title: has a comma: one change per subject?"


def test_merge_body_attribution_refused_when_switched_on(m, styled):
    path = m.ws / "body.md"
    path.write_text(f"Refs #3\n\n{CLAUDE}\n")
    styled(style=None, attribution="refuse", merge=True)
    text = refused_before_github(m, "The body credits an AI tool.*ai_attribution", body_file=str(path))
    assert CLAUDE in text
    refused_before_github(m, "The title credits an AI tool", title="fix: x, Generated with Claude Code")
    styled(attribution="refuse", merge=True)
    refused_before_github(m, "ai_attribution", body_file=str(path))
    styled(style=None, merge=True)
    assert "Merged" in merge(m, body_file=str(path))


@pytest.mark.parametrize("keys", ["empty_body = true\n", "max_body_length = 5\n"])
def test_pr_body_keys_do_not_apply_to_a_squash_body(m, styled, keys):
    styled(style=RELEASE_FLOW + keys, merge=True)
    path = m.ws / "body.md"
    path.write_text("Refs #3\nReviewed-by: me\n")
    assert "Merged" in merge(m, body_file=str(path))


def test_a_style_refusal_comes_before_the_merge_lock(m, styled):
    styled(merge=True)
    with m.gate.git.try_lock(lock_key("me/app", 7)) as held:
        assert held
        refused_before_github(m, "commit style", title="Fix it")
        out = merge(m, title="fix: a, b")
    assert "in progress" in out and "Warning" not in out and m.api.sent == []


def test_merge_without_a_style_is_unchanged(m):
    out = merge(m, title="Fixed it.")
    assert out.splitlines()[1:] == [
        "Merged pull request #7 of me/app into main as cccccccccccc: https://github.com/me/app/pull/7"
    ]


def test_a_repo_that_is_not_private(m):
    m.api.private = False
    refused(m, "private")


def test_a_deploying_merge_must_say_so(m):
    write_rules(m, options="push_deploys = true\n")
    assert "deploys=true" in refused(m, "deploys")
    write_rules(m)
    refused(m, "does not deploy", deploys=True)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"state": "closed"}, "not open"),
        ({"draft": True}, "draft"),
        ({"head": {"sha": None, "ref": "topic", "repo": {"full_name": "evil/app"}}}, "fork"),
        ({"head": {"sha": None, "ref": "topic", "repo": None}}, "fork"),
        ({"base": {"ref": "release/1"}}, "release/1"),
        ({"head": {"sha": OTHER, "ref": "topic", "repo": {"full_name": "me/app"}}}, "moved|is at"),
        ({"mergeable": False}, "conflict"),
    ],
)
def test_a_pull_request_that_cannot_merge(m, change, match):
    if "head" in change and change["head"]["sha"] is None:
        change["head"] = change["head"] | {"sha": m.sha}
    m.api.pr |= change
    refused(m, match)


def test_no_such_pull_request(m):
    refused(m, "no pull request", number=8)


def test_mergeability_is_asked_for_a_short_while(m):
    m.api.pr["mergeable"] = None
    refused(m, "worked out")
    assert m.time.sleeps == [3] * 4


def test_mergeability_that_arrives_late_is_enough(m):
    m.api.pr["mergeable"] = None
    m.time.during = lambda: m.api.pr.update(mergeable=True)
    assert "Merged" in merge(m)


def test_failing_checks(m):
    m.api.runs = [check_run("lint", conclusion="failure")]
    refused(m, "lint")


def test_a_fresh_commit_settles_once_and_not_again_on_the_next_call(m):
    m.api.runs = [check_run(started_at=None)]
    m.api.pr["mergeable"] = True
    m.api.before_put = lambda: m.api.pr.update(draft=True)
    refused(m, "draft")
    assert sum(m.time.sleeps) == 180
    m.api.pr["draft"] = False
    m.time.sleeps.clear()
    assert "Merged" in merge(m)
    assert sum(m.time.sleeps) < 30


@pytest.mark.parametrize("path", [WF, ".claude/settings.json"])
def test_a_protected_file(m, path):
    topic(m, {path: "x"})
    text = refused(m, "handover paths")
    assert path in text and "https://github.com/me/app/pull/7" in text and "gitgatepush" not in text


def test_a_branch_that_is_elsewhere_in_the_mirror(m):
    git("update-ref", "refs/heads/topic", "main", cwd=m.bare)
    refused(m, "moved")


# --- what changed while the checks ran ----------------------------------------------------------

CHANGES = {
    "off": (lambda m: (m.cfg / "disabled").touch(), "switched off"),
    "revoked": (lambda m: write_rules(m, 'repo = "me/app"\n'), "rules for me/app changed"),
    "deploys": (lambda m: write_rules(m, options="push_deploys = true\n"), "rules for me/app changed"),
    "paths": (lambda m: write_rules(m, options='handover_paths = ["x"]\n'), "rules for me/app changed"),
    "public": (lambda m: setattr(m.api, "private", False), "no longer says"),
    "base": (lambda m: m.api.pr.update(base={"ref": "other"}), "goes into other"),
    "draft": (lambda m: m.api.pr.update(draft=True), "it is a draft"),
    "head": (lambda m: m.api.pr["head"].update(sha=OTHER), "its head is at dddddddddddd"),
    "token": (lambda m: (m.cfg / "token").write_text("github_pat_OTHER\n"), "token changed"),
}


@pytest.mark.parametrize("name", CHANGES)
def test_a_change_during_the_checks_refuses(m, name):
    change, why = CHANGES[name]
    m.api.before_put = lambda: change(m)
    refused(m, why)


def test_a_default_branch_that_moved_after_the_protected_file_check_refuses(m, monkeypatch):
    real = m.gate.mirror.merge_changes

    def then_move(*args):
        found = real(*args)
        on_main(m, {"new.txt": "x"})
        return found

    monkeypatch.setattr(m.gate.mirror, "merge_changes", then_move)
    refused(m, "main has moved")


# --- merged -------------------------------------------------------------------------------------


def test_a_merge(m):
    body = m.ws / "body.md"
    body.write_text("why\n")
    m.api.polls = [POLL_PENDING, POLL_PENDING, POLL_MERGED]
    out = merge(m, body_file=str(body))
    assert m.api.sent == [("me/app", 7, m.sha, "feat: x", "why\n")]
    assert m.api.polled == [UUID] * 3 and m.time.sleeps == [2, 4, 8]
    assert "Merged pull request #7 of me/app into main as cccccccccccc" in out
    assert "deploys" not in out and "no CI" not in out
    assert m.api.deleted == []
    line = audit(m)
    assert (line["tool"], line["outcome"], line["merge"], line["merge_sha"]) == ("pr_merge", "ok", "merged", MERGED)
    assert line["args"]["sha"] == m.sha and line["cwd"] == str(m.ws)


def test_without_a_body_file_the_body_is_empty(m):
    merge(m)
    assert m.api.sent[0][-1] == ""


def test_a_deploying_merge_says_so(m):
    write_rules(m, options="push_deploys = true\n")
    assert "This repo deploys on merge." in merge(m, deploys=True)


def test_the_no_ci_warning_comes_first(m):
    write_rules(m, options="no_ci = true\n")
    m.api.runs = []
    lines = merge(m).splitlines()
    assert lines[1] == "Warning: no CI on this repo; no checks visible to the gate."


BUMP = "steps:\n  - uses: actions/checkout@{}\n"


@pytest.mark.parametrize(("login", "merges"), [("dependabot[bot]", True), ("me", False), ("dependabot", False)])
def test_only_dependabot_may_move_action_versions(m, login, merges):
    seed = m.tmp / "seed"
    on_main(m, {WF: BUMP.format("v1")})
    git("merge", "-q", "--no-edit", "main", cwd=seed)
    topic(m, {WF: BUMP.format("v2")})
    m.api.pr["user"] = {"login": login}
    if merges:
        assert "Merged" in merge(m)
    else:
        refused(m, WF)


def test_dependabot_may_not_change_anything_else_protected(m):
    topic(m, {".claude/settings.json": "{}"})
    m.api.pr["user"] = {"login": "dependabot[bot]"}
    refused(m, "settings.json")


# --- GitHub's answers to the request ------------------------------------------------------------


def test_an_answer_of_already_merged_says_this_call_did_not(m):
    m.api.put = answer(200, "merged", sha=MERGED)
    out = merge(m)
    assert "already merged into main" in out and "did not merge it" in out


def test_already_merged_at_another_head_says_so(m):
    m.api.put = answer(200, "merged", sha=MERGED)
    real = m.api.finish

    def finish(sha=None):
        m.api.pr["head"]["sha"] = OTHER
        real()

    m.api.finish = finish
    out = merge(m, delete_branch=True)
    assert "Another commit" in out and "dddddddddddd" in out
    assert m.api.deleted == []


def test_enqueued_is_not_merged(m):
    m.api.put = answer(200, "enqueued", message="queued")
    out = merge(m, delete_branch=True)
    assert "merge queue" in out and "not merged yet" in out and "Merged pull" not in out
    assert m.api.deleted == [] and audit(m)["merge"] == "enqueued"


@pytest.mark.parametrize("status", [400, 403, 404, 422])
def test_a_definite_no_is_a_refusal_with_githubs_words(m, status):
    m.api.put = answer(status, said="Required review is missing")
    with pytest.raises(Refused, match="Required review is missing"):
        merge(m)
    assert Merges(m.state, m.time.clock).get("me/app", 7) is None


UNSURE = [
    NoAnswer("lost"),
    answer(502, said="bad gateway"),
    answer(429, said="slow down", limited=True),
    answer(403, said="rate limit", limited=True),
    answer(200, "surprise"),
    Answer(202, {}, False, ""),
    Answer(202, {"status": "pending", "details": {"uuid": "../x"}}, False, ""),
    Answer(202, {"status": "pending", "details": None}, False, ""),
    RuntimeError("boom"),
]


@pytest.mark.parametrize("put", UNSURE)
def test_an_unsure_answer_is_unknown_until_the_pull_request_is_read(m, put):
    m.api.put = put
    out = merge(m)
    assert "unknown" in out and "Call again" in out
    assert audit(m)["merge"] == "unknown" and audit(m)["outcome"] == "ok"


@pytest.mark.parametrize("put", UNSURE)
def test_an_unsure_answer_to_a_merge_that_happened_is_merged(m, put):
    m.api.put = put
    real = m.api.merge_async

    def then_merged(*args):
        m.api.finish()
        return real(*args)

    m.api.merge_async = then_merged
    assert "Merged pull request #7" in merge(m)


def test_an_unsure_answer_and_an_unreadable_pull_request(m):
    def lost(*args):
        m.api.fail_pull = TimeoutError("x")
        raise NoAnswer("lost")

    m.api.merge_async = lost
    assert "unknown" in merge(m)


def test_a_conflicting_request_of_the_same_kind_is_followed(m):
    m.api.put = answer(409, "pending", uuid=UUID, expected_head_sha=m.sha, merge_method="squash", bypass_rules=False)
    assert "Merged" in merge(m) and m.api.polled == [UUID]


@pytest.mark.parametrize(
    "other",
    [
        {"expected_head_sha": OTHER},
        {"merge_method": "merge"},
        {"bypass_rules": True},
        {"bypass_rules": None},
        {"uuid": None},
    ],
)
def test_a_conflicting_request_of_another_kind_is_refused_and_may_complete(m, other):
    details = {"uuid": UUID, "expected_head_sha": m.sha, "merge_method": "squash", "bypass_rules": False} | other
    m.api.put = answer(409, "pending", **details)
    with pytest.raises(Refused, match="may still complete"):
        merge(m)
    assert m.api.polled == []


# --- while GitHub merges ------------------------------------------------------------------------


def test_a_failed_merge_is_a_refusal(m):
    m.api.polls = [answer(200, "failed", message="Head branch was modified\x1b[31m")]
    with pytest.raises(Refused, match="Head branch was modified") as e:
        merge(m)
    assert "\x1b" not in str(e.value)
    assert Merges(m.state, m.time.clock).get("me/app", 7) is None


def test_a_merge_that_takes_long_is_pending(m):
    m.api.polls = [POLL_PENDING]
    out = merge(m, delete_branch=True)
    assert "still merging" in out and "Call again" in out
    assert 150 <= sum(m.time.sleeps) <= 180 and max(m.time.sleeps) == 15
    assert audit(m)["merge"] == "pending" and m.api.deleted == []


def test_a_merge_that_ends_in_the_queue(m):
    m.api.polls = [POLL_PENDING, answer(200, "enqueued")]
    assert "not merged yet" in merge(m)


@pytest.mark.parametrize("poll", [answer(404, said="gone"), NoAnswer("x"), answer(502, said="x"), answer(200, "odd")])
def test_a_poll_that_fails_reads_the_pull_request(m, poll):
    m.api.polls = [poll]
    assert "unknown" in merge(m)


def test_switching_the_gate_off_mid_merge_stops_polling_and_is_no_refusal(m):
    m.api.polls = [POLL_PENDING, POLL_MERGED]
    m.api.when_polled = lambda: (m.cfg / "disabled").touch()
    assert "unknown" in merge(m)
    assert m.api.polled == [UUID]


def test_switching_the_gate_off_mid_merge_still_reports_a_merge(m):
    def off():
        (m.cfg / "disabled").touch()
        m.api.finish()

    m.api.polls = [POLL_PENDING]
    m.api.when_polled = off
    assert "Merged pull request #7" in merge(m)


@pytest.mark.parametrize(
    "stop",
    [
        lambda m: (m.cfg / "disabled").touch(),
        lambda m: write_rules(m, 'read = ["me/app"]\n'),
        lambda m: write_rules(m, 'repo = "me/other"\n'),
    ],
)
def test_the_branch_is_left_when_the_user_stopped_the_gate_mid_merge(m, stop):
    m.api.when_polled = lambda: stop(m)
    out = merge(m, delete_branch=True)
    assert "Merged pull request #7" in out and "branch is left" in out
    assert m.api.deleted == []


def test_a_pull_request_that_reads_as_something_else_is_unknown(m):
    def lost(*args):
        m.api.pull = lambda repo, number: [1]
        raise NoAnswer("lost")

    m.api.merge_async = lost
    assert "unknown" in merge(m)


def test_a_branch_github_deleted_itself_is_gone(m):
    m.api.when_polled = lambda: git("update-ref", "-d", "refs/heads/topic", cwd=m.bare)
    out = merge(m, delete_branch=True)
    assert "topic is already gone" in out and "branch is left" not in out


# --- calling again ------------------------------------------------------------------------------


def test_already_merged_before_the_call(m):
    m.api.finish()
    out = merge(m, delete_branch=True)
    assert m.api.sent == []
    assert "already merged into main as cccccccccccc" in out and "did not merge it" in out
    assert m.api.deleted == [("me/app", "topic")]


def test_already_merged_at_another_head_is_refused(m):
    m.api.finish()
    m.api.pr["head"]["sha"] = OTHER
    refused(m, "not open")


def test_a_pending_merge_is_followed_without_the_checks(m):
    m.api.polls = [POLL_PENDING]
    merge(m)
    m.api.sent.clear()
    m.api.polls = [POLL_MERGED]
    m.api.runs = [check_run(conclusion="failure")]
    m.api.pr["mergeable"] = None
    assert "Merged pull request #7" in merge(m)
    assert m.api.sent == []
    assert Merges(m.state, m.time.clock).get("me/app", 7) is None


def test_a_record_github_no_longer_knows_starts_afresh(m):
    Merges(m.state, m.time.clock).put("me/app", 7, m.sha, UUID)
    m.api.polls = [answer(404, said="gone"), POLL_MERGED]
    assert "Merged" in merge(m)
    assert len(m.api.sent) == 1


def test_a_merge_that_ended_while_the_gate_looked_is_merged(m):
    """The record's request is gone and the pull request was read before it merged."""
    Merges(m.state, m.time.clock).put("me/app", 7, m.sha, UUID)
    m.api.polls = [answer(404, said="gone")]
    m.api.when_polled = m.api.finish
    assert "already merged into main" in merge(m) and m.api.sent == []


def test_a_pull_request_merged_by_someone_else_during_the_checks_is_merged(m):
    m.api.before_put = m.api.finish
    out = merge(m)
    assert "already merged into main" in out and "did not merge it" in out and m.api.sent == []


def test_a_merge_that_took_its_branch_along_during_the_checks_is_merged(m):
    def merged():
        m.api.finish()
        git("update-ref", "-d", "refs/heads/topic", cwd=m.bare)

    m.api.before_put = merged
    assert "already merged into main" in merge(m) and m.api.sent == []


def test_a_merge_that_landed_while_mergeable_was_unknown_is_merged(m):
    m.api.pr["mergeable"] = None
    m.time.during = m.api.finish
    assert "already merged into main" in merge(m) and m.api.sent == []


def test_a_merge_that_landed_before_a_check_started_is_merged(m):
    def merged():
        m.api.finish()
        m.api.runs.append(check_run("closed", "in_progress", None))

    m.api.runs = [check_run(started_at=None)]
    m.time.during = lambda: m.api.pr["merged"] or merged()
    assert "already merged into main" in merge(m) and m.api.sent == []


@pytest.mark.parametrize("put", [answer(400, said="Pull Request is closed"), answer(409, "pending", uuid=UUID)])
def test_a_no_because_someone_else_just_merged_it_is_merged(m, put):
    real = m.api.merge_async

    def beaten(*args):
        m.api.finish()
        return real(*args)

    m.api.put, m.api.merge_async = put, beaten
    out = merge(m)
    assert "already merged into main" in out and "did not merge it" in out


def test_a_refused_retry_keeps_the_record_of_a_request_that_may_be_merging(m):
    m.api.put = NoAnswer("lost")
    assert "unknown" in merge(m)
    m.api.runs = [check_run("lint", conclusion="failure")]
    with pytest.raises(Refused, match="lint"):
        merge(m)
    with pytest.raises(Refused, match="merge of this pull request"):
        edit(m, base="other")


def test_the_off_switch_is_read_last(m, monkeypatch):
    """After every question to GitHub, each of which can take half a minute."""
    reads = {"branch": 0}
    real = m.api.branch

    def branch(repo, name):
        reads["branch"] += 1
        (m.cfg / "disabled").touch()
        return real(repo, name)

    m.api.branch = branch
    refused(m, "switched off")
    assert reads["branch"] == 1


def test_merged_without_a_readable_pull_request_claims_no_other_commit(m):
    m.api.put = answer(200, "merged", sha=MERGED)
    real = m.api.finish

    def finish():
        real()
        m.api.fail_pull = TimeoutError("x")

    m.api.finish = finish
    out = merge(m, delete_branch=True)
    assert "Another commit" not in out and "already merged" in out and "could not read" in out
    assert m.api.deleted == [] and "branch is left" in out


def test_a_state_directory_that_cannot_be_written_does_not_hide_a_merge(m, monkeypatch):
    def full(*args):
        raise OSError("No space left on device")

    m.api.when_polled = lambda: monkeypatch.setattr(Merges, "_write", full)
    assert "Merged pull request #7" in merge(m)


def test_a_record_without_an_id_starts_afresh(m):
    Merges(m.state, m.time.clock).put("me/app", 7, m.sha)
    assert "Merged" in merge(m)
    assert len(m.api.sent) == 1


def test_a_record_of_another_commit_refuses_only_while_it_merges(m):
    Merges(m.state, m.time.clock).put("me/app", 7, OTHER, UUID)
    m.api.polls = [POLL_PENDING]
    refused(m, "dddddddddddd")
    m.api.polls = [answer(200, "failed"), POLL_MERGED]
    assert "Merged" in merge(m)


def test_a_record_expires_after_a_day(m):
    merges = Merges(m.state, m.time.clock)
    merges.put("me/app", 7, OTHER, UUID)
    m.time.now += 24 * 3600 + 1
    assert merges.get("me/app", 7) is None


def test_a_corrupt_record_is_no_record(m):
    merges = Merges(m.state, m.time.clock)
    merges.put("me/app", 7, OTHER, UUID)
    [path] = (m.state / "merges").glob("*.json")
    assert path.stat().st_mode & 0o777 == 0o600
    for text in ("{", "[]", '{"merge": 5, "seen": 5}', '{"merge": {"sha": 1}, "seen": ["x"]}'):
        path.write_text(text)
        assert merges.get("me/app", 7) is None
        assert merges.first_seen("me/app", 7, m.sha) == m.time.now


def test_first_seen_is_kept_for_the_same_commit(m):
    merges = Merges(m.state, m.time.clock)
    start = merges.first_seen("me/app", 7, m.sha)
    m.time.now += 50
    merges.put("me/app", 7, m.sha)
    merges.drop("me/app", 7)
    assert merges.first_seen("ME/app", 7, m.sha) == start
    assert merges.first_seen("me/app", 7, OTHER) == m.time.now
    m.time.now -= 500  # a clock set back must not make the wait longer than it is
    assert merges.first_seen("me/app", 7, OTHER) == m.time.now


def test_a_second_call_at_the_same_time_is_told_at_once(m):
    with m.gate.git.try_lock(lock_key("ME/app", 7)) as held:
        assert held
        out = merge(m)
    assert "in progress" in out and "Call again" in out and m.api.sent == []
    write_rules(m, options="no_ci = true\n")
    with m.gate.git.try_lock(lock_key("me/app", 7)):
        assert merge(m).splitlines()[1] == "Warning: no CI on this repo."


# --- deleting the branch --------------------------------------------------------------------------


def test_the_branch_is_deleted_after_the_merge(m):
    out = merge(m, delete_branch=True)
    assert "Deleted topic" in out and m.api.deleted == [("me/app", "topic")]


def test_a_branch_that_cannot_be_deleted_leaves_the_merge_merged(m):
    def moved():
        git("update-ref", "refs/heads/topic", "main", cwd=m.bare)

    m.api.when_polled = moved
    out = merge(m, delete_branch=True)
    assert "Merged pull request #7" in out and "branch is left" in out and "moved" in out
    assert m.api.deleted == []


# --- changing the base meanwhile ------------------------------------------------------------------


def edit(env, **kwargs) -> str:
    return call(env, "pr_write", repo="me/app", action="edit", number=7, **kwargs)


def test_the_base_cannot_change_while_a_merge_runs(m):
    with m.gate.git.try_lock(lock_key("me/app", 7)), pytest.raises(Refused, match="merge of this pull request"):
        edit(m, base="other")
    merges = Merges(m.state, m.time.clock)
    merges.put("me/app", 7, m.sha, UUID)
    m.api.polls = [POLL_PENDING]
    with pytest.raises(Refused, match="merge of this pull request"):
        edit(m, base="other")
    assert m.api.sent == []
    assert "Edited" in edit(m, title="t")


@pytest.mark.parametrize("poll", [answer(200, "failed"), answer(200, "enqueued"), answer(404, said="gone")])
def test_a_finished_merge_does_not_block_the_base(m, poll):
    Merges(m.state, m.time.clock).put("me/app", 7, m.sha, UUID)
    m.api.polls = [poll]
    assert "Edited" in edit(m, base="other")


def test_a_merge_without_an_id_blocks_the_base_only_for_a_while(m):
    Merges(m.state, m.time.clock).put("me/app", 7, m.sha)
    with pytest.raises(Refused, match="merge of this pull request"):
        edit(m, base="other")
    m.time.now += 601
    assert "Edited" in edit(m, base="other")


def test_an_unreadable_answer_about_a_merge_blocks_the_base(m):
    Merges(m.state, m.time.clock).put("me/app", 7, m.sha, UUID)
    m.api.polls = [NoAnswer("x")]
    with pytest.raises(Refused, match="merge of this pull request"):
        edit(m, base="other")


# --- the other tools ------------------------------------------------------------------------------


def test_dispatch_reaches_pr_merge(m):
    out = m.gate.dispatch("pr_merge", {"repo": "me/app", "number": 7, "sha": m.sha, "title": "feat: x"})
    assert "Merged" in out and TOKEN not in out


def test_pr_write_does_not_offer_merging(m):
    with pytest.raises(Refused) as e:
        call(m, "pr_write", repo="me/app", action="merge", number=7)
    text = str(e.value)
    assert "pr_merge" not in text and "ask them to merge on GitHub" in text
    assert "do not ask for merging to be switched on" in text
