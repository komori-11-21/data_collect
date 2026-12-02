from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from .sqlite_utils import _normalize_thread_name, _open_readonly_sqlite


def _parse_json_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    try:
        parsed = json.loads(str(raw))
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return []


def resolve_memory_db(explicit: str | Path | None = None) -> Path | None:
    raw = explicit or os.environ.get("POWER_MEMORY_DB_PATH")
    if not raw:
        return None
    p = Path(raw)
    if p.exists() and p.is_file():
        return p.resolve()
    return None


def recall_power_memory(
    summary: dict[str, Any],
    *,
    memory_db: str | Path | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """纯只读撞库 power_memory.db（module_fault_cases + module_lookup_map），召回历史已结案/候选案例。"""
    db_path = resolve_memory_db(memory_db)
    if db_path is None:
        return []

    threads = summary.get("top_threads") or []
    if not threads:
        return []

    top = threads[0]
    proc = str(top.get("process_name") or "").strip()
    th = str(top.get("thread_name") or "").strip()
    norm_th = _normalize_thread_name(th)
    tid_key = str(top.get("tid"))

    slices_info = (summary.get("top_slices_by_tid") or {}).get(tid_key) or {}
    slice_names = [
        str(s.get("name") or "")
        for s in ((slices_info.get("by_duration") or [])[:5] + (slices_info.get("by_count") or [])[:5])
        if s.get("name")
    ]
    perf_names: list[str] = []
    for p in (summary.get("top_perf_symbols") or [])[:5]:
        if p.get("symbol"):
            perf_names.append(str(p["symbol"]))
        if p.get("business_caller"):
            perf_names.append(str(p["business_caller"]))

    search_terms = {
        x.lower()
        for x in [proc, th, norm_th, *slice_names, *perf_names]
        if x and len(x.strip()) >= 3 and x.strip() not in ("(unknown)", "(unnamed)")
    }
    if not search_terms:
        return []

    conn: sqlite3.Connection | None = None
    try:
        conn = _open_readonly_sqlite(db_path)
        cur = conn.cursor()
        tables = {
            str(r[0])
            for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "module_fault_cases" not in tables:
            return []

        # 可选：从 module_lookup_map 扩展实体别名
        entity_aliases: dict[str, set[str]] = {}
        if "module_lookup_map" in tables:
            try:
                for row in cur.execute(
                    "SELECT entity_key, aliases_and_tags, trace_keywords FROM module_lookup_map"
                ).fetchall():
                    ek = str(row["entity_key"] or "").strip()
                    if not ek:
                        continue
                    bag = {ek.lower()}
                    for kw in _parse_json_list(row["aliases_and_tags"]) + _parse_json_list(row["trace_keywords"]):
                        if len(kw) >= 3:
                            bag.add(kw.lower())
                    entity_aliases[ek.lower()] = bag
            except sqlite3.Error:
                pass

        rows = cur.execute(
            """
            SELECT case_id, entity_key, slot_category, case_title, symptom_in_db,
                   trigger_log_pattern, root_cause_detail, owner_team, status, hit_count, last_ticket_id
            FROM module_fault_cases
            WHERE status IN ('confirmed', 'candidate')
            ORDER BY CASE WHEN status = 'confirmed' THEN 0 ELSE 1 END, hit_count DESC, case_id DESC
            LIMIT 500
            """
        ).fetchall()

        proc_low = proc.lower()
        th_low = th.lower()
        scored: list[tuple[int, int, int, dict[str, Any]]] = []
        for r in rows:
            ek = str(r["entity_key"] or "").strip()
            ek_low = ek.lower()
            pat_low = str(r["trigger_log_pattern"] or "").lower()
            title_low = str(r["case_title"] or "").lower()
            symp_low = str(r["symptom_in_db"] or "").lower()
            cause_low = str(r["root_cause_detail"] or "").lower()
            aliases = entity_aliases.get(ek_low, {ek_low} if ek_low else set())

            score = 0
            reasons: list[str] = []

            if ek_low and (ek_low == proc_low or ek_low in proc_low or proc_low in ek_low):
                score += 50
                reasons.append(f"进程匹配 `{ek}`")
            elif ek_low and (ek_low == th_low or ek_low in th_low or th_low in ek_low):
                score += 40
                reasons.append(f"线程匹配 `{ek}`")
            else:
                for al in aliases:
                    if al and (al in proc_low or al in th_low):
                        score += 35
                        reasons.append(f"别名匹配 `{al}`")
                        break

            clue_hits = 0
            for term in search_terms:
                if term in (proc_low, th_low):
                    continue
                if term in pat_low or term in title_low or term in symp_low or term in cause_low:
                    clue_hits += 1
                    if clue_hits <= 2:
                        reasons.append(f"线索命中 `{term}`")
            score += min(45, clue_hits * 20)

            if score >= 35:
                st = str(r["status"] or "candidate")
                is_conf = 1 if st == "confirmed" else 0
                scored.append(
                    (
                        is_conf,
                        score,
                        int(r["hit_count"] or 0),
                        {
                            "case_id": int(r["case_id"]),
                            "entity_key": ek,
                            "slot_category": str(r["slot_category"] or ""),
                            "case_title": str(r["case_title"] or ""),
                            "root_cause_detail": str(r["root_cause_detail"] or ""),
                            "owner_team": str(r["owner_team"] or ""),
                            "status": st,
                            "hit_count": int(r["hit_count"] or 0),
                            "last_ticket_id": str(r["last_ticket_id"] or ""),
                            "match_score": score,
                            "match_reasons": reasons,
                        },
                    )
                )

        scored.sort(key=lambda item: (-item[0], -item[1], -item[2]))
        return [item[3] for item in scored[:limit]]
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()
