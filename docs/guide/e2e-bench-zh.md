# E2E Bench：真实 Agent 负载的完整轨迹回放

[English](e2e-bench.md)

> 第一次用先看仓库 [README](../../README.md) 的安装与一条命令冒烟。

E2E Bench 把 **SWE-bench、WebArena、OSWorld 等公开基准里的真实 Agent 轨迹**逐步回放进沙箱。它不把任务拆碎，而是保留录制时的形态：真实任务分布、每步思考时间（大模型等待）、长尾 I/O、网络往返，以及沙箱的完整生命周期（拉起 / 销毁、pause / resume、临时建删）。

当问题关于**平台**时用它：一台宿主机能撑多少沙箱、生命周期开销多大、内存超卖下吞吐和延迟如何退化。

另一条测量线是 [MicroBench](micro-bench-zh.md)：去掉长尾、只保留原子化核心链路。

## 测什么

- 固定轨迹池上的端到端吞吐与成功率；
- 创建 / 就绪、销毁耗时，以及 pause / resume 快照开销（lifecycle 模式）；
- 每步 exec 延迟与思考时间等待；
- 宿主机 CPU / 内存 / NUMA 压力（`vm-monitor`）；
- 超分退化曲线（`oversub-bench`）。

## 场景机制

`artifacts/` 按场景一个目录：

```text
artifacts/<scenario>/
├── traces/                    # dataset.yaml、image-map.json、replays/ 等
├── images/                    # 镜像清单 + 下载 / 构建脚本
└── README.md / README-zh.md   # 该场景的完整 runbook
```

选择优先级：`--scenario <name>`（CLI）> `replay.scenario`（YAML）> 默认 `swe-bench`。

YAML 里没写 `replay.trajectory_dir` 时，内核这样解析：

- `replay.trajectory_dir` → `artifacts/<scenario>/traces/replays`（或 `dataset.yaml` 指定的架构池）；
- `replay.template_manifest` → `artifacts/<scenario>/traces/image-map.json`；
- `replay.trajectory_glob` → `dataset.yaml` 里的 `glob`。

显式写了 `replay.trajectory_dir` 就完全绕过场景（自定义 pool 的逃生口）。

`dataset.yaml` 携带 `glob`，可选 `trajectory_dirs`（架构 → 池目录；OSWorld 用 `replays-arm` / `replays-x86`）。`image-map.json` 是轨迹文件名 → 模板名的映射，也是**运行集的唯一来源**：不在映射里的轨迹（或映射到非字符串）会被跳过，不会回落到 provider 默认模板。不配 manifest 则走旧版单模板路径。

AENV 每次 create 需要一个模板：SWE-bench 每条轨迹一个，WebArena 和 OSWorld 共用一个。`fake` / `docker` 不需要模板。

判定口径是 `exit_code == 0 and not timed_out`。回放是真实执行，不是给 Agent 答案打分。

## 三套场景

| 场景 | 负载 | 规模 | 模板 | 配置 | Runbook |
|---|---|---|---|---|---|
| `swe-bench` | 代码 Agent 任务 | 55 条轨迹 | 55 个 `swb-*` | `config/common/replay-ephemeral.yaml` | [swe-bench](../../artifacts/swe-bench/README-zh.md) |
| `webarena` | GitLab + Magento 浏览器任务 | 28 条轨迹 / 410 步 | `browser-webarena` | `config/common/webarena-replay.yaml` | [webarena](../../artifacts/webarena/README-zh.md) |
| `osworld` | 桌面 GUI 任务 | 18 条轨迹 / 每条 342 步 | `osworld` | `replay-ephemeral.yaml` + `--scenario osworld` | [osworld](../../artifacts/osworld/README-zh.md) |

每个场景一条命令：

```bash
# SWE-bench
bench-core --provider aenv --config config/common/replay-ephemeral.yaml -n 8

# WebArena（站点需可达，详见 runbook）
REPLAY_TARGET_HOST=<站点IP> bench-core --provider aenv --config config/common/webarena-replay.yaml -n 8

# OSWorld
bench-core --provider aenv --config config/common/replay-ephemeral.yaml --scenario osworld -n 18
```

## 换成自己的数据

两种方式：

1. 新建 `artifacts/<name>/traces/{dataset.yaml, image-map.json, replays/}`，用 `--scenario <name>`；
2. 显式写 `replay.trajectory_dir`（可选 `replay.template_manifest`）。

轨迹 JSON 形如 `{instance_id, environment, trajectory: [{action, delay_time}, ...]}`，在首个 `submit` / `finish` / `done` 处截断。其他格式（例如 sweagent 原始轨迹）先转成 `.replay.json`。

## 继续看

- replay 三种 mode、ratio 配置、轨迹格式、可观测性表字段：[bench-core 使用指南 §8](bench-core-usage-zh.md#8-replay-工作流)
- 超分扫描：[oversub-bench 使用指南](oversub-bench-usage-zh.md)

## 场景模板构建（template-builder）

在仓库根目录执行以下五步。先登录 AENV，确保 Docker 可以推送镜像，且后端能从同一仓库拉取。预演只读本地文件，缺少工具时显示警告。安装 wheel 后在仓库外使用 `--artifacts-root` 或设置 `AGENT_BENCH_ARTIFACTS_ROOT`，后者也供 bench-core 使用。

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

括号内阶段默认跳过。用 `--phase pull,tag` 选择阶段，按表中顺序执行。`--jobs` 控制每个阶段内的并发数。CLI 覆盖 `images/build.yaml` 中对应后端的配置，再回退到默认值。aenv-go 共用 aenv 块。SWE-bench 的 cpu 和 memory 为 null，默认省略。CPU 按核计。AENV 默认走本地 5000 端口，跨架构时需先清理同名模板，`--force` 仍会复用 ready 模板。OSWorld 运行主机和目标架构应一致。

CubeSandbox 和 E2B 都需提供 `--registry`。CubeMaster 地址由 `--cube-url` 或 `CUBE_MASTER_URL` 指定，密钥通过 `CUBE_API_KEY` 传入。若后端通过另一个地址访问同一仓库，可用 `--cube-registry` 指定完整拉取前缀。HTTP 仓库需显式加 `--registry-http`。中断后重跑 `--phase cube` 恢复 job，`--force` 新建任务。检查覆盖率后将实际输出的绝对路径写入运行配置。仅显式设置 trajectory_dir 才会跳过场景选池。

```yaml
replay:
  template_manifest: /opt/agent-benchmark/artifacts/osworld/images/template-manifests/cubesandbox-arm64.json
```

E2B 通过环境变量 `E2B_API_URL`、`E2B_API_KEY` 连接。用 `--check-config` 检查连接，`--inspect` 检查镜像配置，`--status` 检查模板。旧版自托管服务可选 `--e2b-api-version v2`，按本地记录的构建 ID 查询状态。仅本地可见的镜像使用 `--local-config`。同标签镜像更新后使用 `--refresh-config --force`。构建缓存和日志可能包含镜像环境变量，请限制目录访问。

新增场景时，在 `artifacts/<scenario>/` 下准备 `traces/dataset.yaml`、轨迹池和 `traces/image-map.json`（文件名到模板名），再写 `images/manifest.csv`，列为 `template,image_arm64,image_x86`。SWE-bench 保留旧列 `instance_id,replay_file,image_arm64,image_x86`。用两个架构的 `--list` 检查全部轨迹和标签。模板集合必须一致。`--template` 用于筛选，不能用 `--name` 重命名。新增后端需在 `src/template_builder/providers/` 实现阶段处理函数和选项校验，注册到 REGISTRY，并补充预演和失败测试。

退出码 0 表示成功，1 表示配置或执行失败，2 表示用法错误，130 表示中断。失败详情见 `images/logs/<provider>/<arch>/failures.json`。按提示重跑失败阶段时保留原有仓库和后端参数。

### 受限网络下构建

将本机、内网 API、Harbor 与内部域名加入直连列表。以下地址仅为示例。

```bash
export NO_PROXY=localhost,127.0.0.1,::1,cube.internal,e2b.internal,harbor.internal,.internal
export no_proxy="$NO_PROXY"
AGENT_BENCHMARK_SKIP_GO_BUILD=1 python -m pip install --no-index --find-links /opt/wheels --no-build-isolation -e .
```

提前准备构建依赖及离线 wheel。跳过 Go 构建后，运行 aenv-go 压测需另备 worker。离线 Go 探活可设置 `GOTOOLCHAIN=local GOPROXY=off`。预演无需连接后端，未配置的地址仅显示为占位符。

分别配置客户端、Docker 守护进程和构建容器的网络。仅通过环境变量传入代理和 API 密钥。CubeSandbox 镜像构建和 E2B 本地 prebake 默认转发大小写代理变量，回环代理会启用主机网络，主机名从本机解析。使用 `--no-build-proxy` 禁止工具转发，或用 `--build-network none` 关闭构建步骤的网络。Docker 客户端自身的代理需另行检查。远端构建服务需要独立配置。

使用 `--apt-mirror http://mirror.internal/ubuntu` 指向匹配发行版及架构的 HTTP(S) 源。默认使用临时源列表，仅选取 Ubuntu 或 Debian 官方传统源及对应的发行版 .sources 文件，跳过独立第三方源。使用 `--registry` 指定推送前缀，`--pull-registry` 指定后端可访问同一镜像的前缀，后者与 `--cube-registry` 互斥。

### 三种后端的预演

以下示例仅使用示例地址。实建时先将地址换成可达的部署地址，再移除 `--dry-run`。旧下载脚本依赖 Python 3 和 PyYAML。CubeSandbox 旧参数 `--cpu 2000` 表示 2000 毫核，新入口写作 `--cpu 2`。如需单独调整一个模板，请修改清单对应行或新建场景。

```bash
template-builder --scenario swe-bench --provider aenv --dry-run
template-builder --scenario swe-bench --provider cubesandbox --dry-run \
  --registry registry.example.org/swe --cube-url http://cubemaster.example.org:8089
template-builder --scenario swe-bench --provider e2b --dry-run \
  --registry registry.example.org/swe --image-source flat
```
