#!/usr/bin/env python3
"""One-shot bootstrap for the agent-sandbox replay fleet on a fresh machine.

Given the bundled trajectory mapping (artifacts/swe-bench/images/manifest.csv x
artifacts/swe-bench/traces/image-map.json), this script drives EVERY step needed to
replay the 55 bundled trajectories through the agentsandbox provider on a
cluster node, idempotently (each phase skips what is already done):

  1. pull      -- docker pull images missing from the local docker (Huawei SWR)
  2. retag     -- docker tag <registry-ref> swb-<name>:latest
  3. import    -- docker save | ctr import into the kind node's containerd
  4. templates -- generate the SandboxTemplate manifest + kubectl apply

The swb-* names exist in NO registry (they are local conventions keyed to the
trajectory manifest), so phases 1-3 are what put the actual image bytes on
the node; phase 4 only registers the pod spec declarations. Both halves are
required: an applied SandboxTemplate without the imported image yields
ImagePullBackOff (the name resolves nowhere), and an imported image without
any referencing resource just sits unused.

Flags let you skip phases you do not need. Run it again any time -- completed
work is detected and skipped.
"""

import argparse
import csv
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
# machine arch -> manifest.csv column suffix (image_arm64 / image_x86)
ARCHES = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86", "amd64": "x86"}
# manifest column suffix -> Docker/OCI platform name (docker pull --platform
# linux/<oci>): "x86" is only the column suffix, the OCI name is "amd64".
OCI_ARCHES = {"arm64": "arm64", "x86": "amd64"}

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


def sh(cmd: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def docker_images() -> set:
    rc = sh(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"])
    return {line.strip() for line in rc.stdout.splitlines() if line.strip()}


def _kubeconfig_context(kubeconfig: str | None) -> str:
    """current-context of the kubeconfig kubectl would use ('' when unreadable)."""
    path = kubeconfig or os.environ.get("KUBECONFIG") or os.path.expanduser("~/.kube/config")
    path = path.split(os.pathsep)[0]  # KUBECONFIG may be a list; take the first entry
    try:
        with open(path, encoding="utf-8") as fh:
            return str(yaml.safe_load(fh).get("current-context") or "")
    except Exception:
        return ""


def detect_node(kubeconfig: str | None = None) -> str:
    """The kind node container name.

    Prefers the container matching the kubeconfig's current context
    (``kind-<cluster>`` -> ``<cluster>-control-plane``); falls back to the only
    control-plane container when there is exactly one. With several kind
    clusters on the host and no matching context it refuses instead of picking
    one at random (importing into the wrong cluster would be silent).
    """
    rc = sh(["docker", "ps", "--format", "{{.Names}}"])
    candidates = [line.strip() for line in rc.stdout.splitlines() if "control-plane" in line]
    if not candidates:
        raise SystemExit("no kind control-plane container found; create the cluster first")
    context = _kubeconfig_context(kubeconfig)
    if context.startswith("kind-"):
        node = f"{context[len('kind-') :]}-control-plane"
        if node in candidates:
            return node
    if len(candidates) == 1:
        return candidates[0]
    raise SystemExit(
        f"multiple kind control-plane containers {candidates}; "
        "pass --node <name> or a --kubeconfig whose context is kind-<cluster>"
    )


def node_images(node: str) -> set:
    rc = sh(["docker", "exec", node, "ctr", "--namespace=k8s.io", "images", "ls", "-q"])
    return {line.strip() for line in rc.stdout.splitlines() if line.strip()}


def import_image(node: str, img: str) -> bool:
    save = subprocess.Popen(["docker", "save", img], stdout=subprocess.PIPE)
    imp = subprocess.run(
        ["docker", "exec", "-i", node, "ctr", "--namespace=k8s.io", "images", "import", "-"],
        stdin=save.stdout,
        capture_output=True,
        text=True,
    )
    save.wait()
    return imp.returncode == 0 and save.returncode == 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--namespace", default="default", help="namespace for the SandboxTemplates")
    parser.add_argument("--node", default=None, help="kind node container name (default: autodetect)")
    parser.add_argument(
        "--kubeconfig", default=None, help="kubectl kubeconfig path (default: ambient KUBECONFIG / ~/.kube/config)"
    )
    parser.add_argument(
        "--out",
        default=str(ROOT / "artifacts/swe-bench/images/swb-templates.yaml"),
        help="generated SandboxTemplate manifest path",
    )
    parser.add_argument(
        "--registry-names",
        action="store_true",
        help="templates reference the original registry images and phases 1-3 are "
        "skipped (for clusters whose nodes can pull from the registry directly)",
    )
    parser.add_argument("--skip-pull", action="store_true", help="skip the docker pull phase")
    parser.add_argument("--skip-import", action="store_true", help="skip the node import phase")
    parser.add_argument("--skip-apply", action="store_true", help="skip kubectl apply")
    parser.add_argument("--kubectl", default="kubectl", help="kubectl binary path")
    args = parser.parse_args()

    arch = detect_arch()
    image_col = f"image_{arch}"
    manifest = list(csv.DictReader(open(ROOT / "artifacts/swe-bench/images/manifest.csv", encoding="utf-8")))
    mapping = json.load(open(ROOT / "artifacts/swe-bench/traces/image-map.json", encoding="utf-8"))

    plan = []  # (template_name, registry_ref, local_ref)
    for row in manifest:
        instance = row["instance_id"]
        template = mapping.get(instance + ".replay.json")
        if template:
            plan.append((template, row[image_col], f"{template}:latest"))
    print(f"arch={arch} fleet plan: {len(plan)} templates")

    # ---- phase 1: pull registry images missing from local docker ----
    if not args.skip_pull and not args.registry_names:
        have = docker_images()
        missing = [ref for _, ref, _ in plan if ref not in have]
        print(f"[pull] {len(missing)} image(s) missing from local docker")
        for ref in missing:
            print(f"[pull] docker pull {ref}")
            rc = sh(["docker", "pull", "--platform", f"linux/{OCI_ARCHES[arch]}", ref])
            if rc.returncode != 0:
                raise SystemExit(f"PULL FAILED {ref}: {rc.stderr.strip()[:200]}")

    # ---- phase 2: retag to swb-*:latest ----
    local_fail = 0
    if args.registry_names:
        local = {ref for _, _, ref in plan}
    else:
        have = docker_images()
        for name, ref, local_ref in plan:
            if local_ref not in have:
                rc = sh(["docker", "tag", ref, local_ref])
                if rc.returncode != 0:
                    print(f"[retag] FAILED {ref} -> {local_ref}: {rc.stderr.strip()[:200]}", file=sys.stderr)
                    local_fail += 1
        local = {ref for _, _, ref in plan}
        print(f"[retag] {len(local)} local swb-*:latest tags ready")
        if local_fail:
            sys.exit(1)

    # ---- phase 3: import into the kind node ----
    if not args.skip_import and not args.registry_names:
        node = args.node or detect_node(args.kubeconfig)
        present = node_images(node)
        todo = [ref for ref in local if f"docker.io/library/{ref}" not in present]
        print(f"[import] {len(todo)} image(s) to import into node {node}")
        for i, ref in enumerate(todo, 1):
            print(f"[import] ({i}/{len(todo)}) {ref}", flush=True)
            if not import_image(node, ref):
                raise SystemExit(f"IMPORT FAILED {ref}")
        present = node_images(node)
        print(
            f"[import] node now holds {sum(f'docker.io/library/{ref}' in present for ref in local)} of {len(local)} swb images"
        )
    elif not args.registry_names:
        print("[import] skipped")

    # ---- phase 4: generate + apply SandboxTemplates ----
    image_for = (
        (lambda _name, ref, local_ref: ref) if args.registry_names else (lambda name, _ref, local_ref: local_ref)
    )
    docs = [
        TEMPLATE_DOC.format(name=name, namespace=args.namespace, image=image_for(name, ref, local_ref))
        for name, ref, local_ref in plan
    ]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(doc + "\n---\n" for doc in docs).rstrip("\n") + "\n", encoding="utf-8")
    print(f"[templates] {len(docs)} SandboxTemplates -> {out}")

    if not args.skip_apply:
        kubectl = [args.kubectl] + (["--kubeconfig", args.kubeconfig] if args.kubeconfig else [])
        rc = sh(kubectl + ["apply", "-f", str(out)])
        if rc.returncode != 0:
            raise SystemExit(f"APPLY FAILED: {rc.stderr.strip()[:300]}")
        print("[templates] applied")

    print("DONE. Next step:")
    print("  bench-core --provider agentsandbox --config <your replay yaml> -n <fleet-size>")


if __name__ == "__main__":
    main()
