"""The local coding assistant bridge: FORGE's checks as MCP tools for OpenCode.

Acceptance: a client can initialize, list and call the tools over stdio; a
model's arguments are validated before any tool runs; a path cannot reach
outside the project or into the hidden evaluation (directly, by symlink, or
by a case change); a tool failure never ends the session; nothing here can
accept tests; the generated OpenCode configuration keeps the model on
loopback, denies edits to the protected evaluation and asks before risky
commands.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from forge.assist import setup
from forge.assist.mcp import (
    MAX_LINE_BYTES,
    McpServer,
    Tool,
    ToolRefused,
    validate_arguments,
)
from forge.assist.tools import Workspace, tools_for


def _server(project: Path, **kwargs) -> McpServer:  # noqa: ANN003
    workspace = Workspace(project, **kwargs)
    return McpServer("forge", "test", tools_for(workspace))


def _call(server: McpServer, name: str, arguments: dict | None = None, request_id: int = 1) -> dict:
    response = server.handle({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                              "params": {"name": name, "arguments": arguments or {}}})
    assert response is not None
    return response


def _text(response: dict) -> str:
    return response["result"]["content"][0]["text"]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "good.py").write_text("def ok():\n    return 1\n")
    (root / "src" / "bad.py").write_text("def broken(:\n    return 1\n")
    (root / "config.json").write_text('{"a": 1,}\n')
    (root / "evaluation").mkdir()
    (root / "evaluation" / "expected.txt").write_text("the answer is 42\n")
    (root / "hidden_tests").mkdir()
    (root / "hidden_tests" / "test_secret.py").write_text("assert answer() == 42\n")
    return root


# ------------------------------------------------------------- protocol


def test_initialize_negotiates_a_known_version_and_offers_only_tools(project: Path) -> None:
    server = _server(project)
    reply = server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                           "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
    assert reply["result"]["protocolVersion"] == "2025-06-18"
    assert set(reply["result"]["capabilities"]) == {"tools"}
    unknown = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"protocolVersion": "1999-01-01"}})
    assert unknown["result"]["protocolVersion"] == "2025-11-25"


def test_notifications_get_no_reply_and_unknown_methods_are_errors(project: Path) -> None:
    server = _server(project)
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})["error"]["code"] == -32601
    assert server.handle([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "2.0", "id": True, "method": "ping"})["error"]["code"] == -32600
    assert _call(server, "no_such_tool")["error"]["code"] == -32602


def test_tools_list_names_the_four_checks_as_read_only(project: Path) -> None:
    tools = _server(project).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert [t["name"] for t in tools] == ["check_file", "scan_secrets", "check", "status"]
    assert all(t["annotations"]["readOnlyHint"] for t in tools)


def test_arguments_are_validated_before_a_tool_runs() -> None:
    ran = []
    schema = {"type": "object", "properties": {"step": {"type": "string", "enum": ["a", "b"]},
                                               "n": {"type": "integer", "minimum": 1, "maximum": 3}},
              "required": ["step"], "additionalProperties": False}
    server = McpServer("t", "0", [Tool("t", "d", schema, lambda a: ran.append(a) or "ok")])
    for bad in ({}, {"step": "c"}, {"step": "a", "extra": 1}, {"step": "a", "n": 9}, {"step": "a", "n": True}, "x"):
        reply = _call(server, "t", bad) if isinstance(bad, dict) else server.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "t", "arguments": bad}})
        assert reply["result"]["isError"] is True, bad
    assert ran == []
    assert validate_arguments(schema, {"step": "a", "n": 2}) == []
    assert _text(_call(server, "t", {"step": "b"})) == "ok"


def test_a_crashing_tool_is_reported_and_the_server_keeps_serving() -> None:
    def explode(arguments: dict) -> str:
        raise RuntimeError("boom with /private/path")

    server = McpServer("t", "0", [Tool("explode", "d", {"type": "object", "properties": {}}, explode)])
    reply = _call(server, "explode")
    assert reply["result"]["isError"] is True
    assert "/private/path" not in _text(reply)  # internal details go to stderr, not to the model
    assert server.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}


def test_stdio_loop_survives_garbage_and_oversized_lines(project: Path) -> None:
    server = _server(project)
    lines = [
        b"not json\n",
        b"\n",
        b"x" * (MAX_LINE_BYTES + 10) + b"\n",
        json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode() + b"\n",
    ]
    out = io.BytesIO()
    server.serve(io.BytesIO(b"".join(lines)), out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r.get("error", {}).get("code") for r in replies[:2]] == [-32700, -32600]
    assert replies[2] == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_the_cli_speaks_mcp_over_stdio_end_to_end(project: Path) -> None:
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "check_file", "arguments": {"paths": ["src/bad.py"]}}},
    ]
    stdin = "".join(json.dumps(m) + "\n" for m in messages)
    done = subprocess.run([sys.executable, "-m", "forge.client_cli", "assist", "mcp", "--project", str(project)],
                          input=stdin.encode(), capture_output=True, timeout=60, check=True)
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2]  # stdout carries protocol messages only
    assert "FAILED" in replies[1]["result"]["content"][0]["text"]


# ---------------------------------------------------------------- paths


@pytest.mark.parametrize("path", [
    "/etc/passwd", "../outside.txt", "src/../../outside.txt", "C:/Windows/win.ini", "",
    "evaluation/expected.txt", "Evaluation/expected.txt", "hidden_tests/test_secret.py", "a\x00b",
])
def test_paths_outside_the_project_or_into_the_evaluation_are_refused(project: Path, path: str) -> None:
    with pytest.raises(ToolRefused):
        Workspace(project).resolve(path)


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_a_symlink_cannot_lead_out_of_the_project_or_into_hidden_files(project: Path, tmp_path: Path) -> None:
    (tmp_path / "outside.txt").write_text("host secret\n")
    (project / "escape.txt").symlink_to(tmp_path / "outside.txt")
    (project / "peek.txt").symlink_to(project / "evaluation" / "expected.txt")
    workspace = Workspace(project)
    for name in ("escape.txt", "peek.txt"):
        with pytest.raises(ToolRefused):
            workspace.resolve(name)
    assert "escape.txt" not in workspace.walk() and "peek.txt" not in workspace.walk()


# ---------------------------------------------------------------- tools


def test_syntax_gate_reports_each_broken_file_with_its_line(project: Path) -> None:
    text = _text(_call(_server(project), "check_file",
                       {"paths": ["src/good.py", "src/bad.py", "config.json", "missing.py", "../x"]}))
    assert text.startswith("syntax gate: 1 of 5 file(s) ok")
    assert "src/good.py: passed" in text
    assert "src/bad.py: FAILED" in text and "src/bad.py:1:" in text
    assert "config.json: FAILED" in text
    assert "missing.py: not found" in text
    assert "../x: refused" in text


def test_secrets_scan_names_the_line_but_never_the_value(project: Path) -> None:
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    (project / "settings.py").write_text(f'GITHUB_TOKEN = "{token}"\n')
    (project / "evaluation" / "leak.py").write_text(f'T = "{token}"\n')
    text = _text(_call(_server(project), "scan_secrets"))
    assert "settings.py:1:" in text
    assert token not in text and token[:12] not in text
    assert "evaluation/" not in text  # hidden files are not scanned, so not mentioned


def test_check_without_a_controller_or_forge_toml_is_refused_with_next_steps(project: Path, tmp_path: Path) -> None:
    no_root = _call(_server(project), "check")
    assert no_root["result"]["isError"] and "forge check is not set up" in _text(no_root)
    no_spec = _call(_server(project, forge_root=tmp_path / "root"), "check", {"step": "tests"})
    assert no_spec["result"]["isError"] and "forge.toml" in _text(no_spec)
    (project / "forge.toml").write_text("")
    no_controller = _call(_server(project, forge_root=tmp_path / "root"), "check")
    assert no_controller["result"]["isError"] and "forge serve" in _text(no_controller)


def test_check_never_sends_accept_tests(project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sent: list[tuple[str, dict]] = []

    class Client:
        def call(self, method: str, params: dict | None = None) -> dict:
            sent.append((method, params or {}))
            if method == "project.open":
                return {"project": {"project_id": "p1"}}
            return {"snapshot_id": "s1", "steps": [{"step": "tests", "result": "not_run",
                                                     "reason": "isolation backend unavailable"}]}

        def mutate(self, method: str, project_id: str, params: dict) -> dict:
            sent.append((method, params))
            return {"result": {"snapshot_id": "s1", "file_count": 3}}

    import forge.client_cli as cli

    monkeypatch.setattr(cli, "_client", lambda root, timeout: Client())
    (project / "forge.toml").write_text("")
    text = _text(_call(_server(project, forge_root=tmp_path), "check"))
    assert text.startswith("forge check all: NOT RUN")  # not_run is never reported as a pass
    run = next(params for method, params in sent if method == "check.run")
    assert run["accept_tests"] is False


def test_status_reports_a_model_that_is_down_and_refuses_remote_endpoints(project: Path) -> None:
    closed = _text(_call(_server(project, endpoint="http://127.0.0.1:9"), "status"))
    assert "model: not reachable" in closed
    remote = _text(_call(_server(project, endpoint="http://203.0.113.5:11434"), "status"))
    assert "refused: model endpoints must be loopback" in remote


def test_status_finds_the_configured_model_on_a_local_server(project: Path) -> None:
    class Models(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"data": [{"id": "forge-coder:latest"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:  # noqa: ANN002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Models)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        assert "forge-coder served" in _text(_call(_server(project, endpoint=endpoint), "status"))
        missing = _text(_call(_server(project, endpoint=endpoint, model="other"), "status"))
        assert "other is not installed" in missing
    finally:
        server.shutdown()


# ---------------------------------------------------------------- setup


def _effect(config: dict, action: str, resource: str) -> str:
    """OpenCode 2.x semantics: the last matching rule wins; `*` crosses `/`; a policy deny is final."""
    from fnmatch import fnmatchcase

    def matches(rule: dict) -> bool:
        pattern = rule["resource"]
        # A shell pattern ending in " *" also matches the bare command ("git status *" matches "git status").
        bare = action == "shell" and pattern.endswith(" *") and resource == pattern[:-2]
        return fnmatchcase(action, rule["action"]) and (bare or fnmatchcase(resource, pattern))

    effect = "allow"  # OpenCode's base rule
    for rule in config["permissions"]:
        if matches(rule):
            effect = rule["effect"]
    for policy in config.get("policies", []):
        if policy["action"] == "tool.use" and fnmatchcase(f"{action}:{resource}", policy["resource"]):
            effect = "deny"
    return effect


def test_global_opencode_config_uses_the_local_model_and_nothing_online() -> None:
    config = setup.global_config()
    ollama = config["providers"]["ollama"]
    assert ollama["settings"]["baseURL"] == "http://127.0.0.1:11434/v1"
    limit = ollama["models"]["forge-coder"]["limit"]
    assert limit["input"] + limit["output"] <= limit["context"] == 65536
    assert config["model"] == "ollama/forge-coder"
    assert (config["share"], config["update"], config["websearch"]) == ("disabled", "disable", False)


PATHS = ("forge.toml", "sub/forge.toml", "tests/test_a.py", "pkg/tests/test_b.py", "conftest.py",
         "evaluation/expected.txt", "hidden_tests/t.py", ".forge-eval/x", "forge/evaluation/harness.py",
         "src/app.py", "README.md", "testsuite.py")


@pytest.mark.parametrize("path", PATHS)
def test_opencode_rules_agree_with_the_visibility_module_path_by_path(project: Path, path: str) -> None:
    from forge.workspace import visibility

    config = setup.project_config(project, forge_root=None)
    for shown in (path, f"{project.as_posix()}/{path}"):  # relative or absolute, the answer is the same
        assert (_effect(config, "edit", shown) == "deny") == visibility.is_protected(path), shown
        assert (_effect(config, "read", shown) == "deny") == visibility.is_hidden(path), shown


def test_project_config_guards_the_evaluation_and_asks_before_risky_commands(project: Path) -> None:
    config = setup.project_config(project, forge_root=None)
    for path in (".env", "a/.env.local"):
        assert _effect(config, "read", path) == "deny", path
    assert _effect(config, "read", ".env.example") == "allow"
    assert _effect(config, "edit", "src/app.py") == "allow"
    assert _effect(config, "edit", "opencode.json") == "ask"
    assert _effect(config, "shell", "make test") == "ask"
    assert _effect(config, "shell", "git status") == "allow"
    for command in ("git push origin main", "rm -rf build", "curl https://x", "git reset --hard HEAD~1", "sudo ls"):
        assert _effect(config, "shell", command) == "deny", command
    for command in ("python -c 'x'", "bash -c 'x'", "sh -c 'x'", "node -e 'x'"):
        assert _effect(config, "shell", command) == "ask", command  # interpreters are never pre-approved
    assert _effect(config, "webfetch", "https://example.com") == "deny"
    assert _effect(config, "forge_check", "*") == "allow"
    server = config["mcp"]["servers"]["forge"]
    assert server["type"] == "local" and server["codemode"] is False
    assert server["command"][1:5] == ["-m", "forge.client_cli", "assist", "mcp"]


def test_developing_a_test_suite_unlocks_tests_but_never_the_hidden_evaluation(project: Path) -> None:
    config = setup.project_config(project, forge_root=None, protect_tests=False)
    assert _effect(config, "edit", "tests/test_a.py") == "allow"
    assert _effect(config, "edit", "evaluation/expected.txt") == "deny"
    assert _effect(config, "read", "hidden_tests/t.py") == "deny"


def test_protected_paths_follow_the_visibility_module(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forge.workspace import visibility

    monkeypatch.setattr(visibility, "HIDDEN_PREFIXES", (*visibility.HIDDEN_PREFIXES, "answers/"))
    monkeypatch.setattr(visibility, "PROTECTED_PREFIXES", (*visibility.PROTECTED_PREFIXES, "answers/"))
    config = setup.project_config(project, forge_root=None)
    assert _effect(config, "read", "answers/key.txt") == "deny"


def test_init_writes_files_once_and_never_overwrites_without_force(project: Path) -> None:
    written = setup.init_project(project, forge_root=None)
    assert "opencode.json" in written and "AGENTS.md" in written
    (project / "AGENTS.md").write_text("my own rules\n")
    again = setup.init_project(project, forge_root=None)
    assert "AGENTS.md" not in again and (project / "AGENTS.md").read_text() == "my own rules\n"
    json.loads((project / "opencode.json").read_text())
    forced = setup.init_project(project, forge_root=None, force=True)
    assert "AGENTS.md" in forced
