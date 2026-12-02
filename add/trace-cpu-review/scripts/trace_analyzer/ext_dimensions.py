from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any

from .sqlite_utils import _pick_col, _q, _table_columns, _to_mb


def analyze_frame_dimension(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    proc_tbl: str | None,
    thread_tbl: str,
    p_id: str | None,
    p_pid: str | None,
    p_name: str | None,
    t_id: str,
    t_ipid: str | None,
    win_min_ts: int,
    win_max_ts: int,
    window_duration_sec: float,
    ms_div: float,
    process_filter: str | None,
    slice_tbl: str | None,
    sl_meta: dict[str, Any],
    high_refresh_fps: float,
    avail_capabilities: list[str],
    missing_tables: list[str],
) -> dict[str, Any]:
    """扩展维度 A：帧率、高刷锁死与丢帧卡顿分析（frame_slice / hidump / VSync 兜底）。"""
    dur_s = max(window_duration_sec, 0.001)

    hidump_fps: dict[str, Any] | None = None
    if "hidump" in tables:
        hd_cols = _table_columns(cur, "hidump")
        hd_ts = _pick_col(hd_cols, "ts")
        hd_fps = _pick_col(hd_cols, "fps")
        if hd_ts and hd_fps:
            try:
                hd_row = cur.execute(
                    f"""
                    SELECT COUNT(*) AS cnt, MIN({_q(hd_fps)}) AS mn, AVG({_q(hd_fps)}) AS av, MAX({_q(hd_fps)}) AS mx
                    FROM hidump
                    WHERE {_q(hd_ts)} >= ? AND {_q(hd_ts)} <= ? AND {_q(hd_fps)} IS NOT NULL
                    """,
                    (win_min_ts, win_max_ts),
                ).fetchone()
                if hd_row and int(hd_row["cnt"] or 0) > 0:
                    avail_capabilities.append("hidump_fps")
                    hidump_fps = {
                        "samples": int(hd_row["cnt"]),
                        "min_fps": round(float(hd_row["mn"] or 0.0), 1),
                        "avg_fps": round(float(hd_row["av"] or 0.0), 1),
                        "max_fps": round(float(hd_row["mx"] or 0.0), 1),
                    }
            except sqlite3.Error:
                pass

    by_proc: list[dict[str, Any]] = []
    source_tag = ""
    if "frame_slice" in tables:
        fs_cols = _table_columns(cur, "frame_slice")
        fs_ts = _pick_col(fs_cols, "ts")
        fs_dur = _pick_col(fs_cols, "dur")
        fs_ipid = _pick_col(fs_cols, "ipid", "upid")
        fs_itid = _pick_col(fs_cols, "itid", "utid")
        fs_type = _pick_col(fs_cols, "type")
        fs_flag = _pick_col(fs_cols, "flag")
        fs_jank = _pick_col(fs_cols, "jank_tag")
        if fs_ts and fs_dur:
            try:
                type_cond = ""
                if fs_type:
                    t_vals = {
                        r[0]
                        for r in cur.execute(f"SELECT DISTINCT {_q(fs_type)} FROM frame_slice LIMIT 5").fetchall()
                    }
                    if 0 in t_vals and len(t_vals) >= 2:
                        type_cond = f" AND fs.{_q(fs_type)} = 0"

                if fs_ipid and proc_tbl and p_id:
                    join_p = f"LEFT JOIN {_q(proc_tbl)} p ON fs.{_q(fs_ipid)} = p.{_q(p_id)}"
                    pname_e = f"COALESCE(p.{_q(p_name)}, '(unknown)')" if p_name else "'(unknown)'"
                    ppid_e = f"COALESCE(p.{_q(p_pid)}, -1)" if p_pid else "-1"
                elif fs_itid and proc_tbl and t_ipid and p_id:
                    join_p = (
                        f"LEFT JOIN {_q(thread_tbl)} t ON fs.{_q(fs_itid)} = t.{_q(t_id)} "
                        f"LEFT JOIN {_q(proc_tbl)} p ON t.{_q(t_ipid)} = p.{_q(p_id)}"
                    )
                    pname_e = f"COALESCE(p.{_q(p_name)}, '(unknown)')" if p_name else "'(unknown)'"
                    ppid_e = f"COALESCE(p.{_q(p_pid)}, -1)" if p_pid else "-1"
                else:
                    join_p = ""
                    pname_e = "'(unknown)'"
                    ppid_e = "-1"

                slow_thresh = 16.67 * ms_div
                if fs_jank:
                    jank_expr = f"(fs.{_q(fs_jank)} IN (1, 2) OR LOWER(CAST(fs.{_q(fs_jank)} AS TEXT)) LIKE '%jank%')"
                elif fs_flag:
                    jank_expr = f"(fs.{_q(fs_flag)} = 1)"
                else:
                    jank_expr = f"(fs.{_q(fs_dur)} > {slow_thresh})"

                flag_valid = f" AND COALESCE(fs.{_q(fs_flag)}, 0) != 2" if fs_flag else ""
                f_where = [
                    f"fs.{_q(fs_dur)} > 0",
                    f"(fs.{_q(fs_ts)} + fs.{_q(fs_dur)}) > ?",
                    f"fs.{_q(fs_ts)} < ?",
                ]
                f_params: list[Any] = [win_min_ts, win_max_ts]
                if process_filter and process_filter.strip() and join_p:
                    kw = f"%{process_filter.strip()}%"
                    f_where.append(f"(LOWER({pname_e}) LIKE LOWER(?) OR LOWER({pname_e}) LIKE '%render%')")
                    f_params.append(kw)

                fs_rows = cur.execute(
                    f"""
                    SELECT
                        {pname_e} AS proc_name,
                        {ppid_e} AS pid,
                        COUNT(*) AS frame_cnt,
                        SUM(CASE WHEN {jank_expr} THEN 1 ELSE 0 END) AS jank_cnt,
                        SUM(CASE WHEN fs.{_q(fs_dur)} > ? THEN 1 ELSE 0 END) AS slow_cnt,
                        AVG(fs.{_q(fs_dur)}) AS avg_raw,
                        MAX(fs.{_q(fs_dur)}) AS max_raw,
                        MIN(fs.{_q(fs_ts)}) AS min_ts,
                        MAX(fs.{_q(fs_ts)} + fs.{_q(fs_dur)}) AS max_ts
                    FROM frame_slice fs
                    {join_p}
                    WHERE {' AND '.join(f_where)}{type_cond}{flag_valid}
                    GROUP BY proc_name, pid
                    ORDER BY frame_cnt DESC
                    LIMIT 12
                    """,
                    [slow_thresh, *f_params],
                ).fetchall()
                if fs_rows:
                    avail_capabilities.append("frame_slice")
                    source_tag = "frame_slice"
                    for r in fs_rows:
                        pname = str(r["proc_name"])
                        fcnt = int(r["frame_cnt"] or 0)
                        jcnt = int(r["jank_cnt"] or 0)
                        plow = pname.lower()
                        side = (
                            "RS合成侧"
                            if any(k in plow for k in ("render_service", "render-service", "surfaceflinger", "composer"))
                            else "App应用侧"
                        )
                        span_raw = max(0.0, float((r["max_ts"] or 0) - (r["min_ts"] or 0)))
                        active_span_s = span_raw / (ms_div * 1000.0) if ms_div > 0 else 0.0
                        burst_fps = (
                            round(fcnt / active_span_s, 1)
                            if (fcnt >= 20 and active_span_s >= 1.0 and active_span_s < dur_s * 0.85)
                            else None
                        )
                        by_proc.append(
                            {
                                "process_name": pname,
                                "pid": int(r["pid"]),
                                "side": side,
                                "frame_count": fcnt,
                                "est_fps": round(fcnt / dur_s, 1),
                                "burst_fps": burst_fps,
                                "active_span_s": round(active_span_s, 2) if active_span_s > 0 else None,
                                "jank_count": jcnt,
                                "jank_pct": round(jcnt * 100.0 / fcnt, 1) if fcnt > 0 else 0.0,
                                "slow_gt_16ms_count": int(r["slow_cnt"] or 0),
                                "avg_frame_ms": round(float(r["avg_raw"] or 0.0) / ms_div, 2),
                                "max_frame_ms": round(float(r["max_raw"] or 0.0) / ms_div, 2),
                            }
                        )
            except sqlite3.Error:
                pass

    if not by_proc and slice_tbl and sl_meta.get("ready"):
        try:
            sl_name = sl_meta["name"]
            sl_dur = sl_meta["dur"]
            sl_ts = sl_meta["ts"]
            id_col = sl_meta["id_match_col"]
            join_track = sl_meta["join_track"]
            join_proc = (
                f"LEFT JOIN {_q(proc_tbl)} p ON t.{_q(t_ipid)} = p.{_q(p_id)}"
                if (proc_tbl and t_ipid and p_id)
                else ""
            )
            pname_e = f"COALESCE(p.{_q(p_name)}, '(unknown)')" if (proc_tbl and p_name) else "'(unknown)'"
            ppid_e = f"COALESCE(p.{_q(p_pid)}, -1)" if (proc_tbl and p_pid) else "-1"
            vsync_pred = (
                f"(LOWER(c.{_q(sl_name)}) LIKE '%receivevsync%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%flushframe%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%docomposition%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%drawframe%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%choreographer#doframe%')"
            )
            slow_thresh = 16.67 * ms_div
            v_params: list[Any] = [slow_thresh, win_min_ts, win_max_ts]
            v_filt = ""
            if process_filter and process_filter.strip():
                v_filt = f" AND (LOWER({pname_e}) LIKE LOWER(?) OR LOWER({pname_e}) LIKE '%render%')"
                v_params.append(f"%{process_filter.strip()}%")
            v_rows = cur.execute(
                f"""
                SELECT
                    {pname_e} AS proc_name,
                    {ppid_e} AS pid,
                    COUNT(*) AS frame_cnt,
                    SUM(CASE WHEN c.{_q(sl_dur)} > ? THEN 1 ELSE 0 END) AS slow_cnt,
                    AVG(c.{_q(sl_dur)}) AS avg_raw,
                    MAX(c.{_q(sl_dur)}) AS max_raw,
                    MIN(c.{_q(sl_ts)}) AS min_ts,
                    MAX(c.{_q(sl_ts)} + c.{_q(sl_dur)}) AS max_ts
                FROM {_q(slice_tbl)} c
                {join_track}
                JOIN {_q(thread_tbl)} t ON {id_col} = t.{_q(t_id)}
                {join_proc}
                WHERE {vsync_pred} AND c.{_q(sl_dur)} > 0
                  AND (c.{_q(sl_ts)} + c.{_q(sl_dur)}) > ? AND c.{_q(sl_ts)} < ?{v_filt}
                GROUP BY proc_name, pid
                ORDER BY frame_cnt DESC
                LIMIT 8
                """,
                v_params,
            ).fetchall()
            if v_rows:
                avail_capabilities.append("frame_vsync_fallback")
                source_tag = "callstack_vsync"
                for r in v_rows:
                    pname = str(r["proc_name"])
                    fcnt = int(r["frame_cnt"] or 0)
                    scnt = int(r["slow_cnt"] or 0)
                    plow = pname.lower()
                    side = (
                        "RS合成侧"
                        if any(k in plow for k in ("render_service", "render-service", "surfaceflinger", "composer"))
                        else "App应用侧"
                    )
                    span_raw = max(0.0, float((r["max_ts"] or 0) - (r["min_ts"] or 0)))
                    active_span_s = span_raw / (ms_div * 1000.0) if ms_div > 0 else 0.0
                    burst_fps = (
                        round(fcnt / active_span_s, 1)
                        if (fcnt >= 20 and active_span_s >= 1.0 and active_span_s < dur_s * 0.85)
                        else None
                    )
                    by_proc.append(
                        {
                            "process_name": pname,
                            "pid": int(r["pid"]),
                            "side": side,
                            "frame_count": fcnt,
                            "est_fps": round(fcnt / dur_s, 1),
                            "burst_fps": burst_fps,
                            "active_span_s": round(active_span_s, 2) if active_span_s > 0 else None,
                            "jank_count": scnt,
                            "jank_pct": round(scnt * 100.0 / fcnt, 1) if fcnt > 0 else 0.0,
                            "slow_gt_16ms_count": scnt,
                            "avg_frame_ms": round(float(r["avg_raw"] or 0.0) / ms_div, 2),
                            "max_frame_ms": round(float(r["max_raw"] or 0.0) / ms_div, 2),
                        }
                    )
        except sqlite3.Error:
            pass

    if not by_proc and not hidump_fps:
        missing_tables.append("frame_slice(帧率/卡顿表)")
        return {}

    rs_items = [x for x in by_proc if x["side"] == "RS合成侧"]
    app_items = [x for x in by_proc if x["side"] == "App应用侧"]
    rs_fps = max((x["est_fps"] for x in rs_items), default=None)
    app_max_fps = max((x["est_fps"] for x in app_items), default=None)
    total_frames = sum(x["frame_count"] for x in by_proc)
    jank_frames = sum(x["jank_count"] for x in by_proc)
    rs_jank = sum(x["jank_count"] for x in rs_items)
    app_jank = sum(x["jank_count"] for x in app_items)

    if jank_frames == 0:
        jank_side = "无明显卡顿"
    elif app_jank > 0 and rs_jank == 0:
        jank_side = "App应用侧超时为主"
    elif rs_jank > 0 and app_jank == 0:
        jank_side = "RS合成侧超时为主"
    elif app_jank >= rs_jank * 1.5:
        jank_side = "App应用侧超时为主"
    elif rs_jank >= app_jank * 1.5:
        jank_side = "RS合成侧超时为主"
    else:
        jank_side = "App与RS双侧卡顿"

    burst_fps_candidates = [
        float(x["burst_fps"])
        for x in by_proc
        if x.get("burst_fps") is not None and int(x.get("frame_count") or 0) >= 30 and float(x.get("active_span_s") or 0.0) >= 1.5
    ]
    max_burst_fps = max(burst_fps_candidates, default=None)

    hi_ref = bool(
        (rs_fps is not None and rs_fps >= high_refresh_fps)
        or (app_max_fps is not None and app_max_fps >= high_refresh_fps)
        or (max_burst_fps is not None and max_burst_fps >= high_refresh_fps)
        or (hidump_fps is not None and hidump_fps["avg_fps"] >= high_refresh_fps)
    )

    return {
        "source": source_tag or "hidump",
        "total_frames": total_frames,
        "rs_fps": rs_fps,
        "app_max_fps": app_max_fps,
        "max_burst_fps": max_burst_fps,
        "jank_frames": jank_frames,
        "jank_pct": round(jank_frames * 100.0 / total_frames, 1) if total_frames > 0 else 0.0,
        "rs_jank_frames": rs_jank,
        "app_jank_frames": app_jank,
        "jank_side": jank_side,
        "high_refresh_suspected": hi_ref,
        "hidump_fps": hidump_fps,
        "by_process": by_proc,
    }


def analyze_blocking_dimension(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    thread_tbl: str,
    t_id: str,
    t_tid_expr: str,
    t_name_expr: str,
    proc_name_expr: str,
    join_proc_sql: str,
    win_min_ts: int,
    win_max_ts: int,
    ms_div: float,
    process_filter: str | None,
    running_ms_by_itid: dict[int, float],
    slice_tbl: str | None,
    sl_meta: dict[str, Any],
    avail_capabilities: list[str],
) -> dict[str, Any]:
    """扩展维度 B：D 态阻塞函数归因、Runnable 等核受害者排行、锁竞争打点。"""
    d_state_blockers: list[dict[str, Any]] = []
    runnable_victims: list[dict[str, Any]] = []
    lock_contention_slices: list[dict[str, Any]] = []

    filt_sql = ""
    filt_params: list[Any] = []
    if process_filter and process_filter.strip():
        kw = f"%{process_filter.strip()}%"
        filt_sql = f" AND (LOWER({proc_name_expr}) LIKE LOWER(?) OR LOWER({t_name_expr}) LIKE LOWER(?))"
        filt_params = [kw, kw]

    if "thread_state" in tables:
        ts_cols = _table_columns(cur, "thread_state")
        ts_itid = _pick_col(ts_cols, "itid", "utid")
        ts_state = _pick_col(ts_cols, "state")
        ts_dur = _pick_col(ts_cols, "dur")
        ts_ts = _pick_col(ts_cols, "ts")
        ts_bfunc = _pick_col(ts_cols, "blocked_function", "block_func", "func_name")
        ts_iowait = _pick_col(ts_cols, "io_wait", "iowait")
        ts_argset = _pick_col(ts_cols, "arg_setid", "argset")

        if all([ts_itid, ts_state, ts_dur, ts_ts]):
            clip_ts = f"MAX(0, MIN(s.{_q(ts_ts)} + s.{_q(ts_dur)}, ?) - MAX(s.{_q(ts_ts)}, ?))"

            try:
                arg_join = ""
                if ts_bfunc:
                    bfunc_expr = f"COALESCE(NULLIF(CAST(s.{_q(ts_bfunc)} AS TEXT), ''), '(未记录阻塞函数)')"
                elif ts_argset and "args" in tables:
                    a_cols = _table_columns(cur, "args")
                    a_set = _pick_col(a_cols, "argset", "arg_set_id", "arg_setid")
                    a_key = _pick_col(a_cols, "key")
                    a_str = _pick_col(a_cols, "str_value", "value")
                    if a_set and a_key and a_str:
                        arg_join = (
                            f"LEFT JOIN args a ON s.{_q(ts_argset)} = a.{_q(a_set)} "
                            f"AND (LOWER(a.{_q(a_key)}) LIKE '%blocked%' OR LOWER(a.{_q(a_key)}) LIKE '%func%')"
                        )
                        bfunc_expr = f"COALESCE(NULLIF(CAST(a.{_q(a_str)} AS TEXT), ''), '(未记录阻塞函数)')"
                    else:
                        bfunc_expr = "'(未记录阻塞函数)'"
                else:
                    bfunc_expr = "'(未记录阻塞函数)'"

                iow_expr = f"MAX(COALESCE(s.{_q(ts_iowait)}, 0))" if ts_iowait else "NULL"
                d_rows = cur.execute(
                    f"""
                    SELECT
                        {proc_name_expr} AS proc_name,
                        {t_name_expr} AS thread_name,
                        {t_tid_expr} AS tid,
                        {bfunc_expr} AS bfunc,
                        {iow_expr} AS io_w,
                        COUNT(*) AS cnt,
                        SUM({clip_ts}) AS tot_raw,
                        AVG({clip_ts}) AS avg_raw,
                        MAX({clip_ts}) AS max_raw
                    FROM thread_state s
                    JOIN {_q(thread_tbl)} t ON s.{_q(ts_itid)} = t.{_q(t_id)}
                    {join_proc_sql}
                    {arg_join}
                    WHERE (s.{_q(ts_state)} LIKE 'D%' OR LOWER(s.{_q(ts_state)}) LIKE '%uninterruptible%')
                      AND s.{_q(ts_dur)} > 0 AND (s.{_q(ts_ts)} + s.{_q(ts_dur)}) > ? AND s.{_q(ts_ts)} < ?
                      AND {t_tid_expr} != 0{filt_sql}
                    GROUP BY proc_name, thread_name, tid, bfunc
                    ORDER BY tot_raw DESC
                    LIMIT 10
                    """,
                    [
                        win_max_ts, win_min_ts,
                        win_max_ts, win_min_ts,
                        win_max_ts, win_min_ts,
                        win_min_ts, win_max_ts,
                        *filt_params,
                    ],
                ).fetchall()
                pf_kw = ("page", "folio", "filemap", "blk_", "ext4", "f2fs", "io_schedule", "wait_on_page", "sync_page", "submit_bio")
                for r in d_rows:
                    bf = str(r["bfunc"])
                    bf_low = bf.lower()
                    iow = r["io_w"]
                    d_state_blockers.append(
                        {
                            "process_name": str(r["proc_name"]),
                            "thread_name": str(r["thread_name"]),
                            "tid": int(r["tid"]),
                            "blocked_function": bf,
                            "is_io_wait": bool(iow) if iow is not None else None,
                            "is_pagefault": any(k in bf_low for k in pf_kw),
                            "count": int(r["cnt"]),
                            "total_ms": round(float(r["tot_raw"] or 0.0) / ms_div, 2),
                            "avg_ms": round(float(r["avg_raw"] or 0.0) / ms_div, 2),
                            "max_ms": round(float(r["max_raw"] or 0.0) / ms_div, 2),
                        }
                    )
            except sqlite3.Error:
                pass

            try:
                r_rows = cur.execute(
                    f"""
                    SELECT
                        t.{_q(t_id)} AS itid,
                        {proc_name_expr} AS proc_name,
                        {t_name_expr} AS thread_name,
                        {t_tid_expr} AS tid,
                        COUNT(*) AS cnt,
                        SUM({clip_ts}) AS tot_raw,
                        AVG({clip_ts}) AS avg_raw,
                        MAX({clip_ts}) AS max_raw
                    FROM thread_state s
                    JOIN {_q(thread_tbl)} t ON s.{_q(ts_itid)} = t.{_q(t_id)}
                    {join_proc_sql}
                    WHERE s.{_q(ts_state)} IN ('R', 'R+', 'Runnable')
                      AND s.{_q(ts_dur)} > 0 AND (s.{_q(ts_ts)} + s.{_q(ts_dur)}) > ? AND s.{_q(ts_ts)} < ?
                      AND {t_tid_expr} != 0{filt_sql}
                    GROUP BY t.{_q(t_id)}
                    ORDER BY tot_raw DESC
                    LIMIT 10
                    """,
                    [
                        win_max_ts, win_min_ts,
                        win_max_ts, win_min_ts,
                        win_max_ts, win_min_ts,
                        win_min_ts, win_max_ts,
                        *filt_params,
                    ],
                ).fetchall()
                for r in r_rows:
                    itid_v = int(r["itid"])
                    rm_ms = round(float(r["tot_raw"] or 0.0) / ms_div, 1)
                    max_r_ms = round(float(r["max_raw"] or 0.0) / ms_div, 2)
                    run_ms = running_ms_by_itid.get(itid_v, 0.0)
                    ratio = round(rm_ms / run_ms, 2) if run_ms > 0 else None
                    starved = bool(max_r_ms >= 10.0 or (rm_ms >= 100.0 and (ratio is None or ratio >= 0.5)))
                    runnable_victims.append(
                        {
                            "process_name": str(r["proc_name"]),
                            "thread_name": str(r["thread_name"]),
                            "tid": int(r["tid"]),
                            "runnable_count": int(r["cnt"]),
                            "runnable_ms": rm_ms,
                            "avg_runnable_ms": round(float(r["avg_raw"] or 0.0) / ms_div, 2),
                            "max_runnable_ms": max_r_ms,
                            "running_ms": round(run_ms, 1),
                            "runnable_to_running_ratio": ratio,
                            "is_starved_victim": starved,
                        }
                    )
            except sqlite3.Error:
                pass

    if slice_tbl and sl_meta.get("ready"):
        try:
            sl_name = sl_meta["name"]
            sl_dur = sl_meta["dur"]
            sl_ts = sl_meta["ts"]
            id_col = sl_meta["id_match_col"]
            join_track = sl_meta["join_track"]
            clip_sl = f"MAX(0, MIN(c.{_q(sl_ts)} + c.{_q(sl_dur)}, ?) - MAX(c.{_q(sl_ts)}, ?))"
            lock_pred = (
                f"(LOWER(c.{_q(sl_name)}) LIKE '%monitor contention%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%lock contention%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%mutex%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%futex%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%rwlock%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%semaphore%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%cond_wait%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%binder reply%')"
            )
            l_rows = cur.execute(
                f"""
                SELECT
                    {proc_name_expr} AS proc_name,
                    {t_name_expr} AS thread_name,
                    {t_tid_expr} AS tid,
                    c.{_q(sl_name)} AS sname,
                    COUNT(*) AS cnt,
                    SUM({clip_sl}) AS tot_raw,
                    AVG({clip_sl}) AS avg_raw,
                    MAX({clip_sl}) AS max_raw
                FROM {_q(slice_tbl)} c
                {join_track}
                JOIN {_q(thread_tbl)} t ON {id_col} = t.{_q(t_id)}
                {join_proc_sql}
                WHERE {lock_pred} AND c.{_q(sl_dur)} > 0
                  AND (c.{_q(sl_ts)} + c.{_q(sl_dur)}) > ? AND c.{_q(sl_ts)} < ?{filt_sql}
                GROUP BY proc_name, thread_name, tid, sname
                ORDER BY tot_raw DESC
                LIMIT 10
                """,
                [
                    win_max_ts, win_min_ts,
                    win_max_ts, win_min_ts,
                    win_max_ts, win_min_ts,
                    win_min_ts, win_max_ts,
                    *filt_params,
                ],
            ).fetchall()
            for r in l_rows:
                lock_contention_slices.append(
                    {
                        "process_name": str(r["proc_name"]),
                        "thread_name": str(r["thread_name"]),
                        "tid": int(r["tid"]),
                        "name": str(r["sname"]),
                        "count": int(r["cnt"]),
                        "total_ms": round(float(r["tot_raw"] or 0.0) / ms_div, 2),
                        "avg_ms": round(float(r["avg_raw"] or 0.0) / ms_div, 2),
                        "max_ms": round(float(r["max_raw"] or 0.0) / ms_div, 2),
                    }
                )
        except sqlite3.Error:
            pass

    if not (d_state_blockers or runnable_victims or lock_contention_slices):
        return {}

    avail_capabilities.append("blocking_analysis")
    return {
        "d_state_blockers": d_state_blockers,
        "runnable_victims": runnable_victims,
        "lock_contention_slices": lock_contention_slices,
    }


def analyze_memory_gc_dimension(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    thread_tbl: str,
    proc_tbl: str | None,
    p_id: str | None,
    p_pid: str | None,
    p_name: str | None,
    t_id: str,
    t_tid_expr: str,
    t_name_expr: str,
    proc_name_expr: str,
    join_proc_sql: str,
    win_min_ts: int,
    win_max_ts: int,
    window_duration_sec: float,
    ms_div: float,
    process_filter: str | None,
    slice_tbl: str | None,
    sl_meta: dict[str, Any],
    thresholds: dict[str, Any],
    avail_capabilities: list[str],
    missing_tables: list[str],
) -> dict[str, Any]:
    """扩展维度 C：进程/系统内存水位变化与 GC 抖动切片关联分析。"""
    process_memory: list[dict[str, Any]] = []
    sys_mem_metrics: list[dict[str, Any]] = []
    gc_slices: list[dict[str, Any]] = []
    min_mem_avail_mb: float | None = None

    mem_pairs = [
        ("process_measure", "process_measure_filter"),
        ("counter", "process_counter_track"),
    ]
    mem_found = False
    for val_tbl, flt_tbl in mem_pairs:
        if val_tbl in tables and flt_tbl in tables and proc_tbl and p_id:
            v_cols = _table_columns(cur, val_tbl)
            f_cols = _table_columns(cur, flt_tbl)
            v_fid = _pick_col(v_cols, "filter_id", "track_id")
            v_ts = _pick_col(v_cols, "ts")
            v_val = _pick_col(v_cols, "value")
            f_id = _pick_col(f_cols, "id", "filter_id")
            f_name = _pick_col(f_cols, "name")
            f_ipid = _pick_col(f_cols, "ipid", "upid", "process_id")
            f_unit = _pick_col(f_cols, "unit")
            if all([v_fid, v_ts, v_val, f_id, f_name, f_ipid]):
                try:
                    pname_e = f"COALESCE(p.{_q(p_name)}, '(unknown)')" if p_name else "'(unknown)'"
                    ppid_e = f"COALESCE(p.{_q(p_pid)}, -1)" if p_pid else "-1"
                    unit_e = f"COALESCE(f.{_q(f_unit)}, '')" if f_unit else "''"
                    m_params: list[Any] = [win_min_ts, win_max_ts]
                    m_filt = ""
                    if process_filter and process_filter.strip():
                        m_filt = f" AND LOWER({pname_e}) LIKE LOWER(?)"
                        m_params.append(f"%{process_filter.strip()}%")
                    m_rows = cur.execute(
                        f"""
                        SELECT
                            {pname_e} AS proc_name,
                            {ppid_e} AS pid,
                            f.{_q(f_name)} AS mname,
                            {unit_e} AS unit_str,
                            m.{_q(v_ts)} AS ts,
                            m.{_q(v_val)} AS val
                        FROM {_q(val_tbl)} m
                        JOIN {_q(flt_tbl)} f ON m.{_q(v_fid)} = f.{_q(f_id)}
                        LEFT JOIN {_q(proc_tbl)} p ON f.{_q(f_ipid)} = p.{_q(p_id)}
                        WHERE (
                            LOWER(f.{_q(f_name)}) LIKE '%rss%'
                            OR LOWER(f.{_q(f_name)}) LIKE '%anon%'
                            OR LOWER(f.{_q(f_name)}) LIKE '%pss%'
                            OR LOWER(f.{_q(f_name)}) LIKE '%swap%'
                            OR LOWER(f.{_q(f_name)}) LIKE '%mem%'
                        )
                          AND m.{_q(v_ts)} >= ? AND m.{_q(v_ts)} <= ?{m_filt}
                        ORDER BY proc_name, mname, m.{_q(v_ts)}
                        """,
                        m_params,
                    ).fetchall()
                    if m_rows:
                        mem_found = True
                        grouped: dict[tuple[str, int, str, str], list[float]] = defaultdict(list)
                        for r in m_rows:
                            grouped[(str(r["proc_name"]), int(r["pid"]), str(r["mname"]), str(r["unit_str"]))].append(
                                float(r["val"] or 0.0)
                            )
                        for (pn, pid_v, mn, ustr), vals in grouped.items():
                            mx = max(vals)
                            mn_v = min(vals)
                            first_mb = _to_mb(vals[0], mx, ustr)
                            last_mb = _to_mb(vals[-1], mx, ustr)
                            peak_mb = _to_mb(mx, mx, ustr)
                            min_mb = _to_mb(mn_v, mx, ustr)
                            process_memory.append(
                                {
                                    "process_name": pn,
                                    "pid": pid_v,
                                    "metric_name": mn,
                                    "samples": len(vals),
                                    "min_mb": min_mb,
                                    "peak_mb": peak_mb,
                                    "delta_mb": round(last_mb - first_mb, 2),
                                }
                            )
                        process_memory.sort(key=lambda x: (-x["peak_mb"], -abs(x["delta_mb"])))
                        process_memory = process_memory[:10]
                        break
                except sqlite3.Error:
                    pass

    if "measure" in tables and "sys_mem_measure_filter" in tables:
        m_cols = _table_columns(cur, "measure")
        sf_cols = _table_columns(cur, "sys_mem_measure_filter")
        m_fid = _pick_col(m_cols, "filter_id")
        m_ts = _pick_col(m_cols, "ts")
        m_val = _pick_col(m_cols, "value")
        sf_id = _pick_col(sf_cols, "id")
        sf_name = _pick_col(sf_cols, "name")
        if all([m_fid, m_ts, m_val, sf_id, sf_name]):
            try:
                s_rows = cur.execute(
                    f"""
                    SELECT f.{_q(sf_name)} AS mname, COUNT(*) AS cnt,
                           MIN(m.{_q(m_val)}) AS mn, AVG(m.{_q(m_val)}) AS av, MAX(m.{_q(m_val)}) AS mx
                    FROM measure m
                    JOIN sys_mem_measure_filter f ON m.{_q(m_fid)} = f.{_q(sf_id)}
                    WHERE m.{_q(m_ts)} >= ? AND m.{_q(m_ts)} <= ?
                    GROUP BY f.{_q(sf_name)}
                    ORDER BY cnt DESC
                    LIMIT 10
                    """,
                    (win_min_ts, win_max_ts),
                ).fetchall()
                for r in s_rows:
                    mem_found = True
                    mn_raw = float(r["mn"] or 0.0)
                    av_raw = float(r["av"] or 0.0)
                    mx_raw = float(r["mx"] or 0.0)
                    mname = str(r["mname"])
                    # /proc/meminfo 及 SmartPerf sys_mem_measure_filter 默认以 KB 存储；仅显式含 byte 或超大值(>=1e9)按字节换算
                    mname_low = mname.lower()
                    sys_unit = "byte" if ("byte" in mname_low or mx_raw >= 1e9) else ("mb" if "mb" in mname_low else "kb")
                    mn_mb = _to_mb(mn_raw, mx_raw, unit_hint=sys_unit)
                    av_mb = _to_mb(av_raw, mx_raw, unit_hint=sys_unit)
                    mx_mb = _to_mb(mx_raw, mx_raw, unit_hint=sys_unit)
                    sys_mem_metrics.append(
                        {"name": mname, "samples": int(r["cnt"]), "min_mb": mn_mb, "avg_mb": av_mb, "max_mb": mx_mb}
                    )
                    mlow = mname.lower()
                    if ("available" in mlow or "memfree" in mlow or mlow == "free") and mn_mb > 0:
                        if min_mem_avail_mb is None or mn_mb < min_mem_avail_mb:
                            min_mem_avail_mb = mn_mb
            except sqlite3.Error:
                pass

    if mem_found:
        avail_capabilities.append("memory_measure")

    gc_count = 0
    gc_total_ms = 0.0
    gc_max_ms = 0.0
    if slice_tbl and sl_meta.get("ready"):
        try:
            sl_name = sl_meta["name"]
            sl_dur = sl_meta["dur"]
            sl_ts = sl_meta["ts"]
            id_col = sl_meta["id_match_col"]
            join_track = sl_meta["join_track"]
            clip_sl = f"MAX(0, MIN(c.{_q(sl_ts)} + c.{_q(sl_dur)}, ?) - MAX(c.{_q(sl_ts)}, ?))"
            gc_pred = (
                f"(LOWER(c.{_q(sl_name)}) LIKE '%arkgc%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%fullgc%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%younggc%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%oldgc%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%sharedgc%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%concurrentmark%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%triggergc%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%trigger_gc%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%collectgarbage%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%garbage%collect%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '%:gc%' "
                f"OR LOWER(c.{_q(sl_name)}) LIKE '% gc %' "
                f"OR LOWER(c.{_q(sl_name)}) = 'gc')"
            )
            g_filt = ""
            g_params: list[Any] = [
                win_max_ts, win_min_ts,
                win_max_ts, win_min_ts,
                win_max_ts, win_min_ts,
                win_min_ts, win_max_ts,
            ]
            if process_filter and process_filter.strip():
                kw = f"%{process_filter.strip()}%"
                g_filt = f" AND (LOWER({proc_name_expr}) LIKE LOWER(?) OR LOWER({t_name_expr}) LIKE LOWER(?))"
                g_params.extend([kw, kw])
            g_rows = cur.execute(
                f"""
                SELECT
                    {proc_name_expr} AS proc_name,
                    {t_name_expr} AS thread_name,
                    {t_tid_expr} AS tid,
                    c.{_q(sl_name)} AS sname,
                    COUNT(*) AS cnt,
                    SUM({clip_sl}) AS tot_raw,
                    AVG({clip_sl}) AS avg_raw,
                    MAX({clip_sl}) AS max_raw
                FROM {_q(slice_tbl)} c
                {join_track}
                JOIN {_q(thread_tbl)} t ON {id_col} = t.{_q(t_id)}
                {join_proc_sql}
                WHERE {gc_pred} AND c.{_q(sl_dur)} > 0
                  AND (c.{_q(sl_ts)} + c.{_q(sl_dur)}) > ? AND c.{_q(sl_ts)} < ?{g_filt}
                GROUP BY proc_name, thread_name, tid, sname
                ORDER BY tot_raw DESC
                LIMIT 10
                """,
                g_params,
            ).fetchall()
            for r in g_rows:
                cnt_v = int(r["cnt"])
                tot_v = round(float(r["tot_raw"] or 0.0) / ms_div, 2)
                max_v = round(float(r["max_raw"] or 0.0) / ms_div, 2)
                gc_count += cnt_v
                gc_total_ms += tot_v
                if max_v > gc_max_ms:
                    gc_max_ms = max_v
                gc_slices.append(
                    {
                        "process_name": str(r["proc_name"]),
                        "thread_name": str(r["thread_name"]),
                        "tid": int(r["tid"]),
                        "name": str(r["sname"]),
                        "count": cnt_v,
                        "total_ms": tot_v,
                        "avg_ms": round(float(r["avg_raw"] or 0.0) / ms_div, 2),
                        "max_ms": max_v,
                    }
                )
            if gc_slices:
                avail_capabilities.append("gc_slices")
        except sqlite3.Error:
            pass

    if not (process_memory or sys_mem_metrics or gc_slices):
        missing_tables.append("memory/gc(process_measure/sys_mem)")
        return {}

    dur_s = max(window_duration_sec, 0.001)
    gc_total_ms = round(gc_total_ms, 2)
    gc_freq = round(gc_count / dur_s, 2)
    low_mem_mb = float(thresholds.get("low_memory_mb", 512.0))
    gc_storm_ms = float(thresholds.get("gc_storm_total_ms", 200.0))
    gc_storm_cnt = int(thresholds.get("gc_storm_min_count", 10))
    gc_storm_freq = float(thresholds.get("gc_storm_min_freq", 2.0))
    return {
        "process_memory": process_memory,
        "sys_mem_metrics": sys_mem_metrics,
        "min_mem_available_mb": min_mem_avail_mb,
        "low_memory_suspected": bool(min_mem_avail_mb is not None and min_mem_avail_mb < low_mem_mb),
        "gc_count": gc_count,
        "gc_total_ms": gc_total_ms,
        "gc_max_ms": round(gc_max_ms, 2),
        "gc_freq_per_sec": gc_freq,
        "gc_storm_suspected": bool(gc_total_ms >= gc_storm_ms or (gc_count >= gc_storm_cnt and gc_freq >= gc_storm_freq)),
        "gc_slices": gc_slices,
    }


def _classify_power_counter_name(name: str) -> str | None:
    low = (name or "").lower()
    if any(k in low for k in ("battery", "batt", "current", "voltage", "power", "energy", "charge", "capacity", "mah", "mw", "ua")):
        return "电池/功耗"
    if any(k in low for k in ("temp", "thermal", "skin", "tsens", "shell_temp")):
        return "温度/温控"
    if any(k in low for k in ("gpu", "ddr", "bus_freq", "devfreq", "mali", "adreno", "npu")):
        return "GPU/DDR"
    return None


def analyze_power_counter_dimension(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    raw_min_ts: int,
    win_min_ts: int,
    win_max_ts: int,
    ts_unit_div: float,
    peak_start_s: float | None,
    peak_end_s: float | None,
    avail_capabilities: list[str],
    missing_tables: list[str],
) -> dict[str, Any]:
    """扩展维度 D：系统功耗、电池电流、温控、GPU/DDR 计数器及 HiSysEvent 电源事件（与 CPU 峰值窗联动）。"""
    peak_min_ts = (
        int(raw_min_ts + peak_start_s * ts_unit_div)
        if (peak_start_s is not None and peak_end_s is not None)
        else None
    )
    peak_max_ts = (
        int(raw_min_ts + peak_end_s * ts_unit_div)
        if (peak_start_s is not None and peak_end_s is not None)
        else None
    )

    counters: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    def _summarize_series(cat: str, cname: str, pts: list[tuple[int, float]]) -> dict[str, Any]:
        vals = [v for _, v in pts]
        avg_v = sum(vals) / len(vals)
        peak_avg: float | None = None
        vs_pct: float | None = None
        if peak_min_ts is not None and peak_max_ts is not None:
            p_vals = [v for ts_v, v in pts if peak_min_ts <= ts_v <= peak_max_ts]
            if p_vals:
                peak_avg = round(sum(p_vals) / len(p_vals), 2)
                if abs(avg_v) > 1e-6:
                    vs_pct = round((peak_avg - avg_v) * 100.0 / abs(avg_v), 1)
        return {
            "category": cat,
            "name": cname,
            "samples": len(vals),
            "min_val": round(min(vals), 2),
            "avg_val": round(avg_v, 2),
            "max_val": round(max(vals), 2),
            "delta_val": round(vals[-1] - vals[0], 2),
            "peak_window_avg": peak_avg,
            "peak_vs_overall_pct": vs_pct,
        }

    if "measure" in tables:
        m_cols = _table_columns(cur, "measure")
        m_fid = _pick_col(m_cols, "filter_id")
        m_ts = _pick_col(m_cols, "ts")
        m_val = _pick_col(m_cols, "value")
        if all([m_fid, m_ts, m_val]):
            for flt_tbl in ("measure_filter", "cpu_measure_filter", "sys_mem_measure_filter"):
                if flt_tbl not in tables:
                    continue
                f_cols = _table_columns(cur, flt_tbl)
                f_id = _pick_col(f_cols, "id")
                f_name = _pick_col(f_cols, "name")
                if not (f_id and f_name):
                    continue
                try:
                    rows = cur.execute(
                        f"""
                        SELECT f.{_q(f_name)} AS cname, m.{_q(m_ts)} AS ts, m.{_q(m_val)} AS val
                        FROM measure m
                        JOIN {_q(flt_tbl)} f ON m.{_q(m_fid)} = f.{_q(f_id)}
                        WHERE m.{_q(m_ts)} >= ? AND m.{_q(m_ts)} <= ?
                        ORDER BY cname, m.{_q(m_ts)}
                        """,
                        (win_min_ts, win_max_ts),
                    ).fetchall()
                    series: dict[str, list[tuple[int, float]]] = defaultdict(list)
                    for r in rows:
                        cname = str(r["cname"] or "")
                        if flt_tbl == "cpu_measure_filter" and "freq" in cname.lower() and "gpu" not in cname.lower() and "ddr" not in cname.lower():
                            continue
                        cat = _classify_power_counter_name(cname)
                        if cat and cname not in seen_names:
                            series[cname].append((int(r["ts"]), float(r["val"] or 0.0)))
                    for cname, pts in series.items():
                        cat = _classify_power_counter_name(cname)
                        if cat and pts:
                            seen_names.add(cname)
                            counters.append(_summarize_series(cat, cname, pts))
                except sqlite3.Error:
                    pass

    if "gpu_counter" in tables:
        g_cols = _table_columns(cur, "gpu_counter")
        g_ts = _pick_col(g_cols, "ts")
        g_val = _pick_col(g_cols, "value")
        g_cid = _pick_col(g_cols, "counter_id", "name")
        if all([g_ts, g_val, g_cid]):
            try:
                obj_join = ""
                gname_e = f"CAST(g.{_q(g_cid)} AS TEXT)"
                if "gpu_counter_object" in tables:
                    o_cols = _table_columns(cur, "gpu_counter_object")
                    o_id = _pick_col(o_cols, "counter_id", "id")
                    o_name = _pick_col(o_cols, "counter_name", "name")
                    if o_id and o_name:
                        obj_join = f"LEFT JOIN gpu_counter_object o ON g.{_q(g_cid)} = o.{_q(o_id)}"
                        gname_e = f"COALESCE(o.{_q(o_name)}, CAST(g.{_q(g_cid)} AS TEXT))"
                g_rows = cur.execute(
                    f"""
                    SELECT {gname_e} AS cname, g.{_q(g_ts)} AS ts, g.{_q(g_val)} AS val
                    FROM gpu_counter g
                    {obj_join}
                    WHERE g.{_q(g_ts)} >= ? AND g.{_q(g_ts)} <= ?
                    ORDER BY cname, g.{_q(g_ts)}
                    """,
                    (win_min_ts, win_max_ts),
                ).fetchall()
                g_series: dict[str, list[tuple[int, float]]] = defaultdict(list)
                for r in g_rows:
                    g_series[str(r["cname"])].append((int(r["ts"]), float(r["val"] or 0.0)))
                if g_series:
                    avail_capabilities.append("gpu_counter")
                    for cname, pts in g_series.items():
                        counters.append(_summarize_series("GPU/DDR", cname, pts))
            except sqlite3.Error:
                pass

    hisys_events: list[dict[str, Any]] = []
    if "hisys_all_event" in tables:
        h_cols = _table_columns(cur, "hisys_all_event")
        h_ts = _pick_col(h_cols, "ts", "time_stamp")
        h_ev = _pick_col(h_cols, "event_name", "name", "event")
        if h_ts and h_ev:
            try:
                ev_pred = (
                    f"(UPPER(CAST({_q(h_ev)} AS TEXT)) LIKE '%POWER%' "
                    f"OR UPPER(CAST({_q(h_ev)} AS TEXT)) LIKE '%LOCK%' "
                    f"OR UPPER(CAST({_q(h_ev)} AS TEXT)) LIKE '%BATTERY%' "
                    f"OR UPPER(CAST({_q(h_ev)} AS TEXT)) LIKE '%THERMAL%' "
                    f"OR UPPER(CAST({_q(h_ev)} AS TEXT)) LIKE '%SCREEN%' "
                    f"OR UPPER(CAST({_q(h_ev)} AS TEXT)) LIKE '%WAKE%' "
                    f"OR UPPER(CAST({_q(h_ev)} AS TEXT)) LIKE '%GPS%' "
                    f"OR UPPER(CAST({_q(h_ev)} AS TEXT)) LIKE '%SENSOR%')"
                )
                h_rows = cur.execute(
                    f"""
                    SELECT CAST({_q(h_ev)} AS TEXT) AS ev_name, COUNT(*) AS cnt
                    FROM hisys_all_event
                    WHERE {_q(h_ts)} >= ? AND {_q(h_ts)} <= ? AND {ev_pred}
                    GROUP BY ev_name
                    ORDER BY cnt DESC
                    LIMIT 10
                    """,
                    (win_min_ts, win_max_ts),
                ).fetchall()
                if h_rows:
                    avail_capabilities.append("hisys_power_events")
                    hisys_events = [{"event_name": str(r["ev_name"]), "count": int(r["cnt"])} for r in h_rows]
            except sqlite3.Error:
                pass

    if not counters and not hisys_events:
        missing_tables.append("power_counters(电池/温控/GPU计数器)")
        return {}

    if counters:
        avail_capabilities.append("power_counters")
    counters.sort(key=lambda c: (0 if c["category"] == "电池/功耗" else (1 if c["category"] == "温度/温控" else 2), -c["samples"]))
    return {
        "counters": counters[:15],
        "hisys_power_events": hisys_events,
    }
