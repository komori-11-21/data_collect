from __future__ import annotations

import bisect
import sqlite3
from collections import defaultdict
from typing import Any

from .sqlite_utils import (
    _build_timeline_and_peak,
    _classify_cpu_tiers,
    _pick_col,
    _q,
    _table_columns,
)


def extract_cpu_frequency(
    cur: sqlite3.Cursor,
    tables: set[str],
    win_min_ts: int,
    win_max_ts: int,
    avail_capabilities: list[str],
    missing_tables: list[str],
) -> tuple[dict[int, dict[str, Any]], dict[int, float], dict[int, list[tuple[int, int, float]]]]:
    """提取各核频率统计（含窗前末次调频延续）及精确频率区间序列 (start_ts, end_ts, mhz)。"""
    cpu_freq_stats: dict[int, dict[str, Any]] = {}
    cpu_max_mhz: dict[int, float] = {}
    cpu_freq_intervals: dict[int, list[tuple[int, int, float]]] = {}

    if "measure" not in tables or "cpu_measure_filter" not in tables:
        missing_tables.append("cpu_frequency(measure/cpu_measure_filter)")
        return cpu_freq_stats, cpu_max_mhz, cpu_freq_intervals

    m_cols = _table_columns(cur, "measure")
    f_cols = _table_columns(cur, "cpu_measure_filter")
    m_fid = _pick_col(m_cols, "filter_id")
    m_val = _pick_col(m_cols, "value")
    m_ts = _pick_col(m_cols, "ts")
    f_id = _pick_col(f_cols, "id")
    f_cpu = _pick_col(f_cols, "cpu")
    f_name = _pick_col(f_cols, "name")
    if not all([m_fid, m_val, m_ts, f_id, f_cpu, f_name]):
        missing_tables.append("cpu_frequency(measure/cpu_measure_filter)")
        return cpu_freq_stats, cpu_max_mhz, cpu_freq_intervals

    pre_rows = cur.execute(
        f"""
        SELECT f.{_q(f_cpu)} AS cpu, m.{_q(m_ts)} AS ts, m.{_q(m_val)} AS val
        FROM measure m
        JOIN cpu_measure_filter f ON m.{_q(m_fid)} = f.{_q(f_id)}
        WHERE LOWER(f.{_q(f_name)}) LIKE '%freq%'
          AND LOWER(f.{_q(f_name)}) NOT LIKE '%gpu%'
          AND LOWER(f.{_q(f_name)}) NOT LIKE '%ddr%'
          AND m.{_q(m_ts)} < ?
          AND m.{_q(m_ts)} = (
              SELECT MAX(m2.{_q(m_ts)})
              FROM measure m2
              WHERE m2.{_q(m_fid)} = m.{_q(m_fid)} AND m2.{_q(m_ts)} < ?
          )
        """,
        (win_min_ts, win_min_ts),
    ).fetchall()
    freq_rows = cur.execute(
        f"""
        SELECT f.{_q(f_cpu)} AS cpu, m.{_q(m_ts)} AS ts, m.{_q(m_val)} AS val
        FROM measure m
        JOIN cpu_measure_filter f ON m.{_q(m_fid)} = f.{_q(f_id)}
        WHERE LOWER(f.{_q(f_name)}) LIKE '%freq%'
          AND LOWER(f.{_q(f_name)}) NOT LIKE '%gpu%'
          AND LOWER(f.{_q(f_name)}) NOT LIKE '%ddr%'
          AND m.{_q(m_ts)} >= ? AND m.{_q(m_ts)} <= ?
        ORDER BY f.{_q(f_cpu)}, m.{_q(m_ts)}
        """,
        (win_min_ts, win_max_ts),
    ).fetchall()

    if not (pre_rows or freq_rows):
        return cpu_freq_stats, cpu_max_mhz, cpu_freq_intervals

    avail_capabilities.append("cpu_frequency")
    by_cpu_samples: dict[int, list[tuple[int, float]]] = defaultdict(list)
    pre_seen: dict[int, tuple[int, float]] = {}
    for r in pre_rows:
        cid = int(r["cpu"])
        ts_v = int(r["ts"])
        val_v = float(r["val"] or 0.0)
        if cid not in pre_seen or ts_v > pre_seen[cid][0]:
            pre_seen[cid] = (ts_v, val_v)
    for cid, (_, val_v) in pre_seen.items():
        by_cpu_samples[cid].append((win_min_ts, val_v))
    for r in freq_rows:
        cid = int(r["cpu"])
        ts_v = int(r["ts"])
        val_v = float(r["val"] or 0.0)
        if by_cpu_samples[cid] and by_cpu_samples[cid][-1][0] == ts_v:
            by_cpu_samples[cid][-1] = (ts_v, val_v)
        else:
            by_cpu_samples[cid].append((ts_v, val_v))

    for cpu_id, pts in by_cpu_samples.items():
        raw_max = max(v for _, v in pts)
        mhz_div = 1e6 if raw_max > 1e7 else (1e3 if raw_max > 1e4 else 1.0)
        mhz_pts = [(ts, v / mhz_div) for ts, v in pts]
        max_m = max(v for _, v in mhz_pts)
        min_m = min(v for _, v in mhz_pts)
        cpu_max_mhz[cpu_id] = max_m
        w_sum = 0.0
        hi_dur = 0.0
        tot_d = 0.0
        hi_thresh = max_m * 0.80
        intervals: list[tuple[int, int, float]] = []
        for idx, (ts_i, f_i) in enumerate(mhz_pts):
            nxt = mhz_pts[idx + 1][0] if idx + 1 < len(mhz_pts) else win_max_ts
            s_i = max(ts_i, win_min_ts)
            e_i = min(nxt, win_max_ts)
            d = max(0, e_i - s_i)
            if d > 0:
                intervals.append((s_i, e_i, f_i))
            tot_d += d
            w_sum += f_i * d
            if f_i >= hi_thresh:
                hi_dur += d
        cpu_freq_intervals[cpu_id] = intervals
        avg_m = (w_sum / tot_d) if tot_d > 0 else (sum(v for _, v in mhz_pts) / len(mhz_pts))
        cpu_freq_stats[cpu_id] = {
            "min_mhz": round(min_m, 0),
            "avg_mhz": round(avg_m, 0),
            "max_mhz": round(max_m, 0),
            "high_freq_pct": round(hi_dur * 100.0 / tot_d, 1) if tot_d > 0 else 0.0,
        }

    return cpu_freq_stats, cpu_max_mhz, cpu_freq_intervals


def _calc_slice_weighted_mhz_raw(
    cpu_id: int,
    cs: int,
    ce: int,
    freq_intervals: dict[int, list[tuple[int, int, float]]],
    freq_starts: dict[int, list[int]],
    fallback_mhz: float,
) -> float:
    """用二分+区间扫描精确计算单条调度切片 [cs, ce] 在同期频率下的 MHz·ts_raw 积分。"""
    ivs = freq_intervals.get(cpu_id)
    if not ivs:
        return (ce - cs) * fallback_mhz
    starts = freq_starts[cpu_id]
    idx = max(0, bisect.bisect_right(starts, cs) - 1)
    acc = 0.0
    covered = 0
    n = len(ivs)
    while idx < n:
        iv_s, iv_e, mhz = ivs[idx]
        if iv_s >= ce:
            break
        if iv_e > cs:
            ov = min(ce, iv_e) - max(cs, iv_s)
            if ov > 0:
                acc += ov * mhz
                covered += ov
        idx += 1
    uncovered = (ce - cs) - covered
    if uncovered > 0:
        acc += uncovered * fallback_mhz
    return acc


def compute_freq_weighted_scores(
    cur: sqlite3.Cursor,
    *,
    sched_tbl: str,
    s_itid: str,
    s_cpu: str,
    s_ts: str,
    s_dur: str,
    target_itids: list[int],
    win_min_ts: int,
    win_max_ts: int,
    ms_div: float,
    cpu_tiers: dict[int, str],
    cpu_freq_stats: dict[int, dict[str, Any]],
    cpu_freq_intervals: dict[int, list[tuple[int, int, float]]],
    tier_power_weights: dict[str, float],
) -> tuple[dict[int, float], dict[int, float]]:
    """为候选线程计算精确的频点加权算力 (MHz·ms) 与等效功耗代理分 (power_score)。"""
    weighted_mhz_ms: dict[int, float] = defaultdict(float)
    power_score: dict[int, float] = defaultdict(float)
    if not target_itids:
        return weighted_mhz_ms, power_score

    tier_default_mhz = {"小核": 1200.0, "中核": 2000.0, "大核": 2600.0}
    cpu_fallback_mhz: dict[int, float] = {}
    for cid, tier in cpu_tiers.items():
        st = cpu_freq_stats.get(cid)
        cpu_fallback_mhz[cid] = float(st["avg_mhz"]) if (st and st.get("avg_mhz")) else tier_default_mhz.get(tier, 1800.0)

    has_exact_freq = bool(cpu_freq_intervals)
    ph = ",".join("?" for _ in target_itids)

    if has_exact_freq:
        freq_starts = {cid: [iv[0] for iv in ivs] for cid, ivs in cpu_freq_intervals.items()}
        rows = cur.execute(
            f"""
            SELECT s.{_q(s_itid)} AS itid, s.{_q(s_cpu)} AS cpu,
                   MAX(s.{_q(s_ts)}, ?) AS cs,
                   MIN(s.{_q(s_ts)} + s.{_q(s_dur)}, ?) AS ce
            FROM {_q(sched_tbl)} s
            WHERE s.{_q(s_itid)} IN ({ph}) AND s.{_q(s_dur)} > 0
              AND (s.{_q(s_ts)} + s.{_q(s_dur)}) > ? AND s.{_q(s_ts)} < ?
            """,
            [win_min_ts, win_max_ts, *target_itids, win_min_ts, win_max_ts],
        ).fetchall()
        for r in rows:
            cs = int(r["cs"])
            ce = int(r["ce"])
            if ce <= cs:
                continue
            itid = int(r["itid"])
            cid = int(r["cpu"])
            tier = cpu_tiers.get(cid, "中核")
            fb_mhz = cpu_fallback_mhz.get(cid, 1800.0)
            mhz_raw = _calc_slice_weighted_mhz_raw(cid, cs, ce, cpu_freq_intervals, freq_starts, fb_mhz)
            mhz_ms = mhz_raw / ms_div
            t_w = float(tier_power_weights.get(tier, 2.0))
            weighted_mhz_ms[itid] += mhz_ms
            power_score[itid] += mhz_ms * t_w
    else:
        clip_sched = f"MAX(0, MIN(s.{_q(s_ts)} + s.{_q(s_dur)}, ?) - MAX(s.{_q(s_ts)}, ?))"
        rows = cur.execute(
            f"""
            SELECT s.{_q(s_itid)} AS itid, s.{_q(s_cpu)} AS cpu, SUM({clip_sched}) AS run_raw
            FROM {_q(sched_tbl)} s
            WHERE s.{_q(s_itid)} IN ({ph}) AND s.{_q(s_dur)} > 0
              AND (s.{_q(s_ts)} + s.{_q(s_dur)}) > ? AND s.{_q(s_ts)} < ?
            GROUP BY s.{_q(s_itid)}, s.{_q(s_cpu)}
            """,
            [win_max_ts, win_min_ts, *target_itids, win_min_ts, win_max_ts],
        ).fetchall()
        for r in rows:
            itid = int(r["itid"])
            cid = int(r["cpu"])
            run_ms = float(r["run_raw"] or 0.0) / ms_div
            tier = cpu_tiers.get(cid, "中核")
            fb_mhz = cpu_fallback_mhz.get(cid, 1800.0)
            mhz_ms = run_ms * fb_mhz
            t_w = float(tier_power_weights.get(tier, 2.0))
            weighted_mhz_ms[itid] += mhz_ms
            power_score[itid] += mhz_ms * t_w

    return weighted_mhz_ms, power_score


def analyze_cpu_idle_dimension(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    win_min_ts: int,
    win_max_ts: int,
    window_span_raw: float,
    cpu_tiers: dict[int, str],
    avail_capabilities: list[str],
    missing_tables: list[str],
) -> dict[str, Any]:
    """分析 CPU Idle 休眠深度（cpu_idle 表或 measure + cpu_measure_filter 中的 cpu_idle 序列）。"""
    by_cpu_pts: dict[int, list[tuple[int, int]]] = defaultdict(list)

    if "cpu_idle" in tables:
        c_cols = _table_columns(cur, "cpu_idle")
        c_ts = _pick_col(c_cols, "ts")
        c_dur = _pick_col(c_cols, "dur")
        c_cpu = _pick_col(c_cols, "cpu")
        c_val = _pick_col(c_cols, "state", "val", "value")
        if all([c_ts, c_dur, c_cpu, c_val]):
            try:
                clip_sql = f"MAX(0, MIN({_q(c_ts)} + {_q(c_dur)}, ?) - MAX({_q(c_ts)}, ?))"
                rows = cur.execute(
                    f"""
                    SELECT {_q(c_cpu)} AS cpu, {_q(c_val)} AS st, SUM({clip_sql}) AS tot_raw
                    FROM cpu_idle
                    WHERE {_q(c_dur)} > 0 AND ({_q(c_ts)} + {_q(c_dur)}) > ? AND {_q(c_ts)} < ?
                    GROUP BY {_q(c_cpu)}, {_q(c_val)}
                    """,
                    (win_max_ts, win_min_ts, win_min_ts, win_max_ts),
                ).fetchall()
                if rows:
                    avail_capabilities.append("cpu_idle")
                    return _summarize_cpu_idle_durations(rows, window_span_raw, cpu_tiers)
            except sqlite3.Error:
                pass

    if "measure" in tables and "cpu_measure_filter" in tables:
        m_cols = _table_columns(cur, "measure")
        f_cols = _table_columns(cur, "cpu_measure_filter")
        m_fid = _pick_col(m_cols, "filter_id")
        m_ts = _pick_col(m_cols, "ts")
        m_val = _pick_col(m_cols, "value")
        f_id = _pick_col(f_cols, "id")
        f_cpu = _pick_col(f_cols, "cpu")
        f_name = _pick_col(f_cols, "name")
        if all([m_fid, m_ts, m_val, f_id, f_cpu, f_name]):
            try:
                # 补查窗口起点之前的末次 idle 状态，防止子时间窗丢失窗口前延续进来的深睡时间
                pre_rows = cur.execute(
                    f"""
                    SELECT f.{_q(f_cpu)} AS cpu, m.{_q(m_val)} AS val
                    FROM measure m
                    JOIN cpu_measure_filter f ON m.{_q(m_fid)} = f.{_q(f_id)}
                    JOIN (
                        SELECT f2.{_q(f_cpu)} AS cpu, MAX(m2.{_q(m_ts)}) AS max_ts
                        FROM measure m2
                        JOIN cpu_measure_filter f2 ON m2.{_q(m_fid)} = f2.{_q(f_id)}
                        WHERE LOWER(f2.{_q(f_name)}) LIKE '%idle%'
                          AND m2.{_q(m_ts)} < ?
                        GROUP BY f2.{_q(f_cpu)}
                    ) pre ON pre.cpu = f.{_q(f_cpu)} AND m.{_q(m_ts)} = pre.max_ts
                    WHERE LOWER(f.{_q(f_name)}) LIKE '%idle%'
                    """,
                    (win_min_ts,),
                ).fetchall()
                for pr in pre_rows:
                    by_cpu_pts[int(pr["cpu"])].append((win_min_ts, int(pr["val"] if pr["val"] is not None else -1)))

                rows = cur.execute(
                    f"""
                    SELECT f.{_q(f_cpu)} AS cpu, m.{_q(m_ts)} AS ts, m.{_q(m_val)} AS val
                    FROM measure m
                    JOIN cpu_measure_filter f ON m.{_q(m_fid)} = f.{_q(f_id)}
                    WHERE LOWER(f.{_q(f_name)}) LIKE '%idle%'
                      AND m.{_q(m_ts)} >= ? AND m.{_q(m_ts)} <= ?
                    ORDER BY f.{_q(f_cpu)}, m.{_q(m_ts)}
                    """,
                    (win_min_ts, win_max_ts),
                ).fetchall()
                for r in rows:
                    by_cpu_pts[int(r["cpu"])].append((int(r["ts"]), int(r["val"] if r["val"] is not None else -1)))
            except sqlite3.Error:
                pass

    if not by_cpu_pts:
        missing_tables.append("cpu_idle(休眠深度表)")
        return {}

    avail_capabilities.append("cpu_idle")
    dur_rows: list[dict[str, Any]] = []
    for cid, pts in by_cpu_pts.items():
        st_acc: dict[int, float] = defaultdict(float)
        for idx, (ts_i, st_i) in enumerate(pts):
            nxt = pts[idx + 1][0] if idx + 1 < len(pts) else win_max_ts
            d = max(0, min(nxt, win_max_ts) - max(ts_i, win_min_ts))
            if d > 0:
                st_acc[st_i] += d
        for st_v, tot_raw in st_acc.items():
            dur_rows.append({"cpu": cid, "st": st_v, "tot_raw": tot_raw})
    return _summarize_cpu_idle_durations(dur_rows, window_span_raw, cpu_tiers)


def _summarize_cpu_idle_durations(
    rows: list[Any],
    window_span_raw: float,
    cpu_tiers: dict[int, str],
) -> dict[str, Any]:
    # Linux/HarmonyOS cpu_idle 语义：state < 0 或 4294967295 表示退出 Idle（Active）；state == 0 浅睡（WFI）；state >= 1 深睡（Cluster/Core PowerDown）
    per_cpu: dict[int, dict[str, float]] = defaultdict(lambda: {"active": 0.0, "shallow": 0.0, "deep": 0.0})
    for r in rows:
        cid = int(r["cpu"])
        st = int(r["st"])
        tot = float(r["tot_raw"] or 0.0)
        if st < 0 or st >= 4294967290:
            per_cpu[cid]["active"] += tot
        elif st == 0:
            per_cpu[cid]["shallow"] += tot
        else:
            per_cpu[cid]["deep"] += tot

    items: list[dict[str, Any]] = []
    tot_active = 0.0
    tot_shallow = 0.0
    tot_deep = 0.0
    for cid in sorted(per_cpu.keys()):
        d = per_cpu[cid]
        denom = max(d["active"] + d["shallow"] + d["deep"], window_span_raw, 1.0)
        a_pct = round(d["active"] * 100.0 / denom, 1)
        s_pct = round(d["shallow"] * 100.0 / denom, 1)
        dp_pct = round(d["deep"] * 100.0 / denom, 1)
        tot_active += d["active"]
        tot_shallow += d["shallow"]
        tot_deep += d["deep"]
        items.append(
            {
                "cpu": cid,
                "tier": cpu_tiers.get(cid, "中核"),
                "active_pct": a_pct,
                "shallow_idle_pct": s_pct,
                "deep_idle_pct": dp_pct,
            }
        )
    all_denom = max(tot_active + tot_shallow + tot_deep, window_span_raw * max(len(per_cpu), 1), 1.0)
    deep_avg = round(tot_deep * 100.0 / all_denom, 1)
    shallow_avg = round(tot_shallow * 100.0 / all_denom, 1)
    active_avg = round(tot_active * 100.0 / all_denom, 1)
    return {
        "avg_active_pct": active_avg,
        "avg_shallow_idle_pct": shallow_avg,
        "avg_deep_idle_pct": deep_avg,
        "poor_deep_idle": bool(deep_avg < 30.0 and active_avg >= 30.0),
        "by_cpu": items,
    }


def analyze_irq_dimension(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    win_min_ts: int,
    win_max_ts: int,
    window_span_raw: float,
    ms_div: float,
    top_threads: list[dict[str, Any]],
    avail_capabilities: list[str],
    missing_tables: list[str],
) -> dict[str, Any]:
    """分析硬件中断（irq 表）与内核中断线程（irq/*、ksoftirqd、kworker）。"""
    hw_irqs: list[dict[str, Any]] = []
    if "irq" in tables:
        i_cols = _table_columns(cur, "irq")
        i_ts = _pick_col(i_cols, "ts")
        i_dur = _pick_col(i_cols, "dur")
        i_name = _pick_col(i_cols, "name", "irq")
        if all([i_ts, i_dur, i_name]):
            try:
                clip_i = f"MAX(0, MIN({_q(i_ts)} + {_q(i_dur)}, ?) - MAX({_q(i_ts)}, ?))"
                rows = cur.execute(
                    f"""
                    SELECT CAST({_q(i_name)} AS TEXT) AS iname,
                           COUNT(*) AS cnt,
                           SUM({clip_i}) AS tot_raw,
                           AVG({clip_i}) AS avg_raw,
                           MAX({clip_i}) AS max_raw
                    FROM irq
                    WHERE {_q(i_dur)} > 0 AND ({_q(i_ts)} + {_q(i_dur)}) > ? AND {_q(i_ts)} < ?
                    GROUP BY iname
                    ORDER BY tot_raw DESC
                    LIMIT 12
                    """,
                    (
                        win_max_ts, win_min_ts,
                        win_max_ts, win_min_ts,
                        win_max_ts, win_min_ts,
                        win_min_ts, win_max_ts,
                    ),
                ).fetchall()
                for r in rows:
                    tot_ms = round(float(r["tot_raw"] or 0.0) / ms_div, 2)
                    hw_irqs.append(
                        {
                            "name": str(r["iname"]),
                            "count": int(r["cnt"]),
                            "total_ms": tot_ms,
                            "avg_ms": round(float(r["avg_raw"] or 0.0) / ms_div, 3),
                            "max_ms": round(float(r["max_raw"] or 0.0) / ms_div, 2),
                            "pct_of_one_core": round(float(r["tot_raw"] or 0.0) * 100.0 / max(window_span_raw, 1.0), 2),
                        }
                    )
                if hw_irqs:
                    avail_capabilities.append("irq_table")
            except sqlite3.Error:
                pass

    kernel_irq_threads: list[dict[str, Any]] = []
    for t in top_threads:
        tlow = str(t.get("thread_name") or "").lower()
        if tlow.startswith(("irq/", "ksoftirqd", "kworker", "sirq", "napi")):
            kernel_irq_threads.append(
                {
                    "thread_name": t["thread_name"],
                    "tid": t["tid"],
                    "running_ms": t["running_ms"],
                    "pct_of_one_core": t["pct_of_one_core"],
                    "sched_count": t["sched_count"],
                }
            )

    if not hw_irqs and not kernel_irq_threads:
        missing_tables.append("irq(内核中断表)")
        return {}

    total_irq_ms = round(sum(x["total_ms"] for x in hw_irqs), 2)
    total_kth_ms = round(sum(float(x["running_ms"]) for x in kernel_irq_threads), 2)
    return {
        "total_hw_irq_ms": total_irq_ms,
        "total_kernel_irq_thread_ms": total_kth_ms,
        "hw_irqs": hw_irqs,
        "kernel_irq_threads": kernel_irq_threads[:8],
    }


def compute_peak_window_top_threads(
    cur: sqlite3.Cursor,
    *,
    sched_tbl: str,
    thread_tbl: str,
    join_proc_sql: str,
    s_itid: str,
    s_ts: str,
    s_dur: str,
    t_id: str,
    t_tid_expr: str,
    t_name_expr: str,
    proc_name_expr: str,
    peak_min_ts: int,
    peak_max_ts: int,
    ms_div: float,
    process_filter: str | None,
) -> list[dict[str, Any]]:
    """为长 Trace 额外拉一份自动峰值 5 秒窗口内的 Top 5 线程快览，防短时尖峰被全段稀释。"""
    span = float(peak_max_ts - peak_min_ts)
    if span <= 0:
        return []
    clip_sql = f"MAX(0, MIN(s.{_q(s_ts)} + s.{_q(s_dur)}, ?) - MAX(s.{_q(s_ts)}, ?))"
    w_parts = [
        f"s.{_q(s_dur)} > 0",
        f"(s.{_q(s_ts)} + s.{_q(s_dur)}) > ?",
        f"s.{_q(s_ts)} < ?",
        f"{t_tid_expr} != 0",
    ]
    q_params: list[Any] = [peak_max_ts, peak_min_ts, peak_min_ts, peak_max_ts]
    if process_filter and process_filter.strip():
        kw = f"%{process_filter.strip()}%"
        w_parts.append(f"(LOWER({proc_name_expr}) LIKE LOWER(?) OR LOWER({t_name_expr}) LIKE LOWER(?))")
        q_params.extend([kw, kw])
    rows = cur.execute(
        f"""
        SELECT
            {proc_name_expr} AS proc_name,
            {t_name_expr} AS thread_name,
            {t_tid_expr} AS tid,
            COUNT(*) AS sched_count,
            SUM({clip_sql}) AS run_raw
        FROM {_q(sched_tbl)} s
        JOIN {_q(thread_tbl)} t ON s.{_q(s_itid)} = t.{_q(t_id)}
        {join_proc_sql}
        WHERE {' AND '.join(w_parts)}
        GROUP BY t.{_q(t_id)}
        ORDER BY run_raw DESC
        LIMIT 5
        """,
        q_params,
    ).fetchall()
    return [
        {
            "process_name": str(r["proc_name"]),
            "thread_name": str(r["thread_name"]),
            "tid": int(r["tid"]),
            "sched_count": int(r["sched_count"]),
            "running_ms": round(float(r["run_raw"] or 0.0) / ms_div, 1),
            "pct_of_one_core": round(float(r["run_raw"] or 0.0) * 100.0 / span, 1),
        }
        for r in rows
    ]


def build_cpu_summary_and_timeline(
    cur: sqlite3.Cursor,
    *,
    sched_tbl: str,
    thread_tbl: str,
    join_proc_sql: str,
    s_itid: str,
    s_cpu: str,
    s_ts: str,
    s_dur: str,
    t_id: str,
    t_tid_expr: str,
    where_sql: str,
    params: list[Any],
    raw_min_ts: int,
    win_min_ts: int,
    win_max_ts: int,
    window_span_raw: float,
    window_duration_sec: float,
    ts_unit_div: float,
    ms_div: float,
    cpu_freq_stats: dict[int, dict[str, Any]],
    cpu_max_mhz: dict[int, float],
    custom_cpu_tiers: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[int, str], int, str, float | None, float | None, list[dict[str, Any]], float]:
    """计算各核利用率、核簇分层、1s 精确拆分时间线及 5 秒峰值窗。"""
    clip_sched_sql = f"MAX(0, MIN(s.{_q(s_ts)} + s.{_q(s_dur)}, ?) - MAX(s.{_q(s_ts)}, ?))"
    cpu_util_rows = cur.execute(
        f"""
        SELECT s.{_q(s_cpu)} AS cpu, COUNT(*) AS cnt, SUM({clip_sched_sql}) AS busy_raw
        FROM {_q(sched_tbl)} s
        JOIN {_q(thread_tbl)} t ON s.{_q(s_itid)} = t.{_q(t_id)}
        WHERE s.{_q(s_dur)} > 0 AND (s.{_q(s_ts)} + s.{_q(s_dur)}) > ? AND s.{_q(s_ts)} < ? AND {t_tid_expr} != 0
        GROUP BY s.{_q(s_cpu)}
        ORDER BY s.{_q(s_cpu)}
        """,
        (win_max_ts, win_min_ts, win_min_ts, win_max_ts),
    ).fetchall()

    busy_by_cpu = {int(r["cpu"]): float(r["busy_raw"] or 0.0) for r in cpu_util_rows}
    all_cpus = sorted(set(busy_by_cpu.keys()) | set(cpu_max_mhz.keys()))
    num_cpus = max(len(all_cpus), 1)
    cpu_tiers = _classify_cpu_tiers(all_cpus, cpu_max_mhz, custom_cpu_tiers=custom_cpu_tiers)

    cpu_summary: list[dict[str, Any]] = []
    for cid in all_cpus:
        busy_raw = busy_by_cpu.get(cid, 0.0)
        busy_ms = busy_raw / ms_div
        util_pct = min(100.0, busy_raw * 100.0 / window_span_raw) if window_span_raw > 0 else 0.0
        fstat = cpu_freq_stats.get(cid)
        cpu_summary.append(
            {
                "cpu": cid,
                "tier": cpu_tiers.get(cid, "中核"),
                "busy_ms": round(busy_ms, 1),
                "util_pct": round(util_pct, 1),
                "avg_mhz": fstat["avg_mhz"] if fstat else None,
                "max_mhz": fstat["max_mhz"] if fstat else None,
                "high_freq_pct": fstat["high_freq_pct"] if fstat else None,
            }
        )

    # 1 秒滑窗（单秒内 SQL 聚合 + 跨秒切片精确拆分）
    sec_bins: dict[int, float] = defaultdict(float)
    intra_rows = cur.execute(
        f"""
        WITH clipped AS (
            SELECT MAX(s.{_q(s_ts)}, ?) AS cs, MIN(s.{_q(s_ts)} + s.{_q(s_dur)}, ?) AS ce
            FROM {_q(sched_tbl)} s
            JOIN {_q(thread_tbl)} t ON s.{_q(s_itid)} = t.{_q(t_id)}
            {join_proc_sql}
            WHERE {where_sql}
        )
        SELECT CAST((cs - ?) / ? AS INTEGER) AS sec_idx, SUM(ce - cs) AS busy_raw
        FROM clipped
        WHERE ce > cs AND CAST((cs - ?) / ? AS INTEGER) = CAST((ce - 1 - ?) / ? AS INTEGER)
        GROUP BY sec_idx
        """,
        [win_min_ts, win_max_ts, *params, win_min_ts, ts_unit_div, win_min_ts, ts_unit_div, win_min_ts, ts_unit_div],
    ).fetchall()
    for r in intra_rows:
        sec_bins[int(r["sec_idx"])] += float(r["busy_raw"] or 0.0) / ts_unit_div

    cross_rows = cur.execute(
        f"""
        WITH clipped AS (
            SELECT MAX(s.{_q(s_ts)}, ?) AS cs, MIN(s.{_q(s_ts)} + s.{_q(s_dur)}, ?) AS ce
            FROM {_q(sched_tbl)} s
            JOIN {_q(thread_tbl)} t ON s.{_q(s_itid)} = t.{_q(t_id)}
            {join_proc_sql}
            WHERE {where_sql}
        )
        SELECT cs, ce
        FROM clipped
        WHERE ce > cs AND CAST((cs - ?) / ? AS INTEGER) < CAST((ce - 1 - ?) / ? AS INTEGER)
        """,
        [win_min_ts, win_max_ts, *params, win_min_ts, ts_unit_div, win_min_ts, ts_unit_div],
    ).fetchall()
    for r in cross_rows:
        cs = float(r["cs"])
        ce = float(r["ce"])
        b0 = max(0, int((cs - win_min_ts) // ts_unit_div))
        b1 = max(0, int((ce - 1e-9 - win_min_ts) // ts_unit_div))
        for b in range(b0, b1 + 1):
            b_start = win_min_ts + b * ts_unit_div
            b_end = b_start + ts_unit_div
            ov_raw = min(ce, b_end) - max(cs, b_start)
            if ov_raw > 0:
                sec_bins[b] += ov_raw / ts_unit_div

    base_off = round((win_min_ts - raw_min_ts) / ts_unit_div, 2)
    peak_window_desc, peak_start_s, peak_end_s, timeline_1s, avg_peak_cores = _build_timeline_and_peak(
        sec_bins, num_cpus, base_off, max(window_duration_sec, 0.001)
    )
    return cpu_summary, cpu_tiers, num_cpus, peak_window_desc, peak_start_s, peak_end_s, timeline_1s, avg_peak_cores
