"""Commit and PR title style: the checks `push`, `pr_write` and `pr_merge` run against a named style.

Pure functions over text, so one answer serves all three tools. The `release-flow` style is meant to
give exactly the answer of release-flow's `.githooks/commit-msg` (tests/test_style.py runs the hook
and compares). Nothing here reads a repository, a file or the network.
"""

import re
from dataclasses import dataclass

from git_gate import Refused

# Subjects the hook lets through after the length check: merges, reverts and autosquash markers.
EXEMPT = ("Merge ", "Revert ", "fixup! ", "squash! ")
QUOTE_LENGTH = 80
STYLE_KEYS = (
    "commit_types",
    "title_types",
    "max_length",
    "lowercase",
    "refuse_and",
    "refuse_words",
    "breaking",
    "body",
    "empty_body",
    "max_body_length",
)
# What each key holds, for gitgaterules to read a value from the command line.
STYLE_KINDS = {
    "commit_types": "list",
    "title_types": "list",
    "max_length": "number",
    "lowercase": "flag",
    "refuse_and": "flag",
    "refuse_words": "list",
    "breaking": "choice",
    "body": "choice",
    "empty_body": "flag",
    "max_body_length": "number",
}
BREAKING = ("either", "bang")
BODY = ("any", "trailers")
MAX_TYPES = 50
MAX_WORDS = 100
LENGTH_RANGE = (20, 256)
MAX_BODY_LENGTH = 65_536  # GitHub's limit for bodies, as writes.MAX_BODY

SHAPE = re.compile(r"(?P<type>[A-Za-z]+)(\((?P<scope>[^)]*)\))?(?P<bang>!)?: (?P<desc>.+)")
SCOPE = re.compile(r"[a-z0-9._/-]+")
TYPE_NAME = re.compile(r"[a-z]+")
WORD = re.compile(r"[A-Za-z]+")
AND = re.compile(r"\band\b")
SOFT_WORDS = re.compile(r"\b(so|because|which|once)\b", re.IGNORECASE)
ARTICLE = re.compile(r"(a|an|the) ", re.IGNORECASE)
BREAKING_FOOTER = re.compile(r"BREAKING[ -]CHANGE:", re.IGNORECASE)
TRAILER = re.compile(r"[A-Za-z][A-Za-z-]*: ")
REFERENCE = re.compile(r"(Closes|Refs|Fixes|Resolves) #")

# Claude and Anthropic match as the hook's do, with no word boundary after them (ClaudeBot, Claude4).
AI_NAMES = r"(\b(claude|anthropic)|\b(gemini|antigravity|copilot|codex|chatgpt|openai)\b)"
ATTRIBUTION = (
    re.compile(rf"^co-authored-by:.*{AI_NAMES}", re.IGNORECASE),
    re.compile(r"^claude-session:", re.IGNORECASE),
    re.compile(
        r"generated with.*(claude|anthropic|\b(gemini|antigravity|copilot|codex|chatgpt|openai)\b)", re.IGNORECASE
    ),
    re.compile(r"noreply@anthropic\.com", re.IGNORECASE),
)


@dataclass(frozen=True)
class CommitStyle:
    name: str
    commit_types: tuple[str, ...]
    title_types: tuple[str, ...]
    max_length: int | None = None
    lowercase: bool = False
    refuse_and: bool = False
    refuse_words: tuple[str, ...] = ()
    breaking: str = "either"
    body: str = "any"
    empty_body: bool = False
    max_body_length: int | None = None


def quote(text: str) -> str:
    """Text from a commit or title, safe to print: unprintable characters replaced, cut to 80."""
    return "".join(c if c.isprintable() else "?" for c in text)[:QUOTE_LENGTH]


def _names(label: str, value: object, *, pattern: re.Pattern[str], limit: int, required: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise Refused(f"{label} must be a list of names.")
    if required and not value:
        raise Refused(f"{label} must name at least one type.")
    expected = "lowercase letters only" if pattern is TYPE_NAME else "letters only"
    if len(value) > limit:
        raise Refused(f"{label} has {len(value)} entries; the most is {limit}.")
    for name in value:
        if not pattern.fullmatch(name):
            raise Refused(f"{label} entry {quote(name)!r} must be {expected}.")
    if len({n.lower() for n in value}) != len(value):
        raise Refused(f"{label} has a duplicate entry.")
    return tuple(value)


def _flag(label: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise Refused(f"{label} must be true or false.")
    return value


def _number(label: str, value: object, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise Refused(f"{label} must be a whole number from {low} to {high}.")
    return value


def _choice(label: str, value: object, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise Refused(f"{label} must be one of: {', '.join(choices)}.")
    return str(value)


def parse_style(name: str, entry: object) -> CommitStyle:
    """One `[commit_styles.<name>]` table as a CommitStyle, or Refused with the first reason."""
    where = f'commit style "{quote(name)}"'
    try:
        if not isinstance(entry, dict):
            raise Refused("must be a table.")
        for key in entry:
            if key not in STYLE_KEYS:
                raise Refused(f"has an unknown key {quote(str(key))!r}; the keys are: {', '.join(STYLE_KEYS)}.")
        if "commit_types" not in entry:
            raise Refused("needs commit_types.")
        commit_types = _names("commit_types", entry["commit_types"], pattern=TYPE_NAME, limit=MAX_TYPES, required=True)
        title_types = commit_types
        if "title_types" in entry:
            title_types = _names("title_types", entry["title_types"], pattern=TYPE_NAME, limit=MAX_TYPES, required=True)
        values: dict[str, object] = {}
        if "max_length" in entry:
            values["max_length"] = _number("max_length", entry["max_length"], *LENGTH_RANGE)
        for key in ("lowercase", "refuse_and", "empty_body"):
            if key in entry:
                values[key] = _flag(key, entry[key])
        if "refuse_words" in entry:
            values["refuse_words"] = _names(
                "refuse_words", entry["refuse_words"], pattern=WORD, limit=MAX_WORDS, required=False
            )
        if "breaking" in entry:
            values["breaking"] = _choice("breaking", entry["breaking"], BREAKING)
        if "body" in entry:
            values["body"] = _choice("body", entry["body"], BODY)
        if "max_body_length" in entry:
            values["max_body_length"] = _number("max_body_length", entry["max_body_length"], 1, MAX_BODY_LENGTH)
    except Refused as err:
        raise Refused(f"{where} {err}") from None
    return CommitStyle(name=name, commit_types=commit_types, title_types=title_types, **values)  # type: ignore[arg-type]


# The conventional commit types: what a new style starts from.
CONVENTIONAL_TYPES = ("build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test")
_RELEASE_FLOW = {
    "commit_types": list(CONVENTIONAL_TYPES),
    "title_types": [t for t in CONVENTIONAL_TYPES if t != "revert"],
    "max_length": 72,
    "lowercase": True,
    "refuse_and": True,
    "refuse_words": [
        "actually", "finally", "just", "magic", "nice", "nobody", "properly", "really", "simply", "somehow", "stuff",
    ],
    "breaking": "bang",
    "body": "trailers",
}  # fmt: skip
# Styles every rules file has without a [commit_styles] table, as such tables. release-flow gives the
# answer of release-flow's commit-msg hook; release-flow-lenient warns about "and" instead of refusing it.
BUILT_IN_TABLES: dict[str, dict[str, object]] = {
    "release-flow": _RELEASE_FLOW,
    "release-flow-lenient": {**_RELEASE_FLOW, "refuse_and": False},
}
BUILT_IN: dict[str, CommitStyle] = {name: parse_style(name, table) for name, table in BUILT_IN_TABLES.items()}


def split(text: str) -> tuple[str, str]:
    """The subject (the first line after leading blank lines) and everything below it."""
    # Drops leading blank and whitespace-only lines, unlike the hook, which reads the first non-# line even
    # if blank. Git's commit cleanup removes them, so pushed messages never start with one.
    lines = text.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return "", ""
    return lines[0], "\n".join(lines[1:])


def subject(line: str, types: tuple[str, ...], style: CommitStyle, *, commit: bool) -> tuple[list[str], list[str]]:
    """Problems and warnings for a first line. `commit` lets merge, revert and autosquash subjects pass."""
    problems: list[str] = []
    warnings: list[str] = []
    if style.max_length is not None and len(line) > style.max_length:
        problems.append(f"longer than {style.max_length} characters")
    if commit and line.startswith(EXEMPT):
        return problems, warnings
    shape = SHAPE.fullmatch(line)
    if shape is None:
        problems.append('not the shape "<type>[(scope)][!]: <description>"')
    else:
        description = shape["desc"]
        if shape["type"] not in types:
            problems.append(f'type "{quote(shape["type"])}" is not one of: {", ".join(types)}')
        if shape["scope"] is not None and not SCOPE.fullmatch(shape["scope"]):
            problems.append(f'scope "{quote(shape["scope"])}" must match [a-z0-9._/-]+')
        if style.lowercase and not "a" <= description[0] <= "z":
            problems.append("description must start with a lowercase letter")
        if AND.search(description):
            if style.refuse_and:
                problems.append('joins two changes with "and"; split it')
            else:
                warnings.append('"and" may join two changes')
        warnings.extend(_prose(description))
    if line.endswith("."):
        problems.append("ends in a period")
    if style.refuse_words:
        found = re.findall(r"\b(" + "|".join(map(re.escape, style.refuse_words)) + r")\b", line, re.IGNORECASE)
        problems.extend(f'editorialising word "{w}"' for w in dict.fromkeys(w.lower() for w in found))
    return problems, warnings


def _prose(description: str) -> list[str]:
    """Signs of prose in a description: warnings, never refusals."""
    warnings: list[str] = []
    if "," in description:
        warnings.append("has a comma: one change per subject?")
    if ";" in description:
        warnings.append("has a semicolon: one change per subject?")
    for word in dict.fromkeys(w.lower() for w in SOFT_WORDS.findall(description)):
        warnings.append(f'has "{word}": one change per subject?')
    if ARTICLE.match(description):
        warnings.append("starts with an article: lead with the verb")
    if "—" in description or "–" in description or " - " in description:
        warnings.append("has a dash: one change per subject?")
    return warnings


def message(text: str, style: CommitStyle, *, skip_comments: bool = True) -> list[str]:
    """Problems in the lines below the subject; none for the subjects the hook lets through.

    Lines starting `#` are skipped, as the hook skips them, unless `skip_comments` is false: GitHub
    keeps them in a squash commit.
    """
    head, rest = split(text)
    if head.startswith(EXEMPT):
        return []
    problems: list[str] = []
    lines = [line for line in rest.split("\n") if not (skip_comments and line.startswith("#"))]
    if style.breaking == "bang" and any(BREAKING_FOOTER.match(line) for line in lines):
        problems.append('a BREAKING CHANGE footer is not read: mark the subject "<type>!:" instead')
    if style.body == "trailers":
        for line in lines:
            if line and not TRAILER.match(line) and not REFERENCE.match(line):
                problems.append(f'narrative body line "{quote(line)}": keep to trailers and issue references')
                break
    return problems


def attribution(text: str) -> list[str]:
    """The lines that credit an AI tool, cleaned for printing."""
    return [quote(line) for line in text.split("\n") if any(p.search(line) for p in ATTRIBUTION)]
