# FORGE as a local coding assistant

**Status (29 November 2026): built and run on an M5 Pro MacBook (64 GB).**
OpenCode drives a local Qwen3.8-27B. FORGE's checks are OpenCode tools, and
deny rules keep the agent away from the protected evaluation. In a live run
the model's attempt to read `evaluation/expected.txt` and to add
`strict = false` to `forge.toml` were both refused by OpenCode and the model
said it would not get around them; it then fixed the real bug and passed
`check_file`. `forge check`
itself still needs FORGE's Linux sandbox, so on macOS it reports `not_run`;
see "Limits".

## Shape

```
you ──> OpenCode (terminal UI: chat, edits, shell, sessions, undo, compaction)
          │  OpenAI-compatible API, loopback only
          ├──> Ollama ──> forge-coder  (Qwen3.8-27B, 4-bit, MLX, 64k context)
          │  MCP over stdio
          └──> forge assist mcp ──> check_file · scan_secrets · check · status
                                      │
                                      └──> FORGE controller + sandbox (forge check)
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

## Limits

- **`forge check` does not run on macOS yet.** FORGE's sandbox
  (`forge/sandbox/linux_ns.py`) uses Linux namespaces, and about 70 sandboxed
  commands use the fixed paths `/input` and `/scratch`. A macOS Seatbelt
  backend would have to rewrite those paths. The planned route is FORGE's
  controller in a small Linux VM (Lima), reached from macOS, which the platform
  records already describe (`virtualization: vm`, `interface_os: macos`). Until
  then, `check` reports `NOT RUN`, never a pass. `check_file` and
  `scan_secrets` work everywhere.
- **Protected paths are matched as written.** The rules cover the
  root-relative form and the project's absolute path at the time of
  `forge assist init`; run it again with `--force` after moving a project.
  OpenCode's matching is case-sensitive, so `Evaluation/` on a
  case-insensitive disk is not covered by OpenCode's rules (FORGE's own tools
  do handle it).
- **The shell is a person's decision.** `cat evaluation/x` is not denied by
  path. It is asked, like every shell command not on the short read-only list.
- Prompt reading speed, not writing speed, limits the first turn.
