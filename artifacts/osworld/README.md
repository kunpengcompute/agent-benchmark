# OSWorld scenario (E2E Bench)

[中文版](README-zh.md)

Full-trajectory replay of 18 OSWorld desktop-GUI tasks. Part of [E2E Bench](../../docs/guide/e2e-bench.md); this page is the concrete runbook.

## 1. Workload

| Item | Value |
|---|---|
| Trajectories | 18 per architecture (`traces/replays-arm`, `traces/replays-x86`) |
| Steps | 342 per trajectory |
| Template | `osworld` (shared by all 18) |
| Images | `osworld-official-arm64` / `osworld-official-amd64` |
| Success | `exit_code == 0 and not timed_out` |

The ARM and x86 sets are the same 18 tasks. Only 23 mouse coordinates across 6 trajectories differ, adapting to the layout differences between the two base images (font set and desktop configuration).

## 2. Dataset files

```text
traces/
├── dataset.yaml       # glob + trajectory_dirs: {arm64: replays-arm, x86: replays-x86}
├── image-map.json     # all 18 trajectories -> osworld
├── replays-arm/       # ARM64 trajectories
└── replays-x86/       # x86_64 trajectories
```

`--scenario osworld` picks the pool for the host running bench-core (`platform.machine()`), not the sandbox backend's architecture.

## 3. Images and templates

```bash
template-builder --scenario osworld --provider aenv --list
template-builder --scenario osworld --provider aenv
```

Scenario `traces/image-map.json` determines logical template names. The provider’s `template` is a fallback when no mapping is available. For testing on a trusted isolated host, start a registry with `docker run -d -p 5000:5000 --name registry registry:2`. If a push fails, check permissions, certificates and proxy bypass settings. Verify pull access from the backend. Match controller and backend architectures. Replay coordinates depend on the pool selected on the controller. Copy the configuration for CubeSandbox and keep its template IDs separate from other backends.

Configure Docker, AENV and a writable registry first. Set `--arch` to the backend architecture. [Switch to CubeSandbox or E2B](../../docs/guide/e2e-bench.md)

| Legacy script | Replacement |
|---|---|
| `build-template.py` | `template-builder --scenario osworld --provider aenv` |
| `download-images.sh` | `template-builder --scenario osworld --provider aenv --phase pull --force` |

Match the runtime host, trajectory pool and backend architectures. Use an absolute CubeSandbox mapping path.

```yaml
replay:
  template_manifest: /opt/agent-benchmark/artifacts/osworld/images/template-manifests/cubesandbox-x86.json
```

`template-builder` defaults to `--registry 127.0.0.1:5000` (must be reachable by AENV), `--template osworld`, `--cpu 2`, `--memory 4096`, `--timeout 1800`. `--arch` selects the target architecture; `--list` and `--dry-run` only print. A template already `ready` is reused.

## 4. Config

Mode → config mapping (this dataset is selected with `--scenario osworld`, or
`scenario: osworld` in a copied sweep config):

- `lifecycle` → `config/common/replay.yaml`
- `exec_ephemeral` (ephemeral) → `config/common/replay-ephemeral.yaml`

Only explicit `replay.trajectory_dir` bypasses scenario selection. You can set `replay.template_manifest` independently.

## 5. Run

```bash
# Unified entry: oversub-bench --sweep-config + --scenario osworld
# ephemeral -- base config: config/common/replay-ephemeral.yaml
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml --scenario osworld
# lifecycle -- base config: config/common/replay.yaml
oversub-bench --sweep-config config/oversub/lifecycle-1to6.yaml --scenario osworld

# Override knobs on the CLI (CLI flags beat the sweep config)
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml --scenario osworld \
  --ratios 1,2 --multiplier 1 --test-duration <sec>

# Optional single-run smoke / per-trajectory validation (bench-core direct)
bench-core --provider aenv-go --config config/common/replay-ephemeral.yaml --scenario osworld -n 1 --test-duration 600
bench-core --provider aenv-go --config config/common/replay-ephemeral.yaml --scenario osworld -n 18
```

The ephemeral profile is `config/common/replay-ephemeral.yaml` (lifecycle uses `config/common/replay.yaml`); `--scenario osworld` selects this dataset. Knobs to edit:

- `replay.scenario` — set to `osworld` instead of passing `--scenario` on every command.
- `replay.delay_scale` — keep `1.0` (the shipped default) for recorded think time.
- `replay.multiplier` — `1` for one trajectory per slot (all 18 tasks are reused across slots), `2` (shipped default) for throughput.
- `test.duration` — the window; it must cover one trajectory's recorded duration (342 steps per task).
- `sandbox.total_count` — prefer `-n`: it is applied after config validation, so `-n 18` works with the shipped 384. Editing `total_count` in the YAML is also fine (exec_ephemeral needs no `replay.running_concurrency`).

For the sweep, either pass `--scenario osworld` on the CLI (as above) or copy `config/oversub/exec-ephemeral-1to3.yaml` and edit `scenario: osworld`, `ratios` (k values), `multiplier` (M; use 1 for a clean per-slot pass), `test_duration`, and `provider`. The profile pins `running_concurrency: 384` (the ratio basis); change it only to use a different baseline, and note those 384 slots replay the 18-task pool repeatedly. The CLI equivalents are `--scenario osworld --ratios 1,2,3 --multiplier 1 --test-duration <sec>`.

Only explicit `replay.trajectory_dir` bypasses scenario selection. You can set `replay.template_manifest` independently.

## 6. Verification and gotchas

- Expected: 18 tasks × 342 steps reach `success` once the window covers the recorded duration.
- The template must be named `osworld`, matching `image-map.json`.
- The architecture pool is chosen at load time; a host whose `platform.machine()` has no pool raises instead of silently replaying 0 steps.
- The build script pushes through a local registry, so AENV must be able to reach `--registry`.