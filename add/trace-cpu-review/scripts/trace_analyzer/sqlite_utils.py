from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _normalize_thread_name(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return "unnamed"
    s = re.sub(r"Binder:\d+_[0-9A-Fa-f]+", "Binder", s)
    s = re.sub(r"OS_IPC_\d+_\d+", "OS_IPC", s)
    s = re.sub(r"pool-\d+-thread-\d+", "pool-thread", s, flags=re.IGNORECASE)
    s = re.sub(r"AsyncTask\s*#\d+", "AsyncTask", s, flags=re.IGNORECASE)
    s = re.sub(r"[-_#]\d+$", "", s)
    return s or name


def _is_text_file(path: Path) -> bool:
    try:
        chunk = path.read_bytes()[:4096]
        if not chunk or b"\x00" in chunk:
            return False
        chunk.decode("utf-8", errors="strict")
        return True
    except Exception:
        return False


def _find_trace_streamer(explicit: str | None) -> str | None:
    candidates = [
        explicit,
        os.environ.get("TRACE_STREAMER_BIN"),
        shutil.which("trace_streamer"),
        shutil.which("trace_streamer_windows.exe"),
        shutil.which("trace_streamer.exe"),
    ]
    for c in candidates:
        if c and Path(c).exists():
            return str(Path(c).resolve())
    return None


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve().as_posix()
    try:
        conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        conn = sqlite3.connect(f"file:{resolved}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _detect_ts_unit_div(
    raw_min_ts: int,
    raw_max_ts: int,
    avg_dur: float | None = None,
    max_dur: float | None = None,
) -> float:
    """安全探测时间戳单位（ns=1e9 / us=1e6 / ms=1e3），避免 <10ms 的 ns 短 Trace 被误判。"""
    total_span = float(raw_max_ts - raw_min_ts)
    if (
        raw_max_ts >= 1e10
        or total_span >= 1e8
        or (avg_dur is not None and avg_dur >= 5e4)
        or (max_dur is not None and max_dur >= 2e5)
    ):
        return 1e9
    if total_span >= 1e4 or (avg_dur is not None and avg_dur >= 50.0):
        return 1e6
    return 1e3


def _build_timeline_and_peak(
    sec_bins: dict[int, float],
    num_cpus: int,
    base_off: float,
    window_duration_sec: float,
) -> tuple[str, float | None, float | None, list[dict[str, Any]], float]:
    """根据每秒负载桶计算 5 秒滑窗峰值区间、时间线序列以及峰值均核数。"""
    peak_window_desc = "全段"
    peak_start_s: float | None = None
    peak_end_s: float | None = None
    timeline_1s: list[dict[str, Any]] = []
    avg_peak_cores = 0.0
    if not sec_bins:
        return peak_window_desc, peak_start_s, peak_end_s, timeline_1s, avg_peak_cores

    max_sec_idx = max(sec_bins.keys())
    win_len = min(5, max(1, max_sec_idx + 1))
    best_start = 0
    best_load = -1.0
    for st in range(0, max(1, max_sec_idx - win_len + 2)):
        load_sum = sum(sec_bins.get(st + k, 0.0) for k in range(win_len))
        if load_sum > best_load:
            best_load = load_sum
            best_start = st
    actual_span = min(float(win_len), max(window_duration_sec - best_start, 0.001))
    avg_peak_cores = round(best_load / actual_span, 2)
    peak_start_s = round(base_off + best_start, 1)
    peak_end_s = round(base_off + min(window_duration_sec, best_start + win_len), 1)
    if peak_end_s <= peak_start_s:
        peak_end_s = round(base_off + best_start + win_len, 1)
    peak_window_desc = (
        f"{peak_start_s:.1f}s ~ {peak_end_s:.1f}s"
        f"（平均占 {avg_peak_cores} 颗满核 / {round(min(100.0, avg_peak_cores * 100.0 / max(num_cpus, 1)), 1)}% 全机算力）"
    )
    total_secs = max_sec_idx + 1
    bucket_span = max(1, (total_secs + 299) // 300)
    for b_start in range(0, total_secs, bucket_span):
        b_end = min(total_secs, b_start + bucket_span)
        b_actual = min(float(b_end - b_start), max(window_duration_sec - b_start, 0.001))
        b_cores = sum(sec_bins.get(k, 0.0) for k in range(b_start, b_end)) / max(b_actual, 0.001)
        off_s = round(base_off + b_start, 1)
        in_peak = peak_start_s <= off_s < peak_end_s
        timeline_1s.append(
            {
                "offset_sec": off_s,
                "span_sec": b_end - b_start,
                "cores_used": round(b_cores, 2),
                "util_pct": round(min(100.0, b_cores * 100.0 / max(num_cpus, 1)), 1),
                "is_peak": in_peak,
            }
        )
    return peak_window_desc, peak_start_s, peak_end_s, timeline_1s, avg_peak_cores


def _is_ipc_slice_name(name: str) -> bool:
    low = (name or "").lower()
    return ("binder" in low) or ("ipc" in low) or ("transact" in low)


def _to_mb(val: float, max_val: float, unit_hint: str = "") -> float:
    u = (unit_hint or "").lower()
    if "mb" in u or "mib" in u:
        return round(val, 2)
    if "kb" in u or "kib" in u:
        return round(val / 1024.0, 2)
    if "byte" in u or u == "b":
        return round(val / (1024.0 * 1024.0), 2)
    # 12GB~64GB 平板系统内存以 KB 存储时在 1.2e7 ~ 6.7e7 之间，切勿误当 Byte 除以 1048576
    if max_val >= 2e8:
        return round(val / (1024.0 * 1024.0), 2)
    if max_val >= 1e4:
        return round(val / 1024.0, 2)
    return round(val, 2)


def _convert_htrace_to_db(htrace_path: Path, streamer_bin: str, out_db: Path) -> None:
    cmd = [streamer_bin, str(htrace_path), "-e", str(out_db)]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if res.returncode != 0 or not out_db.exists():
        raise RuntimeError(
            f"trace_streamer 转换失败 (exit={res.returncode}): {(res.stderr or res.stdout)[-400:]}"
        )


def _table_columns(cur: sqlite3.Cursor, table: str) -> set[str]:
    try:
        return {str(row[1]) for row in cur.execute(f"PRAGMA table_info({_q(table)})").fetchall()}
    except sqlite3.Error:
        return set()


def _pick_col(cols: set[str], *candidates: str) -> str | None:
    for c in candidates:
        if c in cols:
            return c
    lower_map = {c.lower(): c for c in cols}
    for c in candidates:
        if c.lower() in lower_map:
            return lower_map[c.lower()]
    return None


def _classify_cpu_tiers(
    cpus: list[int],
    cpu_max_mhz: dict[int, float],
    custom_cpu_tiers: dict[str, str] | None = None,
) -> dict[int, str]:
    """根据外置配置或各核实测最高频率划分小/中/大核簇；若无频率数据，按核号经验分层。"""
    if not cpus:
        return {}
    sorted_cpus = sorted(set(cpus))
    custom = custom_cpu_tiers or {}
    tiers: dict[int, str] = {}

    if custom:
        for c in sorted_cpus:
            if str(c) in custom:
                tiers[c] = str(custom[str(c)])
        if len(tiers) == len(sorted_cpus):
            return tiers

    freqs = sorted({round(cpu_max_mhz[c], -1) for c in sorted_cpus if c in cpu_max_mhz and cpu_max_mhz[c] > 0})
    if len(freqs) >= 2:
        low_cut = freqs[0]
        high_cut = freqs[-1]
        for c in sorted_cpus:
            if c in tiers:
                continue
            f = cpu_max_mhz.get(c, 0.0)
            if f <= 0:
                tiers[c] = "中核"
            elif f >= high_cut * 0.92:
                tiers[c] = "大核"
            elif f <= low_cut * 1.08:
                tiers[c] = "小核"
            else:
                tiers[c] = "中核"
        return tiers

    n = len(sorted_cpus)
    for idx, c in enumerate(sorted_cpus):
        if c in tiers:
            continue
        if n <= 4:
            tiers[c] = "大核" if idx >= n // 2 else "小核"
        else:
            if idx < n // 2:
                tiers[c] = "小核"
            elif idx < n - 2:
                tiers[c] = "中核"
            else:
                tiers[c] = "大核"
    return tiers
