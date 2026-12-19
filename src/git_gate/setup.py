"""Setup requests: a repo to create (or adjust) on GitHub, kept for the user to apply with `gitgatesetup <id>`.

The agent proposes a description, topics and a ruleset file; this module checks them and keeps them
as a record under <state>/setups/<id>.json. Nothing here calls GitHub.
"""

import contextlib
import fcntl
import json
import math
import os
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from git_gate import Refused
from git_gate.config import valid_repo
from git_gate.handover import EXPIRES, ID_RE, allocate_id
from git_gate.writes import _line, _show

MAX_DESCRIPTION = 350
MAX_TOPICS = 20
TOPIC_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,49}")  # fullmatch only
MAX_RULESET = 64 * 1024
MAX_RULESET_NAME = 100
RULESET_KEYS = {"name", "target", "enforcement", "conditions", "rules", "bypass_actors"}
REQUIRED_RULES = ("deletion", "non_fast_forward")
MAX_POLICY = 64 * 1024
MAX_POLICY_NAME = 100
POLICY_KEYS = {"name", "enforcement", "conditions", "rules"}
MAX_WORKFLOWS = 20
WORKFLOW_RE = re.compile(r"\.github/workflows/[A-Za-z0-9._-]+\.ya?ml")  # fullmatch only
MAX_EVENTS = 20
EVENT_RE = re.compile(r"[a-z_]{1,50}")  # fullmatch only
SHAPES = (
    "a setup must be full (a description, topics and a ruleset) or policy-only (an Actions policy and nothing else)."
)
MAX_SECRETS = 10
SECRET_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")  # fullmatch only
HASH_ALGORITHMS = ("sha1", "sha256")
FUTURE_SLACK = 60  # seconds a record's created time may lie ahead of the clock (clock skew between writers)


@dataclass(frozen=True)
class SetupRequest:
    id: int
    repo: str
    description: str | None  # None in a policy-only setup
    topics: tuple[str, ...]
    ruleset: dict | None  # None in a policy-only setup
    created: float
    handover: int | None = None
    secrets: tuple[str, ...] = ()
    policy: dict | None = None
    hash_algorithm: str | None = None  # sha1 or sha256 to create the repository with; None for GitHub's default

    @property
    def policy_only(self) -> bool:
        """An Actions policy alone, for a repository that exists; nothing else is set."""
        return self.ruleset is None


def check_description(value: object) -> str:
    text = _line(value, "description", MAX_DESCRIPTION)
    return text.strip()  # GitHub trims it, so an untrimmed one would never verify


def check_topics(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        raise Refused(f"topics must be a list of names, not {_show(value)}.")
    if not 1 <= len(value) <= MAX_TOPICS:
        raise Refused(f"topics must hold 1 to {MAX_TOPICS} names, not {len(value)}.")
    for topic in value:
        if not isinstance(topic, str) or not TOPIC_RE.fullmatch(topic):
            raise Refused(
                f"topic {_show(topic)} must be lowercase letters, digits and hyphens, "
                "start with a letter or digit, and be at most 50 characters."
            )
    if len(set(value)) != len(value):
        raise Refused("topics must not repeat a name.")
    return tuple(value)


def check_hash_algorithm(value: object) -> str | None:
    if value is not None and value not in HASH_ALGORITHMS:
        raise Refused(f"hash_algorithm must be sha1 or sha256, not {_show(value)}.")
    return value


def check_secrets(value: object) -> tuple[str, ...]:
    """The Actions secret names to remind the user of, upper-cased as GitHub stores them."""
    if value is None:
        return ()
    if not isinstance(value, list | tuple):
        raise Refused(f"secrets must be a list of names, not {_show(value)}.")
    if not 1 <= len(value) <= MAX_SECRETS:
        raise Refused(f"secrets must hold 1 to {MAX_SECRETS} names, not {len(value)}.")
    names = []
    for name in value:
        if not isinstance(name, str) or not SECRET_RE.fullmatch(name):
            raise Refused(
                f"secret name {_show(name)} must use letters, digits and underscores, "
                "not start with a digit, and be at most 100 characters."
            )
        if name.upper().startswith("GITHUB_"):
            raise Refused(f"secret name {_show(name)} must not start with GITHUB_; GitHub reserves that prefix.")
        names.append(name.upper())
    if len(set(names)) != len(names):
        raise Refused("secrets must not repeat a name.")
    return tuple(names)


def check_ruleset(data: bytes, path: str) -> dict:
    """The parsed ruleset when it is a plain branch ruleset for the default branch, else Refused."""
    if len(data) > MAX_RULESET:
        raise Refused(f"Ruleset file {path} is {len(data)} bytes; the limit is 64 KiB.")
    try:
        ruleset = json.loads(data)
    except ValueError, RecursionError:  # ValueError includes UnicodeDecodeError
        ruleset = None
    if not isinstance(ruleset, dict):
        raise Refused(f"Ruleset file {path} must hold one JSON object.")
    extra = sorted(ruleset.keys() - RULESET_KEYS)
    if extra:
        raise Refused(f"Ruleset has keys the gate does not set: {', '.join(map(_show, extra))}.")
    _line(ruleset.get("name"), "ruleset name", MAX_RULESET_NAME)
    if ruleset.get("target") != "branch":
        raise Refused(f"Ruleset target must be 'branch', not {_show(ruleset.get('target'))}.")
    if ruleset.get("enforcement") != "active":
        raise Refused(f"Ruleset enforcement must be 'active', not {_show(ruleset.get('enforcement'))}.")
    if ruleset.get("bypass_actors") != []:
        raise Refused("Ruleset bypass_actors must be an empty list: nobody may bypass it.")
    conditions = ruleset.get("conditions")
    ref_name = conditions.get("ref_name") if isinstance(conditions, dict) else None
    if not isinstance(ref_name, dict) or ref_name.get("include") != ["~DEFAULT_BRANCH"]:
        raise Refused('Ruleset conditions.ref_name.include must be ["~DEFAULT_BRANCH"].')
    rules = ruleset.get("rules")
    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        raise Refused("Ruleset rules must be a list of objects.")
    kinds = {r.get("type") for r in rules}
    for kind in REQUIRED_RULES:
        if kind not in kinds:
            raise Refused(f"Ruleset must hold a {kind} rule.")
    checks = [
        r.get("parameters", {}).get("required_status_checks")
        for r in rules
        if r.get("type") == "required_status_checks" and isinstance(r.get("parameters"), dict)
    ]
    if not any(isinstance(c, list) and c for c in checks):
        raise Refused("Ruleset must hold a required_status_checks rule with at least one required status check.")
    return ruleset


def _listed(value: object, ok: Callable[[str], object], most: int) -> bool:
    """Whether `value` is a list of 1 to `most` unique strings that `ok` accepts."""
    return (
        isinstance(value, list)
        and 1 <= len(value) <= most
        and all(isinstance(v, str) and ok(v) for v in value)
        and len(set(value)) == len(value)
    )


def _workflow(path: str) -> bool:
    return bool(WORKFLOW_RE.fullmatch(path)) and ".." not in path


def check_policy(data: bytes, path: str) -> dict:
    """The parsed Actions policy when it lets named events start named workflow files, else Refused."""
    if len(data) > MAX_POLICY:
        raise Refused(f"Policy file {path} is {len(data)} bytes; the limit is 64 KiB.")
    try:
        policy = json.loads(data)
    except ValueError, RecursionError:  # ValueError includes UnicodeDecodeError
        policy = None
    if not isinstance(policy, dict):
        raise Refused(f"Policy file {path} must hold one JSON object.")
    extra = sorted(policy.keys() - POLICY_KEYS)
    if extra:
        raise Refused(f"Policy has keys the gate does not set: {', '.join(map(_show, extra))}.")
    name = _line(policy.get("name"), "policy name", MAX_POLICY_NAME)
    if name != name.strip():  # GitHub may trim it, and a trimmed name would never be found again
        raise Refused("Policy name must not start or end with spaces.")
    if policy.get("enforcement") != "active":
        raise Refused(f"Policy enforcement must be 'active', not {_show(policy.get('enforcement'))}.")
    conditions = policy.get("conditions")
    paths = conditions.get("workflow_path") if isinstance(conditions, dict) else None
    if not isinstance(paths, dict) or set(conditions) != {"workflow_path"}:
        raise Refused("Policy conditions must hold workflow_path and nothing else.")
    if not _listed(paths.get("include"), _workflow, MAX_WORKFLOWS):
        raise Refused(
            f"Policy workflow_path.include must list 1 to {MAX_WORKFLOWS} unique workflow files, each "
            f".github/workflows/<name>.yml or .yaml, not {_show(paths.get('include'))}."
        )
    if set(paths) != {"include", "exclude"} or paths["exclude"] != []:
        raise Refused("Policy workflow_path must hold include and an empty exclude, [].")
    rules = policy.get("rules")
    if not (isinstance(rules, list) and len(rules) == 1 and isinstance(rules[0], dict)
            and rules[0].get("type") == "restrict_action_events"):  # fmt: skip
        raise Refused("Policy rules must be exactly one restrict_action_events rule.")
    params = rules[0].get("parameters")
    if (set(rules[0]) != {"type", "parameters"} or not isinstance(params, dict) or set(params) != {"allowed_events"}
            or not _listed(params["allowed_events"], EVENT_RE.fullmatch, MAX_EVENTS)):  # fmt: skip
        raise Refused(
            f"Policy allowed_events must list 1 to {MAX_EVENTS} unique event names of lowercase letters and _."
        )
    return policy


class Setups:
    """JSON records under <state>/setups/<id>.json, ids from the flock-guarded <state>/setups/next. A run
    of `gitgatesetup <id>` holds the flock on <state>/setups/<id>.lock."""

    def __init__(self, state: Path, clock: Callable[[], float] = time.time):
        self.dir = state / "setups"
        self.clock = clock

    def create(
        self, repo: str, description: str | None, topics: tuple[str, ...], ruleset: dict | None, *,
        policy: dict | None = None, handover: int | None = None, secrets: tuple[str, ...] = (),
        created: float | None = None, hash_algorithm: str | None = None,
    ) -> SetupRequest:  # fmt: skip
        """Record a request under the next free id: a full one, or with description and ruleset None and no
        topics, a policy-only one. `created` is its handover's creation time when it has one, so the
        request expires no later than the first push it holds."""
        with allocate_id(self.dir, self._highest) as number:
            when = self.clock() if created is None else created
            s = SetupRequest(
                number, repo, description, tuple(topics), ruleset, when, handover, tuple(secrets), policy,
                hash_algorithm,
            )  # fmt: skip
            self._write(s)
            self._purge()
        return s

    def get(self, id: int) -> SetupRequest:
        path = self._path(id)
        try:
            data = path.read_text()
        except FileNotFoundError:
            raise Refused(f"No open setup {id}.") from None
        except OSError as e:
            raise Refused(f"Setup {id} is unreadable: {e.strerror}.") from None
        s = _parse(data, id)
        if s is None:
            raise Refused(f"Setup {id} is unreadable: {path} is not a setup record.")
        if self._expired(s):
            raise Refused(f"No open setup {id}.")
        try:
            _recheck(s, path, self.clock())
        except Refused as e:
            raise Refused(f"Setup {id} is unreadable: {e}") from None
        return s

    @contextlib.contextmanager
    def running(self, id: int) -> Iterator[None]:
        """Hold the exclusive flock on <state>/setups/<id>.lock (0600) while the body runs; a second
        holder, in this process or another, is refused at once."""
        path = self._path(id).with_suffix(".lock")
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileNotFoundError:
            raise Refused(f"No open setup {id}.") from None
        except OSError as e:
            raise Refused(f"Setup {id} is unreadable: {e.strerror}.") from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused(f"Setup {id} is already running.") from None
            yield
        finally:
            os.close(fd)

    def listed(self) -> list[tuple[int, SetupRequest | None]]:
        """Every record that has not expired, by id, with None for one that does not parse or fails the
        checks `get` runs; a record that vanishes meanwhile is left out."""
        found: list[tuple[int, SetupRequest | None]] = []
        for path in self.dir.glob("*.json") if self.dir.is_dir() else ():
            if not ID_RE.fullmatch(path.stem):
                continue
            try:
                s = _parse(path.read_text(), int(path.stem))
            except FileNotFoundError:
                continue
            except OSError:
                s = None
            if s is not None and self._expired(s):
                continue
            if s is not None:
                try:
                    _recheck(s, path, self.clock())
                except Refused:
                    s = None
            found.append((int(path.stem), s))
        return sorted(found, key=lambda pair: pair[0])

    def open(self) -> list[SetupRequest]:
        return [s for s in self._all() if not self._expired(s)]

    def close(self, id: int) -> None:
        path = self._path(id)
        path.unlink(missing_ok=True)
        path.with_suffix(".lock").unlink(missing_ok=True)  # a later run finds no record, whatever lock it takes

    def _path(self, id: int) -> Path:
        if not isinstance(id, int) or isinstance(id, bool) or id < 1:
            raise Refused(f"{id!r} is not a setup id.")
        return self.dir / f"{id}.json"

    def _expired(self, s: SetupRequest) -> bool:
        return self.clock() - s.created > EXPIRES

    def _write(self, s: SetupRequest) -> None:
        path = self._path(s.id)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.new")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(s), f)
        tmp.replace(path)

    def _purge(self) -> None:
        for s in self._all():
            if self._expired(s):
                self.close(s.id)
        # A record that does not parse, or whose created time is not a real one (NaN, infinite), has no
        # time to expire by: its file's age stands in for it.
        for path in self.dir.glob("*.json") if self.dir.is_dir() else ():
            if not ID_RE.fullmatch(path.stem):
                continue
            try:
                s = _parse(path.read_text(), int(path.stem))
                timeless = s is None or not math.isfinite(s.created)
                if timeless and self.clock() - path.stat().st_mtime > EXPIRES:
                    self.close(int(path.stem))
            except OSError:  # unreadable or gone meanwhile: left for a later purge
                continue

    def _highest(self) -> int:
        """The highest id with a record file, readable or not."""
        ids = [int(p.stem) for p in self.dir.glob("*.json") if ID_RE.fullmatch(p.stem)]
        return max(ids, default=0)

    def _all(self) -> list[SetupRequest]:
        found = []
        for path in self.dir.glob("*.json") if self.dir.is_dir() else ():
            if ID_RE.fullmatch(path.stem):
                try:
                    s = _parse(path.read_text(), int(path.stem))
                except OSError:
                    continue
                if s:
                    found.append(s)
        return sorted(found, key=lambda s: s.id)


def _recheck(s: SetupRequest, path: Path, now: float) -> None:
    """Refused unless the record passes, unchanged, the checks repo_setup ran before recording it, and
    its created time is a real one no later than `now` (with FUTURE_SLACK), so it cannot dodge expiry."""
    if not math.isfinite(s.created) or s.created > now + FUTURE_SLACK:
        raise Refused(f"created {_show(s.created)} is not a past time.")
    if not valid_repo(s.repo):
        raise Refused(f"{_show(s.repo)} is not an owner/name repository.")
    full = s.description is not None and s.ruleset is not None
    alone = (s.description, s.ruleset, s.topics, s.handover, s.secrets, s.hash_algorithm) == (
        None, None, (), None, (), None,
    )  # fmt: skip
    if not (full or (alone and s.policy is not None)):
        raise Refused(SHAPES)
    if s.policy is not None:
        check_policy(json.dumps(s.policy).encode(), str(path))
    if alone:
        return
    if check_description(s.description) != s.description:
        raise Refused(f"description {_show(s.description)} is not as repo_setup checks it.")
    check_topics(s.topics)
    check_ruleset(json.dumps(s.ruleset).encode(), str(path))
    if check_secrets(list(s.secrets) or None) != s.secrets:
        raise Refused(f"secret names {_show(s.secrets)} are not as repo_setup checks them.")
    if s.handover is not None and s.handover < 1:
        raise Refused(f"handover {s.handover} is not a handover id.")
    check_hash_algorithm(s.hash_algorithm)


def _parse(text: str, id: int) -> SetupRequest | None:
    """A record, or None when it does not parse or any field has the wrong shape."""
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            return None
        if isinstance(data.get("topics"), list):
            data["topics"] = tuple(data["topics"])
        if isinstance(data.get("secrets"), list):
            data["secrets"] = tuple(data["secrets"])
        s = SetupRequest(**data)
    except ValueError, TypeError:
        return None
    ok = (
        s.id == id
        and isinstance(s.repo, str)
        and isinstance(s.description, str | None)
        and isinstance(s.topics, tuple)
        and all(isinstance(t, str) for t in s.topics)
        and isinstance(s.ruleset, dict | None)
        and isinstance(s.policy, dict | None)
        and isinstance(s.created, int | float)
        and (s.handover is None or (isinstance(s.handover, int) and not isinstance(s.handover, bool)))
        and isinstance(s.secrets, tuple)
        and all(isinstance(n, str) for n in s.secrets)
        and isinstance(s.hash_algorithm, str | None)
    )
    return s if ok else None
