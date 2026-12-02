from __future__ import annotations

from collections import defaultdict
from typing import Any

from .diagnosis import _score_representative


def render_single_markdown(summary: dict[str, Any]) -> str:
    if summary.get("error"):
        return f"# Trace 解析失败：`{summary.get('source_path')}`\n- 错误：{summary['error']}\n"

    ov = summary["overview"]
    diag = summary["diagnosis"]
    elapsed = ov.get("analysis_elapsed_ms")
    elapsed_txt = f" ｜ **耗时**：{elapsed}ms" if elapsed is not None else ""
    sort_txt = f" ｜ **排序**：`{ov.get('sort_by', 'power')}`" if ov.get("sort_by") else ""

    lines = [
        f"# CPU Trace 浓缩证据与初判：`{summary['source_name']}`",
        f"- **一句话初判**：{diag['headline']}",
        f"- **标准化指纹**：`{diag['fingerprint']}`",
        f"- **死法模式**：`{diag['pattern_type']}` ｜ **置信度**：`{diag['confidence']}` ｜ **归属建议**：{diag['owner_team']}",
        f"- **时间窗**：{ov['window_range_desc']} ｜ **峰值窗口**：{ov['peak_window']} ｜ **核数**：{ov['num_cpus']}{sort_txt}{elapsed_txt}",
        f"- **已检测到能力**：{', '.join(ov.get('capabilities') or []) or '无'} ｜ **缺失表**：{', '.join(ov.get('missing_tables') or []) or '无'}",
    ]
    if ov.get("converted_db_path"):
        lines.append(f"- **已保留转换后的 `.db`**：`{ov['converted_db_path']}`（可直接用于补跑只读 SQL 或 SmartPerf 打开）")
    elif ov.get("converted_db_note"):
        lines.append(f"- **转换说明**：{ov['converted_db_note']}")

    mem_hits = summary.get("memory_matches") or []
    if mem_hits:
        lines.append("")
        lines.append("## 知识库撞库命中（`power_memory.db` 只读召回）")
        for m in mem_hits[:3]:
            st_lbl = "已确认案例" if m.get("status") == "confirmed" else "候选参考"
            lines.append(
                f"- **[{st_lbl} #{m['case_id']}] `{m['case_title']}`**（归属：{m.get('owner_team') or '未指定'}，匹配：{', '.join(m.get('match_reasons') or [])}）：{m.get('root_cause_detail')}"
            )

    lines.extend(
        [
            "",
            "## 核心线索",
            *[f"- {c}" for c in diag.get("clues") or []],
            "",
            f"> **可直接复制的转单评语**：{diag.get('transfer_comment') or ''}",
            "",
        ]
    )

    peak_top = summary.get("peak_window_top_threads") or []
    if peak_top:
        lines.append(f"## 峰值 5 秒窗口 Top 5 线程快览（{ov.get('peak_window')}）")
        lines.append("| 进程 / 线程 | TID | 峰值窗 Running(ms) | 峰值窗占单核(%) | 调度次数 |")
        lines.append("| :--- | :---: | :---: | :---: | :---: |")
        for pt in peak_top:
            lines.append(
                f"| `{pt['process_name']}` / `{pt['thread_name']}` | {pt['tid']} | {pt['running_ms']} | {pt['pct_of_one_core']}% | {pt['sched_count']} |"
            )
        lines.append("")

    if summary.get("cpu_summary"):
        lines.append("## 1. 各 CPU 核负载与频率")
        lines.append("| CPU | 核簇 | 利用率(%) | 忙碌(ms) | 均频(MHz) | 最高频(MHz) | 高频占比(%) |")
        lines.append("| :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for c in summary["cpu_summary"]:
            lines.append(
                f"| CPU{c['cpu']} | {c['tier']} | {c['util_pct']}% | {c['busy_ms']} | "
                f"{c['avg_mhz'] if c['avg_mhz'] is not None else '无数据'} | "
                f"{c['max_mhz'] if c['max_mhz'] is not None else '无数据'} | "
                f"{str(c['high_freq_pct']) + '%' if c['high_freq_pct'] is not None else '无数据'} |"
            )
        lines.append("")

    if summary.get("top_processes"):
        lines.append("## 2. 进程级 CPU Running Top 10")
        lines.append("| 进程名 | PID | 活跃线程 | 耗时(ms) | 占单核(%) | 占全机(%) | 频点算力(MHz·ms) | 估算能耗占比 | 调度次数 |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for p in summary["top_processes"][:10]:
            wm = f"{p['weighted_mhz_ms']:.0f}" if p.get("weighted_mhz_ms") is not None else "-"
            ep = f"{p['est_power_share_pct']}%" if p.get("est_power_share_pct") is not None else "-"
            lines.append(
                f"| `{p['process_name']}` | {p['pid']} | {p['active_threads']} | {p['running_ms']} | "
                f"{p['pct_of_one_core']}% | {p['pct_of_all_cores']}% | {wm} | {ep} | {p['sched_count']} |"
            )
        lines.append("")

    if summary.get("top_threads"):
        lines.append("## 3. 线程级 CPU Running Top 15（含频点算力与五态拆解）")
        lines.append(
            "| 进程 / 线程 | TID | Running(ms) | 占单核 | 大核占比 | 频点算力(MHz·ms) | 能耗占比 | 调度 | 均长(ms) | 最长(ms) | Runnable(ms) | Sleep(ms) | D-IO/非IO(ms) | 主要核落点 |"
        )
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |")
        for t in summary["top_threads"][:15]:
            r_str = f"{t['runnable_ms']}" if t.get("runnable_ms") is not None else "-"
            s_str = f"{t['sleep_ms']}" if t.get("sleep_ms") is not None else "-"
            if t.get("d_io_ms") is not None or t.get("d_non_io_ms") is not None:
                d_str = f"{t.get('d_io_ms', 0.0)}/{t.get('d_non_io_ms', 0.0)}"
            elif t.get("uninterruptible_ms") is not None:
                d_str = f"{t['uninterruptible_ms']}"
            else:
                d_str = "-"
            wm = f"{t['weighted_mhz_ms']:.0f}" if t.get("weighted_mhz_ms") is not None else "-"
            ep = f"{t['est_power_share_pct']}%" if t.get("est_power_share_pct") is not None else "-"
            lines.append(
                f"| `{t['process_name']}` / `{t['thread_name']}` | {t['tid']} | {t['running_ms']} | "
                f"{t['pct_of_one_core']}% | {t['big_core_pct']}% | {wm} | {ep} | {t['sched_count']} | "
                f"{t['avg_slice_ms']} | {t['max_slice_ms']} | {r_str} | {s_str} | {d_str} | {t['cpu_dist']} |"
            )
        lines.append("")

    slices_map = summary.get("top_slices_by_tid") or {}
    if slices_map:
        lines.append("## 4. 头号线程打点方法（Slice / callstack）")
        for tid_str, info in slices_map.items():
            lines.append(f"### TID={tid_str}")
            ipc = info.get("ipc_summary") or {}
            if ipc.get("ipc_count", 0) > 0:
                lines.append(
                    f"- Binder/IPC 占比：**{ipc['ipc_count']} / {ipc['total_slice_count']} 次（{ipc['ipc_count_pct']}%）**，"
                    f"累计 **{ipc['ipc_total_ms']}ms**（占打点耗时 **{ipc['ipc_dur_pct']}%**）"
                )
            if info.get("by_duration"):
                lines.append("- 按累计耗时 Top：")
                for s in info["by_duration"][:6]:
                    lines.append(
                        f"  - `{s['name']}`：累计 **{s['total_ms']}ms**（{s['count']} 次，均 {s['avg_ms']}ms，最大 {s['max_ms']}ms）"
                    )
            if info.get("by_count"):
                lines.append("- 按调用频次 Top：")
                for s in info["by_count"][:5]:
                    lines.append(f"  - `{s['name']}`：**{s['count']} 次**（累计 {s['total_ms']}ms）")
        lines.append("")

    if summary.get("top_perf_symbols"):
        scope_txt = ov.get("perf_scope") or "全机汇总"
        lines.append(f"## 5. HiPerf 火焰图平顶热点函数 Top 15（范围：{scope_txt}）")
        lines.append("| 热点函数 | 业务回溯调用者 | 所在模块 (.so) | 采样行 | 加权计数 | 占比(%) | 调用栈链路 |")
        lines.append("| :--- | :--- | :--- | :---: | :---: | :---: | :--- |")
        for p in summary["top_perf_symbols"][:15]:
            ev_cnt = p.get("event_count", p["samples"])
            biz = f"`{p['business_caller']}`" if p.get("business_caller") else "-"
            chain = f"`{p['caller_chain']}`" if p.get("caller_chain") else "-"
            lines.append(
                f"| `{p['symbol']}` | {biz} | `{p['file_path']}` | {p['samples']} | {ev_cnt} | {p['share_pct']}% | {chain} |"
            )
        lines.append("")

    wakers_map = summary.get("top_wakers_by_tid") or {}
    binder_pairs = summary.get("binder_pairs") or []
    if wakers_map or binder_pairs:
        lines.append("## 6. 唤醒链路与 Binder 跨进程调用对（Waker / IPC A→B）")
        for tid_str, wlist in wakers_map.items():
            w_str = "；".join(
                f"`{w['waker_process']}/{w['waker_thread']}` ({w['wakeup_count']}次)" for w in wlist[:5]
            )
            lines.append(f"- **TID={tid_str}** 被唤醒 Top：{w_str}")
        if binder_pairs:
            lines.append("")
            lines.append("| 发起方进程 (Client) | 接收方进程 (Server) | 调用次数 | 累计耗时(ms) | 最长(ms) | 来源 |")
            lines.append("| :--- | :--- | :---: | :---: | :---: | :---: |")
            for bp in binder_pairs[:10]:
                lines.append(
                    f"| `{bp['client_process']}` | `{bp['server_process']}` | {bp['count']} | {bp['total_ms']} | {bp['max_ms']} | {bp['source']} |"
                )
        lines.append("")

    frame_info = summary.get("frame_analysis") or {}
    if frame_info:
        lines.append(f"## 7. 帧率、高刷与卡顿帧分析（来源：{frame_info.get('source', 'frame_slice')}）")
        hi_txt = "是（疑似高刷锁死）" if frame_info.get("high_refresh_suspected") else "否"
        lines.append(
            f"- **RS 帧率**：{frame_info.get('rs_fps') if frame_info.get('rs_fps') is not None else '无数据'} fps ｜ "
            f"**App 最高帧率**：{frame_info.get('app_max_fps') if frame_info.get('app_max_fps') is not None else '无数据'} fps ｜ "
            f"**卡顿帧**：{frame_info.get('jank_frames', 0)}/{frame_info.get('total_frames', 0)}（{frame_info.get('jank_pct', 0.0)}%，{frame_info.get('jank_side', '')}） ｜ "
            f"**高刷锁死嫌疑**：{hi_txt}"
        )
        if frame_info.get("hidump_fps"):
            hd = frame_info["hidump_fps"]
            lines.append(f"- **hidump 实测 FPS**：均 {hd['avg_fps']} fps（最小 {hd['min_fps']} / 最大 {hd['max_fps']}，采样 {hd['samples']} 次）")
        if frame_info.get("by_process"):
            lines.append("| 进程名 | 归属侧 | 帧数 | 估算FPS | 卡顿帧 | 卡顿比(%) | 均耗时(ms) | 最长帧(ms) |")
            lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
            for fp in frame_info["by_process"][:10]:
                lines.append(
                    f"| `{fp['process_name']}` | {fp['side']} | {fp['frame_count']} | {fp['est_fps']} | "
                    f"{fp['jank_count']} | {fp['jank_pct']}% | {fp['avg_frame_ms']} | {fp['max_frame_ms']} |"
                )
        lines.append("")

    blk_info = summary.get("blocking_analysis") or {}
    if blk_info:
        lines.append("## 8. 阻塞函数、锁竞争与等核受害者（D态 / Runnable / Lock）")
        if blk_info.get("d_state_blockers"):
            lines.append("### 8A. D 态阻塞函数 Top 10")
            lines.append("| 进程 / 线程 | TID | 阻塞函数 | IO/PageFault | 次数 | 累计(ms) | 最长(ms) |")
            lines.append("| :--- | :---: | :--- | :---: | :---: | :---: | :---: |")
            for d in blk_info["d_state_blockers"][:10]:
                tag = "PageFault/IO" if (d.get("is_pagefault") or d.get("is_io_wait")) else "内核阻塞"
                lines.append(
                    f"| `{d['process_name']}` / `{d['thread_name']}` | {d['tid']} | `{d['blocked_function']}` | "
                    f"{tag} | {d['count']} | {d['total_ms']} | {d['max_ms']} |"
                )
        if blk_info.get("runnable_victims"):
            lines.append("### 8B. Runnable（等核排队）受害者 Top 10")
            lines.append("| 进程 / 线程 | TID | Runnable(ms) | 排队次数 | 最长单次(ms) | Running(ms) | 抢核风险 |")
            lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
            for r in blk_info["runnable_victims"][:10]:
                flag = "严重等核" if r.get("is_starved_victim") else "正常"
                lines.append(
                    f"| `{r['process_name']}` / `{r['thread_name']}` | {r['tid']} | {r['runnable_ms']} | "
                    f"{r['runnable_count']} | {r['max_runnable_ms']} | {r['running_ms']} | {flag} |"
                )
        if blk_info.get("lock_contention_slices"):
            lines.append("### 8C. 锁竞争 / 同步等待打点 Top 10")
            lines.append("| 进程 / 线程 | TID | 锁/等待打点 | 次数 | 累计(ms) | 最长(ms) |")
            lines.append("| :--- | :---: | :--- | :---: | :---: | :---: |")
            for lc in blk_info["lock_contention_slices"][:10]:
                lines.append(
                    f"| `{lc['process_name']}` / `{lc['thread_name']}` | {lc['tid']} | `{lc['name']}` | "
                    f"{lc['count']} | {lc['total_ms']} | {lc['max_ms']} |"
                )
        lines.append("")

    mem_info = summary.get("memory_gc_analysis") or {}
    if mem_info:
        lines.append("## 9. 内存水位与 GC 抖动关联（Memory / GC）")
        if mem_info.get("gc_count", 0) > 0:
            lines.append(
                f"- **GC 统计**：触发 **{mem_info['gc_count']} 次**（{mem_info['gc_freq_per_sec']} 次/秒），"
                f"累计 **{mem_info['gc_total_ms']}ms**，单次最长 **{mem_info['gc_max_ms']}ms**"
                + ("（**疑似频繁 GC 抖动**）" if mem_info.get("gc_storm_suspected") else "")
            )
        if mem_info.get("min_mem_available_mb") is not None:
            lines.append(
                f"- **系统最低可用内存**：**{mem_info['min_mem_available_mb']} MB**"
                + ("（**低内存风险**）" if mem_info.get("low_memory_suspected") else "")
            )
        if mem_info.get("process_memory"):
            lines.append("| 进程名 | PID | 内存指标 | 最低(MB) | 峰值(MB) | 窗口变化(MB) |")
            lines.append("| :--- | :---: | :--- | :---: | :---: | :---: |")
            for pm in mem_info["process_memory"][:10]:
                lines.append(
                    f"| `{pm['process_name']}` | {pm['pid']} | `{pm['metric_name']}` | "
                    f"{pm['min_mb']} | {pm['peak_mb']} | {pm['delta_mb']:+.2f} |"
                )
        if mem_info.get("gc_slices"):
            lines.append("| 进程 / 线程 | TID | GC 打点 | 次数 | 累计(ms) | 最长(ms) |")
            lines.append("| :--- | :---: | :--- | :---: | :---: | :---: |")
            for g in mem_info["gc_slices"][:10]:
                lines.append(
                    f"| `{g['process_name']}` / `{g['thread_name']}` | {g['tid']} | `{g['name']}` | "
                    f"{g['count']} | {g['total_ms']} | {g['max_ms']} |"
                )
        lines.append("")

    pwr_info = summary.get("power_counter_analysis") or {}
    if pwr_info:
        lines.append("## 10. 系统功耗、温控与 GPU 计数器（含 CPU 峰值窗联动）")
        if pwr_info.get("counters"):
            lines.append("| 类别 | 计数器名称 | 采样数 | 最小 | 全段均值 | 最大 | CPU峰值窗均值 | 峰值较全段 |")
            lines.append("| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
            for c in pwr_info["counters"][:15]:
                p_avg = f"{c['peak_window_avg']}" if c.get("peak_window_avg") is not None else "-"
                p_vs = f"{c['peak_vs_overall_pct']:+.1f}%" if c.get("peak_vs_overall_pct") is not None else "-"
                lines.append(
                    f"| {c['category']} | `{c['name']}` | {c['samples']} | {c['min_val']} | "
                    f"{c['avg_val']} | {c['max_val']} | {p_avg} | {p_vs} |"
                )
        if pwr_info.get("hisys_power_events"):
            ev_txt = "；".join(f"`{e['event_name']}` ({e['count']}次)" for e in pwr_info["hisys_power_events"][:8])
            lines.append(f"- **HiSysEvent 电源/持锁/温控事件**：{ev_txt}")
        lines.append("")

    idle_info = summary.get("cpu_idle_analysis") or {}
    irq_info = summary.get("irq_analysis") or {}
    if idle_info or irq_info:
        lines.append("## 11. CPU Idle 休眠深度与内核硬件中断（Idle / IRQ）")
        if idle_info:
            lines.append(
                f"- **整机 Idle 平均分布**：Active **{idle_info['avg_active_pct']}%** ｜ "
                f"浅睡 (C0/WFI) **{idle_info['avg_shallow_idle_pct']}%** ｜ "
                f"深睡 (C1+) **{idle_info['avg_deep_idle_pct']}%**"
                + ("（**深睡偏低，疑似高频唤醒阻断休眠**）" if idle_info.get("poor_deep_idle") else "")
            )
            if idle_info.get("by_cpu"):
                lines.append("| CPU | 核簇 | Active(%) | 浅睡(%) | 深睡(%) |")
                lines.append("| :---: | :---: | :---: | :---: | :---: |")
                for ic in idle_info["by_cpu"]:
                    lines.append(
                        f"| CPU{ic['cpu']} | {ic['tier']} | {ic['active_pct']}% | {ic['shallow_idle_pct']}% | {ic['deep_idle_pct']}% |"
                    )
        if irq_info and irq_info.get("hw_irqs"):
            lines.append("### 硬件中断 IRQ Top 12")
            lines.append("| 中断源 | 触发次数 | 累计(ms) | 均耗时(ms) | 最长(ms) | 占单核(%) |")
            lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
            for iq in irq_info["hw_irqs"][:12]:
                lines.append(
                    f"| `{iq['name']}` | {iq['count']} | {iq['total_ms']} | {iq['avg_ms']} | {iq['max_ms']} | {iq['pct_of_one_core']}% |"
                )
        if irq_info and irq_info.get("kernel_irq_threads"):
            k_txt = "；".join(
                f"`{k['thread_name']}` ({k['running_ms']}ms, {k['sched_count']}次)"
                for k in irq_info["kernel_irq_threads"][:6]
            )
            lines.append(f"- **内核中断/工作线程**：{k_txt}")
        lines.append("")

    pi_info = summary.get("power_insights") or {}
    if pi_info:
        lines.append("## 12. 深度功耗归因：核簇拖睡、跨核迁移、温控降频与持锁")
        cr = pi_info.get("cluster_residency") or {}
        if cr.get("clusters"):
            c_txt = " ｜ ".join(
                f"{c['tier']}簇(CPU{','.join(str(x) for x in c['cpus'])}) 活跃 **{c['cluster_active_pct']}%** ({c['cluster_active_ms']}ms)"
                for c in cr["clusters"]
            )
            lines.append(
                f"- **核簇总活跃率**：{c_txt}"
                + ("（**单线程独占拖死大核簇深睡**）" if cr.get("big_cluster_wake_blocked") else "")
            )
            holders = cr.get("top_big_cluster_sole_holders") or []
            if holders:
                lines.append("### 独自撑住大/中核簇无法下电的元凶线程（Last-Man-Standing）")
                lines.append("| 核簇 | 进程 / 线程 | TID | 独占拖睡(ms) | 占核簇活跃(%) | 占窗口(%) |")
                lines.append("| :---: | :--- | :---: | :---: | :---: | :---: |")
                for h in holders[:8]:
                    lines.append(
                        f"| {h['tier']} | `{h['process_name']}` / `{h['thread_name']}` | {h['tid']} | "
                        f"**{h['sole_holder_ms']}** | {h['sole_share_of_cluster_pct']}% | {h['sole_pct_of_window']}% |"
                    )
        mig = pi_info.get("cpu_migration") or {}
        if mig.get("top_migrating_threads"):
            lines.append(
                f"- **跨核簇迁移总计**：**{mig.get('total_cross_tier_migrations', 0)} 次**"
                + ("（**存在高频大小核反复横跳，额外增加缓存失效与唤醒功耗**）" if mig.get("frequent_migration_suspected") else "")
            )
            lines.append("| 进程 / 线程 | TID | 总迁移 | 跨核簇迁移 | 大小核直跳 | 跨簇频率(次/s) |")
            lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
            for m in mig["top_migrating_threads"][:8]:
                lines.append(
                    f"| `{m['process_name']}` / `{m['thread_name']}` | {m['tid']} | {m['total_migrations']} | "
                    f"**{m['cross_tier_migrations']}** | {m['big_small_jumps']} | {m['cross_tier_per_sec']} |"
                )
        th = pi_info.get("thermal_throttling") or {}
        if th.get("summary_note"):
            lines.append(f"- **温控限频检测**：{th['summary_note']}")
        wld = pi_info.get("wakelock_domain_idle") or {}
        if wld.get("wakelocks"):
            wl_txt = "；".join(
                f"`{w['name']}` ({w['count']}次" + (f", {w['total_ms']}ms)" if w.get("total_ms") is not None else ")")
                for w in wld["wakelocks"][:8]
            )
            lines.append(f"- **持锁事件（WakeLock / RunningLock）**：{wl_txt}")
        if wld.get("domain_idle_events"):
            di_txt = "；".join(
                f"`{d['name']}` ({d['samples']}次, {d['min_val']}~{d['max_val']})"
                for d in wld["domain_idle_events"][:6]
            )
            lines.append(f"- **供电域深睡（psci / cluster_idle）**：{di_txt}")
        lines.append("")

    return "\n".join(lines)


def render_batch_markdown(results: list[dict[str, Any]]) -> str:
    clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in results:
        fp = r.get("diagnosis", {}).get("fingerprint", "TRACE_CPU | unknown")
        clusters[fp].append(r)

    total = len(results)
    sorted_clusters = sorted(clusters.items(), key=lambda kv: -len(kv[1]))
    lines = [
        f"# 批量 CPU Trace 共性聚类汇总（共 {total} 份样本，聚出 {len(sorted_clusters)} 个指纹簇）",
        "",
        "| 排名 | 标准化共性指纹 | 命中份数 (占比) | 死法模式 | 建议责任方向 | 推荐代表样本 |",
        "| :---: | :--- | :---: | :---: | :--- | :--- |",
    ]
    for idx, (fp, items) in enumerate(sorted_clusters, start=1):
        best_rep = max(items, key=_score_representative)
        d0 = best_rep["diagnosis"]
        pct = round(len(items) * 100.0 / total, 1) if total else 0.0
        lines.append(
            f"| {idx} | `{fp}` | {len(items)} ({pct}%) | {d0.get('pattern_type')} | {d0.get('owner_team')} | `{best_rep.get('source_name', '')}` |"
        )
    lines.append("")
    for r in results:
        lines.append("---")
        lines.append(render_single_markdown(r))
    return "\n".join(lines)


def render_diff_markdown(diff: dict[str, Any]) -> str:
    ov = diff["overview_diff"]
    bm_str = str(ov["baseline_big_avg_mhz"]) if ov["baseline_big_avg_mhz"] is not None else "-"
    tm_str = str(ov["target_big_avg_mhz"]) if ov["target_big_avg_mhz"] is not None else "-"
    dm_str = f"{ov['delta_big_avg_mhz']:+.0f}" if ov["delta_big_avg_mhz"] is not None else "-"
    lines = [
        f"# 双 Trace 对比劣化分析报告：`{diff['target_name']}` vs 基线 `{diff['baseline_name']}`",
        f"- **对比结论**：`{diff['verdict']}` ｜ **归属建议**：{diff['owner_team']} ｜ **置信度**：`{diff['confidence']}`",
        f"- **一句话总结**：{diff['summary']}",
        f"- **对比指纹**：`{diff['fingerprint']}`",
        "",
        f"> **可直接复制的转单评语**：{diff['transfer_comment']}",
        "",
        "## 1. 整机核心指标对比",
        "| 指标 | 基线 (Baseline) | 目标 (Target) | 变化量 (Delta) |",
        "| :--- | :---: | :---: | :---: |",
        f"| 分析时长(s) | {ov['baseline_duration_sec']} | {ov['target_duration_sec']} | - |",
        f"| 全机平均占核 | {ov['baseline_cores_used']} 核 | {ov['target_cores_used']} 核 | **{ov['delta_cores_used']:+.2f} 核** |",
        f"| 大核平均利用率 | {ov['baseline_big_util_pct']}% | {ov['target_big_util_pct']}% | **{ov['delta_big_util_pct']:+.1f}%** |",
        f"| 大核平均频率(MHz) | {bm_str} | {tm_str} | {dm_str} |",
        f"| 频点加权算力(MHz·ms/s) | {ov['baseline_weighted_mhz_per_s']} | {ov['target_weighted_mhz_per_s']} | **{ov['delta_weighted_mhz_per_s']:+.1f}** |",
        "",
    ]

    if diff.get("process_diffs"):
        lines.append("## 2. 进程级 CPU 负载变化 Top 15（按劣化增量排序）")
        lines.append("| 进程名 | 基线占单核(%) | 目标占单核(%) | 占单核变化 | 频点算力变化(MHz·ms/s) | 状态 |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for p in diff["process_diffs"][:15]:
            dw = f"{p['delta_weighted_mhz_per_s']:+.1f}" if p.get("delta_weighted_mhz_per_s") is not None else "-"
            lines.append(
                f"| `{p['process_name']}` | {p['baseline_pct_one_core']}% | {p['target_pct_one_core']}% | "
                f"**{p['delta_pct_one_core']:+.1f}%** | {dw} | {p['status']} |"
            )
        lines.append("")

    if diff.get("thread_diffs"):
        lines.append("## 3. 线程级 CPU 负载变化 Top 15（按进程+归一化线程名对齐）")
        lines.append("| 进程 / 线程组 | 基线占单核 | 目标占单核 | 占单核变化 | 目标大核占比 | 状态 |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for t in diff["thread_diffs"][:15]:
            lines.append(
                f"| `{t['process_name']}` / `{t['thread_group']}` | {t['baseline_pct_one_core']}% | "
                f"{t['target_pct_one_core']}% | **{t['delta_pct_one_core']:+.1f}%** | {t['target_big_core_pct']}% | {t['status']} |"
            )
        lines.append("")

    if diff.get("ext_diffs"):
        lines.append("## 4. 扩展维度变化（帧率 / 内存 GC / CPU 休眠 / 功耗计数器）")
        lines.append("| 维度 | 指标 | 基线 | 目标 | 变化量 |")
        lines.append("| :---: | :--- | :---: | :---: | :---: |")
        for e in diff["ext_diffs"]:
            lines.append(f"| {e['dimension']} | `{e['metric']}` | {e['baseline']} | {e['target']} | **{e['delta']:+}** |")
        lines.append("")

    return "\n".join(lines)
