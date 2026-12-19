"""Mirror.merge_changes: the protected files that merging a branch into main would change."""

import os
from pathlib import Path

import pytest

from conftest import TOKEN, commit, git
from git_gate import Refused
from git_gate.config import DEFAULT_HANDOVER_PATHS, canonical_pattern, load_rules
from git_gate.mirror import MergeChanges, Mirror

REPO = "me/app"
WF = ".github/workflows/ci.yml"
NONE = MergeChanges((), ())
OLD = "a" * 40
NEW = "b" * 40
WORKFLOW = """\
on: push
jobs:
  ci:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@{ref} # {tag}
      - name: py
        uses: "actions/setup-python@v5"
      - run: |
          echo hi
"""


class Repo:
    """GitHub's copy of me/app: main is the user's, the branch `topic` is the pull request's."""

    def __init__(self, env):
        self.env = env
        self.mirror = Mirror(env.gate.git, env.state)
        self.rules = load_rules(env.cfg)
        self.seed: Path = env.tmp / "seed"

    def write(self, files: dict[str, str]) -> None:
        for path, content in files.items():
            commit(self.seed, path, content)

    def link(self, path: str, target: str) -> None:
        (self.seed / path).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, self.seed / path)
        git("add", path, cwd=self.seed)
        git("commit", "-q", "-m", f"link {path}", cwd=self.seed)

    def branch(self, start: str = "main") -> None:
        git("switch", "-q", "-c", "topic", start, cwd=self.seed)

    def main(self) -> None:
        git("switch", "-q", "main", cwd=self.seed)

    def changes(self, *extra: str) -> MergeChanges:
        git("push", "-q", "--force", self.env.url, "main", "topic", cwd=self.seed)
        heads = self.mirror.sync(REPO, TOKEN, self.rules, "sha1")
        patterns = DEFAULT_HANDOVER_PATHS + tuple(canonical_pattern(p) for p in extra)
        return self.mirror.merge_changes(REPO, heads["topic"], heads["main"], patterns, self.rules)


@pytest.fixture
def repo(env):
    return Repo(env)


def test_a_workflow_edit_and_a_deletion_are_found(repo):
    repo.write({WF: "on: push", ".github/workflows/b.yml": "on: push"})
    repo.branch()
    repo.write({WF: "on: [push]", "ok.txt": "x"})
    git("rm", "-q", ".github/workflows/b.yml", cwd=repo.seed)
    git("commit", "-q", "-m", "rm", cwd=repo.seed)
    assert repo.changes() == MergeChanges((".github/workflows/b.yml", WF), ())


def test_an_ordinary_edit_behind_a_newer_workflow_passes(repo):
    repo.write({WF: "v1"})
    repo.branch()
    repo.write({"ok.txt": "x"})
    repo.main()
    repo.write({WF: "v2"})
    assert repo.changes() == NONE


def test_a_change_made_and_taken_back_passes(repo):
    repo.write({WF: "v1"})
    repo.branch()
    repo.write({WF: "v2"})
    repo.write({WF: "v1", "ok.txt": "x"})
    assert repo.changes() == NONE


def test_an_edit_that_follows_mains_rename_into_the_workflows_is_found(repo):
    text = "".join(f"line {n}\n" for n in range(20))
    repo.write({"scripts/build.yml": text})
    repo.branch()
    repo.write({"scripts/build.yml": text + "evil\n"})
    repo.main()
    (repo.seed / ".github/workflows").mkdir(parents=True)
    git("mv", "scripts/build.yml", ".github/workflows/build.yml", cwd=repo.seed)
    git("commit", "-q", "-m", "move", cwd=repo.seed)
    assert repo.changes() == MergeChanges((".github/workflows/build.yml",), ())


def test_criss_cross_history_that_brings_an_old_workflow_back_is_found(repo):
    repo.write({WF: "v1"})
    repo.branch()
    repo.write({"x.txt": "x"})
    repo.main()
    repo.write({WF: "v2"})
    old_main = git("rev-parse", "main", cwd=repo.seed)
    git("merge", "-q", "--no-edit", "topic", cwd=repo.seed)
    git("switch", "-q", "topic", cwd=repo.seed)
    git("merge", "-q", "--no-edit", "-s", "ours", old_main, cwd=repo.seed)
    assert repo.changes() == MergeChanges((WF,), ())


# --- links --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("links", "edit"),
    [
        ({".githooks/pre-push": "../scripts/hook.sh"}, "scripts/hook.sh"),
        ({".githooks/pre-push": "../bin/hook", "bin/hook": "../scripts/hook.sh"}, "scripts/hook.sh"),
        ({".githooks/pre-push": "../cur/hook.sh", "cur": "scripts"}, "scripts/hook.sh"),
        ({".githooks": "scripts"}, "scripts/hook.sh"),
        ({".githooks": "scripts"}, "scripts/deep/new.sh"),
        ({".githooks": "Scripts"}, "scripts/hook.sh"),
        ({".github": "scripts"}, "scripts/workflows/ci.yml"),
        ({".githooks/pre-push": "../scripts/missing.sh"}, "scripts/missing.sh"),
        ({".githooks/all": ".."}, "anything.txt"),
    ],
)
def test_an_edit_of_what_a_protected_link_leads_to_is_found(repo, links, edit):
    repo.write({"scripts/hook.sh": "#!/bin/sh"})
    for path, target in links.items():
        repo.link(path, target)
    repo.branch()
    repo.write({edit: "changed"})
    assert repo.changes() == MergeChanges((edit,), ())


@pytest.mark.parametrize(
    "links", [{"Cur": "scripts"}, {"Cur": "scripts", "cur": "other"}, {"Cur": "o", "cur": "scripts"}]
)
def test_linked_folders_on_the_way_are_found_in_any_case(repo, links):
    """On a file system that ignores case, the link leads through whichever of them is there."""
    repo.write({"scripts/hook.sh": "#!/bin/sh"})
    for path, target in links.items():
        repo.link(path, target)
    repo.link(".githooks/pre-push", "../cur/hook.sh")
    repo.branch()
    repo.write({"scripts/hook.sh": "changed"})
    assert repo.changes() == MergeChanges(("scripts/hook.sh",), ())


def test_an_unrelated_edit_beside_protected_links_passes(repo):
    repo.write({"scripts/hook.sh": "#!/bin/sh"})
    repo.link(".githooks/pre-push", "../scripts/hook.sh")
    repo.link("docs", "scripts")
    repo.branch()
    repo.write({"scripts/other.sh": "x", "src/a.py": "x"})
    assert repo.changes() == NONE


def test_a_link_put_above_a_missing_target_is_found(repo):
    repo.link(".githooks/pre-push", "../hooks/pre-push")
    repo.write({"tools/pre-push": "x"})
    repo.branch()
    repo.link("hooks", "tools")
    assert repo.changes() == MergeChanges(("hooks",), ())


def test_a_changed_link_in_the_chain_is_found(repo):
    repo.write({"v1/hook.sh": "1", "v2/hook.sh": "2"})
    repo.link("cur", "v1")
    repo.link(".githooks/pre-push", "../cur/hook.sh")
    repo.branch()
    (repo.seed / "cur").unlink()
    repo.link("cur", "v2")
    assert repo.changes() == MergeChanges(("cur",), ())


def test_new_links_that_reach_a_handover_path_are_found(repo):
    repo.branch()
    target = git("rev-parse", "HEAD", cwd=repo.seed)
    repo.link(".github", "ci")
    git("update-index", "--add", "--cacheinfo", f"160000,{target},.claude/skill", cwd=repo.seed)
    git("commit", "-q", "-m", "gitlink", cwd=repo.seed)
    assert repo.changes() == MergeChanges((".claude/skill", ".github"), ())


def test_a_link_loop_is_refused(repo):
    repo.link(".githooks/a", "b")
    repo.link(".githooks/b", "a")
    repo.branch()
    repo.write({"ok.txt": "x"})
    with pytest.raises(Refused, match="symlink loop"):
        repo.changes()


@pytest.mark.parametrize("target", ["/etc/passwd", "../../x", "../../../../x"])
def test_a_target_outside_the_repo_is_ignored(repo, target):
    repo.link(".githooks/pre-push", target)
    repo.branch()
    repo.write({"x": "x", "etc/passwd": "x"})
    assert repo.changes() == NONE


def test_a_conflict_is_refused(repo):
    repo.write({"a.txt": "1"})
    repo.branch()
    repo.write({"a.txt": "2"})
    repo.main()
    repo.write({"a.txt": "3"})
    with pytest.raises(Refused, match="conflicts with"):
        repo.changes()


# --- version bumps ------------------------------------------------------------------------------


def edited(repo, before: str, after: str, path: str = WF, *extra: str) -> MergeChanges:
    repo.write({path: before})
    repo.branch()
    repo.write({path: after})
    return repo.changes(*extra)


BEFORE = WORKFLOW.format(ref=OLD, tag="v7.0.1")


@pytest.mark.parametrize(
    "after",
    [
        WORKFLOW.format(ref=NEW, tag="v7.1.0"),
        BEFORE.replace("setup-python@v5", "setup-python@v6"),
        BEFORE.replace(f"{OLD} # v7.0.1", "v8"),
    ],
)
def test_a_version_bump_is_a_bump(repo, after):
    assert edited(repo, BEFORE, after) == MergeChanges((), (WF,))


@pytest.mark.parametrize(
    "after",
    [
        BEFORE.replace("actions/checkout", "evil/checkout"),
        BEFORE.replace("          echo hi\n", "          echo hi\n          echo more\n"),
        BEFORE.replace("echo hi", "echo ho"),
        BEFORE.replace("on: push", "on: pull_request_target"),
        BEFORE.replace(OLD, NEW).replace("echo hi", "echo ho"),
        BEFORE.replace(f"@{OLD}", "@$(id)"),
        BEFORE.replace("# v7.0.1", "# v7;id"),
        BEFORE.replace('setup-python@v5"', "setup-python@v5"),
        BEFORE.replace("      - uses: actions/checkout", "        uses: actions/checkout"),
    ],
)
def test_any_other_workflow_edit_is_not_a_bump(repo, after):
    assert after != BEFORE
    assert edited(repo, BEFORE, after) == MergeChanges((WF,), ())


def test_a_uses_line_in_a_script_cannot_carry_shell(repo):
    before = BEFORE.replace("echo hi", "uses: a/b@v1")
    assert edited(repo, before, before.replace("a/b@v1", "a/b@$(id)")) == MergeChanges((WF,), ())


def test_a_mode_change_is_not_a_bump(repo):
    repo.write({WF: BEFORE})
    repo.branch()
    (repo.seed / WF).chmod(0o755)
    repo.write({WF: WORKFLOW.format(ref=NEW, tag="v8")})
    assert repo.changes() == MergeChanges((WF,), ())


def test_a_new_workflow_is_not_a_bump(repo):
    repo.branch()
    repo.write({WF: BEFORE})
    assert repo.changes() == MergeChanges((WF,), ())


def test_a_bump_outside_the_workflows_is_not_a_bump(repo):
    path = ".github/actions/x/action.yml"
    after = WORKFLOW.format(ref=NEW, tag="v8")
    assert edited(repo, BEFORE, after, path, ".github/actions/**") == MergeChanges((path,), ())


def test_bumps_and_other_files_are_kept_apart(repo):
    repo.write({WF: BEFORE, ".claude/settings.json": "{}"})
    repo.branch()
    repo.write({WF: WORKFLOW.format(ref=NEW, tag="v8"), ".claude/settings.json": "{ }", "ok": "x"})
    assert repo.changes() == MergeChanges((".claude/settings.json",), (WF,))
