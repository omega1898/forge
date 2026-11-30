"""forge check on macOS through FORGE's Linux VM (forge/assist/vm.py, local/lima/).

Acceptance: a check that cannot reach its controller is refused with the
command that starts it (the VM's, for a root the VM serves), never reported
as anything else; a connection file other users can read, or one whose token
is stale, is refused with the reason; `connect` writes the macOS connection
file (0600) only after an authenticated call through a forwarded loopback
port reaches a controller whose sandbox says it runs in a VM reached through
macOS; inside the VM each root gets its own controller and port, and bad ids,
paths, a full port range and a controller that fails to start are refused.

The VM itself is not needed here: `limactl` and `systemctl` are small fakes,
and the controllers are real ones on loopback. local/lima.sh test runs the
suite inside the VM, where the sandboxed tests run too.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path

import pytest

from forge.api.client import ForgeClient
from forge.api.launcher import (
    connection_file,
    launch,
    served_by_file,
    start_command,
    write_private,
)
from forge.assist import vm
from forge.assist.mcp import McpServer
from forge.assist.tools import Workspace, tools_for
from forge.contracts.errors import ErrorCode, ForgeError
from forge.sandbox import linux_ns
from forge.sandbox.linux_ns import LinuxNamespaceBackend

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the Lima VM bridge is for macOS (and Linux) clients")

REPO = Path(__file__).resolve().parents[1]
CLOSED_PORT = 9  # discard: nothing listens on loopback


def _check(project: Path, root: Path, arguments: dict | None = None, tool: str = "check") -> tuple[bool, str]:
    server = McpServer("forge", "test", tools_for(Workspace(project, forge_root=root)))
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": tool, "arguments": arguments or {}}})
    return bool(reply["result"].get("isError")), reply["result"]["content"][0]["text"]


class FakeLima:
    """A `limactl` that reports a chosen VM status and prints a chosen guest answer."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dir = tmp_path / "fake-lima"
        self.dir.mkdir()
        self.log = self.dir / "calls.jsonl"
        self.script = self.dir / "limactl"
        self.script.write_text(f"""#!{sys.executable}
import json, os, sys
here = {str(self.dir)!r}
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1] == "list":
    status = open(os.path.join(here, "status")).read().strip()
    if status:
        print(json.dumps({{"name": "forge", "status": status}}))
elif sys.argv[1] == "shell" and "guest-up" in sys.argv:
    sys.stdout.write(open(os.path.join(here, "guest")).read())
    sys.exit(int(open(os.path.join(here, "exit")).read() or 0))
""")
        self.script.chmod(0o755)
        self.status("Running")
        self.guest("", exit_code=0)
        monkeypatch.setattr(vm, "limactl", lambda: str(self.script))

    def status(self, value: str) -> None:
        (self.dir / "status").write_text(value)

    def guest(self, output: str, *, exit_code: int = 0) -> None:
        (self.dir / "guest").write_text(output)
        (self.dir / "exit").write_text(str(exit_code))

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


@pytest.fixture
def lima(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeLima:
    return FakeLima(tmp_path, monkeypatch)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "main.py").write_text("print(1)\n")
    (folder / "forge.toml").write_text('[build]\ntoolchain = "python"\nentry = "main.py"\n')
    return folder


def _vm_root(tmp_path: Path, *, port: int | None = CLOSED_PORT, token: str = "t" * 43) -> Path:
    """A macOS root the VM serves: served_by.json, and a connection file unless port is None."""
    root = (tmp_path / "root").resolve()
    write_private(served_by_file(root), {"kind": "lima_vm", "instance": "forge", "root_id": vm.root_id(root),
                                         "start_script": str(vm.LIMA_SCRIPT)})
    if port is not None:
        write_private(connection_file(root), {"url": f"http://127.0.0.1:{port}", "token": token, "actor_id": "a"})
    return root


@pytest.fixture
def vm_controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """A real controller started as the VM starts one, with the VM's detection result."""
    monkeypatch.setattr(linux_ns, "detect_virtualization", lambda *a, **k: "vm")
    launched = launch(tmp_path / "guest-root", interface_os="macos")
    monkeypatch.setattr(vm, "PORTS", range(launched.server.port, launched.server.port + 1))
    yield launched
    launched.close()


def _guest_answer(launched) -> str:  # noqa: ANN001
    return "some login banner\n" + json.dumps({"url": launched.server.url, "token": launched.token,
                                               "actor_id": launched.actor.actor_id}) + "\n"


# ------------------------------------------------------ refusals on macOS


def test_check_with_the_vm_down_is_refused_with_the_vm_start_command(project: Path, tmp_path: Path,
                                                                     lima: FakeLima) -> None:
    root = _vm_root(tmp_path)
    lima.status("Stopped")
    failed, text = _check(project, root)
    assert failed
    assert "not reachable" in text and "VM forge is stopped" in text
    assert f"{vm.LIMA_SCRIPT} start --root {root}" in text
    assert "passed" not in text and "forge serve" not in text


def test_a_vm_root_without_a_connection_file_names_the_vm_start_command(project: Path, tmp_path: Path) -> None:
    root = _vm_root(tmp_path, port=None)
    failed, text = _check(project, root)
    assert failed and f"lima.sh start --root {root}" in text
    with pytest.raises(ForgeError, match="lima.sh start"):
        from forge.api.launcher import read_connection

        read_connection(root)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_a_connection_file_other_users_can_read_is_refused(project: Path, tmp_path: Path) -> None:
    root = _vm_root(tmp_path)
    connection_file(root).chmod(0o644)
    failed, text = _check(project, root)
    assert failed and "readable by other users" in text
    _, status = _check(project, root, tool="status")
    assert "controller: " in status and "readable by other users" in status


def test_a_stale_token_is_reported_as_out_of_date_with_the_refresh_command(project: Path, tmp_path: Path,
                                                                          vm_controller) -> None:  # noqa: ANN001
    root = _vm_root(tmp_path, port=vm_controller.server.port, token="stale-" + "x" * 40)
    failed, text = _check(project, root)
    assert failed and "out of date" in text and "lima.sh start --root" in text
    from forge.client_cli import main

    assert main(["check", "--root", str(root), "tests"]) == 1


def test_the_forge_cli_prints_the_vm_start_command_instead_of_a_traceback(tmp_path: Path, lima: FakeLima,
                                                                         capsys: pytest.CaptureFixture) -> None:
    from forge.client_cli import main

    root = _vm_root(tmp_path)
    assert main(["check", "--root", str(root), "tests"]) == 1
    error = capsys.readouterr().err
    assert "not reachable" in error and f"{vm.LIMA_SCRIPT} start --root {root}" in error


def test_start_command_trusts_only_a_well_formed_vm_record(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    assert start_command(root) == f"forge serve --root {root}"
    write_private(served_by_file(root), {"kind": "lima_vm", "instance": "forge", "start_script": "/bin/rm -rf /"})
    assert start_command(root).startswith("forge serve")
    write_private(served_by_file(root), {"kind": "lima_vm", "instance": "bad name; rm", "start_script": "/x/lima.sh"})
    assert start_command(root).startswith("forge serve")
    write_private(served_by_file(root), {"kind": "lima_vm", "instance": "other", "start_script": "/x/lima.sh"})
    assert start_command(root) == f"FORGE_VM=other /x/lima.sh start --root {root.resolve()}"


# ------------------------------------------------------ connect (macOS side)


def test_connect_refuses_when_the_vm_is_not_running_and_writes_nothing(tmp_path: Path, lima: FakeLima) -> None:
    root = tmp_path / "root"
    for status in ("Stopped", ""):
        lima.status(status)
        with pytest.raises(ForgeError) as refused:
            vm.connect(root)
        assert refused.value.code is ErrorCode.RESOURCE_UNAVAILABLE
        assert "start it with" in refused.value.message or "create it with" in refused.value.message
    assert not connection_file(root).exists() and not served_by_file(root).exists()


@pytest.mark.parametrize("url", ["http://10.0.0.5:7457", "http://127.0.0.1:8000", "https://127.0.0.1:7457",
                                 "http://localhost:7457", "http://user:pw@127.0.0.1:7457", "http://127.0.0.1:7457/x"])
def test_connect_refuses_a_controller_address_that_is_not_a_forwarded_loopback_port(tmp_path: Path, lima: FakeLima,
                                                                                    url: str) -> None:
    lima.guest(json.dumps({"url": url, "token": "t" * 43, "actor_id": "a"}))
    root = tmp_path / "root"
    with pytest.raises(ForgeError) as refused:
        vm.connect(root)
    assert refused.value.code is ErrorCode.PERMISSION_DENIED and "refusing" in refused.value.message
    assert not connection_file(root).exists()


@pytest.mark.parametrize("output", ["", "not json", json.dumps({"url": "http://127.0.0.1:7457"}),
                                    json.dumps({"url": "http://127.0.0.1:7457", "token": "a b", "actor_id": "x"})])
def test_connect_refuses_incomplete_or_malformed_guest_answers(tmp_path: Path, lima: FakeLima, output: str) -> None:
    lima.guest(output)
    with pytest.raises(ForgeError):
        vm.connect(tmp_path / "root")
    assert not connection_file(tmp_path / "root").exists()


def test_connect_reports_the_guest_refusal_and_a_vm_without_forge(tmp_path: Path, lima: FakeLima) -> None:
    lima.guest("", exit_code=1)
    with pytest.raises(ForgeError, match="the forge VM refused"):
        vm.connect(tmp_path / "root")
    lima.guest("", exit_code=127)
    with pytest.raises(ForgeError, match="lima.sh setup"):
        vm.connect(tmp_path / "root")


def test_connect_refuses_a_controller_that_does_not_say_it_runs_in_a_vm_reached_from_macos(
        tmp_path: Path, lima: FakeLima, monkeypatch: pytest.MonkeyPatch) -> None:
    for virtualization, interface_os in (("none", "macos"), ("vm", None)):
        monkeypatch.setattr(linux_ns, "detect_virtualization", lambda *a, v=virtualization, **k: v)
        launched = launch(tmp_path / f"guest-{virtualization}", interface_os=interface_os)
        try:
            monkeypatch.setattr(vm, "PORTS", range(launched.server.port, launched.server.port + 1))
            lima.guest(_guest_answer(launched))
            with pytest.raises(ForgeError) as refused:
                vm.connect(tmp_path / "root")
            assert refused.value.code is ErrorCode.MISSING_CAPABILITY
            assert "platform records would be wrong" in refused.value.message
            assert not connection_file(tmp_path / "root").exists()
        finally:
            launched.close()


def test_connect_refuses_details_the_controller_does_not_accept(tmp_path: Path, lima: FakeLima,
                                                                vm_controller) -> None:  # noqa: ANN001
    answer = json.loads(_guest_answer(vm_controller).splitlines()[-1])
    lima.guest(json.dumps({**answer, "token": "forged-" + "y" * 40}))
    with pytest.raises(ForgeError, match="refused its own connection details"):
        vm.connect(tmp_path / "root")
    assert not connection_file(tmp_path / "root").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_connect_writes_a_private_connection_file_that_the_unchanged_client_uses(
        tmp_path: Path, project: Path, lima: FakeLima, vm_controller) -> None:  # noqa: ANN001
    lima.guest(_guest_answer(vm_controller))
    root = tmp_path / "root"
    result = vm.connect(root, restart=True)
    assert result["health"]["check_sandbox"]["interface_os"] == "macos"
    path = connection_file(root)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["token"] == vm_controller.token
    assert json.loads(served_by_file(root).read_text())["kind"] == "lima_vm"
    [guest_call] = [c for c in lima.calls() if c[0] == "shell"]
    assert guest_call[:4] == ["shell", "--workdir", "/", "forge"] and "--restart" in guest_call
    assert vm_controller.token not in " ".join(guest_call)  # the token never travels on a command line
    _, status = _check(project, root.resolve(), tool="status")
    assert "sandbox: " in status and "in a virtual machine, reached through macos" in status
    assert "controller: running" in status


def test_disconnect_removes_the_connection_file_and_stops_only_a_running_vm_controller(tmp_path: Path,
                                                                                     lima: FakeLima) -> None:
    root = _vm_root(tmp_path)
    lima.status("Stopped")
    assert vm.disconnect(root) is False and not connection_file(root).exists()
    lima.status("Running")
    assert vm.disconnect(root) is True
    assert ["guest-down", "--root-id", vm.root_id(root)] == [c for c in lima.calls() if c[0] == "shell"][-1][-3:]


# ------------------------------------------------------ the guest side (inside the VM)


class FakeSystemd:
    """A `systemctl` whose `start` writes the connection file a real controller would write."""

    def __init__(self, tmp_path: Path, *, start_exit: int = 0, wrong_port: bool = False) -> None:
        self.state = tmp_path / "state"
        self.env = tmp_path / "etc"
        self.units = tmp_path / "units"
        self.units.mkdir(parents=True)
        self.path = tmp_path / "systemctl"
        self.path.write_text(f"""#!{sys.executable}
import json, os, sys
units, state, env = {str(self.units)!r}, {str(self.state)!r}, {str(self.env)!r}
action, unit = sys.argv[1], sys.argv[-1]
rid = unit.split("@")[1].split(".")[0]
marker = os.path.join(units, rid)
with open(os.path.join(units, "log"), "a") as log:
    log.write(action + " " + rid + "\\n")
if action == "is-active":
    sys.exit(0 if os.path.exists(marker) else 3)
if action == "is-failed":
    sys.exit(1)
if action == "stop" and os.path.exists(marker):
    os.unlink(marker)
if action == "start":
    if {start_exit}:
        print("unit failed to start", file=sys.stderr)
        sys.exit({start_exit})
    lines = open(os.path.join(env, rid + ".env")).read().splitlines()
    port = [line.split("=")[1].strip('"') for line in lines if line.startswith("FORGE_PORT")][0]
    if {wrong_port!r}:
        port = "1"
    run = os.path.join(state, "roots", rid, "user", "run")
    os.makedirs(run, exist_ok=True)
    with open(os.path.join(run, "api.json"), "w") as handle:
        json.dump({{"url": "http://127.0.0.1:" + port, "token": "tok-" + rid, "actor_id": "a"}}, handle)
    open(marker, "w").close()
""")
        self.path.chmod(0o755)

    def up(self, rid: str, **kwargs) -> dict:  # noqa: ANN003
        return vm.guest_up(rid, "/Users/me/roots/" + rid, str(REPO), env_dir=self.env, state_dir=self.state,
                           systemctl=str(self.path), wait=5, **kwargs)

    def starts(self) -> list[str]:
        return [line.split()[1] for line in (self.units / "log").read_text().splitlines() if line.startswith("start")]


def test_guest_up_gives_each_root_its_own_port_and_keeps_its_controller_running(tmp_path: Path) -> None:
    systemd = FakeSystemd(tmp_path)
    a, b, c = "a" * 16, "b" * 16, "c" * 16
    assert systemd.up(a)["url"] == "http://127.0.0.1:7457"
    assert systemd.up(b)["url"] == "http://127.0.0.1:7458"
    again = systemd.up(a)
    assert again["url"] == "http://127.0.0.1:7457" and again["token"] == "tok-" + a
    assert systemd.starts() == [a, b]  # an active controller is reused, so its token stays valid
    systemd.up(a, restart=True)
    assert systemd.starts() == [a, b, a]
    vm.guest_down(a, env_dir=systemd.env, systemctl=str(systemd.path))
    assert systemd.up(c)["url"] == "http://127.0.0.1:7457"  # the freed port is reused
    assert [row["port"] for row in vm.guest_list(env_dir=systemd.env, systemctl=str(systemd.path))] == ["7458", "7457"]


@pytest.mark.parametrize(("rid", "host_root", "repo", "reason"), [
    ("../../etc/passwd", "/Users/me/r", str(REPO), "not a root id"),
    ("A" * 16, "/Users/me/r", str(REPO), "not a root id"),
    ("a" * 16, "relative/root", str(REPO), "absolute"),
    ("a" * 16, '/Users/me/"quoted"', str(REPO), "may not contain"),
    ("a" * 16, "/Users/me/$HOME", str(REPO), "may not contain"),
    ("a" * 16, "/Users/me/r", "/usr", "not a FORGE checkout"),
])
def test_guest_up_refuses_bad_ids_and_paths(tmp_path: Path, rid: str, host_root: str, repo: str,
                                            reason: str) -> None:
    systemd = FakeSystemd(tmp_path)
    with pytest.raises(ForgeError, match=re.escape(reason)):
        vm.guest_up(rid, host_root, repo, env_dir=systemd.env, state_dir=systemd.state, systemctl=str(systemd.path))
    assert not (systemd.units / "log").exists()  # nothing was started


def test_guest_up_refuses_when_every_port_is_taken(tmp_path: Path) -> None:
    systemd = FakeSystemd(tmp_path)
    for n in range(len(vm.PORTS)):
        systemd.up(f"{n:016x}")
    with pytest.raises(ForgeError) as refused:
        systemd.up("f" * 16)
    assert refused.value.code is ErrorCode.RESOURCE_UNAVAILABLE and "ports are taken" in refused.value.message


def test_guest_up_reports_a_controller_that_fails_or_listens_elsewhere(tmp_path: Path) -> None:
    with pytest.raises(ForgeError, match="did not start: unit failed to start"):
        FakeSystemd(tmp_path / "one", start_exit=1).up("a" * 16)
    with pytest.raises(ForgeError, match="not port 7457"):
        FakeSystemd(tmp_path / "two", wrong_port=True).up("a" * 16)


# ------------------------------------------------------ the record says where it ran


def test_the_backend_records_the_interface_and_refuses_unknown_ones() -> None:
    assert LinuxNamespaceBackend(interface_os="macos").capabilities().interface_os == "macos"
    assert LinuxNamespaceBackend().capabilities().interface_os is None
    with pytest.raises(ForgeError, match="interface_os must be one of"):
        LinuxNamespaceBackend(interface_os="linux")


def test_health_reports_the_check_sandbox_as_the_controller_measures_it(tmp_path: Path) -> None:
    launched = launch(tmp_path / "root", interface_os="macos")
    try:
        health = ForgeClient(launched.server.url, launched.token).call("health.get")
    finally:
        launched.close()
    sandbox = health["check_sandbox"]
    assert sandbox["backend_id"] == "linux_namespaces" and sandbox["interface_os"] == "macos"
    if sys.platform != "linux":
        assert sandbox["available"] is False and sandbox["unavailable_reason"]


def test_the_vm_definition_shares_only_what_the_bridge_needs() -> None:
    text = (REPO / "local" / "lima" / "forge.yaml").read_text()
    forwarded = re.search(r"guestIP: 127\.0\.0\.1\n\s+guestPortRange: \[(\d+), (\d+)\]\n\s+hostIP: 127\.0\.0\.1\n"
                          r"\s+hostPortRange: \[(\d+), (\d+)\]", text)
    assert forwarded, "the controller ports must be forwarded loopback to loopback"
    assert [int(g) for g in forwarded.groups()] == [vm.PORTS.start, vm.PORTS.stop - 1] * 2
    assert re.search(r"guestPortRange: \[1, 65535\]\n\s+ignore: true", text), "every other port must stay in the VM"
    assert re.search(r'- location: "~"\n\s+writable: false', text) and "writable: true" not in text
    assert "vmType: vz" in text and re.search(r"containerd:\n\s+system: false\n\s+user: false", text)
