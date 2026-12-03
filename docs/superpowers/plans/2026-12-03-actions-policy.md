# Actions policies through the gate: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Agents ask for a GitHub Actions policy, either with `repo_setup(..., policy_file=)` or alone with the new `actions_policy(repo, policy_file)`, and the user applies it with `gitgatesetup <id>`.

**Architecture:** A policy is one more setting in a setup record, checked by `check_policy` in `setup.py`. A record is full (description, topics, ruleset, optional policy) or policy-only (policy alone). `gitgatesetup` adds one survey item, `Actions policy`, which finds the repo's own policy by name, compares it as sets, and creates or replaces it.

**Tech Stack:** Python 3.14, `mcp==2.1.1`, pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-03-actions-policy-design.md`

## Global Constraints

- Tests: `.venv/bin/pytest <file> -q`. Lint: `.venv/bin/ruff check src tests` and `.venv/bin/ruff format --check src tests`.
- Policy file: at most 64 KiB; keys only `name`, `enforcement`, `conditions`, `rules`; name one line, at most 100 characters; enforcement `"active"`.
- `conditions` holds only `workflow_path`; `include` is 1 to 20 unique paths matching `.github/workflows/<file>.yml|.yaml`, `<file>` of letters, digits, `.`, `_`, `-`, no `..`; `exclude` is `[]`.
- `rules` is exactly one `{"type": "restrict_action_events", "parameters": {"allowed_events": [...]}}`, 1 to 20 unique event names of lowercase letters and `_`.
- The item is named `Actions policy`. GitHub is read with `has_parents=false`; `source_type` is never checked.
- Nothing ever deletes a policy, and no policy is POSTed without the list having been read (except in a repository created in the same run).
- Temp files go in `<repo>/.tmp/`, never `/tmp`.
- Commit messages go through the conventional-commit-review skill; docs prose through humanizer.

## Review Focus

- GitHub answers the policy with `allowed_events` or `include` reordered, or without `exclude`: it still matches, and a second run changes nothing (Task 4).
- A policy of the same name exists at a parent level: the list query carries `has_parents=false`, so it is never replaced (Task 1).
- A policy file with `*`, `~ALL`, `..` or a path outside `.github/workflows/`: refused when recorded (Task 2).
- A stored record edited to mix shapes (policy-only with a handover, secrets or topics; full without a ruleset): `Setup <id> is unreadable` (Task 2).
- A 403 on the policy list during a full setup: description, topics and ruleset still apply, and the setup stays open (Task 4).

---

### Task 1: GitHub client policy calls

**Files:**
- Modify: `src/git_gate/github.py` (beside `rulesets` … `update_ruleset`, ~line 665)
- Test: `tests/test_github.py`

**Interfaces:**
- Produces: `GitHub.policies(repo: str) -> list[dict]`, `GitHub.policy(repo: str, id: int) -> dict`, `GitHub.create_policy(repo: str, body: dict) -> int`, `GitHub.update_policy(repo: str, id: int, body: dict) -> None`. Errors raise as `_request` raises (`GitHubError` carries `.status`).

- [ ] **Step 1: Write the failing tests**, in the style of the ruleset tests at `tests/test_github.py:711-730`:
  - `test_policies_lists_the_repositorys_own_page_by_page`: replies for `GET repos/me/app/actions/policies?has_parents=false&per_page=100&page=1` → `{"total_count": 101, "policies": [100 dicts]}` and `page=2` → `{"total_count": 101, "policies": [{"id": 100}]}`; assert 101 ids in order and 2 calls.
  - `test_policy_reads_one_in_full`: `GET repos/me/app/actions/policies/42`.
  - `test_create_policy_posts_and_returns_the_id`: `POST repos/me/app/actions/policies` with the body, answer `{"id": 7}` → `7`.
  - Add `(lambda g: g.update_policy("me/app", 42, POLICY), [("PUT", "repos/me/app/actions/policies/42", POLICY)])` to `ADMIN_CASES`. `POLICY` is the ha-skills policy from the spec.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_github.py -q`. Expected: FAIL on the new tests only.
- [ ] **Step 3: Implement the four methods.** `policies` is `_pages(f"repos/{repo}/actions/policies?has_parents=false", "policies")` filtered to dicts; ids go through `int(id)` as the ruleset methods do.
- [ ] **Step 4:** Run `.venv/bin/pytest tests/test_github.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: add GitHub's Actions policy calls`.

### Task 2: Policy checks and the two record shapes

**Files:**
- Modify: `src/git_gate/setup.py`, `src/git_gate/paths.py:70-74`
- Test: `tests/test_setup.py`

**Interfaces:**
- Produces:
  - `check_policy(data: bytes, path: str) -> dict` (the parsed policy, else `Refused`).
  - `SetupRequest`: `description: str | None`, `ruleset: dict | None`, new last field `policy: dict | None = None`, and property `policy_only -> bool` (`ruleset is None`).
  - `Setups.create(repo, description: str | None, topics, ruleset: dict | None, *, policy: dict | None = None, handover=None, secrets=(), created=None)`. A policy-only record is `create(repo, None, (), None, policy=P)`.
  - `paths.EXCHANGE["policy"] = ("Policy file", (".json",))`.

- [ ] **Step 1: Write the failing tests.**
  - `test_check_policy_accepts_the_ha_skills_policy`: returns the dict unchanged; also with `.yaml` paths.
  - `test_check_policy_refuses` parametrized, each a mutation of the ha-skills policy and a `match` fragment: extra key `"target"` (`keys the gate does not set`); `enforcement: "evaluate"` (`'active'`); name with a newline; 101-character name; `conditions` with `repository_name` added; `include: []`; 21 paths; duplicate path; `"*.yml"`, `"~ALL"`, `".github/workflows/../x.yml"`, `"ci.yml"`, `".github/workflows/sub/x.yml"`, `".github/workflows/x.json"`; `exclude: [".github/workflows/a.yml"]`; missing `exclude`; two rules; a `restrict_actions_actors` rule; `allowed_events: []`; `["Pull_Request"]`; duplicate event; 21 events; not JSON; a JSON list; over 64 KiB.
  - `test_policy_only_record_round_trips`: `create(repo, None, (), None, policy=P)` then `get(1)` gives `policy_only` true and the policy.
  - `test_full_record_keeps_its_policy`: `create(..., RULESET, policy=P)`; `get` gives it back, `policy_only` false.
  - `test_a_record_without_a_policy_key_reads_as_full`: write a record dict without `policy` (as the earlier release wrote) and `get` it.
  - Extend the tampered-record parametrization at `tests/test_setup.py:~355` with: policy-only plus `handover: 3`; plus `secrets: ["X"]`; plus `topics: ["a"]`; plus `description: "d"`; `ruleset: None` with a description (full without a ruleset); policy-only with `policy: None`; a policy with `enforcement: "evaluate"`. Each `get` raises `Setup 1 is unreadable`.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_setup.py -q`. Expected: FAIL on the new tests only.
- [ ] **Step 3: Implement** `check_policy` beside `check_ruleset`, with the limits in Global Constraints as module constants. Extend `_parse` to allow `None` for description, ruleset and policy, and `_recheck` to accept exactly the two shapes in the spec ("The record"), running `check_policy` on any policy.
- [ ] **Step 4:** Run `.venv/bin/pytest tests/test_setup.py tests/test_setupcli.py -q`. Expected: PASS (setupcli unchanged so far).
- [ ] **Step 5: Commit** `feat: check Actions policy files and keep them in setups`.

### Task 3: `policy_file` on `repo_setup` and the `actions_policy` tool

**Files:**
- Modify: `src/git_gate/gate.py:583-616`, `src/git_gate/call.py:23-26`, `src/git_gate/server.py` (tool after `repo_setup` ~line 466; `INSTRUCTIONS` line 139-140)
- Test: `tests/test_setup.py`, `tests/test_server.py:22-59`, `tests/test_relay.py:238-242`

**Interfaces:**
- Consumes: `check_policy`, `Setups.create(..., policy=)`, `EXCHANGE["policy"]` (Task 2).
- Produces: `Gate.repo_setup(..., policy_file: str | None = None)`; `Gate.actions_policy(self, rules, token, repo: str, policy_file: str) -> str`; MCP tool `actions_policy(repo: str, policy_file: str)` with `meta=ALWAYS_ASK`; `"actions_policy"` in `call.TOOLS` after `"repo_setup"`.

- [ ] **Step 1: Write the failing tests.**
  - `test_repo_setup_records_a_policy`: `_request(env, policy_file=<ws>/policy.json)`; the record's `policy` equals the file's.
  - `test_actions_policy_records_and_answers`: GitHub factory that raises; answer equals the `repo_setup` answer text with id 1; the record is `policy_only`.
  - `test_actions_policy_needs_write` (read-only, not allowlisted, bad name, as `test_repo_setup_needs_write`).
  - `test_actions_policy_file_outside_workspace` and `test_actions_policy_file_must_be_json` (a `.txt` path refused).
  - `test_actions_policy_checks_the_file` (one bad policy, `Refused`).
  - `tests/test_server.py`: add `"actions_policy"` to `TOOLS`; rename the meta test to `test_repo_setup_and_actions_policy_alone_ask_for_the_user_on_every_call` and pop both. `tests/test_relay.py`: add the name, `len(TOOLS) == 19`.
  - `test_instructions_name_actions_policy`: `"actions_policy" in INSTRUCTIONS`.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_setup.py tests/test_server.py tests/test_relay.py -q`. Expected: FAIL on the new tests only.
- [ ] **Step 3: Implement.** `actions_policy` reads with `read_workspace_file(rules, policy_file, "policy")`. Share the answer text with `repo_setup` through one helper. Server docstring, in the `repo_setup` docstring's style:

  ```
  Ask for a GitHub Actions policy on an existing repository, alone.

  Nothing is applied by this call. It is recorded, and the answer is a command `gitgatesetup <id>`
  that you must hand the user to run in their own terminal; do not retry or work around it. The
  repository must exist; this never creates one.
  - policy_file: absolute path of a *.json Actions policy you wrote, in a workspace and outside dot
    directories below <dir> (except .tmp): name, enforcement "active", conditions.workflow_path with
    explicit .github/workflows/ files in include and exclude [], and one restrict_action_events rule.
  ```

  Add the same `policy_file` line, marked optional, to `repo_setup`'s docstring. `INSTRUCTIONS` line 139-140 becomes: `Repository settings (create, description, topics, Issues, ruleset, Actions policy, first push of main, Actions secret reminders): repo_setup; an Actions policy alone on an existing repository: actions_policy. Then hand the user gitgatesetup <id>.`
- [ ] **Step 4:** Run `.venv/bin/pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: ask for Actions policies through the gate`.

### Task 4: `gitgatesetup` applies the policy in full setups

**Files:**
- Modify: `src/git_gate/setupcli.py` (`_survey` ~line 391; new `_policy` beside `_ruleset`)
- Test: `tests/test_setupcli.py`

**Interfaces:**
- Consumes: Task 1's four methods; `SetupRequest.policy` (Task 2).
- Produces: `_policy(gh: GitHub, s: SetupRequest, live: dict | None) -> Item | None` (None when `s.policy` is None); `_policy_matches(want: dict, have: object) -> bool`. Task 5 reuses `_policy`.

- [ ] **Step 1: Extend the fake and write the failing tests.** `FakeGitHub` gains `policies=()` → `self.live_policies`, methods `policies`, `policy`, `create_policy` (appends with id 60), `update_policy`, and `live_policy(body, id)` adding `id`, `source_type`, `created_at`. Add `create_policy`, `update_policy` to `WRITES`. `POLICY` is the ha-skills policy. Tests:
  - `test_a_fresh_repo_gets_its_policy`: absent repo, setup with `policy=POLICY`; plan shows `Actions policy: absent → "Allow pull_request_target for PR checks"; allows pull_request_target for .github/workflows/pr-checks.yml, .github/workflows/lint-pr.yml`; the item sits after `dependency graph` and before `ruleset`; `policies` is never called before the repo exists; writes include `("create_policy", REPO, POLICY)`; closed.
  - `test_a_policy_github_reorders_is_already_set`: live policy with events and include reversed and no `exclude` key → `Actions policy: already set`, no policy write, closed.
  - `test_a_differing_policy_is_replaced_and_shows_what_it_removes`: live policy allowing `pull_request_target, workflow_dispatch` for three paths with an extra `restrict_actions_actors` rule and an exclude entry → line starts `"Allow pull_request_target for PR checks" (id 9) differs → replace it.`, contains `removes:` naming `restrict_actions_actors`, `event "workflow_dispatch"`, the third path and the excluded path; write is `("update_policy", REPO, 9, POLICY)`.
  - `test_a_differing_enforcement_is_shown`: live `disabled` → line has `enforcement: disabled → active`.
  - `test_a_live_policy_of_an_odd_shape_is_unreadable_and_replaced` (rules not a list): `unreadable →` and `GitHub's copy has an unexpected shape; it is replaced whole.`; `update_policy` sent.
  - `test_two_policies_of_the_same_name_are_left_and_the_setup_stays_open`: ids 4 and 5 → line names both and `remove the extras on GitHub`; no policy write; other items still apply; exit 1, audit `open`.
  - `test_a_refused_policy_read_leaves_the_rest_to_apply` parametrized 403 and 404 on `policies`, and once on `policy`: line `unreadable by the setup app (403); the app may lack a permission`; description, topics and ruleset writes still happen; no policy write; exit 1, setup open.
  - `test_a_refused_policy_write_names_the_install_page`: `create_policy` fails 403 → the existing install-page line.
  - `test_a_setup_without_a_policy_reads_no_policies`: `policies` not in `gh.calls`.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_setupcli.py -q`. Expected: FAIL on the new tests only.
- [ ] **Step 3: Implement `_policy`, `_policy_matches`, a policy `_readable` check and a `removes` helper** following the spec's "gitgatesetup" section and the ruleset helpers they mirror. Catch only `GitHubError` with status 403 or 404 on the two reads. Every value read from GitHub goes through `_clean`. Insert the item in `_survey` after `_graph`.
- [ ] **Step 4:** Run `.venv/bin/pytest tests/test_setupcli.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: apply Actions policies in gitgatesetup`.

### Task 5: Policy-only setups in `gitgatesetup`

**Files:**
- Modify: `src/git_gate/setupcli.py` (`_list` ~line 221, `_survey`)
- Test: `tests/test_setupcli.py`

**Interfaces:**
- Consumes: `SetupRequest.policy_only` (Task 2), `_policy` (Task 4).

- [ ] **Step 1: Write the failing tests.**
  - `test_a_policy_only_setup_sets_just_the_policy`: existing repo; plan items are exactly `repository: already set` and `Actions policy: absent → ...`; the only write is `create_policy`; no `topics`, `dependency_graph_on`, `rulesets` or `branch_rule_rulesets` calls; closed, exit 0.
  - `test_a_policy_only_setup_already_in_place_closes_without_asking`: no `Apply?` prompt, closed.
  - `test_a_policy_only_setup_never_creates_the_repository`: absent repo → `repository:` line contains `this setup sets only an Actions policy`; no writes; exit 1; audit `open`; setup still listed.
  - `test_a_refused_policy_read_on_a_policy_only_setup_stays_open`: 403 on `policies` → no writes, exit 1, open.
  - `test_the_listing_names_a_policy_only_setup`: `1  me/app  Actions policy "Allow pull_request_target for PR checks"`.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_setupcli.py -q`. Expected: FAIL on the new tests only.
- [ ] **Step 3: Implement** a policy-only branch at the top of `_survey`: read the repo; absent gives one repository item with no apply (`absent (or not visible to the setup app); this setup sets only an Actions policy and does not create a repository`); present gives `repository: already set` plus `_policy`. `_list` shows the policy name, cleaned.
- [ ] **Step 4:** Run `.venv/bin/pytest -q`, `.venv/bin/ruff check src tests`, `.venv/bin/ruff format --check src tests`. Expected: all pass.
- [ ] **Step 5: Commit** `feat: set an Actions policy alone with gitgatesetup`.

### Task 6: Docs and smoke test

**Files:**
- Modify: `README.md` (tool list ~line 80, `gitgatesetup` section ~309-372), `docs/design.md` (setup section ~85-144), `docs/smoke.md` (new section after §12)

- [ ] **Step 1:** README: add `actions_policy(repo, policy_file)` to the tool list and `policy_file?` to `repo_setup`'s signature; describe the `Actions policy` item, the policy-only setup and its refusal to create a repository, the refused-read line, and that Claude Code asks before every `actions_policy` call.
- [ ] **Step 2:** `docs/design.md`: the policy checks, the two record shapes, the item's place in the run order (`... dependency graph, Actions policy, push main, ruleset`), matching as sets, the `removes:` part, and the refused-read rule.
- [ ] **Step 3:** `docs/smoke.md` §13 "Actions policy (`actions_policy` and `gitgatesetup`)": on the scratch repo from §12, the agent writes the ha-skills policy to `<abs>/.tmp/policy.json` and calls `actions_policy`; the user runs `gitgatesetup <id>`. Expect the `absent →` line, a closed setup, and `GET /repos/<scratch>/actions/policies?has_parents=false` showing it. Expect, if instead GitHub answers 403, the `unreadable by the setup app` line: record the status and stop, since the app's permission then needs a decision. Then a second request with `workflow_dispatch` added to the events: expect `differs → replace it` and a closed setup; then a third with the original file: expect `removes: event "workflow_dispatch"`. Record whether GitHub returned the lists in the order sent and whether `exclude` was kept.
- [ ] **Step 4:** Run the changed prose through humanizer; run `.venv/bin/pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `docs: describe Actions policies through the gate`.
