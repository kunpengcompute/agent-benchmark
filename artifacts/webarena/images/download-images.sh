#!/bin/bash
# Download the pre-built webArena images from Huawei Cloud SWR public registry.
set -euo pipefail
REGISTRY="swr.cn-north-4.myhuaweicloud.com/kunpeng-ai"

# The browser image is dual-arch (arm64 / x86_64); pick the host arch.
case "$(uname -m)" in
  x86_64)  BROWSER_TAG="x86_64" ;;
  aarch64) BROWSER_TAG="arm64" ;;
  *) echo "error: unsupported host arch: $(uname -m) (supported: x86_64, aarch64)" >&2; exit 1 ;;
esac
BROWSER="${REGISTRY}/webarena-browser:${BROWSER_TAG}"

echo "== Pulling webArena browser image (${BROWSER_TAG}) =="
docker pull "$BROWSER"

echo "== Verifying browser image =="
docker run --rm "$BROWSER" /usr/local/node24/bin/agent-browser --version
docker run --rm "$BROWSER" bash -c 'if [ -n "$AGENT_BROWSER_PROFILE" ]; then echo "AGENT_BROWSER_PROFILE=$AGENT_BROWSER_PROFILE"; else echo "note: AGENT_BROWSER_PROFILE not set (agent-browser uses its default profile dir)"; fi'

# Site images are dual-arch manifest lists (arm64 + amd64): docker resolves the
# host architecture. Pin the validated digest -- :latest drifts when upstream
# republishes; bump both digests only after the replay smoke passes again.
GITLAB_SITE="${REGISTRY}/webarena-gitlab@sha256:912abe82fa746e88e42bf36f0a23b5a9810db302ed8898f7d52c857744810a10"
SHOPPING_SITE="${REGISTRY}/webarena-verified-shopping@sha256:75b7e9b55d003e779e36804c0762031a454373f7e90cea4518eae22a24d94155"

echo "== Pulling webArena site images =="
docker pull "$GITLAB_SITE"
docker pull "$SHOPPING_SITE"

echo "== Done. =="
echo "  Browser template: aenv pull ${BROWSER} --name browser-webarena --cpu 2 --memory 4096"
echo "  GitLab: docker run -d -p 8023:8023 -e SITE_HOST=<IP> $GITLAB_SITE"
echo "  Magento: docker run -d -p 7770:80 -e SITE_HOST=<IP> $SHOPPING_SITE"
