import io
import json
import os
import re
import threading
import time
import urllib.error

import pytest

import git_gate.gate as gate_module
from conftest import TOKEN, call, commit, git, make_bundle, push
from git_gate import Refused, handover
from git_gate.config import load_rules
from git_gate.gate import Gate
from git_gate.github import GitHub
from git_gate.handover import Handovers
from git_gate.mirror import Mirror


def remote_ref(env, branch: str) -> str:
    return git("for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}", cwd=env.bare)


def remote_refs(env) -> str:
    return git("for-each-ref", "--format=%(objectname) %(refname)", cwd=env.bare)


def mirror_ref(env, ref: str) -> str:
    return git(f"--git-dir={env.state / 'mirrors/me/app.git'}", "for-each-ref", "--format=%(objectname)", ref)


def main_sha(env) -> str:
    return remote_ref(env, "main")


def staging_empty(env) -> bool:
    return list((env.state / "staging").iterdir()) == []


# --- pushing a feature branch --------------------------------------------------------------


def test_push_feature_branch(env, checkout):
    git("switch", "-q", "-c", "feat", cwd=checkout)
    tip = commit(checkout, "a.txt")
    out = push(env, checkout, "feat")
    assert "Pushed 1 commit" in out
    assert "https://github.com/me/app/compare/main...feat" in out
    assert "This push deploys." not in out
    assert remote_ref(env, "feat") == tip
    assert staging_empty(env)

    env.api.open_pulls["feat"] = "https://github.com/me/app/pull/7"
    tip = commit(checkout, "b.txt")
    out = push(env, checkout, "feat")
    assert "https://github.com/me/app/pull/7" in out
    assert "/compare/" not in out
    assert remote_ref(env, "feat") == tip

    (env.cfg / "rules.toml").write_text(
        f'workspaces = ["{env.ws}"]\n[repos]\n"me/app" = {{ access = "write", push_deploys = true }}\n'
    )
    tip = commit(checkout, "c.txt")
    out = push(env, checkout, "feat")
    assert "This push deploys." in out.splitlines()
    assert remote_ref(env, "feat") == tip


def test_push_fast_forward_and_up_to_date(env, checkout):
    git("switch", "-q", "-c", "f", cwd=checkout)
    commit(checkout, "a.txt")
    push(env, checkout, "f")
    sha = commit(checkout, "b.txt")
    push(env, checkout, "f")
    assert remote_ref(env, "f") == sha
    out = env.ws / "again.bundle"
    make_bundle(checkout, out, "f", "origin/main")
    assert "already at" in call(env, "push", repo="me/app", branch="f", bundle=str(out))


def test_push_rejects_bad_branch_names(env, checkout):
    git("switch", "-q", "-c", "ok", cwd=checkout)
    commit(checkout, "a.txt")
    out = make_bundle(checkout, env.ws / "ok.bundle", "ok")
    for bad in ("--force", "a..b", "HEAD", "x:y", ""):
        with pytest.raises(Refused):
            call(env, "push", repo="me/app", branch=bad, bundle=str(out))
    assert remote_ref(env, "ok") == ""


def test_push_bundle_must_hold_only_the_branch(env, checkout):
    git("switch", "-q", "-c", "t", cwd=checkout)
    commit(checkout, "a.txt")
    git("tag", "v9", cwd=checkout)
    out = env.ws / "t.bundle"
    git("bundle", "create", "-q", str(out), "t", "v9", "--not", "--remotes=origin", cwd=checkout)
    with pytest.raises(Refused, match="exactly one ref"):
        call(env, "push", repo="me/app", branch="t", bundle=str(out))
    with pytest.raises(Refused, match="exactly one ref"):
        call(env, "push", repo="me/app", branch="other", bundle=str(make_bundle(checkout, env.ws / "u.bundle", "t")))
    assert git("tag", cwd=env.bare) == ""
    assert remote_ref(env, "t") == ""


def test_read_only_repo_cannot_push(env, checkout):
    git("switch", "-q", "-c", "x", cwd=checkout)
    commit(checkout, "a.txt")
    with pytest.raises(Refused, match="read-only"):
        push(env, checkout, "x", repo="other/lib")


def test_clean_merge_of_main_with_workflow_change_passes(env, checkout):
    git("switch", "-q", "-c", "topic", cwd=checkout)
    commit(checkout, "topic.txt")
    seed = env.tmp / "seed"
    commit(seed, ".github/workflows/ci.yml", "on: push")
    git("push", "-q", env.url, "main", cwd=seed)
    git("fetch", "-q", "origin", cwd=checkout)
    git("merge", "-q", "--no-edit", "origin/main", cwd=checkout)
    assert "Pushed" in push(env, checkout, "topic")


def test_stale_fork_with_old_workflows_is_refused_with_rebase_advice(env, checkout):
    """Main gaining a workflow fix after the fork: the branch would run the old workflow on GitHub.

    The branch never changed the file, so the agent is told to rebase; nothing is handed over (I2).
    """
    git("switch", "-q", "-c", "topic", cwd=checkout)
    commit(checkout, "topic.txt")
    seed = env.tmp / "seed"
    commit(seed, ".github/workflows/ci.yml", "on: push")
    git("push", "-q", env.url, "main", cwd=seed)
    with pytest.raises(Refused) as e:
        push(env, checkout, "topic")
    msg = str(e.value)
    assert "gitgatepush" not in msg and "It changes" not in msg
    assert ".github/workflows/ci.yml" in msg and "does not change" in msg
    assert "fetch, then rebase or merge origin/main, and push again" in msg
    assert Handovers(env.state).open() == []
    assert remote_ref(env, "topic") == ""
    assert json.loads((env.state / "audit.log").read_text().splitlines()[-1])["outcome"] == "refused"

    git("fetch", "-q", "origin", cwd=checkout)
    git("rebase", "-q", "origin/main", cwd=checkout)
    assert "Pushed" in push(env, checkout, "topic")


def test_stale_fork_changing_the_same_workflow_is_handed_over(env, checkout):
    git("switch", "-q", "-c", "topic", cwd=checkout)
    commit(checkout, ".github/workflows/ci.yml", "on: pull_request")
    seed = env.tmp / "seed"
    commit(seed, ".github/workflows/ci.yml", "on: push")
    git("push", "-q", env.url, "main", cwd=seed)
    with pytest.raises(Refused, match=r"gitgatepush \d+") as e:
        push(env, checkout, "topic")
    assert "It changes 1 file(s) under handover paths: .github/workflows/ci.yml." in str(e.value)
    assert "rebase or merge origin/main" not in str(e.value)
    assert len(Handovers(env.state).open()) == 1


def test_stale_fork_with_its_own_workflow_change_rebases_first(env, checkout):
    """Stale files refuse the push outright; the branch's own change is handed over once it is rebased."""
    git("switch", "-q", "-c", "topic", cwd=checkout)
    commit(checkout, ".github/workflows/release.yml", "on: tag")
    seed = env.tmp / "seed"
    commit(seed, ".github/workflows/ci.yml", "on: push")
    git("push", "-q", env.url, "main", cwd=seed)
    with pytest.raises(Refused) as e:
        push(env, checkout, "topic")
    assert "gitgatepush" not in str(e.value) and "rebase or merge origin/main" in str(e.value)
    assert "ci.yml" in str(e.value) and "release.yml" not in str(e.value)
    assert Handovers(env.state).open() == []

    git("fetch", "-q", "origin", cwd=checkout)
    git("rebase", "-q", "origin/main", cwd=checkout)
    with pytest.raises(Refused, match=r"gitgatepush \d+") as e:
        push(env, checkout, "topic")
    assert "It changes 1 file(s) under handover paths: .github/workflows/release.yml." in str(e.value)
    (h,) = Handovers(env.state).open()
    assert h.protected == (".github/workflows/release.yml",)


def test_stale_fork_without_workflow_drift_passes(env, checkout):
    git("switch", "-q", "-c", "topic", cwd=checkout)
    commit(checkout, "topic.txt")
    seed = env.tmp / "seed"
    commit(seed, "docs/later.md", "later")
    git("push", "-q", env.url, "main", cwd=seed)
    assert "Pushed" in push(env, checkout, "topic")


def test_merging_main_into_a_pushed_branch_after_a_workflow_change_passes(env, checkout):
    git("switch", "-q", "-c", "topic", cwd=checkout)
    commit(checkout, "topic.txt")
    assert "Pushed" in push(env, checkout, "topic")
    seed = env.tmp / "seed"
    commit(seed, ".github/workflows/ci.yml", "on: push")
    git("push", "-q", env.url, "main", cwd=seed)
    git("fetch", "-q", "origin", cwd=checkout)
    git("merge", "-q", "--no-edit", "origin/main", cwd=checkout)
    tip = git("rev-parse", "HEAD", cwd=checkout)
    assert "Pushed" in push(env, checkout, "topic")
    assert remote_ref(env, "topic") == tip


WORKFLOW_SCOPE = (
    "refusing to allow a Personal Access Token to create or update workflow `.github/workflows/ci.yml` "
    "without `workflow` scope"
)


def reject_pushes(env, message: str) -> None:
    """GitHub's receive side, as far as a test needs it: refuse every push with `message`."""
    hook = env.bare / "hooks/pre-receive"
    hook.write_text(f"#!/bin/sh\necho '{message}' >&2\nexit 1\n")
    hook.chmod(0o755)
    git("config", "core.hooksPath", str(env.bare / "hooks"), cwd=env.bare)  # the gate's config turns hooks off


def test_github_refusing_the_tokens_workflow_push_becomes_a_handover(env, checkout):
    """I1: merging main after a workflow change can pass the gate yet die at GitHub for want of the
    Workflows permission. The user's own push is not bound by the token, so it is handed over."""
    git("switch", "-q", "-c", "topic", cwd=checkout)
    commit(checkout, "topic.txt")
    first = remote_ref(env, "main")
    assert "Pushed" in push(env, checkout, "topic")
    pushed = remote_ref(env, "topic")
    seed = env.tmp / "seed"
    commit(seed, ".github/workflows/ci.yml", "on: push")
    git("push", "-q", env.url, "main", cwd=seed)
    git("fetch", "-q", "origin", cwd=checkout)
    git("merge", "-q", "--no-edit", "origin/main", cwd=checkout)
    tip = git("rev-parse", "HEAD", cwd=checkout)
    reject_pushes(env, WORKFLOW_SCOPE)
    with pytest.raises(Refused) as e:
        push(env, checkout, "topic")
    msg = str(e.value)
    assert "GitHub refuses workflow changes from the gate's token" in msg
    hid = int(re.findall(r"gitgatepush (\d+)", msg)[0])
    h = Handovers(env.state).get(hid)
    assert (h.sha, h.base, h.lease, h.branch) == (tip, pushed, None, "topic")
    assert "GitHub refuses workflow changes" in h.reason
    assert mirror_ref(env, f"refs/gate/handover/{hid}") == tip
    assert remote_ref(env, "topic") == pushed != first
    assert json.loads((env.state / "audit.log").read_text().splitlines()[-1])["outcome"] == "handover"

    (env.bare / "hooks/pre-receive").unlink()  # the user's SSH push is not bound by the token
    out = io.StringIO()
    assert handover.main([str(hid)], stdin=io.StringIO("y\n"), stdout=out, base_url=env.gate.git.base_url) == 0
    assert remote_ref(env, "topic") == tip
    assert Handovers(env.state).open() == []


def test_other_github_rejections_stay_plain_refusals(env, checkout):
    git("switch", "-q", "-c", "topic", cwd=checkout)
    commit(checkout, "topic.txt")
    reject_pushes(env, "pre-receive hook declined")
    with pytest.raises(Refused, match="git push was rejected") as e:
        push(env, checkout, "topic")
    assert "gitgatepush" not in str(e.value)
    assert Handovers(env.state).open() == []


# --- refusals become handovers -------------------------------------------------------------


def _setup_default(env, checkout):
    return "main", "default branch", main_sha(env), None


def _setup_pattern(env, checkout):
    git("switch", "-q", "-c", "release/1", cwd=checkout)
    return "release/1", "protected pattern", main_sha(env), None


def _setup_github_protected(env, checkout):
    git("switch", "-q", "-c", "guarded", cwd=checkout)
    remote = commit(checkout, "g.txt")
    git("push", "-q", "origin", "guarded", cwd=checkout)
    env.api.protected.add("guarded")
    return "guarded", "protected on GitHub", remote, None


def _setup_ruleset(env, checkout):
    git("switch", "-q", "-c", "ruled", cwd=checkout)
    env.api.rules["ruled"] = {"pull_request", "creation"}
    return "ruled", "ruleset rules: pull_request", main_sha(env), None


def _setup_non_fast_forward(env, checkout):
    git("switch", "-q", "-c", "f", cwd=checkout)
    remote = commit(checkout, "a.txt")
    git("push", "-q", "origin", "f", cwd=checkout)
    git("reset", "-q", "--hard", "HEAD~1", cwd=checkout)
    return "f", "not a fast-forward", remote, remote


def _path_case(path):
    def setup(env, checkout):
        git("switch", "-q", "-c", "paths", cwd=checkout)
        commit(checkout, "ok.txt")
        commit(checkout, path, "changed")
        return "paths", "handover path", main_sha(env), None

    return setup


def _setup_extra_path(env, checkout):
    (env.cfg / "rules.toml").write_text(
        f'workspaces = ["{env.ws}"]\n[repos]\n"me/app" = {{ access = "write", handover_paths = ["skills/**"] }}\n'
    )
    git("switch", "-q", "-c", "skill", cwd=checkout)
    commit(checkout, "skills/x/SKILL.md", "new")
    return "skill", "skills", main_sha(env), None


REFUSALS = pytest.mark.parametrize(
    "setup",
    [
        _setup_default,
        _setup_pattern,
        _setup_github_protected,
        _setup_ruleset,
        _setup_non_fast_forward,
        _path_case(".github/workflows/ci.yml"),
        _path_case(".githooks/pre-commit"),
        _path_case(".pre-commit-config.yaml"),
        _path_case(".claude/settings.json"),
        _path_case(".agents/mcp_config.json"),
        _path_case(".gemini/settings.json"),
        _setup_extra_path,
    ],
    ids=[
        "default",
        "pattern",
        "github",
        "ruleset",
        "rewrite",
        "workflows",
        "githooks",
        "pre-commit",
        "claude",
        "agents",
        "gemini",
        "extra",
    ],
)


@REFUSALS
def test_push_refusals_create_handovers(env, checkout, setup):
    branch, reason, base, lease = setup(env, checkout)
    tip = commit(checkout, "tip.txt")
    before = remote_refs(env)
    with pytest.raises(Refused) as e:
        push(env, checkout, branch)
    msg = str(e.value)
    assert reason in msg
    found = re.findall(r"gitgatepush (\d+)", msg)
    assert len(found) == 1
    h = Handovers(env.state).get(int(found[0]))
    assert (h.repo, h.branch, h.sha, h.base, h.lease) == ("me/app", branch, tip, base, lease)
    assert mirror_ref(env, f"refs/gate/handover/{h.id}") == tip
    assert remote_refs(env) == before
    assert staging_empty(env)
    audit = [json.loads(line) for line in (env.state / "audit.log").read_text().splitlines()]
    assert audit[-1]["outcome"] == "handover"


@REFUSALS
def test_handover_record_matches_the_refusal(env, checkout, setup):
    """What the gate refused for is what the record holds, so the screen shows what was decided."""
    branch, _, _, _ = setup(env, checkout)
    commit(checkout, "tip.txt")
    remote = remote_ref(env, branch) or None
    default_tip = main_sha(env)
    with pytest.raises(Refused) as e:
        push(env, checkout, branch)
    msg = str(e.value)
    h = Handovers(env.state).get(int(re.findall(r"gitgatepush (\d+)", msg)[0]))
    named = re.search(r"under handover paths: (.*?)\.(?= |\n|$)", msg)
    assert h.protected == (tuple(named.group(1).split(", ")) if named else ())
    assert h.patterns == load_rules(env.cfg).repo("me/app").handover_paths
    assert h.exclude == tuple(c for c in (remote, default_tip) if c)


def test_keep_failure_leaves_no_open_record(env, checkout, monkeypatch):
    def boom(*args, **kwargs):
        raise Refused("could not pin")

    monkeypatch.setattr(Mirror, "keep", boom)
    git("switch", "-q", "-c", "ci", cwd=checkout)
    commit(checkout, ".github/workflows/ci.yml", "on: push")
    with pytest.raises(Refused, match="could not pin"):
        push(env, checkout, "ci")
    assert Handovers(env.state).open() == []


def test_handover_base_is_never_another_branch(env, checkout):
    """An agent can push any branch; the display base is the fork with the default branch only."""
    fork = main_sha(env)
    git("switch", "-q", "-c", "aaa", cwd=checkout)
    commit(checkout, "aaa.txt")
    assert "Pushed" in push(env, checkout, "aaa")
    aaa = remote_ref(env, "aaa")
    git("switch", "-q", "-c", "zzz", cwd=checkout)
    commit(checkout, ".github/workflows/ci.yml", "on: push")
    with pytest.raises(Refused) as e:
        push(env, checkout, "zzz")
    h = Handovers(env.state).get(int(re.findall(r"gitgatepush (\d+)", str(e.value))[0]))
    assert h.base == fork != aaa
    assert h.exclude == (fork,)


def test_push_with_a_non_utf8_name_is_handed_over(env, checkout):
    git("switch", "-q", "-c", "raw", cwd=checkout)
    blob = git("hash-object", "-w", "--stdin", cwd=checkout, input="x\n")
    git("update-index", "--add", "--cacheinfo", f"100644,{blob},.githooks/\udcff", cwd=checkout)
    git("commit", "-q", "-m", "raw", cwd=checkout)
    with pytest.raises(Refused, match=r"gitgatepush \d+") as e:
        push(env, checkout, "raw")
    h = Handovers(env.state).get(int(re.findall(r"gitgatepush (\d+)", str(e.value))[0]))
    assert h.protected == (".githooks/\udcff",)
    str(e.value).encode("utf-8")  # the reply goes out as strict UTF-8 JSON
    assert ".githooks/?" in str(e.value)


def test_new_branch_handover_records_fork_point(env, checkout):
    fork = main_sha(env)
    seed = env.tmp / "seed"
    commit(seed, "later.txt")
    git("push", "-q", env.url, "main", cwd=seed)
    git("switch", "-q", "-c", "ci", cwd=checkout)
    tip = commit(checkout, ".github/workflows/ci.yml", "on: push")
    with pytest.raises(Refused, match=r"gitgatepush \d+") as e:
        push(env, checkout, "ci")
    h = Handovers(env.state).get(int(re.findall(r"gitgatepush (\d+)", str(e.value))[0]))
    assert (h.sha, h.base, h.lease) == (tip, fork, None)


def test_private_free_repo_push(env, checkout):
    """Free-plan private repos answer the rules endpoint with 403 "Upgrade to GitHub Pro": no rules."""

    def opener(message: str):
        class Opener:
            def open(self, req, timeout):
                body = io.BytesIO(json.dumps({"message": message}).encode())
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, body)

        return Opener()

    real = GitHub(TOKEN)
    env.api.rule_types = real.rule_types
    real._opener = opener("Upgrade to GitHub Pro or make this repository public to enable this feature.")
    git("switch", "-q", "-c", "feat", cwd=checkout)
    tip = commit(checkout, "a.txt")
    assert "Pushed" in push(env, checkout, "feat")
    assert remote_ref(env, "feat") == tip

    real._opener = opener("Resource not accessible by personal access token")
    commit(checkout, "b.txt")
    with pytest.raises(Refused, match="403"):
        push(env, checkout, "feat")
    assert remote_ref(env, "feat") == tip
    assert Handovers(env.state).open() == []


# --- the bundle path -----------------------------------------------------------------------


def _bundle_in(env, checkout, name="b.bundle"):
    git("switch", "-q", "-c", "feat", cwd=checkout)
    commit(checkout, "a.txt")
    return make_bundle(checkout, env.ws / name, "feat")


@pytest.mark.parametrize("kind", ["fifo", "symlink", "directory", "outside", "too-big", "missing", "relative"])
def test_push_bundle_paths(env, checkout, monkeypatch, kind):
    real = _bundle_in(env, checkout)
    path = env.ws / "agent.bundle"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "symlink":
        path.symlink_to(real)
    elif kind == "directory":
        path.mkdir()
    elif kind == "outside":
        path = env.tmp / "outside.bundle"
        real.rename(path)
    elif kind == "too-big":
        monkeypatch.setattr(gate_module, "MAX_BUNDLE", 10)
        path = real
    elif kind == "relative":
        path = "b.bundle"
    start = time.monotonic()
    with pytest.raises(Refused):
        call(env, "push", repo="me/app", branch="feat", bundle=str(path))
    assert time.monotonic() - start < 2
    assert remote_ref(env, "feat") == ""
    assert staging_empty(env)


@pytest.mark.parametrize("rel", [".git/x.bundle", "x.txt", ".x.bundle", "hard-link"])
def test_push_bundle_must_be_an_exchange_name(env, checkout, rel):
    real = _bundle_in(env, checkout)
    if rel == "hard-link":
        path = env.ws / "linked.bundle"
        os.link(real, path)
    else:
        path = env.ws / rel
        path.parent.mkdir(exist_ok=True)
        real.rename(path)
    with pytest.raises(Refused):
        call(env, "push", repo="me/app", branch="feat", bundle=str(path))
    assert remote_ref(env, "feat") == ""


def test_push_bundle_from_the_scratch_dir(env, checkout):
    real = _bundle_in(env, checkout)
    (checkout / ".tmp").mkdir()
    path = checkout / ".tmp/feat.bundle"
    real.rename(path)
    assert "Pushed" in call(env, "push", repo="me/app", branch="feat", bundle=str(path))


def test_concurrent_pushes(env, checkout):
    """Two conversations push to one repo at once: each in its own process, sharing only the state dir."""
    bundles = {}
    for name in ("a", "b"):
        git("switch", "-q", "-c", name, "main", cwd=checkout)
        commit(checkout, f"{name}.txt")
        bundles[name] = make_bundle(checkout, env.ws / f"{name}.bundle", name)
    results, errors = {}, []

    def run(name):
        gate = Gate(env.cfg, env.state, base_url=f"file://{env.remote}", github=env.api)
        try:
            results[name] = gate.call("push", gate.push, repo="me/app", branch=name, bundle=str(bundles[name]))
        except Exception as e:  # noqa: BLE001 - reported below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert all("Pushed" in r for r in results.values())
    assert remote_ref(env, "a") and remote_ref(env, "b")


def test_api_failure_mid_push(env, checkout):
    git("switch", "-q", "-c", "feat", cwd=checkout)
    commit(checkout, "a.txt")
    before = remote_refs(env)
    env.api.fail_branch = Refused("GitHub GET repos/me/app/branches/feat returned 502.")
    with pytest.raises(Refused, match="502"):
        push(env, checkout, "feat")
    assert Handovers(env.state).open() == []
    assert remote_refs(env) == before
    assert staging_empty(env)


# --- commit style ----------------------------------------------------------------------------

RELEASE_FLOW = """
[commit_styles.release-flow]
commit_types = ["build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test"]
max_length = 72
lowercase = true
refuse_and = true
refuse_words = ["just"]
breaking = "bang"
body = "trailers"
"""
CLAUDE = "Co-Authored-By: Claude <noreply@anthropic.com>"


def styled(env, monkeypatch, *, style: bool = True, attribution: str | None = None) -> None:
    """Rewrite the rules as a v2 file whose one session is the workspace, with me/app on release-flow."""
    head = f'ai_attribution = "{attribution}"\n' if attribution else ""
    body = (RELEASE_FLOW + '[repos."me/app"]\ncommit_style = "release-flow"\n') if style else ""
    (env.cfg / "rules.toml").write_text(
        f'{head}protected_branches = ["main", "release/*"]\n[sessions."{env.ws}"]\nrepo = "me/app"\n{body}'
    )
    monkeypatch.chdir(env.ws)


def test_push_refuses_a_commit_that_breaks_the_style(env, checkout, monkeypatch):
    styled(env, monkeypatch)
    git("switch", "-q", "-c", "feat", cwd=checkout)
    sha = commit(checkout, "a.txt", message="Fixed it.")
    with pytest.raises(Refused) as e:
        push(env, checkout, "feat")
    assert str(e.value) == (
        'Not pushed: 1 commit(s) break me/app\'s commit style "release-flow":\n'
        f'  {sha[:12]} Fixed it.: not the shape "<type>[(scope)][!]: <description>"; ends in a period\n'
        "None of these commits is on GitHub yet: reword them locally and push again."
    )
    assert remote_ref(env, "feat") == ""
    assert Handovers(env.state).open() == []
    assert staging_empty(env)


def test_push_names_every_breaking_commit_and_its_reasons(env, checkout, monkeypatch):
    styled(env, monkeypatch)
    git("switch", "-q", "-c", "feat", cwd=checkout)
    first = commit(checkout, "a.txt", message="feat: add x and y")
    commit(checkout, "b.txt", message="fix: fine")
    third = commit(checkout, "c.txt", message="fix: ok\n\nnarrative line")
    with pytest.raises(Refused) as e:
        push(env, checkout, "feat")
    lines = str(e.value).splitlines()
    assert lines[0] == 'Not pushed: 2 commit(s) break me/app\'s commit style "release-flow":'
    assert lines[1] == f'  {first[:12]} feat: add x and y: joins two changes with "and"; split it'
    assert lines[2].startswith(f"  {third[:12]} fix: ok: narrative body line")


def test_style_refusal_comes_before_a_handover(env, checkout, monkeypatch):
    styled(env, monkeypatch)
    git("switch", "-q", "-c", "feat", cwd=checkout)
    commit(checkout, ".github/workflows/ci.yml", "on: push", message="Fixed it.")
    with pytest.raises(Refused) as e:
        push(env, checkout, "feat")
    assert "commit style" in str(e.value) and "gitgatepush" not in str(e.value)
    assert Handovers(env.state).open() == []
    assert remote_ref(env, "feat") == ""


def test_merge_commits_are_not_checked(env, checkout, monkeypatch):
    styled(env, monkeypatch)
    git("switch", "-q", "-c", "side", cwd=checkout)
    commit(checkout, "s.txt", message="fix: side")
    git("switch", "-q", "-c", "feat", "main", cwd=checkout)
    commit(checkout, "a.txt", message="fix: first")
    git("merge", "-q", "--no-ff", "-m", "Bad Merge.", "side", cwd=checkout)
    assert "Pushed 3 commit(s)" in push(env, checkout, "feat")


def test_a_merge_commit_is_checked_for_attribution_only(env, checkout, monkeypatch):
    git("switch", "-q", "-c", "side", cwd=checkout)
    commit(checkout, "s.txt", message="fix: side")
    git("switch", "-q", "-c", "feat", "main", cwd=checkout)
    commit(checkout, "a.txt", message="fix: first")
    git("merge", "-q", "--no-ff", "-m", f"Bad Merge.\n\n{CLAUDE}", "side", cwd=checkout)
    merge_sha = git("rev-parse", "HEAD", cwd=checkout).strip()
    styled(env, monkeypatch, attribution="refuse")
    with pytest.raises(Refused) as e:
        push(env, checkout, "feat")
    assert str(e.value) == (
        "Not pushed: 1 commit(s) break me/app's ai_attribution rule:\n"
        f'  {merge_sha[:12]} Bad Merge.: credits an AI tool: "{CLAUDE}"\n'
        "None of these commits is on GitHub yet: reword them locally and push again."
    )
    assert remote_ref(env, "feat") == "" and Handovers(env.state).open() == []
    styled(env, monkeypatch)  # attribution allowed: the merge commit passes the style checks it is exempt from
    assert "Pushed 3 commit(s)" in push(env, checkout, "feat")


def test_commits_already_on_the_branch_are_not_checked(env, checkout, monkeypatch):
    git("switch", "-q", "-c", "feat", cwd=checkout)
    commit(checkout, "a.txt", message="Fixed it.")
    assert "Pushed 1 commit(s)" in push(env, checkout, "feat")
    styled(env, monkeypatch)
    commit(checkout, "b.txt", message="fix: good")
    assert "Pushed 1 commit(s)" in push(env, checkout, "feat")
    git("switch", "-q", "-c", "other", "feat", cwd=checkout)
    commit(checkout, "c.txt", message="Fixed again.")
    with pytest.raises(Refused, match=r"Not pushed: 2 commit\(s\) break"):
        push(env, checkout, "other")  # a new branch is compared with the default branch, not with feat


def test_push_warns_but_pushes(env, checkout, monkeypatch):
    styled(env, monkeypatch)
    git("switch", "-q", "-c", "feat", cwd=checkout)
    sha = commit(checkout, "a.txt", message="fix: a, b")
    out = push(env, checkout, "feat").splitlines()
    assert out[0].startswith("Pushed 1 commit(s)")
    assert out[-1] == f"Warning: {sha[:12]} fix: a, b: has a comma: one change per subject?"
    assert remote_ref(env, "feat") == sha


def test_attribution_refused_only_when_switched_on(env, checkout, monkeypatch):
    styled(env, monkeypatch, style=False)
    git("switch", "-q", "-c", "feat", cwd=checkout)
    commit(checkout, "a.txt", message=f"fix: x\n\n{CLAUDE}")
    assert "Pushed 1 commit(s)" in push(env, checkout, "feat")

    styled(env, monkeypatch, style=False, attribution="refuse")
    git("switch", "-q", "-c", "next", "main", cwd=checkout)
    bad = commit(checkout, "b.txt", message=f"fix: y\n\n{CLAUDE}")
    with pytest.raises(Refused) as e:
        push(env, checkout, "next")
    assert str(e.value) == (
        "Not pushed: 1 commit(s) break me/app's ai_attribution rule:\n"
        f'  {bad[:12]} fix: y: credits an AI tool: "{CLAUDE}"\n'
        "None of these commits is on GitHub yet: reword them locally and push again."
    )
    git("switch", "-q", "-c", "squashed", "main", cwd=checkout)
    commit(checkout, "c.txt", message=f"fixup! fix: y\n\n{CLAUDE}")
    with pytest.raises(Refused, match="credits an AI tool"):
        push(env, checkout, "squashed")
    assert remote_ref(env, "next") == "" and Handovers(env.state).open() == []


def test_attribution_and_style_problems_share_a_line(env, checkout, monkeypatch):
    styled(env, monkeypatch, attribution="refuse")
    git("switch", "-q", "-c", "feat", cwd=checkout)
    sha = commit(checkout, "a.txt", message=f"Fixed it\n\n{CLAUDE}")
    with pytest.raises(Refused) as e:
        push(env, checkout, "feat")
    shape = 'not the shape "<type>[(scope)][!]: <description>"'
    assert f"  {sha[:12]} Fixed it: {shape}; credits an AI tool" in str(e.value)


def test_a_message_that_is_not_utf8_is_refused_not_decoded(env, checkout, monkeypatch):
    styled(env, monkeypatch)
    git("switch", "-q", "-c", "feat", cwd=checkout)
    (checkout / "a.txt").write_text("x")
    git("add", "a.txt", cwd=checkout)
    git("-c", "i18n.commitEncoding=latin1", "commit", "-q", "-m", "fix: plain ascii", cwd=checkout)
    with pytest.raises(Refused, match="encoding header names another encoding"):
        push(env, checkout, "feat")
    assert remote_ref(env, "feat") == "" and Handovers(env.state).open() == []


def test_the_refusal_names_the_rule_that_was_broken(env, checkout, monkeypatch):
    styled(env, monkeypatch, attribution="refuse")
    git("switch", "-q", "-c", "feat", cwd=checkout)
    commit(checkout, "a.txt", message=f"fix: ok\n\n{CLAUDE}")
    with pytest.raises(Refused, match=r"break me/app's ai_attribution rule:\n"):
        push(env, checkout, "feat")
    git("switch", "-q", "-c", "next", "main", cwd=checkout)
    commit(checkout, "b.txt", message="Fixed it.")
    with pytest.raises(Refused, match=r"break me/app's commit style \"release-flow\":\n"):
        push(env, checkout, "next")
    git("switch", "-q", "-c", "both", "main", cwd=checkout)
    commit(checkout, "c.txt", message=f"Fixed it.\n\n{CLAUDE}")
    commit(checkout, "d.txt", message=f"fix: ok\n\n{CLAUDE}")
    with pytest.raises(Refused, match=r"break me/app's commit style \"release-flow\" and ai_attribution rule:\n"):
        push(env, checkout, "both")


def test_warnings_reach_a_handover(env, checkout, monkeypatch):
    styled(env, monkeypatch)
    git("switch", "-q", "-c", "feat", cwd=checkout)
    sha = commit(checkout, ".github/workflows/ci.yml", "on: push", message="fix: a, b")
    with pytest.raises(Refused) as e:
        push(env, checkout, "feat")
    msg = str(e.value)
    assert "gitgatepush" in msg
    assert msg.endswith(f"\nWarning: {sha[:12]} fix: a, b: has a comma: one change per subject?")


def test_v2_rules_without_a_style_or_attribution_change_nothing(env, checkout, monkeypatch):
    styled(env, monkeypatch, style=False)

    def unexpected(*args, **kwargs):
        raise AssertionError("commit_messages must not be called")

    monkeypatch.setattr(Mirror, "commit_messages", unexpected)
    git("switch", "-q", "-c", "feat", cwd=checkout)
    tip = commit(checkout, "a.txt", message=f"Fixed it.\n\n{CLAUDE}")
    assert push(env, checkout, "feat") == (
        f"Pushed 1 commit(s) to me/app feat (new -> {tip[:12]}).\n"
        "Open a pull request: https://github.com/me/app/compare/main...feat"
    )


def test_no_style_no_change(env, checkout, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("commit_messages must not be called")

    monkeypatch.setattr(Mirror, "commit_messages", unexpected)
    git("switch", "-q", "-c", "feat", cwd=checkout)
    tip = commit(checkout, "a.txt", message=f"Fixed it.\n\n{CLAUDE}")
    main = main_sha(env)
    assert push(env, checkout, "feat") == (
        f"Pushed 1 commit(s) to me/app feat (new -> {tip[:12]}).\n"
        "Open a pull request: https://github.com/me/app/compare/main...feat"
    )
    assert main == main_sha(env)
