"""`forge assist`: run FORGE as the checker behind a local coding assistant.

    forge assist doctor            what works on this machine, and the fix for what does not
    forge assist init [--project]  write OpenCode configuration, AGENTS.md, a review agent and commands
    forge assist mcp  [--project]  the MCP server OpenCode starts (stdio; not for interactive use)
    forge assist vm   status|connect|disconnect   forge check on macOS through FORGE's Linux VM (Lima)
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from forge.assist import setup
from forge.assist.tools import (
    DEFAULT_ENDPOINT,
    DEFAULT_MODEL,
    INSTRUCTIONS,
    Workspace,
    tools_for,
)


def cmd_mcp(args: argparse.Namespace) -> int:
    from forge.assist.mcp import McpServer

    workspace = Workspace(Path(args.project), forge_root=Path(args.root) if args.root else None,
                          endpoint=args.endpoint, model=args.model)
    server = McpServer("forge", "0.1.0", tools_for(workspace), instructions=INSTRUCTIONS)
    server.serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    written = setup.init_project(project, forge_root=Path(args.root).resolve() if args.root else None,
                                 force=args.force, protect_tests=not args.edit_tests)
    if args.global_config:
        path, wrote = setup.write_global_config(force=args.force)
        print(f"{'wrote' if wrote else 'kept existing'} {path}")
    for relative in written:
        print(f"wrote {project / relative}")
    if not written:
        print("nothing written: every file already exists (use --force to replace them)")
    print(f"next: cd {project} && opencode")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    workspace = Workspace(Path(args.project), forge_root=Path(args.root) if args.root else None,
                          endpoint=args.endpoint, model=args.model)
    lines = workspace.status({}).splitlines()
    if sys.platform == "darwin":
        from forge.assist.vm import status_lines

        lines.extend(status_lines())
    opencode = shutil.which("opencode")
    lines.append(f"opencode: {opencode or 'not installed (brew install opencode)'}")
    global_path = Path.home() / ".config" / "opencode" / "opencode.json"
    lines.append(f"opencode global config: {'present' if global_path.exists() else 'absent (forge assist init --global-config)'}")
    project_file = Path(args.project).resolve() / "opencode.json"
    lines.append(f"project opencode.json: {'present' if project_file.exists() else 'absent (forge assist init)'}")
    print("\n".join(lines))
    ok = "served at" in workspace.model_status() and opencode is not None
    return 0 if ok else 1


def add_parser(sub) -> None:  # noqa: ANN001 - argparse subparsers action
    assist = sub.add_parser("assist", help="FORGE as the checker behind a local coding assistant (OpenCode)")
    actions = assist.add_subparsers(dest="assist_action", required=True)

    def common(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        parser.add_argument("--project", default=".", help="the project folder (default: current folder)")
        parser.add_argument("--root", default=None, help="FORGE root of a running controller, for forge_check")
        parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="loopback model server")
        parser.add_argument("--model", default=DEFAULT_MODEL)
        return parser

    common(actions.add_parser("mcp", help="serve FORGE's checks over MCP on stdio")).set_defaults(handler=cmd_mcp)
    init = common(actions.add_parser("init", help="write OpenCode configuration into a project"))
    init.add_argument("--force", action="store_true", help="replace existing files")
    init.add_argument("--global-config", action="store_true",
                      help="also write ~/.config/opencode/opencode.json (local model, nothing online)")
    init.add_argument("--edit-tests", action="store_true",
                      help="let the agent edit tests/ (for developing a project's own test suite)")
    init.set_defaults(handler=cmd_init)
    common(actions.add_parser("doctor", help="check the model, OpenCode, sandbox and controller")).set_defaults(
        handler=cmd_doctor)
    from forge.assist.vm import add_parser as add_vm

    add_vm(actions)
