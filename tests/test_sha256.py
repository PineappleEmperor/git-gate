"""SHA-256 repositories: the gate's clone, mirror, push and fetch follow the repository's hash algorithm."""

import io
import shutil

import pytest

from conftest import CLAUDE, TOKEN, call, commit, git, push
from git_gate import Refused, handover
from git_gate.ci import when
from git_gate.config import load_rules
from git_gate.handover import Handovers
from git_gate.mirror import Mirror
from test_ci import FakeTime
from test_merge import MergeApi, answer, merge

NEW = "me/new"
SHAPE = 'not the shape "<type>[(scope)][!]: <description>"'


@pytest.fixture
def sha256(env):
    """env, plus me/new on the remote: a SHA-256 repository with one commit on main, writable."""
    seed = env.tmp / "seed256"
    seed.mkdir()
    git("init", "-q", "--object-format=sha256", cwd=seed)
    env.main256 = commit(seed, "README.md", "hello")
    git("clone", "-q", "--bare", str(seed), str(env.remote / f"{NEW}.git"), cwd=env.tmp)
    rules = env.cfg / "rules.toml"
    rules.write_text(rules.read_text() + f'"{NEW}" = "write"\n')
    env.seed256 = seed
    return env


@pytest.fixture
def app256(env):
    """env with me/app made again as a SHA-256 repository, one commit on main; returns an agent's clone of it."""
    shutil.rmtree(env.bare)
    seed = env.tmp / "seed-app256"
    seed.mkdir()
    git("init", "-q", "--object-format=sha256", cwd=seed)
    commit(seed, "README.md", "hello")
    git("clone", "-q", "--bare", str(seed), str(env.bare), cwd=env.tmp)
    path = env.ws / "app256"
    git("clone", "-q", env.url, str(path), cwd=env.tmp)
    assert algorithm(path) == "sha256"
    return path


@pytest.fixture
def m(env):
    return Mirror(env.gate.git, env.state)


def algorithm(path) -> str:
    return git("rev-parse", "--show-object-format", cwd=path)


def test_clone_push_and_fetch_a_sha256_repository(sha256, m):
    env = sha256
    path = env.ws / "new"
    out = call(env, "clone", repo=NEW, path=str(path))
    assert "default main" in out
    git("reset", "-q", "--hard", cwd=path)
    assert algorithm(path) == "sha256"
    assert git("rev-parse", "HEAD", cwd=path) == env.main256

    git("switch", "-q", "-c", "feat", cwd=path)
    tip = commit(path, "a.txt")
    assert len(tip) == 64
    out = push(env, path, "feat", repo=NEW)
    assert f"-> {tip[:12]}" in out
    assert git("rev-parse", "refs/heads/feat", cwd=env.remote / f"{NEW}.git") == tip
    assert m.algorithm(NEW, load_rules(env.cfg)) == "sha256"

    bundle = env.ws / "fetch.bundle"
    out = call(env, "fetch", repo=NEW, bundle=str(bundle), have=[env.main256])
    assert f"feat {tip}" in out
    git("fetch", "-q", "--prune", str(bundle), "+refs/heads/*:refs/remotes/origin/*", cwd=path)
    assert git("rev-parse", "origin/feat", cwd=path) == tip


def test_clone_of_an_empty_sha256_repository_is_sha256(sha256):
    env = sha256
    git("update-ref", "-d", "refs/heads/main", cwd=env.remote / f"{NEW}.git")  # no branches left
    path = env.ws / "empty"
    assert "empty repository" in call(env, "clone", repo=NEW, path=str(path))
    assert algorithm(path) == "sha256"


def test_a_sha1_mirror_of_a_sha256_repository_is_made_again(sha256, m):
    env, rules = sha256, load_rules(sha256.cfg)
    m.path(NEW)  # made before the gate knew: SHA-1, the default
    assert m.algorithm(NEW, rules) == "sha1"
    with m.lock(NEW):
        assert m.sync(NEW, TOKEN, rules, "sha256") == {"main": env.main256}
    assert m.algorithm(NEW, rules) == "sha256"


def test_a_mirror_that_keeps_a_handover_is_not_made_again(env, m):
    rules = load_rules(env.cfg)
    heads = m.sync("me/app", TOKEN, rules, "sha1")
    m.keep("me/app", "refs/gate/handover/5", heads["main"], rules)
    with pytest.raises(Refused, match="uses sha1 and still keeps handover 5"):
        m.use_algorithm("me/app", "sha256", rules)
    assert m.algorithm("me/app", rules) == "sha1"
    assert git(f"--git-dir={m.path('me/app')}", "rev-parse", "refs/gate/handover/5") == heads["main"]


def test_use_algorithm_refuses_an_unknown_one(env, m):
    with pytest.raises(Refused, match="not a hash algorithm GitHub uses"):
        m.use_algorithm("me/app", "md5", load_rules(env.cfg))


def test_a_sha256_bundle_for_a_sha1_repository_is_refused(sha256):
    env = sha256
    git("switch", "-q", "-c", "feat", cwd=env.seed256)
    commit(env.seed256, "b.txt")
    bundle = env.ws / "feat.bundle"
    git("bundle", "create", "-q", str(bundle), "feat", cwd=env.seed256)
    with pytest.raises(Refused, match="The bundle holds sha256 commits, but me/app uses sha1 object IDs"):
        call(env, "push", repo="me/app", branch="feat", bundle=str(bundle))


def test_bundle_algorithm_reads_the_commit_ids(sha256, checkout, m):
    env, rules = sha256, load_rules(sha256.cfg)
    for repo, name, want in ((env.seed256, "a.bundle", "sha256"), (checkout, "b.bundle", "sha1")):
        out = env.state / "tmp" / name
        git("bundle", "create", "-q", str(out), "main", cwd=repo)
        assert m.bundle_algorithm(out, rules) == want


def test_bundle_algorithm_refuses_what_is_not_a_bundle(env, m):
    junk = env.state / "tmp" / "junk.bundle"
    junk.write_text("not a bundle\n")
    with pytest.raises(Refused, match="junk.bundle is not a git bundle"):
        m.bundle_algorithm(junk, load_rules(env.cfg))


# --- commit style and attribution ------------------------------------------------------------


def test_commit_messages_reads_sha256_commits(env, app256, m):
    rules = load_rules(env.cfg)
    git("switch", "-q", "-c", "side", cwd=app256)
    side = commit(app256, "s.txt", message="feat: side\n\nRefs #1")
    git("switch", "-q", "-c", "topic", "main", cwd=app256)
    first = commit(app256, "a.txt", message="fix: first")
    git("merge", "-q", "--no-ff", "-m", "Merge side", "side", cwd=app256)
    tip = git("rev-parse", "HEAD", cwd=app256)
    out = env.state / "tmp" / "topic.bundle"
    out.parent.mkdir(parents=True, exist_ok=True)
    git("bundle", "create", "-q", str(out), "topic", "--not", "--remotes=origin", cwd=app256)
    with m.lock("me/app"):
        m.sync("me/app", TOKEN, rules, "sha256")
        sha = m.import_bundle("me/app", out, "topic", rules)
    assert sha == tip and len(tip) == 64
    found = m.commit_messages("me/app", sha, rules)
    assert sorted(found) == sorted([(side, 1, "feat: side\n\nRefs #1\n"), (first, 1, "fix: first\n")]
                                   + [(tip, 2, "Merge side\n")])  # fmt: skip
    assert found[-1] == (tip, 2, "Merge side\n")


def test_a_push_to_a_sha256_repository_follows_the_commit_style(env, app256, styled):
    styled()
    git("switch", "-q", "-c", "feat", cwd=app256)
    bad = commit(app256, "a.txt", message="Fixed it.")
    assert len(bad) == 64
    with pytest.raises(Refused) as e:
        push(env, app256, "feat")
    assert str(e.value) == (
        'Not pushed: 1 commit(s) break me/app\'s commit style "release-flow":\n'
        f"  {bad[:12]} Fixed it.: {SHAPE}; ends in a period\n"
        "None of these commits is on GitHub yet: reword them locally and push again."
    )
    assert env.api.branch("me/app", "feat") is None and Handovers(env.state).open() == []

    git("commit", "-q", "--amend", "-m", "fix: say it plainly", cwd=app256)
    good = git("rev-parse", "HEAD", cwd=app256)
    assert f"(new -> {good[:12]})" in push(env, app256, "feat")
    assert env.api.branch("me/app", "feat")["sha"] == good

    git("switch", "-q", "-c", "side", "main", cwd=app256)
    commit(app256, "s.txt", message="fix: side")
    git("switch", "-q", "feat", cwd=app256)
    git("merge", "-q", "--no-ff", "-m", "Bad Merge.", "side", cwd=app256)
    git("fetch", "-q", "origin", cwd=app256)
    assert "Pushed 2 commit(s)" in push(env, app256, "feat")  # two parent lines read: the merge skips the style


def test_a_push_to_a_sha256_repository_refuses_ai_attribution(env, app256, styled):
    styled(style=None, attribution="refuse")
    git("switch", "-q", "-c", "feat", cwd=app256)
    bad = commit(app256, "a.txt", message=f"fix: x\n\n{CLAUDE}")
    with pytest.raises(Refused) as e:
        push(env, app256, "feat")
    assert str(e.value) == (
        "Not pushed: 1 commit(s) break me/app's ai_attribution rule:\n"
        f'  {bad[:12]} fix: x: credits an AI tool: "{CLAUDE}"\n'
        "None of these commits is on GitHub yet: reword them locally and push again."
    )
    assert env.api.branch("me/app", "feat") is None
    git("commit", "-q", "--amend", "-m", "fix: x", cwd=app256)
    good = git("rev-parse", "HEAD", cwd=app256)
    assert "Pushed 1 commit(s)" in push(env, app256, "feat")
    assert env.api.branch("me/app", "feat")["sha"] == good


def test_a_sha256_handover_goes_out_with_gitgatepush(env, app256, styled, monkeypatch):
    styled()
    monkeypatch.setenv("GIT_GATE_CONFIG_DIR", str(env.cfg))
    tip = commit(app256, "a.txt", message="fix: straight onto main")
    with pytest.raises(Refused, match="gitgatepush 1"):
        push(env, app256, "main")
    assert Handovers(env.state).get(1).sha == tip
    out = io.StringIO()
    code = handover.main(["1"], stdin=io.StringIO("y\n"), stdout=out, base_url=env.gate.git.base_url)
    assert code == 0, out.getvalue()
    assert env.api.branch("me/app", "main")["sha"] == tip
    assert Handovers(env.state).open() == []


def test_pr_merge_in_a_sha256_repository(env, app256, styled):
    git("switch", "-q", "-c", "topic", cwd=app256)
    env.sha = commit(app256, "ok.txt", message="fix: ok")
    git("push", "-q", "origin", "topic", cwd=app256)
    env.api = env.gate.github = MergeApi(env, env.sha)
    env.api.polls = [answer(200, "merged", sha="c" * 64)]
    env.time = FakeTime()
    env.time.now = when("2026-12-02T12:00:00Z")
    env.gate.sleep, env.gate.monotonic, env.gate.clock = env.time.sleep, env.time.clock, env.time.clock
    styled(merge=True)
    with pytest.raises(Refused, match='breaks me/app\'s commit style "release-flow"'):
        merge(env, title="Fix it")
    assert env.api.sent == []
    out = merge(env, title="fix: ok")
    assert [s[2:4] for s in env.api.sent] == [(env.sha, "fix: ok")]
    assert "Merged pull request #7 of me/app into main" in out
