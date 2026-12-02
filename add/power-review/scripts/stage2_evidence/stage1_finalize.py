#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DUBAI 一阶段确定性收口器（stage1_finalize.py，零第三方依赖）。

将原本零散的一阶段动作收成 1 次本地命令，消除模型手拼指纹与漏查历史库风险：
  1. 确定性指纹生成（build_fingerprint）：清洗动态数字/PID/十六进制，固定槽位顺序；
  2. 历史正常基准自动联动（power_memory.db · dubai_normal_baselines）：
     - 无同机健康 Ref（或全程漏电）时自动拉取跨机 P50/P75/P90 顶上；
     - 若携带合格的同机 Ref 或正常豁免段，自动过硬护栏沉淀（1 设备 1 票）；
  3. A / B / C 硬分级撞库（power_memory.db · module_fault_cases & module_lookup_map）：
     - A 级（A_CONFIRMED_DIRECT_HIT）：精确指纹命中 + confirmed + 未超修复版本 -> 允许免深挖直转；
     - B 级（B_REGRESSION_OR_CANDIDATE）：修复后新回归（标红禁合旧单）/ candidate / 仅模块相似 -> 必须进二阶段；
     - C 级（C_NEW_ISSUE）：纯新问题 -> 打包《模块查证地图》Tag/跳板词/噪音词进 log_funnel.py 导航命令；
  4. 统一口径简要描述（summary）与三件套自动输出：
     - {output_dir}/result.json（100% 兼容看板 beta_runner.py）
     - {output_dir}/report.md（固定 3 段式大白话）
     - {output_dir}/report.html（套用 dubai_stage1_report_template.html 渲染单文件报告）
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parents[1]
MEMORY_DIR = SKILL_ROOT / "scripts" / "stage4_evolve"
HTML_TEMPLATE_PATH = SKILL_ROOT / "assets" / "templates" / "dubai_stage1_report_template.html"
MD_TEMPLATE_PATH = SKILL_ROOT / "assets" / "templates" / "dubai_stage1_report_template.md"
THRESHOLDS_PATH = SKILL_ROOT / "assets" / "config" / "thresholds.json"

if str(MEMORY_DIR) not in sys.path:
    sys.path.insert(0, str(MEMORY_DIR))

import memory_store as ms  # noqa: E402

_RE_HEX_TOKEN = re.compile(r"0x[0-9a-fA-F]+")
_RE_DYNAMIC_SUFFIX = re.compile(r"([_:/-]|^)\d{2,}\b")
_RE_PID_BRACKET = re.compile(r"\[\d+\]|\(\d+\)")
_RE_NON_SAFE = re.compile(r"[^a-zA-Z0-9._-]+")
_RE_FIRST_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")

_DEFAULT_THRESHOLDS: Dict[str, Dict[str, Any]] = {
    "slicing": {
        "level_pct_fallback_min_drop_pct": 2.0,
        "level_pct_fallback_min_duration_sec": 7200,
    },
    "screen_off": {
        "abnormal_i_real_ma": 20.0,
        "severe_i_real_ma": 35.0,
        "abnormal_drop_rate_pct_per_h": 0.3,
        "min_deep_sleep_pct": 80.0,
        "severe_low_deep_sleep_pct": 50.0,
        "min_ratio_vs_healthy_ref": 1.5,
        "min_delta_ma_vs_healthy_ref": 10.0,
    },
    "screen_on": {
        "abnormal_drop_rate_pct_per_h": 12.0,
        "abnormal_i_real_ma": 1000.0,
        "severe_i_real_ma": 1400.0,
        "abnormal_bg_share_pct": 25.0,
        "exemption_max_bg_share_pct": 15.0,
        "min_ratio_vs_healthy_ref": 1.4,
        "min_delta_ma_vs_healthy_ref": 200.0,
    },
    "sanity_checks": {
        "max_plausible_screen_off_ma": 500.0,
        "max_plausible_screen_on_ma": 5000.0,
        "max_plausible_share_pct": 105.0,
        "all_slices_abnormal_warning": True,
    },
    "simulation": {
        "blind_spot_coverage_pct": 35.0,
        "blind_spot_delta_explain_pct": 30.0,
    },
}


def load_thresholds() -> Dict[str, Dict[str, Any]]:
    """读取 assets/config/thresholds.json 并与内置默认值合并，避免代码与配置脱节。"""
    merged: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in _DEFAULT_THRESHOLDS.items()}
    try:
        if THRESHOLDS_PATH.is_file():
            raw = json.loads(THRESHOLDS_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for section, defaults in merged.items():
                    if isinstance(raw.get(section), dict):
                        defaults.update(raw[section])
    except Exception:
        pass
    return merged


_THRESHOLDS = load_thresholds()
BLIND_SPOT_EXPLAIN_THRESHOLD = float(_THRESHOLDS["simulation"].get("blind_spot_delta_explain_pct", 30.0))
SCREEN_OFF_REF_BAD_MA = float(_THRESHOLDS["screen_off"].get("severe_i_real_ma", 35.0))
SCREEN_ON_REF_BAD_MA = 900.0


def _to_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    m = _RE_FIRST_NUMBER.search(str(val))
    return float(m.group(0)) if m else None


def classify_slice(
    slice_item: Dict[str, Any],
    *,
    default_slice_type: str,
    ref_ma: Optional[float],
    thresholds: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[str, str]:
    """对单个切片独立评级：ref / exempt / normal / observe / abnormal，返回 (status, reason)。"""
    cfg = thresholds or load_thresholds()
    st_label = str(slice_item.get("slice_type") or slice_item.get("type") or default_slice_type or "")
    st_lower = st_label.lower()
    is_screen_on = ("亮" in st_label) or ("screen_on" in st_lower) or (
        ("灭" not in st_label and "screen_off" not in st_lower) and default_slice_type == "screen_on"
    )

    if slice_item.get("is_ref") or str(slice_item.get("status") or "").lower() == "ref" or "ref" in st_lower or "参照" in st_label:
        return "ref", str(slice_item.get("trigger_reason") or "低耗参照段")

    if slice_item.get("is_exempt") or str(slice_item.get("status") or "").lower() == "exempt":
        return "exempt", str(slice_item.get("exempt_reason") or slice_item.get("trigger_reason") or "正常使用豁免")

    explicit_status = str(slice_item.get("status") or "").strip().lower()
    if explicit_status in {"normal", "observe", "abnormal"}:
        return explicit_status, str(slice_item.get("trigger_reason") or slice_item.get("note") or "")

    real_ma = _to_float(slice_item.get("real_ma"))
    drop_rate = _to_float(slice_item.get("drop_pct_per_h") if slice_item.get("drop_pct_per_h") is not None else slice_item.get("drop_rate"))
    duration_min = _to_float(slice_item.get("duration_min") if slice_item.get("duration_min") is not None else slice_item.get("duration"))
    drop_pct = _to_float(slice_item.get("drop_pct"))
    ap_deep = _to_float(slice_item.get("ap_deep_sleep_pct"))
    bg_share = _to_float(slice_item.get("bg_share_pct"))
    note_str = str(slice_item.get("note") or "")
    is_pct_est = bool(slice_item.get("is_level_pct_estimate")) or ("估算值" in note_str)

    slicing_cfg = cfg["slicing"]
    off_cfg = cfg["screen_off"]
    on_cfg = cfg["screen_on"]

    # 仅靠整数电量 % 估算的短切片保护：避免平板 1% 整数跳变在短时长内被放大成假异常
    if is_pct_est:
        est_drop = drop_pct
        if est_drop is None and drop_rate is not None and duration_min is not None and duration_min > 0:
            est_drop = drop_rate * (duration_min / 60.0)
        min_drop_pct = float(slicing_cfg.get("level_pct_fallback_min_drop_pct", 2.0))
        min_dur_sec = float(slicing_cfg.get("level_pct_fallback_min_duration_sec", 7200))
        short_and_tiny = (
            est_drop is not None
            and est_drop < min_drop_pct
            and (duration_min is None or duration_min * 60.0 < min_dur_sec)
        )
        if short_and_tiny:
            if is_screen_on and (bg_share is None or bg_share <= float(on_cfg.get("abnormal_bg_share_pct", 25.0))):
                return "observe", f"整数电量%估算仅掉约 {est_drop:.1f}%（<{min_drop_pct:.0f}%），精度不足待观察"
            if (not is_screen_on) and (ap_deep is None or ap_deep >= float(off_cfg.get("severe_low_deep_sleep_pct", 50.0))):
                return "observe", f"整数电量%估算仅掉约 {est_drop:.1f}%（<{min_drop_pct:.0f}%），精度不足待观察"

    if not is_screen_on:
        abn_ma = float(off_cfg.get("abnormal_i_real_ma", 20.0))
        severe_ma = float(off_cfg.get("severe_i_real_ma", 35.0))
        abn_drop = float(off_cfg.get("abnormal_drop_rate_pct_per_h", 0.3))
        min_sleep = float(off_cfg.get("min_deep_sleep_pct", 80.0))
        severe_sleep = float(off_cfg.get("severe_low_deep_sleep_pct", 50.0))
        min_ratio = float(off_cfg.get("min_ratio_vs_healthy_ref", 1.5))
        min_delta = float(off_cfg.get("min_delta_ma_vs_healthy_ref", 10.0))

        # 绝对硬红线（防全程漏电或极差休眠被漏抓）
        if real_ma is not None and real_ma > severe_ma:
            return "abnormal", f"灭屏均流 {real_ma:.1f} mA 超过绝对硬红线 {severe_ma:.0f} mA"
        if ap_deep is not None and ap_deep < severe_sleep:
            return "abnormal", f"AP 深睡率 {ap_deep:.1f}% 严重偏低（<{severe_sleep:.0f}%）"

        hit_ma = (real_ma is not None and real_ma > abn_ma) or (
            real_ma is None and drop_rate is not None and drop_rate > abn_drop
        )
        hit_sleep = ap_deep is not None and ap_deep < min_sleep
        has_healthy_ref = ref_ma is not None and 0 < ref_ma <= severe_ma

        if has_healthy_ref:
            if hit_ma or hit_sleep:
                if real_ma is not None and (real_ma / ref_ma) >= min_ratio and (real_ma - ref_ma) >= min_delta:
                    return (
                        "abnormal",
                        f"均流 {real_ma:.1f} mA 较健康 Ref（{ref_ma:.1f} mA）抬升 {real_ma / ref_ma:.1f}x（+{real_ma - ref_ma:.1f} mA）",
                    )
                if hit_sleep:
                    return "observe", f"AP 深睡率 {ap_deep:.1f}% 略低于 {min_sleep:.0f}%，但均流较 Ref 未明显抬升"
                return "normal", f"虽略超初版线，但较同机健康 Ref（{ref_ma:.1f} mA）未明显抬升"
            return "normal", "灭屏均流与休眠指标正常"

        # 无健康 Ref（全库仅 1 段或全程漏电）
        if hit_ma:
            if real_ma is not None:
                return "abnormal", f"灭屏均流 {real_ma:.1f} mA > {abn_ma:.0f} mA（无健康 Ref 可抵消）"
            return "abnormal", f"灭屏掉电率 {drop_rate:.2f}%/h > {abn_drop:.1f}%/h（无健康 Ref 可抵消）"
        if hit_sleep:
            return "observe", f"AP 深睡率 {ap_deep:.1f}% < {min_sleep:.0f}%，但均流未超红线"
        return "normal", "灭屏指标正常"

    # 亮屏判定
    abn_ma = float(on_cfg.get("abnormal_i_real_ma", 1000.0))
    severe_ma = float(on_cfg.get("severe_i_real_ma", 1400.0))
    abn_drop = float(on_cfg.get("abnormal_drop_rate_pct_per_h", 12.0))
    abn_bg = float(on_cfg.get("abnormal_bg_share_pct", 25.0))
    min_ratio = float(on_cfg.get("min_ratio_vs_healthy_ref", 1.4))
    min_delta = float(on_cfg.get("min_delta_ma_vs_healthy_ref", 200.0))

    if bg_share is not None and bg_share > abn_bg:
        return "abnormal", f"亮屏无关后台占比 {bg_share:.1f}% > {abn_bg:.0f}%"
    if real_ma is not None and real_ma > severe_ma:
        return "abnormal", f"亮屏均流 {real_ma:.1f} mA 超过绝对硬红线 {severe_ma:.0f} mA"

    hit_power = (real_ma is not None and real_ma > abn_ma) or (
        real_ma is None and drop_rate is not None and drop_rate > abn_drop
    )
    has_healthy_ref = ref_ma is not None and 0 < ref_ma <= SCREEN_ON_REF_BAD_MA
    if hit_power:
        if has_healthy_ref:
            if real_ma is not None and (real_ma / ref_ma) >= min_ratio and (real_ma - ref_ma) >= min_delta:
                return (
                    "abnormal",
                    f"亮屏均流 {real_ma:.1f} mA 较健康 Ref（{ref_ma:.1f} mA）抬升 {real_ma / ref_ma:.1f}x（+{real_ma - ref_ma:.1f} mA）",
                )
            return "normal", f"亮屏耗电较同场景健康 Ref（{ref_ma:.1f} mA）未见明显抬升"
        if real_ma is not None:
            return "abnormal", f"亮屏均流 {real_ma:.1f} mA > {abn_ma:.0f} mA（无健康 Ref 可抵消）"
        return "abnormal", f"亮屏掉电率 {drop_rate:.1f}%/h > {abn_drop:.0f}%/h（无健康 Ref 可抵消）"
    return "normal", "亮屏均流与后台占比正常"


def run_sanity_checks(
    *,
    slice_type: str,
    target_ma: float,
    ap_deep_sleep_pct: Optional[float],
    bg_share_pct: Optional[float],
    evaluated_slices: List[Dict[str, Any]],
    thresholds: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    """判异常前 4 项理智检查：拦住单位差 1000 倍、充电没滤掉、累计表误用 SUM、以及全段变红。"""
    cfg = (thresholds or load_thresholds())["sanity_checks"]
    warnings: List[str] = []
    max_ma = float(
        cfg.get("max_plausible_screen_on_ma", 5000.0)
        if slice_type == "screen_on"
        else cfg.get("max_plausible_screen_off_ma", 500.0)
    )
    max_share = float(cfg.get("max_plausible_share_pct", 105.0))

    if target_ma < 0:
        warnings.append(f"目标段均流为负值（{target_ma:.1f} mA），请检查是否混入充电时段或放电电流符号方向取反。")
    elif target_ma > max_ma:
        warnings.append(
            f"目标段均流 {target_ma:.1f} mA 超过合理量级上限（{max_ma:.0f} mA），请优先检查时间单位（ms/us→s）或电量单位（uAh→mAh/mAs）是否差 1000/3600 倍，以及是否漏滤充电段。"
        )

    if ap_deep_sleep_pct is not None and (ap_deep_sleep_pct < 0 or ap_deep_sleep_pct > max_share):
        warnings.append(f"AP 深睡率 {ap_deep_sleep_pct:.1f}% 超出 0~100% 合理范围，请检查累计表是否误用 SUM() 而非段末减段初。")
    if bg_share_pct is not None and (bg_share_pct < 0 or bg_share_pct > max_share):
        warnings.append(f"后台耗电占比 {bg_share_pct:.1f}% 超出 0~100% 合理范围，请检查累计表是否误用 SUM()。")

    non_ref = [s for s in evaluated_slices if s.get("status") != "ref"]
    if cfg.get("all_slices_abnormal_warning", True) and len(non_ref) >= 2:
        if all(s.get("status") == "abnormal" for s in non_ref):
            warnings.append(
                f"全部 {len(non_ref)} 个非参照切片均被判为异常：请先复核充电态枚举过滤、单位换算及初版阈值是否偏严；确认数据无误后再按整机全程漏电排查。"
            )
    return warnings


def normalize_entity_token(raw: str) -> str:
    """将锁名/包名/进程名/IRQ 清洗为稳定的指纹段（剔除 PID、十六进制和尾部动态数字）。"""
    s = str(raw or "").strip()
    if not s:
        return "unknown"
    s = _RE_HEX_TOKEN.sub("", s)
    s = _RE_PID_BRACKET.sub("", s)
    # 剥离如 SyncLock_1234 / alarm:99812 末尾动态数字，保留包名版本号之外的稳定骨架
    s = _RE_DYNAMIC_SUFFIX.sub("", s)
    s = _RE_NON_SAFE.sub("_", s).strip("._-").lower()
    return s[:64] or "unknown"


def build_fingerprint(
    *,
    slice_type: str,
    slot_category: str,
    primary_entity: str,
    secondary_entity: str = "",
    is_exempt: bool = False,
    exempt_reason: str = "",
    delta_explain_pct: Optional[float] = None,
    ap_deep_sleep_pct: Optional[float] = None,
) -> str:
    """按固定确定性语法生成标准化物理指纹，保证跨设备聚类与撞库 100% 一致。"""
    st = "screen_on" if str(slice_type or "").strip().lower() == "screen_on" else "screen_off"
    if is_exempt:
        reason_slug = normalize_entity_token(exempt_reason or "normal_usage")
        return f"{st}|exempt:{reason_slug}"

    cat = ms.normalize_slot_category(slot_category)
    ent = normalize_entity_token(primary_entity)
    sub = normalize_entity_token(secondary_entity) if secondary_entity.strip() else ""

    # 低覆盖率物理静默矛盾（灭屏高深睡且解释率 < 30%）固定打标
    if (
        st == "screen_off"
        and delta_explain_pct is not None
        and float(delta_explain_pct) < BLIND_SPOT_EXPLAIN_THRESHOLD
    ):
        cat = "off_blindspot"
        parts = [st, cat, "delta_explain_lt_30", ent]
        if sub and sub != ent:
            parts.append(f"sub:{sub}")
        return "|".join(parts)

    parts = [st, cat, ent]
    if sub and sub != ent:
        parts.append(f"sub:{sub}")
    return "|".join(parts)


def evaluate_recall_grade(
    *,
    recall_res: Dict[str, Any],
    fingerprint: str,
    slot_category: str,
    primary_entity: str,
) -> Dict[str, Any]:
    """对知识库召回结果执行 A / B / C 硬分级，防止误免深挖或漏放修复后回归。"""
    fp_matches = recall_res.get("fingerprint_matches") or []
    recalled_modules = recall_res.get("recalled_modules") or []
    norm_slot = ms.normalize_slot_category(slot_category)

    # 1) 精确指纹命中
    if fp_matches:
        # 优先检查 confirmed
        confirmed = [c for c in fp_matches if c.get("status") == "confirmed"]
        if confirmed:
            top = confirmed[0]
            if top.get("post_fix_regression"):
                return {
                    "grade": "B",
                    "code": "B_POST_FIX_REGRESSION",
                    "label": "B 级 · 疑似修复后新回归（禁合旧单）",
                    "tone": "critical",
                    "can_skip_deep_log": False,
                    "matched_case": top,
                    "warning": top.get("hit_warning")
                    or "当前版本已高于历史修复版本却复现相同指纹，禁止免查日志直接合单！",
                }
            return {
                "grade": "A",
                "code": "A_CONFIRMED_DIRECT_HIT",
                "label": f"A 级 · 精准撞库（已转正 #{top.get('case_id')}）",
                "tone": "good",
                "can_skip_deep_log": True,
                "matched_case": top,
                "warning": "",
            }

        # 指纹命中但尚未转正（candidate）
        top_cand = fp_matches[0]
        return {
            "grade": "B",
            "code": "B_CANDIDATE_MATCH",
            "label": f"B 级 · 命中待确认候选 (#{top_cand.get('case_id')})",
            "tone": "warning",
            "can_skip_deep_log": False,
            "matched_case": top_cand,
            "warning": "仅命中未转正的 candidate 候选案例，不可免查日志直接定责，供二阶段优先核实。",
        }

    # 2) 模块 + 问题分类相似命中（非精确指纹）
    similar_cases: List[Dict[str, Any]] = []
    for mod in recalled_modules:
        for c in mod.get("fault_cases") or []:
            if c.get("status") != "rejected" and ms.normalize_slot_category(c.get("slot_category")) == norm_slot:
                similar_cases.append(c)
    if similar_cases:
        similar_cases.sort(key=lambda x: (0 if x.get("status") == "confirmed" else 1, -int(x.get("hit_count") or 0)))
        top_sim = similar_cases[0]
        return {
            "grade": "B",
            "code": "B_MODULE_SLOT_SIMILAR",
            "label": f"B 级 · 同模块相似案例 (#{top_sim.get('case_id')})",
            "tone": "warning",
            "can_skip_deep_log": False,
            "matched_case": top_sim,
            "warning": "仅模块和问题分类相似（物理指纹不同），可能为新死法，需经二阶段日志核实。",
        }

    # 3) 纯新问题（但可能命中《模块查证地图》）
    has_map = any(m.get("lookup_map") for m in recalled_modules)
    return {
        "grade": "C",
        "code": "C_NEW_ISSUE",
        "label": "C 级 · 新问题（已带查证攻略）" if has_map else "C 级 · 全新未知问题",
        "tone": "blue" if has_map else "warning",
        "can_skip_deep_log": False,
        "matched_case": None,
        "warning": "",
    }


def _collect_lookup_hints(recall_res: Dict[str, Any]) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    trace_kws: List[str] = []
    noise_kws: List[str] = []
    memories_for_html: List[Dict[str, Any]] = []

    for mod in recall_res.get("recalled_modules") or []:
        lm = mod.get("lookup_map")
        if lm:
            tags = lm.get("aliases_and_tags") or []
            traces = lm.get("trace_keywords") or []
            noises = lm.get("noise_keywords") or []
            trace_kws.extend(tags)
            trace_kws.extend(traces)
            noise_kws.extend(noises)
            memories_for_html.append(
                {
                    "table": "表 1 · 模块查证地图（已验证）",
                    "badge_tone": "blue",
                    "title": f"{lm.get('entity_key')} ({lm.get('entity_type', 'module')})",
                    "meta": f"日志源：{lm.get('log_source_hint', 'hilog')} · 更新：{lm.get('updated_at', '-')}",
                    "content": (
                        f"别名/Tag：{', '.join(tags) or '-'}；"
                        f"追责词：{', '.join(traces) or '-'}；"
                        f"跳过噪音词：{', '.join(noises) or '-'}。"
                        + (f" 正常规律：{lm.get('normal_baseline_note')}" if lm.get("normal_baseline_note") else "")
                    ),
                }
            )
        for c in mod.get("fault_cases") or []:
            is_conf = c.get("status") == "confirmed"
            fixed_str = f" · 修复版本：{c['fixed_in_version']}" if c.get("fixed_in_version") else ""
            warn_str = f" 【警告：{c['hit_warning']}】" if c.get("hit_warning") else ""
            memories_for_html.append(
                {
                    "table": f"表 2 · 故障死法库（{'confirmed 已转正' if is_conf else 'candidate 待确认'}）",
                    "badge_tone": "critical" if c.get("post_fix_regression") else ("good" if is_conf else "warning"),
                    "title": f"#{c.get('case_id')} {c.get('case_title')}",
                    "meta": f"责任团队：{c.get('owner_team') or '待定'} · 命中 {c.get('hit_count', 1)} 次{fixed_str}",
                    "content": f"特征：{c.get('trigger_log_pattern')}。根因：{c.get('root_cause_detail')}{warn_str}",
                }
            )

    return list(dict.fromkeys(trace_kws)), list(dict.fromkeys(noise_kws)), memories_for_html


def _build_fixed_summary(
    *,
    slice_type: str,
    target_ma: float,
    ref_ma: Optional[float],
    ref_source_short: str,
    ratio: Optional[float],
    ap_deep_sleep_pct: Optional[float],
    bg_share_pct: Optional[float],
    delta_explain_pct: Optional[float],
    primary_entity: str,
    slot_label: str,
    disposition_short: str,
) -> str:
    """按固定口径拼接一句话事实摘要，确保每台设备关键数值齐全、10 秒可读。"""
    st_zh = "亮屏" if slice_type == "screen_on" else "灭屏"
    parts = [f"{st_zh}真实均流 {target_ma:.1f} mA"]
    if ref_ma and ref_ma > 0 and ratio:
        parts[-1] += f"（{ref_source_short} {ref_ma:.1f} mA 的 {ratio:.1f} 倍）"
    if slice_type == "screen_off" and ap_deep_sleep_pct is not None:
        parts.append(f"AP 深睡率 {ap_deep_sleep_pct:.1f}%")
    elif slice_type == "screen_on" and bg_share_pct is not None:
        parts.append(f"无关后台占比 {bg_share_pct:.1f}%")
    if delta_explain_pct is not None:
        cov_note = "（<30% 疑似硬件/外设暗电流）" if delta_explain_pct < BLIND_SPOT_EXPLAIN_THRESHOLD else ""
        parts.append(f"增量解释率 {delta_explain_pct:.1f}%{cov_note}")
    if primary_entity:
        parts.append(f"头号对象 {primary_entity}（{slot_label}）")
    parts.append(disposition_short)
    return "，".join(parts) + "。"


def _build_template_view_data(result_payload: Dict[str, Any]) -> Dict[str, Any]:
    """将统一 result.json（无论来自 stage1_finalize 还是旧版 mock/CLI）转换为 HTML 模板数据对象。"""
    # 若本身已带有完整 _html_view，直接返回
    if isinstance(result_payload.get("_html_view"), dict):
        return result_payload["_html_view"]

    device_id = str(result_payload.get("device_id") or "UNKNOWN")
    stat_date = str(result_payload.get("stat_date") or "-")
    model_spec = str(result_payload.get("model_spec") or "平板 Beta 设备")
    os_version = str(result_payload.get("os_version") or "-")
    user_feedback = str(result_payload.get("user_feedback") or "")
    skill_name = str(result_payload.get("skill_name") or result_payload.get("skill_id") or "power-review")

    metrics = result_payload.get("metrics") or {}
    target_ma = float(metrics.get("target_real_ma") or 0.0)
    ref_ma = metrics.get("ref_real_ma")
    ref_ma_f = float(ref_ma) if ref_ma is not None else None
    ratio = metrics.get("multiple_vs_ref")
    if ratio is None and ref_ma_f and ref_ma_f > 0:
        ratio = round(target_ma / ref_ma_f, 2)
    explain_pct = metrics.get("delta_explain_pct")
    explain_f = float(explain_pct) if explain_pct is not None else None
    ap_deep = metrics.get("ap_deep_sleep_pct")
    bg_share = metrics.get("bg_share_pct")

    power_verdict = str(result_payload.get("power_verdict") or "待判定")
    attr_status = str(result_payload.get("attribution_status") or "待精选日志深挖")
    deep_advice = str(result_payload.get("deep_log_advice") or "建议深挖")
    confidence = str(result_payload.get("confidence") or "初筛")
    owner_team = result_payload.get("owner_team")
    fingerprint = str(result_payload.get("fingerprint") or "-")
    summary = str(result_payload.get("summary") or "")
    transfer_comment = result_payload.get("transfer_comment")
    anomalies = result_payload.get("anomalies") or []
    first_anom = anomalies[0] if anomalies else {}
    primary_entity = str(first_anom.get("entity") or "未指定")
    slice_type_raw = str(first_anom.get("slice_type") or "灭屏")
    is_screen_on = "亮" in slice_type_raw or slice_type_raw.lower() == "screen_on"

    grade_info = result_payload.get("recall_grade") or {}
    baseline_ref = result_payload.get("baseline_ref") or {}
    ref_source_label = ""
    if baseline_ref.get("used_cross_device_baseline"):
        ref_source_label = f"参照基线：跨机 P50（{baseline_ref.get('distinct_devices', 0)} 台设备）"
    elif ref_ma_f is not None:
        ref_source_label = "参照基线：同机正常 Ref 段"

    if power_verdict == "正常耗电":
        tone = "good"
    elif power_verdict == "待观察":
        tone = "warning"
    elif grade_info.get("grade") == "A":
        tone = "blue"
    elif grade_info.get("code") == "B_POST_FIX_REGRESSION":
        tone = "critical"
    elif explain_f is not None and explain_f < BLIND_SPOT_EXPLAIN_THRESHOLD:
        tone = "warning"
    else:
        tone = "critical"

    sanity_warnings = result_payload.get("sanity_warnings") or []
    alert = None
    if sanity_warnings:
        alert = {
            "tone": "warning",
            "title": "口径自检提醒（先确认数字没算偏）",
            "text": "；".join(str(w) for w in sanity_warnings),
        }
    elif grade_info.get("code") == "B_POST_FIX_REGRESSION":
        alert = {
            "tone": "critical",
            "title": "修复后新回归红牌告警（禁止免查日志合旧单）",
            "text": grade_info.get("warning") or "当前版本已高于历史修复版本，必须进二阶段查日志确认新引入原因。",
        }
    elif explain_f is not None and explain_f < BLIND_SPOT_EXPLAIN_THRESHOLD and power_verdict == "异常偏高":
        alert = {
            "tone": "critical",
            "title": f"低覆盖率暗电流盲区预警（增量解释率 {explain_f:.1f}% < 30% 红线）",
            "text": "软件模型仅能解释极少部分增量耗电，高度疑似未建模外设（手写笔/PogoPin）或硬件底电流漏电，请勿盲目排查上层软件进程。",
        }
    elif grade_info.get("grade") == "A" and power_verdict == "异常偏高":
        alert = {
            "tone": "good",
            "title": "已触发 A 级精准撞库免深挖出口",
            "text": "物理指纹精确命中知识库已转正案例且版本未超修复基线，可直接复制下方转单评语合单，节省二阶段翻日志耗时。",
        }
    elif power_verdict == "正常耗电":
        is_exempt_view = "豁免" in attr_status
        alert = {
            "tone": "good",
            "title": "命中正常使用白名单豁免" if is_exempt_view else "未见明显功耗异常",
            "text": (
                "已核验无明显无关后台拖累，可直接复制下方说明关单。"
                if is_exempt_view
                else "全部有效切片均未超出异常红线与基线抬升门槛，无需进入二阶段查日志。"
            ),
        }
    elif power_verdict == "待观察":
        alert = {
            "tone": "warning",
            "title": "数据精度不足或轻微波动（暂不判异常）",
            "text": "当前切片未达到异常红线（如仅靠整数电量%估算且掉电<2%），建议拉长采样或核对 mAh 真值后再决定是否深挖。",
        }

    kpis = [
        {
            "label": "目标段真实均流 (I_real)",
            "value": f"{target_ma:.1f} mA",
            "sub": (
                f"{'跨机 P50' if baseline_ref.get('used_cross_device_baseline') else '同机 Ref'} "
                f"{ref_ma_f:.1f} mA（{ratio:.1f}x）"
                if ref_ma_f
                else "无可用参照段"
            ),
            "tone": "good" if power_verdict == "正常耗电" else "critical",
        },
        {
            "label": "无关后台陪跑占比" if is_screen_on else "AP 深度休眠率",
            "value": (
                f"{float(bg_share):.1f}%"
                if (is_screen_on and bg_share is not None)
                else (f"{float(ap_deep):.1f}%" if (not is_screen_on and ap_deep is not None) else "无数据")
            ),
            "sub": "亮屏白名单硬前提 < 15%" if is_screen_on else "灭屏健康线 >= 80%",
            "tone": "blue",
        },
        {
            "label": "增量解释率 / 覆盖率",
            "value": f"{explain_f:.1f}%" if explain_f is not None else "无数据",
            "sub": (
                "< 30% · 疑似硬件/外设暗电流"
                if (explain_f is not None and explain_f < BLIND_SPOT_EXPLAIN_THRESHOLD)
                else ">= 30% · 软件侧可解释"
            ),
            "tone": "critical" if (explain_f is not None and explain_f < BLIND_SPOT_EXPLAIN_THRESHOLD) else "good",
        },
        {
            "label": "头号嫌疑对象 / 去向",
            "value": str(owner_team or primary_entity),
            "sub": f"分级：{grade_info.get('label') or deep_advice}",
            "tone": "blue" if owner_team else "warning",
        },
    ]

    comp_rows = []
    for r in result_payload.get("comparison_rows") or []:
        change = str(r.get("change") or r.get("diff") or "")
        row_tone = "up" if ("+" in change or "异常" in change or "突增" in change or "x" in change) else "muted"
        comp_rows.append(
            {
                "dim": str(r.get("dim") or "对比指标"),
                "entity": str(r.get("entity") or ""),
                "target": str(r.get("target_value") or r.get("target") or ""),
                "ref": str(r.get("ref_value") or r.get("ref") or ""),
                "diff": change,
                "tone": row_tone,
                "highlight": row_tone == "up",
            }
        )

    slices_out = []
    abnormal_seen = 0
    for idx, s in enumerate(result_payload.get("slices") or []):
        st_label = str(s.get("slice_type") or s.get("type") or "")
        st_status = str(s.get("status") or "").strip().lower()
        is_ref = st_status == "ref" or "ref" in st_label.lower() or "参照" in st_label

        if is_ref:
            tag, tag_tone, row_class = "Ref 参照段", "good", "row-ref"
        elif st_status == "normal":
            tag, tag_tone, row_class = "正常", "good", ""
        elif st_status == "exempt":
            tag, tag_tone, row_class = "正常豁免", "good", ""
        elif st_status == "observe":
            tag, tag_tone, row_class = "待观察", "blue", ""
        elif st_status == "abnormal":
            if abnormal_seen == 0:
                tag, tag_tone, row_class = "主异常段", "critical", "row-highlight"
            else:
                tag, tag_tone, row_class = "异常段", "warning", ""
            abnormal_seen += 1
        else:
            # 向下兼容未带 status 的历史 mock result.json
            if power_verdict == "正常耗电":
                tag, tag_tone, row_class = "正常豁免", "good", ""
            elif power_verdict == "待观察":
                tag, tag_tone, row_class = "待观察", "blue", ""
            elif idx == 0:
                tag, tag_tone, row_class = "主异常段", "critical", "row-highlight"
            else:
                tag, tag_tone, row_class = "次要切片", "warning", ""

        note_parts = [str(s.get("note") or "").strip(), str(s.get("trigger_reason") or "").strip()]
        note_text = "；".join(dict.fromkeys(p for p in note_parts if p))
        slices_out.append(
            {
                "type": st_label,
                "window": str(s.get("time_window") or s.get("window") or "-"),
                "duration": f"{s.get('duration_min')} min" if s.get("duration_min") is not None else str(s.get("duration") or "-"),
                "real_ma": f"{s.get('real_ma')} mA" if isinstance(s.get("real_ma"), (int, float)) else str(s.get("real_ma") or "-"),
                "drop_rate": f"{s.get('drop_pct_per_h')}%/h" if s.get("drop_pct_per_h") is not None else str(s.get("drop_rate") or "-"),
                "tag": tag,
                "tag_tone": tag_tone,
                "note": note_text,
                "row_class": row_class,
            }
        )

    nav_data = result_payload.get("next_step_nav") or {
        "action_summary": deep_advice,
        "log_window": str(first_anom.get("time_window") or "以异常切片起止前移 10 分钟为准"),
        "keywords": [primary_entity] if primary_entity != "未指定" else ["待补充"],
        "grep_cmd": None,
        "hiperf_cmd": None,
    }

    plain_bullets = result_payload.get("plain_bullets") or [
        f"<strong>核心摘要</strong>：{html_lib.escape(summary)}",
    ]

    slices_summary = _format_slices_summary(slices_out)
    baseline_notice = _build_baseline_notice(baseline_ref.get("recorded_normal_sample"))

    return {
        "meta": {
            "device_id": device_id,
            "stat_date": stat_date,
            "model_spec": model_spec,
            "version": os_version,
            "user_feedback": user_feedback,
            "analysis_stage": "dubai_only",
            "skill_name": skill_name,
        },
        "verdict": {
            "tone": tone,
            "power_verdict": power_verdict,
            "attribution_status": attr_status,
            "deep_log_advice": deep_advice,
            "confidence": confidence,
            "owner_team": owner_team,
            "match_grade_label": grade_info.get("label") or "",
            "match_grade_tone": grade_info.get("tone") or "muted",
            "ref_source_label": ref_source_label,
            "headline": result_payload.get("headline") or summary or f"{device_id} 一阶段 DUBAI 快筛结论",
            "summary": summary,
            "fingerprint": fingerprint,
            "cluster_hint": "按此标准化指纹聚类，每簇仅需挑 1 台代表机进入二阶段翻日志",
            "alert": alert,
            "transfer_comment": transfer_comment,
        },
        "baseline_notice": baseline_notice,
        "kpis": kpis,
        "slice_tag": (
            f"主异常段：{first_anom.get('time_window', '-')}（{slice_type_raw}）"
            if anomalies
            else (f"全部切片正常（{slices_summary}）" if power_verdict == "正常耗电" else slices_summary)
        ),
        "plain_bullets": plain_bullets,
        "boundary_note": (
            "<strong>一阶段能力边界</strong>：本报告仅基于 DUBAI 数据库与历史知识库生成，未读取设备日志。"
            "未达 A 级精准撞库或正常豁免的异常，需经二阶段 <code>deep_log</code> 查日志实锤代码级根因。"
        ),
        "next_step_tag": f"出口：{deep_advice}",
        "nav": nav_data,
        "compare_meta": ref_source_label or "Target vs Ref 核心对比",
        "comparison_rows": comp_rows,
        "slices_summary": slices_summary,
        "slices": slices_out,
        "slot_title": "亮屏 8 维槽位自检清单" if is_screen_on else "灭屏 7 维槽位自检清单",
        "slots": result_payload.get("slots") or [],
        "memories": result_payload.get("recalled_memories_view") or [],
    }


def _format_slices_summary(slices_out: List[Dict[str, Any]]) -> str:
    if not slices_out:
        return "暂无有效放电切片"
    counts = {"正常": 0, "正常豁免": 0, "Ref": 0, "待观察": 0, "异常": 0}
    for s in slices_out:
        tag = str(s.get("tag") or "")
        if "Ref" in tag:
            counts["Ref"] += 1
        elif "异常" in tag:
            counts["异常"] += 1
        elif "待观察" in tag:
            counts["待观察"] += 1
        elif "豁免" in tag:
            counts["正常豁免"] += 1
        else:
            counts["正常"] += 1
    parts = [f"共 {len(slices_out)} 段"]
    for label, cnt in counts.items():
        if cnt > 0:
            parts.append(f"{label} {cnt}")
    return "：".join([parts[0], " · ".join(parts[1:])]) if len(parts) > 1 else parts[0]


def _build_baseline_notice(record_result: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(record_result, dict):
        return None
    if record_result.get("ok") and isinstance(record_result.get("baseline"), dict):
        b = record_result["baseline"]
        bid = b.get("baseline_id")
        st = str(b.get("status") or "pending")
        real_ma = b.get("real_ma")
        dur_min = round(int(b.get("duration_sec") or 0) / 60.0)
        if st == "pending":
            return {
                "tone": "blue",
                "title": f"已自动沉淀 1 条正常基准候选（#{bid} · 状态：待人工审核）",
                "text": (
                    f"已自动提取本机合格正常段（{real_ma} mA / 时长 {dur_min} min），通过防污染护栏并写入 power_memory.db。"
                    "人工审核通过前不会参与跨机基线计算；请在看板「DUBAI 正常基线 → 待人工审核」点击通过，或运行下方命令："
                ),
                "approve_cmd": f"python .claude/skills/power-review/scripts/stage4_evolve/memory_store.py approve-baseline --baseline-id {bid}",
            }
        if st == "active":
            return {
                "tone": "good",
                "title": f"正常基准样本 #{bid} 已处于生效中（active）",
                "text": f"本机同条件基准（{real_ma} mA / {dur_min} min）已由人工审核生效，本次仅刷新实测数值并保留生效状态。",
                "approve_cmd": "",
            }
    if record_result.get("rejected"):
        reasons = "；".join(str(x) for x in (record_result.get("reasons") or []))
        return {
            "tone": "warning",
            "title": "本次未沉淀进正常基线库（防污染护栏已拦截）",
            "text": f"拦截原因：{reasons or '未满足正常基线入库条件'}。",
            "approve_cmd": "",
        }
    return None


def _extract_auto_baseline_candidate(
    *,
    input_data: Dict[str, Any],
    evaluated_slices: List[Dict[str, Any]],
    overall_status: str,
    slice_type: str,
    target_ma: float,
    ap_deep_f: Optional[float],
    bg_share_f: Optional[float],
    sanity_warnings: List[str],
) -> Optional[Dict[str, Any]]:
    """无口径自检告警时，自动从合格的 Ref 段或正常段中提取 1 条待审核正常基线候选。"""
    if sanity_warnings:
        return None
    if isinstance(input_data.get("normal_ref_sample"), dict):
        return dict(input_data["normal_ref_sample"])

    min_dur_min = 10.0 if slice_type == "screen_on" else 30.0
    candidates: List[Tuple[int, float, Dict[str, Any]]] = []
    for s in evaluated_slices:
        st = str(s.get("status") or "").lower()
        if st not in {"ref", "normal", "exempt"}:
            continue
        if bool(s.get("is_level_pct_estimate")) or ("估算值" in str(s.get("note") or "")):
            continue
        real_ma = _to_float(s.get("real_ma"))
        if real_ma is None or real_ma <= 0:
            continue
        dur_min = _to_float(s.get("duration_min") if s.get("duration_min") is not None else s.get("duration"))
        if dur_min is None or dur_min < min_dur_min:
            continue
        priority = 0 if st == "ref" else (1 if st == "normal" else 2)
        candidates.append((priority, real_ma, s))

    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]))
        _, real_ma, chosen = candidates[0]
        dur_min = _to_float(chosen.get("duration_min") if chosen.get("duration_min") is not None else chosen.get("duration")) or min_dur_min
        drop_rate = _to_float(chosen.get("drop_pct_per_h") if chosen.get("drop_pct_per_h") is not None else chosen.get("drop_rate"))
        ch_deep = _to_float(chosen.get("ap_deep_sleep_pct"))
        ch_bg = _to_float(chosen.get("bg_share_pct"))
        ch_cov = _to_float(chosen.get("sim_coverage_pct"))
        st = str(chosen.get("status") or "ref").lower()
        return {
            "sample_source": "auto_exempt" if st == "exempt" else "auto_ref",
            "duration_sec": int(round(dur_min * 60)),
            "real_ma": real_ma,
            "drop_rate_pct_per_h": drop_rate,
            "ap_deep_sleep_pct": ch_deep if ch_deep is not None else (ap_deep_f if overall_status in {"normal", "exempt"} else None),
            "bg_share_pct": ch_bg if ch_bg is not None else (bg_share_f if overall_status in {"normal", "exempt"} else None),
            "sim_coverage_pct": ch_cov,
            "note": f"由一阶段自动沉淀（{chosen.get('time_window') or chosen.get('window') or '-'}，待人工审核）",
        }

    # 若未传切片列表，但整单正常/豁免且主段有明确时长与非估算真值，亦可自动沉淀待审
    if overall_status in {"normal", "exempt"} and target_ma > 0 and not bool(input_data.get("is_level_pct_estimate", False)):
        dur_min = _to_float(input_data.get("target_duration_min"))
        if dur_min is not None and dur_min >= min_dur_min:
            return {
                "sample_source": "auto_exempt" if overall_status == "exempt" else "auto_ref",
                "duration_sec": int(round(dur_min * 60)),
                "real_ma": target_ma,
                "drop_rate_pct_per_h": _to_float(input_data.get("target_drop_pct_per_h")),
                "ap_deep_sleep_pct": ap_deep_f,
                "bg_share_pct": bg_share_f,
                "note": "由一阶段正常整单自动沉淀（待人工审核）",
            }
    return None


def render_dubai_markdown(result_payload: Dict[str, Any], output_md_path: Path) -> Path:
    """读取 dubai_stage1_report_template.md 模板渲染可读大白话 Markdown 报告。"""
    view = _build_template_view_data(result_payload)
    meta = view["meta"]
    verdict = view["verdict"]
    nav = view["nav"]
    slices_out = view["slices"]
    comp_rows = view["comparison_rows"]
    bn = view.get("baseline_notice")

    alert_block = ""
    if verdict.get("alert"):
        a = verdict["alert"]
        alert_block = f"> **[{a.get('title', '提示')}]** {a.get('text', '')}"

    def _strip_html(raw: str) -> str:
        text = re.sub(r"<strong>(.*?)</strong>", r"**\1**", raw)
        text = re.sub(r"<code>(.*?)</code>", r"`\1`", text)
        return html_lib.unescape(re.sub(r"<[^>]+>", "", text))

    bullets_lines = [f"- {_strip_html(str(b))}" for b in (view.get("plain_bullets") or [])]
    if verdict.get("match_grade_label") and not any("分级" in x for x in bullets_lines):
        bullets_lines.append(f"- **知识库分级**：{verdict['match_grade_label']}")
    bullets_block = "\n".join(bullets_lines) or f"- {verdict.get('summary') or '-'}"

    if slices_out:
        s_lines = [
            "| 类型 | 时间窗 | 时长 | 真实均流 | 掉电率 | 逐段结论 | 判定说明 |",
            "| :--- | :--- | :--- | ---: | ---: | :--- | :--- |",
        ]
        for s in slices_out:
            s_lines.append(
                f"| {s['type']} | {s['window']} | {s['duration']} | {s['real_ma']} | {s['drop_rate']} | **{s['tag']}** | {s['note'] or '-'} |"
            )
        slices_table = "\n".join(s_lines)
    else:
        slices_table = "_本次未提供逐段切片明细。_"

    if comp_rows:
        c_lines = [
            "| 维度 | 监控项 / 对象 | Target 实测 | Ref 参考 | 差异与判定 |",
            "| :--- | :--- | ---: | ---: | :--- |",
        ]
        for r in comp_rows:
            c_lines.append(f"| {r['dim']} | {r['entity']} | {r['target']} | {r['ref']} | {r['diff']} |")
        comparison_table = "\n".join(c_lines)
    else:
        comparison_table = "_本次未提供 Target vs Ref 对比明细。_"

    transfer_comment_block = ""
    if verdict.get("transfer_comment"):
        transfer_comment_block = "\n### 可直接复制评语\n```text\n" + str(verdict["transfer_comment"]) + "\n```\n"

    grep_cmd_block = ""
    if nav.get("grep_cmd"):
        grep_cmd_block = "\n### 二阶段日志预筛命令\n```bash\n" + str(nav["grep_cmd"]) + "\n```\n"

    baseline_review_block = ""
    if bn:
        lines = [
            "",
            "### 正常基线沉淀与人工审核",
            f"- **{bn['title']}**：{bn['text']}",
        ]
        if bn.get("approve_cmd"):
            lines.extend(["```bash", str(bn["approve_cmd"]), "```"])
        baseline_review_block = "\n".join(lines) + "\n"

    template_text = (
        MD_TEMPLATE_PATH.read_text(encoding="utf-8")
        if MD_TEMPLATE_PATH.is_file()
        else "# DUBAI 一阶段快筛报告（{{device_id}} · {{stat_date}}）\n\n{{headline}}\n\n{{bullets_block}}\n\n{{slices_table}}\n"
    )
    replacements = {
        "{{device_id}}": str(meta.get("device_id") or "-"),
        "{{stat_date}}": str(meta.get("stat_date") or "-"),
        "{{model_spec}}": str(meta.get("model_spec") or "-"),
        "{{os_version}}": str(meta.get("version") or "-"),
        "{{power_verdict}}": str(verdict.get("power_verdict") or "-"),
        "{{attribution_status}}": str(verdict.get("attribution_status") or "-"),
        "{{confidence}}": str(verdict.get("confidence") or "-"),
        "{{fingerprint}}": str(verdict.get("fingerprint") or "-"),
        "{{recall_grade_label}}": str(verdict.get("match_grade_label") or "-"),
        "{{headline}}": str(verdict.get("headline") or "-"),
        "{{alert_block}}": alert_block,
        "{{bullets_block}}": bullets_block,
        "{{slices_summary}}": str(view.get("slices_summary") or ""),
        "{{slices_table}}": slices_table,
        "{{comparison_table}}": comparison_table,
        "{{deep_log_advice}}": str(verdict.get("deep_log_advice") or "-"),
        "{{action_summary}}": _strip_html(str(nav.get("action_summary") or "-")),
        "{{transfer_comment_block}}": transfer_comment_block,
        "{{grep_cmd_block}}": grep_cmd_block,
        "{{baseline_review_block}}": baseline_review_block,
    }
    rendered = template_text
    for k, v in replacements.items():
        rendered = rendered.replace(k, v)
    rendered = re.sub(r"\n{3,}", "\n\n", rendered).strip() + "\n"
    output_md_path.parent.mkdir(parents=True, exist_ok=True)
    output_md_path.write_text(rendered, encoding="utf-8")
    return output_md_path


def render_dubai_html(result_payload: Dict[str, Any], output_html_path: Path) -> Path:
    """将 result.json 注入 dubai_stage1_report_template.html，输出离线单文件 report.html。"""
    template_text = HTML_TEMPLATE_PATH.read_text(encoding="utf-8")
    view_data = _build_template_view_data(result_payload)
    # 防止 JSON 内容中意外包含 </script> 闭合标签
    safe_json = json.dumps(view_data, ensure_ascii=False).replace("</", "<\\/")
    injection = f"window.__DUBAI_REPORT_DATA__ = {safe_json};"
    placeholder = "/*__DUBAI_REPORT_DATA_PLACEHOLDER__*/"
    if placeholder not in template_text:
        raise RuntimeError(f"模板缺少注入占位符 {placeholder}: {HTML_TEMPLATE_PATH}")

    rendered = template_text.replace(placeholder, injection, 1)
    output_html_path.parent.mkdir(parents=True, exist_ok=True)
    output_html_path.write_text(rendered, encoding="utf-8")
    return output_html_path


def finalize_stage1(
    input_data: Dict[str, Any],
    *,
    output_dir: Path,
    db_path: Path = ms.DEFAULT_DB_PATH,
) -> Dict[str, Any]:
    """执行完整一阶段收口：确定性指纹 + 基准联动 + A/B/C 分级撞库 + 三件套输出。"""
    device_id = str(input_data.get("device_id") or "UNKNOWN").strip()
    stat_date = str(input_data.get("stat_date") or "").strip()
    model_spec = str(input_data.get("model_spec") or "MatePad").strip()
    os_version = str(input_data.get("os_version") or "").strip()
    peripheral_state = str(input_data.get("peripheral_state") or "none").strip() or "none"
    slice_type = "screen_on" if str(input_data.get("slice_type") or "").strip().lower() == "screen_on" else "screen_off"
    scenario_bucket = str(
        input_data.get("scenario_bucket")
        or ("screen_on_light" if slice_type == "screen_on" else "screen_off_idle")
    ).strip().lower()
    slot_category = ms.normalize_slot_category(
        input_data.get("slot_category") or ("on_bg_run" if slice_type == "screen_on" else "off_wakelock")
    )
    slot_label = ms.SLOT_CATEGORY_LABELS.get(slot_category, slot_category)

    primary_entity = str(input_data.get("primary_entity") or "unknown").strip()
    secondary_entity = str(input_data.get("secondary_entity") or "").strip()
    is_exempt = bool(input_data.get("is_exempt", False))
    exempt_reason = str(input_data.get("exempt_reason") or "").strip()

    target_ma = float(input_data.get("target_real_ma") or 0.0)
    self_ref_ma = input_data.get("ref_real_ma")
    self_ref_ma_f = float(self_ref_ma) if self_ref_ma is not None else None
    ap_deep = input_data.get("ap_deep_sleep_pct")
    ap_deep_f = float(ap_deep) if ap_deep is not None else None
    bg_share = input_data.get("bg_share_pct")
    bg_share_f = float(bg_share) if bg_share is not None else None
    delta_explain = input_data.get("delta_explain_pct")
    delta_explain_f = float(delta_explain) if delta_explain is not None else None

    # 1. 确定性物理指纹
    fingerprint = build_fingerprint(
        slice_type=slice_type,
        slot_category=slot_category,
        primary_entity=primary_entity,
        secondary_entity=secondary_entity,
        is_exempt=is_exempt,
        exempt_reason=exempt_reason,
        delta_explain_pct=delta_explain_f,
        ap_deep_sleep_pct=ap_deep_f,
    )

    # 2. 历史正常基准查询（缺同机健康 Ref / 全程漏电时拉已人工审核生效的跨机 P50/P90 顶上）
    ref_bad_limit = SCREEN_ON_REF_BAD_MA if slice_type == "screen_on" else SCREEN_OFF_REF_BAD_MA
    need_cross_baseline = self_ref_ma_f is None or self_ref_ma_f <= 0 or self_ref_ma_f > ref_bad_limit
    baseline_query = ms.cmd_query_baseline(
        db_path,
        model_spec=model_spec,
        scenario_bucket=scenario_bucket,
        os_version=os_version,
        peripheral_state=peripheral_state,
    )
    effective_ref_ma = self_ref_ma_f
    used_cross_baseline = False
    ref_source_short = "同机 Ref"
    if need_cross_baseline and baseline_query.get("found"):
        cross_p50 = (baseline_query.get("metrics") or {}).get("real_ma", {}).get("p50")
        if cross_p50 is not None and float(cross_p50) > 0:
            effective_ref_ma = float(cross_p50)
            used_cross_baseline = True
            ref_source_short = f"跨机基线 P50({baseline_query.get('distinct_devices', 0)}台)"

    ratio = round(target_ma / effective_ref_ma, 2) if (effective_ref_ma and effective_ref_ma > 0) else None

    # 2.5 逐段独立评级（两条腿走路：绝对硬红线 + 相对健康 Ref 抬升 + 整数 % 保护）+ 口径自检
    cfg = load_thresholds()
    evaluated_slices: List[Dict[str, Any]] = []
    for raw_s in input_data.get("slices") or []:
        s_copy = dict(raw_s)
        s_status, s_reason = classify_slice(
            s_copy,
            default_slice_type=slice_type,
            ref_ma=effective_ref_ma,
            thresholds=cfg,
        )
        s_copy["status"] = s_status
        if s_reason and not s_copy.get("trigger_reason"):
            s_copy["trigger_reason"] = s_reason
        evaluated_slices.append(s_copy)

    primary_slice_probe: Dict[str, Any] = {
        "slice_type": slice_type,
        "real_ma": target_ma,
        "drop_pct_per_h": input_data.get("target_drop_pct_per_h"),
        "drop_pct": input_data.get("target_drop_pct"),
        "duration_min": input_data.get("target_duration_min"),
        "ap_deep_sleep_pct": ap_deep_f,
        "bg_share_pct": bg_share_f,
        "is_level_pct_estimate": bool(input_data.get("is_level_pct_estimate", False)),
        "is_exempt": is_exempt,
        "exempt_reason": exempt_reason,
    }
    primary_status, primary_reason = classify_slice(
        primary_slice_probe,
        default_slice_type=slice_type,
        ref_ma=effective_ref_ma,
        thresholds=cfg,
    )

    non_ref_statuses = [s.get("status") for s in evaluated_slices if s.get("status") != "ref"]
    if is_exempt:
        overall_status = "exempt"
        overall_reason = exempt_reason or "符合白名单"
    elif primary_status == "abnormal" or ("abnormal" in non_ref_statuses):
        overall_status = "abnormal"
        overall_reason = primary_reason if primary_status == "abnormal" else "存在超阈值异常切片"
    elif primary_status == "observe" or ("observe" in non_ref_statuses):
        overall_status = "observe"
        obs_reasons = [str(s.get("trigger_reason") or "") for s in evaluated_slices if s.get("status") == "observe"]
        overall_reason = primary_reason if primary_status == "observe" else (obs_reasons[0] if obs_reasons else "精度不足或轻微波动")
    else:
        overall_status = "normal"
        overall_reason = primary_reason or "未超异常红线与基线抬升门槛"

    sanity_warnings = run_sanity_checks(
        slice_type=slice_type,
        target_ma=target_ma,
        ap_deep_sleep_pct=ap_deep_f,
        bg_share_pct=bg_share_f,
        evaluated_slices=evaluated_slices,
        thresholds=cfg,
    )

    # 2.6 自动沉淀合格正常段进 dubai_normal_baselines（默认 status='pending' 待人工审核，不污染跨机基线）
    baseline_record_result = None
    auto_candidate = _extract_auto_baseline_candidate(
        input_data=input_data,
        evaluated_slices=evaluated_slices,
        overall_status=overall_status,
        slice_type=slice_type,
        target_ma=target_ma,
        ap_deep_f=ap_deep_f,
        bg_share_f=bg_share_f,
        sanity_warnings=sanity_warnings,
    )
    if isinstance(auto_candidate, dict):
        rec_payload = {
            "model_spec": model_spec,
            "os_version": os_version or "unknown",
            "slice_type": slice_type,
            "scenario_bucket": scenario_bucket,
            "peripheral_state": peripheral_state,
            "device_id": device_id,
            "stat_date": stat_date or "1970-01-01",
            **auto_candidate,
        }
        baseline_record_result = ms.cmd_record_baseline(db_path, rec_payload, force_manual=False)

    # 非异常场景覆盖确定性指纹，防止正常段误撞历史故障库
    if overall_status == "normal":
        fingerprint = f"{slice_type}|normal:within_baseline"
    elif overall_status == "observe":
        fingerprint = f"{slice_type}|observe:insufficient_precision"

    # 3. 知识库召回 + A / B / C 硬分级（仅异常段参与故障撞库）
    if overall_status == "abnormal":
        recall_entities = [e for e in [primary_entity, secondary_entity, *(input_data.get("extra_entities") or [])] if str(e).strip()]
        recall_res = ms.cmd_recall(
            db_path,
            entities=recall_entities,
            slot_category=slot_category,
            fingerprint=fingerprint,
            current_version=os_version,
        )
        grade_info = evaluate_recall_grade(
            recall_res=recall_res,
            fingerprint=fingerprint,
            slot_category=slot_category,
            primary_entity=primary_entity,
        )
        trace_kws, noise_kws, memories_view = _collect_lookup_hints(recall_res)
    else:
        grade_info = {
            "grade": "N",
            "code": "N_NO_ABNORMALITY",
            "label": "正常/待观察 · 无需撞库" if overall_status != "exempt" else "正常豁免 · 无需撞库",
            "tone": "good" if overall_status in {"normal", "exempt"} else "warning",
            "can_skip_deep_log": True,
            "matched_case": None,
            "warning": "",
        }
        trace_kws, noise_kws, memories_view = [], [], []

    # 4. 判定出口与固定口径简要描述
    owner_team: Optional[str] = None
    transfer_comment: Optional[str] = None

    if overall_status == "exempt":
        power_verdict = "正常耗电"
        attribution_status = f"正常豁免（{exempt_reason or '符合白名单'}）"
        deep_log_advice = "正常豁免 · 无需深挖，直接关单"
        confidence = "高（白名单硬前提通过）"
        owner_team = "无需转单（正常关闭）"
        disposition_short = f"符合正常使用豁免（{exempt_reason or '白名单场景'}），建议直接关单"
        transfer_comment = (
            f"【DUBAI 一阶段正常豁免 · 建议关闭】\n"
            f"设备：{device_id}（{model_spec} / {os_version or '-'}）| 日期：{stat_date}\n"
            f"数据：{slice_type} 均流 {target_ma:.1f} mA"
            + (f"（{ref_source_short} {effective_ref_ma:.1f} mA，{ratio:.1f}x）" if effective_ref_ma and ratio else "")
            + f"，场景：{exempt_reason or '正常重度使用'}，核验无关后台干净，建议解释关闭。"
        )
    elif overall_status == "normal":
        power_verdict = "正常耗电"
        attribution_status = f"未见异常（{overall_reason}）"
        deep_log_advice = "未见明显异常 · 无需深挖"
        confidence = "高（未超阈值与基线）"
        owner_team = "无需转单（未见异常）"
        disposition_short = f"未超异常红线与基线门槛（{overall_reason}），无需转单"
        transfer_comment = (
            f"【DUBAI 一阶段核查正常 · 建议关闭】\n"
            f"设备：{device_id}（{model_spec} / {os_version or '-'}）| 日期：{stat_date}\n"
            f"数据：{slice_type} 均流 {target_ma:.1f} mA"
            + (f"（{ref_source_short} {effective_ref_ma:.1f} mA，{ratio:.1f}x）" if effective_ref_ma and ratio else "")
            + f"，判定：{overall_reason}，未见明显功耗异常。"
        )
    elif overall_status == "observe":
        power_verdict = "待观察"
        attribution_status = f"待观察（{overall_reason}）"
        deep_log_advice = "暂不建议深挖 · 建议核对 mAh 真值或拉长采样"
        confidence = "中（精度不足/轻微波动）"
        owner_team = "暂不转单（继续观察）"
        disposition_short = f"{overall_reason}，暂不判异常"
    elif grade_info["can_skip_deep_log"]:
        mc = grade_info["matched_case"]
        power_verdict = "异常偏高"
        attribution_status = f"撞库命中已知案例 (#{mc['case_id']})"
        deep_log_advice = "撞库已命中 · 可免深挖直接转单"
        confidence = f"高（A 级精准撞库 #{mc['case_id']}）"
        owner_team = mc.get("owner_team") or "待确认团队"
        disposition_short = f"A 级精准撞库 #{mc['case_id']}，可免翻日志直接转交【{owner_team}】"
        transfer_comment = (
            f"【DUBAI 一阶段 A 级撞库直判 · 建议转交 {owner_team}】\n"
            f"设备：{device_id}（{model_spec} / {os_version or '-'}）| 日期：{stat_date}\n"
            f"实测：{target_ma:.1f} mA"
            + (f"（{ref_source_short} {effective_ref_ma:.1f} mA，{ratio:.1f}x）" if effective_ref_ma and ratio else "")
            + f"，指纹：{fingerprint}\n"
            f"命中已转正案例 #{mc['case_id']}：{mc['case_title']}（根因：{mc['root_cause_detail']}），"
            + (f"历史修复版本 {mc['fixed_in_version']}（当前版本尚未覆盖），" if mc.get("fixed_in_version") else "")
            + "建议直接合单处理。"
        )
    elif grade_info["code"] == "B_POST_FIX_REGRESSION":
        mc = grade_info["matched_case"]
        power_verdict = "异常偏高"
        attribution_status = f"疑似修复后新回归（原案例 #{mc['case_id']} 已修于 {mc.get('fixed_in_version')}）"
        deep_log_advice = "建议深挖（修复后复现，禁合旧单）"
        confidence = "初筛（修复后回归拦截）"
        disposition_short = "触发 B 级修复后回归告警，禁止免深挖合旧单，必须进二阶段查日志"
    elif delta_explain_f is not None and delta_explain_f < BLIND_SPOT_EXPLAIN_THRESHOLD:
        power_verdict = "异常偏高"
        attribution_status = "疑似硬件/外设暗电流（增量解释率 < 30%）"
        deep_log_advice = "建议深挖（优先查外设/底层驱动日志）"
        confidence = "初筛（低覆盖率物理矛盾）"
        disposition_short = "增量解释率不足 30%，高度怀疑外设或硬件漏电，优先查驱动/供电日志"
    else:
        power_verdict = "异常偏高"
        attribution_status = "待精选日志深挖"
        deep_log_advice = "建议深挖"
        confidence = "初筛（数据共振）"
        disposition_short = "建议按指纹聚类后挑 1 台代表机进入二阶段查日志实锤"

    summary = _build_fixed_summary(
        slice_type=slice_type,
        target_ma=target_ma,
        ref_ma=effective_ref_ma,
        ref_source_short=ref_source_short,
        ratio=ratio,
        ap_deep_sleep_pct=ap_deep_f,
        bg_share_pct=bg_share_f,
        delta_explain_pct=delta_explain_f,
        primary_entity=primary_entity,
        slot_label=slot_label,
        disposition_short=disposition_short,
    )
    headline = f"{power_verdict} · {disposition_short}"

    # 组装二阶段查日志导航命令（把查证地图的 trace_keywords / noise_keywords 自动填进去）
    time_window = str(input_data.get("time_window") or "")
    nav_keywords = list(dict.fromkeys([primary_entity, *( [secondary_entity] if secondary_entity else [] ), *trace_kws]))[:10]
    grep_cmd = None
    need_deep_log = overall_status == "abnormal" and not grade_info["can_skip_deep_log"]
    if need_deep_log:
        kw_str = ",".join(nav_keywords[:6])
        noise_arg = f' --noise-keywords "{",".join(noise_kws[:6])}"' if noise_kws else ""
        t_start = str(input_data.get("window_start") or f"{stat_date} 00:00:00")
        t_end = str(input_data.get("window_end") or f"{stat_date} 06:00:00")
        grep_cmd = (
            f'python .claude/skills/power-review/scripts/stage3_log/log_funnel.py '
            f'--log-dir <log_dir> --start "{t_start}" --end "{t_end}" '
            f'--keywords "{kw_str}"{noise_arg} --output-dir <output_dir>'
        )

    next_step_nav = {
        "action_summary": (
            "未见明显异常或已满足免深挖出口，无需消耗二阶段查日志 Token。"
            if not need_deep_log
            else f"按指纹 <code>{html_lib.escape(fingerprint)}</code> 聚类，每簇挑 1 台日志完整代表机运行下方预筛命令生成 <code>log_digest.json</code> 后由子代理 1~2 轮结案。"
        ),
        "log_window": time_window or f"{stat_date}（异常切片前移 10 分钟）",
        "keywords": nav_keywords or ["待补充"],
        "grep_cmd": grep_cmd,
        "hiperf_cmd": input_data.get("hiperf_cmd"),
    }

    plain_bullets = [
        f"<strong>耗电水平与基线对照</strong>：真实均流 <strong>{target_ma:.1f} mA</strong>"
        + (f"，是{ref_source_short}（{effective_ref_ma:.1f} mA）的 <strong>{ratio:.1f} 倍</strong>。" if effective_ref_ma and ratio else "（暂无可用参照基线）。"),
        f"<strong>切片判定结果</strong>：{power_verdict}（{html_lib.escape(overall_reason)}）"
        + (f"；头号对象 <code>{html_lib.escape(primary_entity)}</code>（{slot_label}）。" if overall_status == "abnormal" else "。"),
        f"<strong>历史库分级核验</strong>：{grade_info['label']}"
        + (f" —— {html_lib.escape(grade_info['warning'])}" if grade_info.get("warning") else "。"),
    ]
    if sanity_warnings:
        plain_bullets.insert(0, f"<strong>口径自检提醒</strong>：{html_lib.escape('；'.join(sanity_warnings))}")

    if overall_status in {"normal", "observe"}:
        anomalies = []
    else:
        anomalies = input_data.get("anomalies") or [
            {
                "slice_type": "亮屏" if slice_type == "screen_on" else "灭屏",
                "time_window": time_window or "-",
                "category": slot_label,
                "entity": primary_entity,
                "metric": f"{target_ma:.1f} mA",
                "severity": "info" if overall_status == "exempt" else "high",
            }
        ]

    baseline_ref_out = {
        "used_cross_device_baseline": used_cross_baseline,
        "match_tier": baseline_query.get("match_tier", "none"),
        "distinct_devices": baseline_query.get("distinct_devices", 0),
        "p50_ma": (baseline_query.get("metrics") or {}).get("real_ma", {}).get("p50") if baseline_query.get("found") else None,
        "p90_ma": (baseline_query.get("metrics") or {}).get("real_ma", {}).get("p90") if baseline_query.get("found") else None,
        "recorded_normal_sample": baseline_record_result,
    }

    result_payload: Dict[str, Any] = {
        "device_id": device_id,
        "stat_date": stat_date,
        "model_spec": model_spec,
        "os_version": os_version,
        "user_feedback": str(input_data.get("user_feedback") or ""),
        "analysis_stage": "dubai_only",
        "skill_id": str(input_data.get("skill_id") or "power-review"),
        "skill_name": str(input_data.get("skill_name") or "power-review (DUBAI 一阶段)"),
        "fingerprint": fingerprint,
        "slot_category": slot_category,
        "slot_category_label": slot_label,
        "power_verdict": power_verdict,
        "attribution_status": attribution_status,
        "owner_team": owner_team,
        "confidence": confidence,
        "deep_log_advice": deep_log_advice,
        "headline": headline,
        "summary": summary,
        "transfer_comment": transfer_comment,
        "recall_grade": grade_info,
        "baseline_ref": baseline_ref_out,
        "anomalies": anomalies,
        "metrics": {
            "target_real_ma": round(target_ma, 2),
            "ref_real_ma": round(effective_ref_ma, 2) if effective_ref_ma is not None else None,
            "multiple_vs_ref": ratio,
            "delta_explain_pct": round(delta_explain_f, 2) if delta_explain_f is not None else None,
            "ap_deep_sleep_pct": round(ap_deep_f, 2) if ap_deep_f is not None else None,
            "bg_share_pct": round(bg_share_f, 2) if bg_share_f is not None else None,
        },
        "comparison_rows": input_data.get("comparison_rows") or [],
        "slices": evaluated_slices,
        "sanity_warnings": sanity_warnings,
        "slots": input_data.get("slots") or [],
        "plain_bullets": plain_bullets,
        "next_step_nav": next_step_nav,
        "recalled_memories_view": memories_view,
    }

    # 写入三件套：result.json + report.md + report.html
    output_dir.mkdir(parents=True, exist_ok=True)
    result_path = output_dir / "result.json"
    report_md_path = output_dir / "report.md"
    report_html_path = output_dir / "report.html"

    result_path.write_text(json.dumps(result_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    render_dubai_markdown(result_payload, report_md_path)
    render_dubai_html(result_payload, report_html_path)

    return {
        "ok": True,
        "result_json_path": str(result_path),
        "report_md_path": str(report_md_path),
        "report_html_path": str(report_html_path),
        "power_verdict": power_verdict,
        "fingerprint": fingerprint,
        "recall_grade": grade_info["code"],
        "used_cross_device_baseline": used_cross_baseline,
        "baseline_record_result": baseline_record_result,
        "deep_log_advice": deep_log_advice,
        "sanity_warnings": sanity_warnings,
        "summary": summary,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="power-review 一阶段确定性收口器（指纹/基准/分级撞库/三件套报告）")
    parser.add_argument("--input-json", help="一阶段提取的结构化输入 JSON 路径或字符串")
    parser.add_argument("--render-only-result", help="仅将已有 result.json 渲染为新版 report.html")
    parser.add_argument("--output-dir", required=True, help="输出目录（写入 result.json / report.md / report.html）")
    parser.add_argument("--db", type=Path, default=ms.DEFAULT_DB_PATH, help="power_memory.db 路径")
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    if args.render_only_result:
        res_path = Path(args.render_only_result)
        payload = json.loads(res_path.read_text(encoding="utf-8"))
        html_path = render_dubai_html(payload, out_dir / "report.html")
        print(json.dumps({"ok": True, "report_html_path": str(html_path)}, ensure_ascii=False))
        return 0

    if not args.input_json:
        parser.error("必须提供 --input-json 或 --render-only-result")

    raw = Path(args.input_json)
    input_data = json.loads(raw.read_text(encoding="utf-8") if raw.is_file() else args.input_json)
    out = finalize_stage1(input_data, output_dir=out_dir, db_path=args.db)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
