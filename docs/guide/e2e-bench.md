# E2E Bench: full-trajectory replay of real agent workloads

[中文版](e2e-bench-zh.md)

> New here? The repo [README](../../README.md) covers install and the one-command smoke test.

E2E Bench replays **real agent trajectories from public benchmarks** — SWE-bench, WebArena and OSWorld — step by step inside sandboxes. It keeps the workload as recorded instead of atomizing it: the real task mix, per-step think time (the LLM wait), long-tail I/O, network round trips, and the full sandbox lifecycle (create / kill, pause / resume, ephemeral).

Use E2E Bench when the question is about the platform: how many sandboxes a host can sustain, what lifecycle overhead costs, and how throughput and latency degrade under memory oversubscription.

The other track is [MicroBench](micro-bench.md): atomized core chains with the long tail removed.

## What it measures

- end-to-end throughput and success rate over a fixed trajectory pool;
- create / readiness and kill time, plus pause / resume snapshot cost (lifecycle mode);
- per-step exec latency and think-time wait;
- host CPU / memory / NUMA pressure via `vm-monitor`;
- oversubscription degradation curves via `oversub-bench`.

## Scenario mechanism

`artifacts/` is organized one directory per scenario:

```text
artifacts/<scenario>/
├── traces/                    # dataset.yaml, image-map.json, replays/, ...
├── images/                    # image manifest + download / build scripts
└── README.md / README-zh.md   # that scenario's runbook
```

Selection precedence: `--scenario <name>` (CLI) > `replay.scenario` (YAML) > `swe-bench`.

When the YAML does not set `replay.trajectory_dir`, the kernel resolves:

- `replay.trajectory_dir` → `artifacts/<scenario>/traces/replays` (or the architecture pool named by `dataset.yaml`);
- `replay.template_manifest` → `artifacts/<scenario>/traces/image-map.json`;
- `replay.trajectory_glob` → the `glob` in `dataset.yaml`.

An explicit `replay.trajectory_dir` bypasses the scenario entirely (custom-pool escape hatch).

`dataset.yaml` carries `glob` plus an optional `trajectory_dirs` map (architecture → pool directory; OSWorld ships `replays-arm` / `replays-x86`). `image-map.json` maps trajectory filename → template name and is the **authoritative run set**: a trajectory absent from it (or mapped to a non-string) is skipped, never defaulted to the provider template. Omit the manifest to fall back to the legacy single-template path.

AENV needs a template per create: SWE-bench ships one per trajectory, WebArena and OSWorld one shared template. `fake` and `docker` need no templates.

Success is `exit_code == 0 and not timed_out`. Replay is real execution, not a score of agent quality.

## The three scenarios

| Scenario | Workload | Size | Template(s) | Config | Runbook |
|---|---|---|---|---|---|
| `swe-bench` | coding agent tasks | 55 trajectories | 55 `swb-*` | `config/common/replay-ephemeral.yaml` | [swe-bench](../../artifacts/swe-bench/README.md) |
| `webarena` | browser tasks on GitLab + Magento | 28 trajectories, 410 steps | `browser-webarena` | `config/common/webarena-replay.yaml` | [webarena](../../artifacts/webarena/README.md) |
| `osworld` | desktop GUI tasks | 18 trajectories, 342 steps each | `osworld` | `replay-ephemeral.yaml` + `--scenario osworld` | [osworld](../../artifacts/osworld/README.md) |

One command per scenario:

```bash
# SWE-bench
bench-core --provider aenv --config config/common/replay-ephemeral.yaml -n 8

# WebArena (sites must be reachable; see the runbook)
REPLAY_TARGET_HOST=<site-ip> bench-core --provider aenv --config config/common/webarena-replay.yaml -n 8

# OSWorld
bench-core --provider aenv --config config/common/replay-ephemeral.yaml --scenario osworld -n 18
```

## Custom data

Two paths:

1. add `artifacts/<name>/traces/{dataset.yaml, image-map.json, replays/}` and use `--scenario <name>`;
2. set `replay.trajectory_dir` (and optionally `replay.template_manifest`) explicitly.

The loader expects each trajectory JSON to be `{instance_id, environment, trajectory: [{action, delay_time}, ...]}`, truncated at the first `submit` / `finish` / `done`. Convert other formats (for example a raw sweagent trace) to `.replay.json` first.

## Next

- replay modes, ratio configuration, trajectory format, observability sheets: [bench-core usage §8](bench-core-usage.md#8-replay-workflow)
- oversubscription sweeps: [oversub-bench usage](oversub-bench-usage.md)

## Scenario template building (template-builder)

Run these five steps from the checkout after authenticating AENV. Docker needs push access and the backend needs pull access to the same registry. Dry runs read local files only and warn about missing tools. Outside a checkout, point a wheel installation at the dataset with `--artifacts-root` or set `AGENT_BENCH_ARTIFACTS_ROOT` for both commands.

```bash
pip install -e .
template-builder --list
template-builder --scenario osworld --dry-run
template-builder --scenario osworld --provider aenv
bench-core --provider aenv-go --config config/common/replay-ephemeral.yaml --scenario osworld -n 1 --test-duration 600
```

| --provider | bench-core | CPU / MiB / s | Phases |
|---|---|---|---|
| aenv, aenv-go | aenv-go | 2 / 4096 / 1800 | pull → tag → push → aenv |
| cubesandbox | cubesandbox | 2 / 4096 / 1800 | pull → build → smoke → push → cube |
| e2b | e2b | 2 / 4096 / 3600 | pull → (tag → push) → flatten → (prebake) → e2b |

Parenthesized phases are opt-in. Select phases with `--phase pull,tag`. They run in table order with up to `--jobs` concurrent templates. CLI values override provider blocks in `images/build.yaml`, which override defaults. aenv-go uses the aenv block. SWE-bench omits null CPU and memory flags. CPU is measured in cores. AENV defaults to a local registry on port 5000. Remove same-name templates before changing architecture since even `--force` reuses ready AENV templates. Match the OSWorld host and target architecture.

Set `--registry` for CubeSandbox and E2B. Supply `--cube-url` or `CUBE_MASTER_URL` and, when required, `CUBE_API_KEY`. Use `--cube-registry` for an alternate pull prefix on the same registry and `--registry-http` for plain HTTP. Resume with `--phase cube`. Using `--force` submits a new job. Check mapping coverage and paste the absolute output path into the runtime config. Only an explicit trajectory_dir bypasses scenario selection.

```yaml
replay:
  template_manifest: /opt/agent-benchmark/artifacts/osworld/images/template-manifests/cubesandbox-arm64.json
```

Set `E2B_API_URL` and `E2B_API_KEY`. Use `--check-config` for connectivity, `--inspect` for image settings and `--status` for readiness. For older self-hosted servers, `--e2b-api-version v2` checks locally recorded build IDs. Use `--local-config` for local-only images and `--refresh-config --force` after changing a tag in place. Restrict access to caches and logs containing image environment data.

To add a scenario under `artifacts/<scenario>/`, supply `traces/dataset.yaml`, the replay pool, `traces/image-map.json` mapping filenames to template names, and `images/manifest.csv` with columns `template,image_arm64,image_x86`. SWE-bench retains `instance_id,replay_file,image_arm64,image_x86`. Run `--list` for both architectures to find missing files and mismatched template sets. Filter with `--template`. Renaming via `--name` is unsupported. To add a backend, implement handlers and validation in `src/template_builder/providers/`, register it in REGISTRY and test dry runs and failures.

Exit codes are 0 for success, 1 for configuration or execution failures, 2 for usage errors and 130 for interruption. See `images/logs/<provider>/<arch>/failures.json` and keep backend and registry options when retrying failed phases.

### Building on restricted networks

Include local addresses, internal APIs, Harbor and internal domains in both bypass lists. Replace these examples with your own hosts.

```bash
export NO_PROXY=localhost,127.0.0.1,::1,cube.internal,e2b.internal,harbor.internal,.internal
export no_proxy="$NO_PROXY"
AGENT_BENCHMARK_SKIP_GO_BUILD=1 python -m pip install --no-index --find-links /opt/wheels --no-build-isolation -e .
```

Preinstall build requirements and stage offline wheels. Supply a prebuilt worker for aenv-go if you skip Go compilation. Set `GOTOOLCHAIN=local GOPROXY=off` for offline Go probes. Dry runs can show placeholder endpoints without contacting providers.

Configure the CLI, Docker daemon and build containers separately. Keep API keys and proxy credentials in the environment. CubeSandbox image builds and local E2B prebake forward upper- and lowercase proxy variables by default. Loopback proxies enable host networking. Proxy names resolve on the host. Use `--no-build-proxy` to skip forwarding or `--build-network none` to disable networking during build steps. Check Docker client proxy defaults and remote builder settings separately.

Use `--apt-mirror http://mirror.internal/ubuntu` for an HTTP(S) mirror matching the distribution and architecture. Temporary apt lists select official Ubuntu or Debian legacy sources and the corresponding distribution .sources file, skipping separate third-party lists. Use `--registry` for pushes and `--pull-registry` for backend access to the same images. Choose only one of `--pull-registry` and `--cube-registry`.

### Plan builds for each backend

Replace example addresses with reachable endpoints before removing `--dry-run`. Legacy download scripts need Python 3 and PyYAML. Convert the old CubeSandbox `--cpu 2000` (millicores) to `--cpu 2`. To customize one template, change its manifest row or add a separate scenario.

```bash
template-builder --scenario swe-bench --provider aenv --dry-run
template-builder --scenario swe-bench --provider cubesandbox --dry-run \
  --registry registry.example.org/swe --cube-url http://cubemaster.example.org:8089
template-builder --scenario swe-bench --provider e2b --dry-run \
  --registry registry.example.org/swe --image-source flat
```
