#!/usr/bin/env python3
"""Build agent-sandbox SandboxTemplate CRs from the bundled trajectory mapping.

Joins artifacts/images/manifest.csv (instance_id -> SWR image) with
artifacts/traces/image-map.json (instance_id -> swb-* template name) and emits
one multi-document SandboxTemplate manifest (extensions.agents.x-k8s.io/v1beta1,
one template per bundled trajectory, named per image-map.json).

Image naming:
  default      -- the original registry reference (image_arm64/x86 column). The
                  cluster node pulls on demand from the registry; no local
                  preloading needed (Huawei SWR pulls at ~20 MiB/s from the node).
  --local-names-- retag to swb-<name>:latest in the local docker daemon and
                  reference those names (for nodes fed by `docker save | ctr
                  import` instead of a reachable registry).

The arm64/x86 column is chosen from the running machine, mirroring
download-images.sh. Pair with import-swb.sh when using --local-names.
"""
import argparse
import csv
import json
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ARCHES = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86", "amd64": "x86"}
TEMPLATE_DOC = """apiVersion: extensions.agents.x-k8s.io/v1beta1
kind: SandboxTemplate
metadata:
  name: {name}
  namespace: {namespace}
spec:
  podTemplate:
    spec:
      automountServiceAccountToken: false
      containers:
      - name: sandbox
        image: {image}
        imagePullPolicy: IfNotPresent
        # Keep-alive: the swb images' CMD is /bin/bash, which exits the moment
        # the pod's non-TTY stdin hits EOF -> CrashLoop -> never Ready. The
        # replay drives real work through exec, which spawns its own shells.
        command: ["sleep", "infinity"]
        resources:
          requests:
            cpu: "2"
            memory: "4Gi"
          limits:
            cpu: "2"
            memory: "4Gi"
      restartPolicy: "Always"
"""


def detect_arch() -> str:
    machine = platform.machine().lower()
    if machine not in ARCHES:
        raise SystemExit(f"Unsupported machine architecture: {machine}")
    return ARCHES[machine]


def docker_tag(src: str, dst: str) -> bool:
    rc = subprocess.run(["docker", "tag", src, dst], capture_output=True, text=True)
    if rc.returncode != 0:
        print(f"RETAG FAILED {src} -> {dst}: {rc.stderr.strip()}", file=sys.stderr)
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--namespace", default="default", help="namespace for the SandboxTemplates")
    parser.add_argument("--out", default=str(ROOT / "artifacts/images/swb-templates.yaml"),
                        help="output multi-document manifest path")
    parser.add_argument("--local-names", action="store_true",
                        help="reference locally retagged swb-<name>:latest images (and retag them) "
                             "instead of the original registry references")
    args = parser.parse_args()

    arch = detect_arch()
    image_col = f"image_{arch}"
    manifest = list(csv.DictReader(open(ROOT / "artifacts/images/manifest.csv", encoding="utf-8")))
    mapping = json.load(open(ROOT / "artifacts/traces/image-map.json", encoding="utf-8"))

    docs, retags, skipped = [], [], []
    for row in manifest:
        instance = row["instance_id"]
        template = mapping.get(instance + ".replay.json")
        if not template:
            skipped.append(instance)
            continue
        src = row[image_col]
        image = f"{template}:latest" if args.local_names else src
        if args.local_names:
            retags.append((src, image))
        docs.append(TEMPLATE_DOC.format(name=template, namespace=args.namespace, image=image).rstrip("\n"))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(doc + "\n---\n" for doc in docs).rstrip("\n") + "\n", encoding="utf-8")

    fail = 0
    for src, dst in retags:
        if not docker_tag(src, dst):
            fail += 1
    if fail:
        print(f"retag failures: {fail}/{len(retags)}", file=sys.stderr)
        sys.exit(1)

    print(f"arch={arch} templates: {len(docs)} -> {out}")
    print(f"local retags: {len(retags)}")
    if skipped:
        print(f"skipped (no mapping/image): {len(skipped)}: {skipped[:3]}", file=sys.stderr)


if __name__ == "__main__":
    main()
