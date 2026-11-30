#!/bin/sh
# Set up FORGE's local coding assistant on macOS (Apple silicon): Ollama with
# Qwen3.8-27B as `forge-coder`, OpenCode as the interface, FORGE's checks as
# its MCP tools, and the state of the Lima VM that `forge check` runs in
# (local/lima.sh). Safe to run again: every step checks before it changes anything.
#
# Usage: local/setup.sh            (from the repository root)
#        FORGE_BASE_MODEL=qwen3.8:27b-mlx local/setup.sh   (pick another base build)
set -eu

cd "$(dirname "$0")/.."
REPO=$(pwd)
BASE_MODEL=${FORGE_BASE_MODEL:-$(sed -n 's/^FROM //p' local/ollama/forge-coder.Modelfile)}

say() { printf '\n== %s\n' "$1"; }

say "Homebrew packages"
command -v brew >/dev/null || { echo "Homebrew is required: https://brew.sh"; exit 1; }
for formula in ollama opencode; do
  command -v "$formula" >/dev/null || brew install "$formula"
done

say "Ollama service (loopback only, 127.0.0.1:11434)"
# Keep the model loaded for 30 minutes between requests, so a new session does not
# pay the load and the long first prompt again. launchctl setenv lasts until reboot;
# run this script again after a reboot (without it the default is 5 minutes).
if [ "$(launchctl getenv OLLAMA_KEEP_ALIVE)" != "30m" ]; then
  launchctl setenv OLLAMA_KEEP_ALIVE 30m
  brew services restart ollama >/dev/null
else
  brew services start ollama >/dev/null 2>&1 || true
fi
i=0
until curl -s --max-time 2 http://127.0.0.1:11434/api/version >/dev/null; do
  i=$((i + 1)); [ "$i" -gt 30 ] && { echo "Ollama did not start; see /opt/homebrew/var/log/ollama.log"; exit 1; }
  sleep 1
done

say "Model: $BASE_MODEL -> forge-coder"
ollama list | grep -q "^$BASE_MODEL " || ollama pull "$BASE_MODEL"
sed "s|^FROM .*|FROM $BASE_MODEL|" local/ollama/forge-coder.Modelfile > "${TMPDIR:-/tmp}/forge-coder.Modelfile"
ollama create forge-coder -f "${TMPDIR:-/tmp}/forge-coder.Modelfile" >/dev/null 2>&1
rm -f "${TMPDIR:-/tmp}/forge-coder.Modelfile"

say "FORGE (Python virtual environment)"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q -e ".[dev]"

say "OpenCode configuration"
# The global file makes forge-coder the default model in every project, with
# sharing, update checks and web search off. An existing file is kept.
.venv/bin/python -c "from forge.assist.setup import write_global_config as w; p, n = w(); print(('wrote ' if n else 'kept existing ') + str(p))"

say "Sandbox VM for forge check (Lima)"
# forge check needs FORGE's Linux sandbox; on macOS it runs in a Lima VM. Creating
# the VM downloads about 800 MB, so it is never created here without asking:
# local/lima.sh create asks first.
if ! command -v limactl >/dev/null; then
  echo "Lima is not installed (brew install lima); forge check reports NOT RUN until the VM exists"
elif [ -z "$(limactl list --format '{{.Status}}' "${FORGE_VM:-forge}" 2>/dev/null || true)" ]; then
  echo "no VM yet: run local/lima.sh create (asks first), then local/lima.sh start --root <forge root>"
else
  .venv/bin/forge assist vm status || true
fi

say "Check"
.venv/bin/forge assist doctor --project "$REPO" || true
cat <<EOF

Done. Start the assistant:
  cd $REPO && opencode                 # work on FORGE itself
  .venv/bin/forge assist init --project /path/to/project   # set up another project
EOF
