#!/bin/bash
# Deprecated shim -> template-builder --scenario webarena --provider aenv --phase pull --force
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
export AGENT_BENCH_ARTIFACTS_ROOT="${AGENT_BENCH_ARTIFACTS_ROOT:-$REPO_ROOT/artifacts}"
export PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
echo "[deprecated] artifacts/webarena/images/download-images.sh -> template-builder --scenario webarena --provider aenv --phase pull --force" >&2
python3 -c 'import yaml' 2>/dev/null || { echo "Python 3 and PyYAML required. Run pip install -e ." >&2; exit 1; }
python3 -m template_builder --scenario webarena --provider aenv --phase pull --force
bash "$(dirname "${BASH_SOURCE[0]}")/pull-sites.sh"
echo "Optional browser smoke: agent-browser --version (see runbook)"
