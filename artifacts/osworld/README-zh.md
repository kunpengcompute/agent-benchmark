# OSWorld 场景（E2E Bench）

[English](README.md)

回放 18 条 OSWorld 桌面 GUI 任务的完整轨迹。属于 [E2E Bench](../../docs/guide/e2e-bench-zh.md)；本页是该场景的完整 runbook。

## 1. 负载与规模

| 项 | 值 |
|---|---|
| 轨迹 | 每种架构 18 条（`traces/replays-arm`、`traces/replays-x86`） |
| 步数 | 每条 342 步 |
| 模板 | `osworld`（18 条共用） |
| 镜像 | `osworld-official-arm64` / `osworld-official-amd64` |
| 判定 | `exit_code == 0 and not timed_out` |

ARM 和 x86 两套任务相同，只有 6 条轨迹里的 23 处鼠标坐标不同，用于适配两套基础镜像因字体集合和桌面配置产生的布局差异。

## 2. 数据集文件

```text
traces/
├── dataset.yaml       # glob + trajectory_dirs: {arm64: replays-arm, x86: replays-x86}
├── image-map.json     # 18 条轨迹统一映射到 osworld
├── replays-arm/       # ARM64 轨迹
└── replays-x86/       # x86_64 轨迹
```

`--scenario osworld` 按**运行 bench-core 的本机架构**（`platform.machine()`）选池，不是按沙箱后端架构。

## 3. 镜像与模板

```bash
template-builder --scenario osworld --provider aenv --list
template-builder --scenario osworld --provider aenv
```

场景的 `traces/image-map.json` 决定逻辑模板名，后端的 `template` 仅在没有映射时兜底。受信任的单机隔离环境可用 `docker run -d -p 5000:5000 --name registry registry:2` 启动仓库。推送失败时检查仓库权限、证书和直连规则，并从后端确认拉取地址可达。 控制机和后端架构应一致。控制机按自身架构选择轨迹池，跨架构可能导致坐标偏移。为 CubeSandbox 单独复制配置，切换后端时不要沿用其模板 ID。

构建前确认 Docker、AENV 和可写镜像仓库就绪。`--arch` 指定后端架构。[切换至 CubeSandbox 或 E2B](../../docs/guide/e2e-bench-zh.md)

| 旧入口 | 替代命令 |
|---|---|
| `build-template.py` | `template-builder --scenario osworld --provider aenv` |
| `download-images.sh` | `template-builder --scenario osworld --provider aenv --phase pull --force` |

运行主机、轨迹池和后端架构应一致。CubeSandbox 映射使用绝对路径。

```yaml
replay:
  template_manifest: /opt/agent-benchmark/artifacts/osworld/images/template-manifests/cubesandbox-x86.json
```

`template-builder` 默认 `--registry 127.0.0.1:5000`（AENV 必须能访问）、`--template osworld`、`--cpu 2`、`--memory 4096`、`--timeout 1800`。`--arch` 指定目标架构；`--list` / `--dry-run` 只打印。已 ready 的模板会复用。

## 4. 配置

模式 → 配置文件（数据集通过 `--scenario osworld` 选择，或在复制的 sweep 配置里写 `scenario: osworld`）：

- `lifecycle` → `config/common/replay.yaml`
- `exec_ephemeral`（ephemeral） → `config/common/replay-ephemeral.yaml`

只有显式设置 `replay.trajectory_dir` 才会绕过场景选池。可以单独设置 `replay.template_manifest`。

## 5. 跑法

```bash
# 统一入口：oversub-bench --sweep-config + --scenario osworld
# ephemeral —— base 配置 config/common/replay-ephemeral.yaml
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml --scenario osworld
# lifecycle —— base 配置 config/common/replay.yaml
oversub-bench --sweep-config config/oversub/lifecycle-1to6.yaml --scenario osworld

# 命令行覆盖单个旋钮（CLI 优先于 sweep 配置）
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml --scenario osworld \
  --ratios 1,2 --multiplier 1 --test-duration <秒>

# 可选：单次冒烟 / 逐条验证（直接 bench-core）
bench-core --provider aenv-go --config config/common/replay-ephemeral.yaml --scenario osworld -n 1 --test-duration 600
bench-core --provider aenv-go --config config/common/replay-ephemeral.yaml --scenario osworld -n 18
```

ephemeral 配置是 `config/common/replay-ephemeral.yaml`（lifecycle 用 `config/common/replay.yaml`）；`--scenario osworld` 选择本数据集。常改的键：

- `replay.scenario` —— 改成 `osworld`，就不用每条命令都带 `--scenario`。
- `replay.delay_scale` —— 保持 `1.0`（出厂默认），按录制思考时间回放。
- `replay.multiplier` —— `1` 表示每个槽位只跑一条轨迹（18 条任务在 384 槽位间复用），`2`（出厂默认）用于吞吐。
- `test.duration` —— 时间窗，必须覆盖一条轨迹的录制时长（每条 342 步）。
- `sandbox.total_count` —— 优先用 `-n`：它在配置校验之后生效，所以出厂 384 也能 `-n 18`。直接改 YAML 的 `total_count` 也可以（exec_ephemeral 不需要写 `replay.running_concurrency`）。

扫描时可以直接在命令行加 `--scenario osworld`（如上），也可以复制 `config/oversub/exec-ephemeral-1to3.yaml` 后改 `scenario: osworld`、`ratios`（k 值）、`multiplier`（M；干净的单槽位一遍用 1）、`test_duration`、`provider`。profile 里 `running_concurrency: 384`（ratio 基准）已固定，只有要改基线时才动它；384 个槽位会重复回放 18 条任务池。对应的 CLI 覆盖是 `--scenario osworld --ratios 1,2,3 --multiplier 1 --test-duration <秒>`。

只有显式设置 `replay.trajectory_dir` 才会绕过场景选池。可以单独设置 `replay.template_manifest`。

## 6. 验证与注意事项

- 预期：窗口覆盖轨迹录制时长后，18 条 × 342 步都应 `success`。
- 模板名必须是 `osworld`，与 `image-map.json` 一致。
- 架构池在加载时选择；本机架构没有对应池时会直接报错，而不是静默回放 0 步。
- 构建脚本经本地 registry 推送，AENV 必须能访问 `--registry`。