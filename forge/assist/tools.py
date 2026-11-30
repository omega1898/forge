"""The checks FORGE offers a coding assistant, as MCP tools bound to one project folder.

Each tool is something the model can call but cannot influence: a syntax
gate, a secrets scan, the project's protected `forge check`, and a status
report that says plainly what works on this machine. The same visibility
rules that guard FORGE's own loop apply here (`forge/workspace/visibility.py`):
hidden evaluation files are never read, listed or scanned, and nothing here
can accept tests, approve a proposal or change a file. Those stay with a
person.

Paths are untrusted. A path must be relative, stay inside the project after
symlinks are resolved, and not be hidden; anything else is refused with the
reason.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from forge.assist.mcp import Tool, ToolRefused
from forge.workspace import visibility

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_SCAN_FILES = 5000
MAX_SCAN_TOTAL = 200 * 1024 * 1024
SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__", ".forge", "forge-data",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build", ".opencode",
})
CHECK_STEPS = ("all", "tests", "coverage", "analyze", "sanitize")
DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
DEFAULT_MODEL = "forge-coder"

INSTRUCTIONS = (
    "FORGE checks your work; it never edits files. Call forge_check_file on every file you changed "
    "before running anything. Call forge_check before you say a task is done; report its result "
    "line as it is. Run forge_scan_secrets before a commit. A refusal explains why; do not try to "
    "get around it. If the task and the tests conflict, say so instead of changing the tests."
)


class Workspace:
    def __init__(self, project: Path, *, forge_root: Path | None = None, endpoint: str = DEFAULT_ENDPOINT,
                 model: str = DEFAULT_MODEL) -> None:
        self.project = Path(project).resolve()
        if not self.project.is_dir():
            raise ToolRefused(f"project folder does not exist: {project}")
        self.forge_root = Path(forge_root).resolve() if forge_root else None
        self.endpoint, self.model = endpoint, model

    # ------------------------------------------------------------- paths

    def resolve(self, raw: str) -> tuple[str, Path]:
        """(project-relative posix path, real host path), or ToolRefused with the reason."""
        if not raw or "\x00" in raw or len(raw) > 1024:
            raise ToolRefused("path must be a non-empty relative path")
        text = raw.replace("\\", "/")
        text = text.removeprefix("./")
        pure = PurePosixPath(text)
        if pure.is_absolute() or (len(text) > 1 and text[1] == ":"):
            raise ToolRefused(f"{raw}: give a path relative to the project folder")
        if ".." in pure.parts:
            raise ToolRefused(f"{raw}: paths may not leave the project folder")
        relative = pure.as_posix()
        if visibility.is_hidden(relative):
            raise ToolRefused(f"{relative}: {visibility.HIDDEN_NOTICE}")
        real = (self.project / relative).resolve()
        if real != self.project and self.project not in real.parents:
            raise ToolRefused(f"{relative}: resolves outside the project folder")
        inner = real.relative_to(self.project).as_posix()
        if visibility.is_hidden(inner):
            raise ToolRefused(f"{relative}: {visibility.HIDDEN_NOTICE}")
        return relative, real

    def walk(self) -> dict[str, bytes]:
        """Readable, non-hidden files under the project, bounded in count and size."""
        files: dict[str, bytes] = {}
        total = 0
        for folder, dirs, names in os.walk(self.project, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for name in sorted(names):
                path = Path(folder) / name
                relative = path.relative_to(self.project).as_posix()
                if path.is_symlink() or visibility.is_hidden(relative):
                    continue
                try:
                    size = path.stat().st_size
                    if size > MAX_FILE_BYTES:
                        continue
                    if len(files) >= MAX_SCAN_FILES or total + size > MAX_SCAN_TOTAL:
                        return files
                    files[relative] = path.read_bytes()
                    total += size
                except OSError:
                    continue
        return files

    # ------------------------------------------------------------- tools

    def check_files(self, arguments: dict[str, Any]) -> str:
        from forge.formats.checks import check
        from forge.formats.registry import detect
        from forge.formats.text import EncodingRefused, NotText, decode

        lines, failed = [], 0
        for raw in arguments["paths"]:
            try:
                relative, real = self.resolve(raw)
            except ToolRefused as refusal:
                lines.append(f"{raw}: refused: {refusal}")
                failed += 1
                continue
            if not real.is_file():
                lines.append(f"{relative}: not found")
                failed += 1
                continue
            if real.stat().st_size > MAX_FILE_BYTES:
                lines.append(f"{relative}: not checked: larger than {MAX_FILE_BYTES // (1024 * 1024)} MiB")
                continue
            data = real.read_bytes()
            fmt = detect(relative, data[:4096])
            try:
                result = check(fmt, decode(data, fmt), relative)
            except (NotText, EncodingRefused) as reason:
                lines.append(f"{relative}: not checked ({fmt.title}): {reason}")
                continue
            if result.status == "passed":
                warnings = [p.render(relative) for p in result.problems]
                lines.append(f"{relative}: passed ({fmt.title})" + "".join(f"\n    {w}" for w in warnings))
            elif result.status == "not_checked":
                lines.append(f"{relative}: not checked ({fmt.title}): {result.reason}")
            else:
                failed += 1
                lines.append(f"{relative}: FAILED ({fmt.title})")
                lines.extend(f"    {p.render(relative)}" for p in result.problems)
        head = f"syntax gate: {len(arguments['paths']) - failed} of {len(arguments['paths'])} file(s) ok"
        return "\n".join([head, *lines])

    def scan_secrets(self, arguments: dict[str, Any]) -> str:
        from forge.compliance.producers import scan_secrets

        if arguments.get("paths"):
            files = {}
            for raw in arguments["paths"]:
                relative, real = self.resolve(raw)
                if real.is_file() and real.stat().st_size <= MAX_FILE_BYTES:
                    files[relative] = real.read_bytes()
        else:
            files = self.walk()
        findings, scanned = scan_secrets(files)
        if not findings:
            return f"secrets scan: no likely credentials in {scanned} text file(s)"
        lines = [f"secrets scan: {len(findings)} likely credential(s) in {scanned} text file(s); values are not shown"]
        lines.extend(f"    {f['path']}:{f['line']}: {', '.join(f['kinds'])}" for f in findings[:200])
        lines.append("move each value to the environment or a secrets store; do not commit it")
        return "\n".join(lines)

    def run_check(self, arguments: dict[str, Any]) -> str:
        from forge.client_cli import (
            CHECK_TIMEOUT_SECONDS,
            _check_line,
            _client,
            _project_id,
        )

        step = arguments.get("step", "all")
        if self.forge_root is None:
            raise ToolRefused("forge check is not set up for this project: start the assistant with "
                              "`forge assist mcp --root <forge root>` after a person runs `forge serve` and "
                              "`forge check init` (see `forge assist doctor`)")
        if not (self.project / visibility.PROJECT_FILE).is_file():
            raise ToolRefused(f"there is no {visibility.PROJECT_FILE} in the project, so there are no accepted "
                              "tests to run; a person creates one with `forge check init`")
        try:
            client = _client(self.forge_root, timeout=CHECK_TIMEOUT_SECONDS)
            project_id = _project_id(client)
            captured = client.mutate("workspace.capture", project_id, {"source_root": "main"})
            snapshot_id = captured["result"]["snapshot_id"]
            # accept_tests is a person's decision and is never sent from here.
            data = client.call("check.run", {"step": step, "snapshot_id": snapshot_id, "accept_tests": False})
        except OSError as error:
            raise ToolRefused(f"the FORGE controller is not reachable ({type(error).__name__}); "
                              f"a person starts it with: forge serve --root {self.forge_root}") from None
        lines = [f"snapshot {data['snapshot_id']}"]
        for item in data["steps"]:
            lines.extend(_check_line(item))
        results = [item.get("result") for item in data["steps"]]
        if any(r in ("fail", "error") for r in results):
            verdict = "FAILED"
        elif any(r in ("not_run", "inconclusive") for r in results):
            verdict = "NOT RUN (some checks could not execute here; this is not a pass)"
        else:
            verdict = "passed"
        return "\n".join([f"forge check {step}: {verdict}", *lines])

    def status(self, arguments: dict[str, Any]) -> str:
        from forge.sandbox.linux_ns import LinuxNamespaceBackend

        lines = [f"project: {self.project}"]
        has_spec = (self.project / visibility.PROJECT_FILE).is_file()
        lines.append(f"forge.toml: {'present' if has_spec else 'absent (forge_check has no accepted tests to run)'}")
        lines.append("model: " + self.model_status())
        caps = LinuxNamespaceBackend().capabilities()
        lines.append("sandbox: " + ("available (" + caps.backend_id + ")" if caps.available
                                    else f"unavailable: {caps.unavailable_reason} (forge_check reports not_run)"))
        if self.forge_root is None:
            lines.append("controller: not configured (no --root given)")
        else:
            from forge.api.launcher import connection_file

            running = connection_file(self.forge_root).exists()
            lines.append(f"controller: {'connection file present' if running else 'not running'} for {self.forge_root}")
        lines.append("always available: check_file, scan_secrets")
        return "\n".join(lines)

    def model_status(self) -> str:
        parts = urlsplit(self.endpoint)
        if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1") or parts.port is None:
            return f"endpoint {self.endpoint} refused: model endpoints must be loopback http with an explicit port"
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=3)
        try:
            connection.request("GET", "/v1/models")
            response = connection.getresponse()
            body = response.read(256 * 1024)
        except OSError as error:
            return f"not reachable at {self.endpoint} ({type(error).__name__}); start it with: brew services start ollama"
        finally:
            connection.close()
        try:
            served = [m["id"] for m in json.loads(body)["data"]]
        except (ValueError, KeyError, TypeError):
            return f"{self.endpoint} answered, but not with a model list"
        wanted = {self.model, f"{self.model}:latest"}
        if wanted & set(served):
            return f"{self.model} served at {self.endpoint}"
        return f"{self.model} is not installed at {self.endpoint}; run local/setup.sh"


def tools_for(workspace: Workspace) -> list[Tool]:
    """The tools, named without a prefix: clients add the server's ("forge_check" in OpenCode)."""
    paths = {"type": "array", "minItems": 1, "maxItems": 50, "items": {"type": "string", "maxLength": 1024}}
    return [
        Tool("check_file",
             "Syntax-check files you edited (Python, JSON, YAML, TOML, XML, INI, CSV, Makefile, Dockerfile, "
             "COBOL, Fortran and more) without running them. Returns each file's line and parser message.",
             {"type": "object", "properties": {"paths": {**paths, "description": "project-relative paths"}},
              "required": ["paths"], "additionalProperties": False},
             workspace.check_files),
        Tool("scan_secrets",
             "Find likely credentials (tokens, keys, passwords in config) by file and line, without showing "
             "the values. Scans the whole project when no paths are given.",
             {"type": "object", "properties": {"paths": {**paths, "description": "optional project-relative paths"}},
              "additionalProperties": False},
             workspace.scan_secrets),
        Tool("check",
             "Build and test the project in FORGE's sandbox against the tests a person accepted in forge.toml, "
             "then report coverage and coding-standard findings. You cannot see the expected results. "
             "Call it before saying a task is done.",
             {"type": "object", "properties": {"step": {"type": "string", "enum": list(CHECK_STEPS),
                                                        "description": "which check to run (default all)"}},
              "additionalProperties": False},
             workspace.run_check),
        Tool("status",
             "What FORGE can check on this machine right now: model, sandbox, controller and forge.toml.",
             {"type": "object", "properties": {}, "additionalProperties": False},
             workspace.status),
    ]
