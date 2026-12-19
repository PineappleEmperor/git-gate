# Commit and PR title style through the gate: design

## Why

Agents write commit subjects and PR titles that drift into prose: long, several clauses, no verb up
front. This repository's own history has examples, such as
`docs: gitgatesetup's interrupted outcome, run lock, record re-check and two-POST revoke` (86
characters). The user is restructuring the hooks around their agents, and wants the checks that need no
judgment done in the gate, where no harness setting or `--no-verify` can skip them and no model runs.

The release-flow repositories already have these rules locally, in `.githooks/commit-msg` and
release-flow's `lint-pr.yml`. A local hook only runs where someone enabled it, so the gate is the
backstop for every push and PR that goes through it.

The user also wants no AI attribution in commits or PRs (`Co-Authored-By: Claude ...`, "Generated with
Claude Code"). Claude Code adds those lines unless its `attribution` setting is cleared, so the gate's
refusal of them is a switch the user turns on once that setting is off.

## Goals

- A repository can name a commit style in `rules.toml`. With one set, `push` refuses new commits that
  break it, and `pr_write` and `pr_merge` refuse titles and bodies that break it.
- Softer signs of prose in a subject or title come back as warnings in the reply. A style can turn
  `and` and a word list into refusals.
- One switch makes `push`, `pr_write` and `pr_merge` refuse AI attribution.
- Styles are named and shared: one `release-flow` style for release-flow, ha-skills, ha-integration-ci,
  ha-panel-ci, ha-ci-testing, ananas-shield and the Home Assistant custom integration repos on that
  stack.

## Non-goals

- Running humanizer or any model. Judging prose stays with the agent's skills.
- Reading a repository's `lint-pr.yml`, hooks or any other file to learn its style.
- Checking commits a push does not add, commits already on GitHub, or the user's own pushes through
  `gitgatepush`.
- Issue titles and bodies, and imperative mood.

## Anti-goals

- A check that refuses a subject the Conventional Commits 1.0.0 spec accepts, unless the repository's
  style says so in `rules.toml`.
- A refusal that needs a force-push to fix.
- Turning AI-attribution refusal on by default, which would lock out every session that still adds it.
- Refusing an empty PR body under the release-flow style: auto-draft-pr.yml opens PRs with an empty
  body, and release notes come from commit subjects.

## What the spec says, and what is the repository's choice

From https://www.conventionalcommits.org/en/v1.0.0/:

- The first line is `<type>[(scope)][!]: <description>`: a type, an optional scope noun in parentheses,
  an optional `!`, then a colon and a space, then the description (rules 1, 4 and 5).
- Any type may be used (rule 14).
- A breaking change is marked by `!` before the colon, or by a `BREAKING CHANGE: ` footer, or both.
  With `!`, the footer may be left out (rules 11 to 13). `BREAKING-CHANGE` is the same token as a footer
  (rule 16).
- Types are not case-sensitive. `BREAKING CHANGE` must be uppercase (rule 15).
- The spec says nothing about length, case, a trailing period, mood or body lines.

So the shape is the spec's. Everything else in a style is the repository's choice. The
conventional-commit-review skill says the same about length: read it from the repository's history
rather than assume one.

## The release-flow rules

From release-flow's `lint-pr.yml` and `.githooks/commit-msg`, as the user gave them and as ha-skills'
copy of the hook shows:

- PR titles and squash commit titles: `feat`, `fix`, `chore`, `docs`, `refactor`, `perf`, `test`,
  `build`, `ci`, `style`. `revert` is left out because it maps to no release-drafter label.
- Commit subjects on push: those ten and `revert`. auto-draft-pr.yml retypes `revert:` commits when it
  builds PR titles.
- At most 72 characters. Lowercase after the colon. No trailing period.
- Scope, when present, is `[a-z0-9._/-]+`.
- No `and` after the colon: the hook matches it as a whole word, case-sensitively
  (`sed 's/^[^:]*: //' | grep -Eqw 'and'`).
- None of these words anywhere in the subject, ignoring case and as whole words: `actually`,
  `really`, `properly`, `simply`, `just`, `finally`, `nobody`, `somehow`, `stuff`, `magic`, `nice`.
- Breaking changes are marked only with `!`. A line starting `BREAKING CHANGE:` or
  `BREAKING-CHANGE:`, in any case, is refused, because release-flow reads only the `!`, so a footer
  declares a break nothing acts on.
- Commits are subject-only. Below the subject, a message holds only blank lines, trailers
  (`^[A-Za-z][A-Za-z-]*: `) and lines starting `Closes #`, `Refs #`, `Fixes #` or `Resolves #`
  (case-sensitive).
- Subjects starting `Merge `, `Revert `, `fixup! ` or `squash! ` pass every check except length, as the
  hook lets them through.
- PR bodies may be empty.

The gate's checks for this style are meant to give exactly the hook's answer, so a push that skipped
the hook is refused for the same reasons. The one difference is AI attribution, below.

## Design

### Rules file

A new top-level table holds named styles:

```toml
[commit_styles.release-flow]
commit_types = ["build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test"]
title_types = ["build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "style", "test"]
max_length = 72
lowercase = true
refuse_and = true
refuse_words = ["actually", "finally", "just", "magic", "nice", "nobody", "properly", "really", "simply", "somehow", "stuff"]
breaking = "bang"
body = "trailers"

[repos."PineappleEmperor/ha-skills"]
commit_style = "release-flow"
```

- `commit_types`: the types a commit subject may use on push. 1 to 50 unique names of lowercase
  letters, matched exactly, which is stricter than the spec's case rule. Required.
- `title_types`: the types a PR title or squash commit title may use. Same form. Optional; without it,
  `commit_types` applies.
- `max_length`: 20 to 256, the whole first line in characters. Optional; without it PR titles are
  limited to 256 (`MAX_TITLE`) and commit subjects have no cap.
- `lowercase`: the description starts with a lowercase letter. Optional, default false.
- `refuse_and`: refuse `and` as a whole word, case-sensitive, after the first `: `. Optional, default
  false; when false, `and` is a warning.
- `refuse_words`: up to 100 unique words of letters only, refused anywhere in the subject as whole words,
  ignoring case. Optional, default none.
- `breaking`: `"either"` accepts `!`, a footer, or both, as the spec does. `"bang"` refuses any
  `BREAKING CHANGE:` or `BREAKING-CHANGE:` footer, so `!` is the only mark. Optional, default
  `"either"`.
- `body`: `"any"` allows any commit body. `"trailers"` allows only blank lines, trailers and the four
  issue references, matched as the hook matches them. Optional, default `"any"`.
- `empty_body`: PR bodies must be empty. Optional, default false. The release-flow style leaves it
  unset.
- `max_body_length`: a cap below `MAX_BODY` (65536) for PR bodies. Optional.
- Under any style, a trailing period on the first line is refused, and a scope must match
  `[a-z0-9._/-]+`. Neither is a key.

`commit_style` joins `OPTION_KEYS` in `[repos]`. Styles need a v2 rules file (one with `[sessions]`);
a v1 file is not given them, since `gitgaterules` already asks for v1 files to be migrated.
`commit_style` must name a style in `[commit_styles]`. `gitgaterules check` reports one that does not, and warns about a style no
repository uses. A repository without `commit_style` is checked as today.

A new top-level setting turns on the attribution check for every repository:

```toml
ai_attribution = "refuse"   # or "allow", the default
```

`gitgaterules` keeps both in its canonical text: `[commit_styles]` is rendered like `[repos]`, one
sub-table per style, sorted, and `ai_attribution` with the other settings. A command sets or clears a
repository's style, as `no-ci` does: `gitgaterules commit-style <owner/name> <style|none>`. Styles
themselves are edited by hand, then checked.

### The check

One pure module, `style.py`, used by all three tools:

- `subject(line, types, style) -> (problems, warnings)`. Problems, each a short reason: longer than
  `max_length`; not the spec's shape; a scope outside `[a-z0-9._/-]+`; a type not in `types`; an
  uppercase or non-letter start under `lowercase`; ends in `.`; `and` under `refuse_and`; a word from
  `refuse_words`. Warnings: a comma or `;`; the words `so`, `because`, `which` or `once`, and `and` when
  it is not refused; a description that starts with `a`, `an` or `the`; an em dash, an en dash or ` - `.
  On push, a commit subject starting `Merge `, `Revert `, `fixup! ` or `squash! ` is checked for length
  only. PR titles and `pr_merge` titles get no such exemption.
- `message(text, style) -> problems`: the lines below the subject, under `breaking` and `body`. Skipped
  for those four kinds of subject. For pushed commits it skips body lines starting `#`, as the hook
  does. For `pr_merge` squash bodies it does not, because GitHub keeps `#` lines in the squash commit.
- `attribution(text) -> list[str]`: the lines that credit an AI tool. A line counts when, ignoring case,
  it is a `Co-Authored-By:` trailer naming Claude, Anthropic, Gemini, Antigravity, Copilot, Codex,
  ChatGPT or OpenAI, or holding `noreply@anthropic.com`; a `Claude-Session:` trailer; or a line holding
  `Generated with` followed by one of those names. Claude and Anthropic count inside a longer word
  (`SuperClaude`), as in the hook; the other names count as whole words. This covers the hook's
  patterns. The list is in code, and adding a name is a code change. A human `Co-Authored-By` passes.
  Unlike the hook, this check also applies to `Merge `, `Revert `, `fixup! ` and `squash! ` commits,
  since the user wants no AI attribution anywhere.

The first line of a commit message, after leading blank lines, is its subject.

### `push`

After the bundle is unbundled into the mirror and before the handover decision, the gate reads the
messages of the commits the push adds: those reachable from the pushed commit and not from any branch
on GitHub (the mirror's heads after sync). This is wider than the comparison `protected_changes` uses,
the branch and the default branch's tip, because commits on any GitHub branch are already there,
where the agent can't reword them. Merge commits (more than one parent) skip the style checks.
Subjects are checked against `commit_types`. A message that is not UTF-8 is a problem.

If any commit has a problem, the push is refused, not handed over, with one line per commit:

```
Not pushed: 2 commit(s) break PineappleEmperor/ha-skills's commit style "release-flow":
  1a2b3c4d5e6f fix: the parser handles trailing commas, so JSON5 works: longer than 72 characters
  9f8e7d6c5b4a Fixed it.: not "<type>[(scope)][!]: <description>"; ends in "."
None of these commits is on GitHub yet: reword them locally and push again.
```

This check runs first because a handover would ask the user to push commits the style refuses. With
`ai_attribution = "refuse"`, a commit whose message has an attribution line is refused the same way,
naming the line. With no problems, warnings follow the push's usual reply, one per commit.

The gate reads messages only from its own mirror, after git has checked every object's hash. It never
reads the agent's repository.

### `pr_write` and `pr_merge`

- `pr_write create` and `edit` check `title` against `title_types`, and the body against `empty_body`,
  `max_body_length` and, when on, `attribution`. An empty body always passes those. A refusal names what
  to change, and warnings follow the reply.
- `pr_merge` checks its `title`, which becomes the squash commit's subject on the default branch,
  against `title_types`, and its body as that commit's message: `message` and `attribution`.
- Close, reopen and ready take no text and are not checked.

### Docs and wiring

- `config.py`: `RepoOptions.commit_style`, the `[commit_styles]` table and `ai_attribution` parsed and
  checked; `RepoRules` carries the resolved style.
- `rulescli.py`: render, check and the `commit-style` command.
- `gate.py`, `writes.py`, `merge.py`: the calls above. `mirror.py`: a method returning the messages and
  parent counts of the commits reachable from the pushed commit and from no branch in the mirror.
- The `pr_write`, `pr_merge` and `push` docstrings and the server `INSTRUCTIONS` say that a repository
  may have a commit style and that the reply names what to fix.
- README: the rules-file section and the tool list. `docs/design.md`: the push checks.
  `docs/smoke.md`: a section that pushes one commit that breaks a scratch style, then a reworded one,
  and opens a PR with a title that only warns.

## Calls made without the user

- Styles as a named top-level table that a repository names, because `gitgaterules` cannot rewrite a
  nested table inside a `[repos]` entry, and a preset was asked for anyway.
- Styles only in v2 rules files.
- Types matched exactly in lowercase, stricter than the spec, as the hook does.
- A trailing period and a scope outside `[a-z0-9._/-]+` always refused under a style, with no keys.
- `ai_attribution` global rather than per repository: the user wants it everywhere once Claude Code's
  attribution is off.
- A style refusal on push is a plain refusal, never a handover, and is checked first.
- Merge commits skipped by parent count, and `Merge `, `Revert `, `fixup! ` and `squash! ` subjects
  checked for length only, as the hook does.
- The attribution name list lives in code, and the attribution check also covers the subjects the hook
  lets through.

## Decided by the user

- Per-repo styles in `rules.toml`, with a reusable `release-flow` preset, rather than reading
  `lint-pr.yml`.
- The release-flow values above, including `revert` for commits but not titles, and `!` only.
- Empty PR bodies pass; `empty_body` and `max_body_length` are optional per style.
- `and` after the colon and the editorialising words are refusals the style can turn on, and are on for
  `release-flow`, for exact parity with the hook. Commas, `;`, `so`, `because`, `which`, `once`, leading
  articles and dashes stay warnings.
- AI-attribution refusal is a switch, off until Claude Code's attribution setting is cleared.

## Left to the builder

- Test layout and names, following `tests/test_writes.py`, `tests/test_merge.py`, `tests/test_config.py`
  and `tests/test_rulescli.py`.
- The exact wording of refusals and warnings, within the shapes above.
- The regular expression for the spec's shape, tested against the spec's own examples and the hook's.
