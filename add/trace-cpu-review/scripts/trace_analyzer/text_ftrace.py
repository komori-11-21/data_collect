from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .config import load_rules
from .diagnosis import _attach_contract_fields
from .memory_recall import recall_power_memory
from .sqlite_utils import _build_timeline_and_peak, _classify_cpu_tiers, _is_ipc_slice_name

_FTRACE_LINE_RE = re.compile(
    r"^\s*(?P<comm>.+?)-(?P<pid>\d+)\s+\[(?P<cpu>\d+)\]\s+\S+\s+(?P<ts>\d+\.\d+):\s+(?P<event>\w+):\s+(?P<rest>.*)$"
)
_SCHED_SWITCH_RE = re.compile(
    r"prev_comm=(?P<prev_comm>.+?)\s+prev_pid=(?P<prev_pid>\d+).*?next_comm=(?P<next_comm>.+?)\s+next_pid=(?P<next_pid>\d+)"
)
_SCHED_WAKING_RE = re.compile(r"comm=(?P<comm>.+?)\s+pid=(?P<pid>\d+)")
_MARK_B_RE = re.compile(r"B\|\d+\|(?P<name>[^|\r\n]+)")
_MARK_E_RE = re.compile(r"(?:^|\s)E(?:\|\d+)?(?:\||$|\s)")


def _add_sec_span(sec_bins: dict[int, float], win_min: float, cs: float, ce: float) -> None:
    if ce <= cs:
        return
    b0 = max(0, int(cs - win_min))
    b1 = max(0, int(ce - 1e-9 - win_min))
    for b in range(b0, b1 + 1):
        b_start = win_min + b
        b_end = b_start + 1.0
        ov = min(ce, b_end) - max(cs, b_start)
        if ov > 0:
            sec_bins[b] += ov


def analyze_text_ftrace(
    txt_path: Path,
    *,
    process_filter: str | None = None,
    start_s: float | None = None,
    end_s: float | None = None,
    top_n: int = 15,
    rules: dict[str, Any] | None = None,
    memory_db: str | Path | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    cfg = rules or load_rules()
    min_ts: float | None = None
    max_ts: float | None = None
    cpus_seen: set[int] = set()

    with txt_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _FTRACE_LINE_RE.match(line)
            if not m:
                continue
            ts = float(m.group("ts"))
            cpus_seen.add(int(m.group("cpu")))
            if min_ts is None or ts < min_ts:
                min_ts = ts
            if max_ts is None or ts > max_ts:
                max_ts = ts

    if min_ts is None or max_ts is None or max_ts <= min_ts:
        return _attach_contract_fields(
            {
                "source_path": str(txt_path.resolve()),
                "source_name": txt_path.name,
                "source_type": "text_ftrace",
                "error": "文本 ftrace 中未匹配到有效的时间戳调度事件。",
                "overview": {},
                "top_processes": [],
                "top_threads": [],
            },
            rules=cfg,
        )

    total_dur_sec = max(max_ts - min_ts, 0.001)
    win_min = min_ts + start_s if start_s is not None else min_ts
    win_max = min_ts + end_s if end_s is not None else max_ts
    win_min = max(min_ts, win_min)
    win_max = min(max_ts, win_max)
    if win_max <= win_min:
        win_min, win_max = min_ts, max_ts
    dur_sec = max(win_max - win_min, 0.001)

    active_on_cpu: dict[int, tuple[float, int, str]] = {}
    run_sec_by_tid: dict[int, float] = defaultdict(float)
    sched_cnt_by_tid: dict[int, int] = defaultdict(int)
    max_slice_by_tid: dict[int, float] = defaultdict(float)
    cpu_dist_by_tid: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    cpu_busy_by_cpu: dict[int, float] = defaultdict(float)
    sec_bins: dict[int, float] = defaultdict(float)
    name_by_tid: dict[int, str] = {}
    slice_stats_by_tid: dict[int, dict[str, list[float]]] = defaultdict(dict)
    mark_stack_by_tid: dict[int, list[tuple[str, float]]] = defaultdict(list)
    waker_by_tid: dict[int, Counter[tuple[str, int]]] = defaultdict(Counter)

    filt_kw = process_filter.strip().lower() if (process_filter and process_filter.strip()) else None

    def _record_sched_slice(cpu_id: int, tid_v: int, tname: str, s_start: float, s_end: float) -> None:
        if s_end <= win_min or s_start >= win_max:
            return
        cs = max(s_start, win_min)
        ce = min(s_end, win_max)
        ov = ce - cs
        if ov <= 0:
            return
        cpu_busy_by_cpu[cpu_id] += ov
        if filt_kw is None or filt_kw in tname.lower():
            _add_sec_span(sec_bins, win_min, cs, ce)
        run_sec_by_tid[tid_v] += ov
        sched_cnt_by_tid[tid_v] += 1
        if ov > max_slice_by_tid[tid_v]:
            max_slice_by_tid[tid_v] = ov
        cpu_dist_by_tid[tid_v][cpu_id] += ov

    with txt_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _FTRACE_LINE_RE.match(line)
            if not m:
                continue
            ts = float(m.group("ts"))
            cpu = int(m.group("cpu"))
            ev = m.group("event")
            rest = m.group("rest")
            cur_comm = m.group("comm").strip()
            cur_pid = int(m.group("pid"))

            if ev == "sched_switch":
                sm = _SCHED_SWITCH_RE.search(rest)
                if not sm:
                    continue
                prev_pid = int(sm.group("prev_pid"))
                prev_comm = sm.group("prev_comm").strip()
                next_pid = int(sm.group("next_pid"))
                next_comm = sm.group("next_comm").strip()
                if prev_pid != 0:
                    name_by_tid[prev_pid] = prev_comm
                    prev_rec = active_on_cpu.get(cpu)
                    if prev_rec is not None and prev_rec[1] == prev_pid and ts >= prev_rec[0]:
                        _record_sched_slice(cpu, prev_pid, prev_comm, prev_rec[0], ts)
                if next_pid != 0:
                    name_by_tid[next_pid] = next_comm
                    active_on_cpu[cpu] = (ts, next_pid, next_comm)
                else:
                    active_on_cpu.pop(cpu, None)
            elif ev in ("sched_waking", "sched_wakeup"):
                if win_min <= ts <= win_max:
                    wm = _SCHED_WAKING_RE.search(rest)
                    if wm:
                        wakee_pid = int(wm.group("pid"))
                        waker_by_tid[wakee_pid][(cur_comm, cur_pid)] += 1
            elif ev == "tracing_mark_write" and cur_pid != 0:
                bm = _MARK_B_RE.search(rest)
                if bm:
                    mark_stack_by_tid[cur_pid].append((bm.group("name").strip(), ts))
                elif _MARK_E_RE.search(rest):
                    stk = mark_stack_by_tid.get(cur_pid)
                    if stk:
                        b_name, b_ts = stk.pop()
                        if ts >= b_ts and ts > win_min and b_ts < win_max:
                            ov = min(ts, win_max) - max(b_ts, win_min)
                            if ov > 0:
                                st = slice_stats_by_tid[cur_pid].setdefault(b_name, [0.0, 0.0, 0.0])
                                st[0] += 1.0
                                st[1] += ov
                                if ov > st[2]:
                                    st[2] = ov

    for cpu_id, (start_t, active_pid, active_comm) in active_on_cpu.items():
        if active_pid != 0 and start_t < win_max:
            _record_sched_slice(cpu_id, active_pid, active_comm, start_t, win_max)

    for tid_v, stk in mark_stack_by_tid.items():
        for b_name, b_ts in stk:
            if win_min <= b_ts <= win_max:
                st = slice_stats_by_tid[tid_v].setdefault(b_name, [0.0, 0.0, 0.0])
                st[0] += 1.0

    num_cpus = max(len(cpus_seen), 1)
    sorted_cpus = sorted(cpus_seen)
    custom_tiers = (cfg.get("chip_cpu_tiers") or {}).get("custom_cpu_tiers") or {}
    cpu_tiers = _classify_cpu_tiers(sorted_cpus, {}, custom_cpu_tiers=custom_tiers)
    cpu_summary = [
        {
            "cpu": cid,
            "tier": cpu_tiers.get(cid, "中核"),
            "busy_ms": round(cpu_busy_by_cpu.get(cid, 0.0) * 1000.0, 1),
            "util_pct": round(min(100.0, cpu_busy_by_cpu.get(cid, 0.0) * 100.0 / dur_sec), 1),
            "avg_mhz": None,
            "max_mhz": None,
            "high_freq_pct": None,
        }
        for cid in sorted_cpus
    ]
    base_off = round(win_min - min_ts, 2)
    peak_window_desc, peak_start_s, peak_end_s, timeline_1s, _ = _build_timeline_and_peak(
        sec_bins, num_cpus, base_off, dur_sec
    )

    top_threads: list[dict[str, Any]] = []
    for tid, run_s in sorted(run_sec_by_tid.items(), key=lambda kv: -kv[1]):
        tname = name_by_tid.get(tid, f"tid-{tid}")
        if filt_kw and filt_kw not in tname.lower():
            continue
        cnt = max(sched_cnt_by_tid[tid], 1)
        cmap = cpu_dist_by_tid[tid]
        big_s = sum(v for cid, v in cmap.items() if cpu_tiers.get(cid) == "大核")
        top_threads.append(
            {
                "itid": tid,
                "tid": tid,
                "thread_name": tname,
                "process_name": tname,
                "pid": tid,
                "sched_count": cnt,
                "running_ms": round(run_s * 1000.0, 1),
                "pct_of_one_core": round(run_s * 100.0 / dur_sec, 1),
                "pct_of_all_cores": round(run_s * 100.0 / (dur_sec * num_cpus), 1),
                "avg_slice_ms": round(run_s * 1000.0 / cnt, 3),
                "max_slice_ms": round(max_slice_by_tid[tid] * 1000.0, 2),
                "big_core_pct": round(big_s * 100.0 / run_s, 1) if run_s > 0 else 0.0,
                "cpu_dist": ", ".join(
                    f"CPU{c}({cpu_tiers.get(c, '')}:{round(v * 100.0 / run_s, 0):.0f}%)"
                    for c, v in sorted(cmap.items(), key=lambda kv: -kv[1])[:3]
                ),
                "runnable_ms": None,
                "uninterruptible_ms": None,
                "sleep_ms": None,
                "d_io_ms": None,
                "d_non_io_ms": None,
                "weighted_mhz_ms": None,
                "est_power_share_pct": None,
            }
        )
        if len(top_threads) >= max(20, top_n):
            break

    top_slices_by_tid: dict[str, dict[str, Any]] = {}
    top_wakers_by_tid: dict[str, list[dict[str, Any]]] = {}
    for th in top_threads[:5]:
        tid = th["tid"]
        smap = slice_stats_by_tid.get(tid) or {}
        if smap:
            items = [
                {
                    "name": n,
                    "count": int(st[0]),
                    "total_ms": round(st[1] * 1000.0, 2),
                    "avg_ms": round((st[1] * 1000.0) / max(st[0], 1.0), 3),
                    "max_ms": round(st[2] * 1000.0, 2),
                }
                for n, st in smap.items()
            ]
            by_dur = sorted((x for x in items if x["total_ms"] > 0), key=lambda x: -x["total_ms"])[:10]
            by_cnt = sorted(items, key=lambda x: (-x["count"], -x["total_ms"]))[:10]
            tot_cnt = sum(x["count"] for x in items)
            tot_ms = sum(x["total_ms"] for x in items)
            ipc_cnt = sum(x["count"] for x in items if _is_ipc_slice_name(x["name"]))
            ipc_ms = sum(x["total_ms"] for x in items if _is_ipc_slice_name(x["name"]))
            top_slices_by_tid[str(tid)] = {
                "by_duration": by_dur,
                "by_count": by_cnt,
                "ipc_summary": {
                    "ipc_count": ipc_cnt,
                    "total_slice_count": tot_cnt,
                    "ipc_count_pct": round(ipc_cnt * 100.0 / tot_cnt, 1) if tot_cnt > 0 else 0.0,
                    "ipc_total_ms": round(ipc_ms, 2),
                    "total_slice_ms": round(tot_ms, 2),
                    "ipc_dur_pct": round(ipc_ms * 100.0 / tot_ms, 1) if tot_ms > 0 else 0.0,
                },
            }
        if waker_by_tid[tid]:
            top_wakers_by_tid[str(tid)] = [
                {"waker_process": wc, "waker_thread": wc, "waker_tid": wp, "wakeup_count": cnt}
                for (wc, wp), cnt in waker_by_tid[tid].most_common(10)
            ]

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    summary: dict[str, Any] = {
        "source_path": str(txt_path.resolve()),
        "source_name": txt_path.name,
        "source_type": "text_ftrace",
        "overview": {
            "total_duration_sec": round(total_dur_sec, 3),
            "window_duration_sec": round(dur_sec, 3),
            "window_range_desc": (
                f"{start_s or 0.0:.1f}s ~ {end_s if end_s is not None else total_dur_sec:.1f}s（文本 ftrace）"
                if (start_s is not None or end_s is not None)
                else f"0.0s ~ {total_dur_sec:.1f}s（文本 ftrace 全段）"
            ),
            "peak_window": peak_window_desc,
            "peak_start_sec": peak_start_s,
            "peak_end_sec": peak_end_s,
            "num_cpus": num_cpus,
            "process_filter": process_filter or None,
            "sort_by": "time",
            "perf_scope": "无 HiPerf 数据",
            "perf_scope_kind": "none",
            "analysis_elapsed_ms": elapsed_ms,
            "capabilities": ["text_sched_switch", "text_waking", "text_mark_paired"],
            "missing_tables": ["cpu_frequency", "hiperf"],
        },
        "timeline_1s": timeline_1s,
        "cpu_summary": cpu_summary,
        "top_processes": [
            {
                "process_name": th["process_name"],
                "pid": th["pid"],
                "active_threads": 1,
                "sched_count": th["sched_count"],
                "running_ms": th["running_ms"],
                "pct_of_one_core": th["pct_of_one_core"],
                "pct_of_all_cores": th["pct_of_all_cores"],
                "weighted_mhz_ms": None,
                "est_power_share_pct": None,
            }
            for th in top_threads[:top_n]
        ],
        "top_threads": top_threads,
        "top_slices_by_tid": top_slices_by_tid,
        "top_perf_symbols": [],
        "top_wakers_by_tid": top_wakers_by_tid,
        "binder_pairs": [],
        "cpu_idle_analysis": {},
        "irq_analysis": {},
        "peak_window_top_threads": [],
        "frame_analysis": {},
        "blocking_analysis": {},
        "memory_gc_analysis": {},
        "power_counter_analysis": {},
    }
    summary["memory_matches"] = recall_power_memory(summary, memory_db=memory_db)
    return _attach_contract_fields(summary, rules=cfg)
