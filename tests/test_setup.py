import copy
import json
import stat

import pytest

from conftest import TOKEN, call, commit, git, make_bundle
from git_gate import Refused
from git_gate.config import load_rules
from git_gate.gate import InternalError
from git_gate.handover import EXPIRES, Handovers
from git_gate.setup import Setups, check_description, check_policy, check_ruleset, check_secrets, check_topics

TEMPLATE = json.loads("""
{
  "name": "Protect main",
  "target": "branch",
  "enforcement": "active",
  "conditions": {
    "ref_name": {
      "include": [
        "~DEFAULT_BRANCH"
      ],
      "exclude": []
    }
  },
  "rules": [
    {
      "type": "deletion"
    },
    {
      "type": "non_fast_forward"
    },
    {
      "type": "required_status_checks",
      "parameters": {
        "strict_required_status_checks_policy": true,
        "do_not_enforce_on_create": false,
        "required_status_checks": [
          {
            "context": "pr / CC labelling"
          },
          {
            "context": "pr / CC label validation"
          },
          {
            "context": "lint / CC title validation"
          },
          {
            "context": "Hassfest manifest validation"
          },
          {
            "context": "HACS validation"
          },
          {
            "context": "validate / Python validation"
          },
          {
            "context": "audit / ha-integration conformance check"
          },
          {
            "context": "Dependency review"
          }
        ]
      }
    }
  ],
  "bypass_actors": []
}
""")


def mutated(change) -> bytes:
    data = copy.deepcopy(TEMPLATE)
    change(data)
    return json.dumps(data).encode()


def drop_checks(d):
    d["rules"] = [r for r in d["rules"] if r["type"] != "required_status_checks"]


def empty_checks(d):
    d["rules"][2]["parameters"]["required_status_checks"] = []


def drop_type(kind):
    def change(d):
        d["rules"] = [r for r in d["rules"] if r["type"] != kind]

    return change


REFUSALS = [
    (lambda d: d.update(bypass_actors=[{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}]),
     "bypass_actors"),
    (lambda d: d.update(enforcement="evaluate"), "enforcement"),
    (lambda d: d.update(target="tag"), "target"),
    (lambda d: d["conditions"]["ref_name"].update(include=["refs/heads/dev"]), "~DEFAULT_BRANCH"),
    (drop_checks, "required status check"),
    (empty_checks, "required status check"),
    (drop_type("deletion"), "deletion"),
    (drop_type("non_fast_forward"), "non_fast_forward"),
    (lambda d: d.update(source="x"), "source"),
    (lambda d: d.update(name=""), "name"),
    (lambda d: d.update(name="x" * 101), "name"),
]  # fmt: skip


@pytest.mark.parametrize(("change", "fragment"), REFUSALS)
def test_ruleset_refusals(change, fragment):
    with pytest.raises(Refused, match=fragment):
        check_ruleset(mutated(change), "/w/r.json")


@pytest.mark.parametrize("data", [b"not json", b"[]", b"\xff", b"[" * 60000])
def test_ruleset_not_an_object(data):
    with pytest.raises(Refused, match="JSON object"):
        check_ruleset(data, "/w/r.json")


def test_ruleset_size():
    pad = b" " * (65_536 - len(json.dumps(TEMPLATE)))
    assert check_ruleset(json.dumps(TEMPLATE).encode() + pad, "/w/r.json") == TEMPLATE
    with pytest.raises(Refused, match="64 KiB"):
        check_ruleset(json.dumps(TEMPLATE).encode() + pad + b" ", "/w/r.json")


def test_ruleset_accepts_template():
    assert check_ruleset(json.dumps(TEMPLATE).encode(), "/w/r.json") == TEMPLATE


POLICY = {
    "name": "Allow pull_request_target for PR checks",
    "enforcement": "active",
    "conditions": {
        "workflow_path": {
            "include": [".github/workflows/pr-checks.yml", ".github/workflows/lint-pr.yml"],
            "exclude": [],
        }
    },
    "rules": [{"type": "restrict_action_events", "parameters": {"allowed_events": ["pull_request_target"]}}],
}


def policy_with(change) -> bytes:
    data = copy.deepcopy(POLICY)
    change(data)
    return json.dumps(data).encode()


def _paths(*paths):
    return lambda d: d["conditions"]["workflow_path"].update(include=list(paths))


def _events(*events):
    return lambda d: d["rules"][0]["parameters"].update(allowed_events=list(events))


POLICY_REFUSALS = [
    (lambda d: d.update(target="actions"), "keys the gate does not set"),
    (lambda d: d.update(enforcement="evaluate"), "'active'"),
    (lambda d: d.update(name="two\nlines"), "name"),
    (lambda d: d.update(name="x" * 101), "name"),
    (lambda d: d.update(name=" padded "), "spaces"),
    (lambda d: d["conditions"].update(repository_name={"include": ["x"]}), "workflow_path"),
    (lambda d: d.update(conditions={}), "workflow_path"),
    (lambda d: d.update(conditions=5), "workflow_path"),
    (lambda d: d.update(conditions=["workflow_path"]), "workflow_path"),
    (lambda d: d.update(rules=5), "one restrict_action_events rule"),
    (lambda d: d["rules"][0]["parameters"].update(other=1), "allowed_events"),
    (_paths(), "workflow files"),
    (_paths(*[f".github/workflows/w{i}.yml" for i in range(21)]), "workflow files"),
    (_paths(".github/workflows/a.yml", ".github/workflows/a.yml"), "workflow files"),
    (_paths("*.yml"), "workflow files"),
    (_paths(".github/workflows/*.yml"), "workflow files"),
    (_paths("~ALL"), "workflow files"),
    (_paths(".github/workflows/../x.yml"), "workflow files"),
    (_paths(".github/workflows/...yml"), "workflow files"),
    (_paths("ci.yml"), "workflow files"),
    (_paths(".github/workflows/sub/x.yml"), "workflow files"),
    (_paths(".github/workflows/x.json"), "workflow files"),
    (_paths(5), "workflow files"),
    (lambda d: d["conditions"]["workflow_path"].update(exclude=[".github/workflows/a.yml"]), "exclude"),
    (lambda d: d["conditions"]["workflow_path"].pop("exclude"), "exclude"),
    (lambda d: d["rules"].append(copy.deepcopy(d["rules"][0])), "one restrict_action_events rule"),
    (lambda d: d.update(rules=[{"type": "restrict_actions_actors", "parameters": {"allowed_actors": []}}]),
     "one restrict_action_events rule"),
    (lambda d: d.update(rules=[]), "one restrict_action_events rule"),
    (lambda d: d["rules"][0].pop("parameters"), "allowed_events"),
    (_events(), "allowed_events"),
    (_events("Pull_Request"), "allowed_events"),
    (_events("push", "push"), "allowed_events"),
    (_events(*[f"e_{chr(97 + i)}" for i in range(21)]), "allowed_events"),
]  # fmt: skip


@pytest.mark.parametrize(("change", "fragment"), POLICY_REFUSALS)
def test_policy_refusals(change, fragment):
    with pytest.raises(Refused, match=fragment):
        check_policy(policy_with(change), "/w/p.json")


@pytest.mark.parametrize("data", [b"not json", b"[]", b"\xff"])
def test_policy_not_an_object(data):
    with pytest.raises(Refused, match="JSON object"):
        check_policy(data, "/w/p.json")


def test_policy_size():
    pad = b" " * (65_536 - len(json.dumps(POLICY)))
    assert check_policy(json.dumps(POLICY).encode() + pad, "/w/p.json") == POLICY
    with pytest.raises(Refused, match="64 KiB"):
        check_policy(json.dumps(POLICY).encode() + pad + b" ", "/w/p.json")


def test_check_policy_accepts_the_ha_skills_policy():
    assert check_policy(json.dumps(POLICY).encode(), "/w/p.json") == POLICY
    yaml = policy_with(_paths(".github/workflows/pr-checks.yaml", ".github/workflows/my_lint.v2.yaml"))
    assert check_policy(yaml, "/w/p.json")["conditions"]["workflow_path"]["include"][1].endswith(".v2.yaml")


def test_policy_only_record_round_trips(tmp_path):
    setups = Setups(tmp_path)
    s = setups.create("me/app", None, (), None, policy=POLICY)
    got = setups.get(s.id)
    assert got == s
    assert got.policy_only
    assert got.policy == POLICY


def test_full_record_keeps_its_policy(tmp_path):
    setups = Setups(tmp_path)
    s = setups.create("me/app", "A thing", ("a",), TEMPLATE, policy=POLICY)
    got = setups.get(s.id)
    assert got.policy == POLICY
    assert not got.policy_only


def test_a_record_without_a_policy_key_reads_as_full(tmp_path):
    setups = Setups(tmp_path)
    s = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    _tamper(setups, s.id, lambda d: d.pop("policy"))
    got = setups.get(s.id)
    assert got.policy is None
    assert not got.policy_only


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda d: d.update(handover=3), "policy-only"),
        (lambda d: d.update(secrets=["X"]), "policy-only"),
        (lambda d: d.update(topics=["a"]), "policy-only"),
        (lambda d: d.update(description="d"), "policy-only"),
        (lambda d: d.update(policy=None), "policy-only"),
        (lambda d: d["policy"].update(enforcement="evaluate"), "Policy enforcement must be 'active'"),
        (lambda d: d.update(hash_algorithm="sha256"), "policy-only"),
    ],
    ids=["handover", "secrets", "topics", "description", "no policy", "policy enforcement", "hash algorithm"],
)
def test_a_tampered_policy_only_record_is_refused_on_load(tmp_path, change, reason):
    setups = Setups(tmp_path)
    s = setups.create("me/app", None, (), None, policy=POLICY)
    _tamper(setups, s.id, change)
    with pytest.raises(Refused) as e:
        setups.get(s.id)
    assert str(e.value).startswith(f"Setup {s.id} is unreadable: ")
    assert reason in str(e.value)


def test_topics():
    assert check_topics(["home-assistant", "hacs"]) == ("home-assistant", "hacs")
    for bad in ([], [f"t{i}" for i in range(21)], ["Has-Upper"], ["-lead"], ["a" * 51], ["a", "a"], "abc", [1]):
        with pytest.raises(Refused):
            check_topics(bad)


def test_description():
    assert check_description("x" * 350) == "x" * 350
    assert check_description("  A thing  ") == "A thing"
    for bad in ("x" * 351, "a\nb", "", "   ", 5):
        with pytest.raises(Refused):
            check_description(bad)


def test_store_roundtrip_and_expiry(tmp_path):
    now = [1_000_000.0]
    setups = Setups(tmp_path, clock=lambda: now[0])
    first = setups.create("me/app", "A thing", ("a", "b"), TEMPLATE)
    assert setups.get(first.id) == first
    assert first.topics == ("a", "b")
    assert setups.open() == [first]
    assert stat.S_IMODE((tmp_path / "setups").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "setups" / f"{first.id}.json").stat().st_mode) == 0o600
    setups.close(first.id)
    with pytest.raises(Refused, match=f"No open setup {first.id}."):
        setups.get(first.id)
    second = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    assert second.id > first.id
    now[0] += EXPIRES + 1
    with pytest.raises(Refused, match=f"No open setup {second.id}."):
        setups.get(second.id)
    assert setups.open() == []


def test_ids_stay_distinct_without_the_counter(tmp_path):
    setups = Setups(tmp_path)
    first = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    (tmp_path / "setups" / "next").unlink()
    second = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    assert second.id != first.id


# --- the repo_setup tool -----------------------------------------------------------------------


def _request(env, **over):
    ruleset = env.ws / "ruleset.json"
    ruleset.write_text(json.dumps(TEMPLATE))
    args = dict(repo="me/app", description="A thing", topics=["home-assistant", "hacs"], ruleset_file=str(ruleset))
    return args | over


def test_repo_setup_records_and_answers(env):
    def no_github(token):
        raise AssertionError("repo_setup must not call GitHub")

    env.gate.github = no_github
    out = env.gate.dispatch("repo_setup", _request(env))
    assert out == (
        "Setup 1 recorded for me/app. Ask the user to run, in their own terminal:\n\ngitgatesetup 1\n\n"
        "It signs them in to GitHub in the browser, shows what will change, and applies it. Do not retry."
    )
    s = Setups(env.gate.state).get(1)
    assert s.topics == ("home-assistant", "hacs")
    assert s.repo == "me/app"
    assert s.ruleset == TEMPLATE


def test_repo_setup_needs_write(env):
    with pytest.raises(Refused, match="read-only"):
        call(env, "repo_setup", **_request(env, repo="other/lib"))
    with pytest.raises(Refused, match="allowlist"):
        call(env, "repo_setup", **_request(env, repo="nobody/x"))
    with pytest.raises(Refused, match="owner/name"):
        call(env, "repo_setup", **_request(env, repo="nope"))


def test_repo_setup_ruleset_outside_workspace(env):
    with pytest.raises(Refused):
        call(env, "repo_setup", **_request(env, ruleset_file="/etc/passwd.json"))
    assert not (env.gate.state / "setups").exists() or not list((env.gate.state / "setups").glob("*.json"))


def test_repo_setup_checks_arguments(env):
    with pytest.raises(Refused):
        call(env, "repo_setup", **_request(env, topics=["Bad Topic"]))
    with pytest.raises(Refused):
        call(env, "repo_setup", **_request(env, description="two\nlines"))


def _policy_file(env, policy=None):
    path = env.ws / "policy.json"
    path.write_text(json.dumps(POLICY if policy is None else policy))
    return str(path)


def test_repo_setup_records_a_policy(env):
    env.gate.dispatch("repo_setup", _request(env, policy_file=_policy_file(env)))
    s = Setups(env.gate.state).get(1)
    assert s.policy == POLICY
    assert not s.policy_only


def test_actions_policy_records_and_answers(env):
    def no_github(token):
        raise AssertionError("actions_policy must not call GitHub")

    env.gate.github = no_github
    out = env.gate.dispatch("actions_policy", {"repo": "me/app", "policy_file": _policy_file(env)})
    assert out == (
        "Setup 1 recorded for me/app. Ask the user to run, in their own terminal:\n\ngitgatesetup 1\n\n"
        "It signs them in to GitHub in the browser, shows what will change, and applies it. Do not retry."
    )
    s = Setups(env.gate.state).get(1)
    assert s.policy_only
    assert s.policy == POLICY


def test_actions_policy_needs_write(env):
    with pytest.raises(Refused, match="read-only"):
        call(env, "actions_policy", repo="other/lib", policy_file=_policy_file(env))
    with pytest.raises(Refused, match="allowlist"):
        call(env, "actions_policy", repo="nobody/x", policy_file=_policy_file(env))
    with pytest.raises(Refused, match="owner/name"):
        call(env, "actions_policy", repo="nope", policy_file=_policy_file(env))


def test_actions_policy_file_outside_workspace(env):
    with pytest.raises(Refused):
        call(env, "actions_policy", repo="me/app", policy_file="/etc/passwd.json")
    assert not (env.gate.state / "setups").exists() or not list((env.gate.state / "setups").glob("*.json"))


def test_actions_policy_file_must_be_json(env):
    path = env.ws / "policy.txt"
    path.write_text(json.dumps(POLICY))
    with pytest.raises(Refused, match="Policy file"):
        call(env, "actions_policy", repo="me/app", policy_file=str(path))


def test_actions_policy_checks_the_file(env):
    with pytest.raises(Refused, match="'active'"):
        call(env, "actions_policy", repo="me/app", policy_file=_policy_file(env, POLICY | {"enforcement": "disabled"}))


def test_repo_setup_checks_its_policy_file(env):
    bad = _policy_file(env, POLICY | {"enforcement": "disabled"})
    with pytest.raises(Refused, match="'active'"):
        call(env, "repo_setup", **_request(env, policy_file=bad))


def test_check_secrets():
    assert check_secrets(None) == ()
    assert check_secrets(["release_token"]) == ("RELEASE_TOKEN",)
    for bad, fragment in [
        ([], "1 to 10"),
        ([f"S{i}" for i in range(11)], "1 to 10"),
        (["GITHUB_X"], "GITHUB_"),
        (["github_x"], "GITHUB_"),
        (["9X"], "letters, digits and underscores"),
        (["A", "a"], "repeat"),
    ]:
        with pytest.raises(Refused, match=fragment):
            check_secrets(bad)


def test_old_records_still_parse(tmp_path):
    setups = Setups(tmp_path)
    s = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    path = setups.dir / f"{s.id}.json"
    data = json.loads(path.read_text())
    del data["handover"], data["secrets"], data["hash_algorithm"]
    path.write_text(json.dumps(data))
    old = setups.get(s.id)
    assert old.handover is None
    assert old.secrets == ()
    assert old.hash_algorithm is None


@pytest.mark.parametrize(("value", "reason"), [("md5", "hash_algorithm must be"), (1, "not a setup record")])
def test_a_tampered_hash_algorithm_is_refused_on_load(tmp_path, value, reason):
    setups = Setups(tmp_path)
    s = setups.create("me/app", "A thing", ("a",), TEMPLATE, hash_algorithm="sha256")
    assert setups.get(s.id).hash_algorithm == "sha256"
    _tamper(setups, s.id, lambda d: d.update(hash_algorithm=value))
    with pytest.raises(Refused, match=reason):
        setups.get(s.id)


# --- the first push --------------------------------------------------------------------------


def _first_push(env, *exclude, branch="main", algorithm="sha1"):
    """A fresh repo in the workspace whose branch is bundled; returns the bundle path and the commits."""
    src = env.ws / "fresh"
    src.mkdir(exist_ok=True)
    git("init", "-q", f"--object-format={algorithm}", cwd=src)
    if branch != "main":
        git("switch", "-q", "-c", branch, cwd=src)
    first = commit(src, "README.md", "hello")
    second = commit(src, ".github/workflows/ci.yml", "on: push")
    out = env.ws / "first.bundle"
    make_bundle(src, out, branch, *[{"first": first}.get(x, x) for x in exclude])
    return out, first, second


def _no_github(env):
    def no_github(token):
        raise AssertionError("repo_setup must not call GitHub")

    env.gate.github = no_github


def test_repo_setup_keeps_the_first_push(env):
    _no_github(env)
    bundle, _, tip = _first_push(env)
    out = env.gate.dispatch("repo_setup", _request(env, bundle=str(bundle)))
    assert "It includes the first push of main (handover 1)." in out
    assert Setups(env.gate.state).get(1).handover == 1
    h = Handovers(env.gate.state).get(1)
    assert (h.branch, h.base, h.sha) == ("main", None, tip)
    assert h.protected == (".github/workflows/ci.yml",)
    ref = git("--git-dir", str(env.gate.mirror.path("me/app")), "rev-parse", "refs/gate/handover/1", cwd=env.tmp)
    assert ref == tip


def test_repo_setup_takes_the_hash_algorithm_from_the_bundle(env):
    _no_github(env)
    bundle, _, tip = _first_push(env, algorithm="sha256")
    env.gate.dispatch("repo_setup", _request(env, bundle=str(bundle)))
    assert Setups(env.gate.state).get(1).hash_algorithm == "sha256"
    assert Handovers(env.gate.state).get(1).sha == tip
    assert len(tip) == 64
    assert env.gate.mirror.algorithm("me/app", load_rules(env.cfg)) == "sha256"


def test_repo_setup_records_sha1_for_a_sha1_bundle(env):
    bundle, _, _ = _first_push(env)
    env.gate.dispatch("repo_setup", _request(env, bundle=str(bundle), hash_algorithm="sha1"))
    assert Setups(env.gate.state).get(1).hash_algorithm == "sha1"


def test_repo_setup_refuses_a_hash_algorithm_the_bundle_does_not_have(env):
    bundle, _, _ = _first_push(env, algorithm="sha256")
    with pytest.raises(Refused, match="hash_algorithm is sha1, but the bundle holds sha256 commits"):
        call(env, "repo_setup", **_request(env, bundle=str(bundle), hash_algorithm="sha1"))
    assert not list((env.gate.state / "setups").glob("*.json"))
    assert Handovers(env.gate.state).open() == []


def test_repo_setup_hash_algorithm_without_a_bundle(env):
    _no_github(env)
    env.gate.dispatch("repo_setup", _request(env, hash_algorithm="sha256"))
    assert Setups(env.gate.state).get(1).hash_algorithm == "sha256"
    env.gate.dispatch("repo_setup", _request(env))
    assert Setups(env.gate.state).get(2).hash_algorithm is None


@pytest.mark.parametrize("bad", ["SHA256", "md5", "", 256])
def test_repo_setup_refuses_an_unknown_hash_algorithm(env, bad):
    with pytest.raises(Refused, match="hash_algorithm must be sha1 or sha256"):
        call(env, "repo_setup", **_request(env, hash_algorithm=bad))


def test_a_sha256_first_push_replaces_an_empty_sha1_mirror(env):
    rules = load_rules(env.cfg)
    env.gate.mirror.sync("me/app", TOKEN, rules, "sha1")  # the mirror holds GitHub's sha1 branches, no handover
    bundle, _, _ = _first_push(env, algorithm="sha256")
    call(env, "repo_setup", **_request(env, bundle=str(bundle)))
    assert env.gate.mirror.algorithm("me/app", rules) == "sha256"


def test_a_sha256_first_push_leaves_a_mirror_that_keeps_a_sha1_handover(env):
    old, _, _ = _first_push(env)
    call(env, "repo_setup", **_request(env, bundle=str(old)))  # handover 1, kept in a sha1 mirror
    new = env.ws / "new"
    new.mkdir()
    git("init", "-q", "--object-format=sha256", cwd=new)
    commit(new, "README.md")
    bundle = env.ws / "new.bundle"
    git("bundle", "create", "-q", str(bundle), "main", cwd=new)
    with pytest.raises(Refused, match="still keeps handover 1"):
        call(env, "repo_setup", **_request(env, bundle=str(bundle)))
    assert [h.id for h in Handovers(env.gate.state).open()] == [1]


def test_repo_setup_bundle_needs_complete_history(env):
    bundle, _, _ = _first_push(env, "first")
    with pytest.raises(Refused, match="complete history"):
        call(env, "repo_setup", **_request(env, bundle=str(bundle)))
    assert not list((env.gate.state / "setups").glob("*.json"))
    assert Handovers(env.gate.state).open() == []


def test_repo_setup_bundle_needs_complete_history_even_when_the_mirror_holds_the_prerequisites(env):
    bundle, first, _ = _first_push(env)
    call(env, "repo_setup", **_request(env, bundle=str(bundle)))  # the mirror now holds both commits
    partial = make_bundle(env.ws / "fresh", env.ws / "partial.bundle", "main", first)
    with pytest.raises(Refused, match="complete history"):
        call(env, "repo_setup", **_request(env, bundle=str(partial)))
    assert len(list((env.gate.state / "setups").glob("*.json"))) == 1
    assert [h.id for h in Handovers(env.gate.state).open()] == [1]


def test_repo_setup_closes_its_handover_when_the_request_cannot_be_recorded(env, monkeypatch):
    bundle, _, _ = _first_push(env)

    def broken(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Setups, "create", broken)
    with pytest.raises(InternalError, match="disk full"):
        call(env, "repo_setup", **_request(env, bundle=str(bundle)))
    assert Handovers(env.gate.state).open() == []
    refs = git("--git-dir", str(env.gate.mirror.path("me/app")), "for-each-ref", "refs/gate/handover", cwd=env.tmp)
    assert refs == ""


def test_repo_setup_bundle_must_hold_main(env):
    bundle, _, _ = _first_push(env, branch="feat")
    with pytest.raises(Refused, match="refs/heads/main"):
        call(env, "repo_setup", **_request(env, bundle=str(bundle)))
    assert not list((env.gate.state / "setups").glob("*.json"))
    assert Handovers(env.gate.state).open() == []


def test_repo_setup_records_secrets(env):
    out = env.gate.dispatch("repo_setup", _request(env, secrets=["release_token"]))
    assert Setups(env.gate.state).get(1).secrets == ("RELEASE_TOKEN",)
    assert "It reminds the user to add the Actions secrets: RELEASE_TOKEN." in out


# --- the record is checked again on load, and a run holds its lock -----------------------------


def _tamper(setups, id, change):
    path = setups.dir / f"{id}.json"
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda d: d["ruleset"].update(bypass_actors=[{"actor_id": 1, "actor_type": "OrganizationAdmin"}]),
         "Ruleset bypass_actors must be an empty list: nobody may bypass it."),
        (lambda d: d["ruleset"].update(enforcement="evaluate"), "Ruleset enforcement must be 'active'"),
        (lambda d: d["ruleset"].update(extra=1), "Ruleset has keys the gate does not set: 'extra'."),
        (lambda d: d.update(topics=["Bad Topic"]), "topic 'Bad Topic' must be lowercase letters"),
        (lambda d: d.update(topics=[]), "topics must hold 1 to 20 names, not 0."),
        (lambda d: d.update(repo="me/app.git"), "'me/app.git' is not an owner/name repository."),
        (lambda d: d.update(repo="../x"), "'../x' is not an owner/name repository."),
        (lambda d: d.update(description="two\nlines"), "description must be one line of printable characters"),
        (lambda d: d.update(description=" padded "), "description ' padded ' is not as repo_setup checks it."),
        (lambda d: d.update(secrets=["GITHUB_X"]), "must not start with GITHUB_"),
        (lambda d: d.update(secrets=["lower"]), "secret names ('lower',) are not as repo_setup checks them."),
        (lambda d: d.update(handover=0), "handover 0 is not a handover id."),
        (lambda d: d.update(ruleset=None), "must be full"),
        (lambda d: d.update(description=None), "must be full"),
        (lambda d: d.update(policy={"name": "x"}), "Policy"),
    ],
    ids=["bypass actors", "enforcement", "extra key", "bad topic", "no topics", "repo .git", "repo dots",
         "two-line description", "untrimmed description", "reserved secret", "lower-case secret", "handover 0",
         "no ruleset", "no description", "bad policy"],
)  # fmt: skip
def test_a_tampered_record_is_refused_on_load(tmp_path, change, reason):
    setups = Setups(tmp_path)
    s = setups.create("me/app", "A thing", ("a",), TEMPLATE, secrets=("RELEASE_TOKEN",), handover=3)
    assert setups.get(s.id) == s
    _tamper(setups, s.id, change)
    with pytest.raises(Refused) as e:
        setups.get(s.id)
    assert str(e.value).startswith(f"Setup {s.id} is unreadable: ")
    assert reason in str(e.value)


def test_a_run_holds_the_setups_lock(tmp_path):
    setups = Setups(tmp_path)
    s = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    lock = setups.dir / f"{s.id}.lock"
    with setups.running(s.id):
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
        with pytest.raises(Refused, match=f"^Setup {s.id} is already running.$"), Setups(tmp_path).running(s.id):
            pass
    with Setups(tmp_path).running(s.id):  # released on the way out
        pass
    setups.close(s.id)
    assert not lock.exists()


def test_a_run_lock_is_held_across_processes(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    setups = Setups(tmp_path)
    s = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    env = os.environ | {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}  # CI installs no package
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys, time\nfrom pathlib import Path\nfrom git_gate.setup import Setups\n"
         f"with Setups(Path({str(tmp_path)!r})).running({s.id}):\n    print('held', flush=True)\n"
         "    sys.stdin.readline()\n"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
    )  # fmt: skip
    try:
        assert holder.stdout.readline() == "held\n"
        with pytest.raises(Refused, match="already running"), setups.running(s.id):
            pass
    finally:
        holder.communicate("\n", timeout=10)
    with setups.running(s.id):
        pass


def test_a_setup_with_a_first_push_expires_with_its_handover(env):
    _no_github(env)
    bundle, _, _ = _first_push(env)
    env.gate.dispatch("repo_setup", _request(env, bundle=str(bundle)))
    assert Setups(env.gate.state).get(1).created == Handovers(env.gate.state).get(1).created


@pytest.mark.parametrize(
    ("created", "ok"),
    [(3600.0, False), (61.0, False), (float("inf"), False), (float("nan"), False), (30.0, True), (-60.0, True)],
    ids=["an hour ahead", "past the slack", "infinite", "nan", "within the slack", "past"],
)
def test_a_record_created_in_the_future_is_refused(tmp_path, created, ok):
    now = 1_000_000.0
    setups = Setups(tmp_path, clock=lambda: now)
    s = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    _tamper(setups, s.id, lambda d: d.update(created=now + created))
    if ok:
        setups.get(s.id)
    else:
        with pytest.raises(Refused, match=f"^Setup {s.id} is unreadable: created .* is not a past time.$"):
            setups.get(s.id)


def test_listed_names_unreadable_records_by_id(tmp_path):
    setups = Setups(tmp_path)
    good = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    bad = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    _tamper(setups, bad.id, lambda d: d.update(topics=["Bad Topic"]))
    (setups.dir / "9.json").write_text("[]")
    (setups.dir / "notes.json").write_text("{}")
    assert setups.listed() == [(good.id, good), (bad.id, None), (9, None)]


def test_an_unparseable_record_is_purged_once_its_file_is_older_than_the_expiry(tmp_path):
    import os

    now = 2_000_000.0
    setups = Setups(tmp_path, clock=lambda: now)
    kept = setups.create("me/app", "A thing", ("a",), TEMPLATE)
    old, young = setups.dir / "5.json", setups.dir / "6.json"
    for path in (old, young):
        path.write_text("{not json")
        path.with_suffix(".lock").write_text("")
    os.utime(old, (now - EXPIRES - 10, now - EXPIRES - 10))
    os.utime(young, (now - EXPIRES + 10, now - EXPIRES + 10))
    setups.create("me/app", "A thing", ("a",), TEMPLATE)  # creating purges
    assert not old.exists() and not old.with_suffix(".lock").exists()
    assert young.exists() and young.with_suffix(".lock").exists()
    assert setups.get(kept.id) == kept
    assert [id for id, _ in setups.listed()] == [kept.id, 6, 7]


@pytest.mark.parametrize("created", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "-inf"])
def test_a_record_with_no_real_created_time_is_purged_by_its_files_age(tmp_path, created):
    import os

    now = 2_000_000.0
    setups = Setups(tmp_path, clock=lambda: now)
    old, young = setups.create("me/app", "A thing", ("a",), TEMPLATE), setups.create("me/app", "B", ("a",), TEMPLATE)
    for s, age in ((old, EXPIRES + 10), (young, EXPIRES - 10)):
        _tamper(setups, s.id, lambda d: d.update(created=created))
        path = setups.dir / f"{s.id}.json"
        path.with_suffix(".lock").write_text("")
        os.utime(path, (now - age, now - age))
    setups.create("me/app", "C", ("a",), TEMPLATE)  # creating purges
    gone = setups.dir / f"{old.id}.json"
    assert not gone.exists() and not gone.with_suffix(".lock").exists()
    assert (setups.dir / f"{young.id}.json").exists() or created == float("-inf")  # -inf already reads as expired
