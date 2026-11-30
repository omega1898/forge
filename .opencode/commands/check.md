---
description: Run FORGE's own tests and lint on what changed, then fix failures
agent: build
---
Changed files:

!`git status --porcelain 2>/dev/null | cut -c4- | head -50`

Lint of changed Python files:

!`git status --porcelain 2>/dev/null | cut -c4- | grep '\.py$' | xargs .venv/bin/ruff check 2>&1 | tail -30`

Test suite:

!`.venv/bin/python -m pytest -q -x -p no:cacheprovider -W ignore 2>&1 | tail -30`

1. Call forge_check_file on every changed file. Fix any FAILED file first.
2. Fix failing tests by fixing the code. If a test looks wrong, stop and explain why instead.
3. Fix lint only in lines you changed.
4. Re-run the test file for what you changed, then the full suite, and quote the result line.
$ARGUMENTS
