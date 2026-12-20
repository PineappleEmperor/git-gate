import json
import re

import pytest

from git_gate import Refused, mirror, rulescli
from git_gate.config import (
    DEFAULT_HANDOVER_PATHS,
    RepoRules,
    canonical_pattern,
    check_enabled,
    check_rules,
    load_rules,
)
from git_gate.style import BUILT_IN, BUILT_IN_TABLES


def write_rules(tmp_path, repos_toml):
    (tmp_path / "rules.toml").write_text(f"workspaces = []\n[repos]\n{repos_toml}\n")
    return tmp_path


def test_default_handover_paths():
    assert DEFAULT_HANDOVER_PATHS == (
        ".github/workflows", ".githooks", ".pre-commit-config.yaml", ".claude", ".mcp.json", ".vscode", ".idea",
        ".envrc", ".devcontainer", ".agents", ".agent", "_agents", "_agent", ".gemini",
    )  # fmt: skip


def test_string_form_still_works(tmp_path):
    rules = load_rules(write_rules(tmp_path, '"me/app" = "write"'))
    assert rules.repo("me/app") == RepoRules("write", DEFAULT_HANDOVER_PATHS, False)
    assert rules.access("ME/App") == "write"
    rules.require_write("me/app")


def test_table_form(tmp_path):
    cfg = write_rules(
        tmp_path,
        '"me/app" = { access = "write", handover_paths = ["skills/**"], push_deploys = true }',
    )
    repo = load_rules(cfg).repo("me/app")
    assert repo.access == "write"
    assert repo.handover_paths == DEFAULT_HANDOVER_PATHS + ("skills",)
    assert repo.push_deploys is True


def test_table_form_defaults(tmp_path):
    repo = load_rules(write_rules(tmp_path, '"me/app" = { access = "read" }')).repo("me/app")
    assert repo == RepoRules("read", DEFAULT_HANDOVER_PATHS, False)


@pytest.mark.parametrize(
    "entry",
    [
        '{ access = "write", surprise = 1 }',
        '{ access = "admin" }',
        '{ handover_paths = ["x"] }',
        '{ access = "write", handover_paths = "skills/**" }',
        '{ access = "write", handover_paths = [1] }',
        '{ access = "write", push_deploys = "yes" }',
    ],
)
def test_bad_table_refused(tmp_path, entry):
    with pytest.raises(Refused, match="me/app"):
        load_rules(write_rules(tmp_path, f'"me/app" = {entry}'))


def test_bad_string_refused(tmp_path):
    with pytest.raises(Refused, match="me/app"):
        load_rules(write_rules(tmp_path, '"me/app" = "admin"'))


def test_unlisted_repo_refused(tmp_path):
    rules = load_rules(write_rules(tmp_path, '"me/app" = "read"'))
    with pytest.raises(Refused, match="allowlist"):
        rules.repo("me/other")
    with pytest.raises(Refused, match="read-only"):
        rules.require_write("me/app")


def test_off_switch(tmp_path):
    assert check_enabled(tmp_path) is None
    (tmp_path / "disabled").write_text("")
    with pytest.raises(Refused) as e:
        check_enabled(tmp_path)
    assert str(e.value) == "git-gate is switched off: remove ~/.config/git-gate/disabled to turn it back on."


# --- handover patterns are canonical --------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("skills", "skills"),
        ("skills/", "skills"),
        ("skills/**", "skills"),
        ("/Skills/**", "skills"),
        ("./skills//**", "skills"),
        (".github/workflows/**", ".github/workflows"),
        ("**", "**"),
        ("/", "**"),
        ("skills/*/SKILL.md", "skills/*/skill.md"),
    ],
)
def test_handover_patterns_are_canonical(tmp_path, raw, canonical):
    assert canonical_pattern(raw) == canonical
    cfg = write_rules(tmp_path, f'"me/app" = {{ access = "write", handover_paths = [{json.dumps(raw)}] }}')
    paths = load_rules(cfg).repo("me/app").handover_paths
    assert canonical in paths and len(paths) == len(set(paths))


@pytest.mark.parametrize("raw", ["a/../b", "a\\b", "a/**b", "", "a\x00b", "a\nb", "a\u202eb"])
def test_bad_handover_patterns_refused(tmp_path, raw):
    cfg = write_rules(tmp_path, f'"me/app" = {{ access = "write", handover_paths = [{json.dumps(raw)}] }}')
    with pytest.raises(Refused) as e:
        load_rules(cfg)
    assert "me/app" in str(e.value) and repr(raw) in str(e.value)
    with pytest.raises(Refused):
        canonical_pattern(raw)


# --- the rules schema is strict -------------------------------------------------------------


@pytest.mark.parametrize(
    ("toml", "key"),
    [
        ('workspaces = []\nprotected_branches = "main"\n[repos]\n', "protected_branches"),
        ("workspaces = []\nprotected_branch = []\n[repos]\n", "protected_branch"),
        ('workspaces = "/x"\n[repos]\n', "workspaces"),
        ("workspaces = []\ngit_timeout_seconds = true\n[repos]\n", "git_timeout_seconds"),
        ("workspaces = []\ngit_timeout_seconds = 0\n[repos]\n", "git_timeout_seconds"),
        ('workspaces = []\ngit_timeout_seconds = "5"\n[repos]\n', "git_timeout_seconds"),
        ("workspaces = []\ngh_timeout_seconds = 86401\n[repos]\n", "gh_timeout_seconds"),
        ("workspaces = [5]\n[repos]\n", "workspaces"),
        ('workspaces = []\nprotected_branches = [""]\n[repos]\n', "protected_branches"),
        ("workspaces = []\nrepos = 5\n", "repos"),
        ('workspaces = []\n[repos]\n"Me/App" = "write"\n"me/app" = "read"\n', "me/app"),
        ('workspaces = []\n[repos]\n"me/app\\n" = "write"\n', "me/app"),
    ],
)
def test_rules_schema_is_strict(tmp_path, toml, key):
    (tmp_path / "rules.toml").write_text(toml)
    with pytest.raises(Refused, match=re.compile(re.escape(key), re.IGNORECASE)):
        load_rules(tmp_path)


def test_timeouts_in_range_load(tmp_path):
    (tmp_path / "rules.toml").write_text("workspaces = []\ngit_timeout_seconds = 1\ngh_timeout_seconds = 86400\n")
    rules = load_rules(tmp_path)
    assert (rules.git_timeout, rules.gh_timeout, rules.repos) == (1, 86400, {})


def test_identifiers_fullmatch(tmp_path):
    rules = load_rules(write_rules(tmp_path, '"me/app" = "write"'))
    with pytest.raises(Refused, match="not an owner/name"):
        rules.repo("me/app\n")
    sha = "a" * 40
    assert mirror._oid(sha) == sha
    with pytest.raises(Refused):
        mirror._oid(sha + "\n")
    with pytest.raises(Refused):
        mirror._handover_ref("refs/gate/handover/7\n")


def test_off_switch_dangling_symlink(tmp_path):
    """An off switch must fail closed: a symlink to nothing still switches the gate off."""
    (tmp_path / "disabled").symlink_to(tmp_path / "missing")
    with pytest.raises(Refused) as e:
        check_enabled(tmp_path)
    assert str(e.value) == "git-gate is switched off: remove ~/.config/git-gate/disabled to turn it back on."


def test_check_enabled_defaults_to_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_GATE_CONFIG_DIR", str(tmp_path))
    assert check_enabled() is None
    (tmp_path / "disabled").touch()
    with pytest.raises(Refused, match="switched off"):
        check_enabled()


STYLES = """
[commit_styles.house]
commit_types = ["feat", "fix"]
"""


def v2(tmp_path, monkeypatch, body: str, *, header: str = ""):
    """A v2 rules file with one session at tmp_path/app reaching me/app, plus `body`."""
    monkeypatch.setenv("GIT_GATE_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "app" / ".git").mkdir(parents=True)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "rules.toml").write_text(f'{header}\n[sessions."{tmp_path / "app"}"]\nrepo = "me/app"\n{body}')
    return cfg


def test_a_repo_gets_its_named_style(tmp_path, monkeypatch):
    cfg = v2(tmp_path, monkeypatch, STYLES + '[repos."me/app"]\ncommit_style = "house"\n')
    rules = load_rules(cfg).scoped(str(tmp_path / "app"))
    assert rules.repo("me/app").style.name == "house"


@pytest.mark.parametrize("name", ["release-flow", "release-flow-lenient"])
def test_a_repo_can_name_a_built_in_style_with_no_table(tmp_path, monkeypatch, name):
    cfg = v2(tmp_path, monkeypatch, f'[repos."me/app"]\ncommit_style = "{name}"\n')
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert checked.problems == [] and checked.warnings == []
    rules = load_rules(cfg).scoped(str(tmp_path / "app"))
    assert rules.repo("me/app").style == BUILT_IN[name]


def test_a_table_named_like_a_built_in_replaces_it_with_a_warning(tmp_path, monkeypatch):
    body = '[commit_styles.release-flow]\ncommit_types = ["feat"]\n[repos."me/app"]\ncommit_style = "release-flow"\n'
    cfg = v2(tmp_path, monkeypatch, body)
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert checked.problems == []
    assert [(w.text, w.where) for w in checked.warnings] == [
        (
            "[commit_styles.release-flow] replaces the built-in style of that name for every repo naming it; "
            "rename it to keep both.",
            ("commit_styles", "release-flow"),
        )
    ]
    assert load_rules(cfg).scoped(str(tmp_path / "app")).repo("me/app").style.commit_types == ("feat",)


def test_a_table_equal_to_its_built_in_is_a_warning_that_it_can_go(tmp_path, monkeypatch):
    table = rulescli_table("release-flow-lenient")
    body = f'{table}[repos."me/app"]\ncommit_style = "release-flow-lenient"\n'
    cfg = v2(tmp_path, monkeypatch, body)
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert [w.text for w in checked.warnings] == [
        "[commit_styles.release-flow-lenient] is the same as the built-in style of that name; delete it, "
        "and repos naming it keep the same style."
    ]


def rulescli_table(name: str) -> str:
    """The built-in style `name` written out as a [commit_styles] table."""
    lines = [f"[commit_styles.{name}]"]
    for key, value in BUILT_IN_TABLES[name].items():
        lines.append(f"{key} = {json.dumps(value)}")
    return "\n".join(lines) + "\n"


def test_a_repo_without_a_style_has_none(tmp_path, monkeypatch):
    cfg = v2(tmp_path, monkeypatch, '[repos."me/app"]\npush_deploys = true\n')
    rules = load_rules(cfg).scoped(str(tmp_path / "app"))
    assert rules.repo("me/app").style is None


def test_unknown_style_is_a_problem(tmp_path, monkeypatch):
    cfg = v2(tmp_path, monkeypatch, STYLES + '[repos."me/app"]\ncommit_style = "nope"\n')
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert [(p.text, p.where) for p in checked.problems] == [
        (
            "[repos.\"me/app\"] names commit style 'nope', which is neither built in (release-flow, "
            "release-flow-lenient) nor in [commit_styles].",
            ("repos", "me/app"),
        )
    ]


@pytest.mark.parametrize(
    ("body", "text"),
    [
        (
            '[repos."Me/Other"]\npush_deploys = true\n',
            '[repos."Me/Other"] sets options for a repo no session reaches.',
        ),
        (
            '[repos."Me/App"]\nno_ci = true\n',
            'no CI on this repo: [repos."Me/App"] has no_ci, so a pull request there can merge without checks.',
        ),
    ],
)
def test_repo_option_warnings_keep_the_files_spelling(tmp_path, monkeypatch, body, text):
    cfg = v2(tmp_path, monkeypatch, body)
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert checked.problems == []
    found = [w for w in checked.warnings if w.where and w.where[0] == "repos"]
    assert [w.text for w in found] == [text]
    assert found[0].where == ("repos", text.split('"')[1])  # the key as written, so a line number is found
    assert rulescli.line_of((cfg / "rules.toml").read_text(), found[0].where) is not None


def test_an_unknown_style_problem_keeps_the_files_spelling(tmp_path, monkeypatch):
    cfg = v2(tmp_path, monkeypatch, '[repos."Me/App"]\ncommit_style = "nope"\n')
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert [p.where for p in checked.problems] == [("repos", "Me/App")]
    assert checked.problems[0].text.startswith('[repos."Me/App"] names commit style')


@pytest.mark.parametrize("value", ['""', "5"])
def test_a_non_string_style_name_is_a_problem(tmp_path, monkeypatch, value):
    cfg = v2(tmp_path, monkeypatch, f'[repos."me/app"]\ncommit_style = {value}\n')
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert [p.text for p in checked.problems] == ['[repos."me/app"]: commit_style must be a style name.']


def test_a_bad_style_is_a_problem(tmp_path, monkeypatch):
    cfg = v2(tmp_path, monkeypatch, "[commit_styles.bad]\nmax_length = 72\n")
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert [(p.text, p.where) for p in checked.problems] == [
        ('commit style "bad" needs commit_types.', ("commit_styles", "bad"))
    ]


def test_an_unused_style_is_a_warning(tmp_path, monkeypatch):
    cfg = v2(tmp_path, monkeypatch, STYLES)
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert checked.problems == []
    assert [(w.text, w.where) for w in checked.warnings] == [
        ("[commit_styles.house] is named by no repo in [repos].", ("commit_styles", "house"))
    ]


def test_commit_styles_must_be_a_table(tmp_path, monkeypatch):
    cfg = v2(tmp_path, monkeypatch, "", header='commit_styles = "x"')
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert [(p.text, p.where) for p in checked.problems] == [
        ("commit_styles must be a table, got 'x'.", ("commit_styles",))
    ]


def test_a_repo_naming_a_bad_style_gets_only_the_styles_problem(tmp_path, monkeypatch):
    cfg = v2(tmp_path, monkeypatch, '[commit_styles.bad]\nmax_length = 72\n[repos."me/app"]\ncommit_style = "bad"\n')
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert [p.where for p in checked.problems] == [("commit_styles", "bad")]


def test_an_unused_style_warning_waits_for_the_problems_to_be_fixed(tmp_path, monkeypatch):
    cfg = v2(tmp_path, monkeypatch, STYLES + '[repos."me/app"]\nbogus = 1\n')
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert [p.where for p in checked.problems] == [("repos", "me/app")]
    assert checked.warnings == []


@pytest.mark.parametrize(
    ("header", "value", "problem"),
    [
        ("", "allow", None),
        ('ai_attribution = "refuse"', "refuse", None),
        ('ai_attribution = "allow"', "allow", None),
        ('ai_attribution = "no"', "allow", 'ai_attribution must be "allow" or "refuse", got \'no\'.'),
    ],
)
def test_ai_attribution(tmp_path, monkeypatch, header, value, problem):
    cfg = v2(tmp_path, monkeypatch, "", header=header)
    checked = check_rules((cfg / "rules.toml").read_text(), cfg)
    assert [p.text for p in checked.problems] == ([problem] if problem else [])
    if not problem:
        assert checked.rules.ai_attribution == value


def test_a_v1_file_with_commit_styles_is_refused(tmp_path):
    (tmp_path / "rules.toml").write_text(f"workspaces = []\n{STYLES}\n[repos]\n")
    checked = check_rules((tmp_path / "rules.toml").read_text(), tmp_path)
    assert any("unknown top-level keys ['commit_styles']" in p.text for p in checked.problems)


def test_a_v1_file_with_a_bad_ai_attribution_reports_only_the_unknown_key(tmp_path):
    (tmp_path / "rules.toml").write_text('workspaces = []\nai_attribution = "no"\n[repos]\n')
    checked = check_rules((tmp_path / "rules.toml").read_text(), tmp_path)
    assert len(checked.problems) == 1
    assert "unknown top-level keys ['ai_attribution']" in checked.problems[0].text
