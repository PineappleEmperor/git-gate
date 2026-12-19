# Commit and PR title style through the gate: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A repository names a commit style in `rules.toml`. `push` refuses new commits that break it, `pr_write` and `pr_merge` refuse titles and bodies that break it, softer prose signs come back as warnings, and one switch refuses AI attribution. The `release-flow` style gives exactly the answer of release-flow's `.githooks/commit-msg`.

**Architecture:** A pure module, `style.py`, holds `CommitStyle`, its parser and the checks. `config.py` parses `[commit_styles]`, the `commit_style` repo option and `ai_attribution`, and resolves each repo's style into `RepoRules`. `gate.push`, `writes.pr` and `merge.merge` call the checks. `gitgaterules` renders the new table and gains a `commit-style` command.

**Tech Stack:** Python 3.14, `mcp==2.1.1`, pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-18-commit-style-design.md`

## Global Constraints

- Tests: `.venv/bin/pytest <file> -q`. Lint: `.venv/bin/ruff check src tests` and `.venv/bin/ruff format --check src tests`. Full run: `scripts/ci.sh`.
- Styles exist only in v2 rules files. A repo without `commit_style` behaves exactly as today, with no new GitHub calls and no new output.
- Under any style: a trailing period on the first line is refused, and a scope must match `[a-z0-9._/-]+`.
- Commit subjects starting `Merge `, `Revert `, `fixup! ` or `squash! ` are checked for length only, and their bodies are not checked. PR titles and `pr_merge` titles get no exemption. The attribution check applies to every commit.
- `and` under `refuse_and`: a whole word, case-sensitive, in the text after the first `: `. Words under `refuse_words`: whole words, ignoring case, anywhere in the subject. Both use the hook's word boundaries (`grep -w` / `\b`): letters, digits and `_` are word characters.
- Body under `body = "trailers"`: each non-blank line below the subject matches `^[A-Za-z][A-Za-z-]*: ` or `^(Closes|Refs|Fixes|Resolves) #`. Breaking footer under `breaking = "bang"`: any line matching `^BREAKING[ -]CHANGE:` ignoring case.
- Style refusals on push are plain `Refused`, never handovers, and are decided before the handover decision.
- Text quoted back from a commit or title is cut to 80 characters and has unprintable characters replaced, so a refusal is always printable.
- No commit message or PR body carries AI attribution. Commit messages go through the conventional-commit-review skill; docs prose through humanizer.
- Temp files go in `<repo>/.tmp/`, never `/tmp`.

## Review Focus

- Parity: every case in the hook-parity table gets the same accept or refuse from `style.py` as from the hook run with bash (Task 1).
- A repo without `commit_style` (or with `ai_attribution` unset): push, `pr_write` and `pr_merge` replies are byte-for-byte what they are today (Tasks 4 and 5).
- A push that adds a style-breaking commit and also touches a handover path: refused for the style, and no handover is recorded (Task 4).
- A commit whose message is not UTF-8, or carries an `encoding` header other than UTF-8: refused, never decoded with replacement and passed (Task 4).
- A `[commit_styles]` entry gitgaterules cannot render, a style no repo uses, and a repo naming an unknown style: problems and warnings as the spec says, and `gitgaterules check` shows them (Tasks 2 and 3).

---

### Task 1: `style.py`, the checks

**Files:**
- Create: `src/git_gate/style.py`, `tests/test_style.py`, `tests/data/release-flow-commit-msg` (a byte copy of `PineappleEmperor/ha-skills:.githooks/commit-msg` at its current default-branch commit; record that commit in the file's test docstring)

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class CommitStyle: name: str; commit_types: tuple[str, ...]; title_types: tuple[str, ...]; max_length: int | None = None; lowercase: bool = False; refuse_and: bool = False; refuse_words: tuple[str, ...] = (); breaking: str = "either"; body: str = "any"; empty_body: bool = False; max_body_length: int | None = None`
  - `STYLE_KEYS: tuple[str, ...]` in the order gitgaterules renders them: `commit_types, title_types, max_length, lowercase, refuse_and, refuse_words, breaking, body, empty_body, max_body_length`.
  - `parse_style(name: str, entry: object) -> CommitStyle`, raising `Refused` with one reason. `title_types` defaults to `commit_types`.
  - `subject(line: str, types: tuple[str, ...], style: CommitStyle, *, commit: bool) -> tuple[list[str], list[str]]` (problems, warnings). `commit=True` applies the four exempt prefixes.
  - `message(text: str, style: CommitStyle) -> list[str]` (problems for the lines below the subject; none for exempt subjects).
  - `attribution(text: str) -> list[str]` (the offending lines, cleaned).
  - `split(text: str) -> tuple[str, str]` (subject, rest), dropping leading blank lines.
  - `quote(text: str) -> str` (cut to 80, unprintable replaced).

- [ ] **Step 1: Write the failing tests.**
  - `test_parse_style_accepts_the_release_flow_preset` with the spec's TOML values; `title_types` omitted defaults to `commit_types`.
  - `test_parse_style_refuses` parametrized: not a table; unknown key; `commit_types` missing, empty, 51 names, a duplicate, `"Feat"`, `"fe-at"`; `max_length` 19, 257, `"72"`, `true`; `lowercase = "yes"`; `breaking = "both"`; `body = "none"`; `refuse_words` with `"two words"` or 101 entries; `max_body_length` 0 or 65537.
  - `test_subject_problems` parametrized, each line and the reason fragment it must produce, under the release-flow style: 73 characters (`longer than 72`); `Fix: x` (`type`); `fix x` (`shape`); `fix(Scope): x` (`scope`); `fix: X` (`lowercase`); `fix: 1x` (`lowercase`); `fix: x.` (`period`); `fix: a and b` (`and`); `fix: just x` and `fix: Really x` (`really`/`just`); `fix!: x` passes; `revert: x` passes as a commit and fails as a title.
  - `test_subject_warnings`: `fix: a, b` (comma); `fix: a; b`; `fix: x so y`; `because`, `which`, `once`; `fix: the x`; `fix: x — y`, `fix: x – y`, `fix: x - y`; `and` is a warning under a style with `refuse_and = false`.
  - `test_exempt_commit_subjects_check_length_only`: `Merge branch x`, `Revert "fix: x"`, `fixup! fix: x`, `squash! x` pass as commits; at 73 characters they fail; as titles they fail the shape.
  - `test_message_problems`: under `body = "trailers"`, a narrative line refused, `Signed-off-by: A <a@b>` and `Closes #12` pass, `closes #12` refused (case); under `breaking = "bang"`, `BREAKING CHANGE: x` and `breaking-change: x` refused; under the defaults nothing is refused.
  - `test_attribution` parametrized: `Co-Authored-By: Claude <noreply@anthropic.com>`, `co-authored-by: Gemini`, `Claude-Session: https://...`, `🤖 Generated with [Claude Code](https://claude.com/claude-code)` found; `Co-Authored-By: Alice <a@b>` not.
  - `test_style_matches_the_release_flow_hook`: for a table of at least 40 messages (every case above, plus the hook's own error cases), write each to `<tmp_path>/msg`, run `bash tests/data/release-flow-commit-msg <file>` with `subprocess.run`, and assert `hook exit == 0` equals "no problems from `subject(..., commit=True)`, `message` and, for non-exempt subjects, `attribution`". Skip the test if `bash` is missing.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_style.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `style.py`. The shape regex is `^(?P<type>[A-Za-z]+)(\((?P<scope>[^)]*)\))?(?P<bang>!)?: (?P<desc>.+)$`; check the scope, type and description separately so each reason is precise. Length is `len(line)`.
- [ ] **Step 4:** Run `.venv/bin/pytest tests/test_style.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: add commit style checks`.

### Task 2: Styles in the rules file

**Files:**
- Modify: `src/git_gate/config.py` (`OPTION_KEYS`, `SETTINGS`, `TOP_KEYS_V2`, `RepoOptions`, `RepoRules`, `Rules`, `_settings`, `_parse_options`, `_parse_v2`, `Rules.scoped`)
- Test: `tests/test_config.py`

**Interfaces:**
- Consumes: `parse_style`, `CommitStyle` (Task 1).
- Produces: `RepoOptions.commit_style: str | None = None`; `RepoRules.style: CommitStyle | None = None`; `Rules.styles: dict[str, CommitStyle]` (default empty); `Rules.ai_attribution: str = "allow"`; `"commit_style"` in `OPTION_KEYS`; `"ai_attribution"` in `SETTINGS`; `"commit_styles"` in `TOP_KEYS_V2`.

- [ ] **Step 1: Write the failing tests.**
  - `test_a_repo_gets_its_named_style`: v2 file with the release-flow style and `commit_style = "release-flow"` on a repo a session reaches; `rules.scoped(folder).repo(name).style.name == "release-flow"`.
  - `test_a_repo_without_a_style_has_none`.
  - `test_unknown_style_is_a_problem` naming `[repos."me/app"]` and the style name.
  - `test_a_bad_style_is_a_problem` (one `parse_style` refusal surfaces as a `Problem` at `("commit_styles", name)`).
  - `test_an_unused_style_is_a_warning`.
  - `test_commit_styles_must_be_a_table`.
  - `test_ai_attribution` parametrized: absent → `"allow"`; `"refuse"`; `"no"` is a problem.
  - `test_a_v1_file_with_commit_styles_is_refused` (unknown top-level key, as today).
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_config.py -q`. Expected: FAIL on the new tests only.
- [ ] **Step 3: Implement.** Parse `[commit_styles]` in `_parse_v2` before `_parse_repo_options`; a repo naming an unknown style is a problem there, not at scoping. `_parse_options` checks `commit_style` is a non-empty string. `scoped` fills `RepoRules.style` from `styles`.
- [ ] **Step 4:** Run `.venv/bin/pytest tests/test_config.py tests/test_scope.py tests/test_sessions.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: name commit styles in the rules file`.

### Task 3: `gitgaterules` keeps styles

**Files:**
- Modify: `src/git_gate/rulescli.py` (`TABLE_ORDER`, `KEY_ORDER`, `render`, a new `cmd_commit_style` beside `cmd_no_ci`, the command table ~line 917, the help text)
- Test: `tests/test_rulescli.py`

**Interfaces:**
- Consumes: `STYLE_KEYS` (Task 1), the config changes (Task 2).
- Produces: `TABLE_ORDER = ("groups", "sessions", "repos", "commit_styles")`; `KEY_ORDER["commit_styles"] = STYLE_KEYS`; `cmd_commit_style(args: list[str], say) -> int` for `gitgaterules commit-style <owner/name> <style|none>`.

- [ ] **Step 1: Write the failing tests.**
  - `test_render_keeps_commit_styles`: a file with two styles and `ai_attribution = "refuse"` renders with `[commit_styles.<name>]` sub-tables after `[repos]`, keys in `STYLE_KEYS` order, lists sorted, and parses back to the same rules.
  - `test_commit_style_sets_and_clears`: `commit-style me/app release-flow` adds the key; `none` removes it and drops an emptied `[repos]` entry, as `no-ci off` does.
  - `test_commit_style_refuses_an_unknown_style`: the edit is refused by the check, and the file is unchanged.
  - `test_check_shows_style_problems`: `gitgaterules check` prints the unknown-style problem and the unused-style warning.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_rulescli.py -q`. Expected: FAIL on the new tests only.
- [ ] **Step 3: Implement.** `render` treats `commit_styles` like `repos` (one sub-table per entry). `cmd_commit_style` mirrors `cmd_no_ci`.
- [ ] **Step 4:** Run `.venv/bin/pytest tests/test_rulescli.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: set a repo's commit style with gitgaterules`.

### Task 4: `push` checks the commits it adds

**Files:**
- Modify: `src/git_gate/mirror.py` (beside `new_commits`, ~line 272), `src/git_gate/gate.py` (`push`, ~line 320-380)
- Test: `tests/test_mirror.py`, `tests/test_push.py`

**Interfaces:**
- Consumes: `RepoRules.style`, `Rules.ai_attribution` (Task 2); `split`, `subject`, `message`, `attribution`, `quote` (Task 1).
- Produces: `Mirror.commit_messages(repo: str, sha: str, exclude: tuple[str | None, ...], rules: Rules) -> list[tuple[str, int, str]]` (sha, parent count, message), oldest first, for commits reachable from `sha` and from none of `exclude`. It reads raw objects (`cat-file --batch`), takes the message after the header's blank line, and raises `Refused` for a message that does not encode back to UTF-8 (a lone surrogate from `surrogateescape`) or a header `encoding` other than UTF-8.

- [ ] **Step 1: Write the failing tests.**
  - `tests/test_mirror.py`: `test_commit_messages_lists_new_commits_with_parents` (a linear commit and a merge, excluded base); `test_commit_messages_refuses_non_utf8` (a commit made with `-c i18n.commitEncoding=latin1` and a latin-1 byte).
  - `tests/test_push.py`, with the release-flow style on the test repo:
    - `test_push_refuses_a_commit_that_breaks_the_style`: refusal starts `Not pushed: 1 commit(s) break`, names the 12-hex sha and the reason, ends with the reword advice; nothing pushed; no handover record.
    - `test_style_refusal_comes_before_a_handover`: the bad commit also changes `.github/workflows/ci.yml` → the style refusal, no handover.
    - `test_merge_commits_are_not_checked` and `test_commits_already_on_the_branch_are_not_checked`.
    - `test_push_warns_but_pushes`: `fix: a, b` → pushed, reply has a `Warning:` line naming the sha.
    - `test_attribution_refused_only_when_switched_on`: a `Co-Authored-By: Claude` trailer passes with `ai_attribution` unset and is refused with `"refuse"`, also on a `fixup! ` commit.
    - `test_no_style_no_change`: the existing push reply is unchanged and `commit_messages` is not called.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_mirror.py tests/test_push.py -q`. Expected: FAIL on the new tests only.
- [ ] **Step 3: Implement.** In `push`, after the `found.stale` check and before `reasons`, when the repo has a style or `ai_attribution == "refuse"`: read `commit_messages(repo, sha, (remote, default_tip), rules)`, skip entries with more than one parent, and collect problems and warnings per commit. Problems raise `Refused` in the spec's format; warnings are appended to the reply.
- [ ] **Step 4:** Run `.venv/bin/pytest tests/test_mirror.py tests/test_push.py tests/test_handover.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: check new commits against the repo's style on push`.

### Task 5: `pr_write` and `pr_merge`

**Files:**
- Modify: `src/git_gate/writes.py` (`pr`, ~line 206), `src/git_gate/merge.py` (`merge`, ~line 131)
- Test: `tests/test_writes.py`, `tests/test_merge.py`

**Interfaces:**
- Consumes: `RepoRules.style`, `Rules.ai_attribution` (Task 2); `subject`, `message`, `attribution` (Task 1).

- [ ] **Step 1: Write the failing tests.**
  - `tests/test_writes.py`, release-flow style on `me/app`:
    - `test_pr_title_must_follow_the_style` parametrized `create` and `edit`: `revert: x` refused (title types), `Fix it` refused (shape), `fix: x` passes; no GitHub write on a refusal.
    - `test_pr_title_warnings_follow_the_reply`.
    - `test_an_empty_pr_body_passes`: `create` with no `body_file`, and with an empty file.
    - `test_empty_body_and_max_body_length`: a style with `empty_body = true` refuses a non-empty body; `max_body_length = 10` refuses 11 characters.
    - `test_pr_body_attribution_refused_when_switched_on`.
    - `test_no_style_no_change` for `create` and `edit`.
  - `tests/test_merge.py`:
    - `test_merge_title_must_follow_the_style` (`revert: x` and a 73-character title refused before any GitHub call).
    - `test_merge_body_follows_body_and_breaking` (a narrative line and a `BREAKING CHANGE:` line refused).
    - `test_merge_body_attribution_refused_when_switched_on`.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/test_writes.py tests/test_merge.py -q`. Expected: FAIL on the new tests only.
- [ ] **Step 3: Implement.** In `pr`, after the existing argument checks and before any GitHub call, check `title` (when given) against `title_types` with `commit=False`, and the body (when given) against `empty_body`, `max_body_length` and `attribution`. In `merge`, after `_line(title, ...)` and the body read, check the title the same way and the body with `message` and `attribution`.
- [ ] **Step 4:** Run `.venv/bin/pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: check PR and merge titles against the repo's style`.

### Task 6: Tool text, docs and smoke test

**Files:**
- Modify: `src/git_gate/server.py` (`INSTRUCTIONS`, the `push`, `pr_write` and `pr_merge` docstrings), `tests/test_server.py`, `README.md` (rules-file section, tool list), `docs/design.md` (push checks), `docs/smoke.md` (new section at the end)

- [ ] **Step 1:** `INSTRUCTIONS` gains one line: `A repository may have a commit style: push, pr_write and pr_merge refuse commits and titles that break it and say what to fix; reword unpushed commits locally.` The three docstrings say the same in one sentence each. `tests/test_server.py`: assert the line is in `INSTRUCTIONS`.
- [ ] **Step 2:** README: `[commit_styles]`, every key, the release-flow example, `commit_style`, `ai_attribution` (and that Claude Code's `attribution` setting must be cleared before switching it on), and `gitgaterules commit-style`. `docs/design.md`: where the push check sits and why it is not a handover.
- [ ] **Step 3:** `docs/smoke.md` section "Commit style": on the scratch repo, the user sets a style with `gitgaterules commit-style`; the agent pushes one commit `Fixed the thing.` (expect the refusal naming its sha), rewords it to `fix: correct the thing` (expect a push), and opens a PR titled `fix: correct the thing, and tidy` under a style without `refuse_and` (expect the PR and two warnings).
- [ ] **Step 4:** Run the changed prose through humanizer; run `scripts/ci.sh`. Expected: PASS.
- [ ] **Step 5: Commit** `docs: describe commit styles through the gate`.
