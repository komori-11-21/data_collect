from __future__ import annotations

from typing import Any

from .sqlite_utils import _normalize_thread_name


def _avg_big_core_stats(summary: dict[str, Any]) -> tuple[float, float | None]:
    cpus = summary.get("cpu_summary") or []
    big_cpus = [c for c in cpus if c.get("tier") == "大核"]
    if not big_cpus:
        return 0.0, None
    avg_util = round(sum(float(c.get("util_pct") or 0.0) for c in big_cpus) / len(big_cpus), 1)
    freqs = [float(c["avg_mhz"]) for c in big_cpus if c.get("avg_mhz") is not None]
    avg_freq = round(sum(freqs) / len(freqs), 0) if freqs else None
    return avg_util, avg_freq


def _total_cores_used(summary: dict[str, Any]) -> float:
    cpus = summary.get("cpu_summary") or []
    if cpus:
        return round(sum(float(c.get("util_pct") or 0.0) for c in cpus) / 100.0, 2)
    procs = summary.get("top_processes") or []
    return round(sum(float(p.get("pct_of_one_core") or 0.0) for p in procs) / 100.0, 2)


def _total_weighted_mhz_ms(summary: dict[str, Any]) -> float:
    procs = summary.get("top_processes") or []
    return round(sum(float(p.get("weighted_mhz_ms") or 0.0) for p in procs), 1)


def compare_traces(target: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """对比目标 Trace（异常/新版本）与基线 Trace（正常/老版本），定位 CPU/频点/打点/帧率/内存/功耗的劣化增量。"""
    t_name = target.get("source_name") or "target"
    b_name = baseline.get("source_name") or "baseline"
    t_dur = max(float((target.get("overview") or {}).get("window_duration_sec") or 1.0), 0.001)
    b_dur = max(float((baseline.get("overview") or {}).get("window_duration_sec") or 1.0), 0.001)

    t_cores = _total_cores_used(target)
    b_cores = _total_cores_used(baseline)
    t_big_util, t_big_mhz = _avg_big_core_stats(target)
    b_big_util, b_big_mhz = _avg_big_core_stats(baseline)
    t_wmhz_per_s = round(_total_weighted_mhz_ms(target) / t_dur, 1)
    b_wmhz_per_s = round(_total_weighted_mhz_ms(baseline) / b_dur, 1)

    # 1. 进程级差分（按每秒占比 pct_of_one_core 归一化比较，消除两份 Trace 时长差异）
    t_proc_map = {str(p["process_name"]): p for p in (target.get("top_processes") or [])}
    b_proc_map = {str(p["process_name"]): p for p in (baseline.get("top_processes") or [])}
    proc_diffs: list[dict[str, Any]] = []
    for pname in set(t_proc_map.keys()) | set(b_proc_map.keys()):
        tp = t_proc_map.get(pname)
        bp = b_proc_map.get(pname)
        t_pct = float(tp.get("pct_of_one_core") or 0.0) if tp else 0.0
        b_pct = float(bp.get("pct_of_one_core") or 0.0) if bp else 0.0
        delta_pct = round(t_pct - b_pct, 1)
        t_w = round(float(tp.get("weighted_mhz_ms") or 0.0) / t_dur, 1) if (tp and tp.get("weighted_mhz_ms") is not None) else None
        b_w = round(float(bp.get("weighted_mhz_ms") or 0.0) / b_dur, 1) if (bp and bp.get("weighted_mhz_ms") is not None) else None
        delta_w = round((t_w or 0.0) - (b_w or 0.0), 1) if (t_w is not None or b_w is not None) else None
        if bp is None and t_pct >= 5.0:
            tag = "新增热点"
        elif delta_pct >= 15.0 or (b_pct > 0 and t_pct >= b_pct * 1.8 and delta_pct >= 8.0):
            tag = "显著劣化"
        elif delta_pct >= 3.0:
            tag = "小幅上升"
        elif delta_pct <= -5.0:
            tag = "明显回落"
        else:
            tag = "基本持平"
        proc_diffs.append(
            {
                "process_name": pname,
                "baseline_pct_one_core": b_pct,
                "target_pct_one_core": t_pct,
                "delta_pct_one_core": delta_pct,
                "baseline_weighted_mhz_per_s": b_w,
                "target_weighted_mhz_per_s": t_w,
                "delta_weighted_mhz_per_s": delta_w,
                "status": tag,
            }
        )
    proc_diffs.sort(
        key=lambda x: (
            -(x["delta_weighted_mhz_per_s"] if x["delta_weighted_mhz_per_s"] is not None else x["delta_pct_one_core"] * 20.0),
            -x["delta_pct_one_core"],
        )
    )

    # 2. 线程级差分（按 process_name + 归一化线程名 合并，防止跨次录制 TID 变化）
    def _agg_threads(summary: dict[str, Any], dur_s: float) -> dict[tuple[str, str], dict[str, float]]:
        acc: dict[tuple[str, str], dict[str, float]] = {}
        for th in summary.get("top_threads") or []:
            key = (str(th["process_name"]), _normalize_thread_name(str(th["thread_name"])))
            cur = acc.setdefault(key, {"pct_one": 0.0, "big_pct_w": 0.0, "wmhz_s": 0.0, "has_w": 0.0})
            p1 = float(th.get("pct_of_one_core") or 0.0)
            cur["pct_one"] += p1
            cur["big_pct_w"] += p1 * float(th.get("big_core_pct") or 0.0)
            if th.get("weighted_mhz_ms") is not None:
                cur["wmhz_s"] += float(th["weighted_mhz_ms"]) / dur_s
                cur["has_w"] = 1.0
        return acc

    t_th_map = _agg_threads(target, t_dur)
    b_th_map = _agg_threads(baseline, b_dur)
    thread_diffs: list[dict[str, Any]] = []
    for key in set(t_th_map.keys()) | set(b_th_map.keys()):
        tt = t_th_map.get(key)
        bt = b_th_map.get(key)
        t_pct = round(tt["pct_one"], 1) if tt else 0.0
        b_pct = round(bt["pct_one"], 1) if bt else 0.0
        delta_pct = round(t_pct - b_pct, 1)
        t_big = round(tt["big_pct_w"] / tt["pct_one"], 1) if (tt and tt["pct_one"] > 0) else 0.0
        b_big = round(bt["big_pct_w"] / bt["pct_one"], 1) if (bt and bt["pct_one"] > 0) else 0.0
        has_w = bool((tt and tt["has_w"]) or (bt and bt["has_w"]))
        t_w = round(tt["wmhz_s"], 1) if (tt and tt["has_w"]) else (0.0 if has_w else None)
        b_w = round(bt["wmhz_s"], 1) if (bt and bt["has_w"]) else (0.0 if has_w else None)
        delta_w = round((t_w or 0.0) - (b_w or 0.0), 1) if has_w else None
        status = "新增热点" if (bt is None and t_pct >= 5.0) else ("显著劣化" if delta_pct >= 12.0 else ("回落" if delta_pct <= -5.0 else "变化"))
        thread_diffs.append(
            {
                "process_name": key[0],
                "thread_group": key[1],
                "baseline_pct_one_core": b_pct,
                "target_pct_one_core": t_pct,
                "delta_pct_one_core": delta_pct,
                "baseline_big_core_pct": b_big,
                "target_big_core_pct": t_big,
                "delta_weighted_mhz_per_s": delta_w,
                "status": status,
            }
        )
    thread_diffs.sort(
        key=lambda x: (
            -(x["delta_weighted_mhz_per_s"] if x["delta_weighted_mhz_per_s"] is not None else x["delta_pct_one_core"] * 20.0),
            -x["delta_pct_one_core"],
        )
    )

    # 3. 扩展维度差分（帧率/卡顿、内存/GC、功耗计数器、CPU Idle）
    ext_diffs: list[dict[str, Any]] = []
    tf, bf = target.get("frame_analysis") or {}, baseline.get("frame_analysis") or {}
    if tf or bf:
        if tf.get("rs_fps") is not None or bf.get("rs_fps") is not None:
            tv, bv = float(tf.get("rs_fps") or 0.0), float(bf.get("rs_fps") or 0.0)
            ext_diffs.append({"dimension": "帧率", "metric": "RS 实测 FPS", "baseline": bv, "target": tv, "delta": round(tv - bv, 1)})
        if tf.get("jank_pct") is not None or bf.get("jank_pct") is not None:
            tv, bv = float(tf.get("jank_pct") or 0.0), float(bf.get("jank_pct") or 0.0)
            ext_diffs.append({"dimension": "帧率", "metric": "卡顿帧占比(%)", "baseline": bv, "target": tv, "delta": round(tv - bv, 1)})

    tm, bm = target.get("memory_gc_analysis") or {}, baseline.get("memory_gc_analysis") or {}
    if tm or bm:
        tv, bv = float(tm.get("gc_total_ms") or 0.0), float(bm.get("gc_total_ms") or 0.0)
        if tv > 0 or bv > 0:
            ext_diffs.append({"dimension": "内存/GC", "metric": "GC 总耗时(ms)", "baseline": bv, "target": tv, "delta": round(tv - bv, 1)})

    ti, bi = target.get("cpu_idle_analysis") or {}, baseline.get("cpu_idle_analysis") or {}
    if ti and bi:
        tv, bv = float(ti.get("avg_deep_idle_pct") or 0.0), float(bi.get("avg_deep_idle_pct") or 0.0)
        ext_diffs.append({"dimension": "CPU休眠", "metric": "平均深睡占比(%)", "baseline": bv, "target": tv, "delta": round(tv - bv, 1)})

    tpwr = {c["name"]: c for c in ((target.get("power_counter_analysis") or {}).get("counters") or [])}
    bpwr = {c["name"]: c for c in ((baseline.get("power_counter_analysis") or {}).get("counters") or [])}
    for cname in sorted(set(tpwr.keys()) & set(bpwr.keys()))[:6]:
        tv, bv = float(tpwr[cname]["avg_val"]), float(bpwr[cname]["avg_val"])
        ext_diffs.append({"dimension": tpwr[cname]["category"], "metric": cname, "baseline": bv, "target": tv, "delta": round(tv - bv, 2)})

    # 4. 生成对比结论
    top_reg = next((p for p in proc_diffs if p["delta_pct_one_core"] > 0), proc_diffs[0] if proc_diffs else None)
    delta_cores = round(t_cores - b_cores, 2)
    delta_big_util = round(t_big_util - b_big_util, 1)
    delta_big_mhz = round(t_big_mhz - b_big_mhz, 0) if (t_big_mhz is not None and b_big_mhz is not None) else None

    if delta_cores >= 0.35 or delta_big_util >= 15.0 or (top_reg and top_reg["delta_pct_one_core"] >= 20.0):
        verdict = "明显劣化"
        power_verdict = "异常偏高"
    elif delta_cores <= -0.25:
        verdict = "整体优化改善"
        power_verdict = "低耗电假警报"
    else:
        verdict = "基本持平 / 轻微波动"
        power_verdict = "低耗电假警报"

    top_proc_name = top_reg["process_name"] if top_reg else "unknown"
    top_delta_pct = top_reg["delta_pct_one_core"] if top_reg else 0.0
    t_diag = target.get("diagnosis") or {}
    owner_team = f"「{top_proc_name}」对应业务团队" if top_reg and top_delta_pct > 0 else (t_diag.get("owner_team") or "待核实")

    headline = (
        f"对比结论【{verdict}】：目标 `{t_name}` 较基线 `{b_name}` 全机占用变化 {delta_cores:+.2f} 核"
        f"（大核均值利用率 {delta_big_util:+.1f}%），头号增量进程为 `{top_proc_name}`"
        f"（单核占比 {top_delta_pct:+.1f}%，{top_reg['status'] if top_reg else ''}）。"
    )
    transfer_comment = (
        f"【双 Trace 对比劣化定位】目标 `{t_name}` 对比基线 `{b_name}` 判定为「{verdict}」，"
        f"整机 CPU 增量 {delta_cores:+.2f} 核，头号劣化进程 `{top_proc_name}` 单核占比变化 {top_delta_pct:+.1f}%。"
        f"请「{owner_team}」重点排查目标版本新增/暴涨负载。"
    )

    return {
        "skill": "trace-cpu-review",
        "mode": "diff",
        "target_name": t_name,
        "baseline_name": b_name,
        "verdict": verdict,
        "fingerprint": f"TRACE_DIFF | {top_proc_name} | {verdict} | {delta_cores:+.2f}cores",
        "power_verdict": power_verdict,
        "attribution_status": "根因已定位" if (top_reg and top_delta_pct >= 10.0) else "疑似对象(缺函数符号)",
        "owner_team": owner_team,
        "confidence": "高" if (top_reg and top_delta_pct >= 15.0) else "中",
        "pattern_type": t_diag.get("pattern_type") or "对比劣化",
        "summary": headline,
        "transfer_comment": transfer_comment,
        "overview_diff": {
            "baseline_duration_sec": round(b_dur, 2),
            "target_duration_sec": round(t_dur, 2),
            "baseline_cores_used": b_cores,
            "target_cores_used": t_cores,
            "delta_cores_used": delta_cores,
            "baseline_big_util_pct": b_big_util,
            "target_big_util_pct": t_big_util,
            "delta_big_util_pct": delta_big_util,
            "baseline_big_avg_mhz": b_big_mhz,
            "target_big_avg_mhz": t_big_mhz,
            "delta_big_avg_mhz": delta_big_mhz,
            "baseline_weighted_mhz_per_s": b_wmhz_per_s,
            "target_weighted_mhz_per_s": t_wmhz_per_s,
            "delta_weighted_mhz_per_s": round(t_wmhz_per_s - b_wmhz_per_s, 1),
        },
        "process_diffs": proc_diffs[:15],
        "thread_diffs": thread_diffs[:15],
        "ext_diffs": ext_diffs,
        "trace_metrics": target.get("trace_metrics"),
        "target": target,
        "baseline": baseline,
    }
