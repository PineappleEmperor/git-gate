# git-gate

An MCP server that gives sandboxed Claude Code agents GitHub access while the token stays outside
the sandbox. Agents get `clone`, `fetch`, `push` and `prune`, typed reads (`pr_read` and
`issue_read` views and lists, `checks`, `run`, `runs`, `release`, `file`, `api_get`) and typed
writes (`pr_write`, `issue_write`, `triage`, `workflow_run`, `label`). Where the user switches it on,
they also get `pr_merge`. There is no `gh`. A push the gate will not make for an agent becomes a
handover the user runs with `gitgatepush <id>`.

- Design: [docs/superpowers/specs/2026-10-25-gate-rework-design.md](docs/superpowers/specs/2026-10-25-gate-rework-design.md)
  (current), with merging in
  [docs/superpowers/specs/2026-12-02-pr-merge-design.md](docs/superpowers/specs/2026-12-02-pr-merge-design.md). The earlier [docs/design.md](docs/design.md) and [docs/plan.md](docs/plan.md) are
  superseded for git and `gh` mechanics; plan.md still holds the token, config and install layout.
- What the skill repositories must change: [docs/skills-migration.md](docs/skills-migration.md).
- The live check on a real repo: [docs/smoke.md](docs/smoke.md).

## What agents do

Agents never run `git push`, `git fetch` against GitHub, `gh` (reads included) or SSH. Files cross
the sandbox boundary as bundles and body files:

- Bundles end `.bundle`; body files end `.md` or `.txt`. No folder in the path may be dot-named
  except `.tmp`, so `<repo>/.tmp/` is the place for both. A Claude Code worktree,
  `.claude/worktrees/<name>/`, counts as a repo of its own, so its `.tmp/` works too.
- Push: `git bundle create /abs/path/.tmp/x.bundle <branch> --not --remotes=origin`, then the
  gate's `push(repo, branch, bundle)`.
- Fetch: the gate's `fetch(repo, bundle, have)`, then
  `git fetch --prune <bundle> '+refs/heads/*:refs/remotes/origin/*'`. `have` is the output of
  `git for-each-ref --format='%(objectname)' refs/remotes/origin`.
- GitHub writes go through the typed tools. Approving PRs, force-pushes, tags and releases, and changes
  under handover paths are the user's. So is merging, except where it is [switched on](#merging).

SHA-256 repositories (a GitHub preview since December 2026) work the same way. The gate asks GitHub
which hash algorithm a repository uses (`GET /repos/{owner}/{repo}/hash-algorithm`) and makes its
clone and its mirror in that format, so an agent's clone, bundles and commit IDs (64 hex digits) are
SHA-256 too. A bundle in the other format is refused. `checks` takes commit IDs of 7 to 64 hex
digits, and `pr_merge` takes a full 40- or 64-digit `sha`. Commit style and `ai_attribution` checks
work the same on SHA-256 commits.

When the gate refuses a push the user should make, the refusal says why and names
`gitgatepush <id>`. The user runs it in their own terminal: it shows the repo, branch, commits and
files under handover paths, asks, and pushes with the user's own git config and SSH key, hooks off.
`gitgatepush` with no id lists open handovers. Handovers expire after 14 days.

A fine-grained token covers only the repositories chosen for it, so a repository made later (by
`gitgatesetup`, say) is not among them. GitHub then denies the push, and the gate answers
`Not pushed: GitHub denies the gate's token write access to <repo>.` Add the repository to the token
and push again.

## Tools

Every tool takes `repo` as owner/name, needs the session's access to it (read for reads, write for
writes), counts once against the per-repo rate limit and writes one audit line. Every reply that
carries GitHub's text begins with a line marking it as GitHub content, and that text is cleaned of
escapes and control characters.

- `clone`, `fetch`, `push`, `prune`: git, through bundles (above).
- `pr_read`: `view`, `list` (state open, closed, merged or all; head, base, limit, search) and
  `diff`. `pr_write`: `create`, `edit`, `close`, `reopen`, `ready`.
- `issue_read`: `view` (with the last 20 comments) and `list` (state, labels, limit, search).
  `issue_write`: `create`, `edit`, `close`, `reopen`.
- No tool comments on a pull request or issue, or posts a review. The token acts as you, so a
  comment would go out in your name. A `comment`, `review`, `review_comment` or `request_changes`
  action is refused, and the agent is told to put what it would have said in its reply to you.
- The read tools are separate from the write tools so that permission rules, which name a tool and
  never its arguments, can allow `pr_read` and `issue_read` and ask for `pr_write` and `issue_write`.
- `search` on `pr_read` and `issue_read` `list` runs GitHub's issue search, one page, with
  `repo:<repo>` and `is:pr` or `is:issue` put first by the gate. Text of at most 256 printable
  characters; refused if it holds a `repo:`, `org:`, `user:` or `owner:` qualifier or
  `is:public`/`is:private` in any form (quoted, negated, spaced), since GitHub ORs repeated `repo:`
  qualifiers, or `OR`, `AND`, `NOT`, parentheses, backslashes or double quotes. Label names in a
  search get the same checks and may hold no `x:` word at all. Without `state`, a search adds no
  state of its own, so an `is:merged` or `is:closed` in the text decides. GitHub allows 30 searches a minute; a rate-limited search is
  refused, not retried.
- `checks(repo, ref, wait=False, timeout_minutes=20)`: whether CI passed on a pull request (`12` or
  `"#12"`), branch or commit SHA. One line per check run and commit status (name, state,
  conclusion, duration, Actions run id, URL), then a verdict: `All N passed`, `N failing: <names>`,
  `N still running` or `No checks reported`. Neutral and skipped count as not failing. A private
  repo hides check runs from the gate's token (a fine-grained token cannot hold a Checks
  permission), and commit statuses unless the token has Commit statuses (read); then the commit's
  Actions runs stand in for the check runs, and the answer says so.
- `run(repo, run_id, wait=False, timeout_minutes=20)`: one Actions run, its jobs, the failed steps
  of failed jobs and, for a failed run, the last 80 lines of each failed job's log (at most 10 jobs;
  each log download capped at 2 MiB, read from its end), cut to the failed step's own lines where
  the log's timestamps allow, then a verdict.
- `runs(repo, branch, workflow, status, limit)`: the newest Actions runs, one line each.
- `release(repo, action, tag, limit)`: `list`, or `view` of a tag or the latest release. Assets are
  listed, not downloaded.
- `file(repo, path, ref)`: one text file (up to 1 MiB) or a directory listing, at a ref.
- `api_get(repo, path, query)`: a GET of one endpoint under `repos/{owner}/{name}/`, JSON
  pretty-printed. No other host, no `..`, no GraphQL, no jq.
- `triage`, `label`, `workflow_run`: labels, assignees and reviewers; label definitions; rerun or
  cancel a run off the default and protected branches.
- `repo_setup(repo, description, topics, ruleset_file, bundle?, secrets?, policy_file?, hash_algorithm?)`:
  records how a repository should be set up (a description, topics, a branch ruleset read from a
  `*.json` file in the workspace; optionally the first `main` as a bundle, kept as a push handover,
  the names of Actions secrets it needs, an Actions policy, and `sha1` or `sha256` to create it
  with) and answers with `gitgatesetup <id>` for the user.
  It never calls GitHub. Claude Code asks you before every `repo_setup` call, in every permission mode.
  See [Repo setup](#repo-setup).
- `actions_policy(repo, policy_file)`: records an Actions policy alone for a repository that exists,
  applied the same way with `gitgatesetup <id>`. It never calls GitHub, and Claude Code asks you
  before every call. See [Actions policies](#actions-policies).
- `pr_merge(repo, number, sha, title, body_file?, deploys?, delete_branch?)`: squash-merges a pull
  request. Listed only in sessions that may merge. See [Merging](#merging).
- A repo may have a [commit style](#commit-styles). Then `push` refuses new commits that break it,
  and `pr_write` (`create`, `edit`) and `pr_merge` refuse titles and bodies that break it. Each
  refusal says what to fix, and nothing is sent to GitHub first.

With `wait=true`, `checks` and `run` poll GitHub inside the one call: every 15 s, then 30 s, then
every 60 s, until nothing is queued or in progress. A rate limit is waited out rather than failing:
for GitHub's `Retry-After`, or until its quota resets, when that lies ahead, otherwise 60 s doubling
to 5 minutes; no wait is shorter than 15 s. Before each poll after the first the gate checks again
that it is switched on, that the session still has access, and that the token is unchanged, and
refuses if not. After `timeout_minutes` (at most 20, well inside the 30 minutes after which Claude
Code drops a silent stdio tool call) the call answers with the state so far and says it is still
running.

## Merging

Merging is off until you switch it on for one session and one repo, from your own terminal:

```bash
gitgaterules grant <folder> merge <owner/name>     # chats started in <folder> may merge there
gitgaterules revoke <folder> merge <owner/name>
gitgaterules no-ci <owner/name> on|off             # let pull requests there merge without any checks
```

The session also needs write access to the repo. `pr_merge` then appears in its open chats within a few
seconds, and goes again when you revoke it. A client that does not pick up the change needs git-gate
reconnected (`/mcp` in Claude Code) or a new chat. Chats that were open before the release with
`pr_merge` was installed need one restart.

The gate merges only when all of this holds, and reads most of it again just before it asks GitHub:

- The repository is private.
- The pull request is open, not a draft, from a branch of the same repo, into the default branch, and
  without conflicts. Its head is the exact commit the agent named.
- Every check on that commit finished, none failed and at least one succeeded. CI can take a while to
  start, so a commit counts only 3 minutes after the gate first had it, or at once when GitHub shows the
  pull request and its oldest check to be older than that. With `no_ci`, no check is needed, and every
  reply warns "no CI on this repo".
- The merge changes nothing under a handover path, nor what a symlink there leads to. Dependabot's
  updates to GitHub Actions versions are the exception: a workflow file where only the refs of `uses:`
  lines, and their comments, change. The tool tells agents to have another agent review those first; the
  gate cannot check that they did.
- For a repo with `push_deploys`, the call has `deploys=true`, so the permission prompt shows it.

It uses GitHub's async merge call, with a squash and the title and body the agent gives. A repo with a
merge queue uses the queue, whose own settings then decide the method and message. The gate never asks
GitHub to bypass a rule. The reply says merged, queued, still merging or unknown, and calling again with
the same arguments checks on the last two.

What to know before switching it on:

- The token needs Commit statuses (read), or every merge is refused. GitHub hides check runs of private
  repos from it, so the commit's Actions runs stand in and checks from other apps go unseen.
- "Always allow" on `pr_merge` covers every merge in that project, deploying ones included. A rule that
  allows all of git-gate's tools, such as `mcp__git-gate__*`, covers it too. In Claude Code's `auto` and
  `bypassPermissions` modes it can run without asking.
- `push_deploys` is how the gate knows that a merge deploys. Set it for a repo that deploys from its
  default branch.
- Composite actions run inside workflows but are not a default handover path. Add `.github/actions/**` to
  the repo's `handover_paths`.
- Whether GitHub lets a token without the Workflows permission merge a change to a workflow is not
  documented. If it refuses one of Dependabot's updates, merge that one on GitHub.

## Develop

```bash
~/.pyenv/versions/3.14.4/bin/python -m venv .venv
.venv/bin/pip install --require-hashes --only-binary :all: --no-deps -r requirements.lock
.venv/bin/pip install pytest ruff
./scripts/ci.sh
```

## Install a release

From your own terminal, never an agent session. First install:

```bash
git -C ~/git-gate cat-file blob <sha>:install.sh > ~/git-gate-install.sh
sh ~/git-gate-install.sh install <sha>
```

Later: `/opt/git-gate/current/install.sh install <sha>`, `rollback <sha>`, `list`.

After switching `current`, `install` and `rollback` hand the remaining steps (the links below and
their checks) to the script of the release now live, as `install.sh post-switch <sha>`, so a step a
release adds runs on the install that brings it. Releases before session rules lack that hand-off:
upgrading from one of them with its own `install.sh` runs its older steps, so after that one
upgrade, run the new release's steps yourself:

```bash
/opt/git-gate/current/install.sh post-switch <sha>
```

Or upgrade with the extracted script, as for a first install, which needs no extra step.

Each install and rollback also links `/usr/local/bin/gitgatepush`, `/usr/local/bin/gitgaterules` and
`/usr/local/bin/gitgatesetup` to the same names in `/opt/git-gate/current/bin/` (override the directory with `GIT_GATE_BIN_DIR`),
then checks that each name in your shell resolves to its link and warns, naming the other path, if
it does not. The launchers refuse to run from anywhere but `/opt/git-gate/releases/`.

A new install applies to the next call in every open conversation: the registered server is a
relay that hands each call to the current release. Conversations opened before the first
relay release need one restart, to replace their old server. The tool list is the one exception:
a conversation keeps the tools of the release it started on, so **new tools appear only in
conversations started after the install**. (`pr_merge` comes and goes in a conversation whose release
has it.) A conversation started before `gh` was retired still
lists it; each call refuses and names the tool that replaces the command.

Permission rules that name `pr` or `issue` (in Claude Code `mcp__git-gate__pr`, in Antigravity
`mcp(git-gate/pr)`) do not match the new tools. Rewrite them for `pr_read`, `pr_write`, `issue_read`
and `issue_write`.

## Configure

`~/.config/git-gate/token` (mode 0600) and `~/.config/git-gate/rules.toml`, both re-read on every
call. While `~/.config/git-gate/disabled` exists, every call is refused. Register once:

```bash
claude mcp add --scope user git-gate -- /opt/git-gate/current/bin/git-gate
```

### Sessions

Each Claude Code conversation is sandboxed to one session: its project folder, the folder Claude
Code was started in. A session reaches its own repo (read and write), the repos you grant it, and
nothing else, for reads as well as writes. Its folder is its only workspace: bundles, body files,
clone targets and downloads must be inside it. A worktree or subfolder belongs to the session of the
longest session folder that holds it, so `<folder>/.tmp/wt-x` is `<folder>`'s. A conversation whose
folder is no session's, or is unknown, reaches nothing; the refusal names the folder and the
`gitgaterules` command that would grant it.

```toml
protected_branches = ["main", "master", "release/*"]

[groups]                                     # named repo lists, used as "@name"
ha-reads = ["home-assistant/core", "PineappleEmperor/release-flow"]

[sessions."/home/juicebox/ha-lego"]
repo = "PineappleEmperor/ha-lego"            # its own repo: read and write
read = ["@ha-reads"]                         # read-only grants
write = []                                   # write grants

[sessions."/home/juicebox/claude-skills"]
repo = "PineappleEmperor/ha-skills"
write = ["PineappleEmperor/release-flow", "PineappleEmperor/ha-integration-ci"]
read = ["@ha-reads"]
merge = ["PineappleEmperor/release-flow"]    # repos it may merge pull requests in; needs write too

[repos."PineappleEmperor/pineapple-core"]    # per-repo options; access is set per session
handover_paths = []                          # paths added to the default handover paths
push_deploys = true
no_ci = false                                # true: pull requests there may merge without checks
```

- A session's access to a repo is the strongest of its grants: its own `repo` and `write` grants
  write, `read` grants read. Groups may hold other groups, and a group may hold a session's own repo:
  one `pineapple` group of every site, read by each site's session, gives each write to its own repo
  and read to the rest. Naming the same repo in both `read` and `write` of one session is an error.
- `merge` names repos one by one, never `@groups`, and gives no access by itself. An entry the session
  cannot write is a warning, and merging stays off there.
- `repo` may be left out for a session that only gets grants.
- Session folders must be absolute and stay clear of `~/.config/git-gate`,
  `~/.local/state/git-gate` and `/opt/git-gate`. A folder that does not exist is only a warning
  (`gitgaterules check` names `gitgaterules remove-session <folder>`): its session simply matches
  nothing.
- Every problem refuses every call: an unknown key, a repo not written owner/name, an unknown or
  recursive group, a relative or gate-owned folder, a folder listed twice.
- `gitgatepush` is yours and is not scoped.
- A file without `[sessions]` is v1 (`workspaces` plus `[repos]` with `access`, format in
  [docs/plan.md](docs/plan.md#config)) and works as before: every conversation reaches every repo in
  `[repos]` and every workspace. `gitgaterules check` warns that it is not scoped.

### gitgaterules

Run it in your own terminal; the gate has no tool for it.

```bash
gitgaterules check [FILE]          # every problem, with line numbers; or "OK: N sessions, M repos"
gitgaterules show                  # each session's repos, read or write, groups expanded
gitgaterules grant <folder> read|write <repo|@group>
gitgaterules revoke <folder> <repo|@group>         # its merge entry too
gitgaterules grant|revoke <folder> merge <repo>
gitgaterules no-ci <repo> on|off
gitgaterules commit-style <repo|@group> <style|none>
gitgaterules style list|show|add|set|unset|remove ...  # see Commit styles
gitgaterules add-session <folder> [--repo <owner/name>]
gitgaterules remove-session <folder>
gitgaterules swap-repo <folder> <owner/name>        # another own repo; the grants stay
gitgaterules group <name> add|remove <repo|@group>  # removing the last entry deletes the group,
                                                    # unless a session or group still names it
gitgaterules group <name> remove                    # delete an empty group
gitgaterules migrate [--write]
```

`swap-repo` replaces the session's own repo, or sets one if the session has none, and drops the old
repo's merge entry. A new repo listed in the session's `read` or `write` grants comes out of that
list. If a grant still reaches the old repo, it prints a note saying so.

`check` also warns about a session with its own repo whose folder is not a git checkout. A session
without its own repo, one that reaches repos by grants alone, may be any folder. It does not ask GitHub
whether the token covers a repo.

Every edit builds the new file, checks it with the gate's own loader, and writes only a file that
loads: it keeps the old one as `rules.toml.bak-<YYYYmmddTHHMMSS>` (0600), replaces `rules.toml`
atomically (0600), and prints the diff. A symlinked `rules.toml` is written through. The file is
written in one fixed, sorted order with a header saying `gitgaterules` manages it, and **comments are
not kept**: keep notes elsewhere, or edit by hand and run `gitgaterules check`. Backups pile up;
delete old ones yourself.

### Commit styles

A repo can follow a commit style, so that commit subjects and PR titles stay short and plain. Styles
need a v2 rules file. A repo without a style is not checked and its replies do not change.

Two styles are built in, so a repo can use them with no `[commit_styles]` table:

- `release-flow` gives the answer of release-flow's `.githooks/commit-msg`, except for AI
  attribution (see `ai_attribution` below). Its settings are those of the table below.
- `release-flow-lenient` is the same, except that `and` in a subject is a warning instead of a
  refusal.

```bash
gitgaterules commit-style me/app release-flow      # one repo
gitgaterules commit-style @mine release-flow       # every repo of a group, as it stands now
gitgaterules commit-style me/app none              # stop checking it
```

A style of your own is a table in `[commit_styles]`, made and changed with `gitgaterules style`:

```bash
gitgaterules style list                            # every style, and the repos naming each
gitgaterules style show release-flow               # its settings, as a table
gitgaterules style add house --from release-flow   # a copy to change; without --from, commit_types alone
gitgaterules style set house max_length 60
gitgaterules style set house refuse_words just really simply
gitgaterules style unset house max_length          # back to the default
gitgaterules style remove house                    # only once no repo names it
```

`style set` takes a list setting as several values (or comma-separated), a true/false setting as
`true` or `false`, and the rest as one value. Built-in styles cannot be changed. A table with a
built-in's name (`style add release-flow --from release-flow`, then `style set`) replaces it for
every repo naming it, and `gitgaterules check` warns that it does. `style remove` on that table
puts the built-in back. A repo added to a group later needs `commit-style @group` again.

The tables gitgaterules writes look like this one, which holds the built-in `release-flow`'s
settings:

```toml
[commit_styles.house]
commit_types = [
    "build",
    "chore",
    "ci",
    "docs",
    "feat",
    "fix",
    "perf",
    "refactor",
    "revert",
    "style",
    "test",
]
title_types = ["build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "style", "test"]
max_length = 72
lowercase = true
refuse_and = true
refuse_words = [
    "actually",
    "finally",
    "just",
    "magic",
    "nice",
    "nobody",
    "properly",
    "really",
    "simply",
    "somehow",
    "stuff",
]
breaking = "bang"
body = "trailers"

[repos."PineappleEmperor/ha-skills"]
commit_style = "house"
```

Keys of a style:

- `commit_types`: the types a commit subject may use on push. 1 to 50 unique names of lowercase
  letters. Required.
- `title_types`: the types a PR title or squash commit title may use. Same form. Without it,
  `commit_types` applies.
- `max_length`: 20 to 256, the whole first line, in characters. Without it commit subjects have no
  cap, and PR titles are limited to 256.
- `lowercase`: the description after `: ` starts with a lowercase letter. Default false.
- `refuse_and`: refuse `and` as a whole word, case-sensitive, after the first `: `. Default false;
  then `and` is a warning.
- `refuse_words`: up to 100 unique words of letters only, refused anywhere in the subject as whole
  words, ignoring case. Default none.
- `breaking`: `"either"` accepts `!`, a `BREAKING CHANGE:` footer or both. `"bang"` refuses the
  footer, so `!` is the only mark. Default `"either"`.
- `body`: `"any"` allows any commit body. `"trailers"` allows only blank lines, trailers
  (`Name: value`) and lines starting `Closes #`, `Refs #`, `Fixes #` or `Resolves #`. Default `"any"`.
- `empty_body`: a PR body must be empty. Default false.
- `max_body_length`: a cap on a PR body, from 1 to 65536. Without it GitHub's limit applies.

Under every style the first line must be `<type>[(scope)][!]: <description>`, may not end in a
period, and a scope must match `[a-z0-9._/-]+`.

What is checked, and where:

- `push` checks the commits the push adds, from the gate's own mirror: those no branch on GitHub
  holds yet. Merge commits skip the style checks. A subject starting `Merge `, `Revert `, `fixup! `
  or `squash! ` is checked for length only. A message that is not UTF-8 is refused. A style refusal
  is a plain refusal, never a handover, and is decided first: the refusal names each commit and its
  reasons, and the commits are not on GitHub, so reword them locally and push again. It starts
  `Not pushed: N commit(s) break <repo>'s commit style "<name>"`.
- `pr_write` `create` and `edit` check the title against `title_types` and for `ai_attribution`, and
  the body against `empty_body`, `max_body_length` and `ai_attribution`. `pr_merge` checks its
  `title` against `title_types`, and its body as the squash commit's message. Titles get no
  exemption for `Merge ` and the like. Other actions are not checked.
- Softer signs of prose come back as `Warning: ...` lines after the reply: a comma or `;`, `so`,
  `because`, `which` or `once`, a leading `a`, `an` or `the`, a dash, and `and` when it is not
  refused. A warning never refuses.

The hook also refuses AI attribution. The gate refuses it only with `ai_attribution = "refuse"`, and
its list of names is wider than the hook's.

`ai_attribution` is a top-level setting, `"allow"` by default:

```toml
ai_attribution = "refuse"
```

With `"refuse"`, every commit a push adds, and every PR title, PR body and merge title and body that
`pr_write` and `pr_merge` check, is refused if a line credits an AI tool: a `Co-Authored-By:` trailer
naming Claude, Anthropic, Gemini, Antigravity, Copilot, Codex, ChatGPT or OpenAI, a `Claude-Session:`
trailer, `Generated with` beside one of those names or `Claude Code`, or `noreply@anthropic.com`. It
applies with or without a `commit_style`, and to merge commits and to `Merge `, `Revert `,
`fixup! ` and `squash! ` commits too. Claude Code adds such lines unless its `attribution` setting
is cleared, so clear it first, at the top level of `~/.claude/settings.json`, or every commit its
agents make is refused:

```json
{"attribution": {"commit": "", "pr": "", "sessionUrl": false}}
```

Every `commit-style` and `style` edit is checked like any other gitgaterules edit, so a file with a
repo naming an unknown style, or a style with a bad setting, is never written. `gitgaterules check`
also warns about a `[commit_styles]` table no repo names. Editing by hand still works; run
`gitgaterules check` afterwards.

### Moving from v1

1. Install this release, then run `gitgaterules check`: it warns the file is v1.
2. Run `gitgaterules migrate` and read the result and its judgements. Each workspace becomes a
   session. Its git origin, read from that checkout's own config only, is just a suggestion for its
   own repo, since agents working there can change it: a v1 `write` repo is proposed, a `read` repo
   stays read-only, and a repo not in v1 is left out. The v1 `read` repos become group `reads`, read
   by every session. A v1 `write` repo no workspace is paired with gets no session: grant it where it
   belongs. `handover_paths` and `push_deploys` are kept.
3. Run `gitgaterules migrate --write`. It asks about each proposed pairing, no by default. A repo two
   folders claim, or a folder whose `.git` leads outside it (a worktree, a submodule, a symlink),
   needs the repo's name typed. Without a terminal, name the pairings you confirm:
   `gitgaterules migrate --write --yes-pairings <folder>=<owner/name> ...`. An unconfirmed pairing
   leaves the session without a repo of its own.
4. Add the write grants migrate reported as left out (`gitgaterules grant <folder> write <repo>`),
   then `gitgaterules show` to read the result.
5. Files a session hands the gate must now be inside its own folder. A conversation started outside
   every session folder, such as in your home folder, reaches nothing.

Releases from before session rules refuse every call while `rules.toml` is v2. To roll back to one,
restore the v1 backup first. Releases from before merging refuse every call while the file holds `merge`
or `no_ci`: before rolling back to one, revoke each merge entry and set `no-ci` off, which removes the
keys.

## Repo setup

`repo_setup` only records a request. `gitgatesetup`, run in your own terminal, applies it as you,
with a GitHub App you own; the gate's own token is not involved. There is no `gh`.

Once, register the app:

```bash
gitgatesetup --register
```

It opens GitHub, where you confirm the app's creation (a private app, Administration write and
Metadata read, no webhook). It saves only `client_id`, `slug` and `owner` to
`~/.config/git-gate/setup-app.json`; the app's secrets are dropped unread. Then install the app on
**All repositories** (the command prints the link) and make sure **Enable Device Flow** is ticked in
the app's settings.

For each request:

```bash
gitgatesetup <id>      # an id from the repo_setup reply; with no id, lists open setups
```

1. It signs you in through GitHub's device flow in the browser. The token stays in memory and is
   never printed or stored.
2. The repo must be under your personal account; organisation repos are refused.
3. It shows one `current → wanted` line per item, then the kept first push of `main`, if the
   request has one, as `gitgatepush` would show it, and asks `Apply? [y/N]` once.
4. It applies, in order: the repository (created public if absent, with the request's hash
   algorithm when it names one), description, Issues, topics, dependency graph, the first push of
   `main` over your own SSH key, the ruleset, and the Actions policy if the request has one. Then it
   reads every item back.
5. It reminds you of each Actions secret the request named, with its link,
   `https://github.com/<repo>/settings/secrets/actions/new`; it cannot read secrets, so you add them
   yourself and they never keep a setup open.
6. It revokes its tokens at GitHub, however the run ends (Ctrl-C, a closed terminal or SIGTERM
   included): the access token, then the refresh token, each in a request of its own. It says
   `Signed out: GitHub revoked this run's token.` once GitHub confirms the access token is dead. If
   GitHub refuses either token (`GitHub refused the revocation (<status>).` or `GitHub refused the
   refresh token's revocation (<status>).`) or does not confirm, it prints a warning with the page to
   revoke them by hand; the access token expires after 8 hours anyway.

The setup closes only when everything verified; otherwise it stays open and says what is left. When
nothing in the plan can be applied (a missing repository for a policy-only setup, say), the plan is
what is left: the run does not repeat it and ends `Setup <id> stays open: nothing above can be
applied now. Fix what it names, then run gitgatesetup <id> again.` Exit status is 0 when closed, 1
when still open, interrupted or refused, 2 for usage.

Once applying has started, Ctrl-C, a closed terminal or SIGTERM ends the run with `Interrupted.` and
`Re-run: gitgatesetup <id>`; the setup stays open, and re-running picks up what is left. Under
`nohup`, which ignores SIGHUP, a closed terminal does not end the run. A terminal that closes late in
a run does not stop it revoking and logging. Only one run of a setup goes at a time: a second
`gitgatesetup <id>` while one runs is refused before sign-in with `Setup <id> is already running.`
Each run checks the stored request again as `repo_setup` did (and that its creation time is not in
the future), and refuses one that no longer passes with `Setup <id> is unreadable: <reason>`; the
listing shows such a record as `<id>: (unreadable)`, without its contents. If
reading the changes back fails after GitHub took some, the run prints `Reading the changes back
failed: <reason>` and `Setup <id> stays open. Re-run: gitgatesetup <id>`.

The ruleset goes on after `main` is pushed, since its required checks would refuse the push that
creates it, so a new repo with a first push closes in one run. `main` is never pushed over: if it
already exists on GitHub, the push is `already set` and the handover stays for `gitgatepush`. Only
when the request has no bundle and `main` does not exist yet is the ruleset deferred: push `main`
with `gitgatepush`, then run `gitgatesetup <id>` again. If GitHub does not show a `main` that was
just pushed yet, the run says so and asks you to re-run in a moment. A request with a first push
expires with its handover (14 days); if the handover expires unpushed, the ruleset line says
`deferred: main does not exist yet, and handover <h> with its first push has expired; ask the agent
for a new repo_setup`. A live ruleset of the requested name that GitHub answers in a shape
`gitgatesetup` cannot read shows as `rules: unreadable → ...`, with `GitHub's copy has an unexpected
shape; it is replaced whole.`, and is replaced on `Apply`. GitHub records the changes as
made by you; the app's name shows only in your security log. Local clone settings such as
`core.hooksPath` are left alone.

A repository's hash algorithm is fixed when GitHub creates it. A request with a first push takes the
bundle's (`sha256` when `main` was made with `git init --object-format=sha256`); without a bundle the
agent may pass `hash_algorithm`, and with neither GitHub picks (SHA-1). For a repository that
already exists with the other algorithm, the `hash algorithm` line says so, `main` is not pushed, and
the setup stays open: GitHub cannot change it.

### Actions policies

GitHub blocks `pull_request_target` by default in public repositories that have no Actions event
policy allowing it. An agent asks for a policy with `policy_file` on `repo_setup`, or alone with
`actions_policy`, and you apply it with the same `gitgatesetup <id>`. The gate accepts only a policy
that names its workflow files: a name without leading or trailing spaces, enforcement `active`, `conditions.workflow_path.include` listing 1 to
20 files under `.github/workflows/` (`.yml` or `.yaml`, no wildcards, no `~ALL`), an empty
`exclude`, and one `restrict_action_events` rule with 1 to 20 events. For example:

```json
{"name": "Allow pull_request_target for PR checks", "enforcement": "active",
 "conditions": {"workflow_path": {"include": [".github/workflows/pr-checks.yml"], "exclude": []}},
 "rules": [{"type": "restrict_action_events", "parameters": {"allowed_events": ["pull_request_target"]}}]}
```

`gitgatesetup` looks for the repository's own policy of that name (never one from a higher level)
and shows it as one `Actions policy:` line:

- `absent → "<name>"; allows <events> for <files>`: it is created.
- `already set`: GitHub's copy has the same events and files, in any order, no exclusions, and
  nothing else the gate does not set.
- `"<name>" (id <n>) differs → replace it.`: the line shows the events and files before and after,
  a changed enforcement, and a `removes:` line naming anything the replacement drops, such as another
  rule, another condition or parameter, an event, a file or an exclusion. A copy in a shape it cannot
  read is replaced whole.
- `<n> policies named "<name>" (ids ...); remove the extras on GitHub`, or `"<name>" has no usable
  id on GitHub; check it there`: nothing is sent for it.
- `unreadable by the setup app (<status>); the app may lack a permission`: GitHub refused the read
  with 403 or 404. Nothing is sent for it, so a second policy of the same name is never made.
- `created; GitHub does not list it yet. Re-run in a moment`: shown when reading back, right after
  the policy was created.

In these last cases the other items still apply and the setup stays open. The policy is applied
last, so a refusal never holds back `main` or the ruleset. `gitgatesetup` never deletes a policy.

A setup from `actions_policy` holds the policy and nothing else. It shows only the `repository` and
`Actions policy` lines and never creates a repository: if the repository is absent, the run says
`absent (or not visible to the setup app); this setup sets only an Actions policy and does not create
a repository` and the setup stays open. The listing shows it as `<id>  <repo>  Actions policy
"<name>"`.

## Audit log

Every tool call, every `gitgatepush` push and every `gitgatesetup <id>` run appends one JSON line to
`~/.local/state/git-gate/audit.log` (mode 0600). The token never appears in it. A tool call never
fails over its audit line: if the line cannot be written, `errors.log` beside it says so. A tool
call's line:

- `time`: local time the call ended.
- `tool`: the tool.
- `args`: its arguments. Each string is cut at 1,000 characters, each list at 20 entries plus a
  count of the rest. Past 8 KiB in all, lists shrink further, down to the count alone; other
  arguments are kept.
- `outcome`: `ok`, `refused`, `handover` or `error`.
- `reason`: for anything but `ok`, the first line of what the agent was told (at most 300
  characters); for `error`, the exception. Otherwise null.
- `ms`: how long the call took, in milliseconds.
- `session`: the conversation, as its relay's `<pid>-<start time>`.
- `cwd`: the conversation's project folder, or null.
- `access`: with session rules, the calling session's access to the call's repo: `write`, `read`,
  `none`, or `no-session` when the project folder is no session's. Null with v1 rules, and for a
  call refused before the rules were read.
- `polls` and `waited_s`, only on `checks` and `run` lines that reached GitHub: how many times the call asked GitHub
  for the state, and the seconds it slept between those polls.
- `merge`, only on `pr_merge` lines that reached GitHub's answer: `merged`, `enqueued`, `pending` or
  `unknown`, with `merge_sha`, the merged commit, when it is `merged`.

A `gitgatepush` line has `time`, `tool` (`gitgatepush`), `id`, `repo`, `branch`, `sha` and `outcome`
(`pushed` or `failed`). When `gitgatesetup` pushes a kept first `main`, that push is logged the same way with `tool`
`gitgatesetup`, beside the run's own line. A `gitgatesetup` line has `time`, `tool` (`gitgatesetup`), `id`, `repo`,
`outcome` (`closed`, `open`, `declined`, `interrupted` or `refused`) and `revoked`: `true` once GitHub
confirmed the token dead, `false` when it did not, `null` when the run never signed in. `interrupted`
means the run was stopped (Ctrl-C, a closed terminal or SIGTERM) after it had started applying, so
GitHub may hold some of the changes; the setup stays open. A run whose changes went in but whose
read-back, or a write, was refused is `open`, with a `Re-run` line. A run stopped or refused before
it applied anything is `refused`, or `declined` at the prompt. Lines from older releases
lack the newer fields.

At 8 MiB, `audit.log` is renamed to `audit.log.<YYYYmmddTHHMMSS>`, with `.<n>` added if that name is
taken. The gate never deletes these files: remove old ones yourself.

To summarise the log, run this from your own terminal:

```bash
python3 /opt/git-gate/current/scripts/audit_report.py [--since YYYY-MM-DD] [path/to/audit.log]
```

It reads the rotated files oldest first, then `audit.log`. It prints calls per project folder and
per repo and tool, each with outcome counts. It also prints the most common refusal reasons and
handover outcomes per repo.
