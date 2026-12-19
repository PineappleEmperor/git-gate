import inspect
import json
import re
import subprocess
import sys
import threading
from pathlib import Path

import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from conftest import git, make_bundle
from git_gate import Refused, call
from git_gate.gate import Gate
from git_gate.server import INSTRUCTIONS, Relay, build, merging_here

SRC = Path(__file__).resolve().parents[1] / "src"


TOOLS = {
    "clone", "fetch", "push", "prune", "pr_read", "pr_write", "issue_read", "issue_write", "triage",
    "workflow_run", "label", "checks", "run", "runs", "release", "file", "api_get", "repo_setup", "actions_policy",
}  # fmt: skip
READ_ONLY = {"pr_read", "issue_read", "checks", "run", "runs", "release", "file", "api_get"}


def test_tools_registered(env):
    server = build(env.gate)
    names = {t.name for t in anyio.run(server.list_tools)}
    assert names == TOOLS


def test_instructions_mention_commit_styles():
    assert (
        "- A repository may have a commit style: push, pr_write and any merge tool refuse commits and titles that"
        " break it and say what to fix; reword unpushed commits locally."
    ) in " ".join(INSTRUCTIONS.split())


def test_pr_and_issue_are_not_registered(env):
    names = {t.name for t in anyio.run(build(env.gate).list_tools)}
    assert not names & {"pr", "issue"}
    assert not {"pr", "issue"} & set(call.TOOLS)


def test_read_tools_carry_the_read_only_hint(env):
    """What a client receives: clone and fetch write files and the write tools change GitHub, so only
    the pure reads say readOnlyHint, and the others carry no hint at all."""
    answer = _over_stdio(build(env.gate), {"method": "tools/list", "params": {}})
    tools = {t["name"]: t for t in answer["result"]["tools"]}
    assert set(tools) == TOOLS
    for name, tool in tools.items():
        if name in READ_ONLY:
            assert tool["annotations"] == {"readOnlyHint": True}, name
        else:
            assert "readOnlyHint" not in tool.get("annotations", {}), name


def test_repo_setup_and_actions_policy_alone_ask_for_the_user_on_every_call(env):
    """Claude Code prompts on every call to a tool with this _meta key, in every permission mode."""
    answer = _over_stdio(build(env.gate), {"method": "tools/list", "params": {}})
    metas = {t["name"]: t.get("_meta") for t in answer["result"]["tools"]}
    assert metas.pop("repo_setup") == {"anthropic/requiresUserInteraction": True}
    assert metas.pop("actions_policy") == {"anthropic/requiresUserInteraction": True}
    assert not [name for name, meta in metas.items() if meta and "anthropic/requiresUserInteraction" in meta]


def test_server_tools_equal_call_tools(env):
    """D13: call.TOOLS is the only list of tool names, and the server registers exactly it."""
    registered = [t.name for t in anyio.run(build(env.gate).list_tools)]
    assert len(registered) == len(set(registered))
    assert set(registered) == set(call.TOOLS) == TOOLS


def merging(env):
    """The server as a session that may merge sees it."""
    return build(env.gate, merging=lambda: True)


def test_pr_merge_is_listed_only_where_merging_is_on(env):
    assert set(call.HIDDEN) == {"pr_merge"} and not set(call.HIDDEN) & set(call.TOOLS)
    assert {t.name for t in anyio.run(build(env.gate, merging=lambda: False).list_tools)} == TOOLS
    assert {t.name for t in anyio.run(merging(env).list_tools)} == TOOLS | {"pr_merge"}


def test_pr_merge_prompts_as_any_tool_does(env):
    """No readOnlyHint, and no requiresUserInteraction, which would take "Always allow" away."""
    answer = _over_stdio(merging(env), {"method": "tools/list", "params": {}})
    [tool] = [t for t in answer["result"]["tools"] if t["name"] == "pr_merge"]
    assert "annotations" not in tool and "_meta" not in tool


def test_pr_merge_tells_the_agent_what_it_needs(env):
    [tool] = [t for t in anyio.run(merging(env).list_tools) if t.name == "pr_merge"]
    text = " ".join(tool.description.split())
    for needed in (
        "40 hex digits, 64 in a SHA-256 repository",
        "deploys=true",
        "have another agent review",
        "call again",
        "Dependabot",
    ):
        assert needed in text, needed


def test_pr_merge_reaches_the_gate(env):
    arguments = {"repo": "me/app", "number": 7, "sha": "a" * 40, "title": "feat: x"}
    with pytest.raises(ToolError, match="Merging is the user's in this repo"):
        anyio.run(merging(env).call_tool, "pr_merge", arguments)


def test_instructions_name_actions_policy():
    text = " ".join(INSTRUCTIONS.split())
    assert "an Actions policy alone on an existing repository: actions_policy" in text


def test_the_instructions_are_true_with_and_without_merging():
    text = " ".join(INSTRUCTIONS.split())
    assert "pr_merge" not in text
    assert "the user merges" in text and "unless a tool in your list" in text
    assert "never ask for merging to be switched on" in text


def test_the_tool_appears_when_the_user_switches_merging_on(env, monkeypatch):
    """The predicate `main` uses, from the rules file and the folder the server runs in."""
    monkeypatch.setenv("GIT_GATE_CONFIG_DIR", str(env.cfg))
    monkeypatch.chdir(env.ws)
    rules = env.cfg / "rules.toml"
    rules.write_text(f'[sessions."{env.ws}"]\nrepo = "me/app"\n')
    assert merging_here() is False
    rules.write_text(f'[sessions."{env.ws}"]\nrepo = "me/app"\nmerge = ["me/app"]\n')
    assert merging_here() is True


def test_the_real_server_lists_the_tool_mid_conversation(env):
    """The process a client starts, over its pipes: the user's edit of the rules shows up by itself."""
    rules = env.cfg / "rules.toml"
    rules.write_text(f'[sessions."{env.ws}"]\nrepo = "me/app"\n')
    proc = subprocess.Popen(
        [sys.executable, "-m", "git_gate"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, cwd=env.ws,
        env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin", "HOME": str(env.tmp), "GIT_GATE_CONFIG_DIR": str(env.cfg),
             "GIT_GATE_STATE_DIR": str(env.state)},
    )  # fmt: skip

    def send(method: str, params: dict, id: int | None = None) -> None:
        message = {"jsonrpc": "2.0", "method": method, "params": params} | ({"id": id} if id else {})
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def until(found) -> dict:
        while line := proc.stdout.readline():
            if found(message := json.loads(line)):
                return message
        raise AssertionError("the server stopped")

    def names(id: int) -> set[str]:
        send("tools/list", {}, id)
        return {t["name"] for t in until(lambda m: m.get("id") == id)["result"]["tools"]}

    killer = threading.Timer(30, proc.kill)  # readline has no timeout of its own
    killer.start()
    try:
        info = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}
        send("initialize", info, 1)
        assert until(lambda m: m.get("id") == 1)["result"]["capabilities"]["tools"]["listChanged"] is True
        send("notifications/initialized", {})
        assert names(2) == TOOLS
        rules.write_text(f'[sessions."{env.ws}"]\nrepo = "me/app"\nmerge = ["me/app"]\n')
        until(lambda m: m.get("method") == "notifications/tools/list_changed")
        assert names(3) == TOOLS | {"pr_merge"}
        (env.cfg / "disabled").touch()
        until(lambda m: m.get("method") == "notifications/tools/list_changed")
        assert names(4) == TOOLS
    finally:
        killer.cancel()
        proc.kill()
        proc.communicate()


@pytest.mark.parametrize("server", [lambda env: build(env.gate), merging])
def test_tool_parameters_match_the_gate_methods(env, server):
    """A tool schema that drifts from its Gate method would fail only at call time, in the child."""
    for tool in anyio.run(server(env).list_tools):
        params = list(inspect.signature(getattr(Gate, tool.name)).parameters.values())[3:]  # self, rules, token
        schema = tool.input_schema
        assert set(schema["properties"]) == {p.name for p in params}, tool.name
        assert set(schema.get("required", [])) == {p.name for p in params if p.default is p.empty}, tool.name


def test_every_tool_has_a_docstring(env):
    for tool in anyio.run(merging(env).list_tools):
        assert len(tool.description or "") > 40, tool.name


def test_dispatch_is_the_only_path():
    """The `getattr(gate, tool)` lookup exists once in src/, in Gate.dispatch."""
    text = "\n".join(p.read_text() for p in SRC.rglob("*.py"))
    assert len(re.findall(r"getattr\(\w+, tool\)", text)) == 1
    assert not re.findall(r"\bgate\.call\(", text)


def test_dispatch_keeps_gate_call_refusals(env):
    with pytest.raises(Refused, match="no tool 'rm'"):
        env.gate.dispatch("rm", {})
    with pytest.raises(Refused, match="no tool"):
        env.gate.dispatch("_load", {})
    with pytest.raises(Refused, match="unexpected keyword"):
        env.gate.dispatch("prune", {"repo": "me/app", "branch": "x", "force": True})
    with pytest.raises(Refused, match="JSON object"):
        env.gate.dispatch("prune", ["me/app"])
    assert "reset --hard" in env.gate.dispatch("clone", {"repo": "me/app", "path": str(env.ws / "c")})


def test_instructions_carry_the_agent_steps():
    for needed in (
        "git bundle create <dir>/.tmp/<name>.bundle <branch> --not --remotes=origin",
        "git fetch --prune <bundle> '+refs/heads/*:refs/remotes/origin/*'",
        "git for-each-ref --format='%(objectname)' refs/remotes/origin",
        "bundle and body files must be *.bundle / *.md|*.txt with no dot directory below <dir> except .tmp",
        ".claude/worktrees/<name>/",
        "gitgatepush <id>",
        "the user merges",
        "never use SSH",
        "the user grants with gitgaterules",
    ):
        assert needed in INSTRUCTIONS, needed


def test_tool_docs_carry_the_exact_commands(env):
    docs = {t.name: " ".join(t.description.split()) for t in anyio.run(build(env.gate).list_tools)}
    assert "git bundle create <dir>/.tmp/<name>.bundle <branch> --not --remotes=origin" in docs["push"]
    assert "gitgatepush <id>" in docs["push"]
    assert "git fetch --prune <bundle> '+refs/heads/*:refs/remotes/origin/*'" in docs["fetch"]
    assert "git for-each-ref --format='%(objectname)' refs/remotes/origin" in docs["fetch"]
    assert "git -C <path> reset --hard" in docs["clone"]
    for name in ("pr_write", "issue_write"):
        assert "*.md" in docs[name] and "no dot directory below <dir> except .tmp" in docs[name]


def test_each_half_names_the_other(env):
    docs = {t.name: " ".join(t.description.split()) for t in anyio.run(build(env.gate).list_tools)}
    for read, write in (("pr_read", "pr_write"), ("issue_read", "issue_write")):
        assert write in docs[read] and read in docs[write]
        assert "body_file" not in docs[read]
    assert "pr_read and issue_read" in INSTRUCTIONS and "pr_write, issue_write" in INSTRUCTIONS


def test_typed_tool_call_reaches_the_gate(env):
    server = build(env.gate)
    with pytest.raises(ToolError, match="allowlist"):
        anyio.run(server.call_tool, "triage", {"repo": "nobody/x", "number": 1, "add_labels": ["bug"]})
    with pytest.raises(ToolError, match="allowlist"):
        anyio.run(server.call_tool, "workflow_run", {"repo": "nobody/x", "action": "rerun", "run_id": 1})


def test_build_refuses_gate_and_relay_together(env, tmp_path):
    with pytest.raises(ValueError, match="not both"):
        build(env.gate, Relay(tmp_path))


def test_unexpected_exception_becomes_a_utf8_safe_tool_error(env, monkeypatch):
    """No exception text reaches the transport raw: surrogates crash its JSON encoder."""

    def boom(self, rules, token, repo, branch):
        raise RuntimeError(f"bad \udcff name and {token}")

    monkeypatch.setattr(Gate, "prune", boom)
    with pytest.raises(ToolError) as e:
        anyio.run(build(env.gate).call_tool, "prune", {"repo": "me/app", "branch": "x"})
    text = str(e.value)
    text.encode("utf-8")
    assert "RuntimeError" in text and "bad ? name" in text
    assert "TESTTOKEN" not in text and "[token]" in text


def test_unexpected_relay_exception_is_utf8_safe(tmp_path):
    def broken(tool, kwargs):
        raise ValueError("embedded \udcff null")

    with pytest.raises(ToolError) as e:
        anyio.run(build(relay=broken).call_tool, "prune", {"repo": "me/app", "branch": "x"})
    str(e.value).encode("utf-8")
    assert "ValueError" in str(e.value)


def test_call_with_bad_arity_exits_without_serving():
    for argv in (["call"], ["call", "fetch", "extra"]):
        proc = subprocess.run(
            [sys.executable, "-m", "git_gate", *argv],
            input="",
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"},
            timeout=5,
        )
        assert proc.returncode == 2, argv
        assert "usage" in proc.stderr.lower() and "call <tool>" in proc.stderr
        assert proc.stdout == ""


def test_stdio_round_trip_writes_json(env):
    """One tools/call through the real stdio loop with in-memory streams."""
    answer = _over_stdio(
        build(env.gate),
        {"method": "tools/call", "params": {"name": "prune", "arguments": {"repo": "nobody/x", "branch": "b"}}},
    )
    assert answer["result"]["isError"] is True
    assert "allowlist" in answer["result"]["content"][0]["text"]


def _over_stdio(server, request: dict) -> dict:
    """Initialize, send `request` as id 2 through the real stdio loop, and return the JSON answer."""
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, **request},
    ]
    answered = anyio.Event()
    written: list[str] = []

    class Feed:
        """stdin: the requests, then silence until the answer is out (EOF would stop the server first)."""

        def __init__(self):
            self.lines = [json.dumps(r) + "\n" for r in requests]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.lines:
                return self.lines.pop(0)
            await answered.wait()
            raise StopAsyncIteration

    class Sink:
        async def write(self, text):
            written.append(text)
            if json.loads(text).get("id") == 2:
                answered.set()

        async def flush(self):
            pass

    async def serve():
        from mcp.server.stdio import stdio_server

        with anyio.fail_after(10):
            async with stdio_server(stdin=Feed(), stdout=Sink()) as (read, write):
                low = server._lowlevel_server
                await low.run(read, write, low.create_initialization_options())

    anyio.run(serve)
    replies = [json.loads(line) for line in written]
    return next(r for r in replies if r.get("id") == 2)


def test_refusal_becomes_tool_error(env):
    server = build(env.gate)
    with pytest.raises(ToolError, match="allowlist"):
        anyio.run(server.call_tool, "fetch", {"repo": "nobody/x", "bundle": str(env.ws / "f.bundle")})


def test_success_returns_text(env):
    server = build(env.gate)
    result = anyio.run(server.call_tool, "clone", {"repo": "me/app", "path": str(env.ws / "c")})
    assert "reset --hard" in str(result)


def test_non_utf8_names_reach_the_agent_as_valid_json(env, checkout):
    """A refusal naming a non-UTF-8 file must serialise; a lone surrogate would kill the stdio server."""
    git("switch", "-q", "-c", "raw", cwd=checkout)
    blob = git("hash-object", "-w", "--stdin", cwd=checkout, input="x\n")
    git("update-index", "--add", "--cacheinfo", f"100644,{blob},.githooks/\udcff", cwd=checkout)
    git("commit", "-q", "-m", "raw", cwd=checkout)
    bundle = make_bundle(checkout, env.ws / "raw.bundle", "raw")
    server = build(env.gate)
    with pytest.raises(ToolError) as e:
        anyio.run(server.call_tool, "push", {"repo": "me/app", "branch": "raw", "bundle": str(bundle)})
    # What MCPServer._handle_call_tool sends back for a ToolError:
    reply = CallToolResult(content=[TextContent(type="text", text=str(e.value))], is_error=True)
    wire = reply.model_dump_json()
    assert "gitgatepush" in wire and ".githooks/?" in wire


def test_non_utf8_success_text_is_valid_json(env):
    result = env.gate.call("fetch", lambda rules, token, **kw: "made \udcff here", repo="me/app")
    assert result == "made ? here"
    TextContent(type="text", text=result).model_dump_json()
