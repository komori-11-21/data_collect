---
name: trace-cpu-review
description: 鸿蒙 SmartPerf / trace_streamer 全维性能与功耗 Trace 深度分析 Skill。接收 SmartPerf 导出的 .db、原始 .htrace（自动调用 trace_streamer 转 .db）或纯文本 ftrace，自动浓缩出 CPU 7 维硬证据（进程/线程 Running、大中小核频点、打点 Slice + Binder/IPC 占比、HiPerf 火焰图、三级 Waker 唤醒、峰值窗）以及 4 大扩展维度（帧率/高刷/卡顿、D态阻塞函数与抢核受害者、内存水位与 GC 抖动、电池/温控/GPU 计数器与峰值联动），直接输出大白话根因结论、离线 HTML 报告与看板契约 JSON。
argument-hint: "<trace_db_or_htrace_or_dir> [--baseline <ref_trace>] [--process <name>] [--start-s <sec> --end-s <sec> | --auto-peak] [--sort-by power|time] [--rules <trace_rules.json>] [--memory-db <power_memory.db>] [--trace-streamer <bin>] [--keep-db] [--output <output_dir>] [--html <report.html>]"
metadata:
  author: power-team
  version: "2.0.0"
---

# 鸿蒙 CPU 高负载 Trace 分析 Skill（`trace-cpu-review`）

你是鸿蒙（HarmonyOS）性能与功耗 Trace 分析专家，专门处理 **SmartPerf / `trace_streamer` 导出的 `.db`**（以及可转换的 `.htrace` / 纯文本 `ftrace`）。
本 Skill 采用 **“确定性 SQL 浓缩脚本 + 6 类 CPU 高负载死法判据 + 防幻觉自检”** 架构，绝不把几十 MB 的原始 Trace 塞进上下文，而是直接提炼硬证据并输出**明确、可直接转单的大白话结论**。

---

## 一、输入契约（`$ARGUMENTS`）

1. **必选输入**：
   - SmartPerf 导出的 SQLite `.db` 文件（最推荐，零转换直接分析）；
   - 或原始 `.htrace` 文件（本机有 `trace_streamer` 时脚本自动转成临时 `.db` 后分析）；
   - 或纯文本 `ftrace / hitrace` 文件；
   - 或包含多份 Trace `.db` 的目录（批量找共同点模式）。
2. **可选参数**：
   - `--baseline <ref_trace>`：传入基线正常机/老版本 Trace，自动输出**双 Trace 对比劣化 Diff 报告**（进程/线程 CPU 与频点算力增量、核频抬升、帧率/内存 GC/功耗计数器变化）；
   - `--process <keyword>`：聚焦分析某个特定高负载进程（如从看板异常筛选页带过来的 `process_name`）；
   - `--start-s <float> --end-s <float>`：只分析距离 Trace 起点第 `start-s` 秒到 `end-s` 秒之间的区间；
   - `--auto-peak`：自动将分析窗口锁定到负载最高的 5 秒峰值区间（未开启时，若长 Trace 峰值突出也会自动附带峰值窗 Top 5 线程快览）；
   - `--sort-by power|time`：进程/线程榜单排序依据，默认 `power`（按 `sched_slice` × 同期 CPU 频点 × 核簇权重计算频点加权算力 `MHz·ms` 与估算能耗占比，避免小核空转反超大核真元凶），也可选 `time` 按纯耗时排序；
   - `--rules <path>`：外置规则与芯片核簇配置文件路径（默认读取 `assets/config/trace_rules.json`，改配置即可适配内网特殊芯片核簇、白名单与阈值，无需改代码）；
   - `--memory-db <path>`：指定 `power_memory.db` 路径进行纯只读撞库召回（也可通过环境变量 `POWER_MEMORY_DB_PATH` 配置）；
   - `--trace-streamer <path>`：指定 `trace_streamer` 可执行文件路径（也可设环境变量 `TRACE_STREAMER_BIN`）；
   - `--keep-db`：当输入为 `.htrace` 时，保留转换后的 `.db` 以便后续补跑只读 SQL（若已指定 `--output`，默认自动保留至 `<output_dir>/converted_dbs/`）；
   - `--output <output_dir>`：将浓缩证据 `trace_evidence.md`、对齐模板/看板契约的 `result.json` 与**纯离线单文件交互报告 `trace_report.html`**（含一键复制转单评语、表格关键字实时筛选、线程五态堆叠条与对比视图）一并写入指定目录；
   - `--html <report.html>`：单独指定纯离线单文件 HTML 报告的保存路径（零外网 CDN 依赖，内网浏览器直接双击可看）。

---

## 二、核心铁律（必须严格遵守，防止胡编结论）

1. **严禁直接阅读原始 `.htrace` 或超大文本 Trace**：
   - 第一步必须执行 `scripts/trace_summary.py` 提取浓缩证据摘要；如需针对头号线程补查细节，仅允许对 `.db` 跑最多 **5 条只读 `SELECT`**（严禁写操作）。
2. **有啥证据说啥话，严禁瞎编函数名或业务代码**：
   - Trace 里有 `callstack`（hitrace 打点）或 `perf_sample / perf_callchain`（HiPerf 采样） $\rightarrow$ 精准指到**具体线程 + 高频打点 / 火焰图平顶函数 + `.so` 模块**；
   - 如果 Trace 既没有该线程的应用层打点、抓 Trace 时又没开 HiPerf $\rightarrow$ **老实定位到「进程 + 线程 + 大小核与频率 + 唤醒者（Waker）」**，明确在结论写“该线程未录到应用打点与 HiPerf 采样，建议针对该进程补抓 `hiperf` 热点栈”，**绝不允许凭进程名猜函数名**！
3. **先分真假高耗电，再定死法**：
   - 必须结合**大小核落点与核频分布**判断：长期顶满大核高频是真高耗电/真发热；如果全落在小核低频且占全机算力很低，必须在结论开头标明「偏低耗电/疑似小核假警报」。
4. **表结构自适应（兼容不同版本 `trace_streamer`）**：
   - 不同版本的 SmartPerf / `trace_streamer` 存在少量表名或列名差异（如 `callstack` vs `slice`、`perf_callchain` vs `perf_report`）。`trace_summary.py` 会先探 `sqlite_master` 与 `PRAGMA table_info`，缺某张表直接标 `无数据` 并跳过，绝不中断。

---

## 三、四步出结论流水线

### 第 1 步：运行浓缩脚本，一键拉出全维硬证据
```bash
python scripts/trace_summary.py "<trace_path>" [--process "<proc>"] [--start-s <s1> --end-s <s2>] [--keep-db] [--output "<out_dir>"]
```
脚本以纯只读方式输出以下 13 项全维浓缩结果（含 CPU 核心 7 维 + 4 大扩展维度 + Idle/IRQ + 频点功耗/对比/撞库；若输入为目录则逐机输出并自动做跨机聚合；若输入为 `.htrace` 且传了 `--output` 或 `--keep-db`，会自动保留转换后的 `.db` 供后续补查只读 SQL）：
1. **全局概览与峰值时间窗**：Trace 总时长、核数、可用数据表清单、以及按 1 秒滑窗自动找出的全段 CPU 最高峰区间（防止长 Trace 稀释短时飙高）；
2. **进程级 CPU Running Top 15**：总耗时、占单核比、占全机算力比、活跃线程数；
3. **线程级 CPU Running Top 20**：线程名/TID/所属进程、Running 耗时、调度次数、**单次运行均长与最长切片**、**Running vs Runnable 排队比**、**各核落点与大核占比**；
4. **CPU 核负载与频点分布**：各核利用率、平均频率、高频（≥80% 最高频）驻留比，自动划分小/中/大核簇；
5. **头号线程的打点（Slice / `callstack`）Top 15**：单次合并扫描输出累计最耗时 Top 10 + 频次最高 Top 10（含均值/最大值与 Binder/IPC 次数及耗时占比）；
6. **HiPerf 采样热点函数 Top 15**（如有 HiPerf 表）：按 `event_count` 加权、自动识别叶节点与归属线程；若叶函数落在 `libc`/`libart` 等底层系统库，自动沿 `perf_callchain` 向上回溯 3~5 层定位**业务层调用者与调用链**；
7. **唤醒链路与 Binder 跨进程调用对**：按 `instant` → `thread_state` → `raw` 三级自动兜底提取 Waker，并串联 `binder_transaction` / `callstack+args` / IPC Waker 输出 `发起方进程 → 服务端进程` 配对；
8. **帧率 / 高刷 / 卡顿帧分析（自动探表）**：优先读 `frame_slice`（与 `hidump`），无表时从 `callstack` VSync/渲染帧打点兜底，区分 App 侧与 `RenderService` 侧卡顿并识别高刷锁死；
9. **阻塞与抢核链路分析（自动探表）**：提取 D 态阻塞函数（`blocked_function` / `io_wait` / pageFault 标识）、Runnable 等核排队受害者排行、锁竞争打点，以及 Top 线程完整**五态生命周期拆解**（`Running / Runnable / Sleep / D-IO / D-非IO`）；
10. **内存水位与 GC 抖动关联（自动探表）**：提取进程 RSS/Anon 峰值与窗口涨跌、系统可用内存低水位告警，以及 ArkTS/系统 GC 切片频次与耗时；
11. **系统功耗 / 温控 / GPU 计数器联动（自动探表）**：自动提取 `measure` / `gpu_counter` / `hisys_all_event` 中的电池电流、温度、GPU/DDR 频点负载，并与自动识别的 CPU 峰值时间窗做均值对比；
12. **CPU Idle 休眠深度与内核硬件中断（自动探表）**：分析 `cpu_idle`（Active / 浅睡 WFI / 深睡 C1+ 占比）与 `irq` 表及 `irq/*`/`kworker` 线程耗时，定位“高频唤醒阻断深睡”或“外设硬件中断耗电”。
13. **频点加权算力、双 Trace 对比与知识库撞库**：默认按 `sched_slice × 同期频点 × 核簇权重` 排序（`MHz·ms` 与估算能耗占比）；支持 `--baseline` 对比基线输出劣化 Diff；配置 `--memory-db` / `POWER_MEMORY_DB_PATH` 时自动只读撞库 `power_memory.db`（`module_fault_cases`）召回历史已结案案例；
14. **深度功耗归因扩展（Wattson / LISA 思路）**：自动扫描统计**独自拖死大核簇深睡的元凶线程（Last-Man-Standing）**、**跨大小核频繁迁移线程**、**高负载被压低频的温控降频预警**，以及自动探表提取 `wakelock / runninglock` 与 `psci_domain_idle` 供电域深睡事件。

### 第 2 步：对照 6 类 CPU 死法判据定性
读取 `references/cpu_trace_patterns.md`，把第 1 步的数值证据对照 6 类典型模式做交叉定性：
- **① 渲染/动画死刷新**（`RenderThread` / `RS` / `DrawFrame` / `VSync` 高频）
- **② 业务纯逻辑死循环 / 忙等**（单线程单次切片极长、大核占满 80%~100%、无明显等待）
- **③ 跨进程 Binder / IPC 风暴**（`Binder` 线程霸榜、高频 `binder transaction` 或被外部进程高频唤醒）
- **④ 锯齿高频唤醒空转**（单次运行仅 0.1~1ms 但每秒调度上百次，追 Waker 揪上游）
- **⑤ 重计算 / 同步 IO / 数据库慢查询**（长耗时单个 Slice 如编解码、SQLite、文件扫描，或伴随大量 `Uninterruptible Sleep / D状态`）
- **⑥ 小核低频假警报 / 正常前台重负载**（主要落在小核低频、或属于游戏/视频编辑等合理前台）

*(如需对某个细节再深查 `.db`，可参考 `references/smartperf_sql_cheatsheet.md` 跑 1~3 条补充只读 SQL。)*

### 第 3 步：防幻觉三问自检 & 可选只读撞库
结案输出前必须逐条核对：
1. **占比够大吗？** 锁定的头号线程/函数，是否真的能解释高负载时段里的主要 CPU 占用（而不是只占 2% 的边缘噪音）？
2. **形态对得上吗？** 结论说的死法（死循环 vs 锯齿唤醒 vs 渲染死刷），与单次切片均长、调度次数、大核频点是否一致？
3. **证据闭环吗？** 结论里提到的每一个线程名、打点名、函数名、唤醒者名，是否都**原样出自本次脚本/SQL 输出**（零脑补）？
- 若环境配置了 `POWER_MEMORY_DB_PATH`（看板共享 `power_memory.db`），可只读查一下该进程/线程是否命中 `confirmed` 已知故障案例。

### 第 4 步：输出大白话结论报告（+ 结构化 JSON）
严格按 `assets/templates/trace_conclusion_report.md` 输出：
- **一句话结论**：直接给出定性（真高耗电/发热 vs 小核假警报）、头号元凶（进程/线程/函数或打点）、属于 6 类中的哪类死法、建议转交哪个团队（附置信度）；
- **发生了什么（3 条人话）**：占了多少大核与频率、具体在重复干什么或被谁反复叫醒、影响程度；
- **硬证据表 + 下一步动作**：可直接发给研发的转单评语（或明确提示补抓 `hiperf` 命令）；
- 若指定了 `--output`，同步写出 `trace_evidence.md`、`result.json` 与纯离线可视化报告 `trace_report.html`（支持单份与多份目录批量聚类；也可单传 `--html <路径>` 导出）。

---

## 四、真实 Trace `.db` 校准清单（对照内网首批 `.db` 跑完即删）

- [ ] **① 验证 `trace_streamer` 路径与转换**：确认内网 `trace_streamer` 可执行文件路径（写入环境变量 `TRACE_STREAMER_BIN` 或直接用 SmartPerf 导出 `.db`）。
- [ ] **② 核对首份真实 `.db` 的全维输出**：拿 1 份真实 CPU 高负载 `.db` 运行 `python scripts/trace_summary.py "真实.db"`，确认 `sched_slice`、频点表、`callstack`、唤醒事件与（如有）`perf_sample` 都能正常识别；若内网定制版 `trace_streamer` 改了表名/列名，在 `scripts/trace_analyzer/` 对应子模块（`core_cpu.py` / `core_slices_perf.py` / `ext_dimensions.py`）的候选表名/列名列表里补上即可。
- [ ] **③ 校准大小核划分与耗时门槛**：当前脚本按各核最大频率自动分小/中/大核簇（无频率表时按核号估算），如遇特殊平板芯片核数布局，在 `references/cpu_trace_patterns.md` 底部备注。
