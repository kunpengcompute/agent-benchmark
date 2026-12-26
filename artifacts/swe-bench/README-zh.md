# SWE-bench 场景（E2E Bench）

[English](README.md)

ARM64 实机验证覆盖 AgentENV、E2B 和 CubeSandbox 各 55 个模板，每端回放 55 条轨迹、4,543 个执行步骤。逐步比对退出码，保留原轨迹中的 319 个非零退出，另有 55 个终止提交事件不计入执行步骤。

验证使用预备镜像、独立的回放运行时修复及模板环境配置。E2B 使用自托管 v2 和预配置镜像，其中 Go 竞态检测样本使用 48 位客户机内核。复现时请确认这些前置条件。构建工具不安装回放补丁，也不切换内核。

回放 55 条 SWE-bench 代码 Agent 任务的完整轨迹。属于 [E2E Bench](../../docs/guide/e2e-bench-zh.md)；本页是该场景的完整 runbook。

## 1. 负载与规模

| 项 | 值 |
|---|---|
| 轨迹 | 55 条（`traces/replays/*.replay.json`） |
| 模板 | 每条轨迹一个：`swb-<repo>-<issue>` |
| 镜像 | `images/manifest.csv`，每条轨迹一组 ARM64 / x86_64 |
| 判定 | `exit_code == 0 and not timed_out` |
| 思考时间 | 每步 `delay_time`；`delay_scale: 1.0` 按原速播放 |

仓库自带的 55 条里，`delay_scale: 1.0` 下最短一条约 3.5 分钟，中位约 20 分钟。

## 2. 数据集文件

```text
traces/
├── dataset.yaml       # glob: *.replay.json
├── image-map.json     # 轨迹文件 -> 模板名（运行集唯一来源）
└── replays/           # 55 条 *.replay.json 轨迹
```

## 3. 镜像与模板

在 AENV 主机上、仓库根目录执行；需要 Docker、已 `aenv auth` 的 `aenv` CLI，以及 AENV 能访问的可写 Registry：

```bash
template-builder --scenario swe-bench --provider aenv --list
template-builder --scenario swe-bench --provider aenv --jobs 4
```

场景的 `traces/image-map.json` 决定逻辑模板名，后端的 `template` 仅在没有映射时兜底。受信任的单机隔离环境可用 `docker run -d -p 5000:5000 --name registry registry:2` 启动仓库。推送失败时检查仓库权限、证书和直连规则，并从后端确认拉取地址可达。

构建前确认 Docker、AENV 和可写镜像仓库就绪。`--arch` 指定后端架构。[切换至 CubeSandbox 或 E2B](../../docs/guide/e2e-bench-zh.md)

| 旧入口 | 替代命令 |
|---|---|
| `build_template.py` | `template-builder --scenario swe-bench --provider aenv` |
| `download-images.sh` | `template-builder --scenario swe-bench --provider aenv --phase pull --force` |

默认 build.yaml 中 cpu 和 memory 为 null，AENV 命令省略这两个参数。建议从 `--jobs 4` 开始。

`template-builder` 会校验本地镜像架构与 `manifest.csv` / `image-map.json` 一致。常用参数：`--template <name>`（可重复）、`--registry`（推送前缀，默认 `127.0.0.1:5000/swerebench`）、`--arch`、`--timeout`（默认 1800）、`--list`、`--dry-run`。已 ready 的模板会复用，不重建。

## 4. 配置

两种模式共用同一份数据（`scenario: swe-bench`，默认值）：

| 模式 | 配置文件 | 用途 |
|---|---|---|
| `lifecycle` | `config/common/replay.yaml` | 长驻沙箱 + pause / resume；1:1 基线 |
| `exec_ephemeral`（ephemeral） | `config/common/replay-ephemeral.yaml` | 每轮 create → exec → kill 的临时模型；日常吞吐 / 超分默认 |

扫描 profile（统一走 `oversub-bench --sweep-config` 入口；都已内置 `scenario: swe-bench`）：

| 扫描配置 | base 配置 | 用途 |
|---|---|---|
| `config/oversub/exec-ephemeral-1to3.yaml` | `config/common/replay-ephemeral.yaml` | `exec_ephemeral` 1:1 / 1:2 / 1:3，`multiplier: 2` |
| `config/oversub/lifecycle-1to6.yaml` | `config/common/replay.yaml` | `lifecycle` 1:1 到 1:6 |
| `config/oversub/template.yaml` | `config/common/replay.yaml` | 新增扫描的通用起点 |

## 5. 跑法

```bash
# 统一入口：oversub-bench --sweep-config（已默认 scenario: swe-bench）
# lifecycle —— 配置文件 config/common/replay.yaml，扫描配置 config/oversub/lifecycle-1to6.yaml
oversub-bench --sweep-config config/oversub/lifecycle-1to6.yaml
# ephemeral —— 配置文件 config/common/replay-ephemeral.yaml，扫描配置 config/oversub/exec-ephemeral-1to3.yaml
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml

# 命令行覆盖单个旋钮（CLI 优先于 sweep 配置）
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml \
  --ratios 1,2 --multiplier 1 --test-duration 3600

# 可选：单次冒烟 / 逐条验证（直接 bench-core）
bench-core --provider aenv-go --config config/common/replay-ephemeral.yaml -n 8 --test-duration 600   # 8 槽位、10 分钟窗口
bench-core --provider aenv-go --config config/common/replay-ephemeral.yaml -n 55                      # multiplier: 1，每条轨迹各跑一次
```

ephemeral 配置是 `config/common/replay-ephemeral.yaml`（lifecycle 用 `config/common/replay.yaml`）。常改的键：

- `replay.delay_scale` —— 保持 `1.0`（出厂默认）。只有连通性快速检查可以临时改成 `0.02`（思考时间压缩 50 倍），出真实数字前必须还原。
- `replay.multiplier` —— `1` 表示每个槽位只跑一条轨迹（逐条全覆盖），`2`（出厂默认）用于吞吐。
- `test.duration` —— 时间窗，必须覆盖一条轨迹的录制时长（scale 1.0 下最短约 3.5 分钟、中位约 20 分钟）。
- `sandbox.total_count` —— 优先用 `-n`：它在配置校验之后生效，所以出厂 384 也能 `-n 8`。直接改 YAML 的 `total_count` 也可以（exec_ephemeral 忽略 `replay.running_concurrency`）。

标准的 1:1 超分基线是 **384 个沙箱**（1.5 TiB 主机 / 每沙箱 4 GiB），即 ratio k 时 `total_count = k × 384`。sweep 从 base profile 继承 N=384，不需要加 `--running-concurrency`。

扫描直接改 `config/oversub/exec-ephemeral-1to3.yaml`（或复制后用 `--sweep-config` 指向副本）：`ratios`（k 值）、`multiplier`（M）、`test_duration`、`provider`、`scenario`。`running_concurrency`（N）在 profile 里固定为 384——只有要改基线时才在 YAML 改或加 `--running-concurrency <N>`。CLI 覆盖是 `--ratios 1,2,3 --multiplier 2 --test-duration 3600`。

短跑必须加 `-n`：这些 profile 默认声明 384 个沙箱。默认 `multiplier: 2` 时每个槽位连跑两条轨迹，`-n 14` 的 distinct 覆盖约 14 条；逐条验证请用 `multiplier: 1`。窗口短于一条轨迹时会继续执行步骤，但 `success = 0`——是「没跑完」，不是「没跑起来」。

## 6. 验证与注意事项

若 `spoonlabs__gumtree-spoon-ast-diff-182` 出现 `StaticLoggerBinder.getSingleton()` 方法缺失，检查轨迹通过 `find` 拼接的 Maven 缓存类路径。若同时包含 SLF4J 1.5 和 1.7，在该任务的临时沙箱内将 `slf4j-nop-1.5.3.jar` 和 `slf4j-jdk14-1.5.6.jar` 移出扫描目录，保留与 API 匹配的 `slf4j-simple-1.7.5.jar`。避免全局设置 JVM 启动类路径，以免影响 Maven 自身。对照原轨迹复查 Java 输出和管道退出码，错误栈也可能匹配 `grep testExtends`。

- 预期：窗口覆盖轨迹录制时长后，每条轨迹都应 `success`。
- 模板必须是 `image-map.json` 里的 55 个 `swb-*` 名字；manifest 是运行集唯一来源，不在其中的轨迹会被跳过。
- 显式写 `replay.trajectory_dir` 会覆盖场景的选池路径。目录改为按场景分组后，写死的 `artifacts/traces/swe-bench/...` 是空池并会告警——删掉它，改用 `--scenario swe-bench`。
- 每个镜像必须包含任务对应的 `/testbed` 工作区；仓库自带 manifest 已满足。
- 只验连通性时，可临时把 `replay.delay_scale` 改成 `0.02`，出真实数字前还原 `1.0`。
