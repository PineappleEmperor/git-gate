"""Merging a pull request: the gate's checks in order, GitHub's async merge call, and an honest reply.

Everything that can refuse runs before the request is sent. Once it is, only GitHub's definite no is
a refusal: whatever else goes wrong, GitHub may be merging, so the reply says merged, queued, still
merging or unknown, from what GitHub says.
"""

import hashlib
import http.client
import json
import os
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path

from git_gate import Refused, ci, writes
from git_gate.config import NO_CI, RepoRules, Rules
from git_gate.github import MERGE_ID, Answer, FromGitHub, GitHub, NoAnswer
from git_gate.gitops import Git
from git_gate.mirror import Mirror

OFF = "Merging is the user's in this repo: ask them to merge on GitHub. Do not retry."
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # a full SHA-1 or SHA-256 commit ID: fullmatch only
# What makes GitHub skip the workflows a push to the default branch would start, a deploy among them.
SKIPS = re.compile(r"\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]|^\s*skip-checks:", re.I | re.M)
DEPENDABOT = "dependabot[bot]"
ASKS = 5  # times GitHub is asked whether a pull request can merge, which it works out when asked
ASK_GAP = 3.0
MERGE_WAIT = 180.0  # seconds GitHub's merge is waited for
POLLS = (2.0, 4.0, 8.0)  # seconds before the first polls; POLL_LAST before each one after
POLL_LAST = 15.0
EXPIRES = 24 * 3600  # GitHub keeps a merge request's result this long
UNSURE = 600.0  # seconds a request that never got an id may still be merging
DEFINITE = (400, 404, 422)


class Declined(FromGitHub):
    """GitHub's definite no after the request was sent: the only refusal there is from then on."""


@dataclass(frozen=True)
class Record:
    """A merge the gate asked GitHub for and has not seen end."""

    sha: str
    uuid: str | None
    created: float


class Merges:
    """One JSON file per pull request in <state>/merges: the merge in progress, if any, and when the
    gate first had a merge call for its current commit. The caller holds the pull request's lock."""

    def __init__(self, state: Path, clock: Callable[[], float]):
        self.dir = state / "merges"
        self.clock = clock

    def _path(self, repo: str, number: int) -> Path:
        return self.dir / f"{hashlib.sha256(lock_key(repo, number).encode()).hexdigest()[:24]}.json"

    def _read(self, repo: str, number: int) -> dict:
        try:
            data = json.loads(self._path(repo, number).read_text())
        except OSError, ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, repo: str, number: int, data: dict) -> None:
        self.dir.mkdir(exist_ok=True, mode=0o700)
        path = self._path(repo, number)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.new")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        tmp.replace(path)

    def get(self, repo: str, number: int) -> Record | None:
        try:
            record = Record(**self._read(repo, number)["merge"])
        except KeyError, TypeError:
            return None
        ok = (
            isinstance(record.sha, str)
            and SHA.fullmatch(record.sha)
            and (record.uuid is None or (isinstance(record.uuid, str) and MERGE_ID.fullmatch(record.uuid)))
            and isinstance(record.created, int | float)
        )
        return record if ok and self.clock() - record.created <= EXPIRES else None

    def put(self, repo: str, number: int, sha: str, uuid: str | None = None) -> None:
        merge = asdict(Record(sha, uuid, self.clock()))
        self._write(repo, number, self._read(repo, number) | {"merge": merge})

    def drop(self, repo: str, number: int) -> None:
        data = self._read(repo, number)
        if data.pop("merge", None) is not None:
            self._write(repo, number, data)

    def first_seen(self, repo: str, number: int, sha: str) -> float:
        data, now = self._read(repo, number), self.clock()
        seen = data.get("seen")
        known = isinstance(seen, list) and len(seen) == 2 and seen[0] == sha and isinstance(seen[1], int | float)
        if known and seen[1] <= now:
            return seen[1]
        self._write(repo, number, data | {"seen": [sha, now]})
        return now


def lock_key(repo: str, number: int) -> str:
    return f"merge:{repo.lower()}#{number}"


@dataclass(frozen=True)
class Context:
    rules: Rules
    token: str
    api: GitHub
    git: Git
    mirror: Mirror
    merges: Merges
    ci: ci.Context
    sleep: Callable[[float], None]
    monotonic: Callable[[], float]
    recheck: Callable[[], Rules]  # the session's rules as they are now; refuses when the call now would be
    delete: Callable[[str], str]  # delete a merged pull request's branch, as prune would if called now
    note: Callable[..., None]  # fields for the audit line


def merge(
    ctx: Context, repo: str, number: object, sha: object, title: object, body_file: object, deploys: object,
    delete_branch: object,
) -> str:  # fmt: skip
    repo_rules = ctx.rules.repo(repo, "write")
    if not ctx.rules.may_merge(repo):
        raise Refused(OFF)
    n = writes._number(number, "number")
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise Refused(
            f"sha must be the full commit you reviewed (40 hex digits, or 64 in a SHA-256 repository), "
            f"not {writes._show(sha)}."
        )
    writes._line(title, "title", writes.MAX_TITLE)
    body = writes._body(ctx, body_file) if body_file is not None else ""
    for name, value in (("deploys", deploys), ("delete_branch", delete_branch)):
        if type(value) is not bool:
            raise Refused(f"{name} must be true or false, not {writes._show(value)}.")
    if found := SKIPS.search(f"{title}\n\n{body}"):
        raise Refused(f"The title and body must not hold {found[0].strip()!r}: GitHub would skip workflows for it.")
    notes = writes.check_squash_text(ctx.rules, repo_rules, repo, title, body)
    if not ctx.api.is_private(repo):
        raise Refused(f"The gate merges only in private repositories, and GitHub does not say {repo} is private. {OFF}")
    with ctx.git.try_lock(lock_key(repo, n)) as held:
        job = _Job(ctx, repo, repo_rules, n, sha, bool(delete_branch))
        if not held:  # no warnings here: this call merges nothing
            return job._say(f"A merge of {job.what} is in progress in another call. Call again to check.")
        return "\n".join([job.run(title, body, bool(deploys)), *notes])


def in_progress(api: GitHub, merges: Merges, repo: str, number: int) -> bool:
    """Whether GitHub may still be merging the pull request for the gate; a finished merge's record is
    dropped. The caller holds the pull request's lock."""
    record = merges.get(repo, number)
    if record is None:
        return False
    if record.uuid is None:
        return merges.clock() - record.created < UNSURE
    try:
        answer = api.merge_request(repo, number, record.uuid)
    except NoAnswer:
        return True
    if answer.status == 404 or (answer.status == 200 and _state(answer) in ("merged", "enqueued", "failed")):
        merges.drop(repo, number)
        return False
    return True


def _state(answer: Answer) -> object:
    return answer.data.get("status")


def _details(answer: Answer) -> dict:
    details = answer.data.get("details")
    return details if isinstance(details, dict) else answer.data


def _uuid(answer: Answer) -> str | None:
    uuid = _details(answer).get("uuid")
    return uuid if isinstance(uuid, str) and MERGE_ID.fullmatch(uuid) else None


def _in(pull: dict, *keys: str) -> object:
    """A field inside a pull request, or None when anything on the way is missing (a deleted fork)."""
    value: object = pull
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


class _Job:
    """One merge call, once it holds the pull request's lock."""

    def __init__(self, ctx: Context, repo: str, rules: RepoRules, number: int, sha: str, delete: bool):
        self.ctx, self.repo, self.rules, self.number, self.sha, self.delete = ctx, repo, rules, number, sha, delete
        self.what = f"pull request #{number} of {repo}"
        self.url = f"https://github.com/{repo}/pull/{number}"
        self.notes = [f"Warning: {NO_CI}."] if rules.no_ci else []

    def run(self, title: str, body: str, deploys: bool) -> str:
        ctx, repo, n = self.ctx, self.repo, self.number
        pull = ctx.api.pull(repo, n)
        if pull is None:
            raise Refused(f"{repo} has no pull request #{n}.")
        if self._is_merged(pull):
            return self._merged(ours=False)
        record = ctx.merges.get(repo, n)
        if record and record.sha != self.sha:
            if in_progress(ctx.api, ctx.merges, repo, n):
                raise Refused(
                    f"A merge of {self.what} at {record.sha[:12]} may still be in progress. Read the pull request "
                    "before calling again."
                )
        elif record and record.uuid:
            reply = self._after_sending(lambda: self._follow(record.uuid, resumed=True))
            if reply is not None:
                return reply
        # A record without an id stays until the next request replaces it: GitHub may still be merging.
        try:
            self._check(ctx.api.pull(repo, n) or {} if record else pull, deploys)
        except Refused:
            # Whatever the checks found, the merge may have landed meanwhile, from this gate or anyone.
            if self._is_merged(self._pull()):
                return self._merged(ours=False)
            raise
        ctx.merges.put(repo, n, self.sha)
        return self._after_sending(lambda: self._send(title, body))

    def _is_merged(self, pull: dict) -> bool:
        return pull.get("merged") is True and _in(pull, "head", "sha") == self.sha

    # --- before the request: everything here may refuse -------------------------------------------

    def _check(self, pull: dict, deploys: bool) -> None:
        ctx, repo, n = self.ctx, self.repo, self.number
        if self.rules.push_deploys and not deploys:
            raise Refused(
                f"Merging in {repo} deploys. If the user wants that, call again with deploys=true, which shows it on "
                "the permission prompt."
            )
        if deploys and not self.rules.push_deploys:
            raise Refused(f"{repo} does not deploy on merge (push_deploys is not set); call without deploys.")
        default = ctx.api.default_branch(repo)
        self._require_ready(pull, default)
        for ask in range(ASKS):
            if pull.get("mergeable") is not None or ask == ASKS - 1:
                break
            ctx.sleep(ASK_GAP)
            pull = ctx.api.pull(repo, n) or {}
        if pull.get("mergeable") is False:
            raise Refused(f"Not merged: GitHub says {self.what} cannot be merged, usually for a conflict: {self.url}")
        if pull.get("mergeable") is not True:
            raise Refused(f"Not merged: GitHub has not worked out whether {self.what} can be merged. Call again soon.")
        self._require_ready(pull, default)
        opened = ci.when(pull.get("created_at"))
        self.notes = ci.require_checks(
            ctx.ci, repo, self.sha, self.rules.no_ci, seen=ctx.merges.first_seen(repo, n, self.sha),
            opened=ctx.ci.clock() if opened is None else opened,
        )  # fmt: skip
        tip = self._require_unprotected(pull, default)

        if not ctx.api.is_private(repo):
            raise Refused(f"Not merged: GitHub no longer says {repo} is private.")
        if ctx.api.default_branch(repo) != default:
            raise Refused(f"Not merged: the default branch of {repo} changed during the checks. Call again.")
        self._require_ready(ctx.api.pull(repo, n) or {}, default)
        now = ctx.api.branch(repo, default)
        if now is None or now["sha"] != tip:
            raise Refused(f"Not merged: {default} has moved since the gate checked the merge. Call again.")
        # Last, after every question to GitHub, so that the user's switches hold up to the request itself.
        rules = ctx.recheck()
        if not rules.may_merge(repo) or rules.repo(repo) != self.rules:
            raise Refused(f"Not merged: the rules for {repo} changed during the checks. {OFF}")

    def _require_ready(self, pull: dict, default: str) -> None:
        head = _in(pull, "head", "sha")
        source, base = _in(pull, "head", "repo", "full_name"), _in(pull, "base", "ref")
        if pull.get("state") != "open":
            reason = "it is not open"
        elif pull.get("draft") is not False:
            reason = "it is a draft"
        elif not isinstance(source, str) or source.lower() != self.repo.lower():
            reason = "it comes from a fork, whose code the gate does not merge"
        elif base != default:
            reason = f"it goes into {ci.field(base)}, not the default branch {default}"
        elif head != self.sha:
            reason = f"its head is at {ci.field(head)[:12]}, not {self.sha[:12]}: review what changed first"
        else:
            return
        raise FromGitHub(f"Not merging {self.what}: {reason}. {self.url}")

    def _require_unprotected(self, pull: dict, default: str) -> str:
        """Refuse a merge that changes anything under handover paths; the default branch's tip it was checked with."""
        ctx, repo = self.ctx, self.repo
        algorithm = ctx.api.hash_algorithm(repo)
        with ctx.mirror.lock(repo):
            heads = ctx.mirror.sync(repo, ctx.token, ctx.rules, algorithm)
            tip = heads.get(default)
            if tip is None or heads.get(_in(pull, "head", "ref")) != self.sha:
                raise Refused(f"Not merged: the branch of {self.what} moved during the checks. Review it again.")
            found = ctx.mirror.merge_changes(repo, self.sha, tip, self.rules.handover_paths, ctx.rules)
        files = found.files if _in(pull, "user", "login") == DEPENDABOT else found.files + found.bumps
        if files:
            raise FromGitHub(
                f"Not merged: {self.what} changes {len(files)} file(s) under handover paths, which are the user's: "
                f"{ci.listing([ci.field(f) for f in sorted(files)])}. Ask the user to merge it on GitHub: {self.url}"
            )
        return tip

    # --- after the request: only Declined may refuse ------------------------------------------------

    def _after_sending(self, act: Callable[[], str | None]) -> str | None:
        try:
            return act()
        except Declined:
            if self._is_merged(self._pull()):  # someone else's merge was first
                return self._merged(ours=False)
            self._drop()
            raise
        except Exception:  # GitHub may be merging, so nothing unplanned may read as a refusal or an error
            return self._unknown()

    def _send(self, title: str, body: str) -> str:
        ctx, repo, n = self.ctx, self.repo, self.number
        answer = ctx.api.merge_async(repo, n, self.sha, title, body)
        state, uuid = _state(answer), _uuid(answer)
        if answer.status == 200 and state == "merged":
            return self._merged(ours=False)
        if answer.status == 200 and state == "enqueued":
            return self._enqueued()
        if answer.status == 202 and uuid:
            ctx.merges.put(repo, n, self.sha, uuid)
            return self._follow(uuid)
        if answer.status == 409:
            theirs = _details(answer)
            same = (
                theirs.get("expected_head_sha") == self.sha
                and theirs.get("merge_method") == "squash"
                and theirs.get("bypass_rules") is False
            )
            if not (uuid and same):
                raise Declined(
                    f"This call did not merge {self.what}: GitHub has another merge of it in progress, which may still "
                    f"complete. Read the pull request before calling again. {answer.said}".strip()
                )
            ctx.merges.put(repo, n, self.sha, uuid)
            return self._follow(uuid)
        if answer.status in DEFINITE or (answer.status == 403 and not answer.limited):
            raise Declined(
                f"Not merged: GitHub refused {self.what} ({answer.status}): {answer.said or 'no reason given'}"
            )
        return self._unknown()

    def _follow(self, uuid: str, *, resumed: bool = False) -> str | None:
        """Poll a merge request until it ends or MERGE_WAIT passes. A `resumed` one that GitHub no longer
        knows gives None: nothing is in progress, so the caller may start afresh."""
        ctx = self.ctx
        deadline, waits = ctx.monotonic() + MERGE_WAIT, list(POLLS)
        while True:
            wait = waits.pop(0) if waits else POLL_LAST
            if ctx.monotonic() + wait > deadline:
                ctx.note(merge="pending")
                return self._say(
                    f"GitHub is still merging {self.what}. Call again with the same arguments to check: {self.url}"
                )
            ctx.sleep(wait)
            ctx.recheck()  # the user switched the gate off: the polling ends, and the reply says what is known
            answer = ctx.api.merge_request(self.repo, self.number, uuid)
            state = _state(answer) if answer.status == 200 else None
            if state == "merged":
                return self._merged(ours=True, commit=_details(answer).get("sha"))
            if state == "enqueued":
                return self._enqueued()
            if state == "failed":
                raise Declined(
                    f"Not merged: GitHub could not merge {self.what}: {ci.field(_details(answer).get('message'))}"
                )
            if state != "pending":
                if answer.status == 404:
                    self._drop()
                    if resumed:
                        return None
                return self._unknown()

    def _pull(self) -> dict:
        """The pull request now, or {} when it cannot be read."""
        pull = None
        with suppress(Refused, OSError, http.client.HTTPException, ValueError):
            pull = self.ctx.api.pull(self.repo, self.number)
        return pull if isinstance(pull, dict) else {}

    def _drop(self) -> None:
        with suppress(OSError):  # a record left behind is looked up again; what GitHub did is what matters
            self.ctx.merges.drop(self.repo, self.number)

    def _say(self, *lines: str) -> str:
        return "\n".join([*self.notes, *lines])

    def _merged(self, *, ours: bool, commit: object = None) -> str:
        pull = self._pull()
        self._drop()
        commit = commit if isinstance(commit, str) else pull.get("merge_commit_sha")
        base, head = _in(pull, "base", "ref"), _in(pull, "head", "sha")
        into = (f" into {ci.field(base)}" if base else "") + (f" as {ci.field(commit)[:12]}" if commit else "")
        self.ctx.note(merge="merged", merge_sha=ci.field(commit) if commit else None)
        if not ours and head not in (None, self.sha):
            return self._say(
                f"Another commit of {self.what}, {ci.field(head)[:12]}, was merged{into}, not {self.sha[:12]}. This "
                f"call did not merge it: {self.url}"
            )
        if ours:
            lines = [f"Merged {self.what}{into}: {self.url}"]
        else:
            lines = [f"{self._what()} is already merged{into}; this call did not merge it: {self.url}"]
        if not pull:
            lines.append("The gate could not read the pull request to see which commit and branch that was.")
        if self.rules.push_deploys:
            lines.append("This repo deploys on merge.")
        if self.delete:
            lines.append(self._delete_branch(pull))
        return self._say(*lines)

    def _delete_branch(self, pull: dict) -> str:
        source, branch = _in(pull, "head", "repo", "full_name"), _in(pull, "head", "ref")
        if not isinstance(source, str) or source.lower() != self.repo.lower() or not isinstance(branch, str):
            return "The branch is left: GitHub does not name it as one of this repo's."
        try:
            if self.ctx.api.branch(self.repo, branch) is None:
                return f"{ci.field(branch)} is already gone from {self.repo}."
            return self.ctx.delete(branch)
        except Exception as e:  # the merge stands, whatever happens to the branch
            return f"The branch is left: {e}"

    def _enqueued(self) -> str:
        self._drop()
        self.ctx.note(merge="enqueued")
        head = _in(self._pull(), "head", "sha")
        other = f" Its head is now {ci.field(head)[:12]}, not {self.sha[:12]}." if head not in (None, self.sha) else ""
        return self._say(
            f"{self._what()} is in the merge queue, not merged yet.{other} Read the pull request later to see whether "
            f"it merged: {self.url}"
        )

    def _what(self) -> str:
        return self.what[0].upper() + self.what[1:]

    def _unknown(self) -> str:
        """GitHub's answer left it open, so the pull request itself is asked."""
        pull = self._pull()
        if pull.get("merged") is True:
            return self._merged(ours=_in(pull, "head", "sha") == self.sha)
        self.ctx.note(merge="unknown")
        return self._say(
            f"The outcome is unknown: GitHub may still be merging {self.what}. Call again with the same arguments to "
            f"check: {self.url}"
        )
