#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
功耗审单 SQLite 双层知识库 + DUBAI 正常基准库管理工具（零第三方依赖）

包含 4 张表（与 power-dashboard/backend/app/services/power_memory_service.py 100% 一致）：
- 表 1: module_lookup_map      —— 模块客观查证地图（1 对 1，支持自动更正 + 快照回滚）
- 表 2: module_fault_cases     —— 模块具体故障死法（1 对多，AI 新增默认 candidate，人工确认转 confirmed）
- 表 3: memory_revision_log    —— 查证地图修改留痕与回滚表
- 表 4: dubai_normal_baselines —— DUBAI 合格正常段基准库（按机型/版本/场景/外设分桶 + 1 设备 1 票 + 硬护栏防污染）

支持子命令：
  1. init              初始化 4 张表与可读快照
  2. recall            词根模糊召回嫌犯地图与案例 + 全库轻量目录
  3. apply             写入/更正客观地图、追加 candidate 故障案例（兼容单/复数键名）
  4. confirm-case      人工确认 candidate 案例转正为 confirmed
  5. reject-case       删除误判的 candidate 案例
  6. rollback-map      将指定模块的查证地图回滚至上一次修改前快照
  7. record-baseline   带硬护栏沉淀一条 DUBAI 正常段基准（1 设备 1 票 UPSERT）
  8. baseline          按机型/版本/场景/外设查询跨机 P50/P75/P90 基准（带三级回退链）
  9. exclude-baseline  将脏基准样本标记为 excluded（不参与基准计算）
  10. restore-baseline 恢复已排除的基准样本为 active
  11. export-md        手动刷新 Markdown 快照文件
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SKILL_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SNAPSHOT_MD = SKILL_ROOT / "references" / "log_memory_snapshot.md"


def resolve_default_db_path() -> Path:
    """统一默认数据库路径：优先环境变量 -> 看板 backend/data/power_memory.db -> Skill 本地兜底。"""
    env_path = os.environ.get("POWER_MEMORY_DB_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()

    # 典型仓库布局：<repo>/.claude/skills/power-review/scripts/stage4_evolve/memory_store.py
    repo_root = Path(__file__).resolve().parents[5]
    dashboard_backend = repo_root / "power-dashboard" / "backend"
    if dashboard_backend.is_dir():
        return (dashboard_backend / "data" / "power_memory.db").resolve()

    return (SKILL_ROOT / "assets" / "memory" / "power_memory.db").resolve()


DEFAULT_DB_PATH = resolve_default_db_path()

STOP_TOKENS = {
    "com", "cn", "org", "net", "app", "system", "service", "server",
    "manager", "mgr", "daemon", "process", "thread", "lock", "wakelock",
    "runninglock", "irq", "wakeup", "ohos", "harmony", "android", "core",
}

VALID_SCENARIO_BUCKETS = {
    "screen_off_idle",
    "screen_off_audio",
    "screen_off_download",
    "screen_off_stylus_charge",
    "screen_on_light",
    "screen_on_video",
    "screen_on_game",
    "screen_on_meeting",
    "screen_on_multiwin",
    "other",
}

SLOT_CATEGORY_ALIAS_MAP = {
    "sql_off_wakelock": "off_wakelock",
    "off_wakelock": "off_wakelock",
    "sql_off_irq": "off_wakeup",
    "sql_off_alarm": "off_wakeup",
    "off_irq": "off_wakeup",
    "off_alarm": "off_wakeup",
    "off_wakeup": "off_wakeup",
    "sql_off_app": "off_bg_run",
    "off_app": "off_bg_run",
    "off_bg_run": "off_bg_run",
    "sql_off_component": "off_blindspot",
    "off_component": "off_blindspot",
    "off_blindspot": "off_blindspot",
    "sql_on_app": "on_bg_run",
    "on_app": "on_bg_run",
    "on_bg_run": "on_bg_run",
    "sql_on_cpu_thread": "on_cpu_gpu",
    "sql_on_gpu": "on_cpu_gpu",
    "on_cpu_thread": "on_cpu_gpu",
    "on_gpu": "on_cpu_gpu",
    "on_cpu_gpu": "on_cpu_gpu",
    "on_high_refresh": "on_refresh_display",
    "on_refresh_display": "on_refresh_display",
    "sql_on_peripheral": "on_peripheral_thermal",
    "on_peripheral": "on_peripheral_thermal",
    "on_peripheral_thermal": "on_peripheral_thermal",
    "other": "other",
    "general": "other",
}

SLOT_CATEGORY_LABELS = {
    "off_wakelock": "灭屏 · 持锁不深睡",
    "off_wakeup": "灭屏 · 高频唤醒 (IRQ/Alarm)",
    "off_bg_run": "灭屏 · 后台偷跑/网络扫描",
    "off_blindspot": "灭屏 · 外设/暗电流漏电",
    "on_bg_run": "亮屏 · 后台陪跑",
    "on_cpu_gpu": "亮屏 · CPU/GPU 高负载",
    "on_refresh_display": "亮屏 · 高刷锁死/显示异常",
    "on_peripheral_thermal": "亮屏 · 外设/温控异常",
    "other": "其他异常",
}


def normalize_slot_category(raw: Any) -> str:
    key = str(raw or "").strip().lower()
    return SLOT_CATEGORY_ALIAS_MAP.get(key, "other" if not key else key)


def parse_version_tuple(version_str: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", str(version_str or ""))
    return tuple(int(n) for n in nums) if nums else ()


DDL_SCRIPT = """
CREATE TABLE IF NOT EXISTS module_lookup_map (
    entity_key           TEXT PRIMARY KEY,
    entity_type          TEXT NOT NULL,
    aliases_and_tags     TEXT DEFAULT '[]',
    log_source_hint      TEXT DEFAULT 'hilog',
    trace_keywords       TEXT DEFAULT '[]',
    noise_keywords       TEXT DEFAULT '[]',
    normal_baseline_note TEXT DEFAULT '',
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS module_fault_cases (
    case_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_key           TEXT NOT NULL,
    slot_category        TEXT NOT NULL,
    case_title           TEXT NOT NULL,
    symptom_in_db        TEXT DEFAULT '',
    trigger_log_pattern  TEXT NOT NULL,
    root_cause_detail    TEXT NOT NULL,
    owner_team           TEXT DEFAULT '',
    fingerprint          TEXT DEFAULT '',
    fixed_in_version     TEXT DEFAULT '',
    status               TEXT DEFAULT 'candidate',
    hit_count            INTEGER DEFAULT 1,
    sample_log           TEXT DEFAULT '',
    last_ticket_id       TEXT DEFAULT '',
    updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cases_entity ON module_fault_cases (entity_key, status);
CREATE INDEX IF NOT EXISTS idx_cases_slot   ON module_fault_cases (slot_category, status);

CREATE TABLE IF NOT EXISTS memory_revision_log (
    rev_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_key    TEXT NOT NULL,
    action        TEXT NOT NULL,
    diff_reason   TEXT NOT NULL,
    old_snapshot  TEXT DEFAULT NULL,
    new_snapshot  TEXT NOT NULL,
    ticket_id     TEXT DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dubai_normal_baselines (
    baseline_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    model_spec              TEXT NOT NULL,
    os_version              TEXT NOT NULL,
    slice_type              TEXT NOT NULL,
    scenario_bucket         TEXT NOT NULL,
    peripheral_state        TEXT DEFAULT 'none',
    device_id               TEXT NOT NULL,
    stat_date               TEXT NOT NULL,
    duration_sec            INTEGER NOT NULL,
    sample_source           TEXT DEFAULT 'auto_ref',
    real_ma                 REAL NOT NULL,
    drop_rate_pct_per_h     REAL DEFAULT NULL,
    ap_deep_sleep_pct       REAL DEFAULT NULL,
    sim_coverage_pct        REAL DEFAULT NULL,
    bg_share_pct            REAL DEFAULT NULL,
    high_refresh_ratio_pct  REAL DEFAULT NULL,
    hardware_share_json     TEXT DEFAULT '{}',
    top_bg_summary_json     TEXT DEFAULT '[]',
    note                    TEXT DEFAULT '',
    status                  TEXT DEFAULT 'active',
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    UNIQUE(device_id, os_version, scenario_bucket, peripheral_state)
);

CREATE INDEX IF NOT EXISTS idx_baseline_lookup
    ON dubai_normal_baselines (model_spec, slice_type, scenario_bucket, status, os_version);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _ensure_migrations(conn: sqlite3.Connection) -> None:
    """平滑迁移存量库：补齐 fingerprint / fixed_in_version，并统一老的分类和动作名。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(module_fault_cases)").fetchall()}
    if "fingerprint" not in cols:
        conn.execute("ALTER TABLE module_fault_cases ADD COLUMN fingerprint TEXT DEFAULT ''")
    if "fixed_in_version" not in cols:
        conn.execute("ALTER TABLE module_fault_cases ADD COLUMN fixed_in_version TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cases_fingerprint ON module_fault_cases (fingerprint, status)")

    rows = conn.execute("SELECT DISTINCT slot_category FROM module_fault_cases").fetchall()
    for r in rows:
        old_val = r[0]
        new_val = normalize_slot_category(old_val)
        if new_val != old_val:
            conn.execute(
                "UPDATE module_fault_cases SET slot_category = ? WHERE slot_category = ?",
                (new_val, old_val),
            )

    action_map = {"CREATE_MAP": "insert", "UPDATE_MAP": "update", "ROLLBACK_MAP": "rollback"}
    for old_act, new_act in action_map.items():
        conn.execute("UPDATE memory_revision_log SET action = ? WHERE action = ?", (new_act, old_act))


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.executescript(DDL_SCRIPT)
    _ensure_migrations(conn)
    conn.commit()
    return conn


def parse_json_list(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
            if isinstance(val, list):
                return [str(x).strip() for x in val if str(x).strip()]
        except json.JSONDecodeError:
            return [raw.strip()]
    return []


def merge_list_json(old_raw: Any, new_items: List[str], replace: bool = False) -> str:
    cleaned_new = [str(x).strip() for x in (new_items or []) if str(x).strip()]
    if replace:
        return json.dumps(list(dict.fromkeys(cleaned_new)), ensure_ascii=False)
    base = parse_json_list(old_raw)
    return json.dumps(list(dict.fromkeys(base + cleaned_new)), ensure_ascii=False)


def map_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    for k in ("aliases_and_tags", "trace_keywords", "noise_keywords"):
        d[k] = parse_json_list(d.get(k))
    return d


def baseline_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["hardware_share"] = json.loads(d.pop("hardware_share_json") or "{}")
    except json.JSONDecodeError:
        d["hardware_share"] = {}
    try:
        d["top_bg_summary"] = json.loads(d.pop("top_bg_summary_json") or "[]")
    except json.JSONDecodeError:
        d["top_bg_summary"] = []
    return d


def extract_tokens(name: str) -> List[str]:
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    parts = re.split(r"[^a-zA-Z0-9\u4e00-\u9fa5]+", camel_split.lower())
    tokens = [p for p in parts if len(p) >= 3 and p not in STOP_TOKENS]
    return list(dict.fromkeys(tokens))


def percentile(values: List[float], p: float) -> Optional[float]:
    """线性插值分位数（抗异常离群点），values 为空返回 None。"""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = (len(ordered) - 1) * (p / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)


def validate_baseline_guardrails(record: Dict[str, Any], force_manual: bool = False) -> Tuple[bool, List[str]]:
    """DUBAI 正常段自动入库硬护栏，防止把漏判异常写入基准库造成滚雪球污染。"""
    reasons: List[str] = []
    slice_type = str(record.get("slice_type") or "").strip().lower()
    scenario_bucket = str(record.get("scenario_bucket") or "").strip().lower()
    sample_source = str(record.get("sample_source") or "auto_ref").strip().lower()

    if slice_type not in {"screen_off", "screen_on"}:
        reasons.append("slice_type 必须为 screen_off 或 screen_on")
    if scenario_bucket not in VALID_SCENARIO_BUCKETS:
        reasons.append(f"不支持的 scenario_bucket: {scenario_bucket}")

    real_ma = record.get("real_ma")
    duration_sec = record.get("duration_sec")
    if real_ma is None or float(real_ma) <= 0:
        reasons.append("real_ma 必须大于 0")
    if duration_sec is None or int(duration_sec) <= 0:
        reasons.append("duration_sec 必须大于 0")

    if reasons:
        return False, reasons

    if force_manual or sample_source == "manual_verified":
        return True, []

    real_ma_f = float(real_ma)
    dur_i = int(duration_sec)
    ap_deep = record.get("ap_deep_sleep_pct")
    sim_cov = record.get("sim_coverage_pct")
    bg_share = record.get("bg_share_pct")
    drop_rate = record.get("drop_rate_pct_per_h")

    if slice_type == "screen_off":
        if dur_i < 1800:
            reasons.append(f"灭屏样本时长 {dur_i}s < 1800s（最短 30 分钟）")
        if scenario_bucket == "screen_off_idle":
            if real_ma_f > 35.0:
                reasons.append(f"纯灭屏静置 real_ma={real_ma_f} mA > 35 mA 护栏，疑似异常不允许入正常基准")
            if ap_deep is not None and float(ap_deep) < 85.0:
                reasons.append(f"纯灭屏静置 AP 深睡率 {ap_deep}% < 85% 护栏")
            if sim_cov is not None and float(sim_cov) < 50.0:
                reasons.append(f"纯灭屏静置软件覆盖率 {sim_cov}% < 50% 护栏，疑似暗电流盲区")
            if drop_rate is not None and float(drop_rate) > 0.45:
                reasons.append(f"纯灭屏静置掉电率 {drop_rate}%/h > 0.45%/h 护栏")
        else:
            if real_ma_f > 250.0:
                reasons.append(f"灭屏场景 {scenario_bucket} real_ma={real_ma_f} mA > 250 mA 护栏")
    else:
        if dur_i < 600:
            reasons.append(f"亮屏样本时长 {dur_i}s < 600s（最短 10 分钟）")
        if bg_share is not None and float(bg_share) >= 15.0:
            reasons.append(f"亮屏正常基线要求无关后台 < 15%（当前 {bg_share}%）")
        if scenario_bucket == "screen_on_light" and real_ma_f > 850.0:
            reasons.append(f"亮屏轻度场景 real_ma={real_ma_f} mA > 850 mA 护栏")
        elif real_ma_f > 2500.0:
            reasons.append(f"亮屏场景 real_ma={real_ma_f} mA > 2500 mA 护栏")

    return len(reasons) == 0, reasons


def cmd_record_baseline(
    db_path: Path,
    record: Dict[str, Any],
    force_manual: bool = False,
    initial_status: Optional[str] = None,
) -> Dict[str, Any]:
    """带硬护栏写入或更新一条 DUBAI 正常段基准（按设备×版本×场景×外设 1 设备 1 票）。

    默认策略（自动沉淀 + 人工审核）：
      - 自动沉淀（force_manual=False 且非 manual_verified）：过硬护栏后写入 status='pending'（待人工审核），
        未审核前不参与跨机 P50/P90 计算；若该设备同条件已由人工标为 active/excluded，则保留人工决定不被覆盖；
      - 人工录入（force_manual=True 或 manual_verified）：直接写入 status='active' 生效。
    """
    ok, reasons = validate_baseline_guardrails(record, force_manual=force_manual)
    if not ok:
        return {"ok": False, "rejected": True, "reasons": reasons}

    ts = now_iso()
    hw_json = (
        record["hardware_share_json"]
        if isinstance(record.get("hardware_share_json"), str)
        else json.dumps(record.get("hardware_share") or {}, ensure_ascii=False)
    )
    bg_json = (
        record["top_bg_summary_json"]
        if isinstance(record.get("top_bg_summary_json"), str)
        else json.dumps(record.get("top_bg_summary") or [], ensure_ascii=False)
    )

    peripheral_state = str(record.get("peripheral_state") or "none").strip() or "none"
    is_manual = force_manual or str(record.get("sample_source") or "").strip().lower() == "manual_verified"
    sample_source = "manual_verified" if is_manual else str(record.get("sample_source") or "auto_ref").strip()
    target_status = (
        initial_status
        if initial_status in {"pending", "active", "excluded"}
        else ("active" if is_manual else "pending")
    )

    conn = connect_db(db_path)
    with conn:
        conn.execute(
            """
            INSERT INTO dubai_normal_baselines (
                model_spec, os_version, slice_type, scenario_bucket, peripheral_state,
                device_id, stat_date, duration_sec, sample_source,
                real_ma, drop_rate_pct_per_h, ap_deep_sleep_pct, sim_coverage_pct,
                bg_share_pct, high_refresh_ratio_pct, hardware_share_json,
                top_bg_summary_json, note, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(device_id, os_version, scenario_bucket, peripheral_state)
            DO UPDATE SET
                model_spec             = excluded.model_spec,
                slice_type             = excluded.slice_type,
                stat_date              = excluded.stat_date,
                duration_sec           = excluded.duration_sec,
                sample_source          = excluded.sample_source,
                real_ma                = excluded.real_ma,
                drop_rate_pct_per_h    = excluded.drop_rate_pct_per_h,
                ap_deep_sleep_pct      = excluded.ap_deep_sleep_pct,
                sim_coverage_pct       = excluded.sim_coverage_pct,
                bg_share_pct           = excluded.bg_share_pct,
                high_refresh_ratio_pct = excluded.high_refresh_ratio_pct,
                hardware_share_json    = excluded.hardware_share_json,
                top_bg_summary_json    = excluded.top_bg_summary_json,
                note                   = excluded.note,
                status                 = CASE
                    WHEN ? = 1 THEN 'active'
                    WHEN dubai_normal_baselines.status IN ('active', 'excluded') THEN dubai_normal_baselines.status
                    ELSE excluded.status
                END,
                updated_at             = excluded.updated_at
            """,
            (
                str(record["model_spec"]).strip(),
                str(record["os_version"]).strip(),
                str(record["slice_type"]).strip().lower(),
                str(record["scenario_bucket"]).strip().lower(),
                peripheral_state,
                str(record["device_id"]).strip(),
                str(record["stat_date"]).strip(),
                int(record["duration_sec"]),
                sample_source,
                float(record["real_ma"]),
                float(record["drop_rate_pct_per_h"]) if record.get("drop_rate_pct_per_h") is not None else None,
                float(record["ap_deep_sleep_pct"]) if record.get("ap_deep_sleep_pct") is not None else None,
                float(record["sim_coverage_pct"]) if record.get("sim_coverage_pct") is not None else None,
                float(record["bg_share_pct"]) if record.get("bg_share_pct") is not None else None,
                float(record["high_refresh_ratio_pct"]) if record.get("high_refresh_ratio_pct") is not None else None,
                hw_json,
                bg_json,
                str(record.get("note") or ""),
                target_status,
                ts,
                ts,
                1 if is_manual else 0,
            ),
        )
        row = conn.execute(
            """
            SELECT * FROM dubai_normal_baselines
            WHERE device_id = ? AND os_version = ? AND scenario_bucket = ? AND peripheral_state = ?
            """,
            (
                str(record["device_id"]).strip(),
                str(record["os_version"]).strip(),
                str(record["scenario_bucket"]).strip().lower(),
                peripheral_state,
            ),
        ).fetchone()
    conn.close()
    saved = baseline_row_to_dict(row)
    return {
        "ok": True,
        "rejected": False,
        "pending_review": saved.get("status") == "pending",
        "baseline": saved,
    }


def cmd_list_baselines(
    db_path: Path,
    *,
    status: str = "pending",
    model_spec: str = "",
    scenario_bucket: str = "",
) -> Dict[str, Any]:
    """按状态查看正常基线样本（默认查 pending 待人工审核列表）。"""
    conn = connect_db(db_path)
    clauses: List[str] = []
    params: List[Any] = []
    st = str(status or "pending").strip().lower()
    if st != "all":
        clauses.append("status = ?")
        params.append(st)
    if model_spec.strip():
        clauses.append("model_spec = ?")
        params.append(model_spec.strip())
    if scenario_bucket.strip():
        clauses.append("scenario_bucket = ?")
        params.append(scenario_bucket.strip().lower())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM dubai_normal_baselines {where} ORDER BY updated_at DESC, baseline_id DESC",
        tuple(params),
    ).fetchall()
    conn.close()
    return {
        "ok": True,
        "status_filter": st,
        "count": len(rows),
        "items": [baseline_row_to_dict(r) for r in rows],
    }


def _summarize_baseline_rows(rows: List[sqlite3.Row]) -> Dict[str, Any]:
    def metric_stats(col: str) -> Optional[Dict[str, Optional[float]]]:
        vals = [float(r[col]) for r in rows if r[col] is not None]
        if not vals:
            return None
        return {
            "count": len(vals),
            "min": round(min(vals), 2),
            "p50": percentile(vals, 50),
            "p75": percentile(vals, 75),
            "p90": percentile(vals, 90),
            "max": round(max(vals), 2),
        }

    distinct_devices = len({r["device_id"] for r in rows})
    versions = sorted({r["os_version"] for r in rows})
    return {
        "sample_count": len(rows),
        "distinct_devices": distinct_devices,
        "versions_included": versions,
        "low_sample_warning": distinct_devices < 5,
        "metrics": {
            "real_ma": metric_stats("real_ma"),
            "drop_rate_pct_per_h": metric_stats("drop_rate_pct_per_h"),
            "ap_deep_sleep_pct": metric_stats("ap_deep_sleep_pct"),
            "sim_coverage_pct": metric_stats("sim_coverage_pct"),
            "bg_share_pct": metric_stats("bg_share_pct"),
            "high_refresh_ratio_pct": metric_stats("high_refresh_ratio_pct"),
        },
    }


def cmd_query_baseline(
    db_path: Path,
    model_spec: str,
    scenario_bucket: str,
    os_version: str = "",
    peripheral_state: str = "none",
    min_samples_before_fallback: int = 3,
) -> Dict[str, Any]:
    """按三级回退链查询跨机正常基线（优先同机型+同版本+同外设）。"""
    conn = connect_db(db_path)
    model_clean = model_spec.strip()
    bucket_clean = scenario_bucket.strip().lower()
    ver_clean = os_version.strip()
    periph_clean = peripheral_state.strip() or "none"

    tiers: List[Tuple[str, str, Tuple[Any, ...]]] = []
    if ver_clean:
        tiers.append((
            "exact_version_peripheral",
            "SELECT * FROM dubai_normal_baselines WHERE status='active' AND model_spec=? AND os_version=? AND scenario_bucket=? AND peripheral_state=?",
            (model_clean, ver_clean, bucket_clean, periph_clean),
        ))
        tiers.append((
            "exact_version_any_peripheral",
            "SELECT * FROM dubai_normal_baselines WHERE status='active' AND model_spec=? AND os_version=? AND scenario_bucket=?",
            (model_clean, ver_clean, bucket_clean),
        ))
    tiers.append((
        "cross_version_same_peripheral",
        "SELECT * FROM dubai_normal_baselines WHERE status='active' AND model_spec=? AND scenario_bucket=? AND peripheral_state=?",
        (model_clean, bucket_clean, periph_clean),
    ))
    tiers.append((
        "cross_version_any_peripheral",
        "SELECT * FROM dubai_normal_baselines WHERE status='active' AND model_spec=? AND scenario_bucket=?",
        (model_clean, bucket_clean),
    ))

    chosen_tier = "none"
    chosen_rows: List[sqlite3.Row] = []
    best_partial: Tuple[str, List[sqlite3.Row]] = ("none", [])

    for tier_name, sql, params in tiers:
        rows = conn.execute(sql, params).fetchall()
        if len(rows) >= min_samples_before_fallback:
            chosen_tier = tier_name
            chosen_rows = rows
            break
        if rows and not best_partial[1]:
            best_partial = (tier_name, rows)

    if not chosen_rows and best_partial[1]:
        chosen_tier, chosen_rows = best_partial

    conn.close()
    if not chosen_rows:
        return {
            "found": False,
            "match_tier": "none",
            "query": {
                "model_spec": model_clean,
                "os_version": ver_clean,
                "scenario_bucket": bucket_clean,
                "peripheral_state": periph_clean,
            },
            "sample_count": 0,
            "message": "暂无该机型/场景的正常基准样本，请优先使用同机低耗 Ref 段或经验红线。",
        }

    return {
        "found": True,
        "match_tier": chosen_tier,
        "query": {
            "model_spec": model_clean,
            "os_version": ver_clean,
            "scenario_bucket": bucket_clean,
            "peripheral_state": periph_clean,
        },
        **_summarize_baseline_rows(chosen_rows),
    }


def cmd_set_baseline_status(db_path: Path, baseline_id: int, status: str) -> Dict[str, Any]:
    conn = connect_db(db_path)
    with conn:
        cur = conn.execute(
            "UPDATE dubai_normal_baselines SET status = ?, updated_at = ? WHERE baseline_id = ?",
            (status, now_iso(), baseline_id),
        )
        updated = cur.rowcount
    conn.close()
    return {"ok": updated > 0, "baseline_id": baseline_id, "new_status": status}


def _decorate_case_for_version(case_dict: Dict[str, Any], current_version: str) -> Dict[str, Any]:
    out = dict(case_dict)
    out["slot_category"] = normalize_slot_category(out.get("slot_category"))
    out["slot_category_label"] = SLOT_CATEGORY_LABELS.get(out["slot_category"], out["slot_category"])
    fixed_ver = str(out.get("fixed_in_version") or "").strip()
    cur_t = parse_version_tuple(current_version)
    fix_t = parse_version_tuple(fixed_ver)
    if cur_t and fix_t and cur_t >= fix_t:
        out["post_fix_regression"] = True
        out["hit_warning"] = (
            f"当前版本 {current_version} 已达到或超过修复版本 {fixed_ver}，"
            "疑似修复后新回归，禁止一阶段免查日志直接合单！"
        )
    else:
        out["post_fix_regression"] = False
        out["hit_warning"] = ""
    return out


def cmd_recall(
    db_path: Path,
    entities: List[str],
    slot_category: str = "",
    fingerprint: str = "",
    current_version: str = "",
) -> Dict[str, Any]:
    conn = connect_db(db_path)
    matched_keys: List[str] = []

    fp_clean = fingerprint.strip()
    fingerprint_matches: List[Dict[str, Any]] = []
    if fp_clean:
        fp_rows = conn.execute(
            """
            SELECT * FROM module_fault_cases
            WHERE LOWER(fingerprint) = LOWER(?) AND status != 'rejected'
            ORDER BY CASE WHEN status = 'confirmed' THEN 0 ELSE 1 END, hit_count DESC
            """,
            (fp_clean,),
        ).fetchall()
        for r in fp_rows:
            fingerprint_matches.append(_decorate_case_for_version(dict(r), current_version))
            if r["entity_key"] not in matched_keys:
                matched_keys.append(r["entity_key"])

    for ent in entities:
        ent_clean = ent.strip()
        if not ent_clean:
            continue
        rows = conn.execute(
            """
            SELECT entity_key FROM module_lookup_map
            WHERE LOWER(entity_key) = LOWER(?)
               OR LOWER(aliases_and_tags) LIKE LOWER(?)
            """,
            (ent_clean, f"%{ent_clean}%"),
        ).fetchall()
        for r in rows:
            if r["entity_key"] not in matched_keys:
                matched_keys.append(r["entity_key"])

        for tok in extract_tokens(ent_clean):
            rows = conn.execute(
                """
                SELECT entity_key FROM module_lookup_map
                WHERE LOWER(entity_key) LIKE ? OR LOWER(aliases_and_tags) LIKE ?
                """,
                (f"%{tok}%", f"%{tok}%"),
            ).fetchall()
            for r in rows:
                if r["entity_key"] not in matched_keys:
                    matched_keys.append(r["entity_key"])

        rows = conn.execute(
            "SELECT DISTINCT entity_key FROM module_fault_cases WHERE LOWER(entity_key) = LOWER(?)",
            (ent_clean,),
        ).fetchall()
        for r in rows:
            if r["entity_key"] not in matched_keys:
                matched_keys.append(r["entity_key"])

    recalled_modules = []
    for key in matched_keys:
        m_row = conn.execute(
            "SELECT * FROM module_lookup_map WHERE entity_key = ?", (key,)
        ).fetchone()
        cases = conn.execute(
            """
            SELECT * FROM module_fault_cases
            WHERE entity_key = ? AND status != 'rejected'
            ORDER BY CASE WHEN status = 'confirmed' THEN 0 ELSE 1 END, hit_count DESC
            """,
            (key,),
        ).fetchall()
        recalled_modules.append({
            "entity_key": key,
            "lookup_map": map_row_to_dict(m_row) if m_row else None,
            "fault_cases": [_decorate_case_for_version(dict(c), current_version) for c in cases],
        })

    slot_examples = []
    norm_slot = normalize_slot_category(slot_category) if slot_category.strip() else ""
    if norm_slot:
        rows = conn.execute(
            """
            SELECT * FROM module_fault_cases
            WHERE slot_category = ? AND status = 'confirmed'
            ORDER BY hit_count DESC LIMIT 2
            """,
            (norm_slot,),
        ).fetchall()
        for r in rows:
            if r["entity_key"] not in matched_keys:
                slot_examples.append(_decorate_case_for_version(dict(r), current_version))

    catalog_rows = conn.execute(
        """
        SELECT m.entity_key, m.entity_type, m.aliases_and_tags,
               COUNT(c.case_id) AS case_cnt
        FROM module_lookup_map m
        LEFT JOIN module_fault_cases c ON m.entity_key = c.entity_key AND c.status != 'rejected'
        GROUP BY m.entity_key
        ORDER BY m.entity_key ASC
        """
    ).fetchall()
    catalog_index = [
        f"{r['entity_key']} ({r['entity_type']}) | 别名/Tag: {', '.join(parse_json_list(r['aliases_and_tags'])) or '-'} | 案例数: {r['case_cnt']}"
        for r in catalog_rows
    ]

    conn.close()
    return {
        "fingerprint_matches": fingerprint_matches,
        "recalled_modules": recalled_modules,
        "slot_confirmed_examples": slot_examples,
        "catalog_index": catalog_index,
    }


def export_markdown_snapshot(conn: sqlite3.Connection, md_path: Path) -> None:
    maps = conn.execute("SELECT * FROM module_lookup_map ORDER BY entity_key ASC").fetchall()
    cases = conn.execute(
        """
        SELECT * FROM module_fault_cases
        ORDER BY CASE WHEN status = 'confirmed' THEN 0 ELSE 1 END, entity_key ASC, hit_count DESC
        """
    ).fetchall()
    baseline_cnt = conn.execute(
        "SELECT COUNT(*) FROM dubai_normal_baselines WHERE status = 'active'"
    ).fetchone()[0]
    pending_baseline_cnt = conn.execute(
        "SELECT COUNT(*) FROM dubai_normal_baselines WHERE status = 'pending'"
    ).fetchone()[0]
    md_path.parent.mkdir(parents=True, exist_ok=True)

    cell = lambda s: str(s).replace("|", "\\|").replace("\n", "<br>")
    lines = [
        "# 功耗日志知识库可读快照（自动导出，请通过 `memory_store.py` 维护）",
        "",
        f"> **同步时间**：`{now_iso()}` | **查证地图模块数**：`{len(maps)}` | **故障案例数**：`{len(cases)}` | **生效正常基准数**：`{baseline_cnt}` | **待人工审核基准数**：`{pending_baseline_cnt}`",
        "",
        "## 一、 模块客观查证地图（`module_lookup_map`）",
        "",
        "| 模块标识 (`entity_key`) | 类型 / 日志源 | 真实 Tag / 别名 | 追责跳板与起止关键字 | 已知无害噪音词 | 正常态规律备忘 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for r in maps:
        d = map_row_to_dict(r)
        tags = ", ".join(f"`{x}`" for x in d["aliases_and_tags"]) or "-"
        trace = ", ".join(f"`{x}`" for x in d["trace_keywords"]) or "-"
        noise = ", ".join(f"`{x}`" for x in d["noise_keywords"]) or "-"
        lines.append(
            f"| `{cell(d['entity_key'])}` | `{cell(d['entity_type'])}`<br>`{cell(d['log_source_hint'])}` "
            f"| {cell(tags)} | {cell(trace)} | {cell(noise)} | {cell(d['normal_baseline_note'] or '-')} |"
        )

    lines.extend([
        "",
        "## 二、 模块具体故障死法库（`module_fault_cases`）",
        "",
        "> `confirmed` = 人工/结案已坐实；`candidate` = AI 审单新发现待人工确认。",
        "",
        "| ID | 状态 (命中) | 归属模块 | 维度 | 故障标题 | 确诊日志特征 | 根因解释 & 转交方向 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ])
    for c in cases:
        team_str = f"（→ {c['owner_team']}）" if c["owner_team"] else ""
        lines.append(
            f"| `{c['case_id']}` | `{c['status']}` ({c['hit_count']}) | `{cell(c['entity_key'])}` "
            f"| `{cell(c['slot_category'])}` | {cell(c['case_title'])} "
            f"| `{cell(c['trigger_log_pattern'])}` | {cell(c['root_cause_detail'])}{cell(team_str)} |"
        )

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _extract_list_field(payload: Dict[str, Any], *keys: str) -> List[Dict[str, Any]]:
    """同时兼容复数数组键名（如 map_updates）与单数对象键名（如 map_update）。"""
    out: List[Dict[str, Any]] = []
    for k in keys:
        val = payload.get(k)
        if isinstance(val, list):
            out.extend(x for x in val if isinstance(x, dict))
        elif isinstance(val, dict):
            out.append(val)
    return out


def cmd_apply(db_path: Path, md_path: Path, payload: Dict[str, Any], ticket_id: str = "") -> Dict[str, Any]:
    conn = connect_db(db_path)
    ts = now_iso()
    summary: Dict[str, Any] = {"map_applied": [], "case_applied": [], "baseline_applied": []}

    map_items = _extract_list_field(payload, "map_updates", "map_update")
    case_items = _extract_list_field(payload, "case_updates", "case_proposals", "case_proposal")
    baseline_items = _extract_list_field(payload, "baseline_records", "baseline_record")

    with conn:
        for m in map_items:
            key = m["entity_key"].strip()
            existing = conn.execute(
                "SELECT * FROM module_lookup_map WHERE entity_key = ?", (key,)
            ).fetchone()
            replace_trace = bool(m.get("replace_trace_keywords", False))

            if existing is None:
                action = "insert"
                old_snap = None
                conn.execute(
                    """
                    INSERT INTO module_lookup_map (
                        entity_key, entity_type, aliases_and_tags, log_source_hint,
                        trace_keywords, noise_keywords, normal_baseline_note, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        m.get("entity_type", "app"),
                        merge_list_json("[]", m.get("aliases_and_tags", [])),
                        m.get("log_source_hint", "hilog"),
                        merge_list_json("[]", m.get("trace_keywords", [])),
                        merge_list_json("[]", m.get("noise_keywords", [])),
                        m.get("normal_baseline_note", ""),
                        ts,
                    ),
                )
            else:
                action = "update"
                old_snap = json.dumps(map_row_to_dict(existing), ensure_ascii=False)
                conn.execute(
                    """
                    UPDATE module_lookup_map
                    SET entity_type          = COALESCE(NULLIF(?, ''), entity_type),
                        aliases_and_tags     = ?,
                        log_source_hint      = COALESCE(NULLIF(?, ''), log_source_hint),
                        trace_keywords       = ?,
                        noise_keywords       = ?,
                        normal_baseline_note = COALESCE(NULLIF(?, ''), normal_baseline_note),
                        updated_at           = ?
                    WHERE entity_key = ?
                    """,
                    (
                        m.get("entity_type", ""),
                        merge_list_json(existing["aliases_and_tags"], m.get("aliases_and_tags", [])),
                        m.get("log_source_hint", ""),
                        merge_list_json(existing["trace_keywords"], m.get("trace_keywords", []), replace=replace_trace),
                        merge_list_json(existing["noise_keywords"], m.get("noise_keywords", [])),
                        m.get("normal_baseline_note", ""),
                        ts,
                        key,
                    ),
                )

            new_row = conn.execute(
                "SELECT * FROM module_lookup_map WHERE entity_key = ?", (key,)
            ).fetchone()
            conn.execute(
                """
                INSERT INTO memory_revision_log (
                    entity_key, action, diff_reason, old_snapshot, new_snapshot, ticket_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    action,
                    m.get("diff_reason", action),
                    old_snap,
                    json.dumps(map_row_to_dict(new_row), ensure_ascii=False),
                    ticket_id,
                    ts,
                ),
            )
            summary["map_applied"].append({"entity_key": key, "action": action})

        for c in case_items:
            c_act = c.get("action", "ADD_CANDIDATE").upper()
            if c_act == "HIT_EXISTING" and c.get("case_id") is not None:
                conn.execute(
                    """
                    UPDATE module_fault_cases
                    SET hit_count = hit_count + 1,
                        last_ticket_id = COALESCE(NULLIF(?, ''), last_ticket_id),
                        updated_at = ?
                    WHERE case_id = ?
                    """,
                    (ticket_id, ts, int(c["case_id"])),
                )
                summary["case_applied"].append({"action": "HIT_EXISTING", "case_id": int(c["case_id"])})
            else:
                init_status = "confirmed" if c_act == "IMPORT_CONFIRMED" else "candidate"
                norm_slot = normalize_slot_category(c.get("slot_category", "other"))
                cur = conn.execute(
                    """
                    INSERT INTO module_fault_cases (
                        entity_key, slot_category, case_title, symptom_in_db,
                        trigger_log_pattern, root_cause_detail, owner_team,
                        fingerprint, fixed_in_version,
                        status, hit_count, sample_log, last_ticket_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        c["entity_key"].strip(),
                        norm_slot,
                        c["case_title"].strip(),
                        c.get("symptom_in_db", ""),
                        c["trigger_log_pattern"].strip(),
                        c["root_cause_detail"].strip(),
                        c.get("owner_team", ""),
                        str(c.get("fingerprint") or "").strip(),
                        str(c.get("fixed_in_version") or "").strip(),
                        init_status,
                        c.get("sample_log", ""),
                        ticket_id,
                        ts,
                    ),
                )
                summary["case_applied"].append({
                    "action": c_act if c_act == "IMPORT_CONFIRMED" else "ADD_CANDIDATE",
                    "case_id": cur.lastrowid,
                    "entity_key": c["entity_key"].strip(),
                    "slot_category": norm_slot,
                    "status": init_status,
                })

        export_markdown_snapshot(conn, md_path)

    conn.close()

    # 若 payload 顺带携带正常基准记录，逐条过硬护栏写入
    for b in baseline_items:
        summary["baseline_applied"].append(cmd_record_baseline(db_path, b, force_manual=False))

    return summary


def cmd_set_case_status(db_path: Path, md_path: Path, case_id: int, status: str) -> Dict[str, Any]:
    conn = connect_db(db_path)
    with conn:
        if status == "deleted":
            conn.execute("DELETE FROM module_fault_cases WHERE case_id = ?", (case_id,))
        else:
            conn.execute(
                "UPDATE module_fault_cases SET status = ?, updated_at = ? WHERE case_id = ?",
                (status, now_iso(), case_id),
            )
        export_markdown_snapshot(conn, md_path)
    conn.close()
    return {"ok": True, "case_id": case_id, "new_status": status}


def cmd_rollback_map(db_path: Path, md_path: Path, entity_key: str) -> Dict[str, Any]:
    conn = connect_db(db_path)
    rev = conn.execute(
        """
        SELECT * FROM memory_revision_log
        WHERE entity_key = ? AND old_snapshot IS NOT NULL
        ORDER BY rev_id DESC LIMIT 1
        """,
        (entity_key,),
    ).fetchone()
    if rev is None:
        conn.close()
        return {"ok": False, "reason": f"未找到 {entity_key} 可回滚的历史修改快照"}

    old = json.loads(rev["old_snapshot"])
    ts = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE module_lookup_map
            SET entity_type = ?, aliases_and_tags = ?, log_source_hint = ?,
                trace_keywords = ?, noise_keywords = ?, normal_baseline_note = ?, updated_at = ?
            WHERE entity_key = ?
            """,
            (
                old["entity_type"],
                json.dumps(old["aliases_and_tags"], ensure_ascii=False),
                old["log_source_hint"],
                json.dumps(old["trace_keywords"], ensure_ascii=False),
                json.dumps(old["noise_keywords"], ensure_ascii=False),
                old["normal_baseline_note"],
                ts,
                entity_key,
            ),
        )
        conn.execute(
            """
            INSERT INTO memory_revision_log (
                entity_key, action, diff_reason, old_snapshot, new_snapshot, ticket_id, created_at
            ) VALUES (?, 'rollback', '人工回滚至修改前快照', ?, ?, '', ?)
            """,
            (entity_key, rev["new_snapshot"], rev["old_snapshot"], ts),
        )
        export_markdown_snapshot(conn, md_path)
    conn.close()
    return {"ok": True, "restored_entity": entity_key}


def _load_json_arg(raw: str) -> Dict[str, Any]:
    p = Path(raw)
    return json.loads(p.read_text(encoding="utf-8") if p.is_file() else raw)


def main() -> None:
    parser = argparse.ArgumentParser(description="功耗审单 SQLite 知识库与 DUBAI 正常基准库管理 CLI")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT_MD)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化 4 张表与可读快照")

    p_recall = sub.add_parser("recall", help="按指纹或分词模糊召回模块查证地图与故障案例")
    p_recall.add_argument("--entities", nargs="*", default=[], help="嫌犯名称列表")
    p_recall.add_argument("--slot", default="", help="问题分类 code")
    p_recall.add_argument("--fingerprint", default="", help="标准化物理指纹（精准撞库）")
    p_recall.add_argument("--version", default="", help="当前设备系统版本（用于检测是否超出修复版本）")

    p_apply = sub.add_parser("apply", help="写入/更正查证地图并记录候选故障案例")
    p_apply.add_argument("--payload-json", required=True, help="JSON 文件路径或 JSON 字符串")
    p_apply.add_argument("--ticket", default="", help="来源单号")

    p_conf = sub.add_parser("confirm-case", help="人工确认候选案例转正为 confirmed")
    p_conf.add_argument("--case-id", type=int, required=True)

    p_rej = sub.add_parser("reject-case", help="软驳回误判案例（status=rejected，防重复提议）")
    p_rej.add_argument("--case-id", type=int, required=True)

    p_del = sub.add_parser("delete-case", help="物理删除故障案例")
    p_del.add_argument("--case-id", type=int, required=True)

    p_rb = sub.add_parser("rollback-map", help="回滚指定模块的查证地图到上一版")
    p_rb.add_argument("--entity", required=True)

    p_rec_base = sub.add_parser("record-baseline", help="带硬护栏沉淀一条 DUBAI 正常段基准（1 设备 1 票）")
    p_rec_base.add_argument("--payload-json", required=True, help="单条基准 JSON 文件路径或 JSON 字符串")
    p_rec_base.add_argument("--force-manual", action="store_true", help="人工复核样本，跳过自动护栏")

    p_q_base = sub.add_parser("baseline", help="按机型/版本/场景/外设查询跨机 P50/P75/P90 基准")
    p_q_base.add_argument("--model", required=True, help="机型标识，如 MatePad Pro 13.2")
    p_q_base.add_argument("--scenario", required=True, help="场景桶，如 screen_off_idle")
    p_q_base.add_argument("--version", default="", help="系统版本（可选，缺样本时自动回退跨版本）")
    p_q_base.add_argument("--peripheral", default="none", help="外设状态：none/stylus/keyboard/stylus+keyboard")
    p_q_base.add_argument("--min-samples", type=int, default=3, help="同版本最少样本数，不足时回退上层基准")

    p_ex_base = sub.add_parser("exclude-baseline", help="驳回或剔除基准样本（status=excluded）")
    p_ex_base.add_argument("--baseline-id", type=int, required=True)

    p_ap_base = sub.add_parser("approve-baseline", help="人工审核通过待审基准样本（status=active 生效）")
    p_ap_base.add_argument("--baseline-id", type=int, required=True)

    p_re_base = sub.add_parser("restore-baseline", help="恢复基准样本为 active")
    p_re_base.add_argument("--baseline-id", type=int, required=True)

    p_ls_base = sub.add_parser("list-baselines", help="列出指定状态的正常基准样本（默认查待人工审核 pending）")
    p_ls_base.add_argument("--status", default="pending", choices=["pending", "active", "excluded", "all"])
    p_ls_base.add_argument("--model", default="", help="按机型过滤（可选）")
    p_ls_base.add_argument("--scenario", default="", help="按场景桶过滤（可选）")

    sub.add_parser("export-md", help="刷新 Markdown 快照文件")

    args = parser.parse_args()
    if args.cmd == "init":
        conn = connect_db(args.db)
        export_markdown_snapshot(conn, args.snapshot)
        conn.close()
        print(json.dumps({"ok": True, "db": str(args.db), "snapshot": str(args.snapshot)}, ensure_ascii=False))
    elif args.cmd == "recall":
        print(
            json.dumps(
                cmd_recall(
                    args.db,
                    args.entities,
                    args.slot,
                    fingerprint=args.fingerprint,
                    current_version=args.version,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.cmd == "apply":
        payload = _load_json_arg(args.payload_json)
        print(json.dumps({"ok": True, **cmd_apply(args.db, args.snapshot, payload, args.ticket)}, ensure_ascii=False, indent=2))
    elif args.cmd == "confirm-case":
        print(json.dumps(cmd_set_case_status(args.db, args.snapshot, args.case_id, "confirmed"), ensure_ascii=False))
    elif args.cmd == "reject-case":
        print(json.dumps(cmd_set_case_status(args.db, args.snapshot, args.case_id, "rejected"), ensure_ascii=False))
    elif args.cmd == "delete-case":
        print(json.dumps(cmd_set_case_status(args.db, args.snapshot, args.case_id, "deleted"), ensure_ascii=False))
    elif args.cmd == "rollback-map":
        print(json.dumps(cmd_rollback_map(args.db, args.snapshot, args.entity), ensure_ascii=False))
    elif args.cmd == "record-baseline":
        rec = _load_json_arg(args.payload_json)
        print(json.dumps(cmd_record_baseline(args.db, rec, force_manual=args.force_manual), ensure_ascii=False, indent=2))
    elif args.cmd == "baseline":
        res = cmd_query_baseline(
            args.db,
            model_spec=args.model,
            scenario_bucket=args.scenario,
            os_version=args.version,
            peripheral_state=args.peripheral,
            min_samples_before_fallback=args.min_samples,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "exclude-baseline":
        print(json.dumps(cmd_set_baseline_status(args.db, args.baseline_id, "excluded"), ensure_ascii=False))
    elif args.cmd == "approve-baseline":
        print(json.dumps(cmd_set_baseline_status(args.db, args.baseline_id, "active"), ensure_ascii=False))
    elif args.cmd == "restore-baseline":
        print(json.dumps(cmd_set_baseline_status(args.db, args.baseline_id, "active"), ensure_ascii=False))
    elif args.cmd == "list-baselines":
        print(
            json.dumps(
                cmd_list_baselines(
                    args.db,
                    status=args.status,
                    model_spec=args.model,
                    scenario_bucket=args.scenario,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.cmd == "export-md":
        conn = connect_db(args.db)
        export_markdown_snapshot(conn, args.snapshot)
        conn.close()
        print(json.dumps({"ok": True, "snapshot": str(args.snapshot)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
