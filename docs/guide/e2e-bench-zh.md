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

YAML 里没写 `replay.trajectory_dir` 时，bench-core 引擎这样解析：

- `replay.trajectory_dir` → `artifacts/<scenario>/traces/replays`（或 `dataset.yaml` 指定的架构池）；
- `replay.template_manifest` → `artifacts/<scenario>/traces/image-map.json`；
- `replay.trajectory_glob` → `dataset.yaml` 里的 `glob`。

显式写了 `replay.trajectory_dir` 只覆盖池指针（自定义 pool 的逃生口）；场景的录制条件（workdir / bootstrap）在数据集元数据可读时仍会生效。自定义轨迹不使用该场景的 workdir 布局时，把 `replay.workdir` 设为 `"/"` 即可同时跳过数据集的 bootstrap / 实体目录默认值（`workdir_bootstrap_steps: 0` 同理）。

`dataset.yaml` 携带 `glob`，可选 `trajectory_dirs`（架构 → 池目录；OSWorld 用 `replays-arm` / `replays-x86`），以及可选的 `replay:` 场景专属录制条件参数（swe-bench 在此声明 `/testbed` 工作目录、workdir bootstrap 与硬链接 bootstrap；键集合受限，数据集无法改动共享的 mode/profile 设置）。场景参数位于配置之下：配置里显式给出的值始终优先。`image-map.json` 是轨迹文件名 → 模板名的映射，也是**运行集的唯一来源**：不在映射里的轨迹（或映射到非字符串）会被跳过，不会回落到 provider 默认模板。不配 manifest 则走旧版单模板路径。

AENV 每次 create 需要一个模板：SWE-bench 每条轨迹一个，WebArena 和 OSWorld 共用一个。`fake` / `docker` 不需要模板。

判定口径是 `exit_code == 0 and not timed_out`。回放是真实执行，不是给 Agent 答案打分。

## 三套场景

| 场景 | 负载 | 规模 | 模板 | 配置 | Runbook |
|---|---|---|---|---|---|
| `swe-bench` | 代码 Agent 任务 | 55 条轨迹 | 55 个 `swb-*` | lifecycle: `config/common/replay.yaml`；ephemeral: `config/common/replay-ephemeral.yaml` | [swe-bench](../../artifacts/swe-bench/README-zh.md) |
| `webarena` | GitLab + Magento 浏览器任务 | 28 条轨迹 / 410 步 | `browser-webarena` | ephemeral: `config/common/webarena-replay.yaml` | [webarena](../../artifacts/webarena/README-zh.md) |
| `osworld` | 桌面 GUI 任务 | 18 条轨迹 / 每条 342 步 | `osworld` | 共享 profile + `--scenario osworld` | [osworld](../../artifacts/osworld/README-zh.md) |

每个场景统一从 `oversub-bench --sweep-config` 入口：

```bash
# SWE-bench（ephemeral / lifecycle）
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml
oversub-bench --sweep-config config/oversub/lifecycle-1to6.yaml

# WebArena（站点需可达，详见 runbook）
REPLAY_TARGET_HOST=<站点IP> oversub-bench \
  --sweep-config config/oversub/exec-ephemeral-1to3.yaml \
  --config config/common/webarena-replay.yaml --scenario webarena

# OSWorld
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml --scenario osworld
oversub-bench --sweep-config config/oversub/lifecycle-1to6.yaml --scenario osworld
```

## 换成自己的数据

两种方式：

1. 新建 `artifacts/<name>/traces/{dataset.yaml, image-map.json, replays/}`，用 `--scenario <name>`；
2. 显式写 `replay.trajectory_dir`（可选 `replay.template_manifest`）。

轨迹 JSON 形如 `{instance_id, environment, trajectory: [{action, delay_time}, ...]}`，在首个 `submit` / `finish` / `done` 处截断。其他格式（例如 sweagent 原始轨迹）先转成 `.replay.json`。

## 继续看

- replay 三种 mode、ratio 配置、轨迹格式、可观测性表字段：[bench-core 使用指南 §8](bench-core-usage-zh.md#8-replay-工作流)
- 超分扫描：[oversub-bench 使用指南](oversub-bench-usage-zh.md)