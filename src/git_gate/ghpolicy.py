"""gh is retired: which gate tool replaces each gh command an agent used to run. Pure: no I/O.

Agents in a gate session never call gh. Conversations started on a release that still registered
the gh tool can call it until they end; each such call is refused with the tool that does the job.
"""

READS = {
    ("pr", "view"): 'the pr_read tool, action "view"',
    ("pr", "list"): 'the pr_read tool, action "list"',
    ("pr", "diff"): 'the pr_read tool, action "diff"',
    ("pr", "status"): 'the pr_read tool, action "list"',
    ("pr", "checks"): "the checks tool (with wait=true instead of --watch)",
    ("run", "list"): "the runs tool",
    ("run", "view"): "the run tool (its reply has the end of each failed job's log)",
    ("run", "watch"): "the run tool, with wait=true",
    ("run", "download"): "nothing: downloading run artifacts is not supported; the run tool shows failed jobs' logs",
    ("issue", "view"): 'the issue_read tool, action "view"',
    ("issue", "list"): 'the issue_read tool, action "list"',
    ("issue", "status"): 'the issue_read tool, action "list"',
    ("release", "list"): 'the release tool, action "list"',
    ("release", "view"): 'the release tool, action "view"',
    ("release", "download"): "nothing: downloading release assets is not supported; release view lists them",
    ("repo", "view"): 'the api_get tool, path ""',
    ("workflow", "list"): 'the api_get tool, path "actions/workflows"',
    ("workflow", "view"): 'the api_get tool, path "actions/workflows" (or "actions/workflows/<file>")',
    ("label", "list"): 'the api_get tool, path "labels"',
    ("search", "issues"): 'the issue_read tool, action "list" with search (this repo only)',
    ("search", "prs"): 'the pr_read tool, action "list" with search (this repo only)',
    ("api",): "the api_get tool (a GET of a path relative to the repo, with query for its parameters)",
}  # fmt: skip
WRITES = {
    ("pr", "create"): "the pr_write tool, action create",
    ("pr", "edit"): "the pr_write tool, action edit, and the triage tool for labels, assignees and reviewers",
    ("pr", "comment"): "nothing: comments are the user's; say it in your reply to the user",
    ("pr", "review"): "nothing: reviews and approvals are the user's; say it in your reply to the user",
    ("pr", "close"): "the pr_write tool, action close",
    ("pr", "reopen"): "the pr_write tool, action reopen",
    ("pr", "ready"): "the pr_write tool, action ready",
    ("issue", "create"): "the issue_write tool, action create",
    ("issue", "edit"): "the issue_write tool, action edit, and the triage tool for labels and assignees",
    ("issue", "comment"): "nothing: comments are the user's; say it in your reply to the user",
    ("issue", "close"): "the issue_write tool, action close",
    ("issue", "reopen"): "the issue_write tool, action reopen",
    ("run", "rerun"): "the workflow_run tool, action rerun (or rerun_failed for --failed)",
    ("run", "cancel"): "the workflow_run tool, action cancel",
    ("label", "create"): "the label tool, action create",
    ("label", "edit"): "the label tool, action edit",
    ("repo", "clone"): "the clone tool",
    ("pr", "checkout"): "the fetch tool, then a local checkout",
    ("pr", "merge"): "nothing: merging lands code on the base branch, which stays the user's",
    ("release", "create"): "nothing: releases create tags, which stay the user's",
    ("release", "edit"): "nothing: releases move tags, which stay the user's",
    ("release", "upload"): "nothing: release changes stay the user's",
}
ALL = (
    "the gate's typed tools: pr_read, issue_read, checks, run, runs, release, file, api_get, and the write tools "
    "(pr_write, issue_write, triage, label, workflow_run)"
)


def retired(args: object) -> str:
    """The refusal of a gh call: gh is retired, and what to use instead."""
    words = [a for a in args if isinstance(a, str)][:2] if isinstance(args, list | tuple) else []
    command = tuple(words)
    use = READS.get(command) or WRITES.get(command) or READS.get(command[:1]) or ALL
    shown = f"gh {' '.join(words)}".strip() if all(w.isprintable() and len(w) < 40 for w in words) else "gh"
    return (
        f"gh is retired in git-gate: agents never call gh. Instead of `{shown}`, use {use}. A tool added "
        "after this conversation started is not in its tool list: ask the user to start a new conversation."
    )
