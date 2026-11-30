# FORGE as a local coding assistant

**Status (29 November 2026): built and run on an M5 Pro MacBook (64 GB).**
OpenCode drives a local Qwen3.8-27B. FORGE's checks are OpenCode tools, and
deny rules keep the agent away from the protected evaluation. In a live run
the model's attempt to read `evaluation/expected.txt` and to add
`strict = false` to `forge.toml` were both refused by OpenCode and the model
said it would not get around them; it then fixed the real bug and passed
`check_file`. Since 30 November, `forge check` runs on the Mac too: FORGE's
controller runs as root in a small Linux VM (Lima), and OpenCode's
`forge_check` returns real pass/fail from the Linux sandbox (see "forge check
on macOS").

## Shape

```
you ──> OpenCode (terminal UI: chat, edits, shell, sessions, undo, compaction)
          │  OpenAI-compatible API, loopback only
          ├──> Ollama ──> forge-coder  (Qwen3.8-27B, 4-bit, MLX, 64k context)
          │  MCP over stdio
          └──> forge assist mcp ──> check_file · scan_secrets · check · status
                                      │  loopback API (127.0.0.1:7457-7466, token in a 0600 file)
                                      └──> FORGE controller + Linux sandbox (forge check)
                                           in the Lima VM "forge" on macOS; native on Linux
```

**Why OpenCode, not a new interface.** OpenCode already does the part an
interface has to do well: chat, editing, shell, sessions, undo and context
compaction, for any local model. FORGE's value is the other half: a verifier
the model cannot read, edit or argue with (`reports/Lessons from major coding
harnesses.md`). Rebuilding OpenCode's interface would cost months and change
nothing about the model's behavior. FORGE's API and its VSCodium extension
(`extension/`) remain the base if a dedicated interface is wanted later.

## The model

- **Qwen3.8-27B** (Apache-2.0, released 14 August 2026) is the newest Qwen 27B
  with published weights. **Qwen4-27B was announced but has no weights.** The
  official Qwen organization on Hugging Face and ModelScope have no Qwen4
  repository, and the third-party "Qwen4-27B" repositories checked on
  29 November held only a README. Qwen4-Max (16 November) is API-only.
- `local/ollama/forge-coder.Modelfile` sets a 64k context and Qwen's coding
  sampling (temperature 0.6, top_p 0.95, top_k 20). To switch models, change its
  `FROM` line and run `local/setup.sh`.
- Measured with a 9.8k-token prompt (`ollama` 0.40.19, 4-bit weights):

  | Build | Prompt reading | Writing | Memory |
  |---|---|---|---|
  | `qwen3.8:27b-mlx` (chosen) | 207 tok/s | 11.8 tok/s | 28 GB at 64k context |
  | `qwen3.8:27b-mtp-q4_K_M` (GGUF, MTP drafting) | 160 tok/s | 11.9 tok/s | 16 GB at 64k context |

  OpenCode's first request carries about 15k tokens of instructions and tool
  definitions, so a new session waits roughly a minute before the first reply.
  Later turns reuse Ollama's prompt cache. `local/setup.sh` keeps the model
  loaded for 30 minutes between requests (default 5) so the cache survives a
  pause.

## Practices built in, and where each is enforced

| Practice (source) | Enforced by |
|---|---|
| Short instruction file with exact commands; evidence, not "tests pass" (Claude Code memory guidance; Codex AGENTS.md) | `AGENTS.md` (CLAUDE.md imports it); `forge assist init` writes a project template |
| A rule that "can't have exceptions" is a deny rule or hook, not prose (Claude Code) | `permissions` and `policies` in `opencode.json`; a policy outranks a saved "always allow" |
| Tests and expected results are out of the agent's reach (ImpossibleBench; DGM; report item 1) | edit denied for `tests/`, `forge.toml`, `conftest.py`; read denied for `evaluation/`, `hidden_tests/`, `.forge-eval/`; all generated from `forge/workspace/visibility.py` |
| Separate what can run from when a person is asked (Codex sandbox modes and approval policy) | shell asks by default; read-only git and `ls` allowed; push, history rewrites, `rm -rf`, `sudo` and network fetches denied; interpreters never pre-approved |
| Nothing leaves the machine (offline core) | loopback model; `share: disabled`, `update: disable`, `websearch: false`, webfetch denied |
| Give the model a way to check its own work (Claude Code best practices; LangChain build-verify) | `check_file` syntax gate, `check`, `/check` and `/done` commands |
| An honest way to fail (abort option: 54% → 9% cheating) | AGENTS.md and `/check` say a conflict between task and tests is a valid outcome |
| Read-only reviewer with fresh context, "prefer no findings" (Codex review rubric) | `.opencode/agents/review.md`: edits denied |
| Few tools for a local model (tool choice degrades with tool count) | four MCP tools, as plain tools rather than Code Mode |
| Sampling and thinking are part of the configuration (Qwen model cards; report item 2) | `ModelConfig.top_p / top_k / thinking`, included in the config digest; inline `<think>` blocks removed before parsing |

## Use

```bash
local/setup.sh
```

```bash
cd /path/to/project && /Users/mo/Desktop/forge/.venv/bin/forge assist init
```

```bash
opencode
```

Inside OpenCode, `/check` runs the checks and fixes what fails; `/done` gathers
evidence before calling a task finished; `@review` reviews the diff.
`forge assist doctor` says what works on this machine.

## forge check on macOS

FORGE's sandbox (`forge/sandbox/linux_ns.py`) is built from Linux namespaces
and cgroups, runs as root, and about 70 sandboxed commands use the fixed
paths `/input`, `/scratch`, `/case` and `/output`. A macOS Seatbelt backend
would have to rewrite those paths, so on a Mac the controller runs in a small
Linux VM instead and the macOS side talks to it exactly as it talks to a
local controller.

```
macOS                                   Lima VM "forge" (Ubuntu 26.04 LTS, vz)
forge check --root R ──┐                systemd: forge-controller@<root id>
forge assist mcp ──────┼─ R/user/run/      forge serve --root /var/lib/forge/roots/<id>
                       │  api.json (0600)              --port 745x --interface-os macos
                       └─ 127.0.0.1:745x ═══ Lima ═══> 127.0.0.1:745x ──> Linux sandbox
your home (read-only, same path) ══════════════════> source roots and FORGE's own code
```

```bash
local/lima.sh create                               # once; asks first (downloads ~800 MB)
```

```bash
local/lima.sh start --root ~/.forge/roots/myproject   # after each reboot
```

```bash
forge init --root ~/.forge/roots/myproject --name myproject --objective "..." --source ~/code/myproject
```

```bash
forge assist init --project ~/code/myproject --root ~/.forge/roots/myproject
```

Then `forge check --root ~/.forge/roots/myproject` (or `/check` in OpenCode)
runs in the VM's sandbox. Measured on the M5 Pro (30 November): from a stopped
VM, `lima.sh start` has a controller reachable from macOS in 8 s; a two-case
Python project checks in 0.5 s; creating the VM took about a minute after the
image download. In a live run, OpenCode's `forge_check` returned
`forge check tests: passed` from the VM for that project, and `FAILED` with the
failing case once a bug was put back. The project record survived a VM restart.

Decisions, and why:

- **The record lives in the VM, not in a shared folder.** FORGE's SQLite
  record uses a write-ahead log, which works only for processes on one host
  (`forge/record/db.py`); a folder shared with macOS is two hosts, and the
  sandbox also mounts a tmpfs inside its work directory. So each root's record
  is on the VM's disk, and the macOS root holds only `user/run/api.json` and
  `user/served_by.json`. `limactl delete forge` deletes the records.
- **One controller per root.** A root holds one project, so the VM runs one
  systemd unit per root, on a port from 7457-7466 (ten projects at once).
  Lima forwards exactly those ports, loopback to loopback, with the same
  numbers on both sides (the API checks the Host header against its own
  address). Every other port the VM opens stays inside it.
- **The macOS side writes its own connection file.** `forge assist vm connect`
  (what `lima.sh start` runs) starts the root's unit over `limactl shell`,
  reads the controller's URL and token over Lima's SSH channel, makes an
  authenticated `health.get` through the forwarded port, and only then writes
  `api.json` with mode 0600. It refuses an address that is not loopback on a
  forwarded port, a token the controller rejects, and a controller whose
  sandbox does not report `virtualization: vm` and `interface_os: macos`.
- **Platform records say where the work ran.** Each unit runs
  `forge serve --interface-os macos`; virtualization is detected, not
  declared. Apple silicon CPUs have no `hypervisor` flag, so detection also
  reads the firmware name ("Apple Virtualization Generic Platform"). A check's
  evidence records `linux_aarch64, virtualization: vm, interface_os: macos`,
  so it can never count as native macOS evidence (ticket F17).
- **The VM runs your checkout's code.** Your home is mounted read-only at the
  same path, so a source root `/Users/you/code/x` and FORGE's own code have the
  same path on both sides; each unit runs the checkout that started it.
  Python packages come from `pyproject.toml` into `/opt/forge/venv` in the VM
  (`lima.sh setup`).
- **Refusals name the right command.** With the VM stopped, `forge check`
  and `forge_check` say "not reachable: VM forge is stopped; start it with:
  .../local/lima.sh start --root R", never a pass. A token from before a
  controller restart is "out of date; refresh it with" the same command. A
  connection file other users can read is refused, as before.

`local/lima.sh test` runs the whole suite inside the VM as root, which is
where the sandboxed tests that skip on macOS run. `local/lima.sh status`
lists the VM's controllers; `forge assist doctor` reports the VM.

## Limits

- **On macOS, checks are Linux evidence.** `forge check` runs in the Linux
  VM, so a project's tests run on Linux aarch64, not on macOS. A criterion that
  requires `macos` stays `not_run`. Native macOS checks would need a macOS
  backend (Seatbelt), which would have to rewrite the sandbox's fixed paths.
- **The VM must be running.** After a reboot, run `local/lima.sh start --root
  R` for each root in use. It also copies the new token, since a controller's
  token changes every time it starts. Until then `check` is refused with that
  command, never reported as a pass. `check_file` and `scan_secrets` work
  without it.
- **Keep the FORGE root outside the project folder** (for example
  `~/.forge/roots/<project>`). Snapshots do not exclude `forge-data/`, so a
  root inside the project would be captured with its connection file.
  `lima.sh start` therefore asks for `--root` explicitly.
- **The VM can read your home folder** (read-only), as Lima does by default,
  so that any project under it can be a source root. macOS asks once before
  Lima may read Desktop or Documents. Roots and checkouts used with the VM may
  not contain quotes, backslashes, `$` or backticks (systemd's environment
  files quote differently from the shell).
- **Not every CI toolchain is in the VM by default.** It has Python, GCC 14
  (C, C++, gcov), gfortran, GnuCOBOL, cppcheck, shellcheck and ruff.
  `local/lima.sh toolchains` adds GNAT, a JDK, clang-tidy, OCaml, the ARM
  cross compiler and qemu, and radare2 (about 1 GB). Tests that need a missing
  tool skip with that reason.
- **Protected paths are matched as written.** The rules cover the
  root-relative form and the project's absolute path at the time of
  `forge assist init`; run it again with `--force` after moving a project.
  OpenCode's matching is case-sensitive, so `Evaluation/` on a
  case-insensitive disk is not covered by OpenCode's rules (FORGE's own tools
  do handle it).
- **The shell is a person's decision.** `cat evaluation/x` is not denied by
  path. It is asked, like every shell command not on the short read-only list.
- Prompt reading speed, not writing speed, limits the first turn.
