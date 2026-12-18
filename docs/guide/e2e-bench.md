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

When the YAML does not set `replay.trajectory_dir`, the bench-core engine resolves:

- `replay.trajectory_dir` → `artifacts/<scenario>/traces/replays` (or the architecture pool named by `dataset.yaml`);
- `replay.template_manifest` → `artifacts/<scenario>/traces/image-map.json`;
- `replay.trajectory_glob` → the `glob` in `dataset.yaml`.

An explicit `replay.trajectory_dir` overrides the pool pointers (custom-pool escape hatch); the scenario's recording conditions (workdir / bootstrap) still apply when its dataset metadata is readable. For custom traces that do not use the scenario's workdir layout, set `replay.workdir: "/"` — that opts out of the dataset's coupled bootstrap/materialization defaults as well (same for `workdir_bootstrap_steps: 0`).

`dataset.yaml` carries `glob` plus an optional `trajectory_dirs` map (architecture → pool directory; OSWorld ships `replays-arm` / `replays-x86`) and an optional `replay:` block of scenario-specific recording-condition knobs (swe-bench declares its `/testbed` workdir, workdir bootstrap and hardlink bootstrap there; the key set is restricted, so a dataset can never tune the shared mode/profile settings). Scenario knobs sit beneath the config: an explicit config value always wins. `image-map.json` maps trajectory filename → template name and is the **authoritative run set**: a trajectory absent from it (or mapped to a non-string) is skipped, never defaulted to the provider template. Omit the manifest to fall back to the legacy single-template path.

AENV needs a template per create: SWE-bench ships one per trajectory, WebArena and OSWorld one shared template. `fake` and `docker` need no templates.

Success is `exit_code == 0 and not timed_out`. Replay is real execution, not a score of agent quality.

## The three scenarios

| Scenario | Workload | Size | Template(s) | Config | Runbook |
|---|---|---|---|---|---|
| `swe-bench` | coding agent tasks | 55 trajectories | 55 `swb-*` | lifecycle: `config/common/replay.yaml`; ephemeral: `config/common/replay-ephemeral.yaml` | [swe-bench](../../artifacts/swe-bench/README.md) |
| `webarena` | browser tasks on GitLab + Magento | 28 trajectories, 410 steps | `browser-webarena` | ephemeral: `config/common/webarena-replay.yaml` | [webarena](../../artifacts/webarena/README.md) |
| `osworld` | desktop GUI tasks | 18 trajectories, 342 steps each | `osworld` | shared profiles + `--scenario osworld` | [osworld](../../artifacts/osworld/README.md) |

All scenarios use the unified `oversub-bench --sweep-config` entry:

```bash
# SWE-bench (ephemeral / lifecycle)
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml
oversub-bench --sweep-config config/oversub/lifecycle-1to6.yaml

# WebArena (sites must be reachable; see the runbook)
REPLAY_TARGET_HOST=<site-ip> oversub-bench \
  --sweep-config config/oversub/exec-ephemeral-1to3.yaml \
  --config config/common/webarena-replay.yaml --scenario webarena

# OSWorld
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml --scenario osworld
oversub-bench --sweep-config config/oversub/lifecycle-1to6.yaml --scenario osworld
```

## Custom data

Two paths:

1. add `artifacts/<name>/traces/{dataset.yaml, image-map.json, replays/}` and use `--scenario <name>`;
2. set `replay.trajectory_dir` (and optionally `replay.template_manifest`) explicitly.

The loader expects each trajectory JSON to be `{instance_id, environment, trajectory: [{action, delay_time}, ...]}`, truncated at the first `submit` / `finish` / `done`. Convert other formats (for example a raw sweagent trace) to `.replay.json` first.

## Next

- replay modes, ratio configuration, trajectory format, observability sheets: [bench-core usage §8](bench-core-usage.md#8-replay-workflow)
- oversubscription sweeps: [oversub-bench usage](oversub-bench-usage.md)