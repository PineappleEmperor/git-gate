# git-gate: design brief

Agreed 2026-10-24 in a claude-skills session that diagnosed the sandbox proxy.

## Goal

No GitHub token, and no placeholder for one, inside the Claude Code sandbox. Agents still clone,
fetch, push, prune branches and use `gh`, through an MCP server that runs outside the sandbox and
holds the token.

## Why the alternatives were rejected

| Approach | Reason rejected |
|---|---|
| `sandbox.credentials` mask + `tlsTerminate` (current managed setup) | The proxy substitutes placeholders in request bodies, so an endpoint that echoes its input returns the real token (giantswarm/beekeeper#389). Placeholder still lives in the sandbox. |
| Mask for git over HTTPS | Basic auth is base64; the proxy never substitutes inside it (anthropics/claude-code#95752, open). |
| Masked token file under `~` | Not mounted under a read-denied path. Confirmed here: `~/.config/claude-git-token` is not readable in the sandbox. |
| `credential.helper store` | Token in plaintext `~/.git-credentials`; whatever runs git can read it. Also read-denied by managed settings. |
| `excludedCommands` for git | git runs unsandboxed and executes repo-controlled config and hooks with the token. |
| agent-vault / airlock-cred-proxy / mattolson agent-sandbox | Preview, archived 2026-10-20, or replaces the sandbox with Docker. |
| GitHub MCP server for `gh` work | No `gh run watch`; wrapping the real `gh` covers everything with one allowlist. |

## Layout

| Copy | Path | Writable by |
|---|---|---|
| Development | `~/git-gate` (own repo) | sandbox (via `allowWrite`) and the user |
| Live | `/opt/git-gate/releases/<sha>/`, `/opt/git-gate/current` symlink | root only |
| Token and rules | `~/.config/git-gate/` | user only; sandbox read-denied |
| MCP registration | user scope (`claude mcp add --scope user`), command under `/opt/git-gate/current` | user only |

The user installs a release by reviewing the diff, copying into `releases/`, and repointing
`current`. Rollback is repointing `current`. Nothing in the development copy ever runs outside the
sandbox.

## Tools

| Tool | Does | Rules |
|---|---|---|
| `clone(repo, path)` | Clones into an allowed workspace path. | Repo allowlist; path allowlist. |
| `fetch(repo)` | `git fetch` from an explicit `https://github.com/<owner>/<repo>.git` in the agent's repo. Agent merges or rebases locally. | Repo allowlist. |
| `push(repo, branch)` | Pushes the branch to the explicit URL. | Repo allowlist; never a protected branch; fast-forward only; refuses commits touching `.github/workflows/` with a handover message; no tags; no force. |
| `prune(repo, branch)` | Deletes a remote branch. | PR merged or closed; branch not protected. |
| `gh(repo, args)` | Runs the real `gh` with `-R <repo>` forced and the gate's own `GH_CONFIG_DIR`. | Subcommand allowlist (includes `run watch`); `gh api` GET-only or excluded. |
| `repo_setup(repo, description, topics, ruleset_file, bundle?, secrets?, policy_file?, hash_algorithm?)` | Validates and stores a setup request; answers with `gitgatesetup <id>`. | Write access to the repo; never calls GitHub. |
| `actions_policy(repo, policy_file)` | Validates and stores a policy-only setup request; answers with `gitgatesetup <id>`. | Write access to the repo; never calls GitHub. |

Force-push, tags, and workflow-file commits stay manual: the user pushes over SSH.

## Commit style on push

A repo that names a `commit_style` in `rules.toml` (see the README), or any repo when `ai_attribution`
is `"refuse"`, has its new commits checked inside `push`. The style is a `[commit_styles]` table of
that name, or else one of the styles built into `style.py` (`release-flow`, `release-flow-lenient`);
a table replaces a built-in of its name, and the loader warns that it does. The check sits after the bundle is imported
into the gate's mirror and after the stale-branch check, and before the handover decision.

- The commits are those reachable from the pushed commit and from no branch on GitHub (the mirror's
  heads after sync). The handover comparison in `protected_changes` is narrower, the branch and the
  default branch's tip only, because an agent can push any other branch. A branch stacked on another
  GitHub branch is charged only for its own commits: the other branch's commits are already on
  GitHub, where the agent can't reword them. Merge commits skip the style checks but not the
  attribution check. Messages are read from the mirror, after git has checked each object's hash,
  never from the agent's repository. A message that is not UTF-8, or has an `encoding` header other
  than UTF-8, is refused.
- A style problem is a plain refusal, not a handover. A handover asks the user to push commits the
  gate would refuse for an agent, and the user's `gitgatepush` is not checked, so keeping one would
  only send the user a commit the style rejects. The commits are not on GitHub, so the agent rewords
  them locally. This runs before the handover decision so that a push that also touches a handover
  path records no handover.
- Warnings never refuse. They follow the push's reply, and follow a handover refusal too.
- `pr_write` and `pr_merge` run the same checks on titles and bodies before any GitHub call. A squash
  body's `#` lines are checked too, because GitHub keeps them in the squash commit.

## Repo setup

Creating a repo and its settings needs administration rights the gate's token does not hold, so
`repo_setup` records a request and the user applies it with `gitgatesetup <id>`.

- No `gh` on this path: every call goes through `git_gate.github.GitHub` (`urllib`).
- Credential: a GitHub App user-to-server token from the OAuth device flow, requested at each run.
  It is never written to disk, logged or printed, and expires after 8 hours. It is revoked at the end
  of every run that obtained one, however the run ends. `device_login` hands the tokens to the run
  the moment GitHub sends them, before it returns, so an interrupt in between still leaves them to
  revoke; on the main thread, SIGINT, SIGHUP and SIGTERM are blocked from the token request until the
  tokens are handed over (at most the 30 s request timeout), so an interrupt while GitHub's answer is
  read lands after the hand-over. Revocation is two `POST https://api.github.com/credentials/revoke` requests with no
  `Authorization` header: `{"credentials": [<access token>]}`, then `{"credentials": [<refresh
  token>]}` once (the refresh token GitHub returns is never exchanged, only revoked). Each must
  answer 202; otherwise the run prints `GitHub refused the revocation (<status>).` or `GitHub refused
  the refresh token's revocation (<status>).` and the warning. When the first POST cannot reach
  GitHub, the refresh token's POST is still sent, and nothing is confirmed. SIGHUP and SIGTERM end a
  run as Ctrl-C does, so they revoke too, unless the signal was already ignored (`nohup`), which
  stays so. Both, and SIGINT, are blocked with `pthread_sigmask` while the handlers go in and come
  out. The restore's block is the first statement of the run's last `finally`, retried until it
  holds, so a hangup that lands just before it (whose handler `pthread_sigmask` runs) cannot skip
  it: the handlers always come back and the mask always returns to what it was. The run's exit
  code is fixed before its audit line is written, SIGHUP, SIGTERM and SIGINT are held back while
  the line is written (so it cannot be cut off), and an interrupt after that is dropped, so none
  escapes, or changes the exit code, after the run has audited. Once both POSTs answered 202, the run calls
  `GET /user` with the access token, up to 6 times 5 seconds apart, and says
  `Signed out: GitHub revoked this run's token.` only once that answers 401.
  Otherwise it prints a warning with the page to revoke it by hand. Neither token reaches stdout,
  `audit.log` or `errors.log`. Output that cannot be written (a hung-up terminal, a closed stdout)
  is dropped, so the run still revokes and audits.
- App: one private app per user, registered once by `gitgatesetup --register` through the manifest
  flow and installed on All repositories. Permissions are `administration: write` and
  `metadata: read`; no webhook. Only `client_id`, `slug` and `owner` are kept, in
  `~/.config/git-gate/setup-app.json`; the client secret, private key and webhook secret are dropped
  unread.
- The gate's own token is unchanged. `repo_setup` stores the request under `<state>/setups/<id>.json`
  (14-day expiry, as handovers) after checking the description (one line, at most 350 characters),
  topics (1-20) and ruleset file (a plain branch ruleset for the default branch, at most 64 KiB). A
  request with a first push takes its handover's creation time, so it expires no later than the
  handover. `gitgatesetup` runs the same checks again on the stored record (repo name, description,
  topics, ruleset, secrets), and requires a `created` time that is finite and no more than 60 s in
  the future (so a tampered time cannot stop expiry); it refuses one that fails:
  `Setup <id> is unreadable: <reason>`. The id-less listing runs the same checks and shows such a
  record as `<id>: (unreadable)`, without its contents. A record that does not parse, or whose created time is NaN or
  infinite, has no time to expire by, so the purge removes it, with its lock file, once the file's
  mtime is older than the 14-day expiry.
- One run per setup: a run holds an exclusive, non-blocking `flock` on `<state>/setups/<id>.lock`
  (0600) from before sign-in until it has audited. A second run is refused before sign-in with
  `Setup <id> is already running.` Closing a setup removes its lock file.
- Order, in one run: when the setup holds a first push, `gitgatesetup` applies, behind one `Apply?`:
  create the repo, description and Issues, topics, dependency graph, push `main`, ruleset, Actions
  policy. The policy does not wait for `main` (it names workflow files, which need not exist), and it
  comes last because applying stops at the first refusal: a refused policy never holds back `main`
  or its ruleset. The ruleset
  goes on after the push lands, so its required checks never refuse it. With `main` already on GitHub
  and no handover, the ruleset applies in that run. Without a first push (or once its handover is
  gone) and with no `main` on GitHub, the ruleset is deferred, the setup stays open, and the user
  re-runs after `gitgatepush`. When the handover was pushed but GitHub does not show `main` yet, the
  ruleset line says `deferred: main was pushed; GitHub does not show it yet. Re-run in a moment:
  gitgatesetup <id>`. A handover record is gone both once pushed and once purged on expiry; a gone
  handover of a setup within 5 minutes of its own expiry (the setup expires with its handover) is
  read as expired, and the ruleset line says `deferred: main does not exist yet, and handover <h>
  with its first push has expired; ask the agent for a new repo_setup`.
- A live ruleset of the requested name is compared only when its shape is the one `gitgatesetup`
  reads (rules a list of objects with a text `type`, `parameters` an object, required checks a list
  of objects with a text `context`, `conditions.ref_name` an object of text-pattern lists,
  `bypass_actors` a list of objects). Any other shape counts as differing: its plan line shows
  `rules: unreadable → <wanted>` and `GitHub's copy has an unexpected shape; it is replaced whole.`,
  and Apply replaces it.
- The first push is a push handover: `repo_setup(..., bundle=<path>)` keeps the bundle's commit as a
  refused `push` keeps one, in the gate's mirror under `refs/gate/handover/<id>`, with the files under
  handover paths recorded; the setup records the handover id. The kept screen is shown before `Apply?`.
  `gitgatepush <id>` still works on it, and whichever runs first pushes it. `gitgatesetup` pushes it
  only while its record names the setup's repo, branch `main`, no base and no lease, and only the
  record it showed: one that changes before the push is refused. A record that is unreadable, or is
  not that push, is named on the `main` line (`the handover cannot be used: <reason>`) and left for
  `gitgatepush`; the ruleset is then deferred.
  The branch is always `main`, and the bundle must hold the complete history (no prerequisites), because the gate does not sync from a
  repo that may not exist yet.
- `gitgatesetup` never overwrites a branch: if `main` exists on GitHub the push item is `already
  set`, whatever its commit. The kept handover is left for `gitgatepush` and the ruleset applies.
- Actions secrets: `repo_setup(..., secrets=[names])` records 1-10 names (letters, digits and
  underscores, not starting with `GITHUB_`; shown upper-cased). `gitgatesetup` prints each with its
  settings link (`https://github.com/<repo>/settings/secrets/actions/new`) at the end of every run.
  The app has no `secrets` permission and cannot read them, so a reminder never keeps a setup open.
- Actions policies: `repo_setup(..., policy_file=<path>)` adds one to a full setup, and
  `actions_policy(repo, policy_file)` records a policy-only setup. `check_policy` accepts only keys
  `name`, `enforcement`, `conditions`, `rules`; a one-line name of at most 100 characters that does
  not start or end with spaces (GitHub may trim it, and a trimmed name would never be found again);
  enforcement `active`; `conditions` holding only `workflow_path`, whose `include` lists 1-20 unique
  `.github/workflows/<file>.yml|.yaml` paths (`<file>` of letters, digits, `.`, `_`, `-`, no `..`) and
  whose `exclude` is `[]`; and exactly one `restrict_action_events` rule whose parameters hold only
  `allowed_events`, 1-20 unique names of lowercase letters and `_`. A record is full (description,
  topics and ruleset; policy, handover and secrets optional) or policy-only (the policy and nothing
  else); the recheck refuses any other shape.
- Finding a policy: `GET /repos/{repo}/actions/policies?has_parents=false`, all pages, entries whose
  `name` equals the request's; `source_type` is not checked (its value is not documented). In a
  repository created in the same run the list is not read. None: POST. More than one: no apply, the
  line names the ids, the setup stays open. A match without an integer id: no apply (`has no usable
  id on GitHub; check it there`). None again in the read-back of a run that has just created it:
  `created; GitHub does not list it yet. Re-run in a moment`, with no second POST. One: read in full;
  it matches when name and enforcement are equal, it has one rule, `restrict_action_events`, whose
  events equal the request's as a set, `include` equals the request's as a set, `exclude` is empty,
  absent or null, and nothing else is set: no other condition, `workflow_path` key, rule key or
  parameter. Top-level keys GitHub adds (`id`, `source_type`, ...) are ignored. Otherwise a PUT of the
  full body, with a `removes:` line for other rules, the parts the gate never sets, events, files and
  exclusions it drops. A copy whose shape cannot be read is replaced whole. A 403 or 404 on either read leaves the item
  unapplied (`unreadable by the setup app (<status>); the app may lack a permission`), the other
  items go ahead and the setup stays open; a POST without the list could make a second policy of the
  same name. Nothing deletes a policy.
- A policy-only setup surveys only the repository and the policy. An absent repository is not
  created: its line says so, nothing is applied and the setup stays open. The listing shows
  `<id>  <repo>  Actions policy "<name>"`.
- No suspension: suspending an installation needs the app's JWT (private key), which is never kept;
  revocation is the control.
- A run: login, owner check, plan (`current → wanted`), `Apply? [y/N]`, apply (repository,
  description, Issues, topics, dependency graph, push `main`, ruleset, Actions policy), verify by reading back. The
  setup closes only when all of it verified. Exit 0 closed, 1 open, interrupted or refused, 2 usage.
  Each run writes one `audit.log` line (id, repo, outcome, revoked) and never the token. Outcomes:
  `closed`, `open`, `declined`, `interrupted` (stopped after applying had started: the run prints
  `Re-run: gitgatesetup <id>` and the setup stays open) and `refused`. A refusal while reading the
  changes back is `open`: the run prints `Reading the changes back failed: <reason>` and
  `Setup <id> stays open. Re-run: gitgatesetup <id>`. A plan with nothing to apply and something
  left is not repeated under `Not done yet:`; the run ends `Setup <id> stays open: nothing above can
  be applied now. Fix what it names, then run gitgatesetup <id> again.`
- Hash algorithm: `repo_setup` records `sha1`, `sha256` or none. With a bundle it is the bundle's,
  read from the length of the commit ID `git bundle list-heads` prints (40 or 64), and a
  `hash_algorithm` that differs is refused; the mirror is switched to that format before the bundle is
  imported. An absent repository is created with `hash_algorithm` in the `POST /user/repos` body, sent
  only when the request names one. For an existing repository the survey reads
  `GET /repos/{repo}/hash-algorithm`, only when the request names one; a different answer is an item
  with no apply (`<have>, not <want>; GitHub cannot change it after creation`), and a pending first push
  becomes `not pushed: ...`. GitHub's docs name no permission for that endpoint, so a 403 or 404 leaves
  the item unread (`unreadable by the setup app (<status>); the app may lack a permission`), the setup
  open, and `main` free to go out. The gate's own token reads it (checked on github.com, December 2026).
- Personal account only: the repo owner must equal the signed-in user's `login`.
- Out of scope: reading or writing secret values, and local clone settings such as `core.hooksPath`.
- GitHub attributes changes to the user; the app's name appears only in their security log.

## SHA-256 repositories

GitHub lets a new repository use SHA-256 (preview, December 2026; `hash_algorithm` on repository
creation, fixed after). `git init` followed by `git fetch` from such a repository fails with
`mismatched algorithms`, while `git clone` follows the remote. The gate never runs `git clone`, so it
reads `GET /repos/{owner}/{repo}/hash-algorithm` with its token and passes `--object-format` to
`git init`: for an agent's clone on every `clone` call, and for its mirror before every sync
(`fetch`, `push`, `pr_merge`). A mirror in the other format holds only copies of GitHub's branches,
so it is deleted and made again, empty. One that keeps a handover's commit under
`refs/gate/handover/` is refused instead, until the handover is pushed or expires. A pushed bundle
whose commit ID length does not match the mirror's format is refused before it is verified. Commit
IDs are 40 or 64 hex digits wherever the gate checks one. The commit style check on `push` reads
commits by their full ID from `git cat-file --batch`, which works for either format.

## Running git in place safely

- Hooks never run: `-c core.hooksPath=/dev/null`, `--no-verify`. Pre-push checks run in the sandbox before the agent calls `push`.
- Global and system config replaced: `GIT_CONFIG_GLOBAL` points at a gate-owned file, `GIT_CONFIG_NOSYSTEM=1`.
- `.git/config` checked against a key allowlist on every call; remote URL must match the repo allowlist.
- `.git` must be a directory, not a `gitdir:` file. Repo path must be on the allowlist.
- Token passed to git through the environment at call time, never argv or a config file.
- Sandbox cannot change `.git/config` or `.git/hooks` (settings below), so the check cannot race a swap.

## Settings changes (user applies; managed settings need sudo)

| Change | Where |
|---|---|
| `sandbox.filesystem.denyWrite`: `**/.git/config`, `**/.git/hooks` | managed |
| `permissions.deny`: `Edit(**/.git/config)`, `Edit(**/.git/hooks/**)`, `Write(**/.git/config)`, `Write(**/.git/hooks/**)` | managed |
| Remove `GH_TOKEN` mask, `~/.config/claude-git-token` mask, `network.tlsTerminate` | managed, after the gate works |
| `allowRead` for `/home/juicebox/git-gate`, only if a session started there cannot read its own folder | managed |

Side effects: `git push -u`, `git branch --set-upstream-to`, `git remote add`, `git config` fail in
the sandbox. `prek install` into `.git/hooks` becomes a one-off user step per clone.

## Hooks run by the user's own terminal

In claude-skills, `.githooks/` (its `core.hooksPath`) and `.pre-commit-config.yaml` are committed and
agent-editable; they run unsandboxed when the user commits or pushes. Put both under governance, and
change the push handover form to:

```
git -c core.hooksPath=/dev/null push git@github.com:<owner>/<repo>.git <branch>
```

## Open items

- Inventory every `gh` subcommand used in the skills and CI docs to seed the allowlist.
- Token: fine-grained PAT first; GitHub App per-repo tokens later (parked project).
- Check whether the governance gate's own source is editable through the governance gate.
- Local CI: install `ruff`, `pytest`, `pyyaml` into `.venv` (Python 3.14.4 now works in the sandbox) and re-run `ci.yml`'s steps. Snap `ruff` and system Python 3.12 cannot run them.
- `node_modules/` at the repo root has no `package.json`; orphaned install.

## Facts at handover

| Item | Value |
|---|---|
| Sandbox git | 2.43.0 (`/usr/bin/git`) |
| `gh` | `/usr/bin/gh` |
| Python for the gate | pyenv 3.14.4 |
| MCP SDK in use here | `mcp` 2.1.1 (depends on `httpx2`, Pydantic-maintained) |
| Managed allowed domains | api.anthropic.com, api.github.com, registry.npmjs.org, github.com, pypi.org, files.pythonhosted.org |
