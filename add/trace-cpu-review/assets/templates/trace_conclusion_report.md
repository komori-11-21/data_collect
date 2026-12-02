# CPU 高负载 Trace 结论报告模板（单机 + 批量 + `result.json`）

> 原则：**结论先行、大白话写清、证据不造假**。严禁在没有打点/HiPerf 符号时编造函数名。

---

## 一、单份 Trace 大白话结论报告（`report.md`）

```markdown
# CPU 高负载 Trace 诊断结论（{trace_name}）

## 一句话结论
- **危害定级**：`{severity_verdict}`（如：真高耗电/高发热元凶 · 建议转交「{owner_team}」 / 低耗电小核假警报 · 可暂缓）
- **核心元凶**：进程 `{top_process}` 的线程 `{top_thread} (TID={top_tid})`
- **死法模式**：`{pattern_type}`（{1 句话说明：例如“大核高频持续跑满，高频循环执行 H:DrawFrame” 或 “被上游进程 A 每秒唤醒 180 次导致锯齿空转”}）
- **置信度**：`{confidence}`（附证据完备度：含 sched + 频点 + 打点 / 缺 HiPerf 等）

## 发生了什么（3 条人话）
1. **算力与核频有多重**：在 {window_desc} 期间，头号线程 `{top_thread}` 累计运行 **{running_ms} ms**（占单核 **{pct_one_core}%**，占全机总算力 **{pct_all_cores}%**），其中 **{big_core_pct}%** 落在大核（{big_core_freq_desc}），调度 **{sched_count}** 次、单次运行均长 **{avg_slice_ms} ms**。
2. **它在忙什么 / 谁在触发它**：
   - {有 Slice 打点时}：主要耗时/高频打点为 `{top_slices}`（说明是死循环短打点还是长耗时阻塞）；
   - {有 HiPerf 时}：火焰图平顶热点函数为 `{top_perf_symbols}`（位于 `{top_so}`）；
   - {有唤醒源时}：最频繁唤醒它的上游是 `{top_wakers}`（唤醒 {wakeup_cnt} 次）；
   - {无打点且无 HiPerf 时}：本次 Trace 未录到该线程的应用层打点与 HiPerf 采样，无法确认具体函数栈。
3. **顺带发现的次要热点**：{若存在其他占比 > 10% 的并列线程/进程写 1 句；无则写“无明显其他并发元凶”}。

## 硬证据摘要表

| 维度 | 实测结果 |
| :--- | :--- |
| **共性指纹** | `{fingerprint}` |
| **分析时间窗** | {window_desc}（Trace 总长 {total_duration_s}s，峰值窗 {peak_window}） |
| **头号进程 / 线程** | `{top_process}` / `{top_thread} (TID={top_tid})` |
| **单核占比 / 调度形态** | 占单核 {pct_one_core}% · 调度 {sched_count} 次 · 单次均长 {avg_slice_ms}ms · 最长 {max_slice_ms}ms |
| **大小核与频点** | 大核占比 {big_core_pct}% · {cpu_freq_summary} |
| **头号打点 / HiPerf 函数** | {slice_or_perf_summary} |
| **头号唤醒源 (Waker)** | {waker_summary} |

## 下一步怎么处理
- **可直接复制的转单说明**：
  > 【CPU高负载 Trace 定位】设备/样本 `{trace_name}` 在 `{window_desc}` 出现明显 CPU 高负载，头号元凶为 `{top_process}` 的 `{top_thread}(TID={top_tid})`，占单核 `{pct_one_core}%`（大核占比 `{big_core_pct}%`），形态属 `{pattern_type}`，关键线索：`{key_clue}`。请「{owner_team}」协助排查。
- **若缺函数栈的补抓建议**（仅在无打点且无 HiPerf 时保留）：
  > 请研发复现时针对该进程执行：`hiperf record -p {top_pid} -d 15 --call-stack dwarf -o /data/local/tmp/perf.data` 抓取 15 秒火焰图即可锁定精确函数行。
```

---

## 二、多份 Trace 批量共同点汇总模板（`batch_trace_commonality.md`）

```markdown
# 批量 CPU Trace 共性结论汇总（共 {total_traces} 份样本）

## 一、核心共同点
1. **头号共性簇**：共聚出 `{cluster_count}` 类指纹，排名第 1 的 `{top1_fingerprint}` 占 **{top1_count}/{total_traces} 份（{top1_pct}%）**。
2. **跨样本高频规律**：
   - 共同头号进程/线程：`{common_proc_thread}`（占 {x}/{total_traces} 份）
   - 共同死法模式：`{common_pattern}`（占 {x}/{total_traces} 份）
   - 共同热点打点/函数或唤醒源：`{common_clue}`（占 {x}/{total_traces} 份）
   - 危害分布：真高耗电大核元凶 {real_cnt} 份 / 小核低频假警报 {low_cnt} 份 / 缺符号黑盒 {blackbox_cnt} 份。

## 二、指纹簇排行榜

| 排名 | 标准化指纹 | 命中份数 | 死法模式 | 共同热点打点/函数/唤醒源 | 建议转交团队 | 代表样本 |
| :---: | :--- | :---: | :--- | :--- | :--- | :--- |
| 1 | `TRACE_CPU \| ...` | 4 (67%) | 渲染死刷新 | `H:DoComposition` | 图形渲染/对应应用 | `trace_01.db` |
```

---

## 三、`{output_dir}/result.json` 字段契约（兼容看板与批量聚类）

```json
{
  "skill": "trace-cpu-review",
  "fingerprint": "TRACE_CPU | com.ohos.gallery/ThumbDecode | 重计算/IO | 大核高频 | H:DecodeImage",
  "power_verdict": "异常偏高 | 低耗电假警报 | 正常前台重负载 | 需补抓HiPerf",
  "attribution_status": "根因已定位 | 疑似对象(缺函数符号) | 小核假警报",
  "owner_team": "图库与媒体组",
  "confidence": "高 | 中 | 低",
  "pattern_type": "渲染死刷新 | 纯逻辑死循环 | IPC风暴 | 高频锯齿唤醒 | 重计算/IO阻塞 | 黑盒满载(缺HiPerf) | 小核假警报",
  "summary": "1~2 句大白话结论",
  "transfer_comment": "可直接复制的转单评语",
  "trace_metrics": {
    "duration_sec": 15.2,
    "peak_window": "4.0s ~ 9.0s",
    "top_process": "com.ohos.gallery",
    "top_pid": 4120,
    "top_thread": "ThumbDecode",
    "top_tid": 4188,
    "running_ms": 11840.5,
    "pct_of_one_core": 77.9,
    "pct_of_all_cores": 19.4,
    "sched_count": 640,
    "avg_slice_ms": 18.5,
    "max_slice_ms": 42.1,
    "big_core_pct": 86.2,
    "top_slices": ["H:DecodeImage (9420ms, 185次)"],
    "top_perf_symbols": ["libimage.so :: DecodeJpeg (62.3%)"],
    "top_wakers": ["com.ohos.gallery/MainThread (180次)"]
  }
}
```
