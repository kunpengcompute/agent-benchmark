# WebArena scenario (E2E Bench)

[中文版](README-zh.md)

Full-trajectory replay of 28 WebArena browser-agent tasks against a real GitLab + Magento site pair. Part of [E2E Bench](../../docs/guide/e2e-bench.md); this page is the concrete runbook.

## 1. Workload

| Item | Value |
|---|---|
| Trajectories | 28 (`traces/replays/*.replay.json`) |
| Steps | 410 (each trajectory starts with 4 login steps) |
| Template | `browser-webarena` (shared by all 28) |
| Sites | GitLab `:8023`, Magento `:7770` |
| Success | `exit_code == 0 and not timed_out` |

15 of the 410 steps are intentional no-ops: 11 are terminal steps where the agent outputs a final answer (empty action, `is_done: true` in the source history), and 4 are coordinate / index interactions with no semantic selector (kept as bash comment no-ops). Both count as success, exit code 0.

## 2. Dataset files

```text
traces/
├── dataset.yaml       # glob: *.replay.json
├── image-map.json     # all 28 trajectories -> browser-webarena
└── replays/           # the 28 *.replay.json trajectories
```

Actions record the sites as the placeholders `http://127.0.0.1:8023` and `http://127.0.0.1:7770`. At load time the host is replaced with `replay.target_host`; ports and paths stay as recorded.

## 3. Images and templates

```bash
bash artifacts/webarena/images/pull-sites.sh
# 1) Start the site pair (public registry images, pinned to the validated digest)
docker run -d --name webarena-gitlab -p 8023:8023 -e SITE_HOST=<site-ip> \
  swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/webarena-gitlab@sha256:912abe82fa746e88e42bf36f0a23b5a9810db302ed8898f7d52c857744810a10
docker run -d --name webarena-verified-shopping -p 7770:80 -e SITE_HOST=<site-ip> \
  swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/webarena-verified-shopping@sha256:75b7e9b55d003e779e36804c0762031a454373f7e90cea4518eae22a24d94155

# 2) Pull and build the browser template (dual-arch: x86_64 / arm64)
template-builder --scenario webarena --provider aenv --list
template-builder --scenario webarena --provider aenv
```

Scenario `traces/image-map.json` determines logical template names. The provider’s `template` is a fallback when no mapping is available. For testing on a trusted isolated host, start a registry with `docker run -d -p 5000:5000 --name registry registry:2`. If a push fails, check permissions, certificates and proxy bypass settings. Verify pull access from the backend.

Configure Docker, AENV and a writable registry first. Set `--arch` to the backend architecture. [Switch to CubeSandbox or E2B](../../docs/guide/e2e-bench.md)

| Legacy script | Replacement |
|---|---|
| `build-template.py` | `template-builder --scenario webarena --provider aenv` |
| `download-images.sh` | `template-builder --scenario webarena --provider aenv --phase pull --force` |

Pull sites separately with `pull-sites.sh`. Browser builds now push via `127.0.0.1:5000/webarena`. Replace `--name` with `--template`. Keep `--image`. Optionally run `agent-browser --version` inside the image.

Defaults are `--template browser-webarena`, `--cpu 2`, `--memory 4096`, `--timeout 1800`; override the image with `--image`. The image ships agent-browser 0.43.0 plus a hardening shim: CDP cold-start retry, SPA element retry, `ERR_ABORTED` retry, exit-code normalization (0.43.0 returns 2 on success), and `AGENT_BROWSER_PROFILE` session persistence. The site images are dual-arch manifest lists (arm64 + amd64) pinned by digest to the build validated by the replay smoke; re-validate before bumping the digests (`:latest` tracks upstream and may drift). For a split deployment point `REPLAY_TARGET_HOST` at the site machine.

## 4. Config

Mode → config for this scenario:

- `lifecycle` → `config/common/replay.yaml` + `--scenario webarena`
- `exec_ephemeral` (ephemeral) → `config/common/webarena-replay.yaml`

`config/common/webarena-replay.yaml` sets `replay.scenario: webarena`, `template: browser-webarena`, `mode: exec_ephemeral`, `multiplier: 2`, `action_timeout: 800`, `create_batch.interval_sec: 0.2`, `target_host: null`, `site_preflight: true`.

## 5. Run

```bash
# Unified entry: oversub-bench --sweep-config
# lifecycle — base config config/common/replay.yaml, dataset selected with --scenario webarena
REPLAY_TARGET_HOST=<site-ip> oversub-bench \
  --sweep-config config/oversub/lifecycle-1to6.yaml \
  --scenario webarena

# ephemeral — shared exec_ephemeral profile pointed at the WebArena base config + dataset
REPLAY_TARGET_HOST=<site-ip> oversub-bench \
  --sweep-config config/oversub/exec-ephemeral-1to3.yaml \
  --config config/common/webarena-replay.yaml \
  --scenario webarena

# Override sweep knobs on the CLI (CLI flags beat the sweep config)
REPLAY_TARGET_HOST=<site-ip> oversub-bench \
  --sweep-config config/oversub/exec-ephemeral-1to3.yaml \
  --config config/common/webarena-replay.yaml \
  --scenario webarena --ratios 1,2 --test-duration 3600

# Optional: single-run smoke / per-trajectory validation (bench-core direct)
REPLAY_TARGET_HOST=<site-ip> bench-core --provider aenv-go --config config/common/webarena-replay.yaml -n 8
REPLAY_TARGET_HOST=<site-ip> bench-core --provider aenv-go --config config/common/webarena-replay.yaml -n 28   # with replay.multiplier: 1
```

The standard 1:1 oversubscription baseline is **384 sandboxes** (1.5 TiB host / 4 GiB per sandbox). `config/common/webarena-replay.yaml` declares `total_count: 384`; the shared sweep profile pins `running_concurrency: 384` as the ratio basis, so `total_count = k × 384` for ratio k and the 384 slots replay the 28-task pool. `create_batch.interval_sec: 0.2` (5 creates/s) ramps the fleet in ~77 s.

`target_host` must be a bare IP or hostname — no port, no path. With the default `multiplier: 2`, each slot runs two trajectories, so `-n 14` covers only about 15 of 28; use `multiplier: 1` for full per-trajectory coverage. `site_preflight: true` probes `:8023` and `:7770` before creating any sandbox; set it to `false` when the sites are reachable from inside sandboxes but not from the AENV host.

## 6. Verification and gotchas

- Reference result: 28 trajectories / 410 steps, 100% pass, 14-way parallel at `delay_scale: 1.0`.
- Site startup: GitLab 30–60 s, Magento 60–90 s. GitLab credentials are `root` / `password`; `file-max` / `env-ctrl` warnings during startup are noise.
- Same-host deployment: AENV blocks sandbox egress to the host IP by default. Allow the site ports:
  `iptables -I INPUT -s 10.11.0.0/16 -i aenv-+ -p tcp -m multiport --dports 8023,7770 -j ACCEPT` (also `veth-+`). Separate-host deployment does not need it.
- A system HTTP proxy on the client needs `NO_PROXY=<aenv-host>` for the e2b SDK API traffic; the site preflight connects directly.
- Magento fixes its DB `base_url` at startup and self-heals every 5 minutes. If the homepage still redirects to an old IP, clear `/var/www/magento2/var/cache`.
- When baking the shim into an image from a Windows checkout, use the LF version (`git cat-file blob`); a CRLF shebang makes every step return 127.