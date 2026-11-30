"""FORGE's Linux sandbox on macOS: the controller runs in a Lima VM, reached over loopback.

Why: `forge check` builds and tests in the Linux namespace backend
(forge/sandbox/linux_ns.py), which needs Linux and root, and whose commands
use the fixed in-sandbox paths /input, /scratch, /case and /output. On a Mac
the controller therefore runs inside a small Linux VM (local/lima/forge.yaml)
and the macOS client reaches it through Lima's port forwarding, on loopback
only. The macOS side does not change: `forge check --root R` and
`forge assist mcp --root R` read R/user/run/api.json as they always do.

How one FORGE root is served (a root holds one project):
- The VM runs one controller per root, as the systemd unit
  forge-controller@<root id>, on a port from PORTS. Lima forwards each to the
  same port on macOS, because the API checks the Host header against its own
  address. The root id is a digest of the macOS root path. The controller's
  record lives on the VM's own disk (/var/lib/forge/roots/<root id>): SQLite's
  write-ahead log works only for processes on one host, and a folder shared
  with macOS is two.
- `connect` (macOS) asks the VM, as root, to start that unit (`guest_up`),
  then makes an authenticated call through the forwarded port, and only then
  writes the controller's URL and token to R/user/run/api.json on macOS (0600).
  The token travels over Lima's SSH channel, never in a URL or a command line.
- R/user/served_by.json records that R is served by the VM, so a refusal names
  `local/lima.sh start --root R` instead of `forge serve`.
- Every controller is started with `--interface-os macos`, and `connect`
  refuses one whose sandbox does not report `virtualization: vm` and
  `interface_os: macos`: platform records must say where the work ran.

A controller's token changes when it restarts; `local/lima.sh start` copies the
new one. A stale file is reported as out of date, never retried with a guess.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from forge.api.launcher import connection_file, served_by_file, write_private
from forge.contracts.errors import ErrorCode, ForgeError

INSTANCE = "forge"
PORTS = range(7457, 7467)  # must match portForwards in local/lima/forge.yaml
REPO = Path(__file__).resolve().parents[2]
LIMA_SCRIPT = REPO / "local" / "lima.sh"
GUEST_STATE = Path("/var/lib/forge")
GUEST_ENV_DIR = Path("/etc/forge/controllers")
GUEST_PYTHON = "/opt/forge/venv/bin/python"
UNIT = "forge-controller@{}.service"
ROOT_ID = re.compile(r"^[0-9a-f]{16}$")
INSTANCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
GUEST_TIMEOUT_SECONDS = 180.0
CONNECT_TIMEOUT_SECONDS = 30.0


def root_id(root: Path) -> str:
    return hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:16]


def start_hint(root: Path, instance: str = INSTANCE) -> str:
    prefix = "" if instance == INSTANCE else f"FORGE_VM={instance} "
    return f"{prefix}{LIMA_SCRIPT} start --root {Path(root).resolve()}"


# ------------------------------------------------------------------ macOS side


@dataclass(frozen=True)
class VmState:
    status: str  # as Lima reports it ("Running", "Stopped", ...), or "absent", "no_lima", "unknown"
    detail: str

    @property
    def running(self) -> bool:
        return self.status == "Running"


def limactl() -> str | None:
    return shutil.which("limactl") or shutil.which("limactl", path="/opt/homebrew/bin:/usr/local/bin")


def vm_state(instance: str = INSTANCE) -> VmState:
    tool = limactl()
    if tool is None:
        return VmState("no_lima", "Lima is not installed (brew install lima)")
    try:
        done = subprocess.run([tool, "list", "--json"], capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return VmState("unknown", f"limactl list failed ({type(error).__name__})")
    for line in done.stdout.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("name") == instance:
            status = str(item.get("status") or "unknown")[:40]
            return VmState(status, f"VM {instance} is {status.lower()}")
    return VmState("absent", f"VM {instance} is not created (create it with: {LIMA_SCRIPT} create)")


def served_instance(root: Path) -> str | None:
    """The Lima instance that serves this root, if served_by.json says one does."""
    try:
        served = json.loads(served_by_file(root).read_text())
    except (OSError, ValueError):
        return None
    instance = served.get("instance") if isinstance(served, dict) else None
    if served.get("kind") == "lima_vm" and isinstance(instance, str) and INSTANCE_NAME.match(instance):
        return instance
    return None


def _guest(instance: str, *args: str, timeout: float = GUEST_TIMEOUT_SECONDS) -> str:
    """Run this module's guest side in the VM as root, from the same checkout (mounted read-only)."""
    tool = limactl()
    if tool is None:
        raise ForgeError(ErrorCode.RESOURCE_UNAVAILABLE, "Lima is not installed (brew install lima)")
    argv = [tool, "shell", "--workdir", "/", instance, "sudo", "env", f"PYTHONPATH={REPO}",
            "PYTHONDONTWRITEBYTECODE=1", GUEST_PYTHON, "-m", "forge.assist.vm", *args]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              check=False)
    except subprocess.TimeoutExpired:
        raise ForgeError(ErrorCode.DEADLINE_EXCEEDED,
                         f"the {instance} VM did not answer within {int(timeout)} s") from None
    if done.returncode == 127:
        raise ForgeError(ErrorCode.RESOURCE_UNAVAILABLE,
                         f"FORGE is not set up in the {instance} VM; run: {LIMA_SCRIPT} setup")
    if done.returncode != 0:
        reason = " | ".join(done.stderr.strip().splitlines()[-3:]) or f"exit status {done.returncode}"
        raise ForgeError(ErrorCode.RESOURCE_UNAVAILABLE, f"the {instance} VM refused: {reason[:800]}")
    return done.stdout


def parse_guest_connection(output: str) -> dict[str, Any]:
    """The controller details the guest printed, validated before anything is written on macOS."""
    lines = [line for line in output.splitlines() if line.strip()]
    try:
        data = json.loads(lines[-1])
    except (IndexError, ValueError):
        raise ForgeError(ErrorCode.INVALID_REQUEST, "the VM did not return controller details") from None
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data.get(k)
                                             for k in ("url", "token", "actor_id")):
        raise ForgeError(ErrorCode.INVALID_REQUEST, "the VM returned incomplete controller details")
    parts = urlsplit(data["url"])
    port = parts.port if parts.hostname == "127.0.0.1" else None
    if (parts.scheme != "http" or port not in PORTS or parts.path not in ("", "/")
            or parts.query or parts.username or parts.password):
        raise ForgeError(ErrorCode.PERMISSION_DENIED,
                         f"the VM's controller address {data['url'][:100]!r} is not loopback on a forwarded port "
                         f"({PORTS.start}-{PORTS.stop - 1}); refusing to use it")
    if len(data["token"]) > 512 or any(c.isspace() for c in data["token"]):
        raise ForgeError(ErrorCode.INVALID_REQUEST, "the VM returned a malformed token")
    return {"url": data["url"], "token": data["token"], "actor_id": data["actor_id"], "port": port}


def _probe(details: dict[str, Any], instance: str, timeout: float) -> dict[str, Any]:
    """An authenticated call through the forwarded port; the VM's sandbox must say where it runs."""
    from forge.api.client import ForgeClient, RpcError

    client = ForgeClient(details["url"], details["token"], timeout=10)
    deadline = time.monotonic() + timeout
    while True:
        try:
            health = client.call("health.get")
            break
        except RpcError as error:
            raise ForgeError(ErrorCode.PERMISSION_DENIED,
                             f"the controller in the {instance} VM refused its own connection details "
                             f"({error.code}: {error.message[:200]})") from None
        except OSError as error:
            # Lima starts forwarding a guest port a moment after the guest opens it.
            if time.monotonic() > deadline:
                raise ForgeError(ErrorCode.RESOURCE_UNAVAILABLE,
                                 f"the controller runs in the {instance} VM, but {details['url']} is not reachable "
                                 f"from macOS ({type(error).__name__}); check portForwards in "
                                 "local/lima/forge.yaml (limactl edit forge)") from None
            time.sleep(0.5)
    sandbox = health.get("check_sandbox") if isinstance(health, dict) else None
    if not isinstance(sandbox, dict):
        raise ForgeError(ErrorCode.MISSING_CAPABILITY,
                         f"the controller in the {instance} VM does not report its sandbox; refusing to use it")
    if sandbox.get("virtualization") != "vm" or sandbox.get("interface_os") != "macos":
        raise ForgeError(ErrorCode.MISSING_CAPABILITY,
                         f"the controller in the {instance} VM reports virtualization "
                         f"{sandbox.get('virtualization')!r} and interface {sandbox.get('interface_os')!r}, "
                         "not 'vm' reached through 'macos'; its platform records would be wrong, so it is not used")
    return health


def connect(root: Path, *, instance: str = INSTANCE, restart: bool = False,
            timeout: float = CONNECT_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Start (or find) the VM's controller for `root` and write the macOS connection file."""
    if not INSTANCE_NAME.match(instance):
        raise ForgeError(ErrorCode.INVALID_REQUEST, f"{instance!r} is not a Lima instance name")
    root = Path(root).resolve()
    state = vm_state(instance)
    if not state.running:
        raise ForgeError(ErrorCode.RESOURCE_UNAVAILABLE, f"{state.detail}; start it with: {start_hint(root, instance)}")
    write_private(served_by_file(root), {"kind": "lima_vm", "instance": instance, "root_id": root_id(root),
                                         "start_script": str(LIMA_SCRIPT)})
    args = ["guest-up", "--root-id", root_id(root), "--host-root", str(root), "--repo", str(REPO)]
    details = parse_guest_connection(_guest(instance, *args, *(["--restart"] if restart else [])))
    connection_file(root).unlink(missing_ok=True)
    health = _probe(details, instance, timeout)
    write_private(connection_file(root), {k: details[k] for k in ("url", "token", "actor_id")})
    return {"url": details["url"], "root_id": root_id(root), "health": health}


def disconnect(root: Path, *, instance: str = INSTANCE, stop: bool = True) -> bool:
    """Remove the macOS connection file; stop the VM's controller for `root` if the VM is up."""
    root = Path(root).resolve()
    connection_file(root).unlink(missing_ok=True)
    if stop and vm_state(instance).running:
        _guest(instance, "guest-down", "--root-id", root_id(root))
        return True
    return False


def status_lines(instance: str = INSTANCE) -> list[str]:
    state = vm_state(instance)
    lines = [f"sandbox VM (Lima): {state.detail}"]
    if state.status == "Stopped":
        lines.append(f"    start it with: {LIMA_SCRIPT} start --root <forge root>")
    return lines


# ------------------------------------------------------------------ guest side


def _check_root_id(value: str) -> str:
    if not ROOT_ID.match(value):
        raise ForgeError(ErrorCode.INVALID_REQUEST, f"{value[:40]!r} is not a root id")
    return value


def _env_quote(value: str) -> str:
    # systemd's environment-file quoting differs from the shell's; refuse what would need it.
    if any(c in value for c in '\n\r\x00"\\$`'):
        raise ForgeError(ErrorCode.INVALID_REQUEST,
                         f"{value[:100]!r}: FORGE roots and checkouts used with the VM may not contain "
                         "quotes, backslashes, $, backticks or line breaks")
    return f'"{value}"'


def _read_env(path: Path) -> dict[str, str]:
    """Read an environment file this module wrote (KEY="value" lines)."""
    values: dict[str, str] = {}
    try:
        text = path.read_text()
    except OSError:
        return values
    for line in text.splitlines():
        key, _, raw = line.partition("=")
        if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
            raw = raw[1:-1]
        values[key.strip()] = raw
    return values


def _free_port(env_dir: Path, mine: Path) -> int:
    used: dict[int, str] = {}
    for path in sorted(env_dir.glob("*.env")):
        if path != mine:
            values = _read_env(path)
            if values.get("FORGE_PORT", "").isdigit():
                used[int(values["FORGE_PORT"])] = values.get("FORGE_HOST_ROOT", path.stem)
    for port in PORTS:
        if port not in used:
            return port
    raise ForgeError(ErrorCode.RESOURCE_UNAVAILABLE,
                     f"all {len(PORTS)} controller ports are taken (roots: {', '.join(sorted(used.values()))}); "
                     f"free one with: {LIMA_SCRIPT} stop --root <one of them>")


def _journal(systemctl: str, unit: str) -> str:
    journalctl = str(Path(systemctl).with_name("journalctl")) if os.sep in systemctl else "journalctl"
    try:
        done = subprocess.run([journalctl, "-u", unit, "-n", "8", "--no-pager", "-o", "cat"],
                              capture_output=True, text=True, timeout=10, check=False)
        return " | ".join(done.stdout.strip().splitlines()[-8:])[-600:]
    except (OSError, subprocess.TimeoutExpired):
        return ""


def guest_up(root_id_value: str, host_root: str, repo: str, *, restart: bool = False,
             env_dir: Path = GUEST_ENV_DIR, state_dir: Path = GUEST_STATE, systemctl: str = "systemctl",
             wait: float = 60.0) -> dict[str, Any]:
    """Inside the VM, as root: start the controller for one root and return its connection details."""
    rid = _check_root_id(root_id_value)
    if not os.path.isabs(host_root) or not os.path.isabs(repo):
        raise ForgeError(ErrorCode.INVALID_REQUEST, "the host root and the repository must be absolute paths")
    if not (Path(repo) / "forge" / "assist" / "vm.py").is_file():
        raise ForgeError(ErrorCode.INVALID_REQUEST,
                         f"{repo} is not a FORGE checkout visible in the VM (is your home folder mounted?)")
    env_dir.mkdir(parents=True, exist_ok=True)
    env_file = env_dir / f"{rid}.env"
    current = _read_env(env_file)
    port = int(current["FORGE_PORT"]) if current.get("FORGE_PORT", "").isdigit() else _free_port(env_dir, env_file)
    if port not in PORTS:
        port = _free_port(env_dir, env_file)
    wanted = {"FORGE_PORT": str(port), "FORGE_REPO": repo, "FORGE_HOST_ROOT": host_root}
    text = "".join(f"{k}={_env_quote(v)}\n" for k, v in wanted.items())
    changed = current != wanted
    if changed:
        partial = env_file.with_suffix(".tmp")
        partial.write_text(text)
        os.replace(partial, env_file)
    unit = UNIT.format(rid)
    connection = state_dir / "roots" / rid / "user" / "run" / "api.json"
    active = subprocess.run([systemctl, "is-active", "--quiet", unit], check=False).returncode == 0
    if active and (restart or changed):
        subprocess.run([systemctl, "stop", unit], capture_output=True, check=False)
        active = False
    if not active:
        connection.unlink(missing_ok=True)  # left behind by a controller that did not stop cleanly
        started = subprocess.run([systemctl, "start", unit], capture_output=True, text=True, check=False)
        if started.returncode != 0:
            raise ForgeError(ErrorCode.RESOURCE_UNAVAILABLE,
                             f"{unit} did not start: {started.stderr.strip()[-300:]} {_journal(systemctl, unit)}")
    deadline = time.monotonic() + wait
    while True:
        try:
            info = json.loads(connection.read_text())
            break
        except (OSError, ValueError):  # not written yet, or being written
            pass
        failed = subprocess.run([systemctl, "is-failed", "--quiet", unit], check=False).returncode == 0
        if failed or time.monotonic() > deadline:
            state = "failed" if failed else f"did not write its connection file within {int(wait)} s"
            raise ForgeError(ErrorCode.RESOURCE_UNAVAILABLE, f"{unit} {state}: {_journal(systemctl, unit)}")
        time.sleep(0.2)
    if info.get("url") != f"http://127.0.0.1:{port}":
        raise ForgeError(ErrorCode.INVALID_REQUEST, f"{unit} listens on {info.get('url')!r}, not port {port}")
    return {"url": info["url"], "token": info["token"], "actor_id": info["actor_id"]}


def guest_down(root_id_value: str, *, env_dir: Path = GUEST_ENV_DIR, systemctl: str = "systemctl") -> None:
    """Inside the VM, as root: stop one root's controller and free its port. Its record stays."""
    rid = _check_root_id(root_id_value)
    subprocess.run([systemctl, "stop", UNIT.format(rid)], check=False)
    (env_dir / f"{rid}.env").unlink(missing_ok=True)


def guest_list(*, env_dir: Path = GUEST_ENV_DIR, systemctl: str = "systemctl") -> list[dict[str, str]]:
    rows = []
    for path in sorted(env_dir.glob("*.env")) if env_dir.is_dir() else []:
        values = _read_env(path)
        unit = UNIT.format(path.stem)
        active = subprocess.run([systemctl, "is-active", "--quiet", unit], check=False).returncode == 0
        rows.append({"root_id": path.stem, "port": values.get("FORGE_PORT", "?"),
                     "host_root": values.get("FORGE_HOST_ROOT", "?"), "state": "running" if active else "stopped"})
    return rows


# ------------------------------------------------------------------ commands


def cmd_vm(args: argparse.Namespace) -> int:
    action = args.vm_action
    if action == "status":
        lines = status_lines(args.instance)
        if vm_state(args.instance).running:
            try:
                rows = json.loads(_guest(args.instance, "guest-list"))
            except (ForgeError, ValueError) as error:
                rows = []
                lines.append(f"    controllers: unknown ({error})")
            for row in rows:
                lines.append(f"    controller {row['state']:<8} 127.0.0.1:{row['port']}  {row['host_root']}")
            if not rows:
                lines.append(f"    no controllers yet; start one with: {LIMA_SCRIPT} start --root <forge root>")
        print("\n".join(lines))
        return 0 if vm_state(args.instance).running else 1
    if action == "connect":
        result = connect(Path(args.root), instance=args.instance, restart=args.restart)
        sandbox = result["health"]["check_sandbox"]
        from forge.platforms import where
        from forge.sandbox.base import BackendCapabilities

        caps = BackendCapabilities.model_validate(sandbox)
        print(f"controller for {Path(args.root).resolve()} at {result['url']} (in VM {args.instance})")
        print(f"sandbox: {caps.backend_id} on {where(caps)}: "
              + ("available" if caps.available else f"unavailable: {caps.unavailable_reason}"))
        print(f"connection file: {connection_file(Path(args.root).resolve())} (0600)")
        return 0
    if action == "disconnect":
        stopped = disconnect(Path(args.root), instance=args.instance, stop=not args.keep_running)
        print(f"removed the connection file{'; stopped the controller in the VM' if stopped else ''}")
        return 0
    # Guest side: run inside the VM as root by `connect`.
    if action == "guest-up":
        print(json.dumps(guest_up(args.root_id, args.host_root, args.repo, restart=args.restart)))
    elif action == "guest-down":
        guest_down(args.root_id)
    elif action == "guest-list":
        print(json.dumps(guest_list()))
    return 0


def add_parser(actions) -> None:  # noqa: ANN001 - argparse subparsers action
    vm = actions.add_parser("vm", help="run forge check on macOS through FORGE's Linux VM (Lima)")
    sub = vm.add_subparsers(dest="vm_action", required=True)

    def instance(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        parser.add_argument("--instance", default=os.environ.get("FORGE_VM", INSTANCE), help="Lima instance name")
        return parser

    instance(sub.add_parser("status", help="the VM and the controllers it runs"))
    up = instance(sub.add_parser("connect", help="start the VM's controller for a root; write its connection file"))
    up.add_argument("--root", required=True, help="the FORGE root on macOS")
    up.add_argument("--restart", action="store_true", help="restart the controller (new token, current code)")
    down = instance(sub.add_parser("disconnect", help="remove a root's connection file and stop its controller"))
    down.add_argument("--root", required=True)
    down.add_argument("--keep-running", action="store_true", help="only remove the connection file")
    guest_up_parser = sub.add_parser("guest-up", help=argparse.SUPPRESS)
    guest_up_parser.add_argument("--root-id", required=True)
    guest_up_parser.add_argument("--host-root", required=True)
    guest_up_parser.add_argument("--repo", required=True)
    guest_up_parser.add_argument("--restart", action="store_true")
    sub.add_parser("guest-down", help=argparse.SUPPRESS).add_argument("--root-id", required=True)
    sub.add_parser("guest-list", help=argparse.SUPPRESS)
    vm.set_defaults(handler=cmd_vm)


def main(argv: list[str] | None = None) -> int:
    """`python -m forge.assist.vm guest-up ...`, as `connect` runs it inside the VM."""
    parser = argparse.ArgumentParser(prog="forge-vm-guest")
    add_parser(parser.add_subparsers(dest="assist_action", required=True))
    args = parser.parse_args(["vm", *(argv if argv is not None else sys.argv[1:])])
    try:
        return args.handler(args)
    except ForgeError as error:
        print(f"error: {error.code.value}: {error.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
