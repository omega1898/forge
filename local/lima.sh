#!/bin/sh
# FORGE's Linux sandbox on macOS: run FORGE's controller as root in a small Lima VM
# (local/lima/forge.yaml), so `forge check` builds and tests in the real isolation
# backend. The macOS client reaches it on 127.0.0.1 through Lima's port forwarding;
# `forge check --root R` and `forge assist mcp --root R` work unchanged.
# See docs/design/local-assistant.md, "forge check on macOS".
#
# Usage (from anywhere). R is a FORGE root, one per project, kept OUTSIDE the project
# folder (for example ~/.forge/roots/myproject): a root inside the project would be
# captured into its snapshots, connection file and all.
#   local/lima.sh create            create the VM (asks first: downloads ~800 MB), then setup
#   local/lima.sh setup             install FORGE's Python environment and service in the VM (re-runnable)
#   local/lima.sh start --root R [--restart]
#                                   start the VM and R's controller; write R/user/run/api.json (0600)
#   local/lima.sh stop  [--root R]  stop R's controller (with --root) or the whole VM (without)
#   local/lima.sh status            the VM and the controllers it runs
#   local/lima.sh test [ARGS]       the test suite inside the VM as root (the sandboxed tests run there)
#   local/lima.sh toolchains        add the rest of CI's toolchains (GNAT, JDK, clang-tidy, OCaml, emulators)
#   local/lima.sh shell             a shell in the VM
#   FORGE_VM=name local/lima.sh ... use another instance name (default: forge)
set -eu

CALLER=$(pwd)
cd "$(dirname "$0")/.."
REPO=$(pwd)
VM=${FORGE_VM:-forge}
VENV=/opt/forge/venv
FORGE="$REPO/.venv/bin/forge"

say() { printf '\n== %s\n' "$1"; }
die() { printf 'lima.sh: %s\n' "$1" >&2; exit 1; }

command -v limactl >/dev/null || die "Lima is not installed: brew install lima"

state() { limactl list --format '{{.Status}}' "$VM" 2>/dev/null || true; }

absolute() {  # resolve a path given relative to the caller's folder
  case "$1" in /*) printf '%s\n' "$1" ;; *) printf '%s/%s\n' "$CALLER" "$1" ;; esac
}

in_vm() { limactl shell --workdir / "$VM" "$@"; }

cmd_create() {
  [ -z "$(state)" ] || die "VM $VM already exists ($(state)); use: local/lima.sh start"
  cat <<EOF
This creates the Lima VM '$VM' from local/lima/forge.yaml:
  - downloads the Ubuntu 26.04 LTS cloud image (~600 MB) and ~200 MB of packages
  - 4 CPUs, 4 GiB memory while running, a 20 GiB sparse disk
  - mounts your home folder READ-ONLY at the same path; forwards only 127.0.0.1:7457-7466
EOF
  if [ "${FORGE_YES:-}" != 1 ]; then
    printf 'Continue? [y/N] '
    read -r answer
    case "$answer" in y | Y | yes) ;; *) die "nothing created" ;; esac
  fi
  limactl create --name "$VM" --tty=false local/lima/forge.yaml
  limactl start "$VM" --tty=false
  cmd_setup
}

cmd_setup() {
  [ "$(state)" = Running ] || die "VM $VM is not running (local/lima.sh start)"
  [ -x "$FORGE" ] || die "no FORGE environment on macOS: run local/setup.sh first"
  say "FORGE's Python environment in the VM ($VENV)"
  # Dependencies come from this checkout's pyproject.toml; FORGE's own code runs
  # from the checkout itself (read-only mount), so the VM and macOS run the same code.
  in_vm sudo sh -eu -c "
    [ -x $VENV/bin/python ] || python3 -m venv $VENV
    python3 -c 'import tomllib, sys
p = tomllib.load(open(sys.argv[1], \"rb\"))[\"project\"]
print(\"\\n\".join(p[\"dependencies\"] + p[\"optional-dependencies\"][\"dev\"]))' '$REPO/pyproject.toml' > /tmp/forge-requirements.txt
    $VENV/bin/pip install -q --disable-pip-version-check -r /tmp/forge-requirements.txt
    rm -f /tmp/forge-requirements.txt
  "
  say "Controller service (one systemd unit per FORGE root)"
  in_vm sudo sh -eu -c "
    install -d -m 0755 /etc/forge/controllers
    install -d -m 0700 /var/lib/forge /var/lib/forge/roots
    cat > /etc/systemd/system/forge-controller@.service <<'UNIT'
# FORGE controller for one FORGE root (macOS path and port in the environment file).
# Started by 'forge assist vm connect' (local/lima.sh start); not started at boot.
[Unit]
Description=FORGE controller %i
After=local-fs.target

[Service]
Type=simple
EnvironmentFile=/etc/forge/controllers/%i.env
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PATH=$VENV/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# 0022, not 0077: the sandbox runs the workload as an unprivileged user that must read the
# materialized snapshot. The record and token stay private: /var/lib/forge is 0700 and the
# connection file is written 0600.
UMask=0022
ExecStart=/usr/bin/env PYTHONPATH=\${FORGE_REPO} $VENV/bin/python -m forge.client_cli serve --root /var/lib/forge/roots/%i --port \${FORGE_PORT} --interface-os macos
Restart=no
TimeoutStopSec=30
UNIT
    systemctl daemon-reload
  "
  echo "ready: local/lima.sh start --root <forge root>"
}

cmd_start() {
  root="" restart=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --root) [ $# -ge 2 ] || die "--root needs a folder"; root=$2; shift 2 ;;
      --restart) restart=--restart; shift ;;
      *) die "unknown option: $1" ;;
    esac
  done
  [ -n "$root" ] || die "start needs --root R: a FORGE root outside the project folder (e.g. ~/.forge/roots/myproject)"
  root=$(absolute "$root")
  case "$(state)" in
    "") die "VM $VM does not exist; create it with: local/lima.sh create" ;;
    Running) ;;
    *) say "Starting VM $VM"; limactl start "$VM" --tty=false ;;
  esac
  in_vm test -x "$VENV/bin/python" || cmd_setup
  in_vm test -f /etc/systemd/system/forge-controller@.service || cmd_setup
  say "Controller for $root"
  "$FORGE" assist vm connect --instance "$VM" --root "$root" $restart
}

cmd_stop() {
  if [ "${1:-}" = --root ]; then
    [ $# -ge 2 ] || die "--root needs a folder"
    "$FORGE" assist vm disconnect --instance "$VM" --root "$(absolute "$2")"
  else
    limactl stop "$VM"
    echo "VM $VM stopped; connection files of its controllers are now stale (local/lima.sh start refreshes one)"
  fi
}

cmd_test() {
  [ "$(state)" = Running ] || die "VM $VM is not running (local/lima.sh start)"
  # As root, like CI's isolation step. The checkout is read-only in the VM:
  # no bytecode, no pytest cache; temporary files go to the VM's /tmp.
  in_vm sudo env "PATH=$VENV/bin:/usr/sbin:/usr/bin:/sbin:/bin" PYTHONDONTWRITEBYTECODE=1 \
    sh -c "cd '$REPO' && exec $VENV/bin/python -m pytest -q -p no:cacheprovider \"\$@\"" pytest "$@"
}

cmd_toolchains() {
  [ "$(state)" = Running ] || die "VM $VM is not running (local/lima.sh start)"
  echo "Installing the rest of CI's toolchains in VM $VM (about 1 GB more)."
  # shellcheck disable=SC2016 # the script is expanded by the VM's shell, not this one
  in_vm sudo sh -c '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    for group in "gnat-14 gnat" "clang-tidy" "ocaml-nox ocaml" "ocaml-findlib" "qemu-user-static qemu-user" \
                 "gcc-arm-linux-gnueabihf" "libc6-dev-armhf-cross" "radare2" "default-jdk-headless"; do
      done_group=no
      for package in $group; do
        if apt-get install -y -q --no-install-recommends "$package"; then done_group=yes; break; fi
      done
      [ "$done_group" = yes ] || echo "not installed: $group" >&2
    done'
}

action=${1:-status}
[ $# -gt 0 ] && shift
case "$action" in
  create) cmd_create ;;
  setup) cmd_setup ;;
  start) cmd_start "$@" ;;
  stop) cmd_stop "$@" ;;
  status) [ -x "$FORGE" ] || die "run local/setup.sh first"; "$FORGE" assist vm status --instance "$VM" ;;
  test) cmd_test "$@" ;;
  toolchains) cmd_toolchains ;;
  shell) in_vm ;;
  *) sed -n '2,22p' "$0" >&2; exit 2 ;;
esac
