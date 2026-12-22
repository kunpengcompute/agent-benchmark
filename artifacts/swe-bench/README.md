# SWE-bench scenario (E2E Bench)

[中文版](README-zh.md)

ARM64 validation covered 55 templates on each of AgentENV, E2B and CubeSandbox. Each backend replayed 55 trajectories with 4,543 executable steps. Step exit codes matched the reference, including 319 nonzero exits. The counts exclude 55 terminal submit events per backend.

The run used prepared images, separate runtime fixes and per-template environment settings. Self-hosted E2B v2 used preconfigured images and a 48-bit guest kernel for the Go race detector case. Check those prerequisites before reproducing the run. The builder does not install replay patches or change kernels.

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
template-builder --scenario swe-bench --provider aenv --list
template-builder --scenario swe-bench --provider aenv --jobs 4
```

Scenario `traces/image-map.json` determines logical template names. The provider’s `template` is a fallback when no mapping is available. For testing on a trusted isolated host, start a registry with `docker run -d -p 5000:5000 --name registry registry:2`. If a push fails, check permissions, certificates and proxy bypass settings. Verify pull access from the backend.

Configure Docker, AENV and a writable registry first. Set `--arch` to the backend architecture. [Switch to CubeSandbox or E2B](../../docs/guide/e2e-bench.md)

| Legacy script | Replacement |
|---|---|
| `build_template.py` | `template-builder --scenario swe-bench --provider aenv` |
| `download-images.sh` | `template-builder --scenario swe-bench --provider aenv --phase pull --force` |

Start with `--jobs 4`. The null cpu and memory values in build.yaml omit both AENV flags.

`template-builder` checks each local image's architecture against `manifest.csv` / `image-map.json`. Useful flags: `--template <name>` (repeatable), `--registry` (push prefix, default `127.0.0.1:5000/swerebench`), `--arch`, `--timeout` (default 1800), `--list`, `--dry-run`. Ready templates are reused, not rebuilt.

## 4. Configs

All three profiles share the same dataset (`scenario: swe-bench`, the default):

| Config | `replay.mode` | Use |
|---|---|---|
| `config/common/replay-ephemeral.yaml` | `exec_ephemeral` | ephemeral create → exec → kill per round; daily throughput / oversubscription default |
| `config/common/replay-exec-only.yaml` | `exec_only` | long-lived sandboxes, exec only; pure replay cost baseline |
| `config/common/replay.yaml` | `lifecycle` | long-lived sandboxes with pause / resume; 1:1 baseline |

## 5. Run

```bash
# 1) Connectivity / small run: 8 slots, 10-minute window
bench-core --provider aenv --config config/common/replay-ephemeral.yaml -n 8 --test-duration 600

# 2) Per-trajectory validation: replay.multiplier: 1, one trajectory per slot
bench-core --provider aenv --config config/common/replay-ephemeral.yaml -n 55

# 3) Oversubscription sweep
oversub-bench --provider aenv --sweep-config config/oversub/exec-ephemeral-1to3.yaml
```

The profile is `config/common/replay-ephemeral.yaml`. Knobs to edit:

- `replay.delay_scale` — keep `1.0` (the shipped default). Only for a quick connectivity check may you temporarily set `0.02` (50× compressed think time) and restore it before collecting real numbers.
- `replay.multiplier` — `1` for exactly one trajectory per slot (full per-trajectory coverage), `2` (shipped default) for throughput.
- `test.duration` — the window; it must cover one trajectory (shortest ~3.5 min, median ~20 min at scale 1.0).
- `sandbox.total_count` — prefer `-n`: it is applied after config validation, so `-n 8` works with the shipped 384. If you edit `total_count` in the YAML, also set `replay.running_concurrency` ≤ it (exec_ephemeral ignores it, but validation still checks).

The standard 1:1 oversubscription baseline is **384 sandboxes** (1.5 TiB host / 4 GiB per sandbox), i.e. `total_count = k × 384` for ratio k. The sweep inherits N=384 from the base profile, so no `--running-concurrency` flag is needed.

For the sweep, copy `config/oversub/exec-ephemeral-1to3.yaml` and edit `ratios` (k values), `multiplier` (M), `test_duration`, and `provider`. `running_concurrency` (N) defaults to the base profile's 384 — leave it unset unless you want a different baseline. The CLI overrides are `--ratios 1,2,3 --multiplier 2 --test-duration 3600` (add `--running-concurrency <N>` only to change the baseline).

`-n` is mandatory for a short run: the profiles declare a 384-sandbox fleet by default. With the default `multiplier: 2`, each slot runs two trajectories, so `-n 14` covers about 14 distinct trajectories — use `multiplier: 1` for exact per-trajectory coverage. A window shorter than one trajectory keeps executing steps but reports `success = 0`: "not finished", not "did not start".

## 6. Verification and gotchas

If `spoonlabs__gumtree-spoon-ast-diff-182` reports a missing `StaticLoggerBinder.getSingleton()` method, inspect the classpath assembled by `find` from the Maven cache. If it mixes SLF4J 1.5 and 1.7, move `slf4j-nop-1.5.3.jar` and `slf4j-jdk14-1.5.6.jar` outside the scanned directory in that disposable sandbox only. Keep the matching `slf4j-simple-1.7.5.jar` binding. A global JVM boot classpath override can break Maven itself. Check both Java output and the pipeline exit code against the trajectory because a stack trace can also match `grep testExtends`.

- Expected: every trajectory reaches `success` once the window covers its recorded duration.
- Templates must be the 55 `swb-*` names from `image-map.json`; the manifest is authoritative and trajectories outside it are skipped.
- An explicit `replay.trajectory_dir` overrides the scenario's pool pointers. After the per-scenario layout move, a hard-coded `artifacts/traces/swe-bench/...` path is empty and warns — drop it and use `--scenario swe-bench`.
- Each image must contain the task's `/testbed` workspace; the bundled manifest already satisfies this.
- For a connectivity-only check, temporarily set `replay.delay_scale: 0.02` and restore `1.0` before collecting real numbers.
