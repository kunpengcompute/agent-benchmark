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
| e2b (flat) | e2b | 2 / 4096 / 3600 | pull → flatten → e2b |
| e2b (remote) | e2b | 2 / 4096 / 3600 | e2b |
| e2b (registry) | e2b | 2 / 4096 / 3600 | pull → tag → push → e2b |
| e2b (e2bready) | e2b | 2 / 4096 / 3600 | pull → flatten → prebake → e2b |

E2B selects the default phases from `--image-source`, which defaults to `flat`. Select phases with `--phase pull,tag`. They run in table order with up to `--jobs` concurrent templates. CLI values override provider blocks in `images/build.yaml`, which override defaults. aenv-go uses the aenv block. SWE-bench omits null CPU and memory flags. CPU is measured in cores. AENV defaults to a local registry on port 5000. Remove same-name templates before changing architecture since even `--force` reuses ready AENV templates. Match the OSWorld host and target architecture.

Set `--registry` for CubeSandbox and E2B phases that publish images. Supply `--cube-url` or `CUBE_MASTER_URL` and, when required, `CUBE_API_KEY`. Use `--cube-registry` for an alternate pull prefix on the same registry and `--registry-http` for plain HTTP. Resume with `--phase cube`. Using `--force` submits a new job. Check mapping coverage and paste the absolute output path into the runtime config. Only an explicit trajectory_dir bypasses scenario selection.

```yaml
replay:
  template_manifest: /opt/agent-benchmark/artifacts/osworld/images/template-manifests/cubesandbox-arm64.json
```

Set `E2B_API_URL` and `E2B_API_KEY`. Use `--check-config` for connectivity, `--inspect` for image settings and `--status` for readiness. For older self-hosted servers, `--e2b-api-version v2` checks locally recorded build IDs. Use `--local-config` for local-only images and `--refresh-config --force` after changing a tag in place. Restrict access to caches and logs containing image environment data.

To add a scenario under `artifacts/<scenario>/`, supply `traces/dataset.yaml`, the replay pool, `traces/image-map.json` mapping filenames to template names, and `images/manifest.csv` with columns `template,image_arm64,image_x86`. SWE-bench retains `instance_id,replay_file,image_arm64,image_x86`. Run `--list` for both architectures to find missing files and mismatched template sets. Filter with `--template`. Renaming via `--name` is unsupported. To add a backend, implement handlers and validation in `src/template_builder/providers/`, register it in REGISTRY and test dry runs and failures.

### Staged builds and migration

AgentENV and aenv-go accept `--check-config` without a scenario to check local tools. The `pull` phase needs no destination registry. The `tag`, `push` and `aenv` phases require a registry prefix. Template listing times out after 60 seconds.

AgentENV checks selected names when the aenv phase runs. Ready templates skip pull, tag and push. Explicit image-only phases still run. With `--force`, image phases run again and ready templates are still reused.

Use `--check-config` without a scenario to check local tools and settings for CubeSandbox. The `cube` phase can run independently with a published image of verified platform and digest.

`--list` reports the `target` of the last phase in execution order. A pull-only plan shows the source image. Image builds and pushes show the publisher address. When the plan includes template registration, AgentENV and CubeSandbox show the backend pull address with the prefix from `--pull-registry`. CubeSandbox also accepts `--cube-registry`. The list shows the tag. CubeSandbox verifies and pins the digest during registration.

For E2B, `tag,push` shows the publisher address with the original tag. `flatten` and `prebake` show the published references ending in `-flat` and `-e2bready` respectively. When the plan includes `e2b`, the target is the backend image selected by `--image-source`. `--pull-registry` only changes the prefix the backend uses to fetch published images.

CubeSandbox pull needs Docker and the source image. Build, smoke and push also need a destination prefix. Only cube requires `--cube-url` or `CUBE_MASTER_URL`. On a dedicated build host, run the following commands.

```bash
template-builder --scenario osworld --provider cubesandbox --phase pull
template-builder --scenario osworld --provider cubesandbox --phase build,smoke --registry registry.internal/bench
```

Provide `/bin/sh` in the source image. If Bash, curl, CA certificates or useradd for a missing user are unavailable, the builder installs `bash curl ca-certificates passwd` through Debian/Ubuntu APT before creating user. Preinstall these dependencies offline or provide a reachable signed mirror. The image starts `/usr/bin/envd` directly and expects `/health` on port 49983. Run smoke to check startup, user and envd. Prepare compatible images separately for workloads that need sudo, tini or custom startup scripts.

For CubeSandbox, record the latest commit SHA on upstream `master` and build the services and the Python replay SDK from that commit. Point `--cube-url` at CubeMaster for builds and `CUBE_API_URL` at CubeAPI for replay. Check that the build host can reach CubeMaster and that the target node can pull the image by digest. Before replay, verify the template ID, job ID and replica readiness for the requested CPU and memory.

Repeat `--cube-node` with node IDs or host IPs to set CubeMaster's `distribution_scope`. Omit it to use server placement. Old jobs with a saved `nodes` restriction cannot be safely reused. Inspect live replicas before using a separate build directory and mapping or resubmitting with `--force`.

E2B deduplicates image config reads by architecture and reference and limits concurrency with `--jobs`. With `--registry-http`, E2B tries HTTPS first. Only an initial anonymous manifest request to an explicit registry with a protocol mismatch can retry over HTTP. Plain HTTP never negotiates bearer tokens. Certificate verification failures do not trigger fallback. Cache files are separate for the two modes. For authenticated sources, pull with Docker and use `--local-config`. Use `--refresh-config` if an older cache dropped Git author metadata.

The legacy migration command includes any injected artifacts root. Explicit paths and environment overrides take precedence. Otherwise the resolver searches the current directory and its parents for artifacts with the requested scenario traces before falling back to the repository. The builder reads only the metadata needed for pool selection. bench-core resolves working directories and bootstrap steps.

For image preparation on a restricted build host, run the following command with a reachable internal registry. Append `--check-config` to check the selected phases without building.

```bash
template-builder --scenario swe-bench --provider e2b --phase pull,flatten --registry registry.internal/bench --no-build-proxy
```

Only the `e2b` phase needs E2B credentials and contacts the E2B service during configuration checks. Image preparation still needs access to the source and destination registries. Adding `prebake` requires reachable APT sources. Use a positive integer for `--prebake-timeout` and the CubeSandbox alias `--template-timeout`. Invalid CLI values exit with code 2.

`--inspect` reads source image configuration without a push registry. `--status` needs the target prefix for derived images. If local inspection or export/import fails, check the redacted message in the case log and `failures.json`.

E2B reads `--local-config` from the local image at build time. To pull the original first, use `--image-source remote --phase pull,e2b --local-config`. Use `--prebake-timeout` for local installation (default 3600 seconds), independently of the child process `--timeout`. Manifest checks use secure defaults. Enable `--registry-http` only for a trusted internal insecure registry.

### Building on restricted networks

Include local addresses, internal APIs, Harbor and internal domains in both bypass lists. Replace these examples with your own hosts.

```bash
export NO_PROXY=localhost,127.0.0.1,::1,cube.internal,e2b.internal,harbor.internal,.internal
export no_proxy="$NO_PROXY"
AGENT_BENCHMARK_SKIP_GO_BUILD=1 python -m pip install --no-index --find-links /opt/wheels --no-build-isolation -e .
```

Preinstall build requirements and stage offline wheels. Supply a prebuilt worker for aenv-go if you skip Go compilation. Set `GOTOOLCHAIN=local GOPROXY=off` for offline Go probes. Dry runs can show placeholder endpoints without contacting providers.

Only CubeSandbox `build` and local E2B `prebake` use build proxies. Each setting comes from the CLI first, then the provider block in `images/build.yaml`, then the host process environment. Configure Docker pull/push and remote E2B builds separately.

| CLI | YAML key | Environment |
|---|---|---|
| `--http-proxy URL` | `http_proxy` | `http_proxy` or `HTTP_PROXY` |
| `--https-proxy URL` | `https_proxy` | `https_proxy` or `HTTPS_PROXY` |
| `--no-proxy LIST` | `no_proxy` | `no_proxy` or `NO_PROXY` |

```bash
template-builder --scenario swe-bench --provider e2b --phase prebake --registry registry.internal/bench \
  --http-proxy http://proxy.example.org:3128 --https-proxy http://proxy.example.org:3128 \
  --no-proxy localhost,127.0.0.1,.internal --dry-run
```

Use HTTP or HTTPS proxy URLs. The builder forwards both cases of each variable and honors the host's `ALL_PROXY`. The host resolves proxy names. Loopback proxies select host networking. `--no-build-proxy` or `build_proxy: false` disables forwarding and conflicts with explicit CLI or YAML proxy fields. Use `--build-network none` to disable networking during build steps. Check Docker client proxy defaults separately.

Supply API keys and authenticated proxy URLs through the environment to keep them out of shell history, process arguments and source control. The builder masks proxy values and omits explicit proxy arguments from retry commands. Supply those settings again before retrying.

Use `--apt-mirror http://mirror.internal/ubuntu` for an HTTP(S) mirror matching the distribution and architecture. Temporary apt lists select official Ubuntu or Debian legacy sources and the corresponding distribution .sources file, skipping separate third-party lists. Use `--registry` for pushes and `--pull-registry` for backend access to the same images. Choose only one of `--pull-registry` and `--cube-registry`. Temporary lists preserve the enabled official suites and components, including updates and security. The mirror must serve those suites. For a base-only mirror, explicitly add `--apt-base-only` and check installed library versions first. When both registry addresses are reachable the digests must match. If only one is routable, CubeSandbox and E2B pin the backend reference to the verified digest. Access denial, missing images and mismatches fail validation.

For Debian, use a mirror such as `--apt-mirror http://mirror.internal/debian`. Both legacy and deb822 sources map `/debian-security` to the sibling `http://mirror.internal/debian-security`. Check that both directories are mirrored.

Temporary lists keep only binary package indexes. The builder rewrites mixed deb822 entries to `Types: deb` and skips source-only entries.

### Plan builds for each backend

Replace example addresses with reachable endpoints before removing `--dry-run`. Legacy download scripts need Python 3 and PyYAML. Convert the old CubeSandbox `--cpu 2000` (millicores) to `--cpu 2`. To customize one template, change its manifest row or add a separate scenario.

```bash
template-builder --scenario swe-bench --provider aenv --dry-run
template-builder --scenario swe-bench --provider cubesandbox --dry-run \
  --registry registry.example.org/swe --cube-url http://cubemaster.example.org:8089
template-builder --scenario swe-bench --provider e2b --dry-run \
  --registry registry.example.org/swe --image-source flat
```

### Five steps from manifest to replay

1. Run `template-builder --list` to discover scenarios. New manifests use `template,image_arm64,image_x86`. SWE-bench retains its legacy four columns. Validation covers the entire scenario before applying `--template`. Runtime `load_pool` skips some invalid entries, so a successful replay launch alone does not validate the manifest.
2. Configure the backend in `artifacts/<scenario>/images/build.yaml`. The example below preserves the SWE-bench AgentENV resource defaults. Replace the sample addresses and ensure the push and pull prefixes serve the same images. Supply API keys through environment variables only.
3. Check the architecture, template count and images with `--list`, then use `--dry-run`. Try `template-builder --scenario swe-bench --provider cubesandbox --arch arm64 --check-config` to check dependencies. Dry runs skip live registry checks.
4. Remove `--dry-run` to build. Updated counts successful cases when only auxiliary phases ran. Built counts new builds, Reused counts reused templates. Failed cases stop at the first failing phase while others proceed.
5. Keep a separate copy of the replay configuration per backend. Select the mapping from the table, then smoke-test a supported workflow with `bench-core --provider <runtime> --config <path> --scenario <scenario> -n 1 --test-duration 600`. WebArena also requires running site containers and `REPLAY_TARGET_HOST`.

```yaml
aenv:
  registry: registry.internal/swe
  cpu: null
  memory: null
  timeout: 1800
cubesandbox:
  registry: registry.internal/swe
  pull_registry: mirror.internal/swe
  cube_url: http://cube.internal:8089
  envd_image: registry.internal/tools/cubesandbox-base:2026.16
  cpu: 2
  memory: 4096
  timeout: 1800
  http_timeout: 30
  poll_interval: 2
  smoke_timeout: 30
  writable_layer_size: 10G
  image_suffix: cube-envd
  cube_node: []
  registry_http: false
  build_proxy: true
  build_network: default
e2b:
  registry: registry.internal/swe
  cpu: 2
  memory: 4096
  timeout: 3600
  image_source: flat
  e2b_api_version: sdk
  local_config: false
  refresh_config: false
  skip_cache: false
  preconfigured_image: false
  build_proxy: true
  build_network: default
```

| Builder | Runtime | Template source |
| --- | --- | --- |
| aenv / aenv-go | aenv or aenv-go | Scenario `traces/image-map.json` |
| e2b | e2b | Same file, with logical names as E2B aliases |
| cubesandbox | cubesandbox | Check coverage and copy the absolute output path into `replay.template_manifest`. Remove this override when switching providers. |

### Recovery and troubleshooting

Exit codes are 0 for success, 1 for configuration or execution failures, 2 for usage errors and 130 for interruption. See `images/logs/<provider>/<arch>/failures.json` for details. Retry commands group templates by failed phase and preserve explicit registry, provider, path and concurrency options. They omit `--force` and do not copy environment variables. Check your environment and `build.yaml` before retrying. Successful retries clear resolved entries while keeping other templates and unselected phases. Check the redacted subprocess output at the end of the failure log.

| Symptom | Action |
| --- | --- |
| Registry push or backend pull fails | Check credentials, certificates, proxy bypass rules and routes from both ends. For local testing on a trusted isolated host, run `docker run -d -p 5000:5000 --name registry registry:2`. Replace loopback addresses for remote builders. |
| CubeSandbox mapping provenance mismatch | The companion `.meta.json` must match provider, scenario, architecture and CubeMaster URL. For missing or mismatched metadata, use a fresh `--mapping-out` and run `--phase cube` for the entire scenario. Keep IDs from unknown deployments separate. |
| CubeSandbox interruption or configuration change | Keep `job.json` and repeat `--phase cube` with the original options. If job history expires, a saved READY template must pass a live identity and readiness check. Verify any changed request settings or published digest before using `--force` to submit a new job. Mapping repair alone needs no forced rebuild. |
| E2B replay reports `unexpected keyword argument 'env'` | The current runtime passes nonempty `replay.env` as `env`. E2B SDK 2.46.0 expects `envs` in `commands.run`. For workloads that need no additional variables, verify with `exec_only` and `replay.env: {}`. For other workloads use a compatible runtime and record those results separately. Rebuilding the template cannot fix the argument mismatch. |
| Replay exits with code 0 and reports `No sandboxes ready` | No replay ran. Check service endpoints, credential configuration and sandbox creation logs. Verify that the launcher resolved any environment variable placeholders. For acceptance, check ready sandboxes, completed trajectories, executed steps and cleanup, then compare each step's exit code with the baseline. |
| E2B missing image or platform mismatch | `--image-source registry` requires tag and push, flat requires flatten, and e2bready requires flatten and prebake. Use `--phase pull,flatten,prebake,e2b --image-source e2bready` for a full prebake. Running only e2b requires an existing matching platform. For a changed tag use `--refresh-config --force` with the image generation phases. |
| Self-hosted E2B v2 times out resuming additional layers | For an already provisioned image only, use `--e2b-api-version v2 --image-source remote --preconfigured-image --phase e2b`. The registry source is also supported. This opt-in mode skips ENV, profile, WORKDIR and USER steps. Verify that the image or replay configuration supplies the required environment. |
| AENV reuses a name across architectures | Ready templates are reused by name. Verify the target platform and resolve conflicts in AENV. OSWorld selects the replay pool by controller architecture, so mismatched architectures can change coordinates. |

#### Registries and build logs

Docker 25 may report `no such manifest` after a successful push to a plain HTTP registry. In secure mode, this message triggers an HTTPS check of `/v2/` on explicitly named registries. The check sends no Docker credentials and follows no redirects. A 200 or 401 allows the missing-tag path to proceed. Other responses, timeouts and certificate errors stop the check for that template. Verify the protocol, Python CA trust and `NO_PROXY` before retrying. Add `--registry-http` only for a trusted plain HTTP registry.

When pull and push addresses differ, a 120-second `docker manifest inspect` timeout triggers verification using the other address. Verification fails if both are unreachable.

If a CubeSandbox Docker build fails and APT printed an `E:` diagnostic, the terminal and `failures.json` show the first redacted APT error. The case log keeps the full redacted output.

#### CubeSandbox jobs and mappings

CubeSandbox writes `request.json` before submitting a job. If `job.json` is missing or the request IDs differ, check `requestID` with CubeMaster. Restore the matching job record before retrying `--phase cube`. Only pass `--force` when a new job is intended, as it can duplicate distribution.

Mapping metadata tracks each replay's logical template and actual ID. Partial builds discard stale IDs for reassigned replays. Check coverage and build missing templates before replay. Upgrade legacy mappings with `--phase cube` without a template filter or choose a fresh `--mapping-out`. Check the server before resubmitting a damaged job record.

When upgrading a nonempty CubeSandbox mapping without `bindings`, any missing or invalid template ID or failed case stops publication with exit code 1. Both old files remain intact. Correct the failure and repeat the full cube phase. Each file is replaced separately. If metadata replacement fails, the builder rolls back the map. After a host crash, verify coverage and both files before replay.

#### E2B status and image provenance

Set `E2B_API_URL` and `E2B_API_KEY` before using `--e2b-api-version v2 --status`. Missing configuration stops the command before any local marker or image lookup.

To use the original image directly, run `template-builder --scenario swe-bench --provider e2b --phase e2b --image-source remote` without a push prefix. Derived images, tag and push require a registry. E2B v2 treats 404 and 410 as a missing build for that template. Authentication failures stop the query. Service errors and identity mismatches fail the affected template without resubmitting. Restore the service or the saved record before retrying. New marker checksums detect accidental edits and cannot authenticate the records.

`--image-source remote --check-config` checks direct builds by default. Explicit `--phase flatten` still requires a push prefix. E2B v2 ignores trailing slashes on saved endpoints while preserving the gateway path. It checks any local identity checksum before querying the server.

E2B pins the platform manifest digest for builds. `--status` uses the same checks. If a registry truncates a response or returns an invalid HTTP status line during manifest verification, the command reports `unverified` for that template, checks the remaining templates and exits with code 1. The source registry must be reachable by default. With `--local-config`, first verify the local source image. Publishing images and verifying published results require Docker.

E2B stores the source, configuration digest, conversion settings and published digest for `flat` and `e2bready` in `images/state/e2b/<arch>/images/<kind>/<template>.json`. When splitting stages across hosts, transfer the corresponding trusted records and keep the publisher prefix, architecture and conversion settings consistent. If an old image lacks a record or its digest changes, verify both repositories and use `--template <template> --phase pull,flatten,e2b --refresh-config --force` with the original options. For `--image-source e2bready` use `--phase pull,flatten,prebake,e2b`. Running `--phase e2b --force` alone still checks provenance.

#### Green zone verification

In the green zone, keep one current deployment per backend. Record the deployed commit, image digests, SDK version and node architecture. For each scenario and architecture, record the dry run, full build from source, repeat build, sandbox creation and short replay. Record prepared-image runs separately. Test stock E2B in `exec_only` mode with `config/common/replay-exec-only.yaml` and `--scenario <scenario>`. Keep results obtained with separate runtime patches outside build acceptance.

### Legacy migration

| Legacy usage | Current usage |
| --- | --- |
| Scenario build-template.py or build_template.py | `template-builder --scenario <scenario>`. Legacy `--name` filters manifest entries and cannot rename templates. Use `--image` to override one selected image. |
| download-images.sh | `--provider aenv --phase pull --force`. WebArena also runs `pull-sites.sh`. See the scenario guide for the optional browser probe. |
| --json-out / --template-timeout | Prefer `--mapping-out` / `--timeout`. Hidden aliases remain available. Supply one flag per pair. The old timeout alias applies only to CubeSandbox. |
| --selftest / --build-one | Run `python -m pytest src/template_builder/tests`. E2B invokes the single-template child internally. |
| --provider, --arch, --registry, --template, --jobs, --phase, --force, --list, --dry-run, --cpu, --memory, --timeout | Names unchanged. Use CPU cores, MiB and seconds. |
| CubeSandbox --build-dir, --envd-image, --build-network, --build-proxy, --cube-url, --cube-node, --registry-http, --image-suffix, --writable-layer-size, --http-timeout, --poll-interval, --smoke-timeout | Names unchanged. Replace hyphens with underscores in YAML. |
| E2B --image-source, --skip-cache, --log-dir, --refresh-config, --status, --inspect, --check-config | Names unchanged. Boolean options support explicit overrides such as `--no-skip-cache`. Logs, cache and state are scoped by scenario and architecture. A failed readiness check exits with 1. |

## Next

- replay modes, ratio configuration, trajectory format, observability sheets: [bench-core usage §8](bench-core-usage.md#8-replay-workflow)
- oversubscription sweeps: [oversub-bench usage](oversub-bench-usage.md)
