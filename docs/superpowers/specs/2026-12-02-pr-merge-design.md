# git-gate pull request merging: design

Written 2026-12-02. Status: approved by the user on 2026-12-02, with Dependabot's GitHub
Actions updates allowed. Changes one decision of the
[gate rework](2026-10-25-gate-rework-design.md), which keeps every merge the user's.

## Why

The user wants agents to deal with pull requests in a few private repositories, merging included,
and Dependabot's updates above all: they are frustrated that these cannot merge by themselves. The
repositories are private and some are in effect backups, so the user sees very little harm in it.

The request came from another project's chat. The user then settled the points below in git-gate's
own chat.

## What the user decided

- A tool of its own, for a very small selection of repositories.
- Private repositories only. This is a requirement of the tool, checked at each merge.
- The tool is hidden until the user switches it on, and agents do not suggest it. Switching it on must
  not need a chat restarted.
- GitHub's async merge call, because GitHub recommends it.
- Merge queues may be used. Bypassing rules is the user's alone.
- Changes to workflows still need the user's SSH key.
- Merges that deploy are allowed, after asking, with the option to always allow.
- Dependabot's pull requests are included wherever merging is on. There is no second switch. Its updates to
  GitHub Actions versions are included too, once they have had a separate review.
- A repository without CI can be merged if a setting says so, shown as the warning "no CI on this repo".
- No throwaway test first: it is tested live.

From that request, not objected to: squash merges into the default branch, with the agent's title
and body; the pull request open, not a draft, mergeable, every check passed, and its head the exact
commit the agent names; optional deletion of the branch; every merge logged with the chat that asked;
approving stays the user's; a refusal says why and what the user can do.

## Non-goals

- Approving reviews, merge commits, rebase merges, or merging into any branch but the default.
- Merging without an agent running. The gate acts only when called.
- Merging in public repositories. GitHub showed git-gate itself as public on 2026-12-02, so the tool
  refuses it unless the user makes it private.
- Merging under v1 rules, which have no sessions.

## Anti-goals

- A merge of a commit other than the one the agent named.
- A reply that says "merged" before GitHub does, or "refused" after GitHub has merged.
- An option, or a retry, that bypasses a rule.

## Approaches

How to merge:

1. Direct (`PUT .../merge`): one request, one answer. No merge queues or stacks. This was the agent's
   pick, for its simplicity.
2. Async (`PUT .../merge-async`): GitHub merges in the background and the gate polls. Supports queues
   and stacks, retries some errors and is GitHub's recommended path. Chosen by the user.
3. Squash in the gate's mirror and push: rejected, since GitHub would not record a merge.

How to switch on without a restart:

1. Always listed, refuses until on. Simple, but an agent may keep retrying, or stop trying for good.
2. Hidden until on: the server adds the tool and tells the client its list changed. Chosen by the user.
3. Hidden, and the user reconnects git-gate from `/mcp`. Manual each time. It is the fallback if 2 does
   not work in a client.

## The tool

`pr_merge(repo, number, sha, title, body_file=None, deploys=False, delete_branch=False)`

- `sha` is the full 40-character head commit the agent reviewed.
- `title` and `body_file` get the checks `pr_write` gives them. Strings that make GitHub skip workflows
  (`[skip ci]`, `[ci skip]`, `[no ci]`, `[skip actions]`, `[actions skip]`, a `skip-checks` trailer) are
  refused, since they would stop the deploy the reply announces. Without `body_file` the body is sent
  empty. Whether GitHub then adds its own text is checked live.
- It has no `readOnlyHint` and no `anthropic/requiresUserInteraction`. Claude Code's ordinary permission
  prompt asks. The second would, as far as its documentation was read, prompt on every call and take
  away "Always allow".
- The prompt depends on the permission mode. In `auto` and `bypassPermissions` mode Claude Code can run
  the tool without asking, deploying merges included. The README says so.

## Switching on

In `rules.toml`, v2 only:

```toml
[sessions."/home/me/app"]
repo = "me/app"
merge = ["me/app"]      # repos this session may merge in

[repos."me/app"]
no_ci = true            # merge without checks; warns "no CI on this repo"
```

- `merge` takes owner/name repos, never `@groups`, so each one is named. It gives no access by itself:
  the session also needs write. A `merge` entry the session cannot write is a warning.
- `gitgaterules grant <folder> merge <repo>` adds an entry and `gitgaterules revoke <folder> merge <repo>`
  removes it. The existing `revoke <folder> <repo>` removes the merge entry too.
- `grant ... merge` never changes `read` or `write`. `grant ... read` drops the repo's merge entry, and an
  edit that gives write back to a repo with a leftover entry says that merging is on again.
- `gitgaterules no-ci <repo> on|off` sets `no_ci`. While it is on, `check`, `show` and every edit print
  the warning "no CI on this repo".
- Removing the last merge entry removes the `merge` key, and `no-ci off` removes `no_ci`, so a file
  switched off this way loads on older releases.
- `show` marks the repos a session may merge in.
- Releases older than this one refuse every call while the file holds `merge` or `no_ci`, since unknown
  keys are problems. The README says to remove them before rolling back.

## Hidden until on

- The server works out from `rules.toml` and its own cwd whether the calling session has a `merge`
  entry it can write. If so the tool is listed; if not, or the off switch is set, or the rules have
  problems, it is not.
- It decides before the first tool list, then watches the file (a check every few seconds is enough).
  When the answer changes it adds or removes the tool and sends the `tools/list_changed` notification.
- The server must advertise that its tool list can change. Claude Code's
  [documentation](https://code.claude.com/docs/en/mcp) says it refreshes the list on this notification,
  in the terminal and in the Agent SDK.
- `mcp` 2.1.1 does not do this by default: `MCPServer`'s stdio run leaves the option off, and adding or
  removing a tool sends nothing. The server sets the option and notifies from a background task, on the
  older protocol and on `subscriptions/listen` streams. An automated stdio test of this comes first in
  the build. Whether Claude Code and the user's other clients show the new tool is checked live.
- Hiding is not the protection. The gate checks the rules on every call, as for any tool.
- Chats open when this release is installed run the old server and need one restart or reconnect.
- The server instructions are sent once per connection, so they must be true both ways without
  naming the tool: the user merges, unless a tool in the agent's list does; agents never ask for
  merging to be switched on. `pr_write`'s refusal of `merge` says the same.

## Checks before a merge

In this order, all before anything is written to GitHub:

1. The session has write access and a `merge` entry for the repo. If not: "Merging is the user's in
   this repo: ask them to merge on GitHub. Do not retry."
2. The arguments are well formed.
3. GitHub says the repository is private. Anything but a clear yes is a refusal.
4. For a `push_deploys` repo, `deploys` is true. If not, the refusal says the merge deploys and to call
   again with `deploys=true`, which puts it on the permission card. For any other repo `deploys=true`
   is refused, so the card never says it wrongly.
5. The pull request is open, not a draft, from a branch of the same repo, into the default branch, and
   its head is `sha`. Into the default branch also means there should be no pull request below it in a
   stack, which async merging would merge too.
6. `mergeable` is true. GitHub answers null while it works this out, so the gate asks again for a short
   while. `mergeable_state` is not used: its values are not documented.
7. The checks on `sha` passed (below).
8. Nothing under a handover path changes (below).
9. Immediately before the merge is sent, read again: the off switch, the token, the session's write access
   and `merge` entry, the repo's privacy and its options in `rules.toml`, the pull request's state, draft,
   base and head, and the default branch's tip. If any differs from what was checked, refuse.

After check 3 the gate takes a lock on the pull request and holds it until the call ends. If the lock is
busy it does not wait: the reply says a merge of this pull request is in progress and to call again.
`pr_write edit` with `base` takes the same lock in the same way, and is refused while a merge is recorded
as in progress. A base changed on GitHub itself in the moment after check 9 cannot be caught, since the
merge call takes no base; the reply names the branch the merge landed in.

A repeat call is how an agent asks about a merge still in progress, so two cases are looked at once the
lock is held and skip the rest:

- The pull request is already merged with head `sha`. The reply names the branch and commit and says this
  call did not merge it. `delete_branch` still applies, and no merge is sent.
- The gate has a record of a merge of this repo, pull request and `sha` in progress. It follows that
  request, or without an id reads the pull request. If that shows no merge in progress or done, the checks
  run as for a new call. A record without an id stays until the next request replaces it, since an open
  pull request cannot show whether GitHub is still merging it.

A refusal before the request, or GitHub's refusal of it, is checked against the pull request first: if it
merged at `sha` meanwhile, the reply says it is already merged.

The record is written to the gate's state directory just before the `PUT`, without an id, and gets the id
from the 202 or 409. A definite refusal, `merged`, `enqueued`, `failed` or a 404 drops it; after a 404 the
gate reads the pull request to say what happened. It expires after 24 hours, as GitHub's result does.
Before `pr_write edit` refuses a base change over a record, it looks up the request, so a finished merge
does not block it. A record without an id blocks it for 10 minutes.

### Checks

- Every check is finished, none failed, and at least one succeeded. Neutral and skipped do not fail.
- CI can take up to a couple of minutes to start after a push (the user, 2026-12-02), so the checks count
  only once the commit has settled for 3 minutes. The time runs from the first `pr_merge` call for this
  pull request and `sha`, which the gate records. If GitHub's times show both the pull request and the
  oldest check of `sha` to be older than 3 minutes, it has settled already. Otherwise the call waits out
  the rest, reading the checks every 30 seconds, and judges the last read. A failed check refuses at once,
  and so does a running one, which tells the agent to wait with `checks`. A repo with `no_ci` waits too. A
  workflow that starts later still goes unseen.
- With no checks at all, the merge is refused unless `no_ci` is on. With `no_ci` on, checks that do exist
  must still pass. Every reply for such a repo starts with the warning "no CI on this repo", and adds "no
  checks visible to the gate" when it saw none.
- A private repo hides check runs from the gate's token, so the commit's Actions runs stand in. The
  newest run of each workflow and event counts, so that a later `pull_request` run does not hide a
  failed `push` run. Checks from other apps, such as Cloudflare's, cannot be seen there, and the reply
  says so.
- If the token cannot read commit statuses, the merge is refused, naming the "Commit statuses" (read)
  permission the user can give it.

### Handover paths

- In the mirror, under its lock: sync, confirm the pull request's branch is at `sha`, then compute the
  merge of `sha` into the default branch's tip with `git merge-tree --write-tree`. A conflict is a
  refusal.
- Compare the default tip's tree with the merge's tree, renames off. Refuse if a path under a handover
  pattern differs, or if a symlink or submodule that can reach one differs.
- A symlink under a handover path, or one that can reach it, makes its target protected too, so an edit
  of `scripts/pre-push.sh` is refused when `.githooks/pre-push` links to it. Links are followed to the end,
  including linked folders on the way, in the default tip's tree. A target covers everything below it, and
  case is ignored, as for patterns. A loop is a refusal.
- `protected_changes`, which `push` uses, does not fit. It compares the branch with GitHub's copy, which
  here is already `sha`, so it would find nothing. Its `stale` exception is also unsafe for merges: main
  moving a file into `.github/workflows` lets a branch's edit follow it there.
- That GitHub's squash always equals `git merge-tree`'s result is assumed. No page read says so.
- Anything found is a refusal, with one exception, for Dependabot's updates to GitHub Actions versions. A
  changed file under `.github/workflows/` is allowed when all of these hold:
  - GitHub gives the pull request's author as `dependabot[bot]`, the login
    [GitHub's own examples](https://docs.github.com/en/code-security/dependabot/working-with-dependabot/automating-dependabot-with-github-actions)
    test for.
  - The file exists before and after as a regular file with the same mode.
  - Every changed line is a `uses:` line before and after, naming the same action or reusable workflow, and
    only the part after `@` and a trailing comment differ.
- The gate cannot tell whether a separate review happened. The tool's description tells the agent to have
  another agent review a Dependabot update to Actions, its release notes and the version change, before
  merging it.
- Whether GitHub accepts such a merge from a token without the Workflows permission is checked live. If it
  does not, the reply gives GitHub's message, and changing the token is the user's decision.
- A pull request whose workflow change the user pushed with `gitgatepush` is refused. That push puts the
  change on a branch, and merging it is still the user's.
- The refusal names the files and the pull request's URL. There is no `gitgatepush` command, since
  there is nothing to push: the user merges on GitHub.
- The gate checks this itself because GitHub enforces the token's missing Workflows permission on
  pushes, but its [permissions page](https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens)
  lists both merge endpoints under Contents (write), not Workflows.

## The merge

- `PUT /repos/{repo}/pulls/{number}/merge-async` with `sha`, `merge_method: squash`, `commit_title`,
  `commit_message`, `merge_action: default` and `bypass_rules: false`
  ([documentation](https://docs.github.com/en/rest/pulls/pulls)). The last two are constants that no
  argument or setting changes.
- `default` uses the target branch's merge queue if it has one and merges directly otherwise. GitHub
  documents the method, title and message for direct merges only, so in a queue the repo's settings
  decide those.
- These calls send `X-GitHub-Api-Version: 2026-03-10`, the version their documentation is written for.
  The gate's other calls keep 2022-11-28.
- The gate then polls the returned id, for a few minutes at most.

The answer to the `PUT`:

| GitHub says | The reply |
|---|---|
| 200 `merged` | Merged, with the branch and commit, saying this call did not start it. |
| 200 `enqueued` | Queued, not merged yet. This is final for the call. |
| 202 `pending` | Poll. |
| 400, 404, 422, or a 403 that is not a rate limit | Refused, with GitHub's message. |
| 409, a request already exists | Follow that request if its head commit is `sha`, its method is squash and it bypasses nothing. Otherwise refuse, saying another merge is in progress and may complete. |
| Anything else: a rate limit, 5xx, a lost or timed-out connection, an unreadable answer | Unknown until the pull request is read (below). |

While polling:

| GitHub says | The reply |
|---|---|
| `merged` | Merged, with the branch and commit. For a `push_deploys` repo, also "This repo deploys on merge." |
| `enqueued` | Queued, not merged yet. This is final for the call. |
| `failed` | Refused, with GitHub's message. |
| `pending` when the gate stops | GitHub is still merging. Call again with the same arguments to check. |
| 404, any other error, or the gate switched off meanwhile | Unknown until the pull request is read. |

- After a 200 to the `PUT` the gate reads the pull request's head. If it is not `sha`, the reply says
  plainly that another commit was merged or queued.
- When the outcome is unknown the gate reads the pull request and reports what it finds. If that does not
  settle it, the reply says the outcome is unknown and to call again.
- Once the `PUT` is sent, only its definite refusals and `failed` are reported as refusals. Switching the
  gate off mid-merge stops nothing at GitHub, so it must not turn the reply into "refused".
- `delete_branch` acts only after `merged`, under the same checks as `prune`. If the deletion fails, the
  reply still says merged, then why the branch is left.

## Audit

The existing line already holds the tool, the arguments (repo, number, `sha`), the outcome, the chat
(`session`) and the project folder (`cwd`). A `pr_merge` line adds `merge` (`merged`, `enqueued`,
`pending` or `unknown`) and the merged commit.

## Documentation to change

README (tools, what agents do, configure, `gitgaterules`, rollback, audit), the server instructions and
tool texts that say merging stays the user's, `docs/skills-migration.md`, and a note in the gate rework
design that this document replaces its merge non-goal. The README also says that a permission rule
allowing all of git-gate's tools, such as `mcp__git-gate__*`, allows `pr_merge` too. Its sentence that new
tools appear only in new conversations gets this exception. It suggests adding `.github/actions/**` to
`handover_paths` in repos with merging on, since composite actions run inside workflows and are not a
default handover path. `tests/test_server.py` expects the server to register exactly `call.TOOLS`; it has
to allow for the hidden tool.

## Proof

- Unit tests with the fake GitHub API and local repos, as today: each refusal above, each row of the
  table, the request's exact body, the lost connection, two overlapping calls, a leftover record, branch
  deletion, the rules and `gitgaterules` changes, and the tool appearing and going. For handover paths:
  main moving a file into `.github/workflows`, criss-cross history, a link to a link, a link through a
  linked folder, and an unrelated edit, which passes.
- Live, by the user, in a private repo after installing:
  1. With a chat open on the new release, grant merging. The tool appears without a restart, in Claude
     Code and in the user's other clients.
  2. A draft, and a pull request of the user's that changes a workflow, are refused. A Dependabot update to
     an Actions version merges, or GitHub's refusal is recorded.
  3. A small pull request merges with `delete_branch`. Its commit message holds only the given title and
     body, so a `[skip ci]` in a branch commit cannot reach it.
  4. Revoke merging. The tool goes.

## The agent's calls, for the user to check

- The switch is per session and repo, so only chats in that project can merge there.
- `deploys=true` as the way a deploying merge shows itself on the permission card. "Always allow" covers
  the tool, deploying merges included, since an allow rule cannot match an argument. A deploying repo
  where the user wants to be asked each time needs "Allow once" there.
- In Claude Code's `auto` and `bypassPermissions` modes a merge can run without asking, deploying merges
  included. The gate cannot see the mode.
- The Dependabot exception covers `uses:` version changes in workflow files and nothing else under a
  handover path.
- `push_deploys` decides which merges deploy. A repo that deploys only from its default branch needs it
  set too, and its branch pushes then also say "This push deploys."
- Pull requests that change handover paths are refused even when the user pushed the change.
- Pull requests from forks are refused.
- A merge is refused when the token cannot read commit statuses.
- Without an agreed setting the safe answer is a refusal: no checks, unknown mergeability, unclear
  visibility.

## Left to the builder

Where the code lives, the polling intervals and limits, how the file is watched, the wording of replies
beyond what is quoted here, and how the 409 answer's body is read.
