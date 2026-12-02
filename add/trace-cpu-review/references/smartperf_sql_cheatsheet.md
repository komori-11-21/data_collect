# SmartPerf / `trace_streamer` 常用只读 SQL 速查表

> **用途**：
> 1. 日常在 SmartPerf Host 左侧 **`Query (SQL)`** 窗口直接复制粘贴运行，5 秒拉出 CPU 高负载榜单（不用肉眼来回缩放泳道）；
> 2. 作为 `trace-cpu-review` Skill 在脚本输出之后做补充定向深查时的参考模板。
>
> **版本差异提醒**：不同版本 `trace_streamer` 偶有列名微调（例如 `thread.itid` vs `thread.id`、`sched_slice.itid` vs `sched_slice.utid`、`callstack` vs `slice`、`measure.value` 频率单位是 `kHz` 还是 `Hz`）。若某条 SQL 报 `no such column`，先执行第 0 条探表语句核对真实列名即可；自动化脚本 `scripts/trace_summary.py` 已内置自适应探测。

---

## 0. 先探表结构（遇到列名报错先跑这条）

```sql
SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name;
-- 查看单表真实列名示例：
-- PRAGMA table_info(sched_slice);
-- PRAGMA table_info(callstack);
```

---

## 1. 进程级 CPU Running 耗时 Top 15（先抓头号进程）

```sql
WITH bounds AS (
    SELECT MIN(ts) AS min_ts, MAX(ts + dur) AS max_ts FROM sched_slice
)
SELECT
    COALESCE(p.name, '(unknown)') AS process_name,
    p.pid,
    COUNT(DISTINCT s.itid) AS active_threads,
    COUNT(*) AS sched_count,
    ROUND(SUM(s.dur) / 1e6, 2) AS running_ms,
    ROUND(SUM(s.dur) * 100.0 / NULLIF(b.max_ts - b.min_ts, 0), 2) AS pct_of_one_core
FROM sched_slice s
JOIN thread t ON s.itid = t.id
LEFT JOIN process p ON t.ipid = p.id
CROSS JOIN bounds b
WHERE s.dur > 0 AND COALESCE(t.tid, -1) != 0
GROUP BY p.id
ORDER BY running_ms DESC
LIMIT 15;
```

---

## 2. 线程级 CPU Running Top 20（含单次切片均长 & 最大切片，区分死循环 vs 锯齿唤醒）

```sql
WITH bounds AS (
    SELECT MIN(ts) AS min_ts, MAX(ts + dur) AS max_ts FROM sched_slice
)
SELECT
    COALESCE(p.name, '(unknown)') AS process_name,
    COALESCE(t.name, '(unnamed)') AS thread_name,
    t.tid,
    COUNT(*) AS sched_count,
    ROUND(SUM(s.dur) / 1e6, 2) AS running_ms,
    ROUND(SUM(s.dur) * 100.0 / NULLIF(b.max_ts - b.min_ts, 0), 2) AS pct_of_one_core,
    ROUND(AVG(s.dur) / 1e6, 3) AS avg_slice_ms,
    ROUND(MAX(s.dur) / 1e6, 2) AS max_slice_ms
FROM sched_slice s
JOIN thread t ON s.itid = t.id
LEFT JOIN process p ON t.ipid = p.id
CROSS JOIN bounds b
WHERE s.dur > 0 AND COALESCE(t.tid, -1) != 0
GROUP BY t.id
ORDER BY running_ms DESC
LIMIT 20;
```

> **怎么看结果**：`avg_slice_ms` 很大（如 `> 8ms`）且 `pct_of_one_core` 接近 `80%~100%` $\rightarrow$ 典型死循环/重计算；`avg_slice_ms` 很小（如 `< 1ms`）但 `sched_count` 几千上万 $\rightarrow$ 高频锯齿唤醒。

---

## 3. 查看各 CPU 核负载与平均/最高频率（区分大核真耗电 vs 小核假警报）

```sql
-- 3A. 各核利用率（排除 swapper/idle tid=0）
WITH bounds AS (
    SELECT MIN(ts) AS min_ts, MAX(ts + dur) AS max_ts FROM sched_slice
)
SELECT
    s.cpu,
    COUNT(*) AS slice_cnt,
    ROUND(SUM(s.dur) / 1e6, 2) AS busy_ms,
    ROUND(SUM(s.dur) * 100.0 / NULLIF(b.max_ts - b.min_ts, 0), 1) AS cpu_util_pct
FROM sched_slice s
JOIN thread t ON s.itid = t.id
CROSS JOIN bounds b
WHERE s.dur > 0 AND COALESCE(t.tid, -1) != 0
GROUP BY s.cpu
ORDER BY s.cpu;

-- 3B. 各核频率统计（若 SmartPerf 含 cpu_measure_filter + measure 表）
SELECT
    f.cpu,
    f.name AS metric_name,
    COUNT(*) AS samples,
    ROUND(MIN(m.value), 1) AS min_freq,
    ROUND(AVG(m.value), 1) AS avg_freq,
    ROUND(MAX(m.value), 1) AS max_freq
FROM measure m
JOIN cpu_measure_filter f ON m.filter_id = f.id
WHERE LOWER(f.name) LIKE '%freq%'
GROUP BY f.cpu, f.name
ORDER BY f.cpu;
```

---

## 4. 指定线程落在哪些核上（看头号线程到底跑在大核还是小核）

```sql
-- 把下面的 <TID> 替换为第 2 条查出的头号线程 tid
SELECT
    s.cpu,
    COUNT(*) AS sched_count,
    ROUND(SUM(s.dur) / 1e6, 2) AS running_ms
FROM sched_slice s
JOIN thread t ON s.itid = t.id
WHERE t.tid = <TID> AND s.dur > 0
GROUP BY s.cpu
ORDER BY running_ms DESC;
```

---

## 5. 指定线程的打点方法（Slice / `callstack`）耗时与频次 Top 15

```sql
-- 把下面的 <TID> 替换为头号线程 tid
SELECT
    c.name AS slice_name,
    COUNT(*) AS call_count,
    ROUND(SUM(c.dur) / 1e6, 2) AS total_ms,
    ROUND(AVG(c.dur) / 1e6, 3) AS avg_ms,
    ROUND(MAX(c.dur) / 1e6, 2) AS max_ms
FROM callstack c
JOIN thread t ON c.callid = t.id
WHERE t.tid = <TID> AND c.dur > 0
GROUP BY c.name
ORDER BY total_ms DESC
LIMIT 15;
```

> *注*：部分版本 `callstack` 关联线程的列为 `callid`，也可能用 `track_id` 关联 `thread_track`；`trace_summary.py` 会自动兼容。

---

## 6. HiPerf 火焰图平顶热点函数 Top 15（若 Trace 勾选了 HiPerf 采样）

```sql
-- 统计叶节点（多数版本为 depth = 0，部分版本为 MAX(depth)）加权 Self 采样最多的函数
-- 如需聚焦单个高负载线程，在 WHERE 中补充：AND ps.thread_id = <TID>
SELECT
    COALESCE(d_sym.data, '(unknown_symbol)') AS symbol_name,
    COALESCE(f.path, '(unknown_so)') AS file_path,
    COUNT(*) AS sample_rows,
    SUM(COALESCE(ps.event_count, 1)) AS weighted_samples
FROM perf_sample ps
JOIN perf_callchain pc ON ps.callchain_id = pc.callchain_id AND pc.depth = 0
LEFT JOIN data_dict d_sym ON pc.name = d_sym.id
LEFT JOIN perf_files f ON pc.file_id = f.file_id AND f.serial_id = 0
GROUP BY symbol_name, file_path
ORDER BY weighted_samples DESC
LIMIT 15;
```

> *注*：`scripts/trace_summary.py` 会自动探测 `event_count` 列加权、自动识别叶节点位于 `depth = 0` 还是 `MAX(depth)`、优先按头号线程/进程过滤，并检查 `perf_sample` 与 `sched_slice` 是否处于同一时钟域。

---

## 7. 查谁在疯狂唤醒头号线程（Waker → Wakee Top 15）

```sql
-- 7A. instant 表（多数 SmartPerf / trace_streamer 版本）
-- 把 <TID> 替换为目标高负载线程 tid
SELECT
    COALESCE(p_waker.name, '(kernel/unknown)') AS waker_process,
    COALESCE(t_waker.name, '(unknown)') AS waker_thread,
    t_waker.tid AS waker_tid,
    COUNT(*) AS wakeup_count
FROM instant i
JOIN thread t_wakee ON i.ref = t_wakee.id
LEFT JOIN thread t_waker ON i.wakeup_from = t_waker.id
LEFT JOIN process p_waker ON t_waker.ipid = p_waker.id
WHERE i.name IN ('sched_waking', 'sched_wakeup')
  AND t_wakee.tid = <TID>
GROUP BY waker_process, waker_thread, waker_tid
ORDER BY wakeup_count DESC
LIMIT 15;

-- 7B. thread_state 表兜底（部分版本将 wakeup_from 存在 Runnable 行中）
SELECT
    COALESCE(p_waker.name, '(kernel/unknown)') AS waker_process,
    COALESCE(t_waker.name, '(unknown)') AS waker_thread,
    t_waker.tid AS waker_tid,
    COUNT(*) AS wakeup_count
FROM thread_state ts
JOIN thread t_wakee ON ts.itid = t_wakee.id
LEFT JOIN thread t_waker ON ts.wakeup_from = t_waker.id
LEFT JOIN process p_waker ON t_waker.ipid = p_waker.id
WHERE ts.wakeup_from IS NOT NULL AND ts.wakeup_from > 0
  AND t_wakee.tid = <TID>
GROUP BY waker_process, waker_thread, waker_tid
ORDER BY wakeup_count DESC
LIMIT 15;

-- 7C. raw + args 表兜底（原始 sched_waking / sched_wakeup 事件）
SELECT
    COALESCE(p_waker.name, '(kernel/unknown)') AS waker_process,
    COALESCE(t_waker.name, '(unknown)') AS waker_thread,
    t_waker.tid AS waker_tid,
    COUNT(*) AS wakeup_count
FROM raw r
JOIN args a ON r.arg_setid = a.argset
LEFT JOIN thread t_waker ON r.itid = t_waker.id
LEFT JOIN process p_waker ON t_waker.ipid = p_waker.id
WHERE r.name IN ('sched_waking', 'sched_wakeup')
  AND a.key IN ('pid', 'tid') AND a.int_value = <TID>
GROUP BY waker_process, waker_thread, waker_tid
ORDER BY wakeup_count DESC
LIMIT 15;
```

> *注*：脚本 `scripts/trace_summary.py` 会按 `instant` $\rightarrow$ `thread_state` $\rightarrow$ `raw` 顺序自动探测并提取唤醒源。

---

## 8. 帧率 / 高刷 / 卡顿帧分析（`frame_slice`）

```sql
-- 统计 Actual Timeline (type = 0) 各进程实测帧数、卡顿帧与耗时（区分 App 侧与 render_service 侧）
SELECT
    COALESCE(p.name, '(unknown)') AS process_name,
    COUNT(*) AS frame_count,
    SUM(CASE WHEN fs.flag = 1 THEN 1 ELSE 0 END) AS jank_frames,
    ROUND(AVG(fs.dur) / 1e6, 2) AS avg_frame_ms,
    ROUND(MAX(fs.dur) / 1e6, 2) AS max_frame_ms
FROM frame_slice fs
LEFT JOIN process p ON fs.ipid = p.id
WHERE fs.dur > 0 AND fs.type = 0 AND COALESCE(fs.flag, 0) != 2
GROUP BY p.name
ORDER BY frame_count DESC;
```

---

## 9. D 态阻塞函数与 Runnable 等核受害者（`thread_state`）

```sql
-- 9A. D 态（Uninterruptible Sleep）阻塞函数 Top 10
SELECT
    COALESCE(p.name, '(unknown)') AS process_name,
    COALESCE(t.name, '(unnamed)') AS thread_name,
    t.tid,
    COALESCE(ts.blocked_function, '(none)') AS blocked_function,
    COUNT(*) AS cnt,
    ROUND(SUM(ts.dur) / 1e6, 2) AS total_ms,
    ROUND(MAX(ts.dur) / 1e6, 2) AS max_ms
FROM thread_state ts
JOIN thread t ON ts.itid = t.id
LEFT JOIN process p ON t.ipid = p.id
WHERE ts.state LIKE 'D%' AND ts.dur > 0
GROUP BY process_name, thread_name, t.tid, blocked_function
ORDER BY total_ms DESC
LIMIT 10;

-- 9B. Runnable（等核排队）耗时 Top 10
SELECT
    COALESCE(p.name, '(unknown)') AS process_name,
    COALESCE(t.name, '(unnamed)') AS thread_name,
    t.tid,
    COUNT(*) AS cnt,
    ROUND(SUM(ts.dur) / 1e6, 2) AS runnable_ms,
    ROUND(MAX(ts.dur) / 1e6, 2) AS max_runnable_ms
FROM thread_state ts
JOIN thread t ON ts.itid = t.id
LEFT JOIN process p ON t.ipid = p.id
WHERE ts.state IN ('R', 'R+', 'Runnable') AND ts.dur > 0
GROUP BY t.id
ORDER BY runnable_ms DESC
LIMIT 10;
```

---

## 10. 进程内存水位与系统功耗/温控计数器

```sql
-- 10A. 进程内存 RSS 峰值 Top 10
SELECT
    COALESCE(p.name, '(unknown)') AS process_name,
    f.name AS metric_name,
    ROUND(MAX(m.value) / 1048576.0, 2) AS peak_mb
FROM process_measure m
JOIN process_measure_filter f ON m.filter_id = f.id
LEFT JOIN process p ON f.ipid = p.id
WHERE LOWER(f.name) LIKE '%rss%'
GROUP BY p.name, f.name
ORDER BY peak_mb DESC
LIMIT 10;

-- 10B. 系统功耗/温控/GPU 计数器概览
SELECT
    f.name AS counter_name,
    COUNT(*) AS samples,
    ROUND(MIN(m.value), 2) AS min_val,
    ROUND(AVG(m.value), 2) AS avg_val,
    ROUND(MAX(m.value), 2) AS max_val
FROM measure m
JOIN measure_filter f ON m.filter_id = f.id
WHERE LOWER(f.name) LIKE '%batt%'
   OR LOWER(f.name) LIKE '%current%'
   OR LOWER(f.name) LIKE '%temp%'
   OR LOWER(f.name) LIKE '%gpu%'
GROUP BY f.name
ORDER BY samples DESC;
```

---

## 11. CPU Idle 休眠深度与内核硬件中断（`cpu_idle` / `irq`）

```sql
-- 11A. CPU Idle 休眠深度（state < 0 为 Active，0 为浅睡 WFI，>= 1 为深睡 C1+）
SELECT
    cpu,
    CASE WHEN state < 0 OR state >= 4294967290 THEN 'Active'
         WHEN state = 0 THEN 'Shallow_WFI'
         ELSE 'Deep_Idle' END AS idle_level,
    ROUND(SUM(dur) / 1e6, 2) AS total_ms
FROM cpu_idle
WHERE dur > 0
GROUP BY cpu, idle_level
ORDER BY cpu, idle_level;

-- 11B. 硬件中断 IRQ 耗时 Top 12
SELECT
    name AS irq_name,
    COUNT(*) AS cnt,
    ROUND(SUM(dur) / 1e6, 2) AS total_ms,
    ROUND(MAX(dur) / 1e6, 2) AS max_ms
FROM irq
WHERE dur > 0
GROUP BY name
ORDER BY total_ms DESC
LIMIT 12;
```
