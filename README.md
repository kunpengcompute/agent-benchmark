# agent-benchmark

Agent 负载压测套件：同一份压力配置通过 `--provider` 在 fake / docker / e2b / AgentENV（aenv、aenv-go）/ sandboxsched / cubesandbox 之间切换，采集沙箱创建与执行耗时、主机资源指标。

| 目录 | 内容 |
| --- | --- |
| `src/` | `bench-core`（基准引擎(benchmark engine)）+ `oversub-bench`（超分扫描驱动） |
| `artifacts/` | SWE-bench / WebArena / OSWorld 三套 E2E 负载：轨迹、镜像脚本、场景 runbook |
| `docs/guide/` | 使用指南（中英文） |
| `agent_replay/` | 早期回放实现，保留仅供参考，后续 deprecate |

## 两种测量方式

两套负载回答不同的问题，**不要混着用**：

| 维度 | E2E Bench | MicroBench |
| --- | --- | --- |
| 输入 | SWE-bench / WebArena / OSWorld 的真实基准轨迹 | 把复杂 Agent 任务降维后的原子链路 |
| 保留 | 真实任务分布、长尾 I/O、网络往返、大模型等待、沙箱全生命周期（拉起 / 销毁） | 只保留 CPU / 内存最重的核心链路，剔除长尾 I/O 与网络噪声 |
| 回答 | 一台宿主机能撑多少沙箱、生命周期开销多大、超卖下如何退化 | 单沙箱核心链路吃多少 CPU / 内存、密度能到多少 |
| 入口 | [E2E Bench 指南](docs/guide/e2e-bench-zh.md) | [MicroBench 指南](docs/guide/micro-bench-zh.md) |

## 安装

需要 Python 3.11+。

```bash
cd agent-benchmark
python3 -m venv venv
source venv/bin/activate
pip install -e .
```

`pip install -e .` 会装核心依赖（含 `e2b`，故意 pin 在 `2.46.0`：AENV 服务端对齐 2.46.x 的 E2B-compatible API，2.47+ 改请求形状会导致所有创建失败）。其余后端 SDK 按需安装：

```bash
pip install docker                  # --provider docker
pip install -e ".[sandboxsched]"    # --provider sandboxsched
pip install -e ".[cubesandbox]"     # --provider cubesandbox
pip install -e ".[agentsandbox]"    # --provider agentsandbox
```

`--provider fake` 不需要任何 SDK。`aenv-go` 不需要额外 SDK，`pip install -e .` 会自动构建 Go worker（需要 Go 1.22+，见 [go-client/README.md](go-client/README.md)）。

## 快速开始

```bash
pip install -e .

# 1) 冒烟：内存假后端，不连任何服务，几秒钟
bench-core --provider fake --config config/common/browser.yaml --create-only -n 1

# 2) 检查 SWE-bench，预演不会访问后端
template-builder --list
template-builder --scenario swe-bench --dry-run

# 3) 先登录 AENV CLI，确认 Docker 可用、仓库可写且后端能拉取
template-builder --scenario swe-bench --jobs 4

# 4) 确认构建成功，按下文配置 aenv 后回放
bench-core --provider aenv --config config/common/replay-ephemeral.yaml --scenario swe-bench -n 8 --test-duration 600
```

第 4 步的 `aenv:` 块要改三处：

- `template` 在场景模式下仅作兜底，模板名由 image-map.json 决定；
- `env.E2B_ACCESS_TOKEN` / `env.E2B_API_KEY` 贴密钥（保留 `your_*_here` 占位符则回落 `~/.e2b/config.json`）；
- `env.E2B_API_URL` / `env.E2B_SANDBOX_URL` 指向服务端。

`-n 8` 必须加：replay 配置默认声明 384 个沙箱，不加会按 384 个去申请。第一次只验连通性时，把 `replay.delay_scale` 临时改成 `0.02`（几十秒就能看到结果），出真实数字前还原 `1.0`。

## E2E Bench：完整轨迹回放

场景由 `--scenario`（CLI 优先）或 `replay.scenario` 选择，解析到 `artifacts/<scenario>/traces/`。每个场景的完整步骤见对应 runbook：

| 场景 | 负载 | 规模 | 配置 | 统一入口（oversub-bench --sweep-config） | Runbook |
| --- | --- | --- | --- | --- | --- |
| `swe-bench` | 代码 Agent 任务 | 55 条 | lifecycle `replay.yaml` / ephemeral `replay-ephemeral.yaml` | `oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml`（lifecycle 用 `lifecycle-1to6.yaml`） | [swe-bench](artifacts/swe-bench/README-zh.md) |
| `webarena` | GitLab + Magento 浏览器任务 | 28 条 / 410 步 | `config/common/webarena-replay.yaml` | `REPLAY_TARGET_HOST=<站点IP> oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml --config config/common/webarena-replay.yaml --scenario webarena` | [webarena](artifacts/webarena/README-zh.md) |
| `osworld` | 桌面 GUI 任务 | 18 条 / 每条 342 步 | 共享 profile + `--scenario osworld` | `oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml --scenario osworld` | [osworld](artifacts/osworld/README-zh.md) |

## 构建场景模板

使用 AENV、CubeSandbox 或 E2B 回放前，先为目标后端构建模板。fake 和 docker 可跳过这一步。AENV 需要已登录的 CLI 和可写、后端可达的镜像仓库。

```bash
template-builder --scenario osworld --dry-run
template-builder --scenario osworld
template-builder --scenario webarena
bash artifacts/webarena/images/pull-sites.sh
```

| 目标后端 | 构建示例 | 前置条件与回放映射 |
| --- | --- | --- |
| AgentENV | `template-builder --scenario osworld --provider aenv` | 已登录 AENV，后端能访问仓库。使用场景 image-map.json。 |
| CubeSandbox | `template-builder --scenario webarena --provider cubesandbox --registry registry.internal/web` | 配置 CUBE_MASTER_URL，检查覆盖率，在独立回放配置中使用生成的 template_manifest 绝对路径。 |
| E2B | `template-builder --scenario swe-bench --provider e2b --registry registry.internal/swe` | 配置 E2B_API_URL 和 E2B_API_KEY，逻辑模板名映射到后端别名。 |

以上命令的场景可以互换。三个场景的旧构建入口改用 `template-builder --scenario <场景>`，旧下载入口追加 `--phase pull --force`，WebArena 另执行 `pull-sites.sh`。场景的 `traces/image-map.json` 决定逻辑模板名，后端配置中的 template 仅在没有映射时兜底。

在受信任的隔离环境中，可用 `docker run -d -p 5000:5000 --name registry registry:2` 启动本地仓库。推送失败时检查权限、证书和代理直连规则。跨主机部署请配置后端能访问的拉取前缀。

默认使用 AENV。切换后端、检查配置和恢复构建的步骤见[场景模板指南](docs/guide/e2e-bench-zh.md#场景模板构建template-builder)。

WebArena 另外需要先起两个站点容器：

```bash
docker run -d --name webarena-gitlab -p 8023:8023 -e SITE_HOST=<站点IP> \
  swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/webarena-gitlab@sha256:912abe82fa746e88e42bf36f0a23b5a9810db302ed8898f7d52c857744810a10
docker run -d --name webarena-verified-shopping -p 7770:80 -e SITE_HOST=<站点IP> \
  swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/webarena-verified-shopping@sha256:75b7e9b55d003e779e36804c0762031a454373f7e90cea4518eae22a24d94155
```

轨迹里记的是 `http://127.0.0.1:{8023,7770}` 占位，回放时用 `REPLAY_TARGET_HOST=<站点IP>` 或 `replay.target_host` 替换；`site_preflight` 会在创建沙箱前检查两个端口。完整机制见 [E2E Bench 指南](docs/guide/e2e-bench-zh.md)。

## MicroBench：原子化任务链路

复杂 Agent 任务降维后的原子链路，用于 CPU / 内存密度测试：

| 族 | 核心链路 | 配置 | 一条命令 |
| --- | --- | --- | --- |
| coding | find → read → edit → verify → `git diff`（verify 是瞬时编译 / 转译 / import 峰值） | `coding-ts.yaml` / `coding-go.yaml` / `coding-python.yaml` | `bench-core --provider aenv --config config/common/coding-go.yaml -n 10` |
| document | PDF / XLSX 单条固定成功路径（read / write / exec） | `pdf_bench.yaml` / `xlsx_bench.yaml` | `bench-core --provider aenv --config config/common/pdf_bench.yaml -n 10` |
| browser | snapshot → DOM 解析 → click → screenshot | `browser.yaml` / `docker-browser.yaml` | `bench-core --provider aenv --config config/common/browser.yaml -n 10` |

MicroBench 不走 `replay` 工作流：没有轨迹池、没有模板清单，也不做超分扫描。细节见 [MicroBench 指南](docs/guide/micro-bench-zh.md)。

## 超分扫描

只作用于 E2E replay：按超分比自动跑一组 trial，输出退化曲线。1:1 基线是 384 个槽位（N），`ratios` 是 k，每个 trial 的 `total_count = k × 384`。

```bash
oversub-bench --provider aenv --sweep-config config/oversub/exec-ephemeral-1to3.yaml
```

sweep 配置里改 `ratios` 调超分比，改 `test_duration` 调每轮时间窗（真实曲线至少 2 小时）。先加 `--dry-run` 可以只看它生成什么、不创建沙箱。WebArena 用共享扫描配置加 `--config config/common/webarena-replay.yaml --scenario webarena`。五步说明见 [oversub-bench 指南 §1.1](docs/guide/oversub-bench-usage-zh.md)。

## bench-core

- **后端**：`fake`（内存，无 SDK）、`docker`、`e2b`、`aenv`（e2b SDK 打 AENV 服务端，带 pause/resume）、`aenv-go`（同一服务端，改走常驻 Go worker 客户端）、`sandboxsched`（OpenSandbox + E2B Firecracker 运行时）、`cubesandbox`、`agentsandbox`（kubernetes-sigs/agent-sandbox 的 Sandbox CRD，走 kubernetes client + pod-exec，exec-only + 临时模式）。切后端只换 `--provider`，配置的共享段不变。
- **工作流**：browser、coding、document，以及轨迹回放 `replay`（`exec_only` / `lifecycle` / `exec_ephemeral`）。
- **阶段阶梯**：`--create-only` / `--detect` 都会留下运行中的沙箱，收尾用 `--cleanup`。从 `fake` → `docker` → `e2b` / `aenv` 逐级验证，比一上来就连生产后端省时间。
- **主机资源采集**由内置的 `vm-monitor` 承担（随 `pip install -e .` 注册）；二进制缺失时跳过主机采集，任务级指标照常产出。

## 文档

| 文档 | 内容 |
| --- | --- |
| [E2E Bench 指南（中文）](docs/guide/e2e-bench-zh.md) / [EN](docs/guide/e2e-bench.md) | 真实基准回放：场景机制、三场景对照、自定义数据 |
| [MicroBench 指南（中文）](docs/guide/micro-bench-zh.md) / [EN](docs/guide/micro-bench.md) | 原子化链路：coding / document / browser 三族 |
| [bench-core 使用指南（中文）](docs/guide/bench-core-usage-zh.md) / [EN](docs/guide/bench-core-usage.md) | 安装、CLI、配置、后端、replay 模式、报告字段 |
| [oversub-bench 使用指南（中文）](docs/guide/oversub-bench-usage-zh.md) / [EN](docs/guide/oversub-bench-usage.md) | 五步上手、sweep 配置、读结果、故障排查 |
| [vm-monitor 使用指南（中文）](docs/guide/vm-monitor-usage-zh.md) / [EN](docs/guide/vm-monitor-usage.md) | 宿主机资源采集 CLI、`.env` 工具路径、采集模式 |
| [Metrics Reference](docs/dev/metrics-reference.md) | 引擎与 vm_monitor 指标定义、`/proc`+`/sys` 采集来源与公式 |

场景 runbook：[SWE-bench](artifacts/swe-bench/README-zh.md) / [WebArena](artifacts/webarena/README-zh.md) / [OSWorld](artifacts/osworld/README-zh.md)（各含英文版）。

## 开发

```bash
python -m pytest src/bench_core/tests src/env_provider/tests   # 引擎与 provider
python -m pytest                                               # 全量
ruff check src config && ruff format --check src config
```