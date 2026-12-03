# Actions policies through the gate: design

## Why

Since 2 December 2026 GitHub blocks `pull_request_target` by default in public repositories that have
no applicable Actions event policy
(https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target). ha-skills
and ha-ci-testing run their PR checks and PR-title lint on `pull_request_target`. On ha-ci-testing PR
#58 (2026-12-03) those runs ended in `startup_failure`, so the required checks never reported. The policy
is the likely cause; nobody has confirmed it.

The user wants the fix to go through the gate, not the web UI: an agent asks for the policy, and the
user applies it with `gitgatesetup`. The first real run is on PineappleEmperor/ha-skills, an existing
repository, so a request must be able to set only the policy.

## Goals

- `repo_setup` takes an optional Actions policy beside the ruleset.
- A new tool, `actions_policy(repo, policy_file)`, asks for an Actions policy alone on an existing
  repository. It is applied with the same `gitgatesetup <id>`.
- `gitgatesetup` shows the policy as `current → wanted`, asks, creates or updates it, and reads it back.

## Non-goals

- Deleting policies, `restrict_actions_actors` rules, organization or enterprise policies, and
  `evaluate` enforcement (GitHub Enterprise only).
- Requests for other subsets of settings (topics alone, a ruleset alone).
- Agents reading policies: the gate's own token cannot (api_get answers 403), and that is unchanged.

## Anti-goals

- A policy that opens `pull_request_target`, or any event, to every workflow in a repository.
- Replacing a policy someone made on GitHub without showing what changes.
- A policy-only request that creates a repository.

## Approaches

1. One tool with two shapes: `repo_setup` gains `policy_file`, and description, topics and ruleset
   become optional but all-or-none. One tool and one record, but arguments that are required only
   sometimes.
2. A separate `actions_policy` tool for the policy-only request, plus `policy_file` on `repo_setup`
   for full setups. Each tool's required arguments are plain; the cost is one more tool in the server,
   the relay and the tool-list tests. The user chose this one.
3. Every setting optional in any combination. More than was asked, and a new repository could be
   created without a ruleset.

## Design

### The policy file

`check_policy(data, path)` in `setup.py`, used by both tools and again when a record is read back. A
policy file must be:

- at most 64 KiB, one JSON object, keys only `name`, `enforcement`, `conditions`, `rules`;
- `name`: one line, at most 100 characters;
- `enforcement`: `"active"`;
- `conditions`: an object with only `workflow_path`, whose `include` is a list of 1 to 20 unique
  paths and whose `exclude` is `[]`. Each path is `.github/workflows/<file>.yml` or `.yaml`, where
  `<file>` is letters, digits, `.`, `_` and `-`, with no wildcard, no `~ALL` and no `..`. Explicit
  files are a gate choice; GitHub may accept patterns.
- `rules`: exactly one rule, `{"type": "restrict_action_events", "parameters": {"allowed_events":
  [...]}}`, with 1 to 20 unique event names of lowercase letters and `_`.

The ha-skills draft passes these checks. Tests and the smoke section use it as the real case:

```json
{"name": "Allow pull_request_target for PR checks", "enforcement": "active",
 "conditions": {"workflow_path": {"include": [".github/workflows/pr-checks.yml", ".github/workflows/lint-pr.yml"], "exclude": []}},
 "rules": [{"type": "restrict_action_events", "parameters": {"allowed_events": ["pull_request_target"]}}]}
```

### The `actions_policy` tool

`actions_policy(repo, policy_file)`, with `ALWAYS_ASK` like `repo_setup`. It requires write access to
`repo` in the rules, reads the file from the workspace as `ruleset_file` is read, checks it, records a
setup and answers as `repo_setup` does: `Setup <id> recorded for <repo>. ... gitgatesetup <id>`. It never
calls GitHub. It takes no bundle and no secrets.

`repo_setup` gains `policy_file: str | None = None`, checked the same way and kept in the same record.

### The record

`SetupRequest` gains `policy: dict | None = None`. A record is one of two shapes, and `_recheck`
refuses anything else:

- full: description, topics and ruleset set; policy, handover and secrets optional;
- policy-only: description `None`, topics `()`, ruleset `None`, handover `None`, secrets `()`, policy
  set.

Records written before this change have no `policy` key and parse as full records without a policy.

### `gitgatesetup`

- Listing: a policy-only setup shows as `<id>  <repo>  Actions policy "<name>"`.
- A policy-only setup whose repository is absent (or not visible to the setup app) is not created:
  the run says `<repo> does not exist or the setup app cannot see it; this setup sets only an Actions
  policy.` The outcome is `open`, and nothing is applied.
- A policy-only survey has two items: `repository: already set` and `Actions policy`.
- In a full setup, the policy item comes last, after `main` and the ruleset, because applying stops
  at the first refusal and a refused policy must not hold them back (changed after the final review;
  the first draft put it after the dependency graph). It does not wait for `main`: the policy names
  workflow files, which need not exist yet.
- The REST endpoints (https://docs.github.com/en/rest/actions/policies): list `GET
  /repos/{repo}/actions/policies` answers `{"total_count": n, "policies": [...]}`, paged with
  `per_page` (at most 100) and `page`; `has_parents` defaults to true. Each policy has `id`, `name`,
  `target`, `source_type`, `source`, `enforcement`, `conditions`, `rules` and more. `GET
  .../policies/{id}` answers one policy; `POST` creates (201); `PUT .../policies/{id}` updates (200).
  The page does not say whether names are unique, nor the `source_type` value for a repository.
- Finding it: the list with `has_parents=false`, all pages, keeping entries whose `name` equals the
  requested one. `source_type` is not checked, since its value is not documented. In a repository
  created in the same run, the list is not read: the item is `absent`.
  - none: `absent → "<name>"; allows <events> for <paths>`; apply is `POST`.
  - one: read it in full. If it matches (below), the item is `already set`. Otherwise the line shows
    the differing events, paths and enforcement, and a `removes:` part naming anything GitHub's copy
    holds that the request does not: other rules (such as `restrict_actions_actors`), other events,
    paths, and `exclude` entries. Apply is `PUT` with the full body, so nothing is left to GitHub's
    partial-update rules (the REST page does not say what an omitted `rules` does).
  - a shape `gitgatesetup` cannot read: `unreadable → <wanted>`, replaced whole, as for rulesets.
  - more than one: no apply; the line names the ids and says to remove the extras on GitHub. The
    setup stays open.
- Matching: GitHub may reorder lists or leave out an empty `exclude`, so `_subset` is not reused.
  A live policy matches when its name and enforcement are equal, its `allowed_events` and `include`
  equal the request's as sets, its `exclude` is empty or absent, and it has no other rule.
- Reading refused: a 403 or 404 on the list or on one policy does not end the run. The item reads
  `unreadable by the setup app (<status>); the app may lack a permission` with no apply, the other
  items go ahead, and the setup stays open. A policy-only run then applies nothing and ends `open`.
  The run does not POST without having read the list, because that could create a second policy of
  the same name.
- Verifying, errors on apply, 403/404 handling (`the app may not be installed ... or may lack a
  permission`), audit lines, expiry and locking are as for the other items.

### Permission

The REST page names no permission. A summary of GitHub's permission tables (the rows were not seen
verbatim) puts the repository policy endpoints under Administration: write, for GitHub App user tokens.
The setup app already has `administration: write`. If GitHub refuses with 403, the run says the app may
lack a permission; changing the app's permissions is then a separate decision for the user. The smoke
test and the first ha-skills run confirm it.

### Docs and wiring

- `call.TOOLS`, the server tool with its docstring, the server `INSTRUCTIONS` line on repository
  settings, and the tool lists in `tests/test_server.py` and `tests/test_relay.py`.
- README: the tool list and the `gitgatesetup` section. `docs/design.md`: the setup section.
- `docs/smoke.md`: a section that runs `actions_policy` on a scratch repository, then once more on a
  policy that differs, and checks GitHub's copy after each run.
- Claude Code asks before every `actions_policy` call through `ALWAYS_ASK`; no settings change is needed.

## Calls made without the user

These were settled by the designer, not asked of the user:

- Explicit workflow files only, one `restrict_action_events` rule, enforcement `active`.
- Matching by name with `has_parents=false`, without checking `source_type`.
- Comparing as sets, and treating an absent `exclude` as empty.
- A `removes:` part on the replace line.
- A refused read leaves the item unapplied and the setup open, and does not end the run.
- In a full setup the policy goes last and does not wait for `main`.

## Left to the builder

- Test layout and names, following `tests/test_setup.py` and `tests/test_setupcli.py`.
- The exact wording of plan lines, within the shapes above.
- Whether `GitHub` gets `policies`, `policy`, `create_policy` and `update_policy` methods (likely,
  mirroring the ruleset ones).
