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
| e2b (flat) | e2b | 2 / 4096 / 3600 | pull → flatten → e2b |
| e2b (remote) | e2b | 2 / 4096 / 3600 | e2b |
| e2b (registry) | e2b | 2 / 4096 / 3600 | pull → tag → push → e2b |
| e2b (e2bready) | e2b | 2 / 4096 / 3600 | pull → flatten → prebake → e2b |

E2B 的 `--image-source` 决定默认阶段，默认为 `flat`。用 `--phase pull,tag` 选择阶段，按表中顺序执行。`--jobs` 控制每个阶段内的并发数。CLI 覆盖 `images/build.yaml` 中对应后端的配置，再回退到默认值。aenv-go 共用 aenv 块。SWE-bench 的 cpu 和 memory 为 null，默认省略。CPU 按核计。AENV 默认走本地 5000 端口，跨架构时需先清理同名模板，`--force` 仍会复用 ready 模板。OSWorld 运行主机和目标架构应一致。

CubeSandbox 和需要发布镜像的 E2B 阶段需提供 `--registry`。CubeMaster 地址由 `--cube-url` 或 `CUBE_MASTER_URL` 指定，密钥通过 `CUBE_API_KEY` 传入。若后端通过另一个地址访问同一仓库，可用 `--cube-registry` 指定完整拉取前缀。HTTP 仓库需显式加 `--registry-http`。中断后重跑 `--phase cube` 恢复 job，`--force` 新建任务。检查覆盖率后将实际输出的绝对路径写入运行配置。仅显式设置 trajectory_dir 才会跳过场景选池。

```yaml
replay:
  template_manifest: /opt/agent-benchmark/artifacts/osworld/images/template-manifests/cubesandbox-arm64.json
```

E2B 通过环境变量 `E2B_API_URL`、`E2B_API_KEY` 连接。用 `--check-config` 检查连接，`--inspect` 检查镜像配置，`--status` 检查模板。旧版自托管服务可选 `--e2b-api-version v2`，按本地记录的构建 ID 查询状态。仅本地可见的镜像使用 `--local-config`。同标签镜像更新后使用 `--refresh-config --force`。构建缓存和日志可能包含镜像环境变量，请限制目录访问。

新增场景时，在 `artifacts/<scenario>/` 下准备 `traces/dataset.yaml`、轨迹池和 `traces/image-map.json`（文件名到模板名），再写 `images/manifest.csv`，列为 `template,image_arm64,image_x86`。SWE-bench 保留旧列 `instance_id,replay_file,image_arm64,image_x86`。用两个架构的 `--list` 检查全部轨迹和标签。模板集合必须一致。`--template` 用于筛选，不能用 `--name` 重命名。新增后端需在 `src/template_builder/providers/` 实现阶段处理函数和选项校验，注册到 REGISTRY，并补充预演和失败测试。

### 分阶段构建与迁移

AgentENV 和 aenv-go 可在未指定场景时用 `--check-config` 检查本机命令。单独执行 `--phase pull` 无需目标仓库，`tag`、`push` 和 `aenv` 阶段需要仓库前缀。查询已有模板的超时为 60 秒。

AgentENV 在包含 `aenv` 阶段时查询模板。就绪项跳过拉取、打标签和推送。单独选择镜像阶段仍会执行。使用 `--force` 可重做镜像阶段，已就绪的模板仍会复用。同名冲突仅检查选中的模板。

CubeSandbox 可在不指定场景时用 `--check-config` 检查本机工具和配置。单独执行 `cube` 阶段可使用平台及摘要均已验证的远端镜像。

`--list` 按执行顺序显示最后一个阶段的 `target`。仅执行 `pull` 时显示源镜像。构建或推送镜像时显示发布地址。计划包含模板注册阶段时，AgentENV 和 CubeSandbox 显示后端拉取地址，采用 `--pull-registry` 指定的前缀。CubeSandbox 也支持 `--cube-registry`。列表保留镜像标签，实际注册 CubeSandbox 模板时再核验并固定摘要。

E2B 的 `tag,push` 显示推送地址和原标签，`flatten` 和 `prebake` 分别显示带 `-flat` 和 `-e2bready` 后缀的发布地址。计划包含 `e2b` 时，显示由 `--image-source` 选择的后端拉取地址。`--pull-registry` 只替换后端访问已发布镜像时使用的前缀。

CubeSandbox 的 `pull` 只需 Docker 和源镜像，`build`、`smoke`、`push` 还需目标仓库前缀。只有 `cube` 阶段要求 `--cube-url` 或 `CUBE_MASTER_URL`。例如在独立构建机上执行以下命令。

```bash
template-builder --scenario osworld --provider cubesandbox --phase pull
template-builder --scenario osworld --provider cubesandbox --phase build,smoke --registry registry.internal/bench
```

Cube 镜像需提供 `/bin/sh`。若缺少 Bash、curl、CA 证书包或创建 user 所需的 useradd，构建器使用 Debian/Ubuntu APT 安装 `bash curl ca-certificates passwd`，然后创建缺失的 user。离线时应预装这些依赖或提供可达的签名内网源。镜像直接启动 `/usr/bin/envd`，要求它默认在 49983 端口响应 `/health`。使用 `smoke` 检查启动、用户和 envd。需要 sudo、tini 或自定义启动脚本的工作负载须另行准备兼容镜像。

部署 CubeSandbox 时，从官方 `master` 取得最新提交并记录其 SHA，使用同一提交构建服务和回放用的 Python SDK。构建模板时将 `--cube-url` 指向 CubeMaster，回放时将 `CUBE_API_URL` 指向 CubeAPI。先从构建机确认 CubeMaster 可达，再确认目标节点能按摘要拉取镜像。回放前核对模板 ID、任务 ID 和目标规格的副本状态。

可重复传入 `--cube-node`，使用 CubeMaster 的节点 ID 或主机 IP。请求使用 `distribution_scope` 限定分发范围，未指定时由服务端选择节点。旧任务若以 `nodes` 保存了节点限制，不会自动复用。核实服务端副本后，使用独立构建目录和映射，或确认需要新任务后使用 `--force`。

E2B 用 `--jobs` 限制镜像配置读取并发数，按架构和镜像引用去重。启用 `--registry-http` 后仍优先访问 HTTPS。仅对显式指定的仓库，在首次匿名清单请求遇到明文协议不匹配时才尝试 HTTP。明文请求不协商 Bearer 令牌，证书校验失败不会触发降级。两种模式的缓存文件分开保存。私有源需要认证时，可先用 Docker 拉取再使用 `--local-config`。旧缓存若曾过滤 Git 作者信息，请执行 `--refresh-config`。

旧脚本提示的迁移命令包含实际使用的仓库数据根目录，显式指定的参数或环境变量仍然优先。未显式指定数据根目录时，从当前目录向上查找包含目标场景 traces 的 artifacts，再回退到仓库默认目录。构建器只读取选池所需的元数据。回放工作目录和启动步骤由 bench-core 解析。

在绿区构建机上准备镜像时，将下方地址换成可达的内网仓库。追加 `--check-config` 可以只检查所选阶段的配置。

```bash
template-builder --scenario swe-bench --provider e2b --phase pull,flatten --registry registry.internal/bench --no-build-proxy
```

只有包含 `e2b` 阶段时，构建预检才要求 E2B 凭据，配置检查才会探测 E2B 服务。准备镜像仍需具备源仓库和目标仓库的访问权限。增加 `prebake` 阶段还需要可达的 APT 源。`--prebake-timeout` 和 CubeSandbox 的兼容参数 `--template-timeout` 都要求正整数，命令行传入非法值返回 2。

`--inspect` 只读取源镜像配置，无需推送仓库。查询派生镜像的 `--status` 仍需目标仓库前缀。本地镜像检查或导出导入失败时，可在模板日志和 `failures.json` 中查看脱敏错误摘要。

E2B 的 `--local-config` 读取构建阶段实际可见的本地镜像。若需先拉取远端原图，使用 `--image-source remote --phase pull,e2b --local-config`。本地预装超时使用 `--prebake-timeout`，默认 3600 秒，独立于子进程的 `--timeout`。两端默认按安全模式检查镜像清单，仅对可信内网的非安全仓库显式使用 `--registry-http`。

### 受限网络下构建

将本机、内网 API、Harbor 与内部域名加入直连列表。以下地址仅为示例。

```bash
export NO_PROXY=localhost,127.0.0.1,::1,cube.internal,e2b.internal,harbor.internal,.internal
export no_proxy="$NO_PROXY"
AGENT_BENCHMARK_SKIP_GO_BUILD=1 python -m pip install --no-index --find-links /opt/wheels --no-build-isolation -e .
```

提前准备构建依赖及离线 wheel。跳过 Go 构建后，运行 aenv-go 压测需另备 worker。离线 Go 探活可设置 `GOTOOLCHAIN=local GOPROXY=off`。预演无需连接后端，未配置的地址仅显示为占位符。

仅 CubeSandbox 的 `build` 和 E2B 的本地 `prebake` 阶段使用构建代理。每个字段单独取值，优先级为命令行、`images/build.yaml` 中对应的后端配置、宿主进程环境变量。下表中的参数只传给临时构建步骤。Docker 拉取、推送以及 E2B 服务端构建需分别配置网络。

| 命令行 | YAML 键 | 环境变量 |
|---|---|---|
| `--http-proxy URL` | `http_proxy` | `http_proxy` 或 `HTTP_PROXY` |
| `--https-proxy URL` | `https_proxy` | `https_proxy` 或 `HTTPS_PROXY` |
| `--no-proxy LIST` | `no_proxy` | `no_proxy` 或 `NO_PROXY` |

```bash
template-builder --scenario swe-bench --provider e2b --phase prebake --registry registry.internal/bench \
  --http-proxy http://proxy.example.org:3128 --https-proxy http://proxy.example.org:3128 \
  --no-proxy localhost,127.0.0.1,.internal --dry-run
```

代理地址支持 HTTP 和 HTTPS。默认转发大小写两种环境变量，并沿用宿主机的 `ALL_PROXY`。构建机解析代理主机名，回环代理会启用主机网络。`--no-build-proxy` 或 `build_proxy: false` 禁止转发，与命令行或 YAML 中显式指定的代理字段互斥。`--build-network none` 关闭构建步骤的网络。另请检查 Docker 客户端自身的代理默认值。

通过环境变量提供含凭据的代理地址和 API 密钥，避免出现在命令历史、进程参数或版本库中。构建器隐藏代理值，重试命令省略显式代理参数，重试前请重新提供。

使用 `--apt-mirror http://mirror.internal/ubuntu` 指向匹配发行版及架构的 HTTP(S) 源。默认使用临时源列表，仅选取 Ubuntu 或 Debian 官方传统源及对应的发行版 .sources 文件，跳过独立第三方源。使用 `--registry` 指定推送前缀，`--pull-registry` 指定后端可访问同一镜像的前缀，后者与 `--cube-registry` 互斥。 临时列表保留官方源中已启用的更新、安全套件和组件。镜像站需提供所有对应套件。仅有基础套件时显式添加 `--apt-base-only`，并确认基础镜像的库版本兼容。两端地址均可达时校验摘要一致性。若一端网络不可达，使用另一端已验证的摘要固定拉取引用。拒绝访问、镜像缺失和摘要冲突不能通过切换地址忽略。

Debian 镜像站示例为 `--apt-mirror http://mirror.internal/debian`。传统源和 deb822 中的 `/debian-security` 会指向同级的 `http://mirror.internal/debian-security`。请确认内网镜像站同时提供这两个目录。

临时源列表只保留二进制索引。deb822 的 `Types: deb deb-src` 会转换为 `Types: deb`，仅含源码的条目会跳过。

### 三种后端的预演

以下示例仅使用示例地址。实建时先将地址换成可达的部署地址，再移除 `--dry-run`。旧下载脚本依赖 Python 3 和 PyYAML。CubeSandbox 旧参数 `--cpu 2000` 表示 2000 毫核，新入口写作 `--cpu 2`。如需单独调整一个模板，请修改清单对应行或新建场景。

```bash
template-builder --scenario swe-bench --provider aenv --dry-run
template-builder --scenario swe-bench --provider cubesandbox --dry-run \
  --registry registry.example.org/swe --cube-url http://cubemaster.example.org:8089
template-builder --scenario swe-bench --provider e2b --dry-run \
  --registry registry.example.org/swe --image-source flat
```

### 从清单到回放的五个步骤

1. 执行 `template-builder --list` 确认场景。新场景使用 `template,image_arm64,image_x86`，只有 SWE-bench 使用旧的四列清单。构建前会校验整个场景，再应用 `--template` 筛选。运行时 `load_pool` 会跳过部分非法映射条目，因此回放能启动并不能证明清单正确。
2. 在 `artifacts/<scenario>/images/build.yaml` 中配置目标后端。以下示例保留 SWE-bench 的 AgentENV 资源默认行为。把示例域名替换为部署地址，确保推送与拉取前缀指向同一份镜像。API 密钥只通过环境变量传递。
3. 用 `--list` 核对架构、模板数和镜像，再执行 `--dry-run`。例如 `template-builder --scenario swe-bench --provider cubesandbox --arch arm64 --check-config` 可检查所选后端的依赖。预演不会检查仓库实际内容。
4. 从预演命令移除 `--dry-run` 开始构建。仅执行辅助阶段时，成功条目计作 Updated。构建阶段新建计作 Built，已就绪模板复用计作 Reused。失败模板停止后续阶段，其他模板继续。
5. 复制对应的回放配置，每个后端单独保存一份。按下表设置映射，随后执行 `bench-core --provider <运行时后端> --config <配置路径> --scenario <场景> -n 1 --test-duration 600` 做冒烟验证。请选择支持目标工作流的运行时。WebArena 需另外拉取并启动站点，设置 `REPLAY_TARGET_HOST`。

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

| 构建后端 | 回放后端 | 模板来源 |
| --- | --- | --- |
| aenv / aenv-go | aenv 或 aenv-go | 场景的 `traces/image-map.json` |
| e2b | e2b | 同上，逻辑名对应 E2B 别名 |
| cubesandbox | cubesandbox | 检查覆盖数，复制构建输出的绝对路径至 `replay.template_manifest`。切回其他后端时移除此项 |

### 续跑和异常排查

退出码 0 表示成功，1 表示配置或执行失败，2 表示用法错误，130 表示中断。失败详情见 `images/logs/<provider>/<arch>/failures.json`。重试命令按失败阶段分组，保留显式传入的仓库、后端、路径和并发选项。它不会复制环境变量，也会省略 `--force`。重试前确认环境和 `build.yaml` 未变化。重跑成功后清理已解决的失败记录，保留未选模板和未执行阶段的记录。失败日志末尾包含脱敏的子进程输出。

| 现象 | 处理方式 |
| --- | --- |
| 推送失败或后端拉取失败 | 检查仓库登录、证书、直连列表和两端路由。单机调试可在受信任的隔离环境运行 `docker run -d -p 5000:5000 --name registry registry:2`。跨主机时把回环地址替换为实际可达地址。 |
| CubeSandbox 报映射来源不匹配 | 旧映射的 `.meta.json` 必须匹配 provider、场景、架构和 CubeMaster 地址。缺元数据或来自其他环境时，指定全新 `--mapping-out`，对全场景执行 `--phase cube` 恢复映射。不得将未知来源的旧 ID 混入新文件。 |
| CubeSandbox 中断或参数变更 | 保留 `job.json`，使用原参数重跑 `--phase cube`。若任务记录已过期，须通过已保存的 READY ID 再次核实模板。请求规格或已发布的镜像摘要变更时，核对后加 `--force` 提交新任务。仅修复映射时不需要强制重建。 |
| E2B 回放报 `unexpected keyword argument 'env'` | 当前运行时将非空 `replay.env` 传给 SDK 的 `env` 参数，E2B SDK 2.46.0 的 `commands.run` 接收 `envs`。不依赖额外环境变量时可用 `exec_only` 和 `replay.env: {}` 验证。依赖这些变量的任务需使用兼容的运行时，并单独记录结果。重建模板无法解决参数不匹配。 |
| 回放退出码为 0，但提示 `No sandboxes ready` | 本次没有实际回放。检查服务地址、凭据配置和沙箱创建日志。确认配置中的环境变量占位符已由启动器解析。验收时核对就绪沙箱数、完成轨迹数、实际执行步数和回收结果，并按基线逐步检查退出码。 |
| E2B 找不到镜像或平台不匹配 | `--image-source registry` 需要先 tag 和 push，flat 需要 flatten，e2bready 需要 flatten 和 prebake。完整预装示例为 `--phase pull,flatten,prebake,e2b --image-source e2bready`。仅跑 e2b 时需已有匹配平台的镜像。更换同名标签后执行 `--refresh-config --force` 并包含生成镜像的阶段。 |
| 自托管 E2B v2 在附加构建步骤恢复时超时 | 仅当镜像已包含完整运行环境时使用 `--e2b-api-version v2 --image-source remote --preconfigured-image --phase e2b`。也支持 registry。此选项省略 ENV、profile、WORKDIR 和 USER 步骤，须自行确认镜像或回放配置提供所需环境。默认关闭。 |
| AENV 跨架构同名复用 | 已就绪模板按名称复用。确认目标架构并在 AENV 侧处理同名模板。OSWorld 按控制机架构选择轨迹池，跨架构可能导致坐标不一致。 |

#### 仓库与构建日志

Docker 25 可能把明文 HTTP 仓库的协议不匹配报告为 `no such manifest`，即使刚刚推送成功。对显式指定的仓库，默认模式遇到该提示会通过 HTTPS 检查 `/v2/`，不携带 Docker 凭据，也不跟随重定向。返回 200 或 401 时继续按标签缺失处理。其他响应、超时或证书错误会中止当前模板的检查。先核对仓库协议、Python 信任的 CA 和 `NO_PROXY`。只有确认是可信的明文 HTTP 仓库后才添加 `--registry-http`，避免重复推送。

若推送和拉取地址不同，`docker manifest inspect` 在 120 秒后超时会触发另一地址的校验。两个地址都不可达时检查失败。

CubeSandbox 的 Docker 构建失败时，若输出包含 APT 的 `E:` 错误，终端和 `failures.json` 优先显示首条脱敏错误。完整输出仍保留在模板日志中。

#### CubeSandbox 任务与映射

CubeSandbox 在 POST 前保存 `request.json`。如果 `job.json` 缺失或请求 ID 不匹配，先按 `requestID` 向 CubeMaster 核对任务。找到对应任务后恢复匹配的记录，再运行 `--phase cube`。只有确认需要新任务时才加 `--force`，否则可能重复分发。

映射元数据记录轨迹的逻辑模板与实际 ID。部分构建会清除改绑轨迹的过期 ID，复查覆盖率并补建缺失模板后再回放。升级旧映射时先不带 `--template` 执行一次 `--phase cube`，或另选 `--mapping-out`。任务文件损坏时先核查服务端，避免重复提交。

升级不含 `bindings` 的非空 CubeSandbox 旧映射时，任一选中模板失败或缺少有效 ID 都会返回 1，保留原映射和元数据。排除故障后重新执行全量 cube 阶段。两个文件分别替换，元数据替换报错时回滚映射。主机意外断电后，回放前应重新核对两份文件和映射覆盖率。

#### E2B 状态与镜像来源

使用 `--e2b-api-version v2 --status` 时，先设置 `E2B_API_URL` 和 `E2B_API_KEY`。缺少配置时，命令会在读取本地记录或镜像前报错。

E2B 若直接使用原始远端镜像，可运行 `template-builder --scenario swe-bench --provider e2b --phase e2b --image-source remote`，无需推仓前缀。构建派生镜像或选择 tag、push 仍需配置仓库。v2 状态查询遇到 404 或 410 时仅将该模板标为缺失，鉴权失败会停止查询。服务异常或记录身份不符时该模板报错，避免重复提交。先恢复原始记录或服务，再重试。新记录的校验和用于发现误编辑，不提供防篡改保证。

`--image-source remote --check-config` 默认按直接构建检查。显式选择 `--phase flatten` 仍需推仓前缀。v2 读取旧记录时忽略服务地址末尾的斜杠，保留网关路径。若存在身份校验和，先在本地核对，再查询服务端。

E2B 构建按目标架构的清单摘要固定镜像。`--status` 使用同样的校验。复核镜像清单时，若仓库响应被截断或 HTTP 状态行异常，当前模板标记为 `unverified`，其余模板继续检查，命令最终返回 1。默认需要访问源仓库。`--local-config` 改用本地源镜像，需要先保证本地镜像正确。发布镜像和校验发布结果需要 Docker。

E2B 的 `flat` 和 `e2bready` 在 `images/state/e2b/<arch>/images/<类型>/<模板>.json` 记录来源、配置摘要、转换参数和发布摘要。分机构建时同步可信的对应记录，并保持镜像前缀、架构和转换参数一致。旧镜像缺少记录或摘要变化时，核对源和目标后，在原命令中指定 `--template <模板> --phase pull,flatten,e2b --refresh-config --force`。使用 `--image-source e2bready` 时改为 `--phase pull,flatten,prebake,e2b`。单独运行 `--phase e2b --force` 不能绕过来源检查。

#### 绿区验收

绿区每个后端只运行一套最新版本，记录部署时的提交、镜像摘要、SDK 版本与节点架构。按场景和架构分别记录预演、从源镜像完整构建、重复构建、创建沙箱和短回放结果。使用预制镜像时单列结果。原版 E2B 用 `config/common/replay-exec-only.yaml` 和 `--scenario <场景>` 验证 `exec_only`，单独的运行时补丁不计入构建验收。

### 旧入口迁移

| 旧用法 | 新用法 |
| --- | --- |
| 场景的 build-template.py 或 build_template.py | `template-builder --scenario <场景>`。旧 `--name` 只转换为清单筛选，不能重命名。单模板可用 `--image` 覆盖镜像。 |
| download-images.sh | `--provider aenv --phase pull --force`。WebArena 另执行 `pull-sites.sh`，浏览器检查见场景指南。 |
| --json-out / --template-timeout | 推荐改用 `--mapping-out` / `--timeout`。保留隐藏别名，同一对参数不能同时使用。旧超时别名限 CubeSandbox。 |
| --selftest / --build-one | 运行 `python -m pytest src/template_builder/tests`。单模板子进程由 E2B 模块内部调用。 |
| --provider、--arch、--registry、--template、--jobs、--phase、--force、--list、--dry-run、--cpu、--memory、--timeout | 保留同名参数，CPU 按核、内存按 MiB、超时按秒。 |
| CubeSandbox 的 --build-dir、--envd-image、--build-network、--build-proxy、--cube-url、--cube-node、--registry-http、--image-suffix、--writable-layer-size、--http-timeout、--poll-interval、--smoke-timeout | 保留同名选项。写入 YAML 时把连字符换成下划线。 |
| E2B 的 --image-source、--skip-cache、--log-dir、--refresh-config、--status、--inspect、--check-config | 保留同名选项。布尔选项可用 `--no-skip-cache` 等显式关闭。日志、缓存与状态按场景和架构分开，检查未就绪返回 1。 |

## 继续看

- replay 三种 mode、ratio 配置、轨迹格式、可观测性表字段：[bench-core 使用指南 §8](bench-core-usage-zh.md#8-replay-工作流)
- 超分扫描：[oversub-bench 使用指南](oversub-bench-usage-zh.md)
