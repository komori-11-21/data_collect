from __future__ import annotations

import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from .config import load_rules
from .core_cpu import (
    analyze_cpu_idle_dimension,
    analyze_irq_dimension,
    build_cpu_summary_and_timeline,
    compute_freq_weighted_scores,
    compute_peak_window_top_threads,
    extract_cpu_frequency,
)
from .core_slices_perf import (
    extract_binder_pairs,
    extract_hiperf_with_unwind,
    extract_slices_and_ipc,
    extract_wakers,
    probe_slice_table,
)
from .diagnosis import _attach_contract_fields
from .ext_dimensions import (
    analyze_blocking_dimension,
    analyze_frame_dimension,
    analyze_memory_gc_dimension,
    analyze_power_counter_dimension,
)
from .memory_recall import recall_power_memory
from .power_insights import analyze_power_insights
from .sqlite_utils import (
    _detect_ts_unit_div,
    _open_readonly_sqlite,
    _pick_col,
    _q,
    _table_columns,
)


def analyze_smartperf_db(
    db_path: Path,
    *,
    process_filter: str | None = None,
    start_s: float | None = None,
    end_s: float | None = None,
    top_n: int = 15,
    sort_by: str = "power",
    auto_peak: bool = False,
    rules: dict[str, Any] | None = None,
    memory_db: str | Path | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    cfg = rules or load_rules()
    th_cfg = cfg.get("thresholds") or {}
    chip_cfg = cfg.get("chip_cpu_tiers") or {}
    custom_cpu_tiers = chip_cfg.get("custom_cpu_tiers") or {}
    tier_power_weights = chip_cfg.get("tier_power_weights") or {"小核": 1.0, "中核": 2.2, "大核": 4.0}

    conn = _open_readonly_sqlite(db_path)
    try:
        cur = conn.cursor()
        tables = {
            str(r[0])
            for r in cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }

        missing_tables: list[str] = []
        avail_capabilities: list[str] = []

        sched_tbl = "sched_slice" if "sched_slice" in tables else None
        thread_tbl = "thread" if "thread" in tables else None
        proc_tbl = "process" if "process" in tables else None

        if not sched_tbl or not thread_tbl:
            return _attach_contract_fields(
                {
                    "source_path": str(db_path.resolve()),
                    "source_name": db_path.name,
                    "source_type": "smartperf_db",
                    "error": f"数据库缺少核心调度表（需要 sched_slice 和 thread），实际包含表：{sorted(tables)[:25]}",
                    "overview": {},
                    "top_processes": [],
                    "top_threads": [],
                },
                rules=cfg,
            )

        avail_capabilities.append("sched_slice")
        sched_cols = _table_columns(cur, sched_tbl)
        thread_cols = _table_columns(cur, thread_tbl)
        proc_cols = _table_columns(cur, proc_tbl) if proc_tbl else set()

        s_itid = _pick_col(sched_cols, "itid", "utid")
        s_ts = _pick_col(sched_cols, "ts")
        s_dur = _pick_col(sched_cols, "dur")
        s_cpu = _pick_col(sched_cols, "cpu")
        t_id = _pick_col(thread_cols, "id", "itid", "utid")
        t_tid = _pick_col(thread_cols, "tid")
        t_name = _pick_col(thread_cols, "name")
        t_ipid = _pick_col(thread_cols, "ipid", "upid")
        p_id = _pick_col(proc_cols, "id", "ipid", "upid") if proc_tbl else None
        p_pid = _pick_col(proc_cols, "pid") if proc_tbl else None
        p_name = _pick_col(proc_cols, "name") if proc_tbl else None

        if not all([s_itid, s_ts, s_dur, s_cpu, t_id]):
            return _attach_contract_fields(
                {
                    "source_path": str(db_path.resolve()),
                    "source_name": db_path.name,
                    "source_type": "smartperf_db",
                    "error": f"sched_slice/thread 缺少必要列：sched={sorted(sched_cols)}, thread={sorted(thread_cols)}",
                    "overview": {},
                    "top_processes": [],
                    "top_threads": [],
                },
                rules=cfg,
            )

        # 1. 全局时间边界与单位探测
        raw_min_ts, raw_max_ts, avg_dur_raw, max_dur_raw = cur.execute(
            f"""
            SELECT
                MIN({_q(s_ts)}),
                MAX({_q(s_ts)} + CASE WHEN {_q(s_dur)} > 0 THEN {_q(s_dur)} ELSE 0 END),
                AVG(CASE WHEN {_q(s_dur)} > 0 THEN {_q(s_dur)} END),
                MAX(CASE WHEN {_q(s_dur)} > 0 THEN {_q(s_dur)} END)
            FROM {_q(sched_tbl)}
            """
        ).fetchone()
        if raw_min_ts is None or raw_max_ts is None or raw_max_ts <= raw_min_ts:
            return _attach_contract_fields(
                {
                    "source_path": str(db_path.resolve()),
                    "source_name": db_path.name,
                    "source_type": "smartperf_db",
                    "error": "sched_slice 中无有效时间区间记录。",
                    "overview": {},
                    "top_processes": [],
                    "top_threads": [],
                },
                rules=cfg,
            )

        ts_unit_div = _detect_ts_unit_div(int(raw_min_ts), int(raw_max_ts), avg_dur_raw, max_dur_raw)
        ms_div = ts_unit_div / 1000.0
        total_duration_sec = round((raw_max_ts - raw_min_ts) / ts_unit_div, 3)

        join_proc_sql = (
            f"LEFT JOIN {_q(proc_tbl)} p ON t.{_q(t_ipid)} = p.{_q(p_id)}"
            if (proc_tbl and t_ipid and p_id)
            else ""
        )
        proc_name_expr = f"COALESCE(p.{_q(p_name)}, '(unknown)')" if (proc_tbl and p_name) else "'(unknown)'"
        proc_pid_expr = f"COALESCE(p.{_q(p_pid)}, -1)" if (proc_tbl and p_pid) else "-1"
        t_name_expr = f"COALESCE(t.{_q(t_name)}, '(unnamed)')" if t_name else "'(unnamed)'"
        t_tid_expr = f"COALESCE(t.{_q(t_tid)}, -1)" if t_tid else "-1"

        def _make_where(w_min: int, w_max: int) -> tuple[str, list[Any]]:
            parts = [
                f"s.{_q(s_dur)} > 0",
                f"(s.{_q(s_ts)} + s.{_q(s_dur)}) > ?",
                f"s.{_q(s_ts)} < ?",
                f"{t_tid_expr} != 0",
            ]
            ps: list[Any] = [w_min, w_max]
            if process_filter and process_filter.strip():
                kw = f"%{process_filter.strip()}%"
                parts.append(f"(LOWER({proc_name_expr}) LIKE LOWER(?) OR LOWER({t_name_expr}) LIKE LOWER(?))")
                ps.extend([kw, kw])
            return " AND ".join(parts), ps

        # 1B. 若启用 --auto-peak 且未显式指定时间窗，先快速探测 5s 峰值窗并锁定
        auto_peak_applied = False
        eff_start_s = start_s
        eff_end_s = end_s
        if auto_peak and start_s is None and end_s is None and total_duration_sec > 5.0:
            full_w_sql, full_params = _make_where(int(raw_min_ts), int(raw_max_ts))
            _, _, _, _, p_st, p_ed, _, _ = build_cpu_summary_and_timeline(
                cur,
                sched_tbl=sched_tbl,
                thread_tbl=thread_tbl,
                join_proc_sql=join_proc_sql,
                s_itid=s_itid,
                s_cpu=s_cpu,
                s_ts=s_ts,
                s_dur=s_dur,
                t_id=t_id,
                t_tid_expr=t_tid_expr,
                where_sql=full_w_sql,
                params=full_params,
                raw_min_ts=int(raw_min_ts),
                win_min_ts=int(raw_min_ts),
                win_max_ts=int(raw_max_ts),
                window_span_raw=float(raw_max_ts - raw_min_ts),
                window_duration_sec=total_duration_sec,
                ts_unit_div=ts_unit_div,
                ms_div=ms_div,
                cpu_freq_stats={},
                cpu_max_mhz={},
                custom_cpu_tiers=custom_cpu_tiers,
            )
            if p_st is not None and p_ed is not None and p_ed > p_st:
                eff_start_s = p_st
                eff_end_s = p_ed
                auto_peak_applied = True

        win_min_ts = int(raw_min_ts) + int(eff_start_s * ts_unit_div) if eff_start_s is not None else int(raw_min_ts)
        win_max_ts = int(raw_min_ts) + int(eff_end_s * ts_unit_div) if eff_end_s is not None else int(raw_max_ts)
        win_min_ts = max(int(raw_min_ts), win_min_ts)
        win_max_ts = min(int(raw_max_ts), win_max_ts)
        if win_max_ts <= win_min_ts:
            win_min_ts, win_max_ts = int(raw_min_ts), int(raw_max_ts)

        window_duration_sec = round((win_max_ts - win_min_ts) / ts_unit_div, 3)
        window_span_raw = float(win_max_ts - win_min_ts)

        # 2. CPU 频率 + 区间序列
        cpu_freq_stats, cpu_max_mhz, cpu_freq_intervals = extract_cpu_frequency(
            cur, tables, win_min_ts, win_max_ts, avail_capabilities, missing_tables
        )

        # 3. 核利用率 + 时间线 + 峰值窗
        where_sql, params = _make_where(win_min_ts, win_max_ts)
        (
            cpu_summary,
            cpu_tiers,
            num_cpus,
            peak_window_desc,
            peak_start_s,
            peak_end_s,
            timeline_1s,
            avg_peak_cores,
        ) = build_cpu_summary_and_timeline(
            cur,
            sched_tbl=sched_tbl,
            thread_tbl=thread_tbl,
            join_proc_sql=join_proc_sql,
            s_itid=s_itid,
            s_cpu=s_cpu,
            s_ts=s_ts,
            s_dur=s_dur,
            t_id=t_id,
            t_tid_expr=t_tid_expr,
            where_sql=where_sql,
            params=params,
            raw_min_ts=int(raw_min_ts),
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            window_span_raw=window_span_raw,
            window_duration_sec=window_duration_sec,
            ts_unit_div=ts_unit_div,
            ms_div=ms_div,
            cpu_freq_stats=cpu_freq_stats,
            cpu_max_mhz=cpu_max_mhz,
            custom_cpu_tiers=custom_cpu_tiers,
        )

        # 3B. 长 Trace 峰值 5s Top 5 快览（全段长且峰值显著突出时自动附带）
        peak_window_top_threads: list[dict[str, Any]] = []
        avg_all_cores = sum(float(c["util_pct"]) for c in cpu_summary) / 100.0 if cpu_summary else 0.0
        auto_peak_min_dur = float(th_cfg.get("auto_peak_min_duration_sec", 15.0))
        auto_peak_ratio = float(th_cfg.get("auto_peak_ratio", 1.6))
        if (
            not auto_peak_applied
            and eff_start_s is None
            and eff_end_s is None
            and window_duration_sec >= auto_peak_min_dur
            and peak_start_s is not None
            and peak_end_s is not None
            and avg_all_cores > 0
            and avg_peak_cores >= avg_all_cores * auto_peak_ratio
        ):
            p_min_ts = int(raw_min_ts + peak_start_s * ts_unit_div)
            p_max_ts = int(raw_min_ts + peak_end_s * ts_unit_div)
            peak_window_top_threads = compute_peak_window_top_threads(
                cur,
                sched_tbl=sched_tbl,
                thread_tbl=thread_tbl,
                join_proc_sql=join_proc_sql,
                s_itid=s_itid,
                s_ts=s_ts,
                s_dur=s_dur,
                t_id=t_id,
                t_tid_expr=t_tid_expr,
                t_name_expr=t_name_expr,
                proc_name_expr=proc_name_expr,
                peak_min_ts=p_min_ts,
                peak_max_ts=p_max_ts,
                ms_div=ms_div,
                process_filter=process_filter,
            )

        # 3C. 线程级候选拉取（拉 Top 80 以支持按频点加权算力重排，防大核高频线程被过早截断）
        clip_sched_sql = f"MAX(0, MIN(s.{_q(s_ts)} + s.{_q(s_dur)}, ?) - MAX(s.{_q(s_ts)}, ?))"
        th_rows = cur.execute(
            f"""
            SELECT
                t.{_q(t_id)} AS itid,
                {t_tid_expr} AS tid,
                {t_name_expr} AS thread_name,
                {proc_name_expr} AS proc_name,
                {proc_pid_expr} AS pid,
                COUNT(*) AS sched_count,
                SUM({clip_sched_sql}) AS run_raw,
                AVG({clip_sched_sql}) AS avg_raw,
                MAX({clip_sched_sql}) AS max_raw
            FROM {_q(sched_tbl)} s
            JOIN {_q(thread_tbl)} t ON s.{_q(s_itid)} = t.{_q(t_id)}
            {join_proc_sql}
            WHERE {where_sql}
            GROUP BY t.{_q(t_id)}
            ORDER BY run_raw DESC
            LIMIT ?
            """,
            [win_max_ts, win_min_ts, win_max_ts, win_min_ts, win_max_ts, win_min_ts, *params, max(80, top_n * 4)],
        ).fetchall()

        cand_itids = [int(r["itid"]) for r in th_rows]
        itid_cpu_dist: dict[int, dict[int, float]] = defaultdict(dict)
        if cand_itids:
            ph = ",".join("?" for _ in cand_itids)
            dist_rows = cur.execute(
                f"""
                SELECT s.{_q(s_itid)} AS itid, s.{_q(s_cpu)} AS cpu, SUM({clip_sched_sql}) AS run_raw
                FROM {_q(sched_tbl)} s
                WHERE s.{_q(s_itid)} IN ({ph}) AND s.{_q(s_dur)} > 0
                  AND (s.{_q(s_ts)} + s.{_q(s_dur)}) > ? AND s.{_q(s_ts)} < ?
                GROUP BY s.{_q(s_itid)}, s.{_q(s_cpu)}
                """,
                [win_max_ts, win_min_ts, *cand_itids, win_min_ts, win_max_ts],
            ).fetchall()
            for dr in dist_rows:
                itid_cpu_dist[int(dr["itid"])][int(dr["cpu"])] = float(dr["run_raw"] or 0.0)

        # 频点加权算力与等效耗电代理分
        weighted_mhz_by_itid, power_score_by_itid = compute_freq_weighted_scores(
            cur,
            sched_tbl=sched_tbl,
            s_itid=s_itid,
            s_cpu=s_cpu,
            s_ts=s_ts,
            s_dur=s_dur,
            target_itids=cand_itids,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            ms_div=ms_div,
            cpu_tiers=cpu_tiers,
            cpu_freq_stats=cpu_freq_stats,
            cpu_freq_intervals=cpu_freq_intervals,
            tier_power_weights=tier_power_weights,
        )
        total_power_score = sum(power_score_by_itid.values()) or 1.0
        if cpu_freq_intervals:
            avail_capabilities.append("freq_weighted_power")

        # 3D. 线程五态完整拆解（Running / Runnable / Sleep / D-IO / D-非IO）
        itid_state_detail: dict[int, dict[str, float]] = defaultdict(lambda: {"runnable": 0.0, "sleep": 0.0, "d_io": 0.0, "d_non_io": 0.0})
        has_thread_state = False
        if "thread_state" in tables and cand_itids:
            ts_cols = _table_columns(cur, "thread_state")
            ts_itid = _pick_col(ts_cols, "itid", "utid")
            ts_state = _pick_col(ts_cols, "state")
            ts_dur = _pick_col(ts_cols, "dur")
            ts_ts = _pick_col(ts_cols, "ts")
            ts_iowait = _pick_col(ts_cols, "io_wait", "iowait")
            if all([ts_itid, ts_state, ts_dur, ts_ts]):
                has_thread_state = True
                avail_capabilities.append("thread_state")
                ph = ",".join("?" for _ in cand_itids)
                clip_ts_sql = f"MAX(0, MIN({_q(ts_ts)} + {_q(ts_dur)}, ?) - MAX({_q(ts_ts)}, ?))"
                iow_col = f"COALESCE({_q(ts_iowait)}, 0)" if ts_iowait else "0"
                st_rows = cur.execute(
                    f"""
                    SELECT {_q(ts_itid)} AS itid, {_q(ts_state)} AS st, {iow_col} AS iow, SUM({clip_ts_sql}) AS tot_raw
                    FROM thread_state
                    WHERE {_q(ts_itid)} IN ({ph}) AND {_q(ts_dur)} > 0
                      AND ({_q(ts_ts)} + {_q(ts_dur)}) > ? AND {_q(ts_ts)} < ?
                    GROUP BY 1, 2, 3
                    """,
                    [win_max_ts, win_min_ts, *cand_itids, win_min_ts, win_max_ts],
                ).fetchall()
                for sr in st_rows:
                    itid_v = int(sr["itid"])
                    st = str(sr["st"] or "")
                    val_ms = float(sr["tot_raw"] or 0.0) / ms_div
                    if st in ("R", "R+", "Runnable"):
                        itid_state_detail[itid_v]["runnable"] += val_ms
                    elif st in ("S", "Sleeping", "Sleep"):
                        itid_state_detail[itid_v]["sleep"] += val_ms
                    elif st.startswith("D") or "Uninterruptible" in st:
                        if int(sr["iow"] or 0) == 1 or "IO" in st.upper():
                            itid_state_detail[itid_v]["d_io"] += val_ms
                        else:
                            itid_state_detail[itid_v]["d_non_io"] += val_ms

        top_threads: list[dict[str, Any]] = []
        proc_wmhz_acc: dict[tuple[str, int], float] = defaultdict(float)
        proc_pscore_acc: dict[tuple[str, int], float] = defaultdict(float)
        covered_proc_cpu: dict[tuple[str, int], dict[int, float]] = defaultdict(lambda: defaultdict(float))

        for r in th_rows:
            itid_v = int(r["itid"])
            run_raw = float(r["run_raw"] or 0.0)
            run_ms = round(run_raw / ms_div, 1)
            c_map = itid_cpu_dist.get(itid_v, {})
            big_raw = sum(v for cid, v in c_map.items() if cpu_tiers.get(cid) == "大核")
            top_cpus = sorted(c_map.items(), key=lambda kv: -kv[1])[:3]
            cpu_dist_str = ", ".join(
                f"CPU{cid}({cpu_tiers.get(cid, '')}:{round(v * 100.0 / run_raw, 0):.0f}%)"
                for cid, v in top_cpus
                if run_raw > 0
            )
            wmhz = round(weighted_mhz_by_itid.get(itid_v, 0.0), 1)
            pscore = power_score_by_itid.get(itid_v, 0.0)
            est_pwr_pct = round(pscore * 100.0 / total_power_score, 1) if total_power_score > 0 else 0.0
            pkey = (str(r["proc_name"]), int(r["pid"]))
            proc_wmhz_acc[pkey] += wmhz
            proc_pscore_acc[pkey] += pscore
            for cid, craw in c_map.items():
                covered_proc_cpu[pkey][cid] += craw

            sd = itid_state_detail.get(itid_v)
            has_st_row = has_thread_state and sd is not None and (sd["runnable"] + sd["sleep"] + sd["d_io"] + sd["d_non_io"]) > 0
            runnable_ms = round(sd["runnable"], 1) if has_st_row else None
            sleep_ms = round(sd["sleep"], 1) if has_st_row else None
            d_io_ms = round(sd["d_io"], 1) if has_st_row else None
            d_non_io_ms = round(sd["d_non_io"], 1) if has_st_row else None
            unint_ms = round(sd["d_io"] + sd["d_non_io"], 1) if has_st_row else None

            state_pct: dict[str, float] | None = None
            if has_st_row:
                tot_st = max(run_ms + (runnable_ms or 0.0) + (sleep_ms or 0.0) + (unint_ms or 0.0), 0.1)
                state_pct = {
                    "running": round(run_ms * 100.0 / tot_st, 1),
                    "runnable": round((runnable_ms or 0.0) * 100.0 / tot_st, 1),
                    "sleep": round((sleep_ms or 0.0) * 100.0 / tot_st, 1),
                    "d_io": round((d_io_ms or 0.0) * 100.0 / tot_st, 1),
                    "d_non_io": round((d_non_io_ms or 0.0) * 100.0 / tot_st, 1),
                }

            top_threads.append(
                {
                    "itid": itid_v,
                    "tid": int(r["tid"]),
                    "thread_name": str(r["thread_name"]),
                    "process_name": str(r["proc_name"]),
                    "pid": int(r["pid"]),
                    "sched_count": int(r["sched_count"]),
                    "running_ms": run_ms,
                    "pct_of_one_core": round(run_raw * 100.0 / window_span_raw, 1),
                    "pct_of_all_cores": round(run_raw * 100.0 / (window_span_raw * num_cpus), 1),
                    "avg_slice_ms": round(float(r["avg_raw"] or 0.0) / ms_div, 3),
                    "max_slice_ms": round(float(r["max_raw"] or 0.0) / ms_div, 2),
                    "big_core_pct": round(big_raw * 100.0 / run_raw, 1) if run_raw > 0 else 0.0,
                    "weighted_mhz_ms": wmhz,
                    "est_power_share_pct": est_pwr_pct,
                    "cpu_dist": cpu_dist_str,
                    "runnable_ms": runnable_ms,
                    "sleep_ms": sleep_ms,
                    "d_io_ms": d_io_ms,
                    "d_non_io_ms": d_non_io_ms,
                    "uninterruptible_ms": unint_ms,
                    "state_breakdown_pct": state_pct,
                    "_power_score": pscore,
                }
            )

        # 按 sort_by 重排：有真实频点表或存在异构大小核权重差异时，默认按等效功耗代理分排
        eff_sort = sort_by if sort_by in ("power", "time") else "power"
        has_power_model = bool(cpu_freq_intervals) or (len(set(cpu_tiers.values())) > 1)
        if eff_sort == "power" and has_power_model:
            top_threads.sort(key=lambda x: (-float(x.get("_power_score") or 0.0), -float(x["running_ms"])))
        else:
            top_threads.sort(key=lambda x: -float(x["running_ms"]))
        top_threads = top_threads[: max(20, top_n)]
        for t in top_threads:
            t.pop("_power_score", None)

        # 3E. 进程级 Running Top N（附带频点加权算力与等效耗电占比；对未进入候选线程榜的分散小线程按核均频补算，防功耗归零）
        proc_rows = cur.execute(
            f"""
            SELECT
                {proc_name_expr} AS proc_name,
                {proc_pid_expr} AS pid,
                COUNT(DISTINCT t.{_q(t_id)}) AS active_threads,
                COUNT(*) AS sched_count,
                SUM({clip_sched_sql}) AS run_raw
            FROM {_q(sched_tbl)} s
            JOIN {_q(thread_tbl)} t ON s.{_q(s_itid)} = t.{_q(t_id)}
            {join_proc_sql}
            WHERE {where_sql}
            GROUP BY proc_name, pid
            ORDER BY run_raw DESC
            LIMIT ?
            """,
            [win_max_ts, win_min_ts, *params, max(20, top_n)],
        ).fetchall()

        top_proc_keys = {(str(r["proc_name"]), int(r["pid"])) for r in proc_rows}
        if top_proc_keys:
            tier_default_mhz = {"小核": 1200.0, "中核": 2000.0, "大核": 2600.0}
            cpu_fallback_mhz = {
                cid: (
                    float(cpu_freq_stats[cid]["avg_mhz"])
                    if (cid in cpu_freq_stats and cpu_freq_stats[cid].get("avg_mhz"))
                    else tier_default_mhz.get(tier, 1800.0)
                )
                for cid, tier in cpu_tiers.items()
            }
            p_cpu_rows = cur.execute(
                f"""
                SELECT
                    {proc_name_expr} AS proc_name,
                    {proc_pid_expr} AS pid,
                    s.{_q(s_cpu)} AS cpu,
                    SUM({clip_sched_sql}) AS run_raw
                FROM {_q(sched_tbl)} s
                JOIN {_q(thread_tbl)} t ON s.{_q(s_itid)} = t.{_q(t_id)}
                {join_proc_sql}
                WHERE {where_sql}
                GROUP BY proc_name, pid, s.{_q(s_cpu)}
                """,
                [win_max_ts, win_min_ts, *params],
            ).fetchall()
            for pcr in p_cpu_rows:
                pkey = (str(pcr["proc_name"]), int(pcr["pid"]))
                if pkey not in top_proc_keys:
                    continue
                cid = int(pcr["cpu"])
                tot_c_raw = float(pcr["run_raw"] or 0.0)
                cov_c_raw = covered_proc_cpu[pkey].get(cid, 0.0)
                extra_raw = max(0.0, tot_c_raw - cov_c_raw)
                if extra_raw > 0:
                    tier = cpu_tiers.get(cid, "中核")
                    fb_mhz = cpu_fallback_mhz.get(cid, tier_default_mhz.get(tier, 1800.0))
                    extra_mhz_ms = (extra_raw / ms_div) * fb_mhz
                    t_w = float(tier_power_weights.get(tier, 2.0))
                    proc_wmhz_acc[pkey] += extra_mhz_ms
                    proc_pscore_acc[pkey] += extra_mhz_ms * t_w

        total_proc_power_score = max(total_power_score, sum(proc_pscore_acc.values()), 1.0)
        top_processes = []
        for r in proc_rows:
            pname = str(r["proc_name"])
            pid_v = int(r["pid"])
            wmhz = round(proc_wmhz_acc.get((pname, pid_v), 0.0), 1)
            pscore = proc_pscore_acc.get((pname, pid_v), 0.0)
            top_processes.append(
                {
                    "process_name": pname,
                    "pid": pid_v,
                    "active_threads": int(r["active_threads"]),
                    "sched_count": int(r["sched_count"]),
                    "running_ms": round(float(r["run_raw"] or 0.0) / ms_div, 1),
                    "pct_of_one_core": round(float(r["run_raw"] or 0.0) * 100.0 / window_span_raw, 1),
                    "pct_of_all_cores": round(
                        float(r["run_raw"] or 0.0) * 100.0 / (window_span_raw * num_cpus), 1
                    ),
                    "weighted_mhz_ms": wmhz,
                    "est_power_share_pct": round(pscore * 100.0 / total_proc_power_score, 1)
                    if total_proc_power_score > 0
                    else 0.0,
                    "_power_score": pscore,
                }
            )
        if eff_sort == "power" and has_power_model:
            top_processes.sort(key=lambda x: (-float(x.get("_power_score") or 0.0), -float(x["running_ms"])))
        top_processes = top_processes[:top_n]
        for p in top_processes:
            p.pop("_power_score", None)

        # 4. 打点 Slice + Binder/IPC 占比（合并单次扫描）
        focus_threads = top_threads[:5]
        slice_tbl, sl_meta = probe_slice_table(cur, tables, avail_capabilities, missing_tables)
        top_slices_by_tid = extract_slices_and_ipc(
            cur,
            slice_tbl=slice_tbl,
            sl_meta=sl_meta,
            focus_threads=focus_threads,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            ms_div=ms_div,
        )

        # 5. HiPerf（加权 + 叶节点探测 + 归属过滤 + 时钟域检查 + 业务调用链回溯）
        top_perf_symbols, perf_scope, perf_scope_kind = extract_hiperf_with_unwind(
            cur,
            tables,
            raw_min_ts=int(raw_min_ts),
            raw_max_ts=int(raw_max_ts),
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            start_s=eff_start_s,
            end_s=eff_end_s,
            process_filter=process_filter,
            focus_threads=focus_threads,
            top_threads=top_threads,
            rules=cfg,
            avail_capabilities=avail_capabilities,
            missing_tables=missing_tables,
        )

        # 6. 唤醒链（三级兜底）+ Binder 跨进程 A -> B 配对
        top_wakers_by_tid = extract_wakers(
            cur,
            tables,
            thread_tbl=thread_tbl,
            t_id=t_id,
            t_tid_expr=t_tid_expr,
            t_name_expr=t_name_expr,
            proc_name_expr=proc_name_expr,
            join_proc_sql=join_proc_sql,
            focus_threads=focus_threads,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            avail_capabilities=avail_capabilities,
            missing_tables=missing_tables,
        )
        binder_pairs = extract_binder_pairs(
            cur,
            tables,
            proc_tbl=proc_tbl,
            thread_tbl=thread_tbl,
            p_pid=p_pid,
            p_name=p_name,
            t_id=t_id,
            t_ipid=t_ipid,
            p_id=p_id,
            slice_tbl=slice_tbl,
            sl_meta=sl_meta,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            ms_div=ms_div,
            focus_threads=focus_threads,
            top_wakers_by_tid=top_wakers_by_tid,
            avail_capabilities=avail_capabilities,
        )

        # 7. CPU Idle 深度 + 内核硬件中断 IRQ
        cpu_idle_analysis = analyze_cpu_idle_dimension(
            cur,
            tables,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            window_span_raw=window_span_raw,
            cpu_tiers=cpu_tiers,
            avail_capabilities=avail_capabilities,
            missing_tables=missing_tables,
        )
        irq_analysis = analyze_irq_dimension(
            cur,
            tables,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            window_span_raw=window_span_raw,
            ms_div=ms_div,
            top_threads=top_threads,
            avail_capabilities=avail_capabilities,
            missing_tables=missing_tables,
        )

        # 8. 四大扩展维度（帧率/阻塞/内存GC/功耗温控GPU）
        running_ms_by_itid = {int(t["itid"]): float(t["running_ms"]) for t in top_threads}
        frame_analysis = analyze_frame_dimension(
            cur,
            tables,
            proc_tbl=proc_tbl,
            thread_tbl=thread_tbl,
            p_id=p_id,
            p_pid=p_pid,
            p_name=p_name,
            t_id=t_id,
            t_ipid=t_ipid,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            window_duration_sec=window_duration_sec,
            ms_div=ms_div,
            process_filter=process_filter,
            slice_tbl=slice_tbl,
            sl_meta=sl_meta,
            high_refresh_fps=float(th_cfg.get("high_refresh_fps", 85.0)),
            avail_capabilities=avail_capabilities,
            missing_tables=missing_tables,
        )
        blocking_analysis = analyze_blocking_dimension(
            cur,
            tables,
            thread_tbl=thread_tbl,
            t_id=t_id,
            t_tid_expr=t_tid_expr,
            t_name_expr=t_name_expr,
            proc_name_expr=proc_name_expr,
            join_proc_sql=join_proc_sql,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            ms_div=ms_div,
            process_filter=process_filter,
            running_ms_by_itid=running_ms_by_itid,
            slice_tbl=slice_tbl,
            sl_meta=sl_meta,
            avail_capabilities=avail_capabilities,
        )
        memory_gc_analysis = analyze_memory_gc_dimension(
            cur,
            tables,
            thread_tbl=thread_tbl,
            proc_tbl=proc_tbl,
            p_id=p_id,
            p_pid=p_pid,
            p_name=p_name,
            t_id=t_id,
            t_tid_expr=t_tid_expr,
            t_name_expr=t_name_expr,
            proc_name_expr=proc_name_expr,
            join_proc_sql=join_proc_sql,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            window_duration_sec=window_duration_sec,
            ms_div=ms_div,
            process_filter=process_filter,
            slice_tbl=slice_tbl,
            sl_meta=sl_meta,
            thresholds=th_cfg,
            avail_capabilities=avail_capabilities,
            missing_tables=missing_tables,
        )
        power_counter_analysis = analyze_power_counter_dimension(
            cur,
            tables,
            raw_min_ts=int(raw_min_ts),
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            ts_unit_div=ts_unit_div,
            peak_start_s=peak_start_s,
            peak_end_s=peak_end_s,
            avail_capabilities=avail_capabilities,
            missing_tables=missing_tables,
        )
        power_insights = analyze_power_insights(
            cur,
            tables,
            sched_tbl=sched_tbl,
            s_itid=s_itid,
            s_cpu=s_cpu,
            s_ts=s_ts,
            s_dur=s_dur,
            thread_tbl=thread_tbl,
            t_id=t_id,
            t_tid_expr=t_tid_expr,
            t_name_expr=t_name_expr,
            proc_name_expr=proc_name_expr,
            join_proc_sql=join_proc_sql,
            where_sql=where_sql,
            params=params,
            win_min_ts=win_min_ts,
            win_max_ts=win_max_ts,
            window_span_raw=window_span_raw,
            window_duration_sec=window_duration_sec,
            ms_div=ms_div,
            cpu_tiers=cpu_tiers,
            cpu_summary=cpu_summary,
            top_threads=top_threads,
            power_counter_analysis=power_counter_analysis,
            slice_tbl=slice_tbl,
            sl_meta=sl_meta,
            avail_capabilities=avail_capabilities,
        )

        win_desc = (
            f"{eff_start_s or 0.0:.1f}s ~ {eff_end_s if eff_end_s is not None else total_duration_sec:.1f}s"
            + ("（--auto-peak 自动峰值窗）" if auto_peak_applied else "")
            if (eff_start_s is not None or eff_end_s is not None)
            else f"0.0s ~ {total_duration_sec:.1f}s（全段）"
        )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        summary: dict[str, Any] = {
            "source_path": str(db_path.resolve()),
            "source_name": db_path.name,
            "source_type": "smartperf_db",
            "overview": {
                "total_duration_sec": total_duration_sec,
                "window_duration_sec": window_duration_sec,
                "window_range_desc": win_desc,
                "auto_peak_applied": auto_peak_applied,
                "peak_window": peak_window_desc,
                "peak_start_sec": peak_start_s,
                "peak_end_sec": peak_end_s,
                "num_cpus": num_cpus,
                "process_filter": process_filter or None,
                "sort_by": eff_sort,
                "perf_scope": perf_scope,
                "perf_scope_kind": perf_scope_kind,
                "analysis_elapsed_ms": elapsed_ms,
                "capabilities": avail_capabilities,
                "missing_tables": missing_tables,
            },
            "timeline_1s": timeline_1s,
            "cpu_summary": cpu_summary,
            "top_processes": top_processes,
            "top_threads": top_threads,
            "peak_window_top_threads": peak_window_top_threads,
            "top_slices_by_tid": top_slices_by_tid,
            "top_perf_symbols": top_perf_symbols,
            "top_wakers_by_tid": top_wakers_by_tid,
            "binder_pairs": binder_pairs,
            "cpu_idle_analysis": cpu_idle_analysis,
            "irq_analysis": irq_analysis,
            "frame_analysis": frame_analysis,
            "blocking_analysis": blocking_analysis,
            "memory_gc_analysis": memory_gc_analysis,
            "power_counter_analysis": power_counter_analysis,
            "power_insights": power_insights,
        }
        summary["memory_matches"] = recall_power_memory(summary, memory_db=memory_db)
        return _attach_contract_fields(summary, rules=cfg)
    finally:
        conn.close()
