# MicroBench：原子化的 Agent 任务链路

[English](micro-bench.md)

MicroBench 把复杂 Agent 任务降维、原子化，只回放其中 CPU / 内存最重的核心链路。它剔除长尾 I/O 和网络噪声，让测量反映算子链路本身的开销，而不是外部环境的抖动。

适合回答**密度**问题：单个沙箱的核心链路吃多少 CPU / 内存、这台机器能撑多少条链路、尾延迟从哪里来。

另一条测量线是 [E2E Bench](e2e-bench-zh.md)：完整轨迹回放，包含生命周期、长尾 I/O 和大模型等待。

## 三族用例

| 族 | `workflow_type` | 核心链路 | 配置 | 压什么 |
|---|---|---|---|---|
| coding | `coding` | find → read → edit → verify → `git diff`；verify 是瞬时编译 / 转译 / import 峰值 | `coding-ts.yaml`（vuejs/core，`npx tsx`，`verify_repeat: 3`）、`coding-go.yaml`（gohugoio/hugo，`go run` 冷编译）、`coding-python.yaml`（django/django，`python3` import） | N 个沙箱的 verify 峰值重叠 → 宿主内存 / CPU |
| document | `document` | PDF / XLSX 单条固定成功路径（read / write / exec），按 P01–P04 分阶段计时 | `pdf_bench.yaml`、`xlsx_bench.yaml` | PDF / XLSX 解析、写入与 XLSX recalc |
| browser | `browser` | 新标签 → 页面加载 → snapshot → DOM 解析 → click → screenshot | `browser.yaml`、`docker-browser.yaml` | 浏览器链路延迟与尾延迟；也可做密度测试 |

### 包含 / 不包含

- **coding**：没有常驻 dev server、没有生产构建、不跑完整测试套件。edit 是真实的 find→replace；verify 是全新进程（TS 走 esbuild、Go 走编译器、Python 走 CPython import），这就是瞬时内存峰值；`git diff` 产出验证工件。
- **document**：把轨迹提炼出的固定场景脚本回放到镜像内 seed 的全新副本上；helper 源码通过 `exec` 的 base64 heredoc 写入。XLSX recalc 更重，所以默认时长更长。
- **browser**：通过 agent-browser 走 `snapshot` → DOM 解析 → `click`；把沙箱数拉大就是密度测试。
- **刻意剔除**：录制时的思考时间（`delay_time`）、长尾 I/O、网络往返——这些属于 E2E Bench。

## 跑法

```bash
# 冒烟，不需要后端 SDK
bench-core --provider fake --config config/common/coding-ts.yaml --test-duration 10 -n 3

# 真实后端
bench-core --provider aenv --config config/common/coding-go.yaml -n 10
bench-core --provider aenv --config config/common/pdf_bench.yaml -n 10
bench-core --provider aenv --config config/common/xlsx_bench.yaml -n 10
bench-core --provider aenv --config config/common/browser.yaml -n 10
```

仓库里的配置默认 `round_robin`（`round_size: 5`），也支持 `fixed`。默认规模按用例不同：coding / document 是 10 个沙箱，browser 是 100 个，XLSX 默认跑 1800 秒。

AENV 需要对应模板（coding 是 `openclaw-coding-*`，document 是 `openclaw-document-v1`，browser 是 `openclaw-browser-v1`）；`--provider docker` 需要本地已有镜像。`fake` 两者都不需要。

阶段阶梯与其它工作流一致：`--create-only` → `--detect --warmup-only` → `--detect --test-duration 30` → `--cleanup`。

## 就绪检查

就绪检查由工作流决定，对后端透明：

- browser：扫描 `:18789`（openclaw-gateway）和 `:11436`（llama-server）；
- coding：`uname -a` 返回非空；
- document：`document-bench-validate` 退出 0（非 0 视为镜像故障，不重试）。

## 报告

- 生成的报告里有分步 phase 计时与失败分类；
- coding 统计每次 verify 的成功率；
- 宿主机 CPU / 内存 / NUMA 由 `vm-monitor` 采集。

MicroBench 不走 `replay` 工作流：没有轨迹池、没有模板清单，也不做超分扫描。这些能力在 [E2E Bench](e2e-bench-zh.md)。