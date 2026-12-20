"""Commit and PR title style checks, and their parity with release-flow's commit-msg hook."""

import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from git_gate import Refused
from git_gate.style import (
    BUILT_IN,
    BUILT_IN_TABLES,
    EXEMPT,
    STYLE_KEYS,
    CommitStyle,
    attribution,
    message,
    parse_style,
    quote,
    split,
    subject,
)

HOOK = Path(__file__).parent / "data" / "release-flow-commit-msg"
COMMIT_TYPES = ["build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test"]
TITLE_TYPES = [t for t in COMMIT_TYPES if t != "revert"]
WORDS = ["actually", "finally", "just", "magic", "nice", "nobody", "properly", "really", "simply", "somehow", "stuff"]
RELEASE_FLOW = {
    "commit_types": COMMIT_TYPES,
    "title_types": TITLE_TYPES,
    "max_length": 72,
    "lowercase": True,
    "refuse_and": True,
    "refuse_words": WORDS,
    "breaking": "bang",
    "body": "trailers",
}
STYLE = parse_style("release-flow", RELEASE_FLOW)
PLAIN = parse_style("plain", {"commit_types": ["fix"]})


def problems_of(line, *, commit=True, style=STYLE):
    types = style.commit_types if commit else style.title_types
    return subject(line, types, style, commit=commit)[0]


def test_parse_style_accepts_the_release_flow_preset():
    assert parse_style("release-flow", RELEASE_FLOW) == CommitStyle(
        name="release-flow",
        commit_types=tuple(COMMIT_TYPES),
        title_types=tuple(TITLE_TYPES),
        max_length=72,
        lowercase=True,
        refuse_and=True,
        refuse_words=tuple(WORDS),
        breaking="bang",
        body="trailers",
    )
    keys = tuple(RELEASE_FLOW) + ("empty_body", "max_body_length")
    assert keys == STYLE_KEYS


def test_the_built_in_release_flow_is_the_hooks_preset():
    assert BUILT_IN["release-flow"] == STYLE


def test_the_lenient_built_in_only_warns_about_and():
    lenient = BUILT_IN["release-flow-lenient"]
    assert lenient == replace(STYLE, name="release-flow-lenient", refuse_and=False)
    assert problems_of("fix: this and that", style=lenient) == []
    assert problems_of("fix: this and that") != []


def test_built_in_tables_parse_to_the_built_in_styles():
    assert BUILT_IN_TABLES.keys() == BUILT_IN.keys()
    for name, table in BUILT_IN_TABLES.items():
        assert parse_style(name, table) == BUILT_IN[name]


def test_parse_style_defaults():
    style = parse_style("plain", {"commit_types": ["feat", "fix"]})
    assert style.title_types == ("feat", "fix")
    assert (style.max_length, style.lowercase, style.refuse_and, style.refuse_words) == (None, False, False, ())
    assert (style.breaking, style.body, style.empty_body, style.max_body_length) == ("either", "any", False, None)


def test_parse_style_reads_the_optional_keys():
    style = parse_style("s", {"commit_types": ["fix"], "empty_body": True, "max_body_length": 500})
    assert (style.empty_body, style.max_body_length) == (True, 500)


@pytest.mark.parametrize(
    ("entry", "fragment"),
    [
        (["fix"], "table"),
        ({**RELEASE_FLOW, "nope": 1}, "nope"),
        ({"max_length": 72}, "commit_types"),
        ({"commit_types": []}, "commit_types"),
        ({"commit_types": [f"{'a' * (n + 1)}" for n in range(51)]}, "51"),
        ({"commit_types": ["fix", "fix"]}, "duplicate"),
        ({"commit_types": ["Feat"]}, "Feat"),
        ({"commit_types": ["fe-at"]}, "fe-at"),
        ({"commit_types": "fix"}, "commit_types"),
        ({"commit_types": ["fix"], "title_types": []}, "title_types"),
        ({**RELEASE_FLOW, "max_length": 19}, "max_length"),
        ({**RELEASE_FLOW, "max_length": 257}, "max_length"),
        ({**RELEASE_FLOW, "max_length": "72"}, "max_length"),
        ({**RELEASE_FLOW, "max_length": True}, "max_length"),
        ({**RELEASE_FLOW, "lowercase": "yes"}, "lowercase"),
        ({**RELEASE_FLOW, "breaking": "both"}, "breaking"),
        ({**RELEASE_FLOW, "body": "none"}, "body"),
        ({**RELEASE_FLOW, "refuse_words": ["two words"]}, "two words"),
        ({**RELEASE_FLOW, "refuse_words": [f"{'a' * (n + 1)}" for n in range(101)]}, "101"),
        ({**RELEASE_FLOW, "max_body_length": 0}, "max_body_length"),
        ({**RELEASE_FLOW, "max_body_length": 65537}, "max_body_length"),
    ],
)
def test_parse_style_refuses(entry, fragment):
    with pytest.raises(Refused) as err:
        parse_style("bad", entry)
    assert 'commit style "bad"' in str(err.value)
    assert fragment in str(err.value)


@pytest.mark.parametrize(
    ("line", "fragment"),
    [
        ("fix: " + "x" * 68, "longer than 72"),
        ("Fix: x", "type"),
        ("fix x", "shape"),
        ("", "shape"),
        ("fix(Scope): x", "scope"),
        ("fix(): x", "scope"),
        ("fix(a b): x", "scope"),
        ("fix(a:b): x", "scope"),
        ("fix: X", "lowercase"),
        ("fix: 1x", "lowercase"),
        ("fix: x.", "period"),
        ("fix: a and b", "and"),
        ("fix: just x", "just"),
        ("fix: x REALLY", "really"),
        ("feat(magic): x", "magic"),
    ],
)
def test_subject_problems(line, fragment):
    problems = problems_of(line)
    assert any(fragment in p for p in problems), problems


@pytest.mark.parametrize(
    "line",
    ["fix!: x", "feat(a.b/c_d-e)!: x", "revert: x", "fix: a And b", "fix: and_x", "fix(and): x", "fix: justify x"],
)
def test_subject_passes(line):
    assert problems_of(line) == []


def test_revert_is_a_commit_type_but_not_a_title_type():
    assert problems_of("revert: x", commit=True) == []
    assert any("type" in p for p in problems_of("revert: x", commit=False))


@pytest.mark.parametrize(
    ("line", "fragment"),
    [
        ("fix: a, b", "comma"),
        ("fix: a; b", "semicolon"),
        ("fix: x so y", '"so"'),
        ("fix: x because y", '"because"'),
        ("fix: x which y", '"which"'),
        ("fix: x once", '"once"'),
        ("fix: the x", "article"),
        ("fix: an x", "article"),
        ("fix: a x", "article"),
        ("fix: x — y", "dash"),
        ("fix: x – y", "dash"),
        ("fix: x - y", "dash"),
    ],
)
def test_subject_warnings(line, fragment):
    problems, warnings = subject(line, STYLE.commit_types, STYLE, commit=True)
    assert problems == []
    assert any(fragment in w for w in warnings), warnings


@pytest.mark.parametrize("line", ["fix: x", "fix: another x", "fix: x-y", "fix: soon"])
def test_subject_without_prose_signs_has_no_warnings(line):
    assert subject(line, STYLE.commit_types, STYLE, commit=True) == ([], [])


def test_and_is_a_warning_when_not_refused():
    style = replace(STYLE, refuse_and=False)
    problems, warnings = subject("fix: a and b", style.commit_types, style, commit=True)
    assert problems == []
    assert any('"and"' in w for w in warnings)


@pytest.mark.parametrize("line", ["Merge branch x", "Merge branch x.", 'Revert "fix: x"', "fixup! fix: x", "squash! x"])
def test_exempt_commit_subjects_check_length_only(line):
    assert problems_of(line) == []
    assert any("longer than" in p for p in problems_of(line + "x" * 73))
    assert any("shape" in p for p in problems_of(line, commit=False))


def test_exempt_prefixes_are_the_hooks():
    assert EXEMPT == ("Merge ", "Revert ", "fixup! ", "squash! ")


def test_exempt_subjects_have_no_warnings_or_body_problems():
    assert subject("Merge a, b", STYLE.commit_types, STYLE, commit=True) == ([], [])
    assert message("Merge x\n\nnarrative\nBREAKING CHANGE: x", STYLE) == []


def test_message_problems_under_trailers():
    assert message("fix: x\n\nSigned-off-by: A <a@b>\nCloses #12\n\nRefs #3", STYLE) == []
    assert any("narrative" in p for p in message("fix: x\n\nSome narrative", STYLE))
    assert any("narrative" in p for p in message("fix: x\n\ncloses #12", STYLE))
    assert any("narrative" in p for p in message("fix: x\n\nnote:nospace", STYLE))


def test_message_skips_comment_lines_as_the_hook_does():
    assert message("fix: x\n\n#42 follow-up\n# note\nCloses #1", STYLE) == []
    assert message("fix!: x\n\n#BREAKING CHANGE: x", STYLE) == []
    assert any("narrative" in p for p in message("fix: x\n\n #42 indented", STYLE))
    assert any("narrative" in p for p in message("fix: x\n\n# Summary", STYLE, skip_comments=False))


def test_message_problems_under_bang():
    for footer in ("BREAKING CHANGE: x", "breaking-change: x"):
        assert any("BREAKING" in p for p in message(f"fix!: x\n\n{footer}", STYLE))


def test_message_defaults_refuse_nothing():
    text = "fix: x\n\nBREAKING CHANGE: x\n\nA long narrative line."
    assert message(text, PLAIN) == []


def test_message_does_not_judge_the_subject():
    assert message("not a subject at all", STYLE) == []


@pytest.mark.parametrize(
    "line",
    [
        "Co-Authored-By: Claude <noreply@anthropic.com>",
        "co-authored-by: Gemini",
        "Co-Authored-By: GitHub Copilot <x@y>",
        "Claude-Session: https://claude.ai/code/session_1",
        "\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)",
        "Generated with Codex",
        "Signed-off-by: x <noreply@anthropic.com>",
        "Co-authored-by: ClaudeBot <bot@example.com>",
        "Co-Authored-By: Claude4 <x@example.com>",
        "Generated with ClaudeCode",
        "Generated with SuperClaude",
        "Generated with MyAnthropicTool",
    ],
)
def test_attribution_finds(line):
    assert attribution(f"fix: x\n\n{line}\n") == [quote(line)]


@pytest.mark.parametrize("text", ["fix: x\n\nCo-Authored-By: Alice <a@b>", "fix: x", "fix: claudette", ""])
def test_attribution_passes(text):
    assert attribution(text) == []


def test_attribution_cleans_what_it_quotes():
    found = attribution("fix: x\n\nClaude-Session: \x1b[31m" + "y" * 100)
    assert len(found) == 1
    assert len(found[0]) == 80
    assert "\x1b" not in found[0]


def test_split():
    assert split("\n  \nfix: x\n\nbody\nmore") == ("fix: x", "\nbody\nmore")
    assert split("fix: x") == ("fix: x", "")
    assert split("") == ("", "")
    assert split("\n\n") == ("", "")


def test_quote():
    assert quote("a" * 100) == "a" * 80
    assert quote("a\nb\x00c\x1b") == "a?b?c?"


# Messages the hook and the gate must treat alike: every subject case above, then the hook's own
# refusals and the body, breaking-footer and attribution cases.
PARITY = [
    "fix: x",
    "feat(scope): add a thing",
    "feat!: x",
    "feat(a.b/c-d)!: x",
    "revert: x",
    "chore: " + "x" * 65,
    "chore: " + "x" * 66,
    "Fix: x",
    "fixes: x",
    "fix x",
    "fix:x",
    "fix:  x",
    "fix(Scope): x",
    "fix(a_b): x",
    "fix(a b): x",
    "fix(a:b): x",
    "fix(): x",
    "fix: X",
    "fix: 1x",
    "fix: x.",
    "fix: a and b",
    "fix: a And b",
    "fix: and_x",
    "fix(and): x",
    "fix: x: and y",
    "fix: brand",
    "fix: just x",
    "fix: x REALLY",
    "fix: justify x",
    "feat(magic): x",
    "fix: simply stuff",
    "fix: generated with claude",
    "",
    "Merge",
    "Merge branch x",
    "Merge branch x.",
    'Revert "fix: x"',
    "fixup! fix: x",
    "squash! x",
    "Merge " + "x" * 66,
    "Merge " + "x" * 67,
    "Merge x\n\nnarrative line\nBREAKING CHANGE: x",
    "Merge x\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
    "fix: x\n\nSigned-off-by: A <a@b>",
    "fix: x\n\nCloses #12",
    "fix: x\n\ncloses #12",
    "fix: x\n\nFixes #1\nRefs #2\nResolves #3",
    "fix: x\n\n\n\nRefs #3",
    "fix: x\n\nsome narrative",
    "fix: x\n\n ",
    "fix: x\nnarrative right below",
    "fix: x\n\nnote:nospace",
    "fix: x\n\n  indented: trailer",
    "fix: x\n\nBREAKING CHANGE: x",
    "fix!: x\n\nBREAKING-CHANGE: x",
    "fix: x\n\nbreaking change: x",
    "fix: x\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
    "fix: x\n\nco-authored-by:Claude",
    "fix: x\n\nCo-Authored-By: Alice <a@b>",
    "fix: x\n\nClaude-Session: https://claude.ai/code/session_1",
    "fix: x\n\nGenerated with Claude Code",
    "fix: x\n\nCo-authored-by: ClaudeBot <bot@example.com>",
    "fix: x\n\nCo-Authored-By: Claude4 <x@example.com>",
    "fix: x\n\nGenerated with ClaudeCode",
    "fix: x\n\nGenerated with Anthropic tools",
    "fix: x\n\nGenerated with AnthropicBot",
    "fix: x\n\nGenerated with SuperClaude",
    "fix: x\n\nGenerated with MyAnthropicTool",
    "fix: x\n\nGenerated with: SuperClaude",
    "fix: x\n\n#42 follow-up",
    "fix: x\n\n# comment\nCloses #1",
    "chore: x" + "é" * 64,
    "chore: x" + "é" * 65,
    "fix: éx",
]


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash to run the hook")
@pytest.mark.parametrize("text", PARITY, ids=[f"{i}-{t[:30]!r}" for i, t in enumerate(PARITY)])
def test_style_matches_the_release_flow_hook(text, tmp_path):
    """The gate answers as `.githooks/commit-msg` does.

    The hook is a byte copy of PineappleEmperor/ha-skills `.githooks/commit-msg`, git blob
    1c5005a6c5923d96b8ff66edcf6a94df67889a8c, last changed in commit
    1a58b805e823ac7e414e2decbb6b7a1e56ef5d1e on main. The gate side is no problems from `subject` and
    `message` and, for subjects the hook checks, no line from `attribution`, which models
    `ai_attribution = "refuse"`. Only attribution lines the hook also refuses appear here; the gate's
    wider list is covered in test_attribution_finds. No message starts with a blank line or has a line
    starting with `#` as its first line or in an attribution: the hook reads the first non-`#` line even
    when blank, `split` skips blanks, and `attribution` does not skip `#` lines. The hook counts
    characters in the locale it runs in, so it runs with `LC_ALL=C.UTF-8`: the non-ASCII subjects are
    72 and 73 characters long, and `é` is outside `[a-z]`.
    """
    path = tmp_path / "msg"
    path.write_text(text + "\n", encoding="utf-8")
    hook = subprocess.run(
        ["bash", str(HOOK), str(path)],
        capture_output=True, text=True, check=False, env={**os.environ, "LC_ALL": "C.UTF-8"},
    )  # fmt: skip
    head, _ = split(text)
    found = subject(head, STYLE.commit_types, STYLE, commit=True)[0] + message(text, STYLE)
    if not head.startswith(EXEMPT):
        found += attribution(text)
    assert (hook.returncode == 0) == (found == []), (hook.stderr, found)
