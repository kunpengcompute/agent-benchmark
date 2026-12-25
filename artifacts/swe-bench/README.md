# SWE-bench scenario (E2E Bench)

[中文版](README-zh.md)

Full-trajectory replay of 55 SWE-bench coding-agent tasks. Part of [E2E Bench](../../docs/guide/e2e-bench.md); this page is the concrete runbook.

## 1. Workload

| Item | Value |
|---|---|
| Trajectories | 55 (`traces/replays/*.replay.json`) |
| Templates | one per trajectory: `swb-<repo>-<issue>` |
| Images | `images/manifest.csv`, one ARM64 and one x86_64 image per trajectory |
| Success | `exit_code == 0 and not timed_out` |
| Think time | per-step `delay_time`; `delay_scale: 1.0` plays it in real time |

The bundled 55 are real tasks; the shortest needs about 3.5 minutes and the median about 20 minutes at `delay_scale: 1.0`.

## 2. Dataset files

```text
traces/
├── dataset.yaml       # glob: *.replay.json
├── image-map.json     # replay file -> template name (authoritative run set)
└── replays/           # the 55 *.replay.json trajectories
```

## 3. Images and templates

On the AENV host, from the repo root, with Docker and the `aenv` CLI configured (`aenv auth` done) and a writable registry reachable by AENV:

```bash
bash artifacts/swe-bench/images/download-images.sh              # pull the 55 images for this host's arch
python artifacts/swe-bench/images/build_template.py --dry-run   # preview the commands
python artifacts/swe-bench/images/build_template.py             # inspect arch -> tag -> push -> aenv pull, 55 templates
```

`build_template.py` checks each local image's architecture against `manifest.csv` / `image-map.json`. Useful flags: `--template <name>` (repeatable), `--registry` (push prefix, default `127.0.0.1:5000/swerebench`), `--arch`, `--timeout` (default 1800), `--list`, `--dry-run`. Ready templates are reused, not rebuilt.

## 4. Configs

Both modes share the same dataset (`scenario: swe-bench`, the default):

| Mode | Config | Use |
|---|---|---|
| `lifecycle` | `config/common/replay.yaml` | long-lived sandboxes with pause / resume; 1:1 baseline |
| `exec_ephemeral` (ephemeral) | `config/common/replay-ephemeral.yaml` | ephemeral create → exec → kill per round; daily throughput / oversubscription default |

Sweep profiles (run via the unified `oversub-bench --sweep-config` entry; both
already set `scenario: swe-bench`):

| Sweep config | Base config | Use |
|---|---|---|
| `config/oversub/exec-ephemeral-1to3.yaml` | `config/common/replay-ephemeral.yaml` | `exec_ephemeral` ratios 1:1 / 1:2 / 1:3, `multiplier: 2` |
| `config/oversub/lifecycle-1to6.yaml` | `config/common/replay.yaml` | `lifecycle` ratios 1:1 through 1:6 |
| `config/oversub/template.yaml` | `config/common/replay.yaml` | generic starting point for new sweeps |

## 5. Run

```bash
# Unified entry: oversub-bench --sweep-config (scenario is already swe-bench)
# lifecycle -- config: config/common/replay.yaml, sweep: config/oversub/lifecycle-1to6.yaml
oversub-bench --sweep-config config/oversub/lifecycle-1to6.yaml
# ephemeral -- config: config/common/replay-ephemeral.yaml, sweep: config/oversub/exec-ephemeral-1to3.yaml
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml

# Override knobs on the CLI (CLI flags beat the sweep config)
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml \
  --ratios 1,2 --multiplier 1 --test-duration 3600

# Optional single-run smoke / per-trajectory validation (bench-core direct)
bench-core --provider aenv-go --config config/common/replay-ephemeral.yaml -n 8 --test-duration 600   # 8 slots, 10-min window
bench-core --provider aenv-go --config config/common/replay-ephemeral.yaml -n 55                      # multiplier: 1, one trajectory per slot
```

The ephemeral profile is `config/common/replay-ephemeral.yaml` (lifecycle uses `config/common/replay.yaml`). Knobs to edit:

- `replay.delay_scale` — keep `1.0` (the shipped default). Only for a quick connectivity check may you temporarily set `0.02` (50× compressed think time) and restore it before collecting real numbers.
- `replay.multiplier` — `1` for exactly one trajectory per slot (full per-trajectory coverage), `2` (shipped default) for throughput.
- `test.duration` — the window; it must cover one trajectory (shortest ~3.5 min, median ~20 min at scale 1.0).
- `sandbox.total_count` — prefer `-n`: it is applied after config validation, so `-n 8` works with the shipped 384. Editing `total_count` in the YAML is also fine (exec_ephemeral ignores `replay.running_concurrency`).

The standard 1:1 oversubscription baseline is **384 sandboxes** (1.5 TiB host / 4 GiB per sandbox), i.e. `total_count = k × 384` for ratio k. The sweep inherits N=384 from the base profile, so no `--running-concurrency` flag is needed.

For the sweep, edit `config/oversub/exec-ephemeral-1to3.yaml` (or copy it and pass the copy to `--sweep-config`): `ratios` (k values), `multiplier` (M), `test_duration`, `provider`, `scenario`. `running_concurrency` (N) is pinned at 384 in the profile — change it there or via `--running-concurrency <N>` only if you want a different baseline. The CLI overrides are `--ratios 1,2,3 --multiplier 2 --test-duration 3600`.

`-n` is mandatory for a short run: the profiles declare a 384-sandbox fleet by default. With the default `multiplier: 2`, each slot runs two trajectories, so `-n 14` covers about 14 distinct trajectories — use `multiplier: 1` for exact per-trajectory coverage. A window shorter than one trajectory keeps executing steps but reports `success = 0`: "not finished", not "did not start".

## 6. Verification and gotchas

- Expected: every trajectory reaches `success` once the window covers its recorded duration.
- Templates must be the 55 `swb-*` names from `image-map.json`; the manifest is authoritative and trajectories outside it are skipped.
- An explicit `replay.trajectory_dir` bypasses the scenario. After the per-scenario layout move, a hard-coded `artifacts/traces/swe-bench/...` path is empty and warns — drop it and use `--scenario swe-bench`.
- Each image must contain the task's `/testbed` workspace; the bundled manifest already satisfies this.
- For a connectivity-only check, temporarily set `replay.delay_scale: 0.02` and restore `1.0` before collecting real numbers.