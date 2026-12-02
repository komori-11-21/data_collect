from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from .config import load_rules
from .sqlite_utils import _normalize_thread_name


def _evaluate_diagnosis(summary: dict[str, Any], rules: dict[str, Any] | None = None) -> dict[str, Any]:
    """基于全维客观数值 + 外置规则配置产出确定性死法初判、危害定级与标准化共性指纹（绝不瞎编符号）。"""
    cfg = rules or load_rules()
    th_cfg = cfg.get("thresholds") or {}
    kw_cfg = cfg.get("keywords") or {}
    wl_cfg = cfg.get("whitelists") or {}

    threads = summary.get("top_threads") or []
    processes = summary.get("top_processes") or []
    ov = summary.get("overview") or {}
    if not threads:
        return {
            "severity_verdict": "无有效 CPU 调度数据",
            "power_verdict": "需人工复核",
            "attribution_status": "缺少 sched_slice 调度数据",
            "pattern_type": "无有效调度数据",
            "confidence": "低",
            "owner_team": "待人工核实",
            "fingerprint": "TRACE_CPU | unknown | 无调度数据",
            "headline": "未在 Trace 中检测到有效的非空闲 CPU Running 切片，请确认抓取配置是否勾选 sched。",
            "transfer_comment": "【CPU高负载 Trace 定位】当前样本未检测到有效非空闲 CPU 调度数据，请确认抓包配置已勾选 sched。",
            "clues": [],
            "need_hiperf": False,
        }

    top = threads[0]
    proc = top["process_name"]
    th = top["thread_name"]
    norm_th = _normalize_thread_name(th)
    pct_one = float(top.get("pct_of_one_core") or 0.0)
    pct_all = float(top.get("pct_of_all_cores") or 0.0)
    big_pct = float(top.get("big_core_pct") or 0.0)
    avg_ms = float(top.get("avg_slice_ms") or 0.0)
    sched_cnt = int(top.get("sched_count") or 0)
    run_ms = float(top.get("running_ms") or 0.0)
    dur_s = max(float(ov.get("window_duration_sec") or 1.0), 0.001)
    sched_per_sec = sched_cnt / dur_s

    top_slices_by_tid = summary.get("top_slices_by_tid") or {}
    tid_key = str(top.get("tid"))
    slices_info = top_slices_by_tid.get(tid_key) or {}
    top_slices_dur = slices_info.get("by_duration") or []
    top_slices_cnt = slices_info.get("by_count") or []
    ipc_summary = slices_info.get("ipc_summary") or {}

    perf_symbols = summary.get("top_perf_symbols") or []
    perf_scope_kind = str(ov.get("perf_scope_kind") or ("all_device" if perf_symbols else "none"))
    scoped_perf = perf_symbols if perf_scope_kind in ("top_thread", "top_process", "filtered_threads") else []

    wakers_by_tid = summary.get("top_wakers_by_tid") or {}
    top_wakers = wakers_by_tid.get(tid_key) or []
    binder_pairs = summary.get("binder_pairs") or []

    has_slices = bool(top_slices_dur or top_slices_cnt)
    has_scoped_perf = bool(scoped_perf)

    # 1. 危害定级（结合单线程、多线程并发与白名单）
    proc_pct_map = {str(p["process_name"]): float(p.get("pct_of_all_cores") or 0.0) for p in processes}
    multi_thread_same_proc_pct = max(
        proc_pct_map.get(proc, 0.0),
        sum(float(t.get("pct_of_all_cores") or 0.0) for t in threads[:10] if t["process_name"] == proc),
    )
    dominant_multi_proc: dict[str, Any] | None = None
    if processes:
        p0 = processes[0]
        p0_all = float(p0.get("pct_of_all_cores") or 0.0)
        if (
            str(p0["process_name"]) != proc
            and int(p0.get("active_threads") or 1) >= 2
            and p0_all >= float(th_cfg.get("multi_proc_very_high_all_pct", 25.0))
            and p0_all >= multi_thread_same_proc_pct * 1.5
        ):
            dominant_multi_proc = p0

    effective_proc_all_pct = max(
        multi_thread_same_proc_pct,
        float(dominant_multi_proc["pct_of_all_cores"]) if dominant_multi_proc else 0.0,
    )

    if big_pct >= float(th_cfg.get("big_core_high_pct", 35.0)) and (
        pct_one >= float(th_cfg.get("one_core_high_pct", 35.0))
        or effective_proc_all_pct >= float(th_cfg.get("multi_proc_high_all_pct", 20.0))
    ):
        tier_tag = "大核高频"
        severity_verdict = "真高耗电 / 高发热元凶"
        power_verdict = "异常偏高"
    elif pct_one >= float(th_cfg.get("one_core_very_high_pct", 55.0)) or effective_proc_all_pct >= float(
        th_cfg.get("multi_proc_very_high_all_pct", 25.0)
    ):
        tier_tag = "中大核高载"
        severity_verdict = "高算力负载（需核实核频）"
        power_verdict = "异常偏高"
    elif (
        pct_one < float(th_cfg.get("low_load_one_core_pct", 15.0))
        and pct_all < float(th_cfg.get("low_load_all_cores_pct", 5.0))
        and effective_proc_all_pct < 12.0
    ):
        tier_tag = "低负载"
        severity_verdict = "整体 CPU 负载偏低（非典型高耗电）"
        power_verdict = "低耗电假警报"
    elif (
        big_pct < float(th_cfg.get("small_core_big_pct", 10.0))
        and pct_all < float(th_cfg.get("small_core_all_pct", 8.0))
        and pct_one < float(th_cfg.get("small_core_one_pct", 30.0))
        and effective_proc_all_pct < 15.0
    ):
        tier_tag = "小核低频"
        severity_verdict = "低耗电 / 疑似小核假警报"
        power_verdict = "低耗电假警报"
    else:
        tier_tag = "中核为主"
        severity_verdict = "中度 CPU 负载（建议结合业务场景核验）"
        power_verdict = "异常偏高"

    # 2. 6 类死法判定（外置关键词 + 量化门槛）
    th_low = th.lower()
    proc_low = proc.lower()
    runnable_ms = top.get("runnable_ms")
    unint_ms = top.get("uninterruptible_ms")

    render_th_kw = tuple(str(x).lower() for x in (kw_cfg.get("render_threads") or ()))
    render_slice_kw = tuple(str(x).lower() for x in (kw_cfg.get("render_slices") or ()))
    ipc_th_kw = tuple(str(x).lower() for x in (kw_cfg.get("ipc_threads") or ()))
    io_th_kw = tuple(str(x).lower() for x in (kw_cfg.get("io_threads") or ()))
    io_slice_kw = tuple(str(x).lower() for x in (kw_cfg.get("io_slices") or ()))

    def _slice_hit(keywords: tuple[str, ...], *, min_dur_ratio: float, min_count: int, min_max_ms: float = 0.0) -> bool:
        for s in top_slices_dur[:4]:
            sname = str(s.get("name") or "").lower()
            if any(k in sname for k in keywords):
                if (
                    float(s.get("total_ms") or 0.0) >= max(30.0, run_ms * min_dur_ratio)
                    or (min_max_ms > 0 and float(s.get("max_ms") or 0.0) >= min_max_ms)
                ):
                    return True
        for s in top_slices_cnt[:4]:
            sname = str(s.get("name") or "").lower()
            if any(k in sname for k in keywords):
                if int(s.get("count") or 0) >= min_count:
                    return True
        return False

    ipc_count = int(ipc_summary.get("ipc_count") or 0)
    ipc_count_pct = float(ipc_summary.get("ipc_count_pct") or 0.0)
    ipc_dur_pct = float(ipc_summary.get("ipc_dur_pct") or 0.0)
    ipc_per_sec = ipc_count / dur_s
    is_ipc_thread = any(k in th_low for k in ipc_th_kw)
    is_ipc_storm = is_ipc_thread or (
        ipc_count >= int(th_cfg.get("ipc_min_count", 20))
        and (
            ipc_per_sec >= float(th_cfg.get("ipc_min_per_sec", 10.0))
            or ipc_dur_pct >= float(th_cfg.get("ipc_min_dur_pct", 25.0))
            or ipc_count_pct >= float(th_cfg.get("ipc_min_count_pct", 30.0))
        )
    )
    is_render_hit = (
        any(k in th_low or k in proc_low for k in render_th_kw)
        or _slice_hit(render_slice_kw, min_dur_ratio=0.15, min_count=15)
    )
    is_io_hit = (
        any(k in th_low for k in io_th_kw)
        or _slice_hit(io_slice_kw, min_dur_ratio=0.15, min_count=30, min_max_ms=20.0)
        or (unint_ms is not None and float(unint_ms) >= max(200.0, run_ms * 0.3))
    )

    pattern_type = "业务高负载"
    owner_hint = f"「{proc}」对应业务团队"
    need_hiperf = False

    if tier_tag in ("小核低频", "低负载"):
        pattern_type = "小核假警报"
        owner_hint = "可暂缓转单（低耗电）"
    elif is_render_hit:
        pattern_type = "渲染死刷新"
        owner_hint = "图形渲染团队" if ("render_service" in proc_low or "render-service" in proc_low) else f"「{proc}」UI/渲染团队"
    elif is_ipc_storm:
        pattern_type = "IPC风暴"
        # 优先使用 Binder A -> B 跨进程配对的上游发起方
        matched_bp = next(
            (bp for bp in binder_pairs if bp.get("server_process") == proc and bp.get("client_process") != proc),
            None,
        )
        if matched_bp:
            owner_hint = f"优先排查上游调用方「{matched_bp['client_process']}」（连带「{proc}」）"
        elif top_wakers:
            w_proc = top_wakers[0]["waker_process"]
            if w_proc and w_proc != proc and "kernel" not in w_proc.lower() and "unknown" not in w_proc.lower():
                owner_hint = f"优先排查上游调用方「{w_proc}」（连带「{proc}」）"
    elif avg_ms <= float(th_cfg.get("sawtooth_max_avg_slice_ms", 2.0)) and sched_per_sec >= float(
        th_cfg.get("sawtooth_min_sched_per_sec", 60.0)
    ):
        pattern_type = "高频锯齿唤醒"
        if top_wakers:
            w_proc = top_wakers[0]["waker_process"]
            owner_hint = f"优先排查唤醒源「{w_proc}」与「{proc}」"
    elif is_io_hit:
        pattern_type = "重计算/IO阻塞"
    elif avg_ms >= float(th_cfg.get("spin_min_avg_slice_ms", 8.0)) and pct_one >= float(
        th_cfg.get("spin_min_one_core_pct", 65.0)
    ):
        if has_slices or has_scoped_perf:
            pattern_type = "纯逻辑死循环"
        else:
            pattern_type = "黑盒满载(缺HiPerf)"
            need_hiperf = True
    elif not has_slices and not has_scoped_perf:
        pattern_type = "黑盒满载(缺HiPerf)"
        need_hiperf = True

    # 白名单：正常重型前台（如游戏/视频播放），若非异常死循环/IPC风暴则标注“正常前台重负载”
    norm_fg_wl = tuple(str(x).lower() for x in (wl_cfg.get("normal_foreground_processes") or ()))
    is_whitelisted_fg = any(w and w in proc_low for w in norm_fg_wl)
    if is_whitelisted_fg and pattern_type not in ("IPC风暴", "纯逻辑死循环", "高频锯齿唤醒"):
        power_verdict = "正常前台重负载"
        severity_verdict = "白名单前台重负载（需结合实测场景核验）"

    if need_hiperf and power_verdict == "异常偏高":
        power_verdict = "需补抓HiPerf"

    # 3. 选取核心线索（优先采用 HiPerf 业务层回溯调用者，解开 memcpy/malloc 黑盒）
    top_perf = scoped_perf[0] if scoped_perf else None
    if top_perf:
        clue_tag = top_perf.get("business_caller") or top_perf["symbol"]
        confidence = "高"
        attr_status = "根因已定位"
    elif top_slices_dur:
        clue_tag = top_slices_dur[0]["name"]
        confidence = "高" if pct_one >= 35.0 else "中"
        attr_status = "根因已定位"
    elif top_slices_cnt:
        clue_tag = top_slices_cnt[0]["name"]
        confidence = "中"
        attr_status = "根因已定位"
    elif top_wakers:
        clue_tag = f"Waker:{top_wakers[0]['waker_process']}"
        confidence = "中"
        attr_status = "疑似对象(缺函数符号)" if need_hiperf else "根因已定位"
    else:
        clue_tag = "无打点无HiPerf"
        confidence = "中" if tier_tag in ("小核低频", "低负载") else "低"
        attr_status = "小核假警报" if tier_tag in ("小核低频", "低负载") else "疑似对象(缺函数符号)"

    clue_tag_short = str(clue_tag)[:48]

    pwr_share_txt = (
        f"，频点加权算力 {top['weighted_mhz_ms']:.0f} MHz·ms（占估算能耗 {top['est_power_share_pct']:.1f}%）"
        if top.get("weighted_mhz_ms") is not None and top.get("est_power_share_pct") is not None
        else ""
    )
    clues: list[str] = [
        f"头号线程 {proc}/{th} (TID={top['tid']}) 占单核 {pct_one:.1f}%（占全机 {pct_all:.1f}%），大核占比 {big_pct:.1f}%{pwr_share_txt}，调度 {sched_cnt} 次（单次均长 {avg_ms:.2f}ms，最长 {top['max_slice_ms']:.1f}ms）"
    ]
    if dominant_multi_proc is not None:
        clues.append(
            f"多线程并发提示：进程 `{dominant_multi_proc['process_name']}` 共有 {dominant_multi_proc['active_threads']} 条活跃线程，合计占全机算力 {dominant_multi_proc['pct_of_all_cores']:.1f}%（高于单线程头号进程 `{proc}` 的 {multi_thread_same_proc_pct:.1f}%），需同步核查该线程池"
        )

    # 长 Trace 峰值窗快览提示
    peak_top = summary.get("peak_window_top_threads") or []
    if peak_top and peak_top[0]["tid"] != top["tid"] and float(peak_top[0].get("pct_of_one_core") or 0.0) >= 35.0:
        pk0 = peak_top[0]
        clues.append(
            f"峰值尖峰差异：全段头号为 `{th}`，但峰值窗（{ov.get('peak_window')}）内头号飙高线程为 `{pk0['process_name']}/{pk0['thread_name']}`(TID={pk0['tid']}，占单核 {pk0['pct_of_one_core']}%)，建议加 `--auto-peak` 聚焦分析"
        )

    if top_slices_dur:
        s0 = top_slices_dur[0]
        clues.append(
            f"最耗时打点 `{s0['name']}` 累计 {s0['total_ms']:.1f}ms（{s0['count']} 次，均 {s0['avg_ms']:.2f}ms，最大 {s0['max_ms']:.1f}ms）"
        )
    if top_slices_cnt and (not top_slices_dur or top_slices_cnt[0]["name"] != top_slices_dur[0]["name"]):
        c0 = top_slices_cnt[0]
        clues.append(f"最高频打点 `{c0['name']}` 重复 {c0['count']} 次（累计 {c0['total_ms']:.1f}ms）")
    if ipc_count > 0:
        clues.append(
            f"Binder/IPC 打点 {ipc_count} 次（占打点次数 {ipc_count_pct:.1f}%，累计 {ipc_summary.get('ipc_total_ms', 0.0):.1f}ms / 占打点耗时 {ipc_dur_pct:.1f}%）"
        )
    if binder_pairs:
        bp0 = binder_pairs[0]
        clues.append(
            f"Binder 跨进程配对头号：`{bp0['client_process']}` → `{bp0['server_process']}`（{bp0['count']} 次，累计 {bp0['total_ms']}ms，来源：{bp0['source']}）"
        )
    if scoped_perf:
        p0 = scoped_perf[0]
        if p0.get("business_caller"):
            clues.append(
                f"HiPerf 业务调用链回溯（{ov.get('perf_scope') or '聚焦范围'}）：底层叶函数 `{p0['symbol']}` ({p0['share_pct']:.1f}%) 向上定位到业务调用者 `{p0['business_caller']}`（{p0.get('business_file') or ''}），链路：`{p0.get('caller_chain')}`"
            )
        else:
            chain_txt = f"，调用链：`{p0['caller_chain']}`" if p0.get("caller_chain") else ""
            clues.append(
                f"HiPerf 火焰图平顶函数（{ov.get('perf_scope') or '聚焦范围'}）`{p0['symbol']}` 占加权采样 {p0['share_pct']:.1f}%（{p0['file_path']}）{chain_txt}"
            )
    elif perf_symbols:
        p0 = perf_symbols[0]
        clues.append(
            f"全机 HiPerf 参考热点（未匹配到头号线程 TID={top['tid']}）`{p0['symbol']}` 占全机 {p0['share_pct']:.1f}%（{p0['file_path']}）"
        )
    if top_wakers:
        w0 = top_wakers[0]
        clues.append(f"头号唤醒源 `{w0['waker_process']}/{w0['waker_thread']}` 唤醒 {w0['wakeup_count']} 次")
    if runnable_ms is not None and run_ms > 0 and runnable_ms >= run_ms * 0.5 and runnable_ms >= 200.0:
        clues.append(
            f"头号线程 Runnable（等核排队）达 {runnable_ms:.1f}ms（约为 Running 的 {runnable_ms * 100.0 / run_ms:.0f}%），存在明显 CPU 抢核竞争"
        )
    if unint_ms is not None and unint_ms >= 200.0:
        clues.append(
            f"头号线程 D 态（Uninterruptible Sleep，IO/内核阻塞）达 {unint_ms:.1f}ms，需排查磁盘 IO 或低内存 pageFault 读 page cache"
        )
    if need_hiperf:
        clues.append(
            f"本线程未录到应用打点且无归属该线程的 HiPerf 采样，建议补抓：`hiperf record -p {top['pid']} -d 15 --call-stack dwarf -o /data/local/tmp/perf.data`"
        )

    # CPU Idle / IRQ / 帧率 / 阻塞 / 内存GC / 功耗计数器 联动线索
    idle_info = summary.get("cpu_idle_analysis") or {}
    if idle_info:
        poor_txt = "（深睡不足，疑似高频唤醒阻止进深睡）" if idle_info.get("poor_deep_idle") else ""
        clues.append(
            f"CPU Idle 深度：Active {idle_info.get('avg_active_pct')}% / 浅睡 {idle_info.get('avg_shallow_idle_pct')}% / 深睡 {idle_info.get('avg_deep_idle_pct')}%{poor_txt}"
        )

    irq_info = summary.get("irq_analysis") or {}
    if irq_info:
        hw_irqs = irq_info.get("hw_irqs") or []
        if hw_irqs and float(hw_irqs[0].get("total_ms") or 0.0) >= 20.0:
            iq0 = hw_irqs[0]
            clues.append(
                f"硬件中断热点：IRQ `{iq0['name']}` 累计 {iq0['total_ms']}ms（{iq0['count']} 次，占单核 {iq0['pct_of_one_core']}%）"
            )

    frame_info = summary.get("frame_analysis") or {}
    if frame_info:
        fps_bits = []
        if frame_info.get("rs_fps") is not None:
            fps_bits.append(f"RS 实测 {frame_info['rs_fps']}fps")
        if frame_info.get("app_max_fps") is not None:
            fps_bits.append(f"App 最高 {frame_info['app_max_fps']}fps")
        if frame_info.get("hidump_fps"):
            fps_bits.append(f"hidump 均帧 {frame_info['hidump_fps']['avg_fps']}fps")
        jank_cnt = int(frame_info.get("jank_frames") or 0)
        tot_f = int(frame_info.get("total_frames") or 0)
        jank_pct = float(frame_info.get("jank_pct") or 0.0)
        jank_side = frame_info.get("jank_side") or ""
        hi_ref_txt = "，疑似高刷锁死" if frame_info.get("high_refresh_suspected") else ""
        if fps_bits or jank_cnt > 0:
            jank_desc = f"，卡顿帧 {jank_cnt}/{tot_f}（{jank_pct}%，{jank_side}）" if tot_f > 0 and jank_cnt > 0 else ""
            clues.append(f"帧率与卡顿：{' / '.join(fps_bits) or '已检测帧数据'}{hi_ref_txt}{jank_desc}")
        if pattern_type == "业务高负载" and frame_info.get("high_refresh_suspected"):
            pattern_type = "渲染死刷新"
            owner_hint = "图形渲染团队" if ("render_service" in proc_low or "render-service" in proc_low) else f"「{proc}」UI/渲染团队"

    blk_info = summary.get("blocking_analysis") or {}
    if blk_info:
        d_list = blk_info.get("d_state_blockers") or []
        if d_list and float(d_list[0].get("total_ms") or 0.0) >= 50.0:
            d0 = d_list[0]
            pf_note = "（疑似低内存 pageFault / 磁盘 IO）" if d0.get("is_pagefault") or d0.get("is_io_wait") else ""
            clues.append(
                f"D 态阻塞归因：`{d0['process_name']}/{d0['thread_name']}` 阻塞在 `{d0['blocked_function']}` 累计 {d0['total_ms']}ms（{d0['count']} 次）{pf_note}"
            )
        r_list = blk_info.get("runnable_victims") or []
        starved = [x for x in r_list if x.get("is_starved_victim")]
        if starved:
            rv0 = starved[0]
            clues.append(
                f"抢核受害者：`{rv0['process_name']}/{rv0['thread_name']}`(TID={rv0['tid']}) Runnable 排队 {rv0['runnable_ms']}ms（最长单次 {rv0['max_runnable_ms']}ms）"
            )
        l_list = blk_info.get("lock_contention_slices") or []
        if l_list and float(l_list[0].get("total_ms") or 0.0) >= 50.0:
            l0 = l_list[0]
            clues.append(
                f"锁竞争热点：`{l0['process_name']}/{l0['thread_name']}` 在 `{l0['name']}` 累计等锁 {l0['total_ms']}ms（{l0['count']} 次）"
            )

    mem_info = summary.get("memory_gc_analysis") or {}
    if mem_info:
        gc_cnt = int(mem_info.get("gc_count") or 0)
        gc_ms = float(mem_info.get("gc_total_ms") or 0.0)
        if gc_cnt > 0 and (mem_info.get("gc_storm_suspected") or gc_ms >= 50.0):
            storm_txt = "（疑似频繁 GC 抖动）" if mem_info.get("gc_storm_suspected") else ""
            clues.append(
                f"GC 抖动：窗口内触发 GC {gc_cnt} 次（累计 {gc_ms}ms，{mem_info.get('gc_freq_per_sec', 0.0)} 次/秒）{storm_txt}"
            )
        proc_mems = mem_info.get("process_memory") or []
        if proc_mems:
            pm0 = proc_mems[0]
            delta_s = f"{pm0['delta_mb']:+.1f}MB" if pm0.get("delta_mb") is not None else "0.0MB"
            clues.append(
                f"内存水位峰值：`{pm0['process_name']}` {pm0['metric_name']} 峰值 {pm0['peak_mb']}MB（窗口变化 {delta_s}）"
            )
        if mem_info.get("low_memory_suspected"):
            clues.append(
                f"低内存告警：系统可用内存最低降至 {mem_info.get('min_mem_available_mb')}MB，易诱发 pageFault 与 GC 耗电"
            )

    pwr_info = summary.get("power_counter_analysis") or {}
    if pwr_info:
        counters = pwr_info.get("counters") or []
        peak_linked = [c for c in counters if c.get("peak_window_avg") is not None]
        for c in (peak_linked[:2] if peak_linked else counters[:2]):
            if c.get("peak_window_avg") is not None:
                vs = c.get("peak_vs_overall_pct")
                vs_txt = f"（较全段 {vs:+.1f}%）" if vs is not None else ""
                clues.append(
                    f"功耗/温控联动：[{c['category']}] `{c['name']}` 全段均 {c['avg_val']}，CPU 峰值窗均 {c['peak_window_avg']}{vs_txt}"
                )
            else:
                clues.append(
                    f"系统计数器：[{c['category']}] `{c['name']}` 均 {c['avg_val']}（最小 {c['min_val']} / 最大 {c['max_val']}）"
                )

    # 知识库只读撞库结果联动
    mem_hits = summary.get("memory_matches") or []
    confirmed_hit = next((m for m in mem_hits if m.get("status") == "confirmed"), None)
    if confirmed_hit:
        hit_team = confirmed_hit.get("owner_team") or owner_hint
        if confirmed_hit.get("owner_team"):
            owner_hint = f"{confirmed_hit['owner_team']}（命中历史已结案案例 #{confirmed_hit['case_id']}）"
        clues.insert(
            0,
            f"知识库撞库命中（已确认案例 #{confirmed_hit['case_id']}）：`{confirmed_hit['case_title']}` — {confirmed_hit['root_cause_detail']}（历史归属：{hit_team}）",
        )
    elif mem_hits:
        m0 = mem_hits[0]
        clues.append(
            f"知识库候选参考（案例 #{m0['case_id']}）：`{m0['case_title']}` — {m0['root_cause_detail']}"
        )

    fingerprint = f"TRACE_CPU | {proc}/{norm_th} | {pattern_type} | {tier_tag} | {clue_tag_short}"
    headline = (
        f"{severity_verdict}：头号元凶为 {proc} 的 {th}(TID={top['tid']})，"
        f"占单核 {pct_one:.1f}%（大核 {big_pct:.1f}%），模式指向「{pattern_type}」，建议：{owner_hint}。"
    )
    win_desc = ov.get("window_range_desc") or "全段"
    src_name = summary.get("source_name") or Path(str(summary.get("source_path") or "trace")).name
    transfer_comment = (
        f"【CPU高负载 Trace 定位】样本 `{src_name}` 在 `{win_desc}` 出现 CPU 负载热点，"
        f"头号对象为 `{proc}` 的 `{th}(TID={top['tid']})`，占单核 `{pct_one:.1f}%`（大核占比 `{big_pct:.1f}%`），"
        f"形态属 `{pattern_type}`，关键线索：`{clue_tag_short}`。请「{owner_hint}」协助排查。"
    )

    return {
        "severity_verdict": severity_verdict,
        "power_verdict": power_verdict,
        "attribution_status": attr_status,
        "pattern_type": pattern_type,
        "confidence": confidence,
        "owner_team": owner_hint,
        "fingerprint": fingerprint,
        "headline": headline,
        "transfer_comment": transfer_comment,
        "clues": clues,
        "need_hiperf": need_hiperf,
    }


def _attach_contract_fields(summary: dict[str, Any], rules: dict[str, Any] | None = None) -> dict[str, Any]:
    """将模板与看板约定的顶层字段（skill/power_verdict/summary/transfer_comment/trace_metrics 等）合入结果。"""
    diag = summary.get("diagnosis") or _evaluate_diagnosis(summary, rules=rules)
    summary["diagnosis"] = diag
    ov = summary.get("overview") or {}
    threads = summary.get("top_threads") or []
    top = threads[0] if threads else None
    tid_key = str(top["tid"]) if top else ""
    slices_info = (summary.get("top_slices_by_tid") or {}).get(tid_key) or {}
    dur_slices = slices_info.get("by_duration") or []
    cnt_slices = slices_info.get("by_count") or []
    wakers = (summary.get("top_wakers_by_tid") or {}).get(tid_key) or []
    perfs = summary.get("top_perf_symbols") or []
    ipc_info = slices_info.get("ipc_summary") or {}

    formatted_slices = [
        f"{s['name']} ({s['total_ms']}ms, {s['count']}次)" for s in (dur_slices[:5] if dur_slices else cnt_slices[:5])
    ]
    formatted_perfs = [
        (
            f"{p['business_caller']} -> {p['symbol']} ({p['share_pct']}%)"
            if p.get("business_caller")
            else f"{p['file_path']} :: {p['symbol']} ({p['share_pct']}%)"
        )
        for p in perfs[:5]
    ]
    formatted_wakers = [
        f"{w['waker_process']}/{w['waker_thread']} ({w['wakeup_count']}次)" for w in wakers[:5]
    ]

    trace_metrics: dict[str, Any] = {
        "duration_sec": ov.get("window_duration_sec"),
        "total_duration_sec": ov.get("total_duration_sec"),
        "peak_window": ov.get("peak_window"),
        "top_process": top["process_name"] if top else None,
        "top_pid": top["pid"] if top else None,
        "top_thread": top["thread_name"] if top else None,
        "top_tid": top["tid"] if top else None,
        "running_ms": top["running_ms"] if top else None,
        "pct_of_one_core": top["pct_of_one_core"] if top else None,
        "pct_of_all_cores": top["pct_of_all_cores"] if top else None,
        "sched_count": top["sched_count"] if top else None,
        "avg_slice_ms": top["avg_slice_ms"] if top else None,
        "max_slice_ms": top["max_slice_ms"] if top else None,
        "big_core_pct": top["big_core_pct"] if top else None,
        "weighted_mhz_ms": top.get("weighted_mhz_ms") if top else None,
        "est_power_share_pct": top.get("est_power_share_pct") if top else None,
        "ipc_count": ipc_info.get("ipc_count"),
        "ipc_count_pct": ipc_info.get("ipc_count_pct"),
        "ipc_dur_pct": ipc_info.get("ipc_dur_pct"),
        "business_caller": perfs[0].get("business_caller") if perfs else None,
        "top_slices": formatted_slices,
        "top_perf_symbols": formatted_perfs,
        "top_wakers": formatted_wakers,
    }

    if summary.get("binder_pairs"):
        trace_metrics["binder_pairs"] = [
            f"{bp['client_process']} -> {bp['server_process']} ({bp['count']}次, {bp['total_ms']}ms)"
            for bp in summary["binder_pairs"][:5]
        ]

    idle_info = summary.get("cpu_idle_analysis") or {}
    if idle_info:
        trace_metrics["cpu_idle_summary"] = {
            "avg_active_pct": idle_info.get("avg_active_pct"),
            "avg_shallow_idle_pct": idle_info.get("avg_shallow_idle_pct"),
            "avg_deep_idle_pct": idle_info.get("avg_deep_idle_pct"),
            "poor_deep_idle": idle_info.get("poor_deep_idle"),
        }

    irq_info = summary.get("irq_analysis") or {}
    if irq_info:
        hw_irqs = irq_info.get("hw_irqs") or []
        trace_metrics["irq_summary"] = {
            "total_hw_irq_ms": irq_info.get("total_hw_irq_ms"),
            "total_kernel_irq_thread_ms": irq_info.get("total_kernel_irq_thread_ms"),
            "top_hw_irq": f"{hw_irqs[0]['name']} ({hw_irqs[0]['total_ms']}ms)" if hw_irqs else None,
        }

    frame_info = summary.get("frame_analysis") or {}
    if frame_info:
        trace_metrics["frame_summary"] = {
            "source": frame_info.get("source"),
            "total_frames": frame_info.get("total_frames"),
            "rs_fps": frame_info.get("rs_fps"),
            "app_max_fps": frame_info.get("app_max_fps"),
            "jank_frames": frame_info.get("jank_frames"),
            "jank_pct": frame_info.get("jank_pct"),
            "jank_side": frame_info.get("jank_side"),
            "high_refresh_suspected": frame_info.get("high_refresh_suspected"),
        }

    blk_info = summary.get("blocking_analysis") or {}
    if blk_info:
        d_list = blk_info.get("d_state_blockers") or []
        r_list = blk_info.get("runnable_victims") or []
        l_list = blk_info.get("lock_contention_slices") or []
        trace_metrics["blocking_summary"] = {
            "top_d_blocker": (
                f"{d_list[0]['process_name']}/{d_list[0]['thread_name']} :: {d_list[0]['blocked_function']} ({d_list[0]['total_ms']}ms)"
                if d_list
                else None
            ),
            "top_runnable_victim": (
                f"{r_list[0]['process_name']}/{r_list[0]['thread_name']} ({r_list[0]['runnable_ms']}ms)"
                if r_list
                else None
            ),
            "lock_contention_total_ms": round(sum(float(x.get("total_ms") or 0.0) for x in l_list), 2),
        }

    mem_info = summary.get("memory_gc_analysis") or {}
    if mem_info:
        pm = mem_info.get("process_memory") or []
        trace_metrics["memory_gc_summary"] = {
            "gc_count": mem_info.get("gc_count", 0),
            "gc_total_ms": mem_info.get("gc_total_ms", 0.0),
            "gc_storm_suspected": mem_info.get("gc_storm_suspected", False),
            "top_rss_process": pm[0]["process_name"] if pm else None,
            "top_rss_mb": pm[0]["peak_mb"] if pm else None,
            "min_mem_available_mb": mem_info.get("min_mem_available_mb"),
            "low_memory_suspected": mem_info.get("low_memory_suspected", False),
        }

    pwr_info = summary.get("power_counter_analysis") or {}
    if pwr_info:
        ctrs = pwr_info.get("counters") or []
        trace_metrics["power_counter_summary"] = {
            "counter_count": len(ctrs),
            "hisys_event_types": len(pwr_info.get("hisys_power_events") or []),
            "highlights": [
                f"{c['name']}: avg={c['avg_val']}, peak={c.get('peak_window_avg')}"
                for c in ctrs[:4]
            ],
        }

    if summary.get("memory_matches"):
        trace_metrics["memory_hits"] = [
            f"#{m['case_id']}({m['status']}) {m['case_title']}" for m in summary["memory_matches"][:3]
        ]

    summary["skill"] = "trace-cpu-review"
    summary["fingerprint"] = diag.get("fingerprint")
    summary["power_verdict"] = diag.get("power_verdict")
    summary["attribution_status"] = diag.get("attribution_status")
    summary["owner_team"] = diag.get("owner_team")
    summary["confidence"] = diag.get("confidence")
    summary["pattern_type"] = diag.get("pattern_type")
    summary["summary"] = diag.get("headline")
    summary["transfer_comment"] = diag.get("transfer_comment")
    summary["trace_metrics"] = trace_metrics
    return summary


def _score_representative(sample: dict[str, Any]) -> tuple[int, float, str]:
    """为批量聚类挑选最具复核价值的代表样本（证据越全 + 负载越典型排越前）。"""
    ov = sample.get("overview") or {}
    caps = set(ov.get("capabilities") or [])
    score = 0
    if "cpu_frequency" in caps:
        score += 3
    if "hiperf" in caps and (sample.get("top_perf_symbols") or []):
        score += 4
    if "callstack" in caps or "slice" in caps:
        score += 2
    if any(c.startswith("wakeup_") for c in caps):
        score += 2
    if "frame_slice" in caps:
        score += 1
    if "thread_state" in caps:
        score += 1
    threads = sample.get("top_threads") or []
    pct_one = float(threads[0].get("pct_of_one_core") or 0.0) if threads else 0.0
    return (score, pct_one, str(sample.get("source_name") or ""))


def _build_batch_payload(results: list[dict[str, Any]]) -> dict[str, Any]:
    clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in results:
        fp = (r.get("diagnosis") or {}).get("fingerprint") or r.get("fingerprint") or "TRACE_CPU | unknown"
        clusters[fp].append(r)
    total = len(results)
    sorted_clusters = sorted(clusters.items(), key=lambda kv: -len(kv[1]))
    cluster_rows = []
    for fp, items in sorted_clusters:
        best_rep = max(items, key=_score_representative)
        d0 = best_rep.get("diagnosis") or {}
        caps = (best_rep.get("overview") or {}).get("capabilities") or []
        cluster_rows.append(
            {
                "fingerprint": fp,
                "count": len(items),
                "share_pct": round(len(items) * 100.0 / total, 1) if total else 0.0,
                "pattern_type": d0.get("pattern_type"),
                "owner_team": d0.get("owner_team"),
                "recommended_representative": best_rep.get("source_name"),
                "representative_reason": f"证据最完整（含 {', '.join(caps[:5]) or '基础调度'}）",
                "samples": [x.get("source_name") for x in items],
            }
        )
    top_rep = max(sorted_clusters[0][1], key=_score_representative) if sorted_clusters else {}
    top_diag = top_rep.get("diagnosis") or {}
    return {
        "skill": "trace-cpu-review",
        "mode": "batch",
        "total": total,
        "cluster_count": len(sorted_clusters),
        "fingerprint": top_diag.get("fingerprint"),
        "power_verdict": top_diag.get("power_verdict"),
        "attribution_status": top_diag.get("attribution_status"),
        "owner_team": top_diag.get("owner_team"),
        "confidence": top_diag.get("confidence"),
        "pattern_type": top_diag.get("pattern_type"),
        "summary": (
            f"批量分析共 {total} 份 Trace，聚出 {len(sorted_clusters)} 个指纹簇；"
            f"头号簇占 {cluster_rows[0]['count']}/{total} 份（{cluster_rows[0]['share_pct']}%），"
            f"推荐代表样本 `{cluster_rows[0]['recommended_representative']}`：{top_diag.get('headline', '')}"
            if cluster_rows
            else "未发现有效 Trace 样本。"
        ),
        "transfer_comment": top_diag.get("transfer_comment"),
        "trace_metrics": top_rep.get("trace_metrics"),
        "clusters": cluster_rows,
        "items": results,
    }
