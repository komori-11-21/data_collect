from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any

from .sqlite_utils import (
    _detect_ts_unit_div,
    _is_ipc_slice_name,
    _pick_col,
    _q,
    _table_columns,
)


def probe_slice_table(
    cur: sqlite3.Cursor,
    tables: set[str],
    avail_capabilities: list[str],
    missing_tables: list[str],
) -> tuple[str | None, dict[str, Any]]:
    slice_tbl = "callstack" if "callstack" in tables else ("slice" if "slice" in tables else None)
    sl_meta: dict[str, Any] = {"ready": False}
    if not slice_tbl:
        missing_tables.append("callstack/slice(无打点表)")
        return None, sl_meta

    sl_cols = _table_columns(cur, slice_tbl)
    sl_name = _pick_col(sl_cols, "name")
    sl_dur = _pick_col(sl_cols, "dur")
    sl_ts = _pick_col(sl_cols, "ts")
    sl_callid = _pick_col(sl_cols, "callid", "itid", "utid")
    sl_track = _pick_col(sl_cols, "track_id")
    sl_argset = _pick_col(sl_cols, "argsetid", "arg_setid", "arg_set_id")

    join_track = ""
    id_match_col = None
    if sl_callid:
        id_match_col = f"c.{_q(sl_callid)}"
    elif sl_track and "thread_track" in tables:
        tt_cols = _table_columns(cur, "thread_track")
        tt_id = _pick_col(tt_cols, "id")
        tt_utid = _pick_col(tt_cols, "utid", "itid")
        if tt_id and tt_utid:
            join_track = f"JOIN thread_track tt ON c.{_q(sl_track)} = tt.{_q(tt_id)}"
            id_match_col = f"tt.{_q(tt_utid)}"

    if sl_name and sl_dur and sl_ts and id_match_col:
        sl_meta = {
            "ready": True,
            "name": sl_name,
            "dur": sl_dur,
            "ts": sl_ts,
            "id_match_col": id_match_col,
            "join_track": join_track,
            "argset": sl_argset,
        }
        avail_capabilities.append(slice_tbl)
    else:
        missing_tables.append("callstack/slice(缺少必要列)")
    return slice_tbl, sl_meta


def extract_slices_and_ipc(
    cur: sqlite3.Cursor,
    *,
    slice_tbl: str | None,
    sl_meta: dict[str, Any],
    focus_threads: list[dict[str, Any]],
    win_min_ts: int,
    win_max_ts: int,
    ms_div: float,
) -> dict[str, dict[str, Any]]:
    """单次扫描合并提取聚焦线程的 by_duration / by_count / ipc_summary（减少大表重复扫描）。"""
    top_slices_by_tid: dict[str, dict[str, Any]] = {}
    if not (slice_tbl and sl_meta.get("ready") and focus_threads):
        return top_slices_by_tid

    sl_name = sl_meta["name"]
    sl_dur = sl_meta["dur"]
    sl_ts = sl_meta["ts"]
    id_match_col = sl_meta["id_match_col"]
    join_track = sl_meta["join_track"]

    clip_sl_sql = f"MAX(0, MIN(c.{_q(sl_ts)} + c.{_q(sl_dur)}, ?) - MAX(c.{_q(sl_ts)}, ?))"
    sl_win_cond = (
        f"((c.{_q(sl_dur)} > 0 AND (c.{_q(sl_ts)} + c.{_q(sl_dur)}) > ? AND c.{_q(sl_ts)} < ?) "
        f"OR (c.{_q(sl_dur)} = 0 AND c.{_q(sl_ts)} >= ? AND c.{_q(sl_ts)} <= ?))"
    )
    itid_to_tid = {int(th["itid"]): str(th["tid"]) for th in focus_threads}
    itids = list(itid_to_tid.keys())
    ph = ",".join("?" for _ in itids)

    # 一次性扫描所有 focus_threads 的聚合打点，在 Python 侧拆出 Top duration / Top count / IPC 占比
    rows = cur.execute(
        f"""
        SELECT
            {id_match_col} AS itid,
            c.{_q(sl_name)} AS sname,
            COUNT(*) AS cnt,
            SUM(CASE WHEN c.{_q(sl_dur)} > 0 THEN {clip_sl_sql} ELSE 0 END) AS tot_raw,
            MAX(CASE WHEN c.{_q(sl_dur)} > 0 THEN {clip_sl_sql} ELSE 0 END) AS max_raw,
            SUM(CASE WHEN c.{_q(sl_dur)} > 0 THEN 1 ELSE 0 END) AS pos_cnt
        FROM {_q(slice_tbl)} c
        {join_track}
        WHERE {id_match_col} IN ({ph}) AND c.{_q(sl_dur)} >= 0 AND {sl_win_cond}
        GROUP BY {id_match_col}, c.{_q(sl_name)}
        """,
        [
            win_max_ts, win_min_ts,
            win_max_ts, win_min_ts,
            *itids,
            win_min_ts, win_max_ts, win_min_ts, win_max_ts,
        ],
    ).fetchall()

    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        cnt = int(r["cnt"] or 0)
        pos_cnt = int(r["pos_cnt"] or 0)
        tot_raw = float(r["tot_raw"] or 0.0)
        max_raw = float(r["max_raw"] or 0.0)
        grouped[int(r["itid"])].append(
            {
                "name": str(r["sname"]),
                "count": cnt,
                "pos_count": pos_cnt,
                "tot_raw": tot_raw,
                "total_ms": round(tot_raw / ms_div, 2),
                "avg_ms": round((tot_raw / max(pos_cnt, 1)) / ms_div, 3) if pos_cnt > 0 else 0.0,
                "max_ms": round(max_raw / ms_div, 2),
            }
        )

    for th in focus_threads:
        itid_v = int(th["itid"])
        items = grouped.get(itid_v)
        if not items:
            continue
        by_dur = sorted((x for x in items if x["tot_raw"] > 0), key=lambda x: -x["tot_raw"])[:10]
        by_cnt = sorted(items, key=lambda x: (-x["count"], -x["tot_raw"]))[:10]
        tot_cnt = sum(x["count"] for x in items)
        tot_dur_raw = sum(x["tot_raw"] for x in items)
        ipc_cnt = sum(x["count"] for x in items if _is_ipc_slice_name(x["name"]))
        ipc_dur_raw = sum(x["tot_raw"] for x in items if _is_ipc_slice_name(x["name"]))
        clean_keys = ("name", "count", "total_ms", "avg_ms", "max_ms")
        top_slices_by_tid[str(th["tid"])] = {
            "by_duration": [{k: x[k] for k in clean_keys} for x in by_dur],
            "by_count": [{k: x[k] for k in clean_keys} for x in by_cnt],
            "ipc_summary": {
                "ipc_count": ipc_cnt,
                "total_slice_count": tot_cnt,
                "ipc_count_pct": round(ipc_cnt * 100.0 / tot_cnt, 1) if tot_cnt > 0 else 0.0,
                "ipc_total_ms": round(ipc_dur_raw / ms_div, 2),
                "total_slice_ms": round(tot_dur_raw / ms_div, 2),
                "ipc_dur_pct": round(ipc_dur_raw * 100.0 / tot_dur_raw, 1) if tot_dur_raw > 0 else 0.0,
            },
        }
    return top_slices_by_tid


def _detect_perf_leaf_mode(
    cur: sqlite3.Cursor,
    pc_cid: str,
    pc_depth: str,
    dd_join: str,
    sym_expr: str,
) -> str:
    """探测 perf_callchain 中叶函数（Self）位于 depth=0 还是 MAX(depth)。"""
    try:
        rows = cur.execute(
            f"""
            WITH multi AS (
                SELECT {_q(pc_cid)} AS cid, MAX({_q(pc_depth)}) AS max_d
                FROM perf_callchain
                GROUP BY {_q(pc_cid)}
                HAVING max_d > 0
                LIMIT 200
            )
            SELECT
                CASE WHEN pc.{_q(pc_depth)} = 0 THEN 'zero' ELSE 'max' END AS end_kind,
                LOWER({sym_expr}) AS sym
            FROM perf_callchain pc
            JOIN multi m ON pc.{_q(pc_cid)} = m.cid
            {dd_join}
            WHERE pc.{_q(pc_depth)} = 0 OR pc.{_q(pc_depth)} = m.max_d
            """
        ).fetchall()
    except sqlite3.Error:
        return "zero"

    if not rows:
        return "zero"

    root_markers = ("_start", "__libc_start", "__libc_init", "start_thread", "clone", "entry", "main")
    zero_syms: list[str] = []
    max_syms: list[str] = []
    for r in rows:
        s = str(r["sym"] or "")
        if r["end_kind"] == "zero":
            zero_syms.append(s)
        else:
            max_syms.append(s)

    zero_root_hits = sum(1 for s in zero_syms if any(mk == s or mk in s for mk in root_markers))
    max_root_hits = sum(1 for s in max_syms if any(mk == s or mk in s for mk in root_markers))
    if zero_root_hits > max_root_hits and zero_root_hits >= max(1, len(zero_syms) // 4):
        return "max"
    return "zero"


def _is_generic_or_system_frame(
    sym: str,
    fpath: str,
    sys_lib_prefixes: tuple[str, ...],
    generic_syms: tuple[str, ...],
) -> bool:
    s_low = (sym or "").lower()
    f_low = (fpath or "").lower()
    base_f = f_low.rsplit("/", 1)[-1]
    if any(g in s_low for g in generic_syms):
        return True
    if any(base_f.startswith(p) or f"/{p}" in f_low or f_low == p for p in sys_lib_prefixes):
        return True
    return False


def extract_hiperf_with_unwind(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    raw_min_ts: int,
    raw_max_ts: int,
    win_min_ts: int,
    win_max_ts: int,
    start_s: float | None,
    end_s: float | None,
    process_filter: str | None,
    focus_threads: list[dict[str, Any]],
    top_threads: list[dict[str, Any]],
    rules: dict[str, Any],
    avail_capabilities: list[str],
    missing_tables: list[str],
) -> tuple[list[dict[str, Any]], str, str]:
    """提取 HiPerf 热点（event_count 加权 + 自动叶节点 + 线程归属 + 时钟域保护 + 业务调用栈回溯）。"""
    top_perf_symbols: list[dict[str, Any]] = []
    perf_scope = "无 HiPerf 数据"
    perf_scope_kind = "none"

    if "perf_sample" not in tables or "perf_callchain" not in tables:
        missing_tables.append("hiperf(perf_sample/perf_callchain)")
        return top_perf_symbols, perf_scope, perf_scope_kind

    ps_cols = _table_columns(cur, "perf_sample")
    pc_cols = _table_columns(cur, "perf_callchain")
    ps_cid = _pick_col(ps_cols, "callchain_id")
    ps_ts = _pick_col(ps_cols, "timestamp_trace", "ts", "time_stamp")
    ps_tid = _pick_col(ps_cols, "thread_id", "tid")
    ps_weight = _pick_col(ps_cols, "event_count", "event_cnt")
    pc_cid = _pick_col(pc_cols, "callchain_id")
    pc_depth = _pick_col(pc_cols, "depth")
    pc_name = _pick_col(pc_cols, "name", "symbol_id")
    pc_fid = _pick_col(pc_cols, "file_id")

    if not all([ps_cid, pc_cid, pc_depth, pc_name]):
        missing_tables.append("hiperf(perf_sample/perf_callchain 缺少必要列)")
        return top_perf_symbols, perf_scope, perf_scope_kind

    avail_capabilities.append("hiperf")
    dd_join = ""
    sym_expr = f"CAST(pc.{_q(pc_name)} AS TEXT)"
    if "data_dict" in tables:
        dd_cols = _table_columns(cur, "data_dict")
        dd_id = _pick_col(dd_cols, "id")
        dd_data = _pick_col(dd_cols, "data")
        if dd_id and dd_data:
            dd_join = f"LEFT JOIN data_dict dd ON pc.{_q(pc_name)} = dd.{_q(dd_id)}"
            sym_expr = f"COALESCE(dd.{_q(dd_data)}, CAST(pc.{_q(pc_name)} AS TEXT))"

    pf_join = ""
    file_expr = "'(unknown)'"
    if pc_fid and "perf_files" in tables:
        pf_cols = _table_columns(cur, "perf_files")
        pf_fid = _pick_col(pf_cols, "file_id")
        pf_path = _pick_col(pf_cols, "path")
        pf_sid = _pick_col(pf_cols, "serial_id")
        if pf_fid and pf_path:
            sid_cond = f" AND pf.{_q(pf_sid)} = 0" if pf_sid else ""
            pf_join = f"LEFT JOIN perf_files pf ON pc.{_q(pc_fid)} = pf.{_q(pf_fid)}{sid_cond}"
            file_expr = f"COALESCE(pf.{_q(pf_path)}, '(unknown)')"

    leaf_mode = _detect_perf_leaf_mode(cur, pc_cid, pc_depth, dd_join, sym_expr)
    if leaf_mode == "max":
        leaf_cte = (
            f"WITH leaf_cc AS ("
            f"SELECT {_q(pc_cid)} AS cid, MAX({_q(pc_depth)}) AS leaf_d "
            f"FROM perf_callchain GROUP BY {_q(pc_cid)})"
        )
        leaf_join = (
            f"JOIN leaf_cc lc ON ps.{_q(ps_cid)} = lc.cid "
            f"JOIN perf_callchain pc ON pc.{_q(pc_cid)} = lc.cid AND pc.{_q(pc_depth)} = lc.leaf_d"
        )
        base_where: list[str] = []
    else:
        leaf_cte = ""
        leaf_join = f"JOIN perf_callchain pc ON ps.{_q(ps_cid)} = pc.{_q(pc_cid)}"
        base_where = [f"pc.{_q(pc_depth)} = 0"]

    time_where: list[str] = []
    time_params: list[Any] = []
    if ps_ts:
        p_bounds = cur.execute(
            f"SELECT MIN({_q(ps_ts)}), MAX({_q(ps_ts)}) FROM perf_sample WHERE {_q(ps_ts)} IS NOT NULL"
        ).fetchone()
        if p_bounds and p_bounds[0] is not None and p_bounds[1] is not None:
            p_min, p_max = int(p_bounds[0]), int(p_bounds[1])
            overlaps_sched = not (p_max < int(raw_min_ts) or p_min > int(raw_max_ts))
            if overlaps_sched:
                time_where.append(f"ps.{_q(ps_ts)} >= ? AND ps.{_q(ps_ts)} <= ?")
                time_params.extend([win_min_ts, win_max_ts])
            elif start_s is not None or end_s is not None:
                p_div = _detect_ts_unit_div(p_min, p_max)
                p_wmin = p_min + int((start_s or 0.0) * p_div)
                p_wmax = p_min + int(end_s * p_div) if end_s is not None else p_max
                if p_wmax > p_wmin:
                    time_where.append(f"ps.{_q(ps_ts)} >= ? AND ps.{_q(ps_ts)} <= ?")
                    time_params.extend([p_wmin, p_wmax])

    weight_expr = f"SUM(COALESCE(ps.{_q(ps_weight)}, 1))" if ps_weight else "COUNT(*)"

    def _query_perf(tid_subset: list[int] | None) -> tuple[float, list[sqlite3.Row], list[str], list[Any]]:
        w_parts = [*base_where, *time_where]
        q_params = [*time_params]
        if tid_subset and ps_tid:
            ph = ",".join("?" for _ in tid_subset)
            w_parts.append(f"ps.{_q(ps_tid)} IN ({ph})")
            q_params.extend(tid_subset)
        w_clause = ("WHERE " + " AND ".join(w_parts)) if w_parts else ""
        tot_row = cur.execute(
            f"{leaf_cte} SELECT {weight_expr} FROM perf_sample ps {leaf_join} {w_clause}",
            q_params,
        ).fetchone()
        tot_w = float(tot_row[0] or 0.0) if tot_row else 0.0
        if tot_w <= 0:
            return 0.0, [], w_parts, q_params
        rows_p = cur.execute(
            f"""
            {leaf_cte}
            SELECT {sym_expr} AS sym, {file_expr} AS fpath,
                   COUNT(*) AS raw_cnt, {weight_expr} AS weight_cnt,
                   MIN(ps.{_q(ps_cid)}) AS sample_cid
            FROM perf_sample ps
            {leaf_join}
            {dd_join}
            {pf_join}
            {w_clause}
            GROUP BY sym, fpath
            ORDER BY weight_cnt DESC
            LIMIT 15
            """,
            q_params,
        ).fetchall()
        return tot_w, rows_p, w_parts, q_params

    total_perf_w = 0.0
    p_rows: list[sqlite3.Row] = []
    used_w_parts: list[str] = []
    used_q_params: list[Any] = []

    if ps_tid and focus_threads:
        if process_filter:
            filt_tids = [th["tid"] for th in focus_threads]
            total_perf_w, p_rows, used_w_parts, used_q_params = _query_perf(filt_tids)
            if total_perf_w > 0:
                perf_scope_kind = "filtered_threads"
                perf_scope = f"过滤进程「{process_filter}」Top {len(filt_tids)} 线程"
        else:
            top_th = focus_threads[0]
            total_perf_w, p_rows, used_w_parts, used_q_params = _query_perf([top_th["tid"]])
            if total_perf_w > 0:
                perf_scope_kind = "top_thread"
                perf_scope = f"头号线程 {top_th['process_name']}/{top_th['thread_name']} (TID={top_th['tid']})"
            else:
                same_proc_tids = [
                    t["tid"] for t in top_threads if t["process_name"] == top_th["process_name"]
                ]
                if len(same_proc_tids) > 1:
                    total_perf_w, p_rows, used_w_parts, used_q_params = _query_perf(same_proc_tids)
                    if total_perf_w > 0:
                        perf_scope_kind = "top_process"
                        perf_scope = f"头号进程 {top_th['process_name']}（Top 活跃线程）"

    if total_perf_w <= 0:
        total_perf_w, p_rows, used_w_parts, used_q_params = _query_perf(None)
        if total_perf_w > 0:
            perf_scope_kind = "all_device"
            perf_scope = "全机汇总（未命中头号线程 TID）"

    if total_perf_w <= 0 or not p_rows:
        return top_perf_symbols, perf_scope, perf_scope_kind

    wl = rules.get("whitelists") or {}
    sys_lib_prefixes = tuple(str(x).lower() for x in (wl.get("hiperf_system_lib_prefixes") or ()))
    generic_syms = tuple(str(x).lower() for x in (wl.get("hiperf_generic_symbols") or ()))
    root_stop_syms = ("_start", "__libc_start_main", "__libc_init", "start_thread", "clone")

    def _unwind_for_symbol(sym_name: str, file_name: str, fallback_cid: int) -> tuple[str | None, str | None, str | None]:
        """找出该叶函数权重最高的 callchain_id，沿栈向上回溯 3~5 层定位首个业务层调用者。"""
        cid_to_use = fallback_cid
        try:
            w_clause = ("WHERE " + " AND ".join(used_w_parts)) if used_w_parts else ""
            # 找该 (sym, fpath) 下权重最大的 callchain_id
            top_cc = cur.execute(
                f"""
                {leaf_cte}
                SELECT ps.{_q(ps_cid)} AS cid, {weight_expr} AS w
                FROM perf_sample ps
                {leaf_join}
                {dd_join}
                {pf_join}
                {w_clause}
                GROUP BY ps.{_q(ps_cid)}, {sym_expr}, {file_expr}
                HAVING {sym_expr} = ? AND {file_expr} = ?
                ORDER BY w DESC
                LIMIT 1
                """,
                [*used_q_params, sym_name, file_name],
            ).fetchone()
            if top_cc and top_cc["cid"] is not None:
                cid_to_use = int(top_cc["cid"])
        except sqlite3.Error:
            pass

        order_dir = "ASC" if leaf_mode == "zero" else "DESC"
        try:
            frames = cur.execute(
                f"""
                SELECT pc.{_q(pc_depth)} AS dp, {sym_expr} AS sym, {file_expr} AS fpath
                FROM perf_callchain pc
                {dd_join}
                {pf_join}
                WHERE pc.{_q(pc_cid)} = ?
                ORDER BY pc.{_q(pc_depth)} {order_dir}
                LIMIT 16
                """,
                (cid_to_use,),
            ).fetchall()
        except sqlite3.Error:
            return None, None, None

        if len(frames) <= 1:
            return None, None, None

        biz_sym: str | None = None
        biz_file: str | None = None
        chain_syms: list[str] = []
        for idx, fr in enumerate(frames):
            fs = str(fr["sym"] or "")
            ff = str(fr["fpath"] or "")
            if idx < 5:
                chain_syms.append(fs)
            if idx > 0 and biz_sym is None:
                if any(rs == fs.lower() for rs in root_stop_syms):
                    break
                if not _is_generic_or_system_frame(fs, ff, sys_lib_prefixes, generic_syms):
                    biz_sym = fs
                    biz_file = ff
                    if idx >= 5:
                        chain_syms.append(fs)
                    break

        # 展示顺序：业务调用者 -> ... -> 叶函数（符合工程师阅读调用方向）
        caller_chain = " → ".join(reversed(chain_syms)) if len(chain_syms) >= 2 else None
        return caller_chain, biz_sym, biz_file

    for idx, x in enumerate(p_rows):
        sym = str(x["sym"])
        fpath = str(x["fpath"])
        is_sys_leaf = _is_generic_or_system_frame(sym, fpath, sys_lib_prefixes, generic_syms)
        caller_chain: str | None = None
        biz_caller: str | None = None
        biz_file: str | None = None
        if idx < 8:
            caller_chain, biz_caller, biz_file = _unwind_for_symbol(sym, fpath, int(x["sample_cid"]))
        top_perf_symbols.append(
            {
                "symbol": sym,
                "file_path": fpath,
                "samples": int(x["raw_cnt"]),
                "event_count": int(round(float(x["weight_cnt"] or 0.0))),
                "share_pct": round(float(x["weight_cnt"] or 0.0) * 100.0 / total_perf_w, 1),
                "is_system_leaf": is_sys_leaf,
                "business_caller": biz_caller if is_sys_leaf else None,
                "business_file": biz_file if is_sys_leaf else None,
                "caller_chain": caller_chain,
            }
        )

    return top_perf_symbols, perf_scope, perf_scope_kind


def extract_wakers(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    thread_tbl: str,
    t_id: str,
    t_tid_expr: str,
    t_name_expr: str,
    proc_name_expr: str,
    join_proc_sql: str,
    focus_threads: list[dict[str, Any]],
    win_min_ts: int,
    win_max_ts: int,
    avail_capabilities: list[str],
    missing_tables: list[str],
) -> dict[str, list[dict[str, Any]]]:
    """三级兜底提取唤醒链：instant -> thread_state.wakeup_from -> raw (+ args)。"""
    top_wakers_by_tid: dict[str, list[dict[str, Any]]] = {}
    waker_sources_seen: list[str] = []

    if not focus_threads:
        return top_wakers_by_tid

    # 1. instant 表
    if "instant" in tables:
        in_cols = _table_columns(cur, "instant")
        in_name = _pick_col(in_cols, "name")
        in_ref = _pick_col(in_cols, "ref")
        in_wfrom = _pick_col(in_cols, "wakeup_from")
        in_ts = _pick_col(in_cols, "ts")
        if all([in_name, in_ref, in_wfrom, in_ts]):
            waker_sources_seen.append("wakeup_instant")
            for th in focus_threads:
                w_rows = cur.execute(
                    f"""
                    SELECT
                        {proc_name_expr} AS waker_proc,
                        {t_name_expr} AS waker_thread,
                        {t_tid_expr} AS waker_tid,
                        COUNT(*) AS cnt
                    FROM instant i
                    LEFT JOIN {_q(thread_tbl)} t ON i.{_q(in_wfrom)} = t.{_q(t_id)}
                    {join_proc_sql}
                    WHERE i.{_q(in_name)} IN ('sched_waking', 'sched_wakeup')
                      AND i.{_q(in_ref)} = ?
                      AND i.{_q(in_ts)} >= ? AND i.{_q(in_ts)} <= ?
                    GROUP BY waker_proc, waker_thread, waker_tid
                    ORDER BY cnt DESC
                    LIMIT 10
                    """,
                    (th["itid"], win_min_ts, win_max_ts),
                ).fetchall()
                if w_rows:
                    top_wakers_by_tid[str(th["tid"])] = [
                        {
                            "waker_process": str(x["waker_proc"]),
                            "waker_thread": str(x["waker_thread"]),
                            "waker_tid": int(x["waker_tid"]),
                            "wakeup_count": int(x["cnt"]),
                        }
                        for x in w_rows
                    ]

    # 2. thread_state.wakeup_from 兜底
    if not top_wakers_by_tid and "thread_state" in tables:
        ts_cols = _table_columns(cur, "thread_state")
        ts_itid = _pick_col(ts_cols, "itid", "utid")
        ts_wfrom = _pick_col(ts_cols, "wakeup_from", "waker_id")
        ts_ts = _pick_col(ts_cols, "ts")
        if all([ts_itid, ts_wfrom, ts_ts]):
            waker_sources_seen.append("wakeup_thread_state")
            for th in focus_threads:
                w_rows = cur.execute(
                    f"""
                    SELECT
                        {proc_name_expr} AS waker_proc,
                        {t_name_expr} AS waker_thread,
                        {t_tid_expr} AS waker_tid,
                        COUNT(*) AS cnt
                    FROM thread_state s_w
                    LEFT JOIN {_q(thread_tbl)} t ON s_w.{_q(ts_wfrom)} = t.{_q(t_id)}
                    {join_proc_sql}
                    WHERE s_w.{_q(ts_itid)} = ?
                      AND s_w.{_q(ts_wfrom)} IS NOT NULL AND s_w.{_q(ts_wfrom)} > 0
                      AND s_w.{_q(ts_ts)} >= ? AND s_w.{_q(ts_ts)} <= ?
                    GROUP BY waker_proc, waker_thread, waker_tid
                    ORDER BY cnt DESC
                    LIMIT 10
                    """,
                    (th["itid"], win_min_ts, win_max_ts),
                ).fetchall()
                if w_rows:
                    top_wakers_by_tid[str(th["tid"])] = [
                        {
                            "waker_process": str(x["waker_proc"]),
                            "waker_thread": str(x["waker_thread"]),
                            "waker_tid": int(x["waker_tid"]),
                            "wakeup_count": int(x["cnt"]),
                        }
                        for x in w_rows
                    ]

    # 3. raw (+ args) 兜底
    if not top_wakers_by_tid and "raw" in tables:
        raw_cols = _table_columns(cur, "raw")
        r_name = _pick_col(raw_cols, "name")
        r_ts = _pick_col(raw_cols, "ts")
        r_itid = _pick_col(raw_cols, "itid", "utid")
        r_ref = _pick_col(raw_cols, "ref")
        r_argset = _pick_col(raw_cols, "arg_setid", "argset", "arg_set_id")
        if r_name and r_ts and r_itid and r_ref:
            waker_sources_seen.append("wakeup_raw")
            for th in focus_threads:
                w_rows = cur.execute(
                    f"""
                    SELECT
                        {proc_name_expr} AS waker_proc,
                        {t_name_expr} AS waker_thread,
                        {t_tid_expr} AS waker_tid,
                        COUNT(*) AS cnt
                    FROM raw r
                    LEFT JOIN {_q(thread_tbl)} t ON r.{_q(r_itid)} = t.{_q(t_id)}
                    {join_proc_sql}
                    WHERE r.{_q(r_name)} IN ('sched_waking', 'sched_wakeup')
                      AND r.{_q(r_ref)} = ?
                      AND r.{_q(r_ts)} >= ? AND r.{_q(r_ts)} <= ?
                    GROUP BY waker_proc, waker_thread, waker_tid
                    ORDER BY cnt DESC
                    LIMIT 10
                    """,
                    (th["itid"], win_min_ts, win_max_ts),
                ).fetchall()
                if w_rows:
                    top_wakers_by_tid[str(th["tid"])] = [
                        {
                            "waker_process": str(x["waker_proc"]),
                            "waker_thread": str(x["waker_thread"]),
                            "waker_tid": int(x["waker_tid"]),
                            "wakeup_count": int(x["cnt"]),
                        }
                        for x in w_rows
                    ]
        if not top_wakers_by_tid and r_name and r_ts and r_itid and r_argset and "args" in tables:
            a_cols = _table_columns(cur, "args")
            a_set = _pick_col(a_cols, "argset", "arg_set_id", "arg_setid")
            a_key = _pick_col(a_cols, "key")
            a_int = _pick_col(a_cols, "int_value", "value")
            if a_set and a_key and a_int:
                waker_sources_seen.append("wakeup_raw")
                for th in focus_threads:
                    w_rows = cur.execute(
                        f"""
                        SELECT
                            {proc_name_expr} AS waker_proc,
                            {t_name_expr} AS waker_thread,
                            {t_tid_expr} AS waker_tid,
                            COUNT(*) AS cnt
                        FROM raw r
                        JOIN args a ON r.{_q(r_argset)} = a.{_q(a_set)}
                        LEFT JOIN {_q(thread_tbl)} t ON r.{_q(r_itid)} = t.{_q(t_id)}
                        {join_proc_sql}
                        WHERE r.{_q(r_name)} IN ('sched_waking', 'sched_wakeup')
                          AND a.{_q(a_key)} IN ('pid', 'tid')
                          AND a.{_q(a_int)} = ?
                          AND r.{_q(r_ts)} >= ? AND r.{_q(r_ts)} <= ?
                        GROUP BY waker_proc, waker_thread, waker_tid
                        ORDER BY cnt DESC
                        LIMIT 10
                        """,
                        (th["tid"], win_min_ts, win_max_ts),
                    ).fetchall()
                    if w_rows:
                        top_wakers_by_tid[str(th["tid"])] = [
                            {
                                "waker_process": str(x["waker_proc"]),
                                "waker_thread": str(x["waker_thread"]),
                                "waker_tid": int(x["waker_tid"]),
                                "wakeup_count": int(x["cnt"]),
                            }
                            for x in w_rows
                        ]

    if waker_sources_seen:
        avail_capabilities.append(waker_sources_seen[-1])
    else:
        missing_tables.append("wakeup(instant/thread_state/raw)")

    return top_wakers_by_tid


def extract_binder_pairs(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    proc_tbl: str | None,
    thread_tbl: str,
    p_pid: str | None,
    p_name: str | None,
    t_id: str,
    t_ipid: str | None,
    p_id: str | None,
    slice_tbl: str | None,
    sl_meta: dict[str, Any],
    win_min_ts: int,
    win_max_ts: int,
    ms_div: float,
    focus_threads: list[dict[str, Any]],
    top_wakers_by_tid: dict[str, list[dict[str, Any]]],
    avail_capabilities: list[str],
) -> list[dict[str, Any]]:
    """提取 Binder 跨进程 发起方 -> 服务端 调用对（binder_transaction -> callstack+args -> Waker推断）。"""
    pairs: list[dict[str, Any]] = []

    # 1. 专用 binder_transaction 表
    if "binder_transaction" in tables:
        b_cols = _table_columns(cur, "binder_transaction")
        b_ts = _pick_col(b_cols, "ts")
        b_dur = _pick_col(b_cols, "dur")
        b_spid = _pick_col(b_cols, "sending_pid", "client_pid", "src_pid")
        b_rpid = _pick_col(b_cols, "receiving_pid", "server_pid", "dest_pid", "dst_pid")
        b_code = _pick_col(b_cols, "code")
        if b_ts and b_spid and b_rpid:
            try:
                p_join_s = f"LEFT JOIN {_q(proc_tbl)} ps ON b.{_q(b_spid)} = ps.{_q(p_pid)}" if (proc_tbl and p_pid) else ""
                p_join_r = f"LEFT JOIN {_q(proc_tbl)} pr ON b.{_q(b_rpid)} = pr.{_q(p_pid)}" if (proc_tbl and p_pid) else ""
                sname_e = f"COALESCE(ps.{_q(p_name)}, 'pid-' || b.{_q(b_spid)})" if (proc_tbl and p_name) else f"'pid-' || b.{_q(b_spid)}"
                rname_e = f"COALESCE(pr.{_q(p_name)}, 'pid-' || b.{_q(b_rpid)})" if (proc_tbl and p_name) else f"'pid-' || b.{_q(b_rpid)}"
                dur_e = f"SUM(COALESCE(b.{_q(b_dur)}, 0))" if b_dur else "0"
                max_e = f"MAX(COALESCE(b.{_q(b_dur)}, 0))" if b_dur else "0"
                code_e = f"COALESCE(CAST(b.{_q(b_code)} AS TEXT), '')" if b_code else "''"
                rows = cur.execute(
                    f"""
                    SELECT {sname_e} AS client_proc, {rname_e} AS server_proc,
                           COUNT(*) AS cnt, {dur_e} AS tot_raw, {max_e} AS max_raw,
                           MAX({code_e}) AS top_code
                    FROM binder_transaction b
                    {p_join_s}
                    {p_join_r}
                    WHERE b.{_q(b_ts)} >= ? AND b.{_q(b_ts)} <= ?
                    GROUP BY client_proc, server_proc
                    ORDER BY cnt DESC, tot_raw DESC
                    LIMIT 10
                    """,
                    (win_min_ts, win_max_ts),
                ).fetchall()
                for r in rows:
                    pairs.append(
                        {
                            "client_process": str(r["client_proc"]),
                            "server_process": str(r["server_proc"]),
                            "count": int(r["cnt"]),
                            "total_ms": round(float(r["tot_raw"] or 0.0) / ms_div, 2),
                            "max_ms": round(float(r["max_raw"] or 0.0) / ms_div, 2),
                            "source": "binder_transaction",
                        }
                    )
                if pairs:
                    avail_capabilities.append("binder_pairs")
                    return pairs
            except sqlite3.Error:
                pass

    # 2. callstack/slice + args 中的 binder transaction 目的进程
    if slice_tbl and sl_meta.get("ready") and sl_meta.get("argset") and "args" in tables:
        a_cols = _table_columns(cur, "args")
        a_set = _pick_col(a_cols, "argset", "arg_set_id", "arg_setid")
        a_key = _pick_col(a_cols, "key")
        a_str = _pick_col(a_cols, "str_value", "value")
        a_int = _pick_col(a_cols, "int_value", "value")
        if a_set and a_key and (a_str or a_int):
            try:
                sl_name = sl_meta["name"]
                sl_dur = sl_meta["dur"]
                sl_ts = sl_meta["ts"]
                id_col = sl_meta["id_match_col"]
                join_track = sl_meta["join_track"]
                arg_col = sl_meta["argset"]
                join_p = (
                    f"LEFT JOIN {_q(proc_tbl)} p ON t.{_q(t_ipid)} = p.{_q(p_id)}"
                    if (proc_tbl and t_ipid and p_id)
                    else ""
                )
                client_e = f"COALESCE(p.{_q(p_name)}, '(unknown)')" if (proc_tbl and p_name) else "'(unknown)'"
                dest_e = (
                    f"COALESCE(NULLIF(CAST(a.{_q(a_str)} AS TEXT), ''), CAST(a.{_q(a_int)} AS TEXT))"
                    if (a_str and a_int)
                    else f"CAST(a.{_q(a_str or a_int)} AS TEXT)"
                )
                clip_sl = f"MAX(0, MIN(c.{_q(sl_ts)} + c.{_q(sl_dur)}, ?) - MAX(c.{_q(sl_ts)}, ?))"
                rows = cur.execute(
                    f"""
                    SELECT {client_e} AS client_proc, {dest_e} AS raw_dest,
                           COUNT(*) AS cnt, SUM({clip_sl}) AS tot_raw, MAX({clip_sl}) AS max_raw
                    FROM {_q(slice_tbl)} c
                    {join_track}
                    JOIN {_q(thread_tbl)} t ON {id_col} = t.{_q(t_id)}
                    {join_p}
                    JOIN args a ON c.{_q(arg_col)} = a.{_q(a_set)}
                    WHERE (LOWER(c.{_q(sl_name)}) LIKE '%binder transaction%' OR LOWER(c.{_q(sl_name)}) LIKE '%ipc%send%')
                      AND LOWER(a.{_q(a_key)}) IN ('destination process', 'dest_process', 'dest_pid', 'to_pid', 'target_pid', 'server_process')
                      AND c.{_q(sl_dur)} >= 0 AND (c.{_q(sl_ts)} + c.{_q(sl_dur)}) > ? AND c.{_q(sl_ts)} < ?
                    GROUP BY client_proc, raw_dest
                    ORDER BY cnt DESC, tot_raw DESC
                    LIMIT 10
                    """,
                    (win_max_ts, win_min_ts, win_max_ts, win_min_ts, win_min_ts, win_max_ts),
                ).fetchall()
                pid_map: dict[str, str] = {}
                if rows and proc_tbl and p_pid and p_name:
                    for pr in cur.execute(f"SELECT {_q(p_pid)}, {_q(p_name)} FROM {_q(proc_tbl)}").fetchall():
                        if pr[0] is not None and pr[1]:
                            pid_map[str(pr[0])] = str(pr[1])
                for r in rows:
                    dest_val = str(r["raw_dest"] or "(unknown)")
                    server_name = pid_map.get(dest_val, dest_val)
                    pairs.append(
                        {
                            "client_process": str(r["client_proc"]),
                            "server_process": server_name,
                            "count": int(r["cnt"]),
                            "total_ms": round(float(r["tot_raw"] or 0.0) / ms_div, 2),
                            "max_ms": round(float(r["max_raw"] or 0.0) / ms_div, 2),
                            "source": "callstack_args",
                        }
                    )
                if pairs:
                    avail_capabilities.append("binder_pairs")
                    return pairs
            except sqlite3.Error:
                pass

    # 3. 兜底：若聚焦线程本身是 Binder/OS_IPC 线程且存在跨进程 Waker，推断上游发起方 -> 服务端
    for th in focus_threads:
        tlow = str(th.get("thread_name") or "").lower()
        if any(k in tlow for k in ("binder", "os_ipc", "ipc_")):
            wakers = top_wakers_by_tid.get(str(th["tid"])) or []
            for w in wakers[:3]:
                wp = str(w.get("waker_process") or "")
                sp = str(th.get("process_name") or "")
                if wp and sp and wp != sp and "kernel" not in wp.lower() and "unknown" not in wp.lower():
                    pairs.append(
                        {
                            "client_process": wp,
                            "server_process": sp,
                            "count": int(w.get("wakeup_count") or 0),
                            "total_ms": float(th.get("running_ms") or 0.0),
                            "max_ms": float(th.get("max_slice_ms") or 0.0),
                            "source": "waker_ipc_inferred",
                        }
                    )
    if pairs:
        avail_capabilities.append("binder_pairs")
    return pairs[:10]
