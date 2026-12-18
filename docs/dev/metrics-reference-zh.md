# 指标参考

[English](metrics-reference.md)

本文描述 Agent VM Bench 两条**活跃测量路径**产出的全部指标：

- **第一部分 —— `bench_core` 引擎**（`src/bench_core/`，`bench-core` CLI）：主机无关的基准引擎（benchmark engine）。沙箱**创建耗时** + **工作流任务指标**（browser / coding / document / replay）。
- **第二部分 —— `vm_monitor`**（`vm_monitor/`，`vm-monitor` CLI）：宿主机级 VMM 监控。实时 Excel 表 + 深色主题 SVG 时序曲线，覆盖主机 CPU/内存、磁盘 I/O、NUMA、swap、页缓存压力，以及启用时的外部硬件 profiler。

冻结的 legacy OpenStack **批量汇总**（`batch_summary_*.xlsx`，由 `batch_test_scheduler.py` 产出）**不**在本文范围内——它做跨 run 聚合，仅为既有 OpenStack 用户保留。

---

## 目录

**第一部分 —— `bench_core` 引擎**
- 1.1 创建耗时报告（`--create-only`）
- 1.2 数据模型字段
- 1.3 工作流任务指标
- 1.4 round-robin 对比
- 1.5 最终压测报告结构

**第二部分 —— `vm_monitor` 宿主机指标**
- 2.1 常驻表
- 2.2 自采集时序表（现位于 `host_resources.xlsx`）
- 2.3 外部硬件 profiler 表（`--enable-capture`）
- 2.4 内嵌 Excel 图表
- 2.5 SVG 报告
- 2.6 每采样历史字段
- 2.7 采集来源与计算公式
- 2.8 关闭采集器（`--no-X`、`monitor.skip`）

**分析**
- 3. 用指标定位瓶颈

**相关文档**见文末。

---

## 第一部分 —— `bench_core` 引擎指标

完整工作流 run 把文本报告写到配置的 `report.output_dir`，文件名为 `{filename_prefix}_{YYYYMMDD_HHMMSS}.txt`；`--create-only` 模式把较短的创建耗时报告打印到日志后退出，**不写文件**（`bench.py:509-513`）。

## 1.1 创建耗时报告（`--create-only`）

由 `bench.py::_create_only_report()` 生成：状态块 + 至多三个百分位段；某段的总体为空时整段省略（`bench.py:268-271`）。

### `[Sandbox Status]`

| 标签 | 含义 |
|-------|---------|
| `Total:` | 申请的沙箱数 |
| `Ready:` | 达到 `SandboxStatus.READY` 的数量 |
| `Create Failed:` | `SandboxStatus.FAILED` 数量 |
| `Ready Check Failed:` | `SandboxStatus.READY_FAILED` 数量 |
| `Create Failed IDs:` | 前 10 个创建失败的沙箱下标（仅有失败时出现） |
| `Ready Failed IDs:` | 前 10 个就绪失败的沙箱下标（仅有失败时出现） |

### 百分位段

三段共用格式：

```
Min: {min:.1f}s  Max: {max:.1f}s  Avg: {avg:.1f}s
P50: {p50:.1f}s  P95: {p95:.1f}s  P99: {p99:.1f}s
```

| 段 | 字段 | 统计总体 |
|---------|-------|------------|
| `[Sandbox.create Performance]` | `creation_metrics.create_elapsed` | `create_elapsed > 0` 且状态不是 `FAILED`/`PENDING`/`CREATING` 的实例（`READY_FAILED`/`OFFLINE`/`KILLED` 只要创建耗时为正值也计入）。完整报告同一过滤（`stats_collector.py:659-664`）。 |
| `[Ready Check Wait Performance]` | `creation_metrics.ready_check_elapsed` | `READY` 且 `ready_check_elapsed > 0` 的实例。 |
| `[Total Startup Performance]` | `creation_metrics.total_elapsed` | `READY` 且 `total_elapsed > 0` 的实例。*"sandbox.create + 就绪检查"*。 |

完整压测报告（非 create-only）会按工作流重命名就绪检查段——见 [1.5](#15-最终压测报告结构)。

## 1.2 数据模型字段

### `CreationMetrics`（`env_provider/__init__.py`）

| 属性 | 类型 | 说明 |
|-----------|------|-------------|
| `submit_time` | `float` | 提交创建的墙钟时间 |
| `ready_time` | `float` | 达到就绪的墙钟时间 |
| `create_elapsed` | `float` | create API 调用耗时，不含就绪检查 |
| `ready_check_elapsed` | `float` | 等待就绪的时间（端口探测 / 命令 / validate） |
| `total_elapsed` | `float` | `submit → ready` = `create_elapsed + ready_check_elapsed` |
| `status` | `SandboxStatus` | `PENDING` / `CREATING` / `CREATED` / `READY` / `ACTIVE` / `FAILED` / `READY_FAILED` / `OFFLINE` / `KILLED` |
| `error` | `str` | 创建错误信息 |
| `ready_check_error` | `str` | 就绪检查错误信息 |

### `BenchSandbox`（`schemas.py`）—— 继承 `SandboxInstance`

| 属性 | 类型 | 备注 |
|-----------|------|-------|
| `workflow_type` | `str` | `"browser"` / `"coding"` / `"document"` / `"replay"` |
| `browser_metrics` / `coding_metrics` / `document_metrics` / `replay_metrics` | `*Metrics` | `.task_metrics` 属性返回与 `workflow_type` 匹配的那个（否则抛 `ValueError`） |
| `stopped_by_cleanup` | `bool` | 区分正常清理与运行中离线 |
| `consecutive_failures` | `int` | |
| `last_task_time` | `float` | |
| `lifecycle_paused` | `bool` | 一次性初始 pause 已完成（lifecycle 模式）；跨轮次保持 |
| `tab_ids` | `list[str]` | |

### `Snapshot`（`schemas.py`）—— `stats_collector` 的一次采样

| 字段 | 类型 | 备注 |
|-------|------|-------|
| `timestamp` / `elapsed` | `float` | 墙钟时间 + 距压测开始的秒数 |
| `total_sandboxes` / `active_sandboxes` / `offline_sandboxes` | `int` | |
| `creation_stats` | `dict` | `{"create": {...}, "ready_check": {...}, "total": {...}}`；每个子 dict 含 `min`/`max`/`avg`/`p50`/`p90`/`p95`/`p99`。内部使用，不逐字打印。实时快照的三个子 dict 都只用 `READY` 且耗时为正的沙箱（`stats_collector.py:528-543`），与报告的 create 过滤不同。 |
| `task_total` / `task_success` | `int` | 所有工作流通用的累计任务数 / 成功数 |
| `recent_avg_latency` / `recent_p99_latency` | `float` | 每个沙箱最近 10 次延迟的均值 / P99 |
| `round_total` / `round_success` | `int` | round-robin 模式 |

逐工作流细节（browser 端口、coding verify/compile-only、replay 轨迹进度）**不**进快照，由工作流的 `ReportFormatters.format_snapshot_line` 在打印时从 `sandbox_states` 实时渲染（`stats_collector.py:597-611`）。

## 1.3 工作流任务指标

每个工作流的指标对象都继承 `TaskMetricsBase`，提供：`total_tasks`、`success_count`、`failed_count`、`timeout_count`、`latencies`、`last_error`、`avg_latency`、`p99_latency`。`Avg Latency` / `P99 Latency` 由 `latencies` 计算，而 `add()` **只对成功且未超时**的任务追加（`schemas.py:107-116`）；失败/超时任务被排除，无成功延迟时这两行整行省略。报告为每个工作流打印 `[<Workflow> Task Statistics]` 块 + `[Step-Level Timing (... Mode)]` 表（没有任何分步计时时该表省略）。

### Browser（`[Browser Task Statistics]`）

| 标签 | 含义 |
|-------|---------|
| `Total Tasks:` | `total_tasks` 之和 |
| `Success:` | `success_count` 之和 |
| `Failed:` | `{total_failed} (timeout: {total_timeout})` |
| `Success Rate:` | `{rate:.1f}%` |
| `Avg Latency:` | `{avg_ms:.1f}ms` |
| `P99 Latency:` | `{p99_ms:.1f}ms` |

**步骤顺序**（`[Step-Level Timing (Tab-Switch Mode)]`）：`open_tab` → `page_load` → `snapshot` → `click` → `screenshot`。列：`Step`、`Count`、`Avg(ms)`、`P50(ms)`、`P95(ms)`、`P99(ms)`、`Tail`。

> **注意（仅 fixed 模式）：** `BrowserTaskRunner._run_single_task` 会给耗时加固定 `+10 s` 模拟 LLM 响应延迟；round-robin 的 `TabOperationRunner` **不**加。因此 fixed 模式的浏览器延迟每任务比 round-robin 高约 10 s。fixed 模式的 `BrowserTaskRunner` 也不记录 `step_times`（`browser.py:199-202`），所以 `[Step-Level Timing (Tab-Switch Mode)]` 只在 round-robin（`TabOperationRunner`）run 中出现。

### Coding（`[Coding Task Statistics]`）

基础标签与 browser 相同，另有：

| 标签 | 含义 |
|-------|---------|
| `Verify Success:` | `{verify_success}/{total_tasks} ({rate:.1f}%) [assert: {verify_success}, compile-only: {compile_only}]` |

**步骤顺序**（`[Step-Level Timing (Coding Mode)]`）：`find` → `read` → `edit` → `verify` → `diff`。

> **注意：** Go 的 `verify_clean` 步骤（`go clean -cache`）会计时进 `step_times`（`coding.py:143-166`），但**不**属于 `CODING_STEP_ORDER`。它只出现在原始分步数据（`get_step_stats` / `get_step_times_copy`）中，分步计时表（`coding.py:846`）和 round-robin 每轮日志行（`round_robin.py:278-282`）都按 `get_step_order` 迭代，因此两处都不包含它。

### Document（`[Document Task Statistics]`）

基础标签与 browser 相同，另有 `Case Kind:` 行（`config.workflow_config.document_case_kind`，`document.py:493,502`）。

**步骤顺序**由 phase 驱动，每个**至少记录了一个样本**的 phase 一行；没有样本的 phase 静默跳过（`document.py:525-528`）。document 表也不打印 browser/coding 那样的 `Tail Ratio` 图例行。

- **XLSX**：`XLSX-P01-inspect_prepare`、`XLSX-P02-build`、`XLSX-P03-process_publish`、`XLSX-P04-verify_deliver`
- **PDF**：`PDF-P01-inspect_prepare`、`PDF-P02-build`、`PDF-P03-process_publish`、`PDF-P04-verify_deliver`

分步表标题为 `[Step-Level Timing (Document {XLSX|PDF} Mode)]`。

### Tail 列

每张分步表的 `Tail` 列 = `P99/P50`，分级（`utils.py:212-218`）：

| 比值 | 严重度 |
|-------|----------|
| `< 1.2x` | minimal |
| `1.2x ≤ r < 1.5x` | moderate |
| `r ≥ 1.5x` | significant |

> 样本少于 5 个或 P50 ≤ 0 时，`calc_tail_ratio` 返回 `1.0x`（minimal，`utils.py:190-209`）。相关：`calc_p99` 在样本少于 100 时返回最大值（`utils.py:180-187`），`calc_percentiles` 使用最近秩 `int(n*p/100)`（`utils.py:165-176`）。

> **注意：** `last_error` 只保存每个沙箱**最近一次**失败，所以分类反映最后一次错误，而不是完整历史。document runner 还会在每次成功任务后把它清成 `''`（`document.py:382,407`），因此先失败后成功的 document 沙箱即使 `failed_count > 0` 也不会出现在错误段（`stats_collector.py:198-205`）。`[Error Type Classification]` 的 `Count` 是该沙箱全部 `failed_count` 之和，整体归到它最后一次错误所属类别（`report_helpers.py:144-147`）。

## 1.4 round-robin 对比

`RoundRobinTaskManager` 在每轮结束时打印一行：

```
[Round {round_id}] Completed: {runner_count} sandboxes, avg: {step_name}={avg_ms:.0f}ms, ...
```

没有分步数据时该行是 `[Round {id}] Completed: {n} sandboxes`，没有 `avg:` 段（`round_robin.py:285-286`）；有分步数据但都不匹配工作流步骤顺序时打印 `avg: no timing data`。

最终报告只在 round-robin 模式产生**至少两个非空轮次**时追加 `[Round Comparison]` 表；单轮 run（常见的一次性 replay）会抑制该表（`stats_collector.py:252-259`）。

| `Round` | `Tasks` | `Success%` | `Avg(s)` | `P50(s)` | `P95(s)` | `P99(s)` | `Tail` |

该段在 `[Round Comparison]` 标题正下方、表格之前先打印 `Summary: {total_tasks} tasks across {active_rounds} rounds`（`stats_collector.py:263-264`）。`Tail` 列使用与分步表相同的分级。

## 1.5 最终压测报告结构

由 `stats_collector.generate_report()` 按以下顺序拼装：

1. **`[Test Configuration]`** —— `Backend:`、`Total Sandboxes:`、`Workflow:`/`Document Case:`（仅 document）、`Mode:`（`Detect existing sandboxes` / `Create-only (Phase 0)` / `Full workflow`）、`Create Batch:`/`Create Interval:`（或 `Full concurrent creation`）、`Task Batch:`/`Task Interval:`（或 `Full concurrent start`）、`Test Duration:`。
2. **`[Sandbox Status]`** —— `Created (API):`、`Command Ready:`（coding/document）或 `Ports Ready:`（browser）、`Create Failed:`、`Ready Check Failed:`/`Port Check Failed:`、`Offline (runtime):`，以及非空时出现的 `Create Failed IDs:`、`Ready Failed IDs:`（coding/document）/ `Port Failed IDs:`（browser）、`Offline IDs:`（各取前 10 个下标；`stats_collector.py:167-172`）。
3. **`[Sandbox.create Performance]`** —— 每行一个指标（`Min/Max/Avg/P50/P90/P95/P99`，`%.1f`s；`stats_collector.py:186-192`）；为空时整段省略。总体：`create_elapsed > 0` 且状态不是 `FAILED`/`PENDING`/`CREATING`。
4. **就绪检查百分位块** —— 同样每行一个指标、含 P90，为空时省略。标题随工作流变化：`[Ready Check Wait Performance]`（coding，*"等待 `uname -a` 命令响应"*）/ `[Document Asset Check Performance]`（document，*"在沙箱内运行 document-bench-validate"*）/ `[Port Check Wait Performance]`（browser，*"等待 18789 openclaw-gateway + 11436 llama-server 端口"*）。总体：`READY` 且耗时为正值。
5. **`[Total Startup Performance]`** —— 同样格式；*"sandbox.create + 就绪检查"*（coding/document）或 *"sandbox.create + 端口等待"*（browser）。总体：`READY` 且耗时为正值。
6. **工作流任务统计** —— `[<Workflow> Task Statistics]` + `[Step-Level Timing (... Mode)]`（见 [1.3](#13-工作流任务指标)）。
7. **`[Failed Sandbox Error Details]`** + **`[Error Type Classification]`** —— 仅当沙箱 `failed_count > 0` **且** `last_error` 非空时出现（`stats_collector.py:198-205`）。按失败数取前 10 个沙箱（消息截到 150 字符）+ 分类表（`Error Type` | `Count` | `Sandboxes`）。`Sandboxes` 每种类型只列前 5 个下标（更多时加 `...`）。各工作流错误展示顺序：
   - Browser：`Open tab failed`、`Page load failed`、`Snapshot failed`、`Click failed`、`Screenshot failed`、`Chrome start failed`、`D-Bus connection error`、`Gateway connection error`、`Sandbox unreachable`、`Timeout`、`Other`
   - Coding：`Checkout failed`、`Edit failed`、`Verify failed`、`OOM`、`Sandbox unreachable`、`Timeout`、`Other`
   - Document：`Read failed`、`Write failed`、`Verifier failed`、`Timeout`、`Other`
   - 不在展示列表中的错误类型归入 `Other`，不会丢弃。
   - Coding 的 `Checkout failed` 实际不会出现在表里：分类器把 `git checkout` 映射为 `Find failed`（`report_helpers.py:111`），而 `Find failed` 不在 `CODING_ERROR_DISPLAY` 中，因此 checkout 失败会归入 `Other`。
8. **`[Round Comparison]`** —— 仅 round-robin 模式（见 [1.4](#14-round-robin-对比)）。

---

## 第二部分 —— `vm_monitor` 宿主机指标

`vm-monitor` 往 `--log-dir`（默认 `logs_<timestamp>/`）写三类产物：

- **`resource_report.xlsx`** —— 下方的汇总表（2.1–2.3）+ 内嵌图表（2.4）。构建快：不含逐采样表。
- **`host_resources.xlsx`** —— 全部逐采样时序（Host resources / NUMA / Per-VM / Disk IO / HostProc），事后从 `raw_data/*.csv` 派生；可用 `vm-monitor raw-report <log_dir>` 重跑。
- **`*.svg`** —— 深色主题时序曲线（2.5）。

表是**有条件的**：只有对应源历史（profiler 表则为解析出的工具日志）非空时才写。下文列名/表头字符串为精确值。

## 2.1 常驻表

### `Summary`（始终写入）—— 列 `Metric` | `Value` | `Unit`

| 指标 | 单位 | 条件 |
|--------|------|-----------|
| `Test Date` | | |
| `Duration` | | |
| `Sampling Interval` | 秒 | 值恒为 `N/A`——采样间隔未记录进 `monitor.data`（`resource_report.py:59`） |
| `NUMA Nodes` | | |
| `Host Avg CPU` | % | 有主机 CPU 数据时（优先 raw `host_cpu_raw.csv`，psutil 回退）**且** `host_mem_history` 非空 |
| `Host Peak CPU` | % | 同上 |
| `Host Avg Memory` | MB | 同上 |
| `Host Peak Memory` | MB | 同上 |
| `Hugepage Total` | MB | |
| `Hugepage Avg Used` | MB | |
| `Hugepage Peak Used` | MB | |
| `Hugepage Peak Usage %` | % | |
| `Swap Total` | MB | 仅 `swap_history` 非空 |
| `Swap Avg Used` | MB | swap 条件 |
| `Swap Peak Used` | MB | swap 条件 |
| `Swap Peak Usage %` | % | swap 条件 |
| `Swap Cached Avg` | MB | swap 条件 |
| `Swap Cached Peak` | MB | swap 条件 |
| `Swap Cached Avg Ratio %` | % | swap 条件 |
| `Swap Avg In Rate` | MiB/s | swap 条件 |
| `Swap Avg Out Rate` | MiB/s | swap 条件 |
| `Swap Peak In Rate` | MiB/s | swap 条件 |
| `Swap Peak Out Rate` | MiB/s | swap 条件 |
| `Swap Total In (MiB)` | MiB | swap 条件 |
| `Swap Total Out (MiB)` | MiB | swap 条件 |
| `Total VMs` | | |
| `Alive VMs at End` | | |
| `VM Avg CPU` | % | |
| `VM Peak Total CPU` | % | |
| `Total Avg Memory` | MB | |
| `VM Peak Total Memory` | MB | |
| `Disk Write Peak` | MB/s | |
| `Dirty Avg` | MB | |
| `Dirty Peak` | MB | |
| `Writeback Peak` | MB | |
| `ublk Devices Peak` | | |
| `Page Scan Peak` | MiB/s | |
| `Page Reclaim Peak` | MiB/s | |
| `File Refault Peak` | MiB/s | |

### `NUMA_Overview` —— 每个 NUMA 节点一行

合并了原先分开的三张表；**没有** `NUMA_CPU`、`NUMA_Memory`、`Hugepage_Per_NUMA` 表。

| 列 | 来源 |
|--------|--------|
| `NUMA Node` | 节点 id |
| `Avg CPU (%)` | `numa_cpu_history` 均值 |
| `Peak CPU (%)` | `numa_cpu_peak` |
| `Avg Used (MB)` | `numa_memory_history` used 均值 |
| `Peak Used (MB)` | `numa_memory_history` used 最大值 |
| `Avg Usage (%)` | `numa_memory_history` usage 均值 |
| `HP Avg Total (MB)` | `hugepage_per_numa_history` total_mb 均值 |
| `HP Avg Used (MB)` | `hugepage_per_numa_history` used_mb 均值 |
| `HP Avg Usage (%)` | `hugepage_per_numa_history` usage_pct 均值 |

### `VM_Stats` —— 每个检测到的 VM 一行

`VM Name` | `PID` | `Samples` | `Avg CPU (%)` | `Max CPU (%)` | `Avg Memory (MB)` | `Max Memory (MB)` | `Min Memory (MB)` | `Last Memory (MB)` | `Avg PSS (MB)` | `Max PSS (MB)` | `Avg RSS (MB)` | `Max RSS (MB)` | `Avg Hugepage (MB)` | `Max Hugepage (MB)` | `Avg Private (MB)` | `Max Private (MB)` | `Avg Heap (MB)` | `Max Heap (MB)`

> `PSS (MB)` 来自 `/proc/<pid>/smaps_rollup`——共享页按共享者分摊，所以机群总和是真实边际内存成本（所有 VM 共享的模板页只计约一次）；而 `Memory (MB)`（numa_maps `Total`）会重复计共享页。`Avg RSS (MB)` / `Max RSS (MB)` 搭同一次 smaps_rollup open（`Rss:` 行，一次页表遍历）读出，`--no-pss` 时回落到 `/proc/<pid>/status` 的 VmRSS。两组 gauge 各自受其采集器控制（`--no-pss` / `--no-rss`）。
>
> 逐采样逐 VM 的行**不**做成表：它们在 `raw_data/vm_cpu_raw.csv`（`timestamp`、`pid`、`vm_name`、`utime`、`stime`、`pss_mb`、`rss_mb`、`memory_mb`）——2 小时 × 384 VM 约 140 万行，超过 Excel 行上限。

## 2.2 自采集时序表 —— 现在位于 `host_resources.xlsx`

`resource_report.xlsx` 只保留**汇总表**。所有逐采样时序都移到 `host_resources.xlsx`，由常驻的 `raw_data/*.csv` 快照（2.7 节）派生——更小、构建更快，并可在 run 结束后用 `vm-monitor raw-report <log_dir>` 重跑。

| 时序 | 现在的位置 |
|---|---|
| 主机 CPU / 内存 / buffers / dirty / writeback / anon / file cache | `Host resources` 表列 + 图表 |
| swap used/free/cached、swap in/out、swap-cache ratio | `Host resources` 表（+ `Swap usage` / `Swap cache` 图） |
| 页缓存压力（scan / reclaim / refault / direct reclaim / alloc stalls） | `Host resources` 表 + `Page-cache pressure` / `Alloc stalls` 图 |
| 机群 VM CPU 核数、VM 内存、FC PSS + RSS | `Host resources` 表（`vm_cores`、`vm_mem_gb`、`fc_pss_gb`、`fc_rss_gb`） |
| 逐 VM CPU 核数 + PSS + RSS | `Per-VM` 表（按平均 CPU 取 top-8 + `other`；PSS/RSS 块受各自采集器控制） |
| 逐 NUMA CPU% + 内存 | `NUMA` 表（每个节点一组列） |
| 逐设备磁盘吞吐 / util / await / queue / IOPS | `Disk IO` 表 |
| 命名宿主进程 CPU + PSS | `HostProc` 表（仅 `--host-proc`） |
| 沙箱 running/paused gauge（list API） | `Host resources` 表（`sandboxes_running` / `_paused`） |
| 原始逐 (采样, VM) 行 | `raw_data/vm_cpu_raw.csv`（仅 CSV——2 小时 × 384 VM 超过 Excel 1,048,576 行上限） |
| DevKit TopDown / Memory、getfre 每核频率 | 仅原始 profiler 日志（时序表已移除；汇总表保留） |

`host_resources.xlsx` 的表有容量保护：超过 Excel 1,048,576 行 / 16,384 列的表会 WARNING 后跳过（原始 CSV 保留完整数据）；图表超过 50 万个数据点会跳过，但完整表仍写入。某张图的源列没有有限数据、或它的序列集合与前面某张图重复时，该图也会被丢弃（`workbook.py:250-261`）。

## 2.3 外部硬件 profiler 表（`--enable-capture`）

仅当对应工具日志存在于 `--log-dir` 时写入（传 `--enable-capture` 时工具经 `LogCapture` 并行运行）。工具路径来自 `.env`（`DEVKIT_PATH`、`KSYS_PATH`、`UB_WATCH_PATH`、`GETFRE_PATH`）。见 [vm-monitor 使用指南](../guide/vm-monitor-usage-zh.md)。

### `DevKit_TopDown` —— 列 `Metric` | `Value` | `Report Count`

CPU 流水线 top-down 分析（33 行：13 行均值/IPC，随后 20 行 cycles、instructions 及每个 top-down 指标的 Max/Min）：

| 指标字符串 | 含义 |
|---------------|---------|
| `Cycles Avg` | 平均 CPU 周期 |
| `Instructions Avg` | 平均退休指令数 |
| `IPC Avg` / `IPC Max` / `IPC Min` | 每周期指令数 |
| `Bad Speculation (%)` | 分支预测失败 |
| `Frontend Bound (%)` | 取指/译码瓶颈 |
| `Retiring (%)` | 有效工作完成比例 |
| `Backend Bound (%)` | 执行后端停顿 |
| `L3 Bound (%)` | L3 缓存延迟 |
| `Mem Bound (%)` | 内存访问瓶颈 |
| `Latency Bound (%)` | 内存延迟受限 |
| `Bandwidth Bound (%)` | 内存带宽受限 |

第 14–33 行把每个指标重复为 `… Max` / `… Min`（`Cycles`、`Instructions`、`Bad Speculation`、`Frontend Bound`、`Retiring`、`Backend Bound`、`L3 Bound`、`Mem Bound`、`Latency Bound`、`Bandwidth Bound`）。不写配套的时序表；parser 产出的 timeline dict 未被使用（`resource_report.py:339-398`）。

### `DevKit_Memory` —— 列 `Metric` | `Value` | `Report Count`

| 指标字符串 | 含义 |
|---------------|---------|
| `L1D Miss (%)` / `L1I Miss (%)` | L1 数据/指令缓存缺失率 |
| `L2D Miss (%)` / `L2I Miss (%)` | L2 数据/指令缓存缺失率 |
| `DDR Write (MB/s)` / `DDR Read (MB/s)` | 系统 DDR 带宽 |
| `NUMA{N} L3 Hit Rate (%)` | 每节点 L3 读命中率（动态，每个 NUMA 节点一行） |

不写配套的时序表（`resource_report.py:401-437`）。

### `NUMA_Bandwidth` —— 列 `NUMA Node` | `Read (MB/s)` | `Write (MB/s)`

每个 NUMA 节点一行，解析自 `devkit_mem` 输出。

### `KSys` —— 列 `Metric` | `Value`

| 指标字符串 | 含义 |
|---------------|---------|
| `L2 Miss Latency Max` / `Min` / `Avg` | L2 缺失延迟（周期） |
| `L3 Miss Latency Max` / `Min` / `Avg` | L3 缺失延迟（周期） |
| `IPC` | ksys 的 IPC |
| `Retiring (%)` / `Frontend Bound (%)` / `Bad Speculation (%)` / `Backend Bound (%)` | top-down 分解 |

### `UBWatch_Latency` —— 列 `Metric` | `Value`

NUMA 互连延迟（8 行）：

| 指标字符串 | 含义 |
|---------------|---------|
| `Latency Path` | 路径字符串，如 `N0->N2` |
| `Samples` | 采样数 |
| `Avg Read (ns)` / `Avg Write (ns)` | 平均读/写延迟 |
| `Min Read (ns)` / `Min Write (ns)` | 最小读/写延迟 |
| `Max Read (ns)` / `Max Write (ns)` | 最大读/写延迟 |

### `UBWatch_Bandwidth` —— 互连吞吐

`Chip` | `Ports` | `Avg Write (MB/s)` | `Avg Read (MB/s)` | `Avg Sum (MB/s)` | `Max Write (MB/s)` | `Max Read (MB/s)` | `Max Sum (MB/s)`

每个 chip+port 组一行。

### `Getfre_Summary` —— 每 NUMA 核频率

`NUMA` | `Avg Frequency (MHz)` | `Min Frequency (MHz)` | `Max Frequency (MHz)` | `Sample Count` | `Core Count` —— 每个 NUMA 节点一行。

### `Getfre_NUMA{N}` —— 每核细节（每个 NUMA 一张表，无分隔符：`Getfre_NUMA0`、`Getfre_NUMA1`…）

`Core ID` | `Avg Frequency (MHz)` | `Min Frequency (MHz)` | `Max Frequency (MHz)` | `Sample Count`

> Getfre 默认值（`total_cores`、`numa_nodes`）从宿主机 sysfs 拓扑自动探测；物理核按 `thread_siblings_list` 去重。可用 `getfre_config.yaml`（`GETFRE_CONFIG_PATH`）覆盖。

## 2.4 内嵌 Excel 图表

`resource_report.xlsx` 的图表由 `_add_charts` 在所有表之后添加：

| 图表标题 | 类型 | 锚定表 |
|-------------|------|-------------|
| CPU Top-down Analysis | Pie | `DevKit_TopDown` |
| Memory Bound Breakdown | Bar | `DevKit_TopDown` |
| Cache Miss Rate Comparison | Bar | `DevKit_Memory` |
| Per-VM Memory Composition (Avg) | Bar | `VM_Stats` |

所有时序图（主机 CPU/内存/swap/压力、逐 VM、NUMA、磁盘、host-proc）都在 `host_resources.xlsx`，由 xlsxwriter 原生写入。`--no-charts` 跳过图表阶段，所有表仍写入（`cli.py:211-215`）。

## 2.5 SVG 报告

由 `vm_monitor.export.svg.export_svg_reports` 写出（`--no-svg` 跳过）到 vm_monitor 日志目录的 `svg/` 子目录，与 CSV/xlsx 并列而不弄乱顶层。深色主题（`#07101f` 画布、`#101827` 面板）；调色板 `#60a5fa #f59e0b #fb7185 #4ade80 #c084fc #22c55e #f97316 #38bdf8`。仅当源历史非空时才写对应文件。

| 文件名 | 文档标题 | 面板（标题 → 序列） | 宽度 |
|----------|-----------------|--------------------------|-------|
| `disk_io.svg` | Disk I/O Time Curves | Disk Read Throughput（MiB/s；每设备 `{d} Read`）· Disk Write Throughput（MiB/s；每设备 `{d} Write`）· Disk Busy Utilization（%；每设备 `{d}`，100% 虚线阈值）· ublk Devices（数量） | 1440 |
| `disk_latency.svg` | Disk Latency Time Curves | Disk Queue Depth（每设备 `{d} Queue`）· Disk Avg Latency（await，ms；每设备 `{d} R-await` + `{d} W-await`） | 1440 |
| `host_resources.svg` | Host Resource Time Curves | Host CPU Usage（`CPU`、`IOWait`）· Host Memory Used（GiB；`Used`）· Host Dirty Pages（自动 MiB/GiB/TiB；`Dirty`，dirty-limit 虚线）· Writeback / Cached / Buffers（自动单位） | 1440 |
| `host_pressure.svg` | Host Pressure Time Curves | Page-Cache Pressure（MiB/s；`Scan`/`Reclaim`/`Refault`）· Anonymous / File Cache（自动 MiB/GiB；`Anon`/`File Cache`/`SReclaimable`）· Runnable / Blocked Procs（数量；`Running`/`Blocked`）· Reclaim Stalls（/s；`Alloc stalls`） | 1440 |
| `swap.svg` | Swap Activity Time Curves | Swap Used（自动 MiB/GiB；`Used`）· Swap In/Out Rate（MiB/s；`In`/`Out`）· Swap Cache（自动 MiB/GiB；`Cached`）· Swap Used (cumulative view)（自动；`Used`） | 1440 |
| `numa.svg` | NUMA Time Curves | NUMA Memory Used（GiB；每节点 `Node {n}`）· NUMA CPU Usage（%；每节点 `Node {n}`） | 1440 |
| `vm_total.svg` | VM Total Memory Time Curves | VM Total Memory（GiB；`Total`）· VM Count（数量；`VMs`） | 1440 |
| `cpu.svg` | Host CPU Time Curve | Host CPU Utilization（%；`CPU`、`IOWait`） | 1200 |

- `disk_latency.svg` 仅当至少一个磁盘快照带 `avg_queue_depth` 时写出。
- `host_pressure.svg` 仅当 `host_pressure_history` 非空时写出。
- NUMA SVG 内存从 MB 历史自动换算到 GiB；CPU 为 `%`。

## 2.6 每采样历史字段

每个采样 dict 的内容（驱动上方表列）：

| 历史列表 | 条目键 |
|--------------|------------|
| `disk_history` | `ts`、`disks` → 每设备：`r_mb_s`、`w_mb_s`、`util_pct`、`inflight`、`r_mb`、`w_mb`、`avg_queue_depth`、`read_await_ms`、`write_await_ms`、`r_iops`、`w_iops`、`avg_rq_sz` |
| `numa_memory_history` | `ts`、`nodes` → 每节点：`node`、`total_mb`、`free_mb`、`available_mb`、`swap_cached_mb`、`active_mb`、`inactive_mb`、`anon_pages_mb`、`file_pages_mb`、`used_mb`、`usage_pct`（+ 向后兼容别名 `total`/`used`/`free`/`usage`） |
| `swap_history` | `ts`、`capacity` {`total_mb`、`free_mb`、`used_mb`、`usage_pct`}、`cache` {`cached_mb`、`cached_ratio_pct`}、`activity` {`pswpin_delta`、`pswpout_delta`、`swap_in_rate`、`swap_out_rate`、`pswpin_cumulative`、`pswpout_cumulative`} |
| `host_cpu_history` | 纯 float 列表（无 dict、无 `ts`） |
| `host_mem_history` | `ts`、`used_mb`、`total_mb`、`usage` |
| `host_mem_detail_history` | `ts`、`cached_mb`、`buffers_mb`、`dirty_mb`、`writeback_mb` |
| `ublk_history` | `ts`、`ublk_devices` |
| `host_pressure_history` | `ts`、`page_scan_mib_s`、`page_reclaim_mib_s`、`file_refault_mib_s`、`anon_pages_mb`、`file_cache_mb`、`sreclaimable_mb`、`iowait_pct`、`procs_running`、`procs_blocked`、`direct_reclaim_mib_s`、`allocstall_per_s` |
| `ublk_daemon_history` | `ts`、`cores`（每 daemon CPU 核数；原始 `ublk_cpu_raw.csv`） |
| `hostproc_history` | `ts`、`name`、`cores`、`pss_mb`（原始 `hostproc_cpu_raw.csv`） |
| `vm_total_memory_history` | `ts`、`total_mb`、`vm_count`、`per_numa`（dict）、`swapcache_mb`、`swapcache_per_numa`（dict） |
| `hugepage_per_numa_history` | `ts`、`nodes` → {node_id: {`total_mb`、`free_mb`、`used_mb`、`usage_pct`}} |
| `hugepage_used_history` | 纯 float 列表 |
| `numa_cpu_history` | `defaultdict(list)`，按节点 id → float 列表 |

## 2.7 采集来源与计算公式

`vm_monitor` 从一小组 Linux 伪文件派生自采集指标。下文每个指标都在 `VMMonitorBase.collect_sample()`（或其调用的 helper）内计算。唯一的外部进程是 `/proc/<pid>/numa_maps` 不可读时的 `numastat -p <pid>` 回退（`get_vm_memory_from_numastat`）。所有公式已对照 `vm_monitor/base.py` 校验；符号：

- `_SECTOR_SIZE_BYTES = 512` —— 内核块层 stat 的扇区大小（恒为 512 B，与设备块大小无关）。
- `_BYTES_PER_MIB = 2**20`（1,048,576）—— 注意是 **MiB**，不是十进制 MB。
- `_PAGE_SIZE` —— 宿主机页大小，来自 `os.sysconf("SC_PAGE_SIZE")`（通常 4096）；用于页数 ↔ MiB 换算。
- `_CLK_TCK` —— 每秒时钟滴答数，来自 `os.sysconf("SC_CLK_TCK")`（通常 100 → 1 jiffy = 10 ms）；用于 `/proc/<pid>/stat` 的 utime+stime jiffies → CPU 秒。

### 源文件

| 来源 | 读取字段 | 采集者 |
|--------|-------------|--------------|
| `/sys/block/<dev>/stat` | 字段 0,2,3,4,6,7,8,9,10（reads_completed、sectors_read、read_ms、writes_completed、sectors_written、write_ms、inflight、ms_io、weighted_ms） | `collect_disk_stats` → `_compute_disk_io_rates` |
| `/proc/meminfo` | `Cached`、`SReclaimable`、`Buffers`、`Dirty`、`Writeback`、`SwapCached`、`AnonPages`、`Shmem`、`MemTotal`（kB → /1024 → MB） | `_read_meminfo` |
| `/proc/vmstat` | `pswpin`、`pswpout`、`pgscan_kswapd`、`pgscan_direct`、`pgscan_direct_throttle`、`pgsteal_kswapd`、`pgsteal_direct`、`workingset_refault_file`、`allocstall_<zone>` 变体（原始页计数；`_read_vmstat` 读整个文件，`_compute_pressure_rates` 汇总 `allocstall_*` 键） | `_read_vmstat` |
| `/proc/stat` | `cpu` 行（jiffies，索引 4 = iowait）、`procs_running`、`procs_blocked` | `collect_host_pressure` |
| `/proc/sys/vm/dirty_bytes`、`dirty_background_bytes`、`dirty_ratio`、`dirty_background_ratio` | dirty 限流阈值（只读一次） | `_read_dirty_limits_mb` |
| `/sys/devices/system/node/node{N}/meminfo` | `MemTotal`、`MemFree`、`MemAvailable`、`SwapCached`、`Active`、`Inactive`、`AnonPages`、`FilePages`（kB → /1024 → MB） | `get_numa_nodes_memory` |
| `/sys/devices/system/node/node{N}/cpulist` | 节点上的逻辑 CPU ID | `collect_numa_cpu`（psutil 每 CPU % 按节点核心平均） |
| `/dev/ublkb*`（glob） | 设备数量 | `collect_ublk_count` |
| psutil | `cpu_percent`、`virtual_memory`、`swap_memory` | `collect_host_stats`、`collect_swap_stats` |

> `collect_sample` 每周期**只读一次** `/proc/meminfo`、`/proc/vmstat`、`/proc/stat`，并把解析好的 dict 共享给 `collect_swap_stats`、`collect_host_mem_detail`、`collect_host_pressure` 和常驻 raw dumper（`base.py:2405-2426`）。只有单独调用且 `meminfo`/`vmstat`/`stat` 为 `None` 时，各 helper 才自己读文件。

### 磁盘 I/O（`_compute_disk_io_rates`）

由两次 `/sys/block/<dev>/stat` 快照算每设备速率；`Δ = max(0, current − previous)`（截断，计数器倒退时为 0）。首个采样，以及上一快照中不存在的设备，速率为 0 并带上当前 `inflight`（`base.py:174-209`）。

| 指标 | 公式 |
|--------|---------|
| `Read (MB/s)` = `r_mb_s` | `Δsectors_read × 512 / 2²⁰ / interval` |
| `Write (MB/s)` = `w_mb_s` | `Δsectors_written × 512 / 2²⁰ / interval` |
| `Util (%)` = `util_pct` | `max(0, min(100, Δms_io / 1000 / interval × 100))` —— `ms_io` 是累计忙碌毫秒（≥1 个 I/O 在途）；忙碌秒 / 墙钟秒，截断到 [0, 100%]。 |
| `Inflight` | 当前 `inflight`（字段 8，瞬时值，不是速率） |
| `Queue Depth` = `avg_queue_depth` | `Δweighted_ms / 1000 / interval` —— `weighted_ms` 按队列深度对 I/O 时间加权，因此是区间内平均在途请求数。 |
| `Read Await (ms)` = `read_await_ms` | `Δread_ms / Δreads_completed`（无读完成时为 0）—— 每次完成读 I/O 的平均延迟。 |
| `Write Await (ms)` = `write_await_ms` | `Δwrite_ms / Δwrites_completed`（无写完成时为 0） |
| `Read IOPS` = `r_iops` | `Δreads_completed / interval` —— 每秒完成读 I/O 数。 |
| `Write IOPS` = `w_iops` | `Δwrites_completed / interval` —— 每秒完成写 I/O 数。 |
| `Avg Rq Sz (sectors)` = `avg_rq_sz` | `(Δsectors_read + Δsectors_written) / (Δreads_completed + Δwrites_completed)`（无 I/O 完成时为 0）—— iostat 风格的平均请求大小，单位 512 B 扇区；小 ≈ 随机小 I/O，大 ≈ 顺序 I/O。 |

### Swap（`collect_swap_stats`）

容量/缓存来自 psutil（`swap_memory`）+ `/proc/meminfo`；活动来自 `/proc/vmstat` 页计数增量。

| 指标 | 公式 |
|--------|---------|
| `Swap Used/Free/Total (MB)` | psutil `swap_memory()`（字节 → /2²⁰ → MB） |
| `Swap Cached (MB)` | `/proc/meminfo` `SwapCached`（kB → /1024 → MB） |
| `Swap Cache Ratio (%)` | `SwapCached / SwapUsed × 100`（`SwapUsed = 0` 时为 0） |
| `Swap In Rate (MiB/s)` | `Δpswpin × (_PAGE_SIZE / 2²⁰) / interval` |
| `Swap Out Rate (MiB/s)` | `Δpswpout × (_PAGE_SIZE / 2²⁰) / interval` |

`pswpin`/`pswpout` 是页计数；页大小因子把页换算成 MiB，使速率与 “MiB/s” 标签一致。

> raw-CSV 消费端（`metrics.py:267-272`）固定按 4096 字节/页换算，而不是 `_PAGE_SIZE`；64 KiB 页主机的导出 swap 速率会偏大 16×（live 采集器正确，代码待修）。

### 主机内存明细（`collect_host_mem_detail`）

全部来自 `/proc/meminfo`（kB → /1024 → MB）：

| 指标 | 公式 |
|--------|---------|
| `Cached (MB)` | `Cached + SReclaimable`（页缓存 + 可回收 slab） |
| `Buffers (MB)` | `Buffers` |
| `Dirty (MB)` | `Dirty` |
| `Writeback (MB)` | `Writeback` |

### 页缓存压力（`_compute_pressure_rates` + `collect_host_pressure`）

来自 `/proc/vmstat` 页计数增量；`mib_per_page = _PAGE_SIZE / 2²⁰`。

| 指标 | 公式 |
|--------|---------|
| `Page Scan (MiB/s)` | `(Δpgscan_kswapd + Δpgscan_direct + Δpgscan_direct_throttle) × mib_per_page / interval` |
| `Page Reclaim (MiB/s)` | `(Δpgsteal_kswapd + Δpgsteal_direct) × mib_per_page / interval` |
| `File Refault (MiB/s)` | `Δworkingset_refault_file × mib_per_page / interval` |
| `Direct Reclaim (MiB/s)` | `(Δpgscan_direct + Δpgscan_direct_throttle) × mib_per_page / interval`（阻塞子集；不含后台 `kswapd`） |
| `Alloc Stalls (/s)` | `ΣΔallocstall_<zone> / interval`（按 zone 类型变体 `allocstall_dma`/`_dma32`/`_normal`/`_movable`/`_high`/`_device` 求和；现代 `/proc/vmstat` 没有单一的 `allocstall` 总和）—— 等待回收而停顿的分配请求 |

每个 `Δ` 都截断为 `max(0, …)`，避免计数器回绕（run 中重启主机）产生负速率。

来自 `/proc/meminfo`（同一个 `_read_meminfo()`）：

| 指标 | 公式 |
|--------|---------|
| `Anon Pages (MB)` | `AnonPages` |
| `File Cache (MB)` | `max(0, Cached + Buffers − Shmem)` |
| `SReclaimable (MB)` | `SReclaimable` |

来自 `/proc/stat`：

| 指标 | 公式 |
|--------|---------|
| `IOWait (%)` | `max(0, Δiowait) / Δtotal_jiffies × 100` —— `iowait` 与 `total` 是 `cpu` 行的累计值（jiffies）；增量相对上一采样，即区间内 CPU 花在 `iowait` 上的比例。 |
| `Procs Running` / `Procs Blocked` | `procs_running` / `procs_blocked` 行原值（瞬时计数） |

### 逐 VM & ublk-daemon & host-proc CPU（原始 jiffies —— `vm_cpu_raw.csv` / `ublk_cpu_raw.csv` / `hostproc_cpu_raw.csv`）

这些原始 CSV 存的是**累计** `/proc/<pid>/stat` `utime`+`stime` jiffies（每采样每 VM/daemon/进程一行）；Agent 用增量派生 CPU%——`Per-VM` 表的 `CPU (%)` 列也用相对上一采样的同一 jiffy 增量（数值上即 psutil `cpu_percent()` 的返回），所以原始 jiffies 是权威来源。

> **逐 VM 内存字段的采样频率可能低于 CPU。** `Memory`、`PSS` 和 NUMA 分解来自 `numa_maps` + `smaps_rollup`，成本是一次页表遍历（4 KiB 页约 35 ms/GiB，THP 约 12 ms/GiB，在 192 VM 机群上按 VM 实测）。监控器把这一遍控制在 CPU 预算内（每采样区间单核 25%），并轮转机群：一次完整遍历放不下时，每台 VM 的内存字段每 `stride` 个采样刷新一次，其余采样沿用上次值。CPU% 和 jiffies 每采样都读。小型和 THP 机群能放进预算，每采样都刷新（stride 1，原行为）；stride > 1 时 INFO 记录一次。数据来自内部 192 VM 机群实验。

| 指标 | 公式 |
|--------|---------|
| Per-VM CPU (%) | `Δ(utime + stime) / _CLK_TCK / interval × 100` —— `Δ` 相对同一 `pid` 的上一采样；除以两行 `timestamp` 的真实间隔。`pid` 重启（新 daemon）是新行 → 首个采样为 0%。 |
| ublk-daemon CPU (%) | 同一公式，按 `ublk_cpu_raw.csv` 的 `pid` 分组 |
| Host-proc CPU (%) | 同一 jiffy 增量公式，按 `hostproc_cpu_raw.csv` 的 **(name, pid)** 分组 —— `pid` 重置（进程重启）必须重置增量基线（绝不跨 pid 求差）；各 (name,pid) 段再合并成每个 `name` 一条曲线。`pss_mb` 是 smaps_rollup gauge，直接画（不做 Δ）。 |

> `hostproc_cpu_raw.csv` 仅在设置了 `--host-proc` spec 时写入（无 spec 时采集器是 no-op）。每个 spec = `comm` 或 `comm:cmdline_substr`，跟踪**一个** pid（agentENV server 为 `server:release/server`）。解析依据 `/proc/<pid>/comm`（+ 可选 `/proc/<pid>/cmdline` 子串）；cmdline 匹配是在 NUL 连接的原始字节上做普通子串匹配（与 `spotbox_monitor` 一致），因此 `release/server` 也会匹配 `release/server-foo`。匹配到 >1 个 pid 的 spec 打一次 WARNING（跟踪第一个）；从未找到的 spec 在 `_HOSTPROC_MISS_THRESHOLD` 次连续未命中后打一次 WARNING。

> 多 vCPU 的行可能超过 100%（每核 = 100%；384 核主机饱和于 38400%）。`_CLK_TCK = os.sysconf("SC_CLK_TCK")`（通常 100）。live 逐 VM `cpu_percent` 还会截断到 `[0, 10000]`（`_cpu_percent_from_jiffies`）；只有原始 jiffies 和 raw-CSV 消费端派生的核数不设上限。

### 控制面沙箱状态（`api_state_raw.csv`）

是 gauge 不是计数器——不做 Δ，也没有守卫。bench-core 的 `ApiStateSampler`（`src/bench_core/observability/api_state.py`）在 stress 区间内每 `monitor.interval`（下限 0.5 s）轮询一次 `provider.list_sandbox_states()`，追加一行：`timestamp`、`sandboxes_running`、`sandboxes_paused`、`sandboxes_other`、`sandboxes_total`。状态用 provider 自己的（e2b/aenv：`Sandbox.list()` 的 running+paused；cubesandbox：`Sandbox.list()` 的 dict；sandboxsched：其 manager 的 `list_states()`），归一化为小写的最后一段。

为什么它和 `concurrent_vms` 并存：`concurrent_vms` 数的是活的 VMM **进程**，暂停的沙箱（无进程）或仍在启动的沙箱不可见——进程 gauge 会低估 provider 持有的机队，在超分（pause-and-reuse）run 中最明显。两者在不同瞬间点采样，应视为同一机队的两个视角，而不是对账。没有 list API 的 provider（fake/docker）不写 CSV，`Sandbox states (API)` 图及其两列直接缺席。

### Dirty 限流阈值（`_read_dirty_limits_mb`）

**只读一次**（懒加载，首次 `collect_host_pressure` 时）；在 Dirty 时序曲线上画虚线。

| 指标 | 公式 |
|--------|---------|
| `dirty_background_limit_mb` / `dirty_limit_mb` | 若 `/proc/sys/vm/dirty_bytes > 0`：`dirty_background_bytes / 2²⁰`、`dirty_bytes / 2²⁰`。否则（内核 ratio 模式）：`dirty_background_ratio / 100 × MemTotal`、`dirty_ratio / 100 × MemTotal`（MemTotal 取自 `/proc/meminfo`，MB）。sysctl 不可用时返回 `(0, 0)`。 |

### NUMA 内存（`get_numa_nodes_memory`）

每节点，来自 `/sys/devices/system/node/node{N}/meminfo`（kB → /1024 → MB）：

| 指标 | 公式 |
|--------|---------|
| `Total (MB)` | `MemTotal` |
| `Free (MB)` | `MemFree` |
| `Available (MB)` | `MemAvailable` |
| `Used (MB)` | `MemTotal − MemFree` |
| `Usage (%)` | `Used / Total × 100`（`Total = 0` 时为 0） |

`SwapCached` / `Active` / `Inactive` / `AnonPages` / `FilePages` 原样透传；`Active`/`Inactive` 也会写入 `numa_mem_raw.csv`（`active_mb` / `inactive_mb`），但只有 2.7 节 NUMA 表的列会被画图。

### NUMA CPU（`collect_numa_cpu`）

对每个 `--numa` 目标节点（`target_numa_nodes`，不含自动加入的 remote-borrow 节点），从 `/sys/devices/system/node/node{N}/cpulist` 读逻辑 CPU 列表；`psutil.cpu_percent(percpu=True)` 给出每 CPU %，节点值是该节点核心的**算术平均**（`sum / valid_count`，`valid_count` 排除 psutil 值不可用的核）。

### 自动探测的宿主拓扑

这些本身不是指标，但决定采样哪些设备/节点/核心——列在这里以便公式在任何主机上可复现：

| 探测 | 来源 | 用途 |
|-----------|--------|----------|
| 块设备 | `/sys/block/`，排除 `loop`/`ram`/`sr`/`zram`/`md`/`dm`/`ublk` | `--disks all` 默认目标集 |
| NUMA 节点 | `/sys/devices/system/node/node{N}` | `numa_nodes` 默认值、focus 集构造 |
| 物理核（每节点 / 全宿主） | `node{N}/cpulist` + 每 CPU `topology/thread_siblings_list`（保留最小 sibling ID，使每个物理核只出现一次） | `numa_to_physical_cores`、getfre `total_cores` 默认值 |

### 原始 CSV 消费端：`host_resources.xlsx`

`vm-monitor raw-report <log_dir>`（以及导出步骤的自动钩子）读取 `raw_data/*.csv` 的累计计数器，按增量派生速率，带计数器回绕 + 间隔守卫（`MAX_INTERVAL_S=10s`；`cur<prev` → NaN + WARNING，避免 VM pid 重启 / 设备重挂载产生虚假尖峰），写出 `<log_dir>/host_resources.xlsx`——每个关注点一张表（Host resources / NUMA / Per-VM / Disk IO / HostProc），每张是数据表 + 原生 xlsxwriter LineCharts，共享 `t (s)` 横轴。独立于 `resource_report.xlsx`（独立文件名保留 bench-core 的回收信号）和内存历史（事后可重跑）。PSS（`vm_cpu_raw.csv` 的 `pss_mb`）是 gauge，直接画。

自动钩子在导出阶段**最先**运行（在慢的 SVG/xlsx 步骤之前），只读逐行 flush 的原始 CSV，因此它是导出中途 Ctrl+C / 硬杀时**保证存在**的产物——原始 dumper 每次写都 `fh.flush()`，即使监控器被中断，部分数据也已落盘。

**Ctrl+C / 中断保证（bench-core 编排路径）。** bench-core 在独立 session（`start_new_session`）启动 `vm-monitor`，终端的 Ctrl+C 到 bench-core，不到 `vm-monitor`。bench-core 的 teardown `finally` 调 `monitor.end_stress()`（移除 stress 锁 → `vm-monitor` 退出监控，在 `finally` 中 flush 原始 CSV，先写 host_resources），再 `monitor.wait_for_host_resources(timeout=30)`——只短暂等待快速、纯 CSV 的产物（绝不阻塞在慢的 `resource_report.xlsx` 上）。超时或 `vm-monitor` 已退出时**脱离**（不在导出中途发 SIGTERM）；`vm-monitor` 作为孤儿完成慢的 SVG/xlsx，bench-core 的 atexit 兜底不会回收它。若等待仍拿不到（例如 `vm-monitor` 在导出前被硬杀），WARNING 指向下方的事后恢复命令。

**事后恢复。** `vm-monitor raw-report <log_dir>` 接受 vm_monitor 日志目录（CSV 在 `<log_dir>/raw_data/`）**或** raw_data 目录本身——指向 raw_data 目录不会再拼成 `raw_data/raw_data/`。原始 CSV 始终在盘上（逐行 flush），所以任何中断后都能重新生成 host_resources。

### `host_resources.xlsx` 字段含义

> 本节是 `host_resources.xlsx` 五个 sheet 的中文逐列释义（Host resources / NUMA /
> Per-VM / Disk IO / HostProc），配合上文「原始 CSV 消费端」的构建/中断/恢复机制阅读。
> 所有原始计数器都是内核累积值，消费端按相邻行 `timestamp` 的真实时间差 `dt` 派生为
> 速率/百分比；`Δ` = 本行 − 上一行；首行无基线 → 该行速率为 `NaN`（图表自动跳过）。
> 计数器回卷（`Δ<0`，进程重启/设备重挂载）、时间差异常（`dt≤0` / `NaN`）或采样缺失
> （`dt > MAX_INTERVAL_S=10s`）→ 该行同样置 `NaN`，不再 crash 整张表（这是修复
> `could not convert string to float: '2026-10-10 15:20:02'` 回归的关键守卫）。

#### Sheet 1：Host resources（宿主机总览，最多 35 列）

列按其在表中出现的顺序，依所属折线图分组列出。主机内存构成、swap 水位、页缓存压力、
进程队列都在这一张表内，右侧竖排折线图，自上而下按主题分块（图名顺序 = 阅读顺序）：

1. **内存构成** —— `Host memory` → `Buffers / dirty / writeback` → `Anon vs file cache` →
   `Swap usage`（Gauge，GB）→ `Swap cache`（MB）→ `FC memory (total PSS)` →
   `FC total RSS (GB)` → `VM memory vs FC PSS`
2. **内存压力** —— `Page-cache pressure` → `Alloc stalls` → `Swap in/out`
3. **CPU / 机群** —— `Host CPU` → `CPU cores (ublk + VM)` → `Procs running/blocked` →
   `Concurrent VMs` → `Sandbox states (API)`（有 list API 时）

> 列与图都是**按实际存在的原始数据动态收窄**的：老 raw 目录没有 `memory_mb` 就没有
> `vm_mem_gb`（`VM memory vs FC PSS` 于是退化为单线，与 `FC memory (total PSS)` 重复
> → 整张图丢弃）；后端支持 `list_sandbox_states()` 时（e2b/aenv/cubesandbox）末尾追加
> `Sandboxes running (API)` / `Sandboxes paused (API)` 两列并在最下方加
> `Sandbox states (API)` 图；fake/docker 无列表 API 时这两列两图都不出现。
> 全量数据下 Host resources 表头为 **35 列**（含 `t (s)` / `Timestamp`）+ **16 张图**；只有整列全 `NaN` 的序列会被剔除，
> 不会留下空图或空线。

图表统一 16×8 cm、18 行一个锚点（8 cm ≈ 15 行，余 3 行间隙不重叠），固定在数据表右侧
（隔一空列），不会压住任何数据列。

**主机内存** —— 图 `Host memory`，单位 GB

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `mem_used_gb` | 已用内存（应用 + 内核结构，不含可回收缓存） | `(MemTotal − MemAvailable) / 1024`（`host_mem_raw.csv` 存 MB：`_read_meminfo` 已把 `/proc/meminfo` 的 kB 转 MB 再落盘；MB→GiB） |
| `mem_cache_gb` | 可回收页缓存（page cache + 可回收 slab） | `(Cached + SReclaimable) / 1024`（同上，CSV 存 MB→GiB） |

**主机 buffers / dirty / writeback / 页缓存构成** —— 图 `Buffers / dirty / writeback`
（MB）+ 图 `Anon vs file cache`（MB）

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `buffers_mb` | 内核 buffer cache（原始块设备 I/O 缓冲） | `Buffers`（`host_mem_raw.csv` 已是 MB，直通；勿再 `/1024`） |
| `dirty_mb` | 待回写的脏页（写回磁盘前驻留内存） | `Dirty`（同上，MB 直通） |
| `writeback_mb` | 正在回写中的页 | `Writeback`（同上，MB 直通） |
| `anon_pages_mb` | 匿名页（堆栈等，不可回收、只能 swap） | `AnonPages`（同上，MB 直通） |
| `file_cache_mb` | 文件页缓存（**不含** tmpfs） | `Cached + Buffers − Shmem`（Shmem 缺失按 0） |
| `sreclaimable_mb` | 可回收 slab | `SReclaimable`（同上，MB 直通） |

> 与 `mem_used_gb`/`mem_cache_gb` 拆图：前者是 GB 级，buffers/dirty/writeback 是 MB 级，
> 混在一张图里后者会被压成贴 0 的平线，看不出波动。`Anon vs file cache` 把「不可回收的
> 匿名页」和「可回收的文件页缓存 + slab」画在一起——两条线交叉下行 = 内存真的吃紧（只能
> swap），缓存曲线掉而 anon 平稳 = 只是缓存被回收，不是内存耗尽。

**VM 内存 / FC 内存（总 PSS）** —— 图 `FC memory (total PSS)` + 图 `VM memory vs FC PSS`，单位 GB

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `fc_pss_gb` | 所有 Firecracker microVM 进程的 PSS 之和 | `Σ_vm pss_mb / 1024`（每 VM `pss_mb` 来自 `smaps_rollup`，随 `vm_cpu_raw.csv` 落盘；压测中**不**在采样循环里累加，导出时按每采样时间戳汇总） |
| `fc_rss_gb` | 所有 Firecracker microVM 进程的 RSS 之和 | `Σ_vm rss_mb / 1024`（每 VM `rss_mb` 与 `pss_mb` **同一个** `smaps_rollup` open、一次页表遍历读出——RSS 搭 PSS 的便车零额外 I/O；同样压测结束后导出时汇总） |
| `vm_mem_gb` | 机群映射的 guest 内存总量（不是申报值） | `Σ_vm memory_mb / 1024`（每 VM `memory_mb` 来自 `get_vm_memory_from_numastat`：优先 `/proc/<pid>/numa_maps` 的节点页合计，`numastat -p` / psutil 仅作回退；随 `vm_cpu_raw.csv` 落盘）；老 raw 目录无此列 → 整列与 `VM memory vs FC PSS` 图一起消失 |

> `fc_pss_gb` 是 FC 进程按比例分摊后的总占用；`vm_mem_gb` 是该进程里 guest 实际映射的
> 页数。两者之差 ≈ FC 自身结构、页表与设备模拟等非 guest 映射部分（不是「申报 vs 实际」）。
> 差值随并发 VM 数线性上涨 = 每台 VM 的固定开销在吃内存。

> 用 PSS 而非 RSS：模板/库的共享页在 PSS 里按比例分摊到每个共享者，舰队求和 = 真实边际
> 内存；RSS 会把同一页在每个 FC 进程里各计一次，严重高估 fleet 总占用。这是本仓库的刻意
> 选择。`--no-pss` 时 `fc_pss_gb` 整列消失（列不落盘、不出现在 host_resources.xlsx，而非填 0）；
> 该 flag 只关 PSS 自己的 gauge——RSS 若开启则改走便宜的 `/proc/<pid>/status` VmRSS 读取。
> （`smaps_rollup` 也出 `Rss:`，正常采集时 RSS 搭 PSS 的便车、一次页表遍历同时读出。）

**Swap 水位（gauge）** —— 图 `Swap usage`（GB）+ 图 `Swap cache`（MB）

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `swap_used_gb` | 已用 swap 量 | `(SwapTotal − SwapFree) / 1024`（`host_mem_raw.csv` 存 MB→GiB）；无 swap 时恒 0 |
| `swap_free_gb` | 剩余 swap 量 | `SwapFree / 1024` |
| `swap_cached_mb` | 换出后又换回、仍占着 swap 槽的那部分（重复换出会命中它，省一次写） | `SwapCached`（MB 直通） |
| `swap_cache_ratio_pct` | swap 缓存占「已用 swap」的比例 | `100 × SwapCached / (SwapTotal − SwapFree)`；分母为 0 时置 **0**（没换出过 = 没有缓存可言），源字段缺失时留 `NaN` |

> 这四列是**瞬时 gauge**，不做 Δ（不是速率，没有回卷问题），所以首行即有值。
> 与下面的 `Swap in/out` 分工：gauge 看「水位到哪了、还有多少余量」，速率看
> 「此刻正在换」；水位高但速率 0 = 早先换出的页一直没回来（内存长期紧张），
> 水位攀升 + 速率高 = 正在被挤压。

**页缓存压力** —— 图 `Page-cache pressure`（MiB/s）+ 图 `Alloc stalls`（/s）

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `page_scan_mib_s` | 扫描页速率（kswapd + direct + throttle） | `(Δpgscan_kswapd + Δpgscan_direct + Δpgscan_direct_throttle) × page_size / 2²⁰ / dt` |
| `page_reclaim_mib_s` | 回收页速率（kswapd + direct steal） | `(Δpgsteal_kswapd + Δpgsteal_direct) × page_size / 2²⁰ / dt` |
| `file_refault_mib_s` | 文件页重命中率（回收后再次访问 = 缓存不够） | `Δworkingset_refault_file × page_size / 2²⁰ / dt` |
| `direct_reclaim_mib_s` | 直接回收速率（分配器同步阻塞在回收上的子集，**不含** kswapd；仅列不出图，阻塞信号的图看 `Alloc stalls`） | `(Δpgscan_direct + Δpgscan_direct_throttle) × page_size / 2²⁰ / dt` |
| `allocstall_per_s` | 因等待回收而停顿的分配请求数 /s | `Σ Δallocstall_*`（按 zone 类型求和，旧内核回退到单值 `allocstall`） |

> scan 高 = 内核在主动找可回收页；reclaim 高 = 真的在驱逐；file_refault 高 = 刚回收的页
> 又被要回来 = 缓存尺寸不够工作集。`direct_reclaim` / `allocstall` 是**同步阻塞**信号——
> kswapd 是后台线程，直接回收意味着分配页的进程自己停下来等，`allocstall` 是「进程被内存
> 回收卡住」最接近的内核计数。全部来自 `/proc/vmstat`，由 `_compute_pressure_rates` 派生。

**Swap 进出** —— 图 `Swap in/out`，单位 MiB/s

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `swap_in_mib_s` | 从 swap 读入内存的速率 | `Δpswpin × page_size / 2²⁰ / dt`（`/proc/vmstat`；raw 消费端固定 4096 字节/页，见 2.7） |
| `swap_out_mib_s` | 内存写回 swap 的速率 | `Δpswpout × page_size / 2²⁰ / dt`（同上） |

**主机 CPU** —— 图 `Host CPU`，单位 %

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `cpu_busy_pct` | 非空闲 CPU 占比（**不含** iowait） | `100 × (1 − (Δidle + Δiowait) / d_total)` |
| `cpu_iowait_pct` | iowait 占比 | `100 × Δiowait / d_total` |
| `cpu_user_pct` | 用户态 CPU 占比（含 guest） | `100 × Δuser / d_total` |
| `cpu_sys_pct` | 内核态 CPU 占比（`system`，不含 irq/softirq） | `100 × Δsystem / d_total` |

> `d_total = Δ(user+nice+system+idle+iowait+irq+softirq+steal)`（`/proc/stat` `cpu` 行前 8
> 字段之和；`guest`/`guest_nice` 已含在 user/nice 内，不重复计）。于是
> `cpu_busy% + cpu_iowait% + idle% ≈ 100%`。本表的「busy」**不含** iowait，与某些工具的
> `100 − idle%`（含 iowait）不同。
>
> **iowait 陷阱**：iowait 只在 CPU **既无可运行任务、又有未完成 I/O** 时才计数。负载变重
>（可运行任务变多）会把 iowait「挤掉」，所以 `cpu_iowait_pct` 在繁忙主机上可能不升反降，
> 即使 I/O 争用其实更严重。判断 I/O 瓶颈请看 Disk IO 的 `util%` / `await` 和页缓存压力
> 三列，而不是 iowait。

**CPU 核数（ublk + VM）** —— 图 `CPU cores (ublk + VM)`，单位 核

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `ublk_cores` | 所有 ublk 守护进程占用的 CPU 核数 | `Σ_daemon Δ(utime + stime) / _CLK_TCK / dt`（`_CLK_TCK = 100`） |
| `vm_cores` | **整个 VM 机群**占用的 CPU 核数（单一聚合增量，**非**逐 VM 归一化速率之和） | `Σ_vm Δ(utime + stime) / _CLK_TCK / dt`，其中 `dt` 为**主机采样间隔**（连续 `host_cpu_raw` 时间戳之差，随主机抖动变化，**不是**单 VM 侧间隔）；只累加在两个相邻主机端点都存活的 VM 的 `Δ(utime+stime)`，最后**除一次** |
| `concurrent_vms` | 每个主机采样点的存活+可读 VM 数量（gauge） | 该采样点 `vm_cpu_raw.csv` 中不同 `vm_name` 的行数；过载程度直接可观测项 |

> 三类口径互不混淆，别串到一起：
> - **`vm_cores`（机群速率）**——主机采样区间内的**单一聚合 jiffies 增量**：先把两个端点都存活的 VM 的原始 `Δ(utime+stime)` 求和，再一次性除以 `_CLK_TCK·dt`。**按构造被主机 CPU 上界约束**：VM 进程 CPU ⊆ 主机 CPU，故 `vm_cores ≤ host_busy_cores = (Δtotal − Δidle − Δiowait)/_CLK_TCK/dt`（同一段 `/proc/stat` 即可算，**无需 `nproc`**——在任意机器上事后重算都成立，不像 `os.cpu_count()` 会拿到本机核数而非被监控主机的核数）。这正是取代旧的「逐 VM 归一化速率之和」反模式（旧实现在 NaN 稀疏的 pivot 上 `sum(skipna)`，既会少计也会超计——`vm_cores` max 曾达 808 > 384 物理核）。每行若有 `vm_cores > host_busy_cores × 1.02` 则记一条 WARNING（计数 + 最坏时间戳 + 最坏倍率）；1.02 的 ε 容纳同一次 `collect_sample` 内 host `/proc/stat`（先读）与 VM `/proc/<pid>/stat`（后读）之间几个 ms 的相位偏移。
> - **`concurrent_vms`（gauge）**——每个主机采样点的存活+可读 VM 数量，即**过载程度的直接可观测项**（`vm_cores` 无法表达的那个维度，因为速率与机群规模是两回事）。
> - **Per-VM sheet（明细下钻）**——逐 VM 的 CPU 速率；多 vCPU 的 VM 单台 >1 核是**正常**的（明细，不是机群聚合，故不适用上面的「单一聚合」口径）。
>
> **`vm_cores` 口径取舍（method A）**：只在 VM 于**两个相邻主机端点都存活**时才计入其增量——在一个采样窗**中途**出生或死亡的 VM **不计入**该窗（缺一端基线）。在 exec_ephemeral 高 churn 下这会少计瞬时 VM 的 CPU；那部分残量仍作为交叉校验体现在 `cpu_busy_pct`（主机总占用）里。method B（按时间加权部分窗 jiffies）是后续选项，本次不做。
> `vm_cores` 的 `dt` 是主机采样间隔；`ublk_cores` 的 `dt` 是该 pid 相邻两个 1 s 子采样之间的间隔（按 `<= 主机采样时刻` 取最后一个子采样，与其前一个子采样求差），不是主机端点间隔。`utime`/`stime` 来自 `/proc/<pid>/stat`。

**进程队列** —— 图 `Procs running/blocked`，单位 个（gauge）

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `procs_running` | 可运行（R 状态，含排队等 CPU）进程数 | `/proc/stat` 同行 `procs_running`，瞬时值 |
| `procs_blocked` | 阻塞（D 状态，多为等 I/O/回收）进程数 | 同行 `procs_blocked`，瞬时值 |

> 与 `concurrent_vms`（并发 VM 数）配着看：`procs_running` 持续 > 物理核数 = CPU 排队；
> `procs_blocked` 抬头而 `procs_running` 不高 = 卡在 I/O 或内存回收上（再对照
> `allocstall_per_s`）。

#### Sheet 2：NUMA（每个 NUMA 节点一组列）

这张表把 `resource_report.xlsx` 里原本分开的 **NUMA CPU** 与 **NUMA 内存**时序合到一张表：
每个节点（`node0`、`node1`…）固定一组列，列名带节点前缀，便于直接对照。CPU% 由
`host_percpu_raw.csv` + `numa_cpu_map.csv` 逐 CPU 求 Δ 后按节点求和得出（与 Host resources
的 `cpu_busy_pct` 同一套定义）；内存来自 `numa_mem_raw.csv`（每个节点每采样一行）。

| 列（`<N>` = 节点号） | 含义 | 来源 / 公式 |
|----|------|-------------|
| `NUMA<N> CPU (%)` | 该节点所有 CPU 的非空闲占比（**不含** iowait，与主机口径一致） | `100 × (1 − ΣΔ(idle+iowait) / ΣΔ(total))`，按 `numa_cpu_map` 分节点聚合 |
| `NUMA<N> Used (GB)` | 节点已用内存 | `(MemTotal − MemFree) / 1024`（写入端已算好 `used_mb`，MB→GB） |
| `NUMA<N> Free (GB)` | 节点空闲内存 | `MemFree` |
| `NUMA<N> Available (GB)` | 节点可分配内存（含可回收缓存） | `MemAvailable`；该内核的 node meminfo 若无此字段写 `0`（图表上是一条贴 0 的平线，不是缺失） |
| `NUMA<N> Anon (GB)` | 节点匿名页 | `AnonPages` |
| `NUMA<N> File (GB)` | 节点文件页 | `FilePages` |
| `NUMA<N> SwapCache (MB)` | 节点 swap 缓存 | `SwapCached`（MB 直通） |
| `NUMA<N> Usage (%)` | 节点内存使用率 | `used_mb / total_mb × 100`（`total_mb = 0` 时为 0），由 `get_numa_nodes_memory` 计算后随 `numa_mem_raw.csv` 直通（**不是**内核字段） |

> 图：`NUMA CPU`（每个节点一条）、`NUMA memory used/free`、`NUMA anon vs file`、
> `NUMA swap cache`，每张图按列名后缀自动收集所有节点的序列。
>
> **不重复采集**：NUMA 的内存总量与 Host resources 的 `mem_used_gb` 是不同的口径（前者按
> 节点物理归属、后者是全机 `MemTotal − MemAvailable`），因此两边都保留原样导出，**不做**
> 「把节点分块塞进 Host resources」的重复列；要看全机总量去 `Host resources`，要看跨节点
> 倾斜来这张表。同理 NUMA CPU% 是由逐 CPU 计数派生的**另一条链**，不是 `cpu_busy_pct` 的
> 拆分——两者偶有小差异来自采样相位（`/proc/stat` 聚合行 vs 逐 CPU 行读取时刻不同）。

#### Sheet 3：Per-VM（宽表：每采样一行、每 VM 一列）

行 = 主机采样点（`t (s)`）；列 = 按平均 CPU 选出的 top-K（K=`MAX_VM_SERIES`=8）个 VM 的 CPU 核数
（`Δ(utime+stime)/_CLK_TCK/dt`），其余 VM 求和为**额外一列** `other`（不是一行）。表中不写 `vm_name`/`pid`（这两列只在 `vm_cpu_raw.csv`）；PSS/RSS 各为下方独立表（同一 VM 列集，`pss_mb` / `rss_mb` 同一 `smaps_rollup` open 读出），`--no-pss` / `--no-rss` 时对应整块消失。本 sheet 是 Sheet 1 `fc_pss_gb` /
`fc_rss_gb` / `vm_cores` 的明细下钻——想看是谁在吃内存/CPU 时用它。

#### Sheet 4：Disk IO（每块磁盘）

每块物理盘（`--disks` 或自动发现，排除 loop/ram/sr/zram/md/dm/ublk）的每采样点速率。最多保留 16 块（`_MAX_DISK_DEVICES`，按末次 `sectors_read+sectors_written` 取最忙的），其余丢弃并 WARNING。

| 列 | 含义 | 公式 |
|----|------|------|
| `r_mb_s` / `w_mb_s` | 读 / 写吞吐（MB/s） | `Δsectors_read×512/2²⁰/dt` / `Δsectors_written×512/2²⁰/dt` |
| `util_pct` | 利用率（有 I/O 在途的时间占比，0–100） | `clamp(Δms_io/1000/dt×100, 0, 100)` |
| `avg_queue_depth` | 平均在途请求数 | `Δweighted_ms/1000/dt` |
| `read_await_ms` / `write_await_ms` | 单次读 / 写平均延迟（ms） | `Δread_ms/Δreads_completed` / `Δwrite_ms/Δwrites_completed` |
| `r_iops` / `w_iops` | 读 / 写 IOPS | `Δreads_completed/dt` / `Δwrites_completed/dt` |
| `avg_rq_sz` | 平均请求大小（扇区） | `(Δsectors_read+Δsectors_written)/(Δreads+Δwrites)` |
| `inflight` | 当前在途请求数（瞬时 gauge，不做 Δ） | `/sys/block/<dev>/stat` 第 9 字段直通 |

> `ms_io` 是「至少 1 个 I/O 在途」的累计毫秒，`util_pct` 接近 100% = 磁盘饱和；
> `avg_queue_depth` 高 = 排队；`await` 高 = 单次 I/O 慢。多盘同时高 = 存储成瓶颈。
> `avg_rq_sz` 小 ≈ 随机小 I/O，大 ≈ 顺序 I/O。数据来自 `/sys/block/<dev>/stat`。
> `inflight` 是唯一不做 Δ 的列：首行即有值，计数器回卷的那个区间也不置 `NaN`（gauge 无需基线）。
> 图：`Disk r/w MB/s`、`Disk util %`、`Disk await`、`Disk queue depth / inflight`、
> `Disk IOPS`（每块盘一组序列，按列后缀自动匹配）。
> 表头与图例是 `<device> Read (MB/s)` 这样的可读标签（内部列名仍是 `<device>_r_mb_s`）。

#### Sheet 5：HostProc（按名字跟踪的宿主进程）

仅当 `--host-proc` / `monitor.host_procs` 有配置时生成：每个命名进程（`name`，按
`comm[:cmdline]` 解析 pid）一条 CPU 核数曲线（`Δ(utime+stime)/_CLK_TCK/dt`，按
`(name, pid)` 分组，pid 重启不跨 pid 求差）和一条 PSS（GB）曲线。

#### 时间戳与 Δ 守卫

- 原始 CSV 的 `timestamp` 是带亚秒的 wall-clock 字符串（`2026-10-10 15:20:02.123456`）。
  1s 亚采样的 ublk/disk 写 `.%f`——否则亚秒样本会撞进同一整秒 → 重复时间戳 → `sub_dt=0`
  → Δ 守卫把整列 NaN 化。消费端 `_ts_to_epoch` 归一化为浮点 epoch 秒：强制
  `datetime64[us]` → int64 微秒 → `/1e6`，**保留亚秒分数**（整秒采样的 host CSV 分数为 `.0`，
  行为不变）；对 `datetime64` 单位无关（避免不同 pandas 构建存 `[ns]`/`[us]` 导致速率 1000×
  偏差——`cpu_busy%` 因 dt 在比式里相消而侥幸正确，但 ublk/swap/disk 速率会全错）。
- 每个速率列都过 Δ 守卫：`Δ<0`（计数器回卷/进程重启）或 `dt≤0`/`NaN`/`dt>10s`（采样
  缺失）→ 该行置 `NaN`，不污染后续均值/图表，也不 crash 构建。

### 2.8 关闭采集器（`--no-X`、`monitor.skip`）

默认所有 `/proc` 资源采集器都运行（向后兼容）。用 `--no-<collector>` 显式关闭（默认开；关闭后优雅降级——对应历史为空，时序表/SVG 省略，`Summary` 该行为 0）。VM 探测（`get_vms_realtime` + 逐 VM 记录循环）始终开启；只有辅助资源采集器可切换。

| `--no-X` flag | 采集器 / 子工具 | 关闭后省略 |
|---|---|---|
| `--no-hugepage` | `collect_hugepage_stats` | Hugepage 行（Summary） |
| `--no-numa-cpu` | `collect_numa_cpu` | NUMA_Overview CPU% |
| `--no-host-stats` | `collect_host_stats` | Summary `Host Avg/Peak Memory` 行省略；只要 `host_cpu_raw.csv` 存在，`Host Avg/Peak CPU` 仍保留。CPU/内存序列从 `host_resources.svg` 和 `cpu.svg` 消失；detail/pressure 历史存在时这些文件仍会写。Host resources 的 CPU/内存列保留（raw CSV 派生）。 |
| `--no-swap` | `collect_swap_stats` | `swap.svg`；`resource_report.xlsx` Summary 的 swap 行**整行省略**（不是填 0）。Host resources 的 `swap_*` 列保留（由始终落盘的 `host_mem_raw.csv` / `host_vmstat_raw.csv` 派生）。 |
| `--no-host-mem-detail` | `collect_host_mem_detail` | Summary `Dirty Avg`/`Dirty Peak`/`Writeback Peak` 变 0，dirty/writeback 序列从 `host_resources.svg` 消失；Host resources 的 cached/buffers/dirty/writeback 列保留（raw CSV 派生）。 |
| `--no-pressure` | `collect_host_pressure` | `host_pressure.svg`；Summary `Page Scan Peak`/`Page Reclaim Peak`/`File Refault Peak` 变 0。Host resources 的压力列保留（raw CSV 派生）。 |
| `--no-numa-memory` | `get_numa_nodes_memory` | `numa_mem_raw.csv` + Host resources 的 NUMA 内存列；内存序列从 `numa.svg` 消失（只要 NUMA CPU 历史还在，文件仍会写）。 |
| `--no-vm-total` | `collect_vm_total_memory` | `vm_total.svg`（以及 summary.csv 的 `VM Total Memory` 行）。Host resources 的 `vm_mem_gb` 保留（由始终落盘的 `vm_cpu_raw.csv` `memory_mb` 派生）。 |
| `--no-disk` | `collect_disk_stats` | `disk_io_raw.csv` + Disk IO 表 + `disk_latency.svg`；只要 `ublk_history` 存在，`disk_io.svg` 仍会写（只剩 ublk Devices 面板）。 |
| `--no-ublk` | `collect_ublk_count` | `ublk_history`（Summary `ublk Devices Peak` 和 `disk_io.svg` 的 ublk 面板）。`ublk_cpu_raw.csv` / `ublk_cores` 由 `--no-ublk-daemon` 控制，不是这个 flag。 |
| `--no-ublk-daemon` | `collect_ublk_daemon` | `ublk_cpu_raw.csv`；Host resources 的 `ublk_cores` 是全 NaN（空白列，`CPU cores (ublk + VM)` 图中 ublk 线被丢弃）。 |
| `--no-hostproc` | `collect_host_procs` | `HostProc` 表（`host_resources.xlsx`）+ `hostproc_cpu_raw.csv` |
| `--no-pss` | 跳过逐 VM smaps_rollup 遍历（`_read_pss_rss_mb`） | `fc_pss_gb` 列 + Per-VM PSS 块**省略**（列消失，不填 0）；raw `vm_cpu_raw.csv` 仍保留空的 `pss_mb` 列。`--no-rss` 未设时 RSS 回落到便宜的 `/proc/<pid>/status` VmRSS 读取，故 `fc_rss_gb` 保留 |
| `--no-rss` | `_read_heavy_vm_fields` 中逐 VM `rss_mb` 键的开关（共享的 `_read_pss_rss_mb` open 之后） | `fc_rss_gb` 列**省略**（消失）；同一次 smaps_rollup open 里的 PSS 不受影响，故 `fc_pss_gb` 保留 |
| `--no-devkit-mem` | `devkit_mem` 子工具 | DevKit_Memory / NUMA_Bandwidth |
| `--no-devkit-topdown` | `devkit_top_down` 子工具 | DevKit_TopDown |

devkit 拆开关是必要的：两个子工具共用 `devkit_path`，`.env` 路径控制无法只跑其中一个。其他外部 profiler（ksys / ub_watch / getfre）仍由 `.env` 路径控制（路径缺失即跳过）。

`ublk`、`ublk_daemon`、`disk` 是独立历史。只关 `disk` 时 ublk 设备数和 daemon 核数采样仍保留（在 `ublk_history` / `ublk_daemon_history` 和 `ublk_cpu_raw.csv`），且仍出现在 `Host resources` 表（`ublk_cores`），因为该表从原始 CSV 派生而非 `disk_history`。`ublk_daemon` 在无 `uvm-ublk-daemon` 的主机上优雅降级：不创建 `ublk_cpu_raw.csv`，Host resources 的 `ublk_cores` 是全 NaN（空白）列，ublk 图线被丢弃——不是补 0。

从 bench-core 侧，同样的开关通过一个 `monitor.skip` 列表（连字符 stem）转发：

```yaml
monitor:
  skip: [swap, hugepage, devkit-mem]   # -> vm-monitor --no-swap --no-hugepage --no-devkit-mem
```

优先用 YAML 列表；逗号串（`skip: swap, hugepage`）也接受（去空白）。未知名字记录
`Unknown collector name: <name>, skip ignored` 后丢弃——绝不静默 no-op，也绝不因笔误 crash。

被关闭的采集器在 `Summary` 中为 0 表示「没有采到样本」（采集器从未运行），单看导出值无法与「指标确实为 0」区分——看对应时序表是否存在即可分辨（表缺席 = 未采集）。例外：设置 `--no-swap` 时 Summary 的 swap 行整行省略（不是填 0）。

---

## 3. 用指标定位瓶颈

### CPU 瓶颈
- `bench_core`：引擎不产出 CPU TopDown——看任务 `Avg Latency` + `P99 Latency`、`[Round Comparison]` 的 `Tail` 列（尾延迟比），以及创建耗时的 P95/P99 来定位生命周期回归。
- `vm_monitor`：`DevKit_TopDown` 的 `Backend Bound (%)` / `Bad Speculation (%)` 高；`KSys` 的 `IPC` 低；`Summary` 的 `VM Avg CPU` / `VM Peak Total CPU` 高。

### 内存 / 缓存瓶颈
- `vm_monitor`：`DevKit_TopDown` 的 `Mem Bound (%)` / `L3 Bound (%)` 高；`DevKit_Memory` 的 `L2D/L1D Miss (%)` 高；`KSys` 的 `L2 Miss Latency Avg` / `L3 Miss Latency Avg` 高；`Summary` / Host resources 表的 `Dirty Peak` / `Writeback Peak` 上升。

### NUMA / 互连
- `vm_monitor`：对比 `NUMA_Bandwidth` 的每节点 `Read (MB/s)` / `Write (MB/s)`；`UBWatch_Latency` 的 `Avg Read (ns)` / `Avg Write (ns)` 高；host_resources NUMA 表的每节点 `NUMA{N} Usage (%)` 漂移（`numa.svg` 画的是 NUMA memory used 和 NUMA CPU usage，不是 usage %）。

### 磁盘 I/O
- `vm_monitor`：`{dev} Util (%)` 高 + `{dev} Read/Write Await (ms)` 上升 + `{dev} Queue Depth`（Disk IO 表 / `disk_io.svg` / `disk_latency.svg`）；`Summary` 的 `Disk Write Peak`。

### Swap / 内存压力
- `vm_monitor`：`Swap In/Out Rate` + `Swap Cached` 上升（Host resources 表 / `swap.svg`）；`Page scan (MiB/s)` / `Page reclaim (MiB/s)` / `File refault (MiB/s)` 高（Host resources / `host_pressure.svg`），或 Summary 的 `Page Scan Peak` / `Page Reclaim Peak` / `File Refault Peak`；`Summary` 的 `Swap Peak Usage %`。

### 沙箱生命周期（引擎）
- `bench_core`：`--create-only` 的 `create_elapsed` vs `ready_check_elapsed` 的 P95/P99 定位启动成本；工作流 `Verify Success:`（coding）和 `Success Rate:` + `Tail` 列（尾延迟比；browser/document）定位任务回归。

---

## 相关文档

- [vm-monitor 使用指南](../guide/vm-monitor-usage-zh.md)：devkit / ksys / ub_watch / uprof / getfre 的 `.env` 路径与开关。
- [bench-core 使用指南](../guide/bench-core-usage-zh.md)：`bench-core` 安装 → 配置 → CLI → 清理 → 排错。
- [E2E Bench 指南](../guide/e2e-bench-zh.md) / [MicroBench 指南](../guide/micro-bench-zh.md)：两条测量线的场景与用例。