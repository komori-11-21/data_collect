#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
鸿蒙 SmartPerf / trace_streamer 全维性能与功耗 Trace 自动浓缩与诊断工具 v2.0（零第三方依赖）

支持输入：
  1. SmartPerf / trace_streamer 导出的 SQLite .db（推荐，纯只读模式直连）
  2. 原始 .htrace 文件（若本机存在 trace_streamer，自动转换并支持 --keep-db / --output 留存 .db）
  3. 纯文本 ftrace / hitrace 文件（支持时间窗截断与 B|/E| 配对耗时）
  4. 包含多份 Trace 的目录（批量逐份分析、共性指纹聚类并推荐证据最全的代表样本）
  5. 双 Trace 对比模式（--baseline <基线.db>，自动输出进程/线程/频点/帧率/内存/功耗劣化 Diff）

用法：
  python trace_summary.py <trace_path_or_dir> [--baseline <ref_trace>]
                          [--process <kw>] [--start-s 0 --end-s 10 | --auto-peak]
                          [--sort-by power|time] [--rules <trace_rules.json>] [--memory-db <power_memory.db>]
                          [--trace-streamer <bin>] [--keep-db] [--output <dir>] [--html <file.html>] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

# 确保以任意工作目录直接运行 `python scripts/trace_summary.py` 时可导入同级 trace_analyzer 包
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from trace_analyzer import (  # noqa: E402
    DEFAULT_RULES,
    _attach_contract_fields,
    _build_batch_payload,
    _classify_cpu_tiers,
    _convert_htrace_to_db,
    _detect_ts_unit_div,
    _evaluate_diagnosis,
    _find_trace_streamer,
    _is_text_file,
    _normalize_thread_name,
    _open_readonly_sqlite,
    analyze_smartperf_db,
    analyze_text_ftrace,
    compare_traces,
    load_rules,
    recall_power_memory,
    render_batch_html,
    render_batch_markdown,
    render_diff_html,
    render_diff_markdown,
    render_single_html,
    render_single_markdown,
)


def _analyze_one_target(
    path: Path,
    *,
    process_filter: str | None,
    start_s: float | None,
    end_s: float | None,
    streamer_bin: str | None,
    output_dir: Path | None = None,
    keep_db: bool = False,
    db_name_prefix: str = "",
    sort_by: str = "power",
    auto_peak: bool = False,
    rules: dict[str, Any] | None = None,
    memory_db: str | Path | None = None,
) -> dict[str, Any]:
    suffix = path.suffix.lower()
    if suffix in (".db", ".sqlite", ".sqlite3"):
        return analyze_smartperf_db(
            path,
            process_filter=process_filter,
            start_s=start_s,
            end_s=end_s,
            sort_by=sort_by,
            auto_peak=auto_peak,
            rules=rules,
            memory_db=memory_db,
        )

    if streamer_bin and suffix in (".htrace", ".pb", ".sys", ".ftrace", ".trace"):
        if output_dir is not None or keep_db:
            if output_dir is not None:
                conv_dir = output_dir / "converted_dbs"
                conv_dir.mkdir(parents=True, exist_ok=True)
                persisted_db = conv_dir / f"{db_name_prefix}{path.stem}.db"
            else:
                cand = path.with_suffix(".db")
                persisted_db = cand if not cand.exists() else path.with_name(f"{path.stem}.converted.db")
            _convert_htrace_to_db(path, streamer_bin, persisted_db)
            res = analyze_smartperf_db(
                persisted_db,
                process_filter=process_filter,
                start_s=start_s,
                end_s=end_s,
                sort_by=sort_by,
                auto_peak=auto_peak,
                rules=rules,
                memory_db=memory_db,
            )
            res["source_path"] = str(path.resolve())
            res["source_name"] = path.name
            res["source_type"] = "htrace_via_streamer"
            res["converted_db_path"] = str(persisted_db.resolve())
            res.setdefault("overview", {})["converted_db_path"] = str(persisted_db.resolve())
            res["diagnosis"] = _evaluate_diagnosis(res, rules=rules)
            return _attach_contract_fields(res, rules=rules)

        with tempfile.TemporaryDirectory() as td:
            tmp_db = Path(td) / f"{path.stem}.db"
            _convert_htrace_to_db(path, streamer_bin, tmp_db)
            res = analyze_smartperf_db(
                tmp_db,
                process_filter=process_filter,
                start_s=start_s,
                end_s=end_s,
                sort_by=sort_by,
                auto_peak=auto_peak,
                rules=rules,
                memory_db=memory_db,
            )
            res["source_path"] = str(path.resolve())
            res["source_name"] = path.name
            res["source_type"] = "htrace_via_streamer"
            res["converted_db_path"] = None
            res.setdefault("overview", {})["converted_db_path"] = None
            res["overview"]["converted_db_note"] = (
                "本次使用临时 .db 分析后已自动清理；如需保留供后续补跑 SQL，请加 --keep-db 或 --output"
            )
            res["diagnosis"] = _evaluate_diagnosis(res, rules=rules)
            return _attach_contract_fields(res, rules=rules)

    if _is_text_file(path):
        return analyze_text_ftrace(
            path,
            process_filter=process_filter,
            start_s=start_s,
            end_s=end_s,
            rules=rules,
            memory_db=memory_db,
        )

    return _attach_contract_fields(
        {
            "source_path": str(path.resolve()),
            "source_name": path.name,
            "source_type": "binary_unsupported",
            "error": (
                f"检测到二进制 Trace 文件（{path.name}），但未找到 trace_streamer 工具。"
                f"请先用 SmartPerf 导出 .db，或运行 `trace_streamer \"{path}\" -e out.db` 后再传入 .db，"
                f"也可通过 `--trace-streamer <路径>` 或环境变量 `TRACE_STREAMER_BIN` 指定工具位置。"
            ),
            "overview": {},
            "top_processes": [],
            "top_threads": [],
        },
        rules=rules,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="鸿蒙 SmartPerf 全维性能与功耗 Trace 只读浓缩与初判工具 v2.0")
    parser.add_argument("target", help="单个 .db / .htrace / 文本 ftrace 文件，或包含多份 Trace 的目录")
    parser.add_argument("--baseline", default=None, help="可选：基线 Trace 文件（正常机/老版本），开启双 Trace 对比劣化 Diff 模式")
    parser.add_argument("--process", default=None, help="聚焦过滤进程名或线程名关键字")
    parser.add_argument("--start-s", type=float, default=None, help="分析起点（距 Trace 开头秒数）")
    parser.add_argument("--end-s", type=float, default=None, help="分析终点（距 Trace 开头秒数）")
    parser.add_argument("--auto-peak", action="store_true", help="自动聚焦到全段负载最高的 5 秒峰值窗口进行分析")
    parser.add_argument("--sort-by", choices=["power", "time"], default="power", help="进程/线程榜单排序依据：power(频点加权能耗，默认) 或 time(纯耗时)")
    parser.add_argument("--rules", default=None, help="可选：自定义规则与芯片核簇配置文件路径（默认读 assets/config/trace_rules.json）")
    parser.add_argument("--memory-db", default=None, help="可选：power_memory.db 路径（也可通过环境变量 POWER_MEMORY_DB_PATH 指定）")
    parser.add_argument("--trace-streamer", default=None, help="trace_streamer 可执行文件路径")
    parser.add_argument(
        "--keep-db",
        action="store_true",
        help="输入为 .htrace 时保留转换后的 .db 供后续补查只读 SQL（指定 --output 时默认自动保留至输出目录）",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="可选输出目录（自动落盘 trace_evidence.md、result.json 与纯离线 trace_report.html）",
    )
    parser.add_argument("--html", default=None, help="可选单独指定纯离线 HTML 报告输出路径")
    parser.add_argument("--json", action="store_true", dest="as_json", help="标准输出打印 JSON")
    args = parser.parse_args()

    target = Path(args.target)
    if not target.exists():
        print(f"[ERROR] 路径不存在：{target}", file=sys.stderr)
        return 2

    rules = load_rules(args.rules)
    streamer_bin = _find_trace_streamer(args.trace_streamer)
    out_dir = Path(args.output) if args.output else None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)

    if args.baseline:
        baseline_path = Path(args.baseline)
        if not baseline_path.exists() or baseline_path.is_dir():
            print(f"[ERROR] 基线文件不存在或为目录：{baseline_path}", file=sys.stderr)
            return 2
        if target.is_dir():
            print("[ERROR] --baseline 对比模式仅支持单份目标 Trace 文件。", file=sys.stderr)
            return 2
        target_res = _analyze_one_target(
            target,
            process_filter=args.process,
            start_s=args.start_s,
            end_s=args.end_s,
            streamer_bin=streamer_bin,
            output_dir=out_dir,
            keep_db=args.keep_db,
            db_name_prefix="target_",
            sort_by=args.sort_by,
            auto_peak=args.auto_peak,
            rules=rules,
            memory_db=args.memory_db,
        )
        baseline_res = _analyze_one_target(
            baseline_path,
            process_filter=args.process,
            start_s=args.start_s,
            end_s=args.end_s,
            streamer_bin=streamer_bin,
            output_dir=out_dir,
            keep_db=args.keep_db,
            db_name_prefix="baseline_",
            sort_by=args.sort_by,
            auto_peak=args.auto_peak,
            rules=rules,
            memory_db=args.memory_db,
        )
        payload: Any = compare_traces(target_res, baseline_res)
        md_text = render_diff_markdown(payload)
        html_text = render_diff_html(payload) if (out_dir or args.html) else None
    elif target.is_dir():
        db_exts = {".db", ".sqlite", ".sqlite3"}
        raw_exts = {".htrace", ".trace"}
        exts = db_exts | raw_exts | {".ftrace", ".txt"}
        all_files = sorted(
            p
            for p in target.rglob("*")
            if p.is_file() and p.suffix.lower() in exts and "converted_dbs" not in p.parts
        )
        # 若同一目录已存在同名的 .db（如之前转换保留在同目录），跳过重复的 .htrace/.trace 避免重复统计
        db_keys = {(p.parent.resolve(), p.stem.lower()) for p in all_files if p.suffix.lower() in db_exts}
        files = []
        for p in all_files:
            if p.suffix.lower() in raw_exts and (p.parent.resolve(), p.stem.lower()) in db_keys:
                print(f"[INFO] 跳过同目录已有同名 .db 的原始 Trace，避免重复统计：{p.name}", file=sys.stderr)
                continue
            files.append(p)
        if not files:
            print(f"[WARN] 目录下未找到可分析的 Trace 文件：{target}", file=sys.stderr)
            return 1
        results = [
            _analyze_one_target(
                p,
                process_filter=args.process,
                start_s=args.start_s,
                end_s=args.end_s,
                streamer_bin=streamer_bin,
                output_dir=out_dir,
                keep_db=args.keep_db,
                db_name_prefix=f"{idx:02d}_",
                sort_by=args.sort_by,
                auto_peak=args.auto_peak,
                rules=rules,
                memory_db=args.memory_db,
            )
            for idx, p in enumerate(files, start=1)
        ]
        md_text = render_batch_markdown(results)
        html_text = render_batch_html(results) if (out_dir or args.html) else None
        payload = _build_batch_payload(results)
    else:
        res = _analyze_one_target(
            target,
            process_filter=args.process,
            start_s=args.start_s,
            end_s=args.end_s,
            streamer_bin=streamer_bin,
            output_dir=out_dir,
            keep_db=args.keep_db,
            sort_by=args.sort_by,
            auto_peak=args.auto_peak,
            rules=rules,
            memory_db=args.memory_db,
        )
        md_text = render_single_markdown(res)
        html_text = render_single_html(res) if (out_dir or args.html) else None
        payload = res

    if out_dir is not None:
        (out_dir / "trace_evidence.md").write_text(md_text, encoding="utf-8")
        (out_dir / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if html_text is not None:
            (out_dir / "trace_report.html").write_text(html_text, encoding="utf-8")

    if args.html and html_text is not None:
        html_path = Path(args.html)
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html_text, encoding="utf-8")

    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(md_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
