# MicroBench: atomized agent task chains

[中文版](micro-bench-zh.md)

MicroBench reduces a complex agent task to its hot core and replays only that. It drops long-tail I/O and network noise so the measurement reflects the CPU/memory cost of the operator chain itself, not the variance of the outside world.

Use it for density questions: how much CPU and memory one sandbox's core chain costs, how many chains this host sustains, and where the tail comes from.

The other track is [E2E Bench](e2e-bench.md): full recorded trajectories, including lifecycle, long-tail I/O and LLM wait.

## The three families

| Family | `workflow_type` | Core chain | Configs | What it stresses |
|---|---|---|---|---|
| coding | `coding` | find → read → edit → verify → `git diff`; verify is a transient compile / transpile / import peak | `coding-ts.yaml` (vuejs/core, `npx tsx`, `verify_repeat: 3`), `coding-go.yaml` (gohugoio/hugo, cold `go run`), `coding-python.yaml` (django/django, `python3` import) | N overlapping verify peaks → host memory / CPU |
| document | `document` | one fixed success path of read / write / exec for PDF or XLSX, phase-timed P01–P04 | `pdf_bench.yaml`, `xlsx_bench.yaml` | PDF / XLSX parsing, writing and XLSX recalc |
| browser | `browser` | new tab → page load → snapshot → DOM parse → click → screenshot | `browser.yaml`, `docker-browser.yaml` | browser-chain latency and tail; also usable as a density test |

### What is included / excluded

- **coding**: no resident dev server, no production build, no full test suite. The edit is a real find→replace pair; verification is a fresh process (esbuild for TS, the Go compiler, CPython import), which is the transient memory peak. `git diff` produces the verification artifact.
- **document**: a trace-derived scene recipe replayed against a fresh copy of an in-image seed; helper source is written through `exec` as a base64 heredoc. XLSX recalc is the heavier case, hence its longer default duration.
- **browser**: drives agent-browser through `snapshot` → DOM parse → `click`; scaling the sandbox count turns it into a density test.
- **excluded by design**: recorded think time (`delay_time`), long-tail I/O, network round trips. Those belong to E2E Bench.

## Run

```bash
# Smoke, no backend SDK
bench-core --provider fake --config config/common/coding-ts.yaml --test-duration 10 -n 3

# Real backend
bench-core --provider aenv --config config/common/coding-go.yaml -n 10
bench-core --provider aenv --config config/common/pdf_bench.yaml -n 10
bench-core --provider aenv --config config/common/xlsx_bench.yaml -n 10
bench-core --provider aenv --config config/common/browser.yaml -n 10
```

The shipped configs use `round_robin` (`round_size: 5`); `fixed` is also supported. Sizes differ by case: coding / document default to 10 sandboxes, browser to 100, XLSX runs for 1800 s.

AENV needs the matching template (`openclaw-coding-*` for coding, `openclaw-document-v1` for document, `openclaw-browser-v1` for browser); with `--provider docker` the image must exist locally. `fake` needs neither.

Stage ladder (same for every backend): `--create-only` → `--detect --warmup-only` → `--detect --test-duration 30` → `--cleanup`.

## Readiness

Readiness is provider-transparent and workflow-driven:

- browser: port scan for `:18789` (openclaw-gateway) and `:11436` (llama-server);
- coding: `uname -a` returns non-empty;
- document: `document-bench-validate` exits 0 (a non-zero exit is an image failure, not retried).

## Reports

- per-step phase timings and failure classes in the generated report;
- coding verify success per attempt;
- host CPU / memory / NUMA from `vm-monitor`.

MicroBench does not use the `replay` workflow: there is no trajectory pool, no template manifest and no oversubscription sweep. For those, see [E2E Bench](e2e-bench.md).