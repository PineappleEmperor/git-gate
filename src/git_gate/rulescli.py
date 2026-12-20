"""gitgaterules: check, show and edit ~/.config/git-gate/rules.toml from the user's own terminal.

The user runs it outside the sandbox; the gate exposes no tool for it. It reads rules through the
same `check_rules` the gate loads them with, so what it accepts is what the gate accepts.
"""

import copy
import difflib
import os
import re
import secrets
import subprocess
import sys
import time
import tomllib
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from git_gate import Refused
from git_gate.config import (
    NO_CI,
    OPTION_KEYS,
    SESSION_KEYS,
    SETTINGS,
    Checked,
    Rules,
    canonical_pattern,
    check_rules,
    config_dir,
    label,
    parse_groups,
    toml_key,
    toml_string,
    valid_repo,
)
from git_gate.style import BUILT_IN_TABLES, CONVENTIONAL_TYPES, STYLE_KEYS, STYLE_KINDS

USAGE = """\
usage: gitgaterules <command>

  check [FILE]                             check rules.toml (or FILE) and list every problem
  show                                     each session's repos, read or write, groups expanded
  grant <folder> read|write <repo|@group>  let a session read or write a repo or a group's repos
  revoke <folder> <repo|@group>            take a grant (or the session's own repo) away
  grant <folder> merge <repo>              let a session merge pull requests in a repo it can write
  revoke <folder> merge <repo>             stop that, and leave its other grants alone
  no-ci <repo> on|off                      let pull requests there merge without any checks
  commit-style <repo|@group> <style|none>  set the style a repo's (or each group repo's) commits and titles follow
  style list                               the built-in styles and [commit_styles], and the repos naming each
  style show <style>                       one style's settings
  style add <name> [--from <style>]        make a style: a copy of <style>, or the conventional types alone
  style set <name> <key> <value>...        change a setting (lists take several values; see style show)
  style unset <name> <key>                 drop a setting back to its default
  style remove <name>                      remove a style no repo names
  add-session <folder> [--repo <repo>]     make a project folder a session, with its own repo
  remove-session <folder>                  remove a session
  swap-repo <folder> <repo>                give a session another own repo, keeping its grants
  group <name> add|remove <repo|@group>    change a group, making it if new and deleting it once empty
  group <name> remove                      delete an empty group
  migrate [--write [--yes-pairings <folder>=<repo> ...]]
                                           turn a v1 file into sessions; --write asks, then writes

A session is a project folder: a conversation started in it, or below it, reaches the session's
own repo (write), its grants, and no other repo. Every edit is checked as the gate checks the
file, keeps the old file as rules.toml.bak-<time>, and prints the change.
"""
HEADER_RE = re.compile(r"\s*\[(?!\[)(.*)\]\s*(?:#.*)?")
KEY_RE = re.compile(
    r"""\s*((?:[A-Za-z0-9_-]+|"(?:[^"\\]|\\.)*"|'[^']*')(?:\s*\.\s*(?:[A-Za-z0-9_-]+|"(?:[^"\\]|\\.)*"|'[^']*'))*)\s*="""
)


MAX_LINE = 2000  # characters of one printed line
MAX_VALUE = 300  # characters of a URL or git's stderr in a message


def shown(value: object, limit: int = MAX_LINE) -> str:
    """One value from a file, git or the command line (a folder, a URL, git's stderr) as one line:
    whatever is not printable (control characters, newlines and CRs, escape sequences, bidi and
    zero-width marks) as an escape, the rule scripts/audit_report.py uses, at most `limit` characters.

    Remote URLs, git's stderr, folder names and the rules file can all hold text an agent wrote, so
    each such value goes through here before it is put into a message: then no value can start a
    line of its own, such as a made-up "OK".
    """
    text = "".join(c if c.isprintable() else _escape(c) for c in str(value))
    return text if len(text) <= limit else text[:limit] + "…"


def clean(text: str) -> str:
    """A whole message, built from gitgaterules' own wording around `shown` values, as printed:
    its lines kept, anything else not printable escaped. Every line gitgaterules prints goes through."""
    return "\n".join(shown(line) for line in text.split("\n"))


def _escape(c: str) -> str:
    n = ord(c)
    return f"\\x{n:02x}" if n < 0x100 else f"\\u{n:04x}" if n < 0x10000 else f"\\U{n:08x}"


def rules_path() -> Path:
    return config_dir() / "rules.toml"


def _keys(toml: str) -> tuple[str, ...] | None:
    """The key path a header or key line names, read by tomllib itself."""
    try:
        node = tomllib.loads(toml)
    except tomllib.TOMLDecodeError:
        return None
    keys = []
    while isinstance(node, dict) and len(node) == 1:
        key, node = next(iter(node.items()))
        keys.append(key)
    return tuple(keys)


def line_of(text: str, where: tuple[str, ...]) -> int | None:
    """The line that best matches `where`: the header or key line naming most of it."""
    if not where:
        return None
    table: tuple[str, ...] = ()
    best, best_len = None, 0
    for n, line in enumerate(text.splitlines(), 1):
        if m := HEADER_RE.fullmatch(line):
            keys = _keys(f"[{m[1]}]")
            if keys is None:
                continue
            table = keys
        elif m := KEY_RE.match(line):
            inner = _keys(f"{m[1]} = 0")
            if inner is None:
                continue
            keys = table + inner
        else:
            continue
        if keys == where[: len(keys)] and len(keys) > best_len:
            best, best_len = n, len(keys)
    return best


def _say_problems(checked: Checked, text: str, say) -> None:
    for kind, found in (("error", checked.problems), ("warning", checked.warnings)):
        for p in found:
            n = line_of(text, p.where)
            say(f"{kind}: {f'line {n}: ' if n else ''}{shown(p.text)}")


def _read(path: Path, say) -> str | None:
    try:
        return path.read_text()
    except FileNotFoundError:
        say(f"No rules file at {shown(path)}.")
    except (OSError, UnicodeDecodeError) as e:
        say(f"Cannot read {shown(path)}: {shown(e)}.")
    return None


def _load(path: Path, say) -> tuple[str, Checked] | None:
    text = _read(path, say)
    if text is None:
        return None
    return text, check_rules(text, config_dir())


def _reached(rules: Rules) -> set[str]:
    return {name for s in rules.sessions for name in s.access}


def cmd_check(args: list[str], say) -> int:
    if len(args) > 1:
        say(USAGE, end="")
        return 2
    loaded = _load(Path(args[0]) if args else rules_path(), say)
    if loaded is None:
        return 1
    text, checked = loaded
    _say_problems(checked, text, say)
    if checked.problems:
        say(f"{len(checked.problems)} problem(s): while rules.toml has any, the gate refuses every call.")
        return 1
    rules = checked.rules
    if rules.version == 1:
        say(f"OK: v1 file, {len(rules.workspaces)} workspaces, {len(rules.repos)} repos")
    else:
        say(f"OK: {len(rules.sessions)} sessions, {len(_reached(rules))} repos")
    return 0


VIA = {"repo": "own repo"}


def cmd_show(args: list[str], say) -> int:
    if args:
        say(USAGE, end="")
        return 2
    loaded = _load(rules_path(), say)
    if loaded is None:
        return 1
    text, checked = loaded
    if checked.problems:
        _say_problems(checked, text, say)
        return 1
    rules = checked.rules
    if rules.version == 1:
        say("v1 rules, not scoped: every conversation reaches all of these.")
        say("workspaces:")
        for w in rules.workspaces:
            say(f"  {shown(w)}")
        say("repos:")
        for name, repo in sorted(rules.repos.items()):
            say(f"  {repo.access:<5}  {name}")
        return 0
    blocks = []
    for s in sorted(rules.sessions, key=lambda s: str(s.folder)):
        lines = [shown(s.folder)]
        width = max((len(n) for n in s.names.values()), default=0)
        for key in sorted(s.access, key=lambda k: (s.access[k] != "write", k)):
            via = ", ".join([*(VIA.get(v, v) for v in s.via[key]), *(["merge"] if s.may_merge(key) else [])])
            lines.append(f"  {s.access[key]:<5}  {s.names[key]:<{width}}  {shown(via)}")
        if len(lines) == 1:
            lines.append("  (no repos)")
        blocks.append("\n".join(lines))
    say("\n\n".join(blocks) if blocks else "(no sessions)")
    no_ci = [w for w in checked.warnings if w.text.startswith(NO_CI)]
    if no_ci:
        say()
        _say_problems(Checked(None, [], no_ci), text, say)
    return 0


# --- writing -----------------------------------------------------------------------------------

HEADER = """\
# Managed by gitgaterules, which rewrites this file in one fixed order and keeps no comments.
# Change it with gitgaterules (gitgaterules --help), or by hand and then run gitgaterules check.
"""
INLINE = 100  # a list longer than this on one line gets one entry per line
TABLE_ORDER = ("groups", "sessions", "repos", "commit_styles")
KEY_ORDER = {"sessions": SESSION_KEYS, "repos": OPTION_KEYS, "commit_styles": STYLE_KEYS}
# A session's lists, left out when empty: a file with no merge entry must load on releases without merging.
GRANTS = ("read", "write", "merge")


class EditError(Exception):
    """An edit that cannot be made; the message says why, and nothing is written."""


def _sort_key(entry: object) -> tuple:
    return (str(entry).casefold(), str(entry))


def _repo_entry(entry: str) -> str:
    return entry if entry.startswith("@") else entry.lower()


def _pattern(entry: str) -> str:
    try:
        return canonical_pattern(entry)
    except Refused:
        return entry  # kept as written, for the check to refuse


def _sameness(table: str, key: str):
    """How the gate compares this list's entries: dedup must never merge two it tells apart.
    Repo names ignore case; handover paths are compared in canonical form; anything else
    (protected_branches is matched case-sensitively) only when identical."""
    if table == "groups" or (table == "sessions" and key in GRANTS):
        return _repo_entry
    if table == "repos" and key == "handover_paths":
        return _pattern
    return str


def _items(value: list, same, where: str) -> list[str]:
    if not all(isinstance(v, str) for v in value):
        return [_value(v, same, where) for v in value]
    seen: dict[str, str] = {}
    for v in sorted(value, key=_sort_key):
        seen.setdefault(same(v), v)
    return [toml_string(v) for v in seen.values()]


def _value(value: object, same, where: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return toml_string(value)
    if isinstance(value, list):
        return "[" + ", ".join(_items(value, same, where)) + "]"
    raise EditError(f"gitgaterules cannot rewrite {where} = {value!r}; fix it by hand, then run gitgaterules check.")


def _line(table: str, key: str, value: object, where: str) -> str:
    same = _sameness(table, key)
    text = f"{toml_key(key)} = {_value(value, same, where)}"
    if len(text) <= INLINE or not isinstance(value, list) or not value:
        return text
    return f"{toml_key(key)} = [\n" + "".join(f"    {v},\n" for v in _items(value, same, where)) + "]"


def _entries_of(table: str, entries: dict, order: tuple[str, ...], where: str) -> list[str]:
    rank = {k: i for i, k in enumerate(order)}
    lines = []
    for key in sorted(entries, key=lambda k: (rank.get(k, len(rank)), k)):
        value = entries[key]
        if isinstance(value, dict):
            raise EditError(f"gitgaterules cannot rewrite the table {where}.{key}; fix it by hand.")
        if isinstance(value, list) and not value and key in GRANTS:
            continue
        lines.append(_line(table, key, value, f"{where}.{key}"))
    return lines


def render(data: dict) -> str:
    """The canonical text of a v2 rules file: fixed order, sorted lists, no comments."""
    out = [HEADER]
    scalars = [k for k in data if not isinstance(data[k], dict)]
    if scalars:
        out.append("\n".join(_entries_of("", {k: data[k] for k in scalars}, SETTINGS, "top level")) + "\n")
    rank = {k: i for i, k in enumerate(TABLE_ORDER)}
    for name in sorted((k for k in data if isinstance(data[k], dict)), key=lambda k: (rank.get(k, len(rank)), k)):
        table = data[name]
        if name in ("sessions", "repos", "commit_styles"):
            if not table and name == "sessions":
                out.append("[sessions]\n")  # an empty [sessions] still makes the file v2: nothing is reachable
            for key in sorted(table, key=_sort_key):
                entry = table[key]
                if not isinstance(entry, dict):
                    raise EditError(f"gitgaterules cannot rewrite {label(name, key)} = {entry!r}; fix it by hand.")
                body = _entries_of(name, entry, KEY_ORDER[name], label(name, key))
                out.append("\n".join([label(name, key), *body]) + "\n")
        elif table:
            out.append("\n".join([label(name), *_entries_of(name, table, (), label(name))]) + "\n")
    return "\n".join(out)


def _stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%S")


def _write_new(path: Path, data: bytes) -> None:
    """A new file (0600) holding `data`, on disk before this returns."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def _backup(path: Path, data: bytes) -> Path:
    base = f"{path.name}.bak-{_stamp()}"
    name, n = base, 0
    while os.path.lexists(path.with_name(name)):
        n += 1
        name = f"{base}.{n}"
    _write_new(path.with_name(name), data)
    return path.with_name(name)


def _replace(path: Path, text: str) -> None:
    """Write `text` over `path` atomically: a temp file beside it, fsynced, renamed over it."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.new")
    try:
        _write_new(tmp, text.encode())
        os.rename(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def save(path: Path, old: bytes | None, new: str, say) -> tuple[int, Checked | None]:
    """Validate `new` as the gate would, keep a backup of `old`, write `new` and show the diff."""
    old_text = old.decode() if old is not None else ""
    if old_text == new:
        say(f"No change: {shown(path)} already says so.")
        return 0, None
    checked = check_rules(new, config_dir())
    if checked.problems:
        _say_problems(Checked(None, checked.problems, []), new, say)
        say(f"Not written: the result would not load, so {shown(path)} is unchanged.")
        return 1, None
    target = path.resolve()  # a symlinked rules.toml (dotfiles) is written through, not replaced
    now = target.read_bytes() if target.exists() else None
    if now != old:
        say(f"Not written: {shown(path)} changed while gitgaterules was editing it; run the command again.")
        return 1, None
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = _backup(target, old) if old is not None else None
    _replace(target, new)
    diff = difflib.unified_diff(
        old_text.splitlines(keepends=True), new.splitlines(keepends=True), f"{shown(path)} (before)", shown(path)
    )
    say("".join(diff), end="")
    if backup:
        say(f"Backup of the old file: {shown(backup)}")
    _say_problems(Checked(None, [], checked.warnings), new, say)
    say(f"Wrote {shown(path)}.")
    return 0, checked


def _merging(checked: Checked | None) -> set[tuple[str, str]]:
    """Every (folder, repo) where a session may merge."""
    sessions = checked.rules.sessions if checked and checked.rules else ()
    return {(str(s.folder), repo) for s in sessions for repo in s.merge if s.may_merge(repo)}


def _edit(say, change, *, merging: bool = False) -> tuple[int, Checked | None]:
    """Apply `change` to the parsed v2 file (a missing file starts empty) and save the result.
    The current file need not be valid, so an edit can mend it; the result must be. An edit that is
    not about `merging` says so when it brings a leftover merge entry back to life."""
    path = rules_path()
    try:
        old = path.read_bytes()
    except FileNotFoundError:
        old = None
    try:
        data = tomllib.loads(old.decode()) if old is not None else {}
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        say(f"{shown(path)} cannot be read as TOML ({shown(e)}); fix it by hand, then run gitgaterules check.")
        return 1, None
    if old is not None and "sessions" not in data:
        say(f"{shown(path)} is a v1 file; gitgaterules edits v2 files. Run gitgaterules migrate first.")
        return 1, None
    data.setdefault("sessions", {})
    try:
        note = change(data)
        new = render(data)
    except EditError as e:
        say(str(e))
        return 1, None
    if note:
        say(note)
    code, checked = save(path, old, new, say)
    if checked and not merging:
        before = _merging(check_rules(old.decode(), config_dir()) if old is not None else None)
        for folder, repo in sorted(_merging(checked) - before):
            say(f"Note: merging is on again for {shown(folder)} in {shown(repo)}: it still had a merge entry.")
    return code, checked


def _same_folder(a: str, b: str) -> bool:
    norm = os.path.normpath
    return a == b or norm(os.path.abspath(a)) == norm(os.path.abspath(b)) or Path(a).resolve() == Path(b).resolve()


def _session(data: dict, folder: str) -> tuple[str, dict]:
    sessions = data["sessions"]
    if not isinstance(sessions, dict):
        raise EditError("sessions is not a table; fix it by hand, then run gitgaterules check.")
    for key, entry in sessions.items():
        if _same_folder(key, folder):
            if not isinstance(entry, dict):
                raise EditError(f"{label('sessions', key)} is not a table; fix it by hand.")
            return key, entry
    raise EditError(
        f"No session for {shown(folder)}. Add it first: gitgaterules add-session {shown(folder)} --repo <owner/name>"
    )


def _target(target: str) -> str:
    if target.startswith("@") or valid_repo(target):
        return target
    raise EditError(f"{target!r} is neither an owner/name repo nor an @group.")


def _drop(entries: object, target: str) -> bool:
    """Remove `target` (repo names ignore case) from a list in place; True if it was there."""
    if not isinstance(entries, list):
        return False
    same = [e for e in entries if isinstance(e, str) and _same_entry(e, target)]
    for e in same:
        entries.remove(e)
    return bool(same)


def _same_entry(a: str, b: str) -> bool:
    return a == b if a.startswith("@") or b.startswith("@") else a.lower() == b.lower()


def _usage(say) -> int:
    say(USAGE, end="")
    return 2


def _repo(target: str) -> str:
    if not valid_repo(target):
        raise EditError(f"{target!r} is not an owner/name repo; merging is set for one repo at a time.")
    return target


def _grant_merge(folder: str, target: str, say) -> int:
    def change(data: dict) -> str:
        key, entry = _session(data, folder)
        entries = entry.setdefault("merge", [])
        if not isinstance(entries, list):
            raise EditError(f"{label('sessions', key)} merge is not a list; fix it by hand.")
        if not any(isinstance(e, str) and _same_entry(e, _repo(target)) for e in entries):
            entries.append(_repo(target))
        return ""

    return _edit(say, change, merging=True)[0]


def _revoke_merge(folder: str, target: str, say) -> int:
    def change(data: dict) -> str:
        key, entry = _session(data, folder)
        if not _drop(entry.get("merge"), target):
            raise EditError(f"Merging in {shown(target)} is not granted to {shown(key)}.")
        return ""

    return _edit(say, change, merging=True)[0]


def cmd_no_ci(args: list[str], say) -> int:
    if len(args) != 2 or args[1] not in ("on", "off"):
        return _usage(say)
    target, state = args

    def change(data: dict) -> str:
        repos = data.setdefault("repos", {})
        if not isinstance(repos, dict):
            raise EditError("repos is not a table; fix it by hand, then run gitgaterules check.")
        name = next((n for n in repos if n.lower() == _repo(target).lower()), target)
        options = repos.setdefault(name, {})
        if not isinstance(options, dict):
            raise EditError(f"{label('repos', name)} is not a table; fix it by hand.")
        if state == "on":
            options["no_ci"] = True
        else:
            options.pop("no_ci", None)
            if not options:
                del repos[name]
        return ""

    return _edit(say, change)[0]


def _group_repos(data: dict, target: str) -> tuple[str, ...]:
    """The repos of the group `target` names (@name), nested groups expanded, as [groups] spells them."""
    table = data.get("groups", {})
    problems: list = []
    groups = parse_groups(table if isinstance(table, dict) else {}, problems)
    if problems:
        raise EditError(f"[groups] has problems ({shown(problems[0].text)}); run gitgaterules check.")
    if target[1:] not in groups:
        raise EditError(f"{shown(target)} names no group in [groups].")
    if not groups[target[1:]]:
        raise EditError(f"{shown(target)} holds no repos.")
    return groups[target[1:]]


def cmd_commit_style(args: list[str], say) -> int:
    if len(args) != 2:
        return _usage(say)
    target, style = args

    def change(data: dict) -> str:
        repos = data.setdefault("repos", {})
        if not isinstance(repos, dict):
            raise EditError("repos is not a table; fix it by hand, then run gitgaterules check.")
        names = _group_repos(data, target) if target.startswith("@") else (_repo(target),)
        for repo in names:
            name = next((n for n in repos if n.lower() == repo.lower()), repo)
            options = repos.setdefault(name, {})
            if not isinstance(options, dict):
                raise EditError(f"{label('repos', name)} is not a table; fix it by hand.")
            if style == "none":
                options.pop("commit_style", None)
                if not options:
                    del repos[name]
            else:
                options["commit_style"] = style
        if not target.startswith("@"):
            return ""
        listed = f"{len(names)} repos of {shown(target)}: {', '.join(shown(n) for n in names)}."
        if style == "none":
            return f"Clearing the style of {listed}"
        return f"Setting {listed} A repo added to the group later needs this command again."

    return _edit(say, change)[0]


# --- style ---------------------------------------------------------------------------------------

STYLE_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")


def _file_styles(data: dict) -> dict:
    table = data.setdefault("commit_styles", {})
    if not isinstance(table, dict):
        raise EditError("commit_styles is not a table; fix it by hand, then run gitgaterules check.")
    return table


def _naming(data: dict, style: str) -> list[str]:
    """The repos in [repos] whose commit_style is `style`."""
    repos = data.get("repos", {})
    if not isinstance(repos, dict):
        return []
    return sorted(n for n, o in repos.items() if isinstance(o, dict) and o.get("commit_style") == style)


def _own_style(data: dict, name: str) -> dict:
    """The [commit_styles] table `name`, or EditError saying why it cannot be edited."""
    table = _file_styles(data).get(name)
    if isinstance(table, dict):
        return table
    if table is not None:
        raise EditError(f"{label('commit_styles', name)} is not a table; fix it by hand.")
    if name in BUILT_IN_TABLES:
        raise EditError(
            f"{shown(name)} is built in and cannot be changed. Copy it and change the copy: "
            f"gitgaterules style add <new name> --from {shown(name)}"
        )
    raise EditError(f"No style {shown(name)}; gitgaterules style list names them.")


def _style_value(key: str, values: list[str]) -> object:
    """A setting's value from the command line, in the form the rules file holds it."""
    kind = STYLE_KINDS[key]
    if kind == "list":
        return [v for value in values for v in value.split(",") if v]
    if len(values) != 1:
        raise EditError(f"{key} takes one value.")
    value = values[0]
    if kind == "flag":
        if value not in ("true", "false"):
            raise EditError(f"{key} takes true or false.")
        return value == "true"
    if kind == "number":
        if not value.isdigit():
            raise EditError(f"{key} takes a whole number.")
        return int(value)
    return value


def _style_list(say) -> int:
    loaded = _load(rules_path(), say)
    if loaded is None:
        return 1
    text, checked = loaded
    if checked.problems:
        _say_problems(checked, text, say)
        return 1
    data = tomllib.loads(text)
    own = data.get("commit_styles", {})
    rows = []
    for name in [*BUILT_IN_TABLES, *sorted(n for n in own if n not in BUILT_IN_TABLES)]:
        if name in own:
            source = "[commit_styles], replaces the built-in" if name in BUILT_IN_TABLES else "[commit_styles]"
        else:
            source = "built in"
        rows.append((name, source, ", ".join(_naming(data, name)) or "-"))
    width = max(len(r[0]) for r in rows)
    middle = max(len(r[1]) for r in rows)
    for name, source, repos in rows:
        say(f"{shown(name):<{width}}  {source:<{middle}}  {shown(repos)}")
    return 0


def _style_show(name: str, say) -> int:
    loaded = _load(rules_path(), say)
    if loaded is None:
        return 1
    text, checked = loaded
    if checked.problems:
        _say_problems(checked, text, say)
        return 1
    own = tomllib.loads(text).get("commit_styles", {})
    if isinstance(own.get(name), dict):
        table, source = own[name], "[commit_styles]"
    elif name in BUILT_IN_TABLES:
        table, source = BUILT_IN_TABLES[name], "built in"
    else:
        say(f"No style {shown(name)}; gitgaterules style list names them.")
        return 1
    say(f"{shown(name)} ({source})")
    try:
        lines = _entries_of("commit_styles", table, STYLE_KEYS, label("commit_styles", name))
    except EditError as e:
        say(str(e))
        return 1
    for line in lines:
        say(line)
    defaults = [k for k in STYLE_KEYS if k not in table]
    if defaults:
        say(f"At their defaults: {', '.join(defaults)}.")
    return 0


def cmd_style(args: list[str], say) -> int:
    action, rest = (args[0], args[1:]) if args else ("", [])
    if action == "list" and not rest:
        return _style_list(say)
    if action == "show" and len(rest) == 1:
        return _style_show(rest[0], say)
    if action == "add" and (len(rest) == 1 or (len(rest) == 3 and rest[1] == "--from")):
        return _style_add(rest[0], rest[2] if len(rest) == 3 else None, say)
    if action == "set" and len(rest) >= 3:
        return _style_set(rest[0], rest[1], rest[2:], say)
    if action == "unset" and len(rest) == 2:
        return _style_unset(rest[0], rest[1], say)
    if action == "remove" and len(rest) == 1:
        return _style_remove(rest[0], say)
    return _usage(say)


def _style_add(name: str, source: str | None, say) -> int:
    def change(data: dict) -> str:
        own = _file_styles(data)
        if not STYLE_NAME_RE.fullmatch(name):
            raise EditError(f"{shown(name)!r} is not a style name: use letters, digits, - and _.")
        if name in own:
            raise EditError(f"{label('commit_styles', name)} already exists; gitgaterules style set changes it.")
        if source is None:
            if name in BUILT_IN_TABLES:
                raise EditError(
                    f"{shown(name)} is built in. To change it for every repo naming it, copy it under its own "
                    f"name: gitgaterules style add {shown(name)} --from {shown(name)}"
                )
            own[name] = {"commit_types": list(CONVENTIONAL_TYPES)}
            return ""
        if isinstance(own.get(source), dict):
            own[name] = copy.deepcopy(own[source])
        elif source in BUILT_IN_TABLES:
            own[name] = copy.deepcopy(BUILT_IN_TABLES[source])
        else:
            raise EditError(f"No style {shown(source)}; gitgaterules style list names them.")
        return ""

    return _edit(say, change)[0]


def _style_set(name: str, key: str, values: list[str], say) -> int:
    def change(data: dict) -> str:
        table = _own_style(data, name)
        if key not in STYLE_KINDS:
            raise EditError(f"A style has no setting {shown(key)}; the settings are: {', '.join(STYLE_KEYS)}.")
        table[key] = _style_value(key, values)
        return ""

    return _edit(say, change)[0]


def _style_unset(name: str, key: str, say) -> int:
    def change(data: dict) -> str:
        table = _own_style(data, name)
        if key == "commit_types":
            raise EditError(f"A style needs commit_types; gitgaterules style set {shown(name)} commit_types ...")
        if key not in table:
            raise EditError(f"{label('commit_styles', name)} does not set {shown(key)}.")
        del table[key]
        return ""

    return _edit(say, change)[0]


def _style_remove(name: str, say) -> int:
    def change(data: dict) -> str:
        _own_style(data, name)
        naming = _naming(data, name)
        if naming and name not in BUILT_IN_TABLES:
            raise EditError(
                f"{label('commit_styles', name)} is named by {', '.join(shown(n) for n in naming)}; give those "
                "another style first (gitgaterules commit-style <repo> <style|none>)."
            )
        del data["commit_styles"][name]
        if not data["commit_styles"]:
            del data["commit_styles"]
        if naming:
            return f"{', '.join(shown(n) for n in naming)} now follows the built-in {shown(name)}."
        return ""

    return _edit(say, change)[0]


def cmd_grant(args: list[str], say) -> int:
    if len(args) != 3 or args[1] not in GRANTS:
        return _usage(say)
    folder, level, target = args
    if level == "merge":
        return _grant_merge(folder, target, say)
    other = "read" if level == "write" else "write"

    def change(data: dict) -> str:
        key, entry = _session(data, folder)
        _target(target)
        moved = _drop(entry.get(other), target)
        if level == "read":
            _drop(entry.get("merge"), target)
        entries = entry.setdefault(level, [])
        if not isinstance(entries, list):
            raise EditError(f"{label('sessions', key)} {level} is not a list; fix it by hand.")
        if not any(isinstance(e, str) and _same_entry(e, target) for e in entries):
            entries.append(target)
        return f"{shown(key)}: {target} moved from {other} to {level}." if moved else ""

    return _edit(say, change)[0]


def cmd_revoke(args: list[str], say) -> int:
    if len(args) == 3 and args[1] == "merge":
        return _revoke_merge(args[0], args[2], say)
    if len(args) != 2:
        return _usage(say)
    folder, target = args
    found: list[str] = []

    def change(data: dict) -> str:
        key, entry = _session(data, folder)
        found.append(key)
        dropped = [level for level in GRANTS if _drop(entry.get(level), target)]
        own = entry.get("repo")
        if isinstance(own, str) and _same_entry(own, target):
            del entry["repo"]
            dropped.append("repo")
        if not dropped:
            raise EditError(
                f"{shown(target)} is not granted to {shown(key)} by name; gitgaterules show lists what reaches what."
            )
        return ""

    code, checked = _edit(say, change)
    if checked and not target.startswith("@"):
        session = next(s for s in checked.rules.sessions if _same_folder(str(s.folder), found[0]))
        if target.lower() in session.access:
            via = ", ".join(session.via[target.lower()])
            say(f"Note: {shown(target)} is still reached through {shown(via)} ({session.access[target.lower()]}).")
    return code


def cmd_add_session(args: list[str], say) -> int:
    if len(args) not in (1, 3) or (len(args) == 3 and args[1] != "--repo"):
        return _usage(say)
    folder = str(Path(args[0]).resolve())

    def change(data: dict) -> str:
        try:
            key, _ = _session(data, args[0])
        except EditError:
            pass
        else:
            raise EditError(f"{shown(key)} is already a session; gitgaterules grant adds to it.")
        data["sessions"][folder] = {"repo": _target(args[2])} if len(args) == 3 else {}
        return f"The session is stored as {shown(folder)}." if folder != args[0] else ""

    return _edit(say, change)[0]


def cmd_swap_repo(args: list[str], say) -> int:
    if len(args) != 2:
        return _usage(say)
    folder, repo = args
    found: list[tuple[str, str | None]] = []

    def change(data: dict) -> str:
        key, entry = _session(data, folder)
        if not valid_repo(repo):
            raise EditError(f"{repo!r} is not an owner/name repo; a session's own repo is one repo, never a group.")
        old = entry.get("repo")
        old = old if isinstance(old, str) and not _same_entry(old, repo) else None
        found.append((key, old))
        if old is not None:
            _drop(entry.get("merge"), old)
        moved = [level for level in ("read", "write") if _drop(entry.get(level), repo)]
        entry["repo"] = repo
        return "\n".join(f"{shown(key)}: {repo} moved from {level} to own repo." for level in moved)

    code, checked = _edit(say, change)
    if checked and found[0][1] is not None:
        key, old = found[0]
        session = next(s for s in checked.rules.sessions if _same_folder(str(s.folder), key))
        if old.lower() in session.access:
            via = ", ".join(session.via[old.lower()])
            say(f"Note: {shown(old)} is still reached through {shown(via)} ({session.access[old.lower()]}).")
    return code


def cmd_remove_session(args: list[str], say) -> int:
    if len(args) != 1:
        return _usage(say)

    def change(data: dict) -> str:
        key, _ = _session(data, args[0])
        del data["sessions"][key]
        return ""

    return _edit(say, change)[0]


def _naming_group(data: dict, name: str) -> list[str]:
    """The sessions (by folder) and groups whose entries name @name."""
    found = []
    sessions = data.get("sessions", {})
    for folder, entry in sessions.items() if isinstance(sessions, dict) else ():
        if isinstance(entry, dict) and any(
            e == f"@{name}" for key in ("repo", *GRANTS) for e in _as_list(entry.get(key))
        ):
            found.append(folder)
    groups = data.get("groups", {})
    for other, entries in groups.items() if isinstance(groups, dict) else ():
        if other != name and f"@{name}" in _as_list(entries):
            found.append(f"@{other}")
    return found


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else [value]


def cmd_group(args: list[str], say) -> int:
    if not (len(args) == 3 and args[1] in ("add", "remove")) and not (len(args) == 2 and args[1] == "remove"):
        return _usage(say)
    name, action, target = args[0], args[1], args[2] if len(args) == 3 else None

    def change(data: dict) -> str:
        groups = data.setdefault("groups", {})
        if not isinstance(groups, dict):
            raise EditError("groups is not a table; fix it by hand, then run gitgaterules check.")
        if target is None:  # remove the group itself, once it holds nothing
            if name not in groups:
                raise EditError(f"[groups] has no {shown(name)}.")
            if groups[name]:
                raise EditError(f"[groups] {shown(name)} still holds repos; remove them first.")
        else:
            _target(target)
        if action == "add":
            entries = groups.setdefault(name, [])
            if not isinstance(entries, list):
                raise EditError(f"[groups] {shown(name)} is not a list; fix it by hand.")
            if not any(isinstance(e, str) and _same_entry(e, target) for e in entries):
                entries.append(target)
            return ""
        if target is not None and not _drop(groups.get(name), target):
            raise EditError(f"{shown(target)} is not in [groups] {shown(name)}.")
        if groups.get(name):
            return ""
        naming = _naming_group(data, name)
        if naming:
            return (
                f"[groups] {shown(name)} is empty; it stays, because these still name @{shown(name)}: "
                f"{', '.join(shown(n) for n in naming)}."
            )
        del groups[name]
        if not groups:
            del data["groups"]
        return f"[groups] {shown(name)} is empty, so it is gone."

    return _edit(say, change)[0]


# --- migrate -----------------------------------------------------------------------------------

GIT = "/usr/bin/git"
GITHUB_URL_RE = re.compile(
    r"(?:git@github\.com:|ssh://git@github\.com(?::22)?/|https://(?:[^@/]+@)?github\.com/|git://github\.com/)"
    r"([^/]+/[^/]+?)(?:\.git)?/?"
)


def shown_url(url: str) -> str:
    """A remote URL fit to print: no user name or password (all before the netloc's last "@"), no
    query and no fragment, escaped and cut by `shown`. scp-like URLs (user@host:path) too. It is
    escaped first: urlsplit would drop a tab, CR or newline unseen, and the escapes keep its shape."""
    url = shown(url, limit=len(url) * 10)
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        parts = None
    if parts and parts.scheme and parts.netloc:
        url = urllib.parse.urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
    else:
        host, colon, path = url.partition(":")
        url = host.rpartition("@")[2] + colon + re.split(r"[?#]", path, maxsplit=1)[0]
    return shown(url, MAX_VALUE)


def origin_repo(folder: Path) -> tuple[str | None, str]:
    """(owner/name, "") for a checkout whose origin is on github.com, else (None, why not).

    Only the checkout's own config is read: no system or global config (where an insteadOf or an
    origin of its own could name another repo), and no walking up into a parent checkout. That
    config is the agent's to change, so the answer is a suggestion, never a pairing by itself.
    """
    if not os.path.lexists(folder / ".git"):
        return None, "is not a git checkout (it has no .git)"
    env = {
        "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CEILING_DIRECTORIES": str(folder.parent),
        "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
    }  # fmt: skip
    try:
        proc = subprocess.run(
            [GIT, "-C", str(folder), "config", "--get", "remote.origin.url"],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"could not be read by git ({shown(e, MAX_VALUE)})"
    if proc.returncode == 1:
        return None, "has no origin remote"
    if proc.returncode != 0:
        # Decoded here, not in text mode, which would turn a stray \r into a line break unseen.
        return None, f"could not be read by git ({shown(proc.stderr.decode(errors='replace').strip(), MAX_VALUE)})"
    url = proc.stdout.decode(errors="replace").strip()
    m = GITHUB_URL_RE.fullmatch(url)
    if not m or not valid_repo(m[1]):
        return None, f"has origin {shown_url(url)}, which is not a github.com repository"
    return m[1], ""


def _git_dir_outside(folder: Path) -> str | None:
    """Why the folder's .git leads outside it, if it does: then its config is another folder's."""
    dot = folder / ".git"
    if dot.is_symlink():
        target = dot.resolve()
        return (
            None if target.is_relative_to(folder) else f"its .git is a symlink to {shown(target)}, outside the folder"
        )
    if dot.is_file():
        try:
            first = dot.read_text(errors="replace").partition("\n")[0]
        except OSError:
            return "its .git is a file that cannot be read"
        target = (folder / first.removeprefix("gitdir:").strip()).resolve()
        if not first.startswith("gitdir:") or not target.is_relative_to(folder):
            return f"its .git is a gitfile pointing to {shown(target)}, outside the folder (a worktree or submodule)"
    return None


@dataclass
class Pairing:
    """A folder whose origin suggests it is a v1 write repo's own session; the user decides."""

    folder: str
    repo: str
    flags: list[str] = field(default_factory=list)  # each one means the repo's name must be typed
    warnings: list[str] = field(default_factory=list)


def migrate(data: dict, decide) -> tuple[dict, list[str]]:
    """A v2 version of a valid v1 file, and every judgement made on the way, in plain words.

    Each folder whose origin is a v1 write repo is a proposed pairing, and `decide(pairing)` says
    whether to make it: only then does the session get that repo as its own.
    """
    notes: list[str] = []
    access: dict[str, str] = {}
    names: dict[str, str] = {}
    options: dict[str, dict] = {}
    for name, entry in data.get("repos", {}).items():
        level = entry if isinstance(entry, str) else entry["access"]
        access[name.lower()], names[name.lower()] = level, name
        kept = {k: v for k, v in entry.items() if k != "access"} if isinstance(entry, dict) else {}
        if kept:
            options[name] = kept
    reads = sorted((n for n, level in access.items() if level == "read"), key=_sort_key)
    new: dict = {k: v for k, v in data.items() if k in SETTINGS}
    if reads:
        new["groups"] = {"reads": [names[n] for n in reads]}
        notes.append(
            f"Group reads holds the {len(reads)} read-only repo(s) of [repos]; every session reads it, "
            "as every conversation can today."
        )
    sessions: dict[str, dict] = {}
    pairings: list[Pairing] = []
    for w in data.get("workspaces", []):
        folder = Path(w).resolve()
        key = str(folder)
        if key in sessions:
            notes.append(f"{shown(w)}: the same folder as an earlier workspace, {shown(key)}; one session.")
            continue
        if not folder.is_dir():
            notes.append(f"{shown(w)}: left out: the folder does not exist, and a session's folder must.")
            continue
        sessions[key] = {"read": ["@reads"]} if reads else {}
        repo, why = origin_repo(folder)
        level = access.get(repo.lower()) if repo else None
        if repo is None:
            notes.append(f"{shown(key)}: {why}, so the session has no repo of its own; it gets the reads only.")
        elif level == "write":
            pairing = Pairing(key, repo)
            if outside := _git_dir_outside(folder):
                pairing.flags.append(outside)
            if folder.name.lower() != repo.partition("/")[2].lower():
                pairing.warnings.append(f"the folder is named {shown(folder.name)}, the repo {repo}")
            pairings.append(pairing)
        elif level == "read":
            notes.append(
                f"{shown(key)}: its origin is {repo}, read-only in [repos]: kept read-only (through @reads), not "
                f"made the session's own repo. To let it write: gitgaterules grant {shown(key)} write {repo}"
            )
        else:
            notes.append(
                f"{shown(key)}: its origin is {repo}, which is not in [repos]: left out, as no conversation can "
                f"reach it today. To make it the session's: gitgaterules grant {shown(key)} write {repo}"
            )
    claims: dict[str, int] = {}
    for p in pairings:
        claims[p.repo.lower()] = claims.get(p.repo.lower(), 0) + 1
    owned: set[str] = set()
    for p in pairings:
        if claims[p.repo.lower()] > 1:
            p.flags.append(f"{p.repo} is claimed by more than one folder")
        said = "; ".join(p.flags + p.warnings)
        proposal = f"{shown(p.folder)}: its origin is {p.repo}, write in [repos]: proposed as the session's own repo"
        if decide(p):
            sessions[p.folder]["repo"] = p.repo
            owned.add(p.repo.lower())
            notes.append(f"{proposal}{f' ({said})' if said else ''}; paired.")
        else:
            notes.append(
                f"{proposal}{f' ({said})' if said else ''}; not paired, so the session has no repo of its own. "
                f"To pair it later: gitgaterules grant {shown(p.folder)} write {p.repo}"
            )
    new["sessions"] = sessions
    if not sessions:
        notes.append("No workspace became a session, so the gate will refuse every call until one is added.")
    for name, level in sorted(access.items()):
        if level == "write" and name not in owned:
            notes.append(
                f"{names[name]}: write in [repos] but paired with no workspace, so no session gets it; left out. "
                f"To give it to a session: gitgaterules grant <folder> write {names[name]}"
            )
    if options:
        new["repos"] = options
        notes.append(f"[repos] keeps handover_paths and push_deploys for {', '.join(sorted(options, key=_sort_key))}.")
    notes.append(
        "Each session now exchanges bundles, body files and downloads inside its own folder only, and reaches "
        "only its own repo and its grants."
    )
    return new, notes


def _ask(stdin, say):
    """Ask about each pairing on the terminal; no is the default, and a flagged one needs its repo typed."""

    def decide(p: Pairing) -> bool:
        say(f"\n{shown(p.folder)}: its origin says {p.repo}.")
        say("A session's own repo can be written by every conversation started in its folder.")
        for w in p.warnings:
            say(f"Warning: {w}.")
        if p.flags:
            say(f"Flagged: {'; '.join(p.flags)}.")
            say(f"Type {p.repo} to pair them anyway, or press Enter to leave the session without a repo: ", end="")
            return stdin.readline().strip().lower() == p.repo.lower()
        say(f"Make {p.repo} the own repo (write) of {shown(p.folder)}? [y/N] ", end="")
        return stdin.readline().strip().lower() in ("y", "yes")

    return decide


def _named(pairs: list[str], proposed: list[Pairing], say):
    """`decide` for --yes-pairings: exactly the folder=repo pairs named, each one a proposed pairing."""
    chosen = []
    for pair in pairs:
        folder, eq, repo = pair.rpartition("=")
        match = [p for p in proposed if eq and _same_folder(p.folder, folder) and p.repo.lower() == repo.lower()]
        if not match:
            say(f"{shown(pair)} is not a proposed pairing; gitgaterules migrate lists them. Nothing written.")
            return None
        chosen += match
    return lambda p: p in chosen


def cmd_migrate(args: list[str], say, stdin) -> int:
    write = args[:1] == ["--write"]
    pairs = args[2:] if args[1:2] == ["--yes-pairings"] else None
    if args not in ([], ["--write"]) and not (write and pairs is not None):
        return _usage(say)
    path = rules_path()
    loaded = _load(path, say)
    if loaded is None:
        return 1
    text, checked = loaded
    if checked.problems:
        _say_problems(checked, text, say)
        say("Fix these in the v1 file first; nothing was migrated.")
        return 1
    if checked.rules.version == 2:
        say(f"{shown(path)} is already a v2 file (it has [sessions]); nothing to migrate.")
        return 0
    data = tomllib.loads(text)
    proposed: list[Pairing] = []
    migrate(data, lambda p: proposed.append(p) or True)
    if not write:
        new_data, notes = migrate(data, lambda p: True)
        new = render(new_data)
        say(new, end="")
        say("\nJudgements:")
        for note in notes:
            say(f"- {note}")
        result = check_rules(new, config_dir())
        _say_problems(result, new, say)
        if proposed:
            say("\nThis shows every proposed pairing made; with --write each is asked one by one, no by default.")
        say(f"\nNothing written. To write it, keeping {shown(path.name)} as a backup: gitgaterules migrate --write")
        return 1 if result.problems else 0
    if pairs is not None:
        decide = _named(pairs, proposed, say)
        if decide is None:
            return 1
    elif proposed and not stdin.isatty():
        named = " ".join(f"{shown(p.folder)}={p.repo}" for p in proposed)
        say("Not written: each folder-to-repo pairing needs your yes, and there is no terminal to ask on.")
        say("Run it in a terminal, or name the pairings you confirm:\n")
        say(f"gitgaterules migrate --write --yes-pairings {named}")
        return 1
    else:
        decide = _ask(stdin, say)
    new_data, notes = migrate(data, decide)
    say("\nJudgements:")
    for note in notes:
        say(f"- {note}")
    return save(path, text.encode(), render(new_data), say)[0]


COMMANDS = {
    "check": cmd_check,
    "show": cmd_show,
    "grant": cmd_grant,
    "revoke": cmd_revoke,
    "add-session": cmd_add_session,
    "remove-session": cmd_remove_session,
    "swap-repo": cmd_swap_repo,
    "group": cmd_group,
    "no-ci": cmd_no_ci,
    "commit-style": cmd_commit_style,
    "style": cmd_style,
}


def main(argv: list[str], *, stdout=sys.stdout, stdin=sys.stdin) -> int:
    def say(text: str = "", end: str = "\n") -> None:
        stdout.write(clean(text) + end)
        stdout.flush()

    if not argv:
        say(USAGE, end="")
        return 2
    if argv[0] in ("-h", "--help", "help"):
        say(USAGE, end="")
        return 0
    if argv[0] == "migrate":
        return cmd_migrate(argv[1:], say, stdin)
    command = COMMANDS.get(argv[0])
    if command is None:
        say(USAGE, end="")
        return 2
    return command(argv[1:], say)
