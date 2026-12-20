"""Rules and token, read from ~/.config/git-gate on every call.

A rules file with a [sessions] table is v2: a session is a project folder, and a call from a
conversation running there reaches that session's own repo and the repos the user grants it, and
exchanges files only inside that folder. A file without [sessions] is v1, where every conversation
reaches every repo in [repos] and every workspace.
"""

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

from git_gate import Refused
from git_gate.style import BUILT_IN, CommitStyle, parse_style

# Identifier patterns are always used with fullmatch: match with "$" accepts a trailing newline.
REPO_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
GROUP_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
ACCESS_LEVELS = ("read", "write")
REPO_KEYS = ("access", "handover_paths", "push_deploys")
OPTION_KEYS = ("handover_paths", "push_deploys", "no_ci", "commit_style")
SESSION_KEYS = ("repo", "read", "write", "merge")
NO_CI = "no CI on this repo"
SETTINGS = ("protected_branches", "git_timeout_seconds", "gh_timeout_seconds", "ai_attribution")
TOP_KEYS = ("workspaces", "protected_branches", "repos", "git_timeout_seconds", "gh_timeout_seconds")
TOP_KEYS_V2 = (*SETTINGS, "groups", "sessions", "repos", "commit_styles")
AI_ATTRIBUTION = ("allow", "refuse")
MAX_TIMEOUT = 86400
OFF_SWITCH_MESSAGE = "git-gate is switched off: remove ~/.config/git-gate/disabled to turn it back on."


def canonical_pattern(pattern: str) -> str:
    """The one form a handover pattern is matched in: case-folded, anchored at the repository root.

    Empty and "." segments are dropped (so a leading "/", "./" or "//" is harmless), and so are
    trailing "**" segments, since a pattern covers everything below what it names anyway. What is
    left empty means everything, stored as "**". Anything that could silently match less than it
    reads as is refused: "..", a backslash, "**" glued to other characters, unprintable text.
    """
    if not isinstance(pattern, str) or not pattern:
        raise Refused(f"handover pattern {pattern!r} is empty.")
    if not pattern.isprintable():
        raise Refused(f"handover pattern {pattern!r} has unprintable characters.")
    if "\\" in pattern:
        raise Refused(f"handover pattern {pattern!r} has a backslash; separate directories with /.")
    parts = pattern.casefold().split("/")
    if ".." in parts:
        raise Refused(f"handover pattern {pattern!r} has a '..' segment.")
    if any("**" in part and part != "**" for part in parts):
        raise Refused(f"handover pattern {pattern!r} has '**' inside a segment; use it as a whole segment.")
    parts = [part for part in parts if part not in ("", ".")]
    while parts and parts[-1] == "**":
        parts.pop()
    return "/".join(parts) or "**"


DEFAULT_HANDOVER_PATHS = tuple(
    canonical_pattern(p)
    for p in (
        ".github/workflows/**", ".githooks/**", ".pre-commit-config.yaml", ".claude/**", ".mcp.json",
        ".vscode/**", ".idea/**", ".envrc", ".devcontainer/**",
        ".agents/**", ".agent/**", "_agents/**", "_agent/**", ".gemini/**",
    )
)  # fmt: skip


def config_dir() -> Path:
    return Path(os.environ.get("GIT_GATE_CONFIG_DIR", Path.home() / ".config/git-gate"))


def state_dir() -> Path:
    return Path(os.environ.get("GIT_GATE_STATE_DIR", Path.home() / ".local/state/git-gate"))


def valid_repo(name: object) -> bool:
    return isinstance(name, str) and bool(REPO_RE.fullmatch(name)) and not name.endswith(".git") and ".." not in name


def toml_string(text: str) -> str:
    """`text` as a TOML basic string: quotes and backslashes escaped, and whatever is not printable
    (control characters, bidi and zero-width marks) as \\uXXXX, so the file shows all it holds."""
    out = []
    for c in text:
        if c in '"\\':
            out.append("\\" + c)
        elif not c.isprintable():
            out.append(f"\\u{ord(c):04x}" if ord(c) < 0x10000 else f"\\U{ord(c):08x}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else toml_string(key)


def label(*keys: str) -> str:
    """How a problem names the table it is in, as the file spells its header: [sessions."/home/me/app"]."""
    return "[" + ".".join(toml_key(k) for k in keys) + "]"


@dataclass(frozen=True)
class RepoOptions:
    handover_paths: tuple[str, ...] = DEFAULT_HANDOVER_PATHS
    push_deploys: bool = False
    no_ci: bool = False
    commit_style: str | None = None  # the name of a [commit_styles] entry


@dataclass(frozen=True)
class RepoRules:
    access: str  # "read" | "write"
    handover_paths: tuple[str, ...]
    push_deploys: bool
    no_ci: bool = False  # pull requests may merge without checks
    style: CommitStyle | None = None  # the commit style its commits and titles follow


@dataclass(frozen=True)
class Session:
    folder: Path  # resolved
    access: dict[str, str]  # lower-case "owner/name" -> "read" | "write", the strongest of its grants
    via: dict[str, tuple[str, ...]]  # lower-case "owner/name" -> what grants it: "repo", "write", "read @group"
    names: dict[str, str]  # lower-case "owner/name" -> as the file first spells it
    merge: frozenset[str] = frozenset()  # lower-case "owner/name" it may merge in, where it also has write

    def may_merge(self, key: str) -> bool:
        return key in self.merge and self.access.get(key) == "write"


@dataclass(frozen=True)
class Problem:
    """Something wrong with a rules file, or worth a warning. `where` is the TOML key path it is
    about, outermost first, so `gitgaterules check` can find its line."""

    text: str
    where: tuple[str, ...] = ()


@dataclass(frozen=True)
class Rules:
    workspaces: tuple[Path, ...]
    repos: dict[str, RepoRules]  # lower-case "owner/name"; in v2, filled in only by `scoped`
    protected_branches: tuple[str, ...] = ("main", "master")  # fnmatchcase patterns: "*" crosses "/"
    git_timeout: int = 300
    gh_timeout: int = 1800
    forbidden: tuple[Path, ...] = field(default=())
    version: int = 1
    sessions: tuple[Session, ...] = ()
    options: dict[str, RepoOptions] = field(default_factory=dict)  # v2 [repos], lower-case "owner/name"
    session: Session | None = None  # the calling session, once `scoped`
    styles: dict[str, CommitStyle] = field(default_factory=dict)  # v2 [commit_styles], by name
    ai_attribution: str = "allow"  # "refuse" turns away commits and titles that credit an AI

    def repo(self, repo: str, need: str = "read") -> RepoRules:
        """The rules for `repo`; refused when the session has no access to it. `need` is the access
        the calling tool needs, which the refusal's grant command names."""
        if not valid_repo(repo):
            raise Refused(f"'{repo}' is not an owner/name repository.")
        rules = self.repos.get(repo.lower())
        if rules is None:
            if self.version == 2:
                raise Refused(self._denied(repo, "has no access to", need))
            raise Refused(f"{repo} is not on the git-gate repo allowlist (rules.toml [repos]).")
        return rules

    def access(self, repo: str) -> str:
        return self.repo(repo).access

    def require_write(self, repo: str) -> None:
        if self.repo(repo, "write").access != "write":
            if self.version == 2:
                raise Refused(self._denied(repo, "can only read", "write"))
            raise Refused(f"{repo} is read-only in rules.toml; this call needs write access.")

    def may_merge(self, repo: str) -> bool:
        """Whether the calling session may merge pull requests in `repo`; never under v1 rules."""
        return self.session is not None and self.session.may_merge(repo.lower())

    def _denied(self, repo: str, what: str, level: str) -> str:
        if self.session is None:
            return f"{repo}: no git-gate session is in effect, so there is no access to any repo."
        folder = self.session.folder
        return (
            f"This session ({folder}) {what} {repo}: git-gate keeps each session to its own repo and the "
            f"repos the user grants it. Do not work around this. Only the user can grant {level} access, "
            f"from their own terminal:\n\ngitgaterules grant {folder} {level} {repo}"
        )

    def scoped(self, cwd: str | None) -> Rules:
        """The rules for a call from a conversation whose project folder is `cwd`. v1 rules are not
        scoped. v2 rules become those of the session with the longest folder holding `cwd`: its
        repos at its access, and its folder as the only workspace. No such session is refused."""
        if self.version == 1:
            return self
        session = self.session_for(cwd)
        if session is None:
            raise Refused(_no_session(cwd))
        repos = {}
        for name, level in session.access.items():
            opts = self.options.get(name, RepoOptions())
            style = self.styles.get(opts.commit_style) if opts.commit_style else None
            repos[name] = RepoRules(level, opts.handover_paths, opts.push_deploys, opts.no_ci, style)
        return replace(self, workspaces=(session.folder,), repos=repos, session=session)

    def session_for(self, cwd: str | None) -> Session | None:
        if cwd is None or not Path(cwd).is_absolute():
            return None
        # A missing folder (a warning when loaded) holds no conversation's cwd, so it never matches.
        found = [s for s in self.sessions if Path(cwd).is_relative_to(s.folder) and s.folder.is_dir()]
        return max(found, key=lambda s: len(s.folder.parts), default=None)

    def level(self, repo: object) -> str | None:
        """The calling session's access to `repo` for audit.log: "write", "read" or "none"; None
        for v1 rules, or rules not yet scoped, or a call without a repo."""
        if self.session is None or repo is None:
            return None
        rules = self.repos.get(repo.lower()) if isinstance(repo, str) else None
        return rules.access if rules else "none"


def _no_session(cwd: str | None) -> str:
    if cwd is None:
        return (
            "git-gate cannot tell which project folder this conversation runs in (it may have been moved "
            "or deleted), so it has no access to any repo. Do not work around this. Only the user can "
            "grant access, with gitgaterules, from their own terminal."
        )
    return (
        f"This conversation's project folder, {cwd}, is not a git-gate session, so it has no access to "
        "any repo. Do not work around this. Only the user can grant access, from their own terminal:\n\n"
        f"gitgaterules add-session {cwd} --repo <owner/name>"
    )


@dataclass(frozen=True)
class Checked:
    rules: Rules | None  # None when there are problems
    problems: list[Problem]
    warnings: list[Problem]


def _parse_options(entry: dict) -> RepoOptions:
    extra = entry.get("handover_paths", [])
    if not isinstance(extra, list) or not all(isinstance(p, str) for p in extra):
        raise Refused("handover_paths must be a list of path patterns.")
    patterns = tuple(canonical_pattern(p) for p in extra)
    for key in ("push_deploys", "no_ci"):
        if not isinstance(entry.get(key, False), bool):
            raise Refused(f"{key} must be true or false.")
    style = entry.get("commit_style")
    if style is not None and (not isinstance(style, str) or not style):
        raise Refused("commit_style must be a style name.")
    return RepoOptions(
        tuple(dict.fromkeys(DEFAULT_HANDOVER_PATHS + patterns)),
        entry.get("push_deploys", False),
        entry.get("no_ci", False),
        style,
    )


def _parse_repo(name: str, entry: object) -> RepoRules:
    if isinstance(entry, str):
        entry = {"access": entry}
    if not isinstance(entry, dict):
        raise Refused(f"bad repo entry {name!r} = {entry!r}.")
    unknown = sorted(set(entry) - set(REPO_KEYS))
    if unknown:
        raise Refused(f"repo {name!r} has unknown keys {unknown}; allowed: {list(REPO_KEYS)}.")
    if entry.get("access") not in ACCESS_LEVELS:
        raise Refused(f'repo {name!r} needs access = "read" or "write".')
    try:
        opts = _parse_options(entry)
    except Refused as e:
        raise Refused(f"repo {name!r}: {e}") from None
    return RepoRules(entry["access"], opts.handover_paths, opts.push_deploys)


def _strings(data: dict, key: str, default: tuple[str, ...], problems: list[Problem]) -> tuple[str, ...]:
    value = data.get(key, list(default))
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        problems.append(Problem(f"{key} must be a list of non-empty strings, got {value!r}.", (key,)))
        return default
    return tuple(value)


def _timeout(data: dict, key: str, default: int, problems: list[Problem]) -> int:
    value = data.get(key, default)
    if type(value) is not int or not 1 <= value <= MAX_TIMEOUT:
        problems.append(
            Problem(f"{key} must be a whole number of seconds from 1 to {MAX_TIMEOUT}, got {value!r}.", (key,))
        )
        return default
    return value


def _ai_attribution(data: dict, problems: list[Problem]) -> str:
    value = data.get("ai_attribution", "allow")
    if value not in AI_ATTRIBUTION:
        problems.append(Problem(f'ai_attribution must be "allow" or "refuse", got {value!r}.', ("ai_attribution",)))
        return "allow"
    return value


def _settings(data: dict, problems: list[Problem]) -> dict:
    return {
        "protected_branches": _strings(data, "protected_branches", ("main", "master"), problems),
        "git_timeout": _timeout(data, "git_timeout_seconds", 300, problems),
        "gh_timeout": _timeout(data, "gh_timeout_seconds", 1800, problems),
    }


def _table(data: dict, key: str, problems: list[Problem]) -> dict:
    value = data.get(key, {})
    if not isinstance(value, dict):
        problems.append(Problem(f"{key} must be a table, got {value!r}.", (key,)))
        return {}
    return value


def check_enabled(cfg: Path | None = None) -> None:
    """Refuse while <config>/disabled exists in any form: a dangling symlink still switches off."""
    if os.path.lexists((cfg or config_dir()) / "disabled"):
        raise Refused(OFF_SWITCH_MESSAGE)


def check_rules(text: str, cfg: Path | None = None, extra_forbidden: tuple[Path, ...] = ()) -> Checked:
    """Every problem with a rules file's text, and the rules if there are none. The gate and
    gitgaterules both read rules through here, so a file gitgaterules writes is one the gate loads."""
    cfg = cfg or config_dir()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return Checked(None, [Problem(f"the file is not valid TOML: {e}")], [])
    forbidden = tuple(p.resolve() for p in (cfg, state_dir(), Path("/opt/git-gate"), *extra_forbidden))
    problems: list[Problem] = []
    warnings: list[Problem] = []
    parse = _parse_v2 if "sessions" in data else _parse_v1
    rules = parse(data, forbidden, problems, warnings)
    return Checked(None if problems else rules, problems, warnings)


def _parse_v1(data: dict, forbidden: tuple[Path, ...], problems: list[Problem], warnings: list[Problem]) -> Rules:
    unknown = sorted(set(data) - set(TOP_KEYS))
    if unknown:
        hint = " A file without [sessions] is v1, which has no [groups]." if "groups" in unknown else ""
        problems.append(Problem(f"unknown top-level keys {unknown}; allowed: {list(TOP_KEYS)}.{hint}"))
    table = data.get("repos", {})
    if not isinstance(table, dict):
        problems.append(Problem("repos must be a table of owner/name entries.", ("repos",)))
        table = {}
    repos = {}
    for name, entry in table.items():
        if not REPO_RE.fullmatch(name):
            problems.append(Problem(f"bad repo entry {name!r} = {entry!r}.", ("repos", name)))
        elif name.lower() in repos:
            problems.append(Problem(f"repo {name!r} is listed twice (repo names ignore case).", ("repos", name)))
        else:
            try:
                repos[name.lower()] = _parse_repo(name, entry)
            except Refused as e:
                problems.append(Problem(str(e), ("repos", name)))

    workspaces = []
    for w in _strings(data, "workspaces", (), problems):
        wp = Path(w)
        if not wp.is_absolute():
            problems.append(Problem(f"workspace {w!r} must be absolute.", ("workspaces",)))
            continue
        wp = wp.resolve()
        for f in forbidden:
            if wp.is_relative_to(f) or f.is_relative_to(wp):
                problems.append(Problem(f"workspace {wp} overlaps gate-owned {f}.", ("workspaces",)))
                break
        else:
            workspaces.append(wp)
    warnings.append(
        Problem(
            "this is a v1 rules file (it has no [sessions]), which is not scoped: every conversation reaches "
            "every repo in [repos] and every workspace. Run gitgaterules migrate to give each session its own."
        )
    )
    return Rules(workspaces=tuple(workspaces), repos=repos, forbidden=forbidden, **_settings(data, problems))


def _parse_v2(data: dict, forbidden: tuple[Path, ...], problems: list[Problem], warnings: list[Problem]) -> Rules:
    for key in sorted(set(data) - set(TOP_KEYS_V2)):
        if key == "workspaces":
            text = "workspaces is not used in a file with [sessions]: each session's folder is its workspace."
        else:
            text = f"unknown top-level key {key!r}; a file with [sessions] takes {list(TOP_KEYS_V2)}."
        problems.append(Problem(text, (key,)))
    settings = _settings(data, problems)
    ai_attribution = _ai_attribution(data, problems)
    groups = parse_groups(_table(data, "groups", problems), problems)
    own, bad_styles = _parse_styles(_table(data, "commit_styles", problems), problems)
    styles = {**BUILT_IN, **own}  # a table replaces a built-in style of its name
    repos_table = _table(data, "repos", problems)
    options = _parse_repo_options(repos_table, problems)
    # Options are keyed in lowercase; messages name a repo as the file spells it, so the line is found.
    spelled = {str(n).lower(): str(n) for n in repos_table}
    for name, opts in options.items():
        if opts.commit_style and opts.commit_style not in styles and opts.commit_style not in bad_styles:
            problems.append(
                Problem(
                    f"{label('repos', spelled[name])} names commit style {opts.commit_style!r}, which is neither "
                    f"built in ({', '.join(BUILT_IN)}) nor in [commit_styles].",
                    ("repos", spelled[name]),
                )
            )
    for name, style in own.items():
        if name not in BUILT_IN:
            continue
        if style == BUILT_IN[name]:  # built-in lists are sorted, as gitgaterules writes them
            text = "is the same as the built-in style of that name; delete it, and repos naming it keep the same style."
        else:
            text = "replaces the built-in style of that name for every repo naming it; rename it to keep both."
        warnings.append(Problem(f"{label('commit_styles', name)} {text}", ("commit_styles", name)))
    sessions: list[Session] = []
    seen: dict[Path, str] = {}
    for folder, entry in _table(data, "sessions", problems).items():
        session = _parse_session(folder, entry, groups, forbidden, problems, warnings)
        if session is None:
            continue
        if session.folder in seen:
            problems.append(
                Problem(
                    f"{label('sessions', seen[session.folder])} and {label('sessions', folder)} are the same "
                    f"folder, {session.folder}; keep one.",
                    ("sessions", folder),
                )
            )
            continue
        seen[session.folder] = folder
        sessions.append(session)
        # Only a session with its own repo works in a checkout of it; one without may be any folder.
        own_repo = next((session.names[k] for k, via in session.via.items() if "repo" in via), None)
        if own_repo and session.folder.is_dir() and not os.path.lexists(session.folder / ".git"):
            warnings.append(
                Problem(
                    f"{label('sessions', folder)}: the folder {session.folder} is not a git checkout (it has no "
                    f".git), but its own repo {own_repo} is meant to be checked out there.",
                    ("sessions", folder),
                )
            )
    for name, opts in options.items():
        if opts.no_ci:
            warnings.append(
                Problem(
                    f"{NO_CI}: {label('repos', spelled[name])} has no_ci, so a pull request there can merge "
                    "without checks.",
                    ("repos", spelled[name]),
                )
            )
    reached = {name for s in sessions for name in s.access}
    for name in options:
        if name not in reached and not problems:  # a session with problems reaches nothing yet
            where = ("repos", spelled[name])
            warnings.append(Problem(f"{label(*where)} sets options for a repo no session reaches.", where))
    used = {opts.commit_style for opts in options.values()}
    for name in own:
        if name not in used and not problems:
            warnings.append(
                Problem(f"{label('commit_styles', name)} is named by no repo in [repos].", ("commit_styles", name))
            )
    return Rules(
        workspaces=(),
        repos={},
        forbidden=forbidden,
        version=2,
        sessions=tuple(sessions),
        options=options,
        styles=styles,
        ai_attribution=ai_attribution,
        **settings,
    )


def _parse_styles(table: dict, problems: list[Problem]) -> tuple[dict[str, CommitStyle], set[str]]:
    """Each [commit_styles] entry as a CommitStyle, and the names of those that failed."""
    styles: dict[str, CommitStyle] = {}
    bad: set[str] = set()
    for name, entry in table.items():
        try:
            styles[name] = parse_style(name, entry)
        except Refused as e:
            bad.add(name)
            problems.append(Problem(str(e), ("commit_styles", name)))
    return styles, bad


def _entries(where: tuple[str, ...], value: object, problems: list[Problem]) -> list[str]:
    """A list of owner/name repos and @group names, each checked for form only."""
    named = f"{label(*where[:-1])} {where[-1]}"
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        problems.append(Problem(f"{named} must be a list of owner/name repos and @groups, got {value!r}.", where))
        return []
    good = []
    for entry in value:
        if entry.startswith("@") or valid_repo(entry):
            good.append(entry)
        else:
            problems.append(Problem(f"{named}: {entry!r} is not an owner/name repo or an @group.", where))
    return good


def parse_groups(table: dict, problems: list[Problem]) -> dict[str, tuple[str, ...]]:
    """Each group's repos, nested groups expanded, as first spelled; a cycle is a problem."""
    raw: dict[str, list[str]] = {}
    for name, value in table.items():
        if not GROUP_RE.fullmatch(name):
            problems.append(
                Problem(f"[groups] {name!r} is not a group name: use letters, digits, - and _.", ("groups", name))
            )
            continue
        raw[name] = _entries(("groups", name), value, problems)
    for name, entries in raw.items():
        for entry in entries:
            if entry.startswith("@") and entry[1:] not in raw:
                problems.append(Problem(f"[groups] {name}: {entry!r} names no group in [groups].", ("groups", name)))

    expanded: dict[str, tuple[str, ...]] = {}
    cycles: set[frozenset[str]] = set()

    def expand(name: str, path: list[str]) -> tuple[str, ...]:
        if name in expanded:
            return expanded[name]
        out: dict[str, str] = {}
        for entry in raw[name]:
            if not entry.startswith("@"):
                out.setdefault(entry.lower(), entry)
                continue
            inner = entry[1:]
            if inner not in raw:
                continue
            if inner in path:
                cycle = path[path.index(inner) :] + [inner]
                if frozenset(cycle) not in cycles:
                    cycles.add(frozenset(cycle))
                    through = " -> ".join(f"@{g}" for g in cycle[1:])
                    problems.append(
                        Problem(
                            f"[groups] {cycle[0]}: the group includes itself through {through}.", ("groups", cycle[0])
                        )
                    )
                continue
            for repo in expand(inner, path + [inner]):
                out.setdefault(repo.lower(), repo)
        expanded[name] = tuple(out.values())
        return expanded[name]

    for name in raw:
        expand(name, [name])
    return expanded


def _parse_repo_options(table: dict, problems: list[Problem]) -> dict[str, RepoOptions]:
    options: dict[str, RepoOptions] = {}
    for name, entry in table.items():
        named = label("repos", name)
        where = ("repos", name)
        if not valid_repo(name):
            problems.append(Problem(f"{named} is not an owner/name repo.", where))
            continue
        if name.lower() in options:
            problems.append(Problem(f"{named} is listed twice (repo names ignore case).", where))
            continue
        if not isinstance(entry, dict):
            problems.append(
                Problem(
                    f"{named} must be a table of {', '.join(OPTION_KEYS)}, got {entry!r}; with [sessions], "
                    "access is set per session.",
                    where,
                )
            )
            continue
        if "access" in entry:
            problems.append(
                Problem(f"{named} has access; with [sessions], access is set per session (repo, read, write).", where)
            )
        unknown = sorted(set(entry) - {"access", *OPTION_KEYS})
        if unknown:
            problems.append(Problem(f"{named} has unknown keys {unknown}; allowed: {list(OPTION_KEYS)}.", where))
        try:
            options[name.lower()] = _parse_options(entry)
        except Refused as e:
            problems.append(Problem(f"{named}: {e}", where))
    return options


def _parse_session(
    folder: str, entry: object, groups: dict[str, tuple[str, ...]], forbidden: tuple[Path, ...],
    problems: list[Problem], warnings: list[Problem],
) -> Session | None:  # fmt: skip
    """A session, or None if it has problems. A folder that does not exist is only a warning: no
    cwd can lie inside it, so its session matches no call, and deleting one project folder must not
    refuse every other session's calls."""
    named = label("sessions", folder)
    where = ("sessions", folder)
    count = len(problems)
    real = None
    if not folder.isprintable():
        problems.append(Problem(f"{named}: the folder name has unprintable characters.", where))
    elif not Path(folder).is_absolute():
        problems.append(Problem(f"{named}: the folder must be an absolute path.", where))
    else:
        real = Path(folder).resolve()
        for f in forbidden:
            if real.is_relative_to(f) or f.is_relative_to(real):
                problems.append(Problem(f"{named}: the folder {real} overlaps gate-owned {f}.", where))
                break
        if not real.is_dir():
            warnings.append(
                Problem(
                    f"{named}: the folder {real} does not exist or is not a directory, so the session matches "
                    f"no conversation. If the project is gone, remove it with: gitgaterules remove-session {folder}",
                    where,
                )
            )
    if not isinstance(entry, dict):
        problems.append(Problem(f"{named} must be a table of repo, read, write and merge, got {entry!r}.", where))
        return None
    unknown = sorted(set(entry) - set(SESSION_KEYS))
    if unknown:
        problems.append(
            Problem(f"{named} has unknown keys {unknown}; a session takes repo, read, write and merge.", where)
        )

    access: dict[str, str] = {}
    via: dict[str, list[str]] = {}
    names: dict[str, str] = {}

    def grant(repo: str, level: str, source: str) -> None:
        key = repo.lower()
        access[key] = "write" if "write" in (level, access.get(key)) else "read"
        via.setdefault(key, []).append(source)
        names.setdefault(key, repo)

    own = entry.get("repo")
    if own is not None:
        if valid_repo(own):
            grant(own, "write", "repo")
        else:
            problems.append(Problem(f"{named} repo must be one owner/name repo, got {own!r}.", (*where, "repo")))
    lists = {level: _entries((*where, level), entry.get(level, []), problems) for level in ("write", "read")}
    for repo in sorted({e.lower() for e in lists["read"]} & {e.lower() for e in lists["write"]}):
        problems.append(
            Problem(f"{named}: {repo} is in both read and write; list it in one (write includes read).", where)
        )
    for level in ("write", "read"):
        for entry_ in lists[level]:
            if not entry_.startswith("@"):
                grant(entry_, level, level)
            elif entry_[1:] in groups:
                for repo in groups[entry_[1:]]:
                    grant(repo, level, f"{level} {entry_}")
            else:
                problems.append(Problem(f"{named} {level}: {entry_!r} names no group in [groups].", (*where, level)))
    merge = set()
    for entry_ in _entries((*where, "merge"), entry.get("merge", []), problems):
        if entry_.startswith("@"):
            problems.append(
                Problem(f"{named} merge: {entry_!r} is a group; name each owner/name repo.", (*where, "merge"))
            )
        else:
            merge.add(entry_.lower())
    if real is None or len(problems) > count:
        return None
    for repo in sorted(r for r in merge if access.get(r) != "write"):
        warnings.append(
            Problem(f"{named} merge: the session cannot write {repo}, so merging stays off there.", (*where, "merge"))
        )
    return Session(real, access, {k: tuple(v) for k, v in via.items()}, names, frozenset(merge))


def load_rules(cfg: Path | None = None, extra_forbidden: tuple[Path, ...] = ()) -> Rules:
    cfg = cfg or config_dir()
    path = cfg / "rules.toml"
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise Refused(f"No rules file at {path}; the user has to create it.") from None
    except UnicodeDecodeError:
        raise Refused(f"{path} is not UTF-8 text.") from None
    checked = check_rules(text, cfg, extra_forbidden)
    if checked.problems:
        raise Refused("\n".join(f"{path}: {p.text}" for p in checked.problems))
    return checked.rules


def merge_on(cfg: Path | None = None, cwd: str | None = None) -> bool:
    """Whether the session of the folder `cwd` may merge in any repo, as the rules are now. The server
    asks, to decide whether to list the merge tool; a gate that would refuse every call answers no."""
    try:
        check_enabled(cfg)
        rules = load_rules(cfg).scoped(cwd)
    except Refused:
        return False
    return any(rules.may_merge(repo) for repo in rules.repos)


def load_token(cfg: Path | None = None) -> str:
    path = (cfg or config_dir()) / "token"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise Refused(f"No token at {path}; the user has to create it.") from None
    except OSError as e:
        raise Refused(f"Cannot open {path}: {e.strerror}.") from None
    with os.fdopen(fd) as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Refused(f"{path} must be a regular file owned by you with mode 0600.")
        token = f.read().strip()
    if not token or any(c.isspace() for c in token):
        raise Refused(f"{path} must hold the token on a single line.")
    return token
