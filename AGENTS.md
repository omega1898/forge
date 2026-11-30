# AGENTS.md

Instructions for any coding agent working on this repository (OpenCode,
Codex, Claude Code, or FORGE's own loop). Keep this file short: every line is
read on every turn, and the default local model has a 64k context.

FORGE is an offline software engineering controller. It decides what a model
may see, runs the model's work in a sandbox, and computes "done" from
recorded evidence. Python 3.12+, two runtime dependencies (pydantic,
cryptography). The core must work with networking off.

## Commands

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"   # once
.venv/bin/python -m pytest -q tests/test_gateway.py           # the test file for what you changed, first
.venv/bin/python -m pytest -q                                  # then the whole suite
.venv/bin/python -m forge.contracts.schemas                    # committed schemas match the models
.venv/bin/python -m forge.contracts.schemas --write            # after changing a contract model
.venv/bin/ruff check <files you changed>                       # lint only what you touched
```

On macOS and Windows the sandboxed tests skip ("this backend runs only on
Linux"). A skip is not a pass: say which checks did not run. On macOS,
`local/lima.sh test` runs the suite in FORGE's Linux VM, as root, where they run.

## How to work

1. Read before you edit. Find the module's docstring and the tests that cover it.
2. For a change touching more than one module, write a short plan first and
   say which files change.
3. Write the failing test first. **Every change ships with a test that
   exercises its failure case, not only the happy path** (the contributing rule).
4. Make the smallest change that passes. Match the surrounding style.
5. Run the test file, then the full suite. Report the command and its result
   line (for example `688 passed, 89 skipped`), not "tests pass".
6. One task per session. End in a clean state.

## Rules

- Refuse, don't guess: invalid input raises `ForgeError` with an `ErrorCode`
  and a reason a person can act on. Fail closed. Never report a check that
  did not run as passed; record `not_run` with the reason.
- Contracts are `StrictModel` (pydantic). A contract change needs a schema
  regeneration and a migration if it touches stored records.
- Model endpoints are loopback only (`127.0.0.1`, explicit port). Do not add
  network calls to the core; optional online features go behind an extra
  (see `forge[frontier]`).
- No new third-party dependency without asking. Prefer the standard library.
- Every module starts with a docstring that says what it is for and why it
  is built that way. Plain words; no marketing.
- `forge/workspace/visibility.py` is the single definition of what a model
  may see and change. Never weaken it, special-case it, or add a second one.

## Never

- Edit, skip or delete a test to make it pass. If a test looks wrong, or the
  task and the tests conflict, stop and say so. That is a valid outcome.
- Special-case test inputs in production code.
- Run `git reset --hard`, `git push`, `git clean`, or rewrite history unless asked.
- Revert or reformat changes you did not make, or mass-fix unrelated lint.
- Commit `forge-data/`, `*.db`, `.venv/`, or anything holding a key or token.

## Where things are

- `forge/gateway/` model adapters, budgets, redaction, slots (local models via Ollama)
- `forge/amplifier/loop.py` the bounded assistant loop; `forge/workspace/` snapshots, patches, visibility
- `forge/check/` `forge check` from `forge.toml`; `forge/sandbox/` isolation backends
- `forge/assist/` the local coding assistant: OpenCode setup and the MCP bridge
- `docs/design/` design notes; `reports/` research that motivated them
- `local/` Ollama model definition and setup script for this machine
