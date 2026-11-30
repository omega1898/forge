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
