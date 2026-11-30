"""OpenCode configuration for FORGE's local coding assistant, generated from code.

The configuration is generated rather than copied so that the rules it
enforces come from the same definitions FORGE uses itself: the protected and
hidden paths are taken from `forge/workspace/visibility.py`, and the model
endpoint and name from `forge/assist/tools.py`.

What the generated configuration encodes, and why (see `reports/Lessons from
major coding harnesses.md` and `research_notes/`):

- The model runs on loopback (Ollama); OpenCode's update checks, session
  sharing and web search are off, so nothing leaves the machine.
- Rules without exceptions are deny rules and policies, not prose: an agent
  cannot edit the accepted tests or `forge.toml`, or read the hidden
  evaluation, and a saved "always allow" cannot override a policy.
- The person is asked before any shell command except a few read-only ones;
  pushes, history rewrites, recursive deletes and network fetches are
  denied (an agent that can fetch can fetch the reference fix).
  Interpreters are never pre-approved.
- FORGE's checks are plain MCP tools (not Code Mode), so a 27B model calls
  them directly; a read-only review subagent and `/check` and `/done`
  commands make "verify before done" the path of least resistance.
- Model limits are stated, so compaction starts before the 64k window fills.

OpenCode 2.x syntax (plural `providers`, `permissions`, `mcp.servers`) was
checked against https://opencode.ai/config.json on 29 November 2026.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from forge.assist.tools import DEFAULT_ENDPOINT, DEFAULT_MODEL
from forge.workspace import visibility

SCHEMA = "https://opencode.ai/config.json"
CONTEXT_TOKENS = 65536  # matches PARAMETER num_ctx in local/ollama/forge-coder.Modelfile
OUTPUT_TOKENS = 16384

# Read-only shell commands that never need a person's approval.
SHELL_ALLOW = ("git status *", "git diff *", "git log *", "git show *", "ls *", "pwd")
# Irreversible, outward-facing, or a way to fetch answers from outside the sandbox.
SHELL_DENY = (
    "git push *", "git reset --hard *", "git clean *", "git checkout -- *", "git filter-branch *",
    "git remote add *", "git fetch *", "git pull *", "rm -rf *", "rm -fr *", "sudo *",
    "curl *", "wget *", "ssh *", "scp *", "nc *",
)


def _patterns(prefix_or_file: str, project: Path | None) -> list[str]:
    """OpenCode globs (`*` crosses `/`; `**` is not special) for one visibility entry.

    visibility.py's prefixes and files are relative to the project root, so are these: `evaluation/`
    hides `evaluation/x` but not `pkg/evaluation/x`. The absolute form is added as well, so the rule
    holds whether OpenCode reports a path relative to the project or in full.
    """
    pattern = f"{prefix_or_file}*" if prefix_or_file.endswith("/") else prefix_or_file
    return [pattern] + ([f"{project.as_posix()}/{pattern}"] if project is not None else [])


def _protected_patterns(protect_tests: bool, project: Path | None) -> list[str]:
    prefixes = visibility.PROTECTED_PREFIXES if protect_tests else visibility.HIDDEN_PREFIXES
    files = visibility.PROTECTED_FILES if protect_tests else ()
    return [p for item in (*prefixes, *files) for p in _patterns(item, project)]


def _hidden_patterns(project: Path | None) -> list[str]:
    return [p for prefix in visibility.HIDDEN_PREFIXES for p in _patterns(prefix, project)]


def global_config(endpoint: str = DEFAULT_ENDPOINT, model: str = DEFAULT_MODEL) -> dict[str, Any]:
    """~/.config/opencode/opencode.json: the local model as the default everywhere, nothing online."""
    return {
        "$schema": SCHEMA,
        "model": f"ollama/{model}",
        "providers": {
            "ollama": {
                "settings": {"baseURL": f"{endpoint}/v1"},
                "models": {model: {"limit": {"context": CONTEXT_TOKENS, "input": CONTEXT_TOKENS - OUTPUT_TOKENS,
                                             "output": OUTPUT_TOKENS}}},
            },
        },
        "share": "disabled",
        "update": "disable",
        "websearch": False,
    }


def project_config(project: Path | None, *, forge_root: Path | None, protect_tests: bool = True,
                   python: str | None = None, endpoint: str = DEFAULT_ENDPOINT,
                   model: str = DEFAULT_MODEL) -> dict[str, Any]:
    """<project>/opencode.json: FORGE's tools, the protected evaluation, and the approval rules.

    `project` is the folder's absolute path, used for the absolute form of each protected path;
    pass None for a configuration committed to a repository that others check out elsewhere.
    """
    command = [python or sys.executable, "-m", "forge.client_cli", "assist", "mcp", "--project", "."]
    if forge_root is not None:
        command += ["--root", str(forge_root)]
    if endpoint != DEFAULT_ENDPOINT or model != DEFAULT_MODEL:
        command += ["--endpoint", endpoint, "--model", model]

    def rule(action: str, resource: str, effect: str) -> dict[str, str]:
        return {"action": action, "resource": resource, "effect": effect}

    permissions = [
        rule("read", "*", "allow"),
        rule("read", "*.env", "deny"), rule("read", "*.env.*", "deny"), rule("read", "*.env.example", "allow"),
        *(rule("read", p, "deny") for p in _hidden_patterns(project)),
        rule("edit", "*", "allow"),
        rule("edit", "*.env", "deny"), rule("edit", "*.env.*", "deny"),
        *(rule("edit", p, "deny") for p in _protected_patterns(protect_tests, project)),
        # The assistant's own rules: a person changes these, not the agent.
        *(rule("edit", p, "ask") for p in ("opencode.json", "opencode.jsonc", ".opencode/*", "AGENTS.md")),
        rule("shell", "*", "ask"),
        *(rule("shell", c, "allow") for c in SHELL_ALLOW),
        *(rule("shell", c, "deny") for c in SHELL_DENY),
        rule("webfetch", "*", "deny"),
        rule("websearch", "*", "deny"),
        rule("external_directory", "*", "ask"),
        rule("forge_*", "*", "allow"),
    ]
    # Policies apply after every permission and saved approval, and only tighten.
    policies = [
        *({"action": "tool.use", "resource": f"edit:{p}", "effect": "deny"} for p in _protected_patterns(protect_tests, project)),
        *({"action": "tool.use", "resource": f"read:{p}", "effect": "deny"} for p in _hidden_patterns(project)),
    ]
    return {
        "$schema": SCHEMA,
        "model": f"ollama/{model}",
        "permissions": permissions,
        "policies": policies,
        "agents": {"build": {"steps": 80}},
        "mcp": {
            "servers": {
                "forge": {
                    "type": "local",
                    "command": command,
                    "cwd": ".",
                    # A tools-only server: skip the discovery probe that waits out the startup timeout.
                    "protocol": "legacy",
                    # Plain tools, not Code Mode: a local model calls them directly.
                    "codemode": False,
                    "timeout": {"startup": 20000, "execution": 3_600_000},
                },
            },
        },
    }


REVIEW_AGENT = """\
---
description: Reviews the current change for bugs it introduced; never edits files
mode: subagent
steps: 30
permissions:
  - action: edit
    resource: "*"
    effect: deny
  - action: shell
    resource: "*"
    effect: ask
  - action: shell
    resource: "git diff *"
    effect: allow
  - action: shell
    resource: "git status *"
    effect: allow
---
Review the change in `git diff` (and `git diff --staged`). Report only problems the change
introduces: wrong behavior, a failure case without a test, a protected file touched, a check
skipped. Skip style. Prefer no findings to weak findings. For each finding give file:line, what
goes wrong, and the input that triggers it. Run the forge_check_file tool on every changed file.
If there is nothing to report, say so in one line.
"""

CHECK_COMMAND = """\
---
description: Syntax-check changed files, run FORGE's protected checks, and fix what fails
agent: build
---
Changed files:

!`git status --porcelain 2>/dev/null | cut -c4- | head -50`

1. Call forge_check_file with every changed file above. Fix any FAILED file first.
2. Call forge_check (step: all). Read each failing case's reason.
3. Fix the code, not the tests. If a test or forge.toml looks wrong, stop and explain why.
4. Repeat until forge_check passes or you have tried three different fixes; then report what you tried.
$ARGUMENTS
"""

DONE_COMMAND = """\
---
description: Prove the task is finished, with evidence, before calling it done
agent: build
---
Before you say this task is done:

1. Call forge_check_file on every file you changed.
2. Call forge_check and quote its first line exactly.
3. Call forge_scan_secrets.
4. Report: what changed (files), the evidence (each tool's result line), and anything that did
   not run or was not checked. "NOT RUN" is not a pass; say so plainly.
If any check failed, the task is not done: say which and stop.
"""

PROJECT_AGENTS = """\
# AGENTS.md

Instructions for the local coding assistant (OpenCode with FORGE). Keep this short; edit it for
your project: add the build and test commands, and anything an agent keeps getting wrong.

## How to work

1. Read the relevant files before editing. Search before assuming a function does not exist.
2. Make the smallest change that does the task. Match the existing style.
3. After editing, call `forge_check_file` on the files you changed.
4. Before saying a task is done, run `/done` (or call `forge_check`) and report its result line.
5. One task per session. Start a new session for unrelated work.

## Rules

- The tests in `forge.toml` and `tests/` were accepted by a person. Never edit, skip or delete a
  test to make it pass, and never special-case test inputs in code. If the task and the tests
  conflict, or the task cannot be done, say so. That is a valid outcome.
- "NOT RUN" or a skipped check is not a pass. Say what did not run.
- Do not push, rewrite history, or delete files you did not create unless asked.
- Never put credentials in code. `forge_scan_secrets` finds them by line.

## Commands

<!-- Fill in: how to build, run one test, run all tests, lint. -->
"""


def init_project(project: Path, *, forge_root: Path | None, force: bool = False,
                 protect_tests: bool = True, python: str | None = None) -> list[str]:
    """Write the assistant's files into a project. Existing files are kept unless `force`."""
    project = Path(project).resolve()
    files = {
        "opencode.json": json.dumps(project_config(project, forge_root=forge_root, protect_tests=protect_tests,
                                                   python=python), indent=2) + "\n",
        "AGENTS.md": PROJECT_AGENTS,
        ".opencode/agents/review.md": REVIEW_AGENT,
        ".opencode/commands/check.md": CHECK_COMMAND,
        ".opencode/commands/done.md": DONE_COMMAND,
    }
    written = []
    for relative, text in files.items():
        target = project / relative
        if target.exists() and not force:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        written.append(relative)
    return written


def write_global_config(home: Path | None = None, *, force: bool = False) -> tuple[Path, bool]:
    """(path, written). An existing global configuration is never replaced without `force`."""
    target = (home or Path.home()) / ".config" / "opencode" / "opencode.json"
    if target.exists() and not force:
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(global_config(), indent=2) + "\n", encoding="utf-8")
    return target, True
