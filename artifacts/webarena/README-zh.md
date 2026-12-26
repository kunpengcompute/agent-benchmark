# WebArena 场景（E2E Bench）

[English](README.md)

回放 28 条 WebArena 浏览器 Agent 轨迹，逐步真实执行，覆盖一对真实站点：GitLab（:8023）+ Magento（:7770）。属于 [E2E Bench](../../docs/guide/e2e-bench-zh.md)；本页是该场景的完整 runbook。

## 1. 负载与规模

| 项 | 值 |
|---|---|
| 轨迹 | 28 条（`traces/replays/*.replay.json`） |
| 步数 | 410（每条轨迹开头已补 4 步登录） |
| 模板 | `browser-webarena`（28 条共用） |
| 站点 | GitLab `:8023`、Magento `:7770` |
| 判定 | `exit_code == 0 and not timed_out` |

410 步里有 15 步是设计好的 no-op：11 个是轨迹终止步（Agent 输出最终答案、action 为空，源 `_history.json` 中 `is_done: true`），4 个是通过元素坐标 / index 的交互（没有语义选择器，无法转成可复现的 agent-browser 命令，保留为 bash 注释）。两者 exit_code=0 计成功，是轨迹数据形态的一部分。

## 2. 数据集文件

```text
traces/
├── dataset.yaml       # glob: *.replay.json
├── image-map.json     # 28 条轨迹统一映射到 browser-webarena
└── replays/           # 28 条 *.replay.json 轨迹
```

轨迹里站点记为占位 `http://127.0.0.1:8023`、`http://127.0.0.1:7770`。加载时只替换 host（取 `replay.target_host`），端口和路径保持录制值。

## 3. 镜像与模板

```bash
bash artifacts/webarena/images/pull-sites.sh
# 1) 启动站点容器（镜像已推送公仓，按 digest 固定到已验证构建）
docker run -d --name webarena-gitlab -p 8023:8023 -e SITE_HOST=<站点IP> \
  swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/webarena-gitlab@sha256:912abe82fa746e88e42bf36f0a23b5a9810db302ed8898f7d52c857744810a10
docker run -d --name webarena-verified-shopping -p 7770:80 -e SITE_HOST=<站点IP> \
  swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/webarena-verified-shopping@sha256:75b7e9b55d003e779e36804c0762031a454373f7e90cea4518eae22a24d94155

# 2) 拉取并构建浏览器模板（双架构：x86_64 / arm64）
template-builder --scenario webarena --provider aenv --list
template-builder --scenario webarena --provider aenv
```

场景的 `traces/image-map.json` 决定逻辑模板名，后端的 `template` 仅在没有映射时兜底。受信任的单机隔离环境可用 `docker run -d -p 5000:5000 --name registry registry:2` 启动仓库。推送失败时检查仓库权限、证书和直连规则，并从后端确认拉取地址可达。

构建前确认 Docker、AENV 和可写镜像仓库就绪。`--arch` 指定后端架构。[切换至 CubeSandbox 或 E2B](../../docs/guide/e2e-bench-zh.md)

| 旧入口 | 替代命令 |
|---|---|
| `build-template.py` | `template-builder --scenario webarena --provider aenv` |
| `download-images.sh` | `template-builder --scenario webarena --provider aenv --phase pull --force` |

站点镜像需单独运行 `pull-sites.sh`。浏览器模板现经 `127.0.0.1:5000/webarena` 推送。旧 `--name` 改用 `--template`，保留 `--image`。可在镜像内运行 `agent-browser --version`。

默认模板为 `browser-webarena`、`--cpu 2`、`--memory 4096`、`--timeout 1800`；用 `--image` 换镜像。镜像内置 agent-browser 0.43.0 和加固 shim：CDP 冷启动重试、SPA 元素重试、`ERR_ABORTED` 重试、exit code 归一化（0.43.0 成功返回 2）、`AGENT_BROWSER_PROFILE` 会话持久化。站点镜像是双架构 manifest list（arm64 + amd64），按 digest 固定到回放冒烟验证过的构建，升级前先重跑验证（`:latest` 跟随上游，可能漂移）；分机部署时用 `REPLAY_TARGET_HOST` 指向站点机器。

## 4. 配置

本场景的模式 → 配置文件：

- `lifecycle` → `config/common/replay.yaml` + `--scenario webarena`
- `exec_ephemeral`（ephemeral） → `config/common/webarena-replay.yaml`

`config/common/webarena-replay.yaml` 设置 `replay.scenario: webarena`、`template: browser-webarena`、`mode: exec_ephemeral`、`multiplier: 2`、`action_timeout: 800`、`create_batch.interval_sec: 0.2`、`target_host: null`、`site_preflight: true`。

## 5. 跑法

```bash
# 统一入口：oversub-bench --sweep-config
# lifecycle —— base 配置 config/common/replay.yaml，数据集用 --scenario webarena
REPLAY_TARGET_HOST=<站点IP> oversub-bench \
  --sweep-config config/oversub/lifecycle-1to6.yaml \
  --scenario webarena

# ephemeral —— 共享 exec_ephemeral profile 指向 WebArena base 配置 + 数据集
REPLAY_TARGET_HOST=<站点IP> oversub-bench \
  --sweep-config config/oversub/exec-ephemeral-1to3.yaml \
  --config config/common/webarena-replay.yaml \
  --scenario webarena

# 命令行覆盖扫描旋钮（CLI 优先于 sweep 配置）
REPLAY_TARGET_HOST=<站点IP> oversub-bench \
  --sweep-config config/oversub/exec-ephemeral-1to3.yaml \
  --config config/common/webarena-replay.yaml \
  --scenario webarena --ratios 1,2 --test-duration 3600

# 可选：单次冒烟 / 逐条验证（直接 bench-core）
REPLAY_TARGET_HOST=<站点IP> bench-core --provider aenv-go --config config/common/webarena-replay.yaml -n 8
REPLAY_TARGET_HOST=<站点IP> bench-core --provider aenv-go --config config/common/webarena-replay.yaml -n 28   # 需 replay.multiplier: 1
```

标准的 1:1 超分基线是 **384 个沙箱**（1.5 TiB 主机 / 每沙箱 4 GiB）。`config/common/webarena-replay.yaml` 声明 `total_count: 384`；共享扫描 profile 固定 `running_concurrency: 384` 作为 ratio 基准，因此 ratio k 时 `total_count = k × 384`，384 个槽位会重复回放 28 条任务池。`create_batch.interval_sec: 0.2`（5 个/秒）约 77 s 拉起全量。

`target_host` 必须是裸 IP 或主机名——不带端口、不带路径。默认 `multiplier: 2` 时每个槽位连跑两条轨迹，`-n 14` 实测只覆盖 15/28；逐条验证请用 `multiplier: 1`。`site_preflight: true` 会在创建沙箱前探测 `:8023` / `:7770`；站点只在沙箱内可达、不在 AENV 主机上时设为 `false`。

## 6. 验证与注意事项

- 参考结果：28 条 / 410 步，14 路并行、`delay_scale: 1.0` 下 100% 通过。
- 站点启动耗时：GitLab 30–60 s，Magento 60–90 s。GitLab 登录 `root` / `password`；启动日志里的 `file-max` / `env-ctrl` 告警属启动噪声。
- 同机部署：AENV 默认禁止沙箱回打宿主 IP，需要放行站点端口：
  `iptables -I INPUT -s 10.11.0.0/16 -i aenv-+ -p tcp -m multiport --dports 8023,7770 -j ACCEPT`（`veth-+` 同理）。分机部署不需要。
- 客户端带系统 HTTP 代理时，e2b SDK 的 API 流量需要 `NO_PROXY=<aenv-host>`；站点预检是直连探测。
- Magento 启动时自动修正 DB `base_url`，每 5 分钟 cron 自愈。首页仍 302 跳旧 IP 时，清 `/var/www/magento2/var/cache`。
- 在 Windows 检出上把 shim 烧进镜像时用 LF 版本（`git cat-file blob`）；CRLF 的 shebang 会让每步返回 127。