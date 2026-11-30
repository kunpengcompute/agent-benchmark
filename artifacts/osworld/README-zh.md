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
bash artifacts/osworld/images/download-images.sh   # 按本机架构拉镜像
python artifacts/osworld/images/build-template.py  # inspect -> tag -> push -> aenv pull --name osworld
```

`build-template.py` 默认 `--registry 127.0.0.1:5000`（AENV 必须能访问）、`--name osworld`、`--cpu 2`、`--memory 4096`、`--timeout 1800`。`--arch` 指定目标架构；`--list` / `--dry-run` 只打印。已 ready 的模板会复用。

## 4. 配置

复用共享 profile，场景放在命令行：

```bash
config/common/replay-ephemeral.yaml + --scenario osworld
```

配置里**不要**写 `replay.trajectory_dir` / `replay.template_manifest`：显式 pool 会绕过场景，架构自动选择也随之失效。

## 5. 跑法

```bash
bench-core --provider aenv --config config/common/replay-ephemeral.yaml --scenario osworld -n 18
```

逐条覆盖请把 `replay.multiplier` 改成 1；profile 默认是 2，`-n 18` 会跑 36 次轨迹执行。

## 6. 验证与注意事项

- 预期：窗口覆盖轨迹录制时长后，18 条 × 342 步都应 `success`。
- 模板名必须是 `osworld`，与 `image-map.json` 一致。
- 架构池在加载时选择；本机架构没有对应池时会直接报错，而不是静默回放 0 步。
- 构建脚本经本地 registry 推送，AENV 必须能访问 `--registry`。