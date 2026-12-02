#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""深度功耗与调度归因扩展模块（参考 Perfetto Wattson / ARM LISA / SmartPerf）：
1. 核簇休眠阻断元凶（Last-Man-Standing / Cluster Wake Holder）：找出独自撑着大核簇下不了电的线程；
2. 跨核簇频繁迁移检测（Cross-Tier CPU Migration）：抓出在大小核间反复横跳、掉缓存又拉高功耗的线程；
3. 温控降频/锁低频检测（Thermal Throttling）：识别“高负载却被压在低频运行”的发热降频现象；
4. 供电域深睡（psci_domain_idle）与持锁（wakelock / runninglock）自动探表解析。
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any

from .sqlite_utils import _pick_col, _q, _table_columns


def _analyze_cluster_last_man_standing(
    cur: sqlite3.Cursor,
    *,
    sched_tbl: str,
    s_itid: str,
    s_cpu: str,
    s_ts: str,
    s_dur: str,
    thread_tbl: str,
    t_id: str,
    t_tid_expr: str,
    t_name_expr: str,
    proc_name_expr: str,
    join_proc_sql: str,
    where_sql: str,
    params: list[Any],
    win_min_ts: int,
    win_max_ts: int,
    window_span_raw: float,
    ms_div: float,
    cpu_tiers: dict[int, str],
) -> dict[str, Any]:
    """扫描线统计各核簇总活跃占比，并定位独自拖着大核/中核簇无法进深睡的线程（Last-Man-Standing）。"""
    tier_cpus: dict[str, list[int]] = defaultdict(list)
    for cid, tier in cpu_tiers.items():
        tier_cpus[tier].append(cid)

    target_tiers = [t for t in ("大核", "中核") if tier_cpus.get(t)]
    if not target_tiers:
        return {}

    focus_cpus = [cid for t in target_tiers for cid in tier_cpus[t]]
    ph = ",".join("?" for _ in focus_cpus)
    rows = cur.execute(
        f"""
        SELECT
            s.{_q(s_cpu)} AS cpu,
            s.{_q(s_itid)} AS itid,
            MAX(s.{_q(s_ts)}, ?) AS cs,
            MIN(s.{_q(s_ts)} + s.{_q(s_dur)}, ?) AS ce,
            {t_tid_expr} AS tid,
            {t_name_expr} AS thread_name,
            {proc_name_expr} AS proc_name
        FROM {_q(sched_tbl)} s
        JOIN {_q(thread_tbl)} t ON s.{_q(s_itid)} = t.{_q(t_id)}
        {join_proc_sql}
        WHERE {where_sql} AND s.{_q(s_cpu)} IN ({ph})
        """,
        [win_min_ts, win_max_ts, *params, *focus_cpus],
    ).fetchall()

    if not rows:
        return {}

    # 按核簇分桶做扫描线事件：(ts, delta, itid)
    events_by_tier: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    meta_by_itid: dict[int, tuple[str, str, int]] = {}
    for r in rows:
        cs = int(r["cs"])
        ce = int(r["ce"])
        if ce <= cs:
            continue
        cid = int(r["cpu"])
        tier = cpu_tiers.get(cid, "")
        if tier not in target_tiers:
            continue
        itid = int(r["itid"])
        if itid not in meta_by_itid:
            meta_by_itid[itid] = (str(r["proc_name"]), str(r["thread_name"]), int(r["tid"]))
        events_by_tier[tier].append((cs, 1, itid))
        events_by_tier[tier].append((ce, -1, itid))

    clusters_summary: list[dict[str, Any]] = []
    big_sole_holders: list[dict[str, Any]] = []

    for tier in target_tiers:
        evs = events_by_tier.get(tier) or []
        if not evs:
            continue
        # 同一时刻先处理结束(-1)再处理开始(+1)，避免虚假双线程重叠
        evs.sort(key=lambda x: (x[0], x[1]))
        active_counts: dict[int, int] = defaultdict(int)
        active_total_raw = 0.0
        sole_raw_by_itid: dict[int, float] = defaultdict(float)
        prev_ts = evs[0][0]
        i = 0
        n = len(evs)
        while i < n:
            cur_ts = evs[i][0]
            dt = cur_ts - prev_ts
            if dt > 0 and active_counts:
                active_total_raw += dt
                if len(active_counts) == 1:
                    only_itid = next(iter(active_counts.keys()))
                    sole_raw_by_itid[only_itid] += dt
            while i < n and evs[i][0] == cur_ts:
                _, delta, itid = evs[i]
                if delta > 0:
                    active_counts[itid] += 1
                else:
                    if active_counts[itid] <= 1:
                        active_counts.pop(itid, None)
                    else:
                        active_counts[itid] -= 1
                i += 1
            prev_ts = cur_ts

        active_ms = round(active_total_raw / ms_div, 1)
        active_pct = round(active_total_raw * 100.0 / max(window_span_raw, 1.0), 1)
        holders = []
        for itid, s_raw in sorted(sole_raw_by_itid.items(), key=lambda kv: -kv[1])[:8]:
            pname, tname, tid_v = meta_by_itid.get(itid, ("(unknown)", "(unknown)", -1))
            s_ms = round(s_raw / ms_div, 1)
            if s_ms <= 0:
                continue
            holders.append(
                {
                    "tier": tier,
                    "process_name": pname,
                    "thread_name": tname,
                    "tid": tid_v,
                    "sole_holder_ms": s_ms,
                    "sole_share_of_cluster_pct": round(s_raw * 100.0 / max(active_total_raw, 1.0), 1),
                    "sole_pct_of_window": round(s_raw * 100.0 / max(window_span_raw, 1.0), 1),
                }
            )
        clusters_summary.append(
            {
                "tier": tier,
                "cpus": sorted(tier_cpus[tier]),
                "cluster_active_ms": active_ms,
                "cluster_active_pct": active_pct,
                "top_sole_holders": holders[:5],
            }
        )
        if tier == "大核":
            big_sole_holders = holders

    if not clusters_summary:
        return {}

    primary_holders = big_sole_holders or (clusters_summary[0]["top_sole_holders"] if clusters_summary else [])
    big_cluster = next((c for c in clusters_summary if c["tier"] == "大核"), None)
    cluster_wake_blocked = bool(
        big_cluster is not None
        and big_cluster["cluster_active_pct"] >= 30.0
        and primary_holders
        and primary_holders[0]["sole_share_of_cluster_pct"] >= 25.0
    )
    return {
        "clusters": clusters_summary,
        "top_big_cluster_sole_holders": primary_holders[:8],
        "big_cluster_wake_blocked": cluster_wake_blocked,
    }


def _analyze_cpu_migrations(
    cur: sqlite3.Cursor,
    *,
    sched_tbl: str,
    s_itid: str,
    s_cpu: str,
    s_ts: str,
    s_dur: str,
    cand_threads: list[dict[str, Any]],
    win_min_ts: int,
    win_max_ts: int,
    window_duration_sec: float,
    cpu_tiers: dict[int, str],
) -> dict[str, Any]:
    """统计 Top 候选线程的核间迁移与跨核簇（大↔中↔小）频繁跳核情况。"""
    if not cand_threads or len(set(cpu_tiers.values())) <= 1:
        return {}

    meta_by_itid = {int(t["itid"]): t for t in cand_threads[:30] if t.get("itid") is not None}
    if not meta_by_itid:
        return {}

    ph = ",".join("?" for _ in meta_by_itid)
    rows = cur.execute(
        f"""
        SELECT s.{_q(s_itid)} AS itid, s.{_q(s_cpu)} AS cpu
        FROM {_q(sched_tbl)} s
        WHERE s.{_q(s_itid)} IN ({ph}) AND s.{_q(s_dur)} > 0
          AND (s.{_q(s_ts)} + s.{_q(s_dur)}) > ? AND s.{_q(s_ts)} < ?
        ORDER BY s.{_q(s_itid)}, s.{_q(s_ts)}
        """,
        [*meta_by_itid.keys(), win_min_ts, win_max_ts],
    ).fetchall()

    if not rows:
        return {}

    prev_cpu: dict[int, int] = {}
    tot_mig: dict[int, int] = defaultdict(int)
    cross_mig: dict[int, int] = defaultdict(int)
    big_to_small: dict[int, int] = defaultdict(int)

    for r in rows:
        itid = int(r["itid"])
        cid = int(r["cpu"])
        if itid in prev_cpu and prev_cpu[itid] != cid:
            tot_mig[itid] += 1
            t_prev = cpu_tiers.get(prev_cpu[itid], "中核")
            t_cur = cpu_tiers.get(cid, "中核")
            if t_prev != t_cur:
                cross_mig[itid] += 1
                if (t_prev == "大核" and t_cur == "小核") or (t_prev == "小核" and t_cur == "大核"):
                    big_to_small[itid] += 1
        prev_cpu[itid] = cid

    dur_s = max(window_duration_sec, 0.1)
    items: list[dict[str, Any]] = []
    for itid, cm in sorted(cross_mig.items(), key=lambda kv: (-kv[1], -tot_mig.get(kv[0], 0)))[:10]:
        if cm <= 0:
            continue
        tm = meta_by_itid[itid]
        rate = round(cm / dur_s, 1)
        items.append(
            {
                "process_name": str(tm.get("process_name") or "(unknown)"),
                "thread_name": str(tm.get("thread_name") or "(unknown)"),
                "tid": int(tm.get("tid") or -1),
                "total_migrations": int(tot_mig.get(itid, 0)),
                "cross_tier_migrations": int(cm),
                "big_small_jumps": int(big_to_small.get(itid, 0)),
                "cross_tier_per_sec": rate,
            }
        )

    total_cross = sum(cross_mig.values())
    top_rate = items[0]["cross_tier_per_sec"] if items else 0.0
    suspected = bool(items and (items[0]["cross_tier_migrations"] >= 20 and top_rate >= 5.0))
    return {
        "total_cross_tier_migrations": int(total_cross),
        "frequent_migration_suspected": suspected,
        "top_migrating_threads": items,
    }


def _detect_thermal_throttling(
    *,
    cpu_summary: list[dict[str, Any]],
    power_counter_analysis: dict[str, Any],
) -> dict[str, Any]:
    """检测温控限频/锁低频：大/中核负载高但均频长期被压在自身最高频的 65% 以下，或伴随高温。"""
    if not cpu_summary:
        return {}

    max_temp_c: float | None = None
    temp_counter_name: str | None = None
    for c in power_counter_analysis.get("counters") or []:
        if c.get("category") == "温度/温控":
            val = float(c.get("max_val") or 0.0)
            # 常见内核温度单位可能是毫摄氏度 (如 45000 = 45℃) 或 0.1℃ (450 = 45℃)
            if val > 1000.0:
                val = val / 1000.0
            elif val > 150.0:
                val = val / 10.0
            if 15.0 <= val <= 120.0 and (max_temp_c is None or val > max_temp_c):
                max_temp_c = round(val, 1)
                temp_counter_name = str(c.get("name") or "")

    throttled_cpus: list[dict[str, Any]] = []
    for c in cpu_summary:
        tier = str(c.get("tier") or "")
        if tier not in ("大核", "中核"):
            continue
        util = float(c.get("util_pct") or 0.0)
        avg_mhz = c.get("avg_mhz")
        max_mhz = c.get("max_mhz")
        high_pct = float(c.get("high_freq_pct") or 0.0)
        if avg_mhz is None or max_mhz is None or float(max_mhz) <= 0:
            continue
        freq_ratio = float(avg_mhz) / float(max_mhz)
        if util >= 60.0 and freq_ratio <= 0.65 and high_pct < 15.0:
            throttled_cpus.append(
                {
                    "cpu": int(c["cpu"]),
                    "tier": tier,
                    "util_pct": util,
                    "avg_mhz": float(avg_mhz),
                    "max_mhz": float(max_mhz),
                    "freq_ratio_pct": round(freq_ratio * 100.0, 1),
                    "high_freq_pct": high_pct,
                }
            )

    high_temp = max_temp_c is not None and max_temp_c >= 42.0
    suspected = bool(throttled_cpus) or (
        high_temp and any(float(c.get("util_pct") or 0.0) >= 60.0 and float(c.get("high_freq_pct") or 0.0) < 25.0 for c in cpu_summary if c.get("tier") == "大核")
    )
    summary_note = ""
    if throttled_cpus:
        c0 = throttled_cpus[0]
        summary_note = (
            f"{c0['tier']} CPU{c0['cpu']} 负载达 {c0['util_pct']}%，但均频仅 {c0['avg_mhz']:.0f} MHz"
            f"（不足最高频 {c0['max_mhz']:.0f} MHz 的 {c0['freq_ratio_pct']}%），疑似触发温控限频"
            + (f"（最高温 {max_temp_c}℃）" if max_temp_c is not None else "")
        )
    elif high_temp:
        summary_note = f"检测到较高温度 {max_temp_c}℃（{temp_counter_name}），暂未见明显锁低频"

    return {
        "thermal_throttling_suspected": suspected,
        "max_temp_c": max_temp_c,
        "temp_counter_name": temp_counter_name,
        "throttled_cpus": throttled_cpus,
        "summary_note": summary_note,
    }


def _analyze_wakelocks_and_domain_idle(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    slice_tbl: str | None,
    sl_meta: dict[str, Any],
    win_min_ts: int,
    win_max_ts: int,
    ms_div: float,
) -> dict[str, Any]:
    """自动探表解析供电域深睡（psci_domain_idle / cluster_idle）与持锁（wakelock / runninglock）。"""
    wakelocks: list[dict[str, Any]] = []
    domain_idle_events: list[dict[str, Any]] = []

    # 1. 从 slice / callstack 提取 wakelock / runninglock / psci_domain_idle 打点
    if slice_tbl and sl_meta.get("ready"):
        sl_name = sl_meta["name"]
        sl_dur = sl_meta["dur"]
        sl_ts = sl_meta["ts"]
        clip_sl = f"MAX(0, MIN(c.{_q(sl_ts)} + c.{_q(sl_dur)}, ?) - MAX(c.{_q(sl_ts)}, ?))"
        try:
            wl_rows = cur.execute(
                f"""
                SELECT c.{_q(sl_name)} AS name, COUNT(*) AS cnt,
                       SUM({clip_sl}) AS tot_raw, MAX(c.{_q(sl_dur)}) AS max_raw
                FROM {_q(slice_tbl)} c
                WHERE (LOWER(c.{_q(sl_name)}) LIKE '%wakelock%'
                    OR LOWER(c.{_q(sl_name)}) LIKE '%wake_lock%'
                    OR LOWER(c.{_q(sl_name)}) LIKE '%runninglock%'
                    OR LOWER(c.{_q(sl_name)}) LIKE '%suspend_blocker%')
                  AND c.{_q(sl_dur)} > 0
                  AND (c.{_q(sl_ts)} + c.{_q(sl_dur)}) > ? AND c.{_q(sl_ts)} < ?
                GROUP BY c.{_q(sl_name)}
                ORDER BY tot_raw DESC
                LIMIT 10
                """,
                (win_max_ts, win_min_ts, win_min_ts, win_max_ts),
            ).fetchall()
            for r in wl_rows:
                wakelocks.append(
                    {
                        "name": str(r["name"]),
                        "count": int(r["cnt"] or 0),
                        "total_ms": round(float(r["tot_raw"] or 0.0) / ms_div, 1),
                        "max_ms": round(float(r["max_raw"] or 0.0) / ms_div, 1),
                        "source": slice_tbl,
                    }
                )
        except sqlite3.Error:
            pass

    # 2. 从 measure + measure_filter / sys_event_filter 探测 psci_domain_idle / cluster_idle / wakelock 计数
    if "measure" in tables:
        m_cols = _table_columns(cur, "measure")
        m_fid = _pick_col(m_cols, "filter_id")
        m_ts = _pick_col(m_cols, "ts")
        m_val = _pick_col(m_cols, "value")
        if all([m_fid, m_ts, m_val]):
            for ftbl in ("measure_filter", "sys_event_filter", "cpu_measure_filter"):
                if ftbl not in tables:
                    continue
                f_cols = _table_columns(cur, ftbl)
                f_id = _pick_col(f_cols, "id")
                f_name = _pick_col(f_cols, "name")
                if not (f_id and f_name):
                    continue
                try:
                    d_rows = cur.execute(
                        f"""
                        SELECT f.{_q(f_name)} AS name, COUNT(*) AS cnt,
                               MIN(m.{_q(m_val)}) AS mn, MAX(m.{_q(m_val)}) AS mx
                        FROM measure m
                        JOIN {_q(ftbl)} f ON m.{_q(m_fid)} = f.{_q(f_id)}
                        WHERE (LOWER(f.{_q(f_name)}) LIKE '%psci%'
                            OR LOWER(f.{_q(f_name)}) LIKE '%domain_idle%'
                            OR LOWER(f.{_q(f_name)}) LIKE '%cluster_idle%'
                            OR LOWER(f.{_q(f_name)}) LIKE '%wakelock%'
                            OR LOWER(f.{_q(f_name)}) LIKE '%runninglock%')
                          AND m.{_q(m_ts)} >= ? AND m.{_q(m_ts)} <= ?
                        GROUP BY f.{_q(f_name)}
                        ORDER BY cnt DESC
                        LIMIT 10
                        """,
                        (win_min_ts, win_max_ts),
                    ).fetchall()
                    for r in d_rows:
                        nm = str(r["name"])
                        nlow = nm.lower()
                        if "wakelock" in nlow or "runninglock" in nlow:
                            if not any(w["name"] == nm for w in wakelocks):
                                wakelocks.append(
                                    {
                                        "name": nm,
                                        "count": int(r["cnt"] or 0),
                                        "total_ms": None,
                                        "max_ms": None,
                                        "source": ftbl,
                                    }
                                )
                        else:
                            domain_idle_events.append(
                                {
                                    "name": nm,
                                    "samples": int(r["cnt"] or 0),
                                    "min_val": round(float(r["mn"] or 0.0), 2),
                                    "max_val": round(float(r["mx"] or 0.0), 2),
                                    "source": ftbl,
                                }
                            )
                except sqlite3.Error:
                    pass

    if not wakelocks and not domain_idle_events:
        return {}
    return {
        "wakelocks": wakelocks[:10],
        "domain_idle_events": domain_idle_events[:10],
    }


def analyze_power_insights(
    cur: sqlite3.Cursor,
    tables: set[str],
    *,
    sched_tbl: str,
    s_itid: str,
    s_cpu: str,
    s_ts: str,
    s_dur: str,
    thread_tbl: str,
    t_id: str,
    t_tid_expr: str,
    t_name_expr: str,
    proc_name_expr: str,
    join_proc_sql: str,
    where_sql: str,
    params: list[Any],
    win_min_ts: int,
    win_max_ts: int,
    window_span_raw: float,
    window_duration_sec: float,
    ms_div: float,
    cpu_tiers: dict[int, str],
    cpu_summary: list[dict[str, Any]],
    top_threads: list[dict[str, Any]],
    power_counter_analysis: dict[str, Any],
    slice_tbl: str | None,
    sl_meta: dict[str, Any],
    avail_capabilities: list[str],
) -> dict[str, Any]:
    """统一执行深度功耗归因扩展分析（核簇拖睡 + 跨核迁移 + 温控限频 + 供电域/持锁）。"""
    cluster_residency = _analyze_cluster_last_man_standing(
        cur,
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
        ms_div=ms_div,
        cpu_tiers=cpu_tiers,
    )
    if cluster_residency:
        avail_capabilities.append("cluster_residency")

    migrations = _analyze_cpu_migrations(
        cur,
        sched_tbl=sched_tbl,
        s_itid=s_itid,
        s_cpu=s_cpu,
        s_ts=s_ts,
        s_dur=s_dur,
        cand_threads=top_threads,
        win_min_ts=win_min_ts,
        win_max_ts=win_max_ts,
        window_duration_sec=window_duration_sec,
        cpu_tiers=cpu_tiers,
    )
    if migrations:
        avail_capabilities.append("cpu_migration")

    thermal_throttling = _detect_thermal_throttling(
        cpu_summary=cpu_summary,
        power_counter_analysis=power_counter_analysis,
    )
    if thermal_throttling and (
        thermal_throttling.get("thermal_throttling_suspected") or thermal_throttling.get("max_temp_c") is not None
    ):
        avail_capabilities.append("thermal_throttling")

    wakelock_domain = _analyze_wakelocks_and_domain_idle(
        cur,
        tables,
        slice_tbl=slice_tbl,
        sl_meta=sl_meta,
        win_min_ts=win_min_ts,
        win_max_ts=win_max_ts,
        ms_div=ms_div,
    )
    if wakelock_domain:
        avail_capabilities.append("wakelock_domain_idle")

    out: dict[str, Any] = {}
    if cluster_residency:
        out["cluster_residency"] = cluster_residency
    if migrations:
        out["cpu_migration"] = migrations
    if thermal_throttling and (
        thermal_throttling.get("thermal_throttling_suspected")
        or thermal_throttling.get("throttled_cpus")
        or thermal_throttling.get("max_temp_c") is not None
    ):
        out["thermal_throttling"] = thermal_throttling
    if wakelock_domain:
        out["wakelock_domain_idle"] = wakelock_domain
    return out
