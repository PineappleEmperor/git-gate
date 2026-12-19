"""SHA-256 repositories: the gate's clone, mirror, push and fetch follow the repository's hash algorithm."""

import pytest

from conftest import TOKEN, call, commit, git, push
from git_gate import Refused
from git_gate.config import load_rules
from git_gate.mirror import Mirror

NEW = "me/new"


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
