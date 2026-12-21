#!/bin/bash
# Deprecated shim -> template-builder --scenario osworld --provider aenv --phase pull --force
set -euo pipefail
if (($#)); then
  echo 'Usage: bash artifacts/osworld/images/download-images.sh (architecture is detected automatically)' >&2
  exit 2
fi
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
export AGENT_BENCH_ARTIFACTS_ROOT="${AGENT_BENCH_ARTIFACTS_ROOT:-$REPO_ROOT/artifacts}"
export PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
echo "[deprecated] artifacts/osworld/images/download-images.sh -> template-builder --scenario osworld --provider aenv --phase pull --force" >&2
python3 -c 'import yaml' 2>/dev/null || { echo "Python 3 and PyYAML required. Run pip install -e ." >&2; exit 1; }
python3 -m template_builder --scenario osworld --provider aenv --phase pull --force
