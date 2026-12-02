"""ci.require_checks: whether a commit's checks allow a merge, once CI has had time to start."""

from datetime import UTC, datetime

import pytest

from conftest import TOKEN, FakeOpener, Turns
from git_gate import Refused
from git_gate.ci import Context, require_checks
from git_gate.config import load_rules
from git_gate.github import GitHub
from test_ci import COMMIT_RUNS, NO_ACCESS, RUNS, SHA, STATUS, FakeTime, check_run, status, workflow_run

NO_STATUSES = {"state": "success", "total_count": 0, "statuses": []}


class Case:
    """One pull request's commit: `seen` and `opened` are seconds ago, when the gate and GitHub first had it."""

    def __init__(self, env):
        self.time = FakeTime()
        self.client = GitHub(TOKEN)
        self.client._opener = FakeOpener({STATUS: NO_STATUSES})
        self.replies = self.client._opener.replies
        self.seen, self.opened = 10_000.0, 10_000.0
        self.ctx = Context(
            load_rules(env.cfg), self.client, env.gate.git, 200_000, self.time.sleep, self.time.clock, self.time.clock
        )

    def ago(self, seconds: float) -> str:
        return datetime.fromtimestamp(self.time.now - seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def checks(self, *runs: dict) -> dict:
        return {"total_count": len(runs), "check_runs": list(runs)}

    def require(self, no_ci: bool = False) -> list[str]:
        now = self.time.now
        return require_checks(
            self.ctx, "me/app", SHA, no_ci, seen=now - self.seen, opened=now - self.opened
        )  # fmt: skip


@pytest.fixture
def case(env):
    c = Case(env)
    c.replies[RUNS] = c.checks(check_run(started_at=c.ago(10_000)))
    return c


# --- settling -----------------------------------------------------------------------------------


def test_a_settled_commit_is_judged_at_once(case):
    assert case.require() == []
    assert case.time.sleeps == []


def test_a_fresh_commit_waits_three_minutes_for_ci_to_start(case):
    case.seen, case.opened = 0, 0
    case.replies[RUNS] = case.checks(check_run(started_at=case.ago(0)))
    assert case.require() == []
    assert sum(case.time.sleeps) == 180 and max(case.time.sleeps) <= 30


def test_the_wait_counts_from_when_the_gate_first_saw_the_commit(case):
    case.seen, case.opened = 100, 100
    case.replies[RUNS] = case.checks(check_run(started_at=case.ago(90)))
    case.require()
    assert sum(case.time.sleeps) == 80


def test_an_old_pull_request_with_an_old_check_has_settled(case):
    case.seen = 0
    case.require()
    assert case.time.sleeps == []


def test_an_old_check_on_a_new_pull_request_still_waits(case):
    """The branch's push run is old, but the pull request's own runs may be about to start."""
    case.seen, case.opened = 0, 5
    case.require()
    assert sum(case.time.sleeps) == 180


def test_an_old_pull_request_without_a_check_still_waits(case):
    case.seen = 0
    case.replies[RUNS] = case.checks()
    with pytest.raises(Refused, match="no check"):
        case.require()
    assert sum(case.time.sleeps) == 180


def test_a_check_without_a_time_does_not_count_as_old(case):
    case.seen = 0
    case.replies[RUNS] = case.checks(check_run(started_at=None))
    case.require()
    assert sum(case.time.sleeps) == 180


@pytest.mark.parametrize(
    ("late", "word"),
    [(check_run("slow", "queued", None), "wait=true"), (check_run("slow", conclusion="failure"), "slow")],
)
def test_ci_that_starts_late_is_seen(case, late, word):
    case.seen, case.opened = 0, 0
    fast = check_run("fast", started_at=case.ago(0))
    case.replies[RUNS] = Turns([case.checks(fast)] * 4 + [case.checks(fast, late)])
    with pytest.raises(Refused, match=word):
        case.require()
    assert sum(case.time.sleeps) == 120


def test_the_gate_is_rechecked_after_each_sleep(case):
    case.seen, case.opened = 0, 0
    case.replies[RUNS] = case.checks()

    def off():
        raise Refused("switched off")

    object.__setattr__(case.ctx, "recheck", off)
    with pytest.raises(Refused, match="switched off"):
        case.require()
    assert len(case.time.sleeps) == 1


# --- the verdict --------------------------------------------------------------------------------


def test_a_failing_check_refuses_without_a_wait(case):
    case.seen, case.opened = 0, 0
    case.replies[RUNS] = case.checks(check_run(), check_run("lint", conclusion="failure"))
    with pytest.raises(Refused, match="lint"):
        case.require()
    assert case.time.sleeps == []


def test_a_running_check_refuses_and_names_the_checks_tool(case):
    case.replies[RUNS] = case.checks(check_run("lint", "in_progress", None))
    with pytest.raises(Refused, match=r"lint.*checks.*wait=true"):
        case.require()


@pytest.mark.parametrize("state", ["pending", "failure", "error"])
def test_a_commit_status_counts(case, state):
    case.replies[STATUS] = {"statuses": [status(state=state)]}
    with pytest.raises(Refused, match="ci/netlify"):
        case.require()


def test_skipped_checks_alone_are_no_pass(case):
    case.replies[RUNS] = case.checks(check_run(conclusion="skipped"), check_run("b", conclusion="neutral"))
    with pytest.raises(Refused, match="none of them succeeded"):
        case.require()
    assert case.require(no_ci=True) == ["Warning: no CI on this repo."]


def test_one_success_beside_skipped_checks_passes(case):
    case.replies[RUNS] = case.checks(
        check_run("a", conclusion="skipped", started_at=case.ago(9_000)), check_run("b", started_at=case.ago(9_000))
    )
    assert case.require() == []


def test_no_checks_refuse_unless_the_repo_has_no_ci(case):
    case.replies[RUNS] = case.checks()
    with pytest.raises(Refused, match="no check"):
        case.require()
    assert case.require(no_ci=True) == ["Warning: no CI on this repo; no checks visible to the gate."]


def test_a_failing_check_refuses_with_no_ci_too(case):
    case.replies[RUNS] = case.checks(check_run("lint", conclusion="failure"))
    with pytest.raises(Refused, match="lint"):
        case.require(no_ci=True)


# --- what a private repo hides ------------------------------------------------------------------


def actions(*runs: dict) -> dict:
    return {"total_count": len(runs), "workflow_runs": list(runs)}


def test_unreadable_commit_statuses_refuse_and_name_the_permission(case):
    case.replies[STATUS] = NO_ACCESS
    with pytest.raises(Refused, match=r'"Commit statuses".*read'):
        case.require()


def test_actions_runs_stand_in_for_hidden_check_runs(case):
    case.replies[RUNS] = NO_ACCESS
    case.replies[COMMIT_RUNS] = actions(workflow_run(workflow_id=1, created_at=case.ago(9_000)))
    [note] = case.require()
    assert "Actions runs" in note and "other apps" in note
    assert case.time.sleeps == []


def test_a_later_pull_request_run_does_not_hide_a_failed_push_run(case):
    case.replies[RUNS] = NO_ACCESS
    case.replies[COMMIT_RUNS] = actions(
        workflow_run(id=9, workflow_id=1, event="pull_request"),
        workflow_run(id=8, workflow_id=1, event="push", conclusion="failure"),
    )
    with pytest.raises(Refused, match="CI"):
        case.require()


def test_a_rerun_replaces_the_run_before_it(case):
    case.replies[RUNS] = NO_ACCESS
    case.replies[COMMIT_RUNS] = actions(
        workflow_run(id=9, workflow_id=1, created_at=case.ago(9_000)),
        workflow_run(id=8, workflow_id=1, created_at=case.ago(9_500), conclusion="failure"),
    )
    assert len(case.require()) == 1
