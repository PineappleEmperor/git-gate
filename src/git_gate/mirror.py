"""The gate's own bare mirror of each GitHub repo, where all of its git work happens.

Agent git data arrives only as a bundle file already copied into gate storage. It is unbundled
here with the gate's global config (transfer.fsckObjects on, so every object is re-hashed; hooks
off; replace refs ignored), and nothing an agent wrote is ever read as config or followed as a
path. Methods do not lock: callers hold `lock(repo)` around each sequence of calls.
"""

import os
import re
import shutil
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from git_gate import Refused
from git_gate.config import REPO_RE, Rules
from git_gate.gitops import MAX_STDERR, Git

MAX_HAVE = 1000
INIT_TIMEOUT = 60
INCOMING = "refs/gate/incoming/"
HANDOVER_REF = re.compile(r"refs/gate/handover/[0-9]+")  # identifier patterns: fullmatch only
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
ALGORITHMS = {40: "sha1", 64: "sha256"}  # GitHub's hash algorithms, by the length of their object ids
SYMLINK = "120000"
LINK_MODES = (SYMLINK, "160000")  # symlink, gitlink
FILE_MODES = ("100644", "100755")
MAX_HOPS = 40  # symlinks followed from one link, as many as Linux follows
MAX_WALKS = 10_000  # paths followed in all, which links that differ only in case can multiply
WORKFLOWS = ".github/workflows/"
# A workflow step or job that uses an action or reusable workflow at a ref: fullmatch only. Nothing
# that means anything to a shell or to YAML fits in the ref or the comment.
USES = re.compile(
    r"(?P<lead>\s*(?:-\s+)?uses:\s+)(?P<quote>[\"']?)(?P<name>[\w.-]+/[\w./-]+)@(?P<ref>[\w./-]+)(?P=quote)"
    r"(?:[ \t]+#[ \t]*[\w./ -]*)?[ \t]*",
    re.ASCII,
)
MISSING_PREREQS = ("lacks these prerequisite commits", "Repository lacks")
BUNDLE_HOWTO = "git bundle create <file> {branch} --not --remotes=origin"
FIRST_PUSH_HOWTO = "The first-push bundle must hold {branch}'s complete history; make it with: {command}"
FIRST_PUSH_COMMAND = "git bundle create <dir>/.tmp/{branch}.bundle {branch}"


@dataclass(frozen=True)
class Protected:
    """What `Mirror.protected_changes` found: every protected file, and the commits whose own diffs hit one.

    `stale` holds the files among them that the branch never changed: they differ only because the
    default branch changed them after the fork, so the fix is a rebase, not a handover.
    """

    files: tuple[str, ...]
    commits: tuple[str, ...]
    stale: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return self.files != ()


@dataclass(frozen=True)
class MergeChanges:
    """What `Mirror.merge_changes` found: the protected files a merge changes. `bumps` are the workflow
    files where it only moves `uses:` versions, which the caller may allow; `files` are all the others."""

    files: tuple[str, ...]
    bumps: tuple[str, ...]


class Mirror:
    def __init__(self, git: Git, state: Path):
        self.git = git
        self.state = state
        self.root = state / "mirrors"
        self.template = state / "template"

    # --- the mirror itself --------------------------------------------------------------

    def path(self, repo: str, algorithm: str = "sha1") -> Path:
        """state/mirrors/<owner>/<name>.git, created bare from the gate's empty template on first use,
        storing objects in `algorithm`. `use_algorithm` is what makes an existing mirror match GitHub."""
        if not REPO_RE.fullmatch(repo):
            raise Refused(f"'{repo}' is not an owner/name repository.")
        owner, name = repo.lower().split("/")
        path = self.root / owner / f"{name}.git"
        if not (path / "HEAD").is_file():
            self._create(path, algorithm)
        return path

    def _create(self, path: Path, algorithm: str) -> None:
        _algorithm(algorithm)
        self.root.mkdir(exist_ok=True, mode=0o700)
        path.parent.mkdir(exist_ok=True, mode=0o700)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.new")
        shutil.rmtree(tmp, ignore_errors=True)
        self.git.run(
            ["init", "--bare", "--quiet", f"--object-format={algorithm}", f"--template={self.template}", str(tmp)],
            timeout=INIT_TIMEOUT,
        )
        try:
            tmp.rename(path)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)  # another process made it first
            if not (path / "HEAD").is_file():
                raise Refused(f"Could not create the gate's mirror at {path}.") from None

    def algorithm(self, repo: str, rules: Rules) -> str:
        """The hash algorithm the mirror stores objects in: sha1 or sha256."""
        return self._git(repo, rules, ["rev-parse", "--show-object-format"]).stdout.strip()

    def use_algorithm(self, repo: str, algorithm: str, rules: Rules) -> None:
        """Make the mirror store objects in `algorithm`, the one GitHub's repository uses (or, for a first
        push, will use). A mirror in the other one is made again, empty: it holds only copies of GitHub's
        branches and passing refs, unless it keeps a handover's commit, which refuses."""
        _algorithm(algorithm)
        path = self.path(repo, algorithm)
        have = self.algorithm(repo, rules)
        if have == algorithm:
            return
        kept = self._git(repo, rules, ["for-each-ref", "--format=%(refname:lstrip=3)", "refs/gate/handover/"])
        if ids := kept.stdout.split():
            raise Refused(
                f"{repo} needs {algorithm} object IDs, but the gate's copy of it uses {have} and still keeps "
                f"handover {', '.join(ids)}. Run gitgatepush for it, or let it expire, then try again."
            )
        old = path.with_name(f".{path.name}.{os.getpid()}.old")
        shutil.rmtree(old, ignore_errors=True)
        path.rename(old)
        shutil.rmtree(old, ignore_errors=True)
        self._create(path, algorithm)

    def bundle_algorithm(self, bundle: Path, rules: Rules) -> str:
        """The hash algorithm of a bundle's objects, read from the length of the commit IDs it lists."""
        bundle = self._stored_file(bundle)
        listed = self.git.run(["bundle", "list-heads", str(bundle)], timeout=rules.git_timeout, check=False)
        lengths = {len(line.split(" ", 1)[0]) for line in listed.stdout.splitlines() if line}
        if listed.returncode != 0 or len(lengths) != 1 or (length := lengths.pop()) not in ALGORITHMS:
            raise Refused(f"{bundle.name} is not a git bundle:\n{_tail(listed.stderr)}")
        return ALGORITHMS[length]

    @contextmanager
    def lock(self, repo: str):
        with self.git.lock(f"mirror:{repo.lower()}"):
            yield

    def _git(
        self, repo: str, rules: Rules, args: list[str], *, token: str | None = None, check: bool = True,
        stdin: str | None = None, binary: bool = False,
    ) -> subprocess.CompletedProcess:  # fmt: skip
        return self.git.run(
            args, timeout=rules.git_timeout, token=token, git_dir=self.path(repo), check=check, stdin=stdin,
            binary=binary,
        )  # fmt: skip

    def _heads(self, repo: str, rules: Rules) -> dict[str, str]:
        out = self._git(repo, rules, ["for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/"]).stdout
        return {ref.removeprefix("refs/heads/"): sha for sha, ref in (line.split(" ", 1) for line in out.splitlines())}

    # --- GitHub -------------------------------------------------------------------------

    def sync(self, repo: str, token: str, rules: Rules, algorithm: str) -> dict[str, str]:
        """Make the mirror's branches exactly GitHub's; return branch -> sha. `algorithm` is the hash
        algorithm GitHub says the repository uses (GitHub.hash_algorithm)."""
        self.use_algorithm(repo, algorithm, rules)
        refspec = "+refs/heads/*:refs/heads/*"
        args = ["fetch", "--prune", "--no-tags", "--no-write-fetch-head", self.git.url(repo), refspec]
        self._git(repo, rules, args, token=token)
        return self._heads(repo, rules)

    def push(self, repo: str, sha: str, branch: str, token: str, rules: Rules) -> subprocess.CompletedProcess:
        """Push one verified commit to a branch on GitHub. Never forced; the caller reads the result."""
        self.git.check_branch(branch, rules)
        return self._git(
            repo, rules,
            ["push", "--porcelain", "--no-verify", "--no-follow-tags", self.git.url(repo),
             f"{_oid(sha)}:refs/heads/{branch}"],
            token=token, check=False,
        )  # fmt: skip

    # --- bundles ------------------------------------------------------------------------

    def import_bundle(self, repo: str, bundle: Path, branch: str, rules: Rules, *, complete: bool = False) -> str:
        """Unbundle refs/heads/<branch> into refs/gate/incoming/<branch>; return its commit.

        With `complete`, the bundle must hold the branch's whole history (a repo's first push): one that
        builds on other commits is refused, even when this mirror happens to hold them.

        Call after `sync`, so prerequisites the bundle needs from GitHub are already here. The
        bundle must be a regular file in gate storage: git would read a directory as a repository.
        """
        bundle = self._stored_file(bundle)
        self.git.check_branch(branch, rules)
        ref = f"refs/heads/{branch}"
        listed = self._git(repo, rules, ["bundle", "list-heads", str(bundle)], check=False)
        if listed.returncode != 0:
            raise Refused(f"{bundle.name} is not a git bundle:\n{_tail(listed.stderr)}")
        heads = [line.split(" ", 1) for line in listed.stdout.splitlines() if line]
        if len(heads) != 1 or len(heads[0]) != 2 or heads[0][1] != ref:
            held = ", ".join(h[-1] for h in heads) or "none"
            raise Refused(
                f"The bundle must hold exactly one ref, {ref}; it holds {held}. Make it with:\n\n"
                + BUNDLE_HOWTO.format(branch=branch)
            )
        sha = _oid(heads[0][0])
        have = self.algorithm(repo, rules)
        if ALGORITHMS[len(sha)] != have:
            raise Refused(
                f"The bundle holds {ALGORITHMS[len(sha)]} commits, but {repo} uses {have} object IDs. Make the "
                f"bundle in a clone of {repo} made with the gate's clone tool."
            )

        verify = self._git(repo, rules, ["bundle", "verify", str(bundle)], check=False)
        said = verify.stdout + verify.stderr
        # Anything else that fails to verify is not a bundle at all; the refusals below say why.
        if complete and "complete history" not in said and (verify.returncode == 0 or "prerequisite" in said):
            command = FIRST_PUSH_COMMAND.format(branch=branch)
            raise Refused(FIRST_PUSH_HOWTO.format(branch=branch, command=command))
        if verify.returncode != 0:
            if any(s in verify.stderr for s in MISSING_PREREQS):
                missing = re.findall(r"\b[0-9a-f]{40,64}\b", verify.stderr)
                raise Refused(
                    f"The bundle builds on commits GitHub does not have ({', '.join(c[:12] for c in missing[:5])}), "
                    "usually because an origin/* branch in your clone is stale. To fix it, run the gate's fetch "
                    "and the git fetch --prune command it gives you, which makes origin/* exactly GitHub's "
                    "branches, then recreate the bundle with:\n\n" + BUNDLE_HOWTO.format(branch=branch)
                )
            raise Refused(f"The bundle does not verify:\n{_tail(verify.stderr)}")

        self._clear_incoming(repo, rules)
        fetched = self._git(
            repo, rules,
            ["-c", "protocol.file.allow=always", "fetch", "--no-tags", "--no-write-fetch-head", str(bundle),
             f"{ref}:{INCOMING}{branch}"],
            check=False,
        )  # fmt: skip
        if fetched.returncode != 0:
            self._clear_incoming(repo, rules)
            raise Refused(f"git rejected the bundle's contents:\n{_tail(fetched.stderr)}")
        got = self._git(repo, rules, ["rev-parse", "--verify", "--quiet", f"{INCOMING}{branch}"], check=False)
        kind = self._git(repo, rules, ["cat-file", "-t", sha], check=False).stdout.strip()
        if got.stdout.strip() != sha or kind != "commit":
            self._clear_incoming(repo, rules)
            raise Refused(f"{ref} in the bundle must point at a commit; it points at a {kind or 'missing'} object.")
        return sha

    def _stored_file(self, bundle: Path) -> Path:
        """The bundle's real path, if it is a regular file (not a symlink) inside the state dir."""
        if not bundle.is_absolute():
            raise Refused("The bundle path must be absolute.")
        try:
            st = os.lstat(bundle)
        except OSError as e:
            raise Refused(f"Cannot read the bundle at {bundle}: {e.strerror}.") from None
        if not stat.S_ISREG(st.st_mode):
            raise Refused(f"The bundle at {bundle} must be a regular file.")
        real = bundle.resolve()
        if not real.is_relative_to(self.state.resolve()):
            raise Refused(f"The bundle at {bundle} is not in the gate's storage.")
        return real

    def _clear_incoming(self, repo: str, rules: Rules) -> None:
        refs = self._git(repo, rules, ["for-each-ref", "--format=%(refname)", INCOMING]).stdout.split()
        if refs:
            self._git(repo, rules, ["update-ref", "--stdin"], stdin="".join(f"delete {r}\n" for r in refs))

    def export_bundle(self, repo: str, out: Path, have: list[str], rules: Rules) -> bool:
        """Write every branch to `out`, leaving out the history below each known `have` commit.

        The bundle always lists exactly the mirror's refs/heads/*, so a `git fetch --prune` from it
        makes origin/* equal GitHub's branches: a have list names commits, not branches, so it can
        never show that the agent's refs already match. The haves' parents are excluded, not the
        haves, so a branch whose tip the agent already has still carries its ref; if that would
        still drop a branch (a tip below a have's parents), the bundle is written in full instead.
        Malformed or unknown `have` entries are skipped. False, and no file, only without branches.
        """
        if len(have) > MAX_HAVE:
            raise Refused(f"have lists {len(have)} SHAs; the gate takes at most {MAX_HAVE}.")
        if not out.is_absolute():
            raise Refused("The output path must be absolute.")
        heads = self._heads(repo, rules)
        if not heads:
            return False
        parents = [f"{h}^@" for h in self._known_commits(repo, have, rules)]
        if parents:
            made = self._git(repo, rules, ["bundle", "create", "--quiet", str(out), "--branches", "--not", *parents],
                             check=False)  # fmt: skip
            if made.returncode == 0 and self._bundle_refs(repo, out, rules) == {f"refs/heads/{b}" for b in heads}:
                return True
        self._git(repo, rules, ["bundle", "create", "--quiet", str(out), "--branches"])
        return True

    def _bundle_refs(self, repo: str, bundle: Path, rules: Rules) -> set[str]:
        out = self._git(repo, rules, ["bundle", "list-heads", str(bundle)]).stdout
        return {line.split(" ", 1)[-1] for line in out.splitlines() if line}

    def _known_commits(self, repo: str, have: list[str], rules: Rules) -> list[str]:
        wanted = list(dict.fromkeys(h for h in have if isinstance(h, str) and OID.fullmatch(h)))
        if not wanted:
            return []
        out = self._git(
            repo, rules, ["cat-file", "--batch-check=%(objectname) %(objecttype)"], stdin="\n".join(wanted) + "\n"
        ).stdout
        return [parts[0] for parts in (line.split(" ") for line in out.splitlines()) if parts[-1] == "commit"]

    # --- history ------------------------------------------------------------------------

    def is_ancestor(self, repo: str, a: str, b: str, rules: Rules) -> bool:
        proc = self._git(repo, rules, ["merge-base", "--is-ancestor", _oid(a), _oid(b)], check=False)
        if proc.returncode not in (0, 1):
            raise Refused(f"git merge-base failed:\n{_tail(proc.stderr)}")
        return proc.returncode == 0

    def merge_base(self, repo: str, a: str, b: str, rules: Rules) -> str | None:
        proc = self._git(repo, rules, ["merge-base", _oid(a), _oid(b)], check=False)
        if proc.returncode not in (0, 1):
            raise Refused(f"git merge-base failed:\n{_tail(proc.stderr)}")
        return proc.stdout.strip() or None

    def new_commits(self, repo: str, sha: str, base: str | None, rules: Rules) -> list[str]:
        """Commits reachable from sha but not from base (all of them when base is None)."""
        args = ["rev-list", _oid(sha), *(["--not", _oid(base)] if base else [])]
        return self._git(repo, rules, args).stdout.split()

    def commit_messages(self, repo: str, sha: str, rules: Rules) -> list[tuple[str, int, str]]:
        """(sha, parent count, message) of the commits reachable from sha and from no mirror branch, oldest first.

        After sync the mirror's branches are GitHub's branches; pushed commits sit under refs/gate/incoming/.

        Reads the raw objects, so a message that is not UTF-8, or a header naming another
        encoding, is refused here rather than decoded with replacements and checked as if it were text.
        """
        shas = self._git(repo, rules, ["rev-list", "--reverse", _oid(sha), "--not", "--branches"]).stdout.split()
        if not shas:
            return []
        # Bytes, not text: git's sizes count bytes, and the text pipe would turn CR and CRLF into LF.
        data = self._git(repo, rules, ["cat-file", "--batch"], stdin="\n".join(shas) + "\n", binary=True).stdout
        found, at = [], 0
        for _ in shas:
            end = data.index(b"\n", at)
            name, _kind, size = data[at:end].decode("ascii").split(" ")  # rev-list names only commits
            body = data[end + 1 : end + 1 + int(size)]
            at = end + 1 + int(size) + 1  # the newline after each object
            head, _, text = body.partition(b"\n\n")
            lines = head.split(b"\n")
            for line in lines:
                if line.startswith(b"encoding ") and line[9:].strip().lower() not in (b"utf-8", b"utf8"):
                    raise Refused(_not_utf8(name, "its encoding header names another encoding"))
            try:
                message = text.decode("utf-8")
            except UnicodeDecodeError:
                raise Refused(_not_utf8(name, "its message has bytes that are not UTF-8")) from None
            parents = 0
            for line in lines[1:]:  # git reads the parent lines straight after `tree`, and no others
                if not line.startswith(b"parent "):
                    break
                parents += 1
            found.append((name, parents, message))
        return found

    def fork_point(self, repo: str, sha: str, default_tip: str | None, rules: Rules) -> str | None:
        """Where sha leaves the default branch: their merge-base, or None without a tip or common history."""
        return self.merge_base(repo, sha, default_tip, rules) if default_tip else None

    def protected_changes(
        self, repo: str, sha: str, remote: str | None, default_tip: str | None, patterns, rules: Rules
    ) -> Protected:
        """Every file under a handover pattern that pushing sha would change: the only such decision.

        - Commits new to both the branch (`remote`) and the default branch (`default_tip`) are diffed
          one by one (merges dense-combined, `--cc`); what the default branch holds is the user's.
        - `--cc` hides a merge that keeps one parent's older file, so the trees are compared too: a
          protected path counts when it differs from the default branch's current tip (the empty
          tree without one) and, when the branch exists, from the branch on GitHub.
        - Every symlink or gitlink in sha's tree that can lead into a handover path counts, changed
          by this push or not, since an edit through it is an edit of what it reaches.
        - A file found only by the tree check, which no new commit touches and which is the same at
          the fork point (merge-base of sha and `default_tip`) as at sha, is also `stale`: the
          default branch changed it after the fork. Links are never stale; rebasing keeps them.

        Nothing here depends on what the bundle claimed: only sha, remote and default_tip.
        """
        shas = self._git(
            repo, rules, ["rev-list", "--reverse", _oid(sha), *_not(comparison(remote, default_tip))]
        ).stdout.split()
        files, hit = set(), set()
        if shas:
            out = self._git(
                repo, rules,
                ["diff-tree", "--stdin", "-z", "-r", "--no-renames", "--name-only", "--cc", "--root"],
                stdin="\n".join(shas) + "\n",
            ).stdout  # fmt: skip
            wanted, current = set(shas), None
            for token in (t for t in out.split("\0") if t):
                if token in wanted:
                    current = token  # diff-tree names each commit before its paths
                elif protected(token, patterns):
                    files.add(token)
                    hit.add(current or shas[0])  # a path before any commit: unexpected framing, blame one
        net = self._changed(repo, default_tip or self._empty_tree(repo, rules), sha, patterns, rules)
        if net and remote:
            net &= self._changed(repo, remote, sha, patterns, rules)
        links = {p for p in self._links(repo, sha, rules) if reaches(p, patterns)}
        stale = net - files - links
        fork = self.fork_point(repo, sha, default_tip, rules) if stale else None
        stale = stale - self._changed(repo, fork, sha, patterns, rules) if fork else set()
        files |= net | links
        return Protected(tuple(sorted(files)), tuple(c for c in shas if c in hit), tuple(sorted(stale)))

    def _changed(self, repo: str, a: str, b: str, patterns, rules: Rules) -> set[str]:
        """The protected paths that differ between two commits (or trees)."""
        out = self._git(
            repo, rules,
            ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", _oid(a), _oid(b)],
        ).stdout  # fmt: skip
        return {p for p in out.split("\0") if p and protected(p, patterns)}

    def _empty_tree(self, repo: str, rules: Rules) -> str:
        return self._git(repo, rules, ["hash-object", "-t", "tree", "--stdin"], stdin="").stdout.strip()

    def _links(self, repo: str, sha: str, rules: Rules) -> list[str]:
        """Paths of the symlinks (120000) and gitlinks (160000) in sha's tree."""
        out = self._git(repo, rules, ["ls-tree", "-r", "-z", "--full-tree", _oid(sha)]).stdout
        return [path for meta, _, path in (e.partition("\t") for e in out.split("\0")) if meta[:6] in LINK_MODES]

    # --- merging a branch into the default branch -----------------------------------------

    def merge_changes(self, repo: str, sha: str, default_tip: str, patterns, rules: Rules) -> MergeChanges:
        """The protected files that merging `sha` into the default branch would change there.

        The merge is made here, as a tree, and compared with the default branch's tip, so what counts
        is what main would get: an edit that follows main's rename into the workflows, or an old file
        that criss-cross history brings back, is found, and a file only main changed is not.

        A path is protected when a handover pattern covers it; when it is a symlink or gitlink that
        can reach one; and when a protected symlink leads to it (`_link_targets`). A conflict is refused.
        """
        sha, tip = _oid(sha), _oid(default_tip)
        merged = self._git(repo, rules, ["merge-tree", "--write-tree", "--no-messages", tip, sha], check=False)
        if merged.returncode == 1:
            raise Refused(f"{sha[:12]} conflicts with the default branch at {tip[:12]}.")
        if merged.returncode != 0:
            raise Refused(f"git merge-tree failed:\n{_tail(merged.stderr)}")
        tree = _oid(merged.stdout.partition("\n")[0])
        raw = self._git(
            repo, rules, ["diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", tip, tree]
        ).stdout
        entries = raw.split("\0")
        targets = self._link_targets(repo, tip, patterns, rules)
        files, bumps = [], []
        for meta, path in zip(entries[::2], entries[1::2], strict=False):
            old_mode, new_mode, old, new, _ = meta.removeprefix(":").split(" ")
            link = old_mode in LINK_MODES or new_mode in LINK_MODES
            covered = protected(path, patterns)
            if not (
                covered
                or any(_leads_to(t, path) or (link and _leads_to(path, t)) for t in targets)
                or (link and reaches(path, patterns))
            ):
                continue
            bump = (
                path.startswith(WORKFLOWS)
                and old_mode == new_mode
                and old_mode in FILE_MODES
                and _only_versions(self._blob(repo, old, rules), self._blob(repo, new, rules))
            )
            (bumps if bump else files).append(path)
        return MergeChanges(tuple(sorted(files)), tuple(sorted(bumps)))

    def _blob(self, repo: str, oid: str, rules: Rules) -> str:
        return self._git(repo, rules, ["cat-file", "blob", _oid(oid)]).stdout

    def _link_targets(self, repo: str, tip: str, patterns, rules: Rules) -> set[str]:
        """Every path that a protected symlink in `tip` leads through or to, existing or not.

        Links are followed to the end, one path component at a time, so linked folders on the way
        count, and in any case: where names differ only in case, through each of them. A target
        outside the repository is no path in it, and a loop is refused.
        """
        links: dict[str, str] = {}
        named: dict[str, list[str]] = {}  # case-folded path -> the links of that name
        for entry in self._git(repo, rules, ["ls-tree", "-r", "-z", "--full-tree", tip]).stdout.split("\0"):
            meta, _, path = entry.partition("\t")
            if meta[:6] == SYMLINK:
                links[path] = meta.split(" ")[2]
                named.setdefault(path.casefold(), []).append(path)
        contents: dict[str, str] = {}

        def target(path: str) -> str:
            if path not in contents:
                contents[path] = self._blob(repo, links[path], rules)
            return contents[path]

        found: set[str] = set()
        # Walks not finished yet: the link each began at, where it is, what is left of the path, its hops.
        walks = [
            (start, start.split("/")[:-1], target(start).split("/"), 1)
            for start in links
            if (protected(start, patterns) or reaches(start, patterns)) and not target(start).startswith("/")
        ]
        steps = 0
        while walks:
            start, at, todo, hops = walks.pop()
            steps += 1
            if hops > MAX_HOPS or steps > MAX_WALKS:
                raise Refused(f"{start} is a symlink loop on the default branch, or leads through too many links.")
            while todo:
                part, todo = todo[0], todo[1:]
                if part in ("", "."):
                    continue
                if part == "..":
                    if not at:
                        break
                    at = at[:-1]
                    continue
                here = "/".join([*at, part])
                through = named.get(here.casefold())
                if not through:
                    at = [*at, part]
                    continue
                found.update(through)
                for link in through:
                    if not target(link).startswith("/"):
                        walks.append((start, link.split("/")[:-1], target(link).split("/") + todo, hops + 1))
                break
            else:
                found.add("/".join(at))
        return found

    # --- handover refs ------------------------------------------------------------------

    def keep(self, repo: str, ref: str, sha: str, rules: Rules) -> None:
        """Pin a refused push's commit under refs/gate/handover/<id> until the user runs it."""
        self._git(repo, rules, ["update-ref", _handover_ref(ref), _oid(sha)])

    def drop(self, repo: str, ref: str, rules: Rules) -> None:
        self._git(repo, rules, ["update-ref", "-d", _handover_ref(ref)])


def protected(path: str, patterns) -> bool:
    """Whether `path` (as git prints it) is under a canonical handover pattern, ignoring case.

    A pattern covers what it names and everything below it, as a gitignore directory rule does:
    `path` or any of its leading parts must `full_match` it. Patterns are anchored at the root.
    """
    parts = path.casefold().split("/")
    prefixes = [PurePosixPath("/".join(parts[:k])) for k in range(1, len(parts) + 1)]
    return any(pattern == "**" or any(p.full_match(pattern) for p in prefixes) for pattern in patterns)


def reaches(path: str, patterns) -> bool:
    """Whether a symlink or gitlink at `path` can lead into a handover path.

    True when `path` is protected itself, or matches a leading part of a pattern: for
    `skills/*/skill.md` that is `skills` or `skills/*`. A pattern starting with `**` is reached by
    every link.
    """
    if protected(path, patterns):
        return True
    p = PurePosixPath(path.casefold())
    for pattern in patterns:
        parts = pattern.split("/")
        if parts[0] == "**" or any(p.full_match("/".join(parts[:k])) for k in range(1, len(parts) + 1)):
            return True
    return False


def _leads_to(target: str, path: str) -> bool:
    """Whether `path` is `target` or below it, ignoring case; "" is the repository's root."""
    target, path = target.casefold(), path.casefold()
    return target in ("", path) or path.startswith(f"{target}/")


def _only_versions(old: str, new: str) -> bool:
    """Whether two workflow texts differ only in the refs, and their comments, of `uses:` lines."""
    before, after = old.split("\n"), new.split("\n")
    if len(before) != len(after):
        return False
    for a, b in zip(before, after, strict=True):
        if a == b:
            continue
        was, now = USES.fullmatch(a), USES.fullmatch(b)
        if not was or not now or was.group("lead", "quote", "name") != now.group("lead", "quote", "name"):
            return False
    return True


def comparison(remote: str | None, default_tip: str | None) -> tuple[str, ...]:
    """The commits a push is compared with: the branch on GitHub and the default branch's tip.

    No other branch ever is: agents can push those, so they are no trusted base.
    """
    return tuple(_oid(c) for c in (remote, default_tip) if c)


def _not(exclude: tuple[str, ...]) -> list[str]:
    return ["--not", *exclude] if exclude else []


def _algorithm(value: object) -> str:
    if value not in ALGORITHMS.values():
        raise Refused(f"{value!r} is not a hash algorithm GitHub uses (sha1 or sha256).")
    return value


def _oid(value: str) -> str:
    if not isinstance(value, str) or not OID.fullmatch(value) or not value.strip("0"):
        raise Refused(f"{value!r} is not a commit SHA.")
    return value


def _handover_ref(ref: str) -> str:
    if not HANDOVER_REF.fullmatch(ref):
        raise Refused(f"{ref!r} is not a refs/gate/handover/<id> ref.")
    return ref


def _not_utf8(sha: str, why: str) -> str:
    return f"Not pushed: commit {sha[:12]} is not UTF-8 text ({why}). Re-make it with a UTF-8 message and push again."


def _tail(text: str) -> str:
    return text.strip()[-MAX_STDERR:]
