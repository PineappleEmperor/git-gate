"""gh is retired: no conversation started on this release sees it, and an older one's call refuses."""

import json

import anyio
import pytest

from conftest import call
from git_gate import Refused
from git_gate import call as calls
from git_gate.server import INSTRUCTIONS, build


def test_gh_is_not_registered(env):
    names = {t.name for t in anyio.run(build(env.gate).list_tools)}
    assert "gh" not in names and "gh" not in calls.TOOLS
    assert calls.RETIRED == ("gh",)


def test_instructions_say_agents_never_call_gh():
    assert "never call gh" in INSTRUCTIONS


@pytest.mark.parametrize(
    ("args", "replacement"),
    [
        (["pr", "view", "7"], 'the pr_read tool, action "view"'),
        (["pr", "list", "--state", "all"], 'the pr_read tool, action "list"'),
        (["pr", "diff", "7"], 'the pr_read tool, action "diff"'),
        (["pr", "status"], 'the pr_read tool, action "list"'),
        (["pr", "checks", "7"], "checks tool"),
        (["pr", "checks", "7", "--watch"], "checks tool"),
        (["run", "list"], "runs tool"),
        (["run", "view", "5", "--log-failed"], "run tool"),
        (["run", "watch", "5"], "run tool, with wait=true"),
        (["run", "download", "5"], "not supported"),
        (["issue", "view", "3"], 'the issue_read tool, action "view"'),
        (["issue", "list"], 'the issue_read tool, action "list"'),
        (["issue", "create", "--title", "x"], "the issue_write tool, action create"),
        (["issue", "comment", "3"], "nothing: comments are the user's"),
        (["pr", "comment", "7"], "nothing: comments are the user's"),
        (["release", "list"], 'release tool, action "list"'),
        (["release", "view", "v1"], 'release tool, action "view"'),
        (["release", "download", "v1"], "not supported"),
        (["repo", "view"], 'api_get tool, path ""'),
        (["api", "repos/{owner}/{repo}/labels"], "api_get tool"),
        (["workflow", "list"], 'api_get tool, path "actions/workflows"'),
        (["workflow", "view", "ci.yml"], 'api_get tool, path "actions/workflows"'),
        (["label", "list"], 'api_get tool, path "labels"'),
        (["pr", "create", "--title", "x"], "the pr_write tool, action create"),
        (["pr", "review", "7"], "nothing: reviews and approvals are the user's"),
        (["run", "rerun", "5"], "workflow_run tool"),
        (["pr", "merge", "7"], "merging"),
        (["search", "issues", "flaky"], 'the issue_read tool, action "list" with search'),
        (["search", "prs", "flaky"], 'the pr_read tool, action "list" with search'),
        (["browse"], "typed tools: pr_read, issue_read,"),
        ([], "the write tools (pr_write, issue_write,"),
    ],
)
def test_a_gh_call_from_an_older_conversation_names_its_replacement(env, args, replacement):
    with pytest.raises(Refused) as e:
        env.gate.dispatch("gh", {"repo": "me/app", "args": args})
    text = str(e.value)
    assert text.startswith("gh is retired")
    assert replacement in text
    assert "new conversation" in text


def test_no_replacement_names_a_tool_this_release_does_not_register():
    """The split pr and issue tools are named by their new names, never as "the pr tool"."""
    import re

    from git_gate import ghpolicy

    for text in [*ghpolicy.READS.values(), *ghpolicy.WRITES.values()]:
        for name in re.findall(r"\bthe (\w+) tool\b", text):
            assert name in calls.TOOLS, text
    listed = re.split(r"[:,()]\s*|\s+and\s+", ghpolicy.ALL.partition(": ")[2])
    assert {n for n in listed if n and " " not in n} <= set(calls.TOOLS)
    assert {"pr_read", "pr_write", "issue_read", "issue_write"} <= set(listed)


def test_a_retired_call_is_audited_and_asks_github_nothing(env):
    env.gate.github = None  # any use of GitHub would fail
    with pytest.raises(Refused, match="gh is retired"):
        call(env, "gh", repo="me/app", args=["pr", "view", "7"])
    line = json.loads((env.state / "audit.log").read_text().splitlines()[-1])
    assert (line["tool"], line["outcome"]) == ("gh", "refused")


def test_odd_arguments_still_get_the_refusal(env):
    for args in (None, "pr view", [1, 2], ["pr"]):
        with pytest.raises(Refused, match="gh is retired"):
            env.gate.dispatch("gh", {"repo": "me/app", "args": args})


def test_the_gate_runs_no_gh(env):
    assert not hasattr(env.gate, "gh_bin")
