#!/bin/bash
# Pull the webArena site images (pinned digests). Site images are not AENV templates.
set -euo pipefail
REGISTRY="swr.cn-north-4.myhuaweicloud.com/kunpeng-ai"
GITLAB_SITE="${REGISTRY}/webarena-gitlab@sha256:912abe82fa746e88e42bf36f0a23b5a9810db302ed8898f7d52c857744810a10"
SHOPPING_SITE="${REGISTRY}/webarena-verified-shopping@sha256:75b7e9b55d003e779e36804c0762031a454373f7e90cea4518eae22a24d94155"
docker pull "$GITLAB_SITE"
docker pull "$SHOPPING_SITE"
echo "== Done. Start sites: =="
echo "  GitLab: docker run -d -p 8023:8023 -e SITE_HOST=<IP> $GITLAB_SITE"
echo "  Magento: docker run -d -p 7770:80 -e SITE_HOST=<IP> $SHOPPING_SITE"
