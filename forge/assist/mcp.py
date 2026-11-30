"""A minimal Model Context Protocol server over stdio, standard library only.

Why not the official SDK: FORGE keeps its dependencies to pydantic and
cryptography, and the part of MCP needed here is small. A client sends
newline-delimited JSON-RPC 2.0 messages on stdin; this server answers
`initialize`, `ping`, `tools/list` and `tools/call` on stdout and nothing
else. Nothing but protocol messages is ever written to stdout; diagnostics go
to stderr.

Arguments are untrusted (they come from a model). Every call is checked
against the tool's declared input schema before the tool runs: required
fields, types, enums, string and array length limits, and no undeclared
fields. A refusal comes back as a tool result with `isError: true`, so the
model reads the reason and can correct itself; protocol mistakes (unknown
method, unknown tool, malformed JSON) are JSON-RPC errors.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, Any

from forge.contracts.errors import ForgeError

# Newest first. A client asking for one of these gets it; any other request gets the newest.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE_BYTES = 1024 * 1024
MAX_RESULT_CHARS = 60_000

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602


class ToolRefused(Exception):
    """A tool declined the call; the message is shown to the model as the result."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    run: Callable[[dict[str, Any]], str]
    read_only: bool = True

    def listing(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {"readOnlyHint": self.read_only, "openWorldHint": False},
        }


def validate_arguments(schema: dict[str, Any], arguments: Any) -> list[str]:  # noqa: ANN401
    """Problems with `arguments` against a flat object schema; empty when they fit."""
    if not isinstance(arguments, dict):
        return ["arguments must be an object"]
    properties: dict[str, Any] = schema.get("properties", {})
    problems = [f"missing required argument {name!r}" for name in schema.get("required", []) if name not in arguments]
    for name, value in arguments.items():
        rule = properties.get(name)
        if rule is None:
            problems.append(f"unknown argument {name!r}")
            continue
        problems.extend(_check_value(name, rule, value))
    return problems


def _check_value(name: str, rule: dict[str, Any], value: Any) -> list[str]:  # noqa: ANN401
    kind = rule.get("type")
    if kind == "string":
        if not isinstance(value, str):
            return [f"{name} must be a string"]
        if len(value) > rule.get("maxLength", 4096):
            return [f"{name} is longer than {rule.get('maxLength', 4096)} characters"]
        if "enum" in rule and value not in rule["enum"]:
            return [f"{name} must be one of: {', '.join(rule['enum'])}"]
        return []
    if kind == "boolean":
        return [] if isinstance(value, bool) else [f"{name} must be true or false"]
    if kind == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            return [f"{name} must be an integer"]
        low, high = rule.get("minimum"), rule.get("maximum")
        if (low is not None and value < low) or (high is not None and value > high):
            return [f"{name} must be between {low} and {high}"]
        return []
    if kind == "array":
        if not isinstance(value, list):
            return [f"{name} must be a list"]
        if len(value) < rule.get("minItems", 0) or len(value) > rule.get("maxItems", 100):
            return [f"{name} must have between {rule.get('minItems', 0)} and {rule.get('maxItems', 100)} items"]
        problems: list[str] = []
        for index, item in enumerate(value):
            problems.extend(_check_value(f"{name}[{index}]", rule.get("items", {}), item))
        return problems
    return [f"{name} has an unsupported schema type"]


class McpServer:
    def __init__(self, name: str, version: str, tools: list[Tool], *, instructions: str | None = None) -> None:
        self.name, self.version, self.instructions = name, version, instructions
        self.tools = {tool.name: tool for tool in tools}

    # ----------------------------------------------------------- dispatch

    def handle(self, message: Any) -> dict[str, Any] | None:  # noqa: ANN401
        """One decoded message in, the response out (None for notifications)."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            # Batches were removed from MCP in 2025-06-18; anything else is not a request either.
            return _error(message.get("id") if isinstance(message, dict) else None, INVALID_REQUEST,
                          "expected one JSON-RPC 2.0 request object")
        if "id" not in message:
            return None  # a notification (initialized, cancelled, ...): nothing to answer
        request_id, method = message["id"], message["method"]
        if not isinstance(request_id, (str, int)) or isinstance(request_id, bool):
            return _error(None, INVALID_REQUEST, "request id must be a string or an integer")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return _error(request_id, INVALID_PARAMS, "params must be an object")
        if method == "initialize":
            return _result(request_id, self._initialize(params))
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            return _result(request_id, {"tools": [tool.listing() for tool in self.tools.values()]})
        if method == "tools/call":
            return self._call(request_id, params)
        return _error(request_id, METHOD_NOT_FOUND, f"method not supported: {method[:80]}")

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        result: dict[str, Any] = {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.name, "version": self.version},
        }
        if self.instructions:
            result["instructions"] = self.instructions
        return result

    def _call(self, request_id: str | int, params: dict[str, Any]) -> dict[str, Any]:
        tool = self.tools.get(params.get("name"))  # type: ignore[arg-type]
        if tool is None:
            return _error(request_id, INVALID_PARAMS, f"unknown tool: {str(params.get('name'))[:80]}")
        arguments = params.get("arguments") or {}
        problems = validate_arguments(tool.input_schema, arguments)
        if problems:
            return _result(request_id, _text("refused: " + "; ".join(problems), error=True))
        try:
            text = tool.run(arguments)
        except (ToolRefused, ForgeError) as refusal:
            return _result(request_id, _text(f"refused: {refusal}", error=True))
        except Exception as failure:  # noqa: BLE001 - a tool bug must not kill the server or the session
            print(f"forge mcp: {tool.name} failed: {type(failure).__name__}: {failure}", file=sys.stderr)
            return _result(request_id, _text(f"{tool.name} failed inside FORGE ({type(failure).__name__}); "
                                             "this is not a problem with your change", error=True))
        return _result(request_id, _text(text))

    # -------------------------------------------------------------- stdio

    def serve(self, stdin: IO[bytes], stdout: IO[bytes]) -> None:
        """Read requests until end of input. Each response is one line."""
        while True:
            line = stdin.readline(MAX_LINE_BYTES + 1)
            if not line:
                return
            if len(line) > MAX_LINE_BYTES and not line.endswith(b"\n"):
                while (rest := stdin.readline(MAX_LINE_BYTES)) and not rest.endswith(b"\n"):
                    pass  # discard the remainder of the oversized line
                self._write(stdout, _error(None, INVALID_REQUEST, "message exceeds the 1 MiB limit"))
                continue
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._write(stdout, _error(None, PARSE_ERROR, "message is not valid JSON"))
                continue
            response = self.handle(message)
            if response is not None:
                self._write(stdout, response)

    @staticmethod
    def _write(stdout: IO[bytes], response: dict[str, Any]) -> None:
        stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        stdout.flush()


def _result(request_id: str | int, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:  # noqa: ANN401
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _text(text: str, *, error: bool = False) -> dict[str, Any]:
    if len(text) > MAX_RESULT_CHARS:
        text = text[: MAX_RESULT_CHARS - 40] + "\n[output cut at the size limit]"
    return {"content": [{"type": "text", "text": text}], "isError": error}
