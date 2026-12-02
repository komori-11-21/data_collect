#!/usr/bin/env python3
"""阶段三高性能日志预打包引擎（log_funnel.py）。

核心提速思路：
1. 文件级时间窗剪枝：仅读取每个 .log/.txt/.gz 分片的头尾少量字节，直接跳过不在异常窗/Ref 窗内的分片，避免重复解压全盘扫描；
2. 一次单趟流式扫描：在单遍读取命中的分片时，同步完成：
   - 日志时间覆盖率校验（<5% 直接输出 stop_early=true，上层免启 LLM 秒级止损）；
   - 切出纯文本热切片 target_slice.log / ref_slice.log（供极少数补查复用）；
   - Target vs Ref 归一化模板暴增 Top K 差分 + Top Tag/PID 统计；
   - 基于嫌犯/知识库关键词自动捕获命中行 + 前后 N 行上下文（deque 环形缓冲，零二次扫盘）+ Ref 段同词频次反证；
   - 生命周期借还词（acquire/release 等）首次与末次出现时间摘要；
3. 自动检测 ripgrep (rg)：在 --query-slice 补查模式下优先调用 rg 多线程检索，未安装则自动回退预编译正则流式检索。
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Optional

# 允许从任意工作目录直接运行脚本
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from parser_adapter import (  # noqa: E402
    extract_filename_time_hint,
    normalize_template,
    parse_line,
    parse_timestamp,
)

SUPPORTED_EXTS = {".log", ".txt", ".gz"}

_RE_ACQUIRE = re.compile(
    r"(?<![A-Za-z])(?:[Aa]cquire|ACQUIRE|[Ss]tart|START|[Oo]pen|OPEN|[Vv]ote|VOTE|"
    r"[Rr]egister|REGISTER|[Ee]nable|ENABLE|[Cc]onnect|CONNECT|[Aa]ttach|ATTACH)"
    r"(?=[A-Z_]|[^A-Za-z]|$)"
)
_RE_RELEASE = re.compile(
    r"(?<![A-Za-z])(?:[Rr]elease|RELEASE|[Ss]top|STOP|[Cc]lose|CLOSE|[Uu]nvote|UNVOTE|"
    r"[Uu]nregister|UNREGISTER|[Dd]isable|DISABLE|[Uu]nlock|UNLOCK|"
    r"[Dd]isconnect|DISCONNECT|[Dd]etach|DETACH)"
    r"(?=[A-Z_]|[^A-Za-z]|$)"
)


def parse_cli_datetime(value: str) -> datetime:
    """解析命令行传入的时间字符串（支持 ISO 和常见空格分隔格式）。"""
    cleaned = value.strip().replace("T", " ").replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    raise ValueError(f"无法解析时间参数: {value!r}，请使用 'YYYY-MM-DD HH:MM:SS'")


def discover_log_files(log_path: Path) -> list[Path]:
    """发现目录下全部候选日志文件（按路径排序以保持轮转顺序）。"""
    if log_path.is_file():
        return [log_path]
    if not log_path.is_dir():
        raise FileNotFoundError(f"日志路径不存在: {log_path}")

    files: list[Path] = []
    for root, _dirs, names in os.walk(log_path):
        for name in names:
            p = Path(root) / name
            # 跳过输出热切片自身，避免递归自扫
            if name in {"target_slice.log", "ref_slice.log"}:
                continue
            if p.suffix.lower() in SUPPORTED_EXTS or ".log." in name.lower():
                files.append(p)
    files.sort(key=lambda p: str(p).lower())
    return files


def probe_file_time_bounds(
    file_path: Path,
    default_year: int,
    max_window_end: datetime,
) -> tuple[Optional[datetime], Optional[datetime], str]:
    """轻量探测单个日志分片的 [start_ts, end_ts]。

    - 普通文本文件：只读头 8KB + seek 尾 8KB，不扫全文；
    - .gz 文件：读前 64 行拿到 start_ts；若 start_ts 已经晚于所有目标时间窗则立刻终止解压并返回剪枝信号。
      若 start_ts 早于窗口，无法 O(1) seek 尾部，则 end_ts 留 None（交由流式单趟扫描处理）。
    """
    is_gz = file_path.suffix.lower() == ".gz"
    start_ts: Optional[datetime] = None
    end_ts: Optional[datetime] = None

    if not is_gz:
        try:
            file_size = file_path.stat().st_size
            with file_path.open("rb") as fh:
                head = fh.read(8192).decode("utf-8", errors="replace")
                for line in head.splitlines():
                    ts = parse_timestamp(line, default_year)
                    if ts is not None:
                        start_ts = ts
                        break

                if file_size > 8192:
                    fh.seek(max(0, file_size - 8192))
                    tail = fh.read(8192).decode("utf-8", errors="replace")
                else:
                    tail = head
                for line in reversed(tail.splitlines()):
                    ts = parse_timestamp(line, default_year)
                    if ts is not None:
                        end_ts = ts
                        break
        except OSError:
            return None, None, "probe_error"
        return start_ts, end_ts, "head_tail_seek"

    # .gz 分片：先看文件名提示，若明确晚于最大结束时间直接 0 解压跳过
    hint = extract_filename_time_hint(file_path.name)
    if hint is not None and hint > max_window_end + timedelta(minutes=5):
        return hint, None, "filename_hint_after_window"

    try:
        with gzip.open(file_path, "rt", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 64:
                    break
                ts = parse_timestamp(line, default_year)
                if ts is not None:
                    start_ts = ts
                    break
    except (OSError, EOFError):
        return None, None, "gz_probe_error"
    return start_ts, None, "gz_head_probe"


def windows_overlap(
    file_start: Optional[datetime],
    file_end: Optional[datetime],
    windows: list[tuple[datetime, datetime]],
) -> bool:
    """判断文件时间范围是否与任一关注时间窗存在交集（无法确定边界时保守保留）。"""
    if file_start is None and file_end is None:
        return True
    for win_start, win_end in windows:
        if file_start is not None and file_start > win_end:
            continue
        if file_end is not None and file_end < win_start:
            continue
        return True
    return False


def iter_lines(file_path: Path) -> Iterator[str]:
    """流式逐行读取 .log/.txt/.gz 文件。"""
    if file_path.suffix.lower() == ".gz":
        with gzip.open(file_path, "rt", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                yield line
    else:
        with file_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                yield line


@dataclass
class PendingHit:
    """等待补齐后置上下文的关键词命中记录。"""

    keyword: str
    file_name: str
    line_no: int
    timestamp: str
    pid: str
    tag: str
    matched_line: str
    before: list[str]
    after: list[str] = field(default_factory=list)
    remaining_after: int = 0


def load_hints_from_context_json(context_path: Path) -> dict[str, Any]:
    """从一阶段 result.json / context_ext.json 自动抽取关键词线索。"""
    if not context_path.is_file():
        return {}
    try:
        data = json.loads(context_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}

    keywords: list[str] = []
    # 从 anomalies 抽 entity
    for item in data.get("anomalies") or []:
        if isinstance(item, dict):
            ent = str(item.get("entity") or "").strip()
            if ent and len(ent) >= 3:
                keywords.append(ent)
    # 从 fingerprint 抽 pkg:/wakelock:/hw:/peripheral: 后的实体
    fp = str(data.get("fingerprint") or "")
    for token in fp.split("|"):
        if ":" in token:
            val = token.split(":", 1)[1].strip()
            if val and len(val) >= 3:
                keywords.append(val)
    # 从 screening_filters / hit_reasons 兼容提取
    for key in ("keywords", "trace_keywords"):
        for val in data.get(key) or []:
            s = str(val).strip()
            if s:
                keywords.append(s)

    deduped = list(dict.fromkeys(keywords))
    return {"keywords": deduped}


def run_digest(args: argparse.Namespace) -> dict[str, Any]:
    """执行一次单趟预打包，产出 log_digest.json 与纯文本热切片。"""
    t0 = time.perf_counter()

    target_start = parse_cli_datetime(args.start)
    target_end = parse_cli_datetime(args.end)
    if target_end <= target_start:
        raise ValueError("结束时间 --end 必须晚于开始时间 --start")

    pre_roll = timedelta(minutes=max(0, args.pre_roll_min))
    slice_start = target_start - pre_roll
    default_year = target_start.year

    ref_window: Optional[tuple[datetime, datetime]] = None
    if args.ref_start and args.ref_end:
        rs = parse_cli_datetime(args.ref_start)
        re_ = parse_cli_datetime(args.ref_end)
        if re_ > rs:
            ref_window = (rs, re_)

    windows: list[tuple[datetime, datetime]] = [(slice_start, target_end)]
    if ref_window:
        windows.append(ref_window)
    max_window_end = max(w[1] for w in windows)

    # 汇总关键词与噪音词
    raw_keywords: list[str] = []
    if args.context_json:
        hints = load_hints_from_context_json(Path(args.context_json))
        raw_keywords.extend(hints.get("keywords", []))
    for kw_arg in args.keywords or []:
        for part in kw_arg.split(","):
            part = part.strip()
            if part:
                raw_keywords.append(part)
    keywords = list(dict.fromkeys(raw_keywords))
    kw_patterns = [(kw, re.compile(re.escape(kw), re.IGNORECASE)) for kw in keywords]

    noise_terms: list[str] = []
    for n_arg in args.noise_keywords or []:
        for part in n_arg.split(","):
            part = part.strip()
            if part:
                noise_terms.append(part.lower())

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target_slice_path = out_dir / "target_slice.log"
    ref_slice_path = out_dir / "ref_slice.log"

    # 1. 文件发现与时间窗剪枝
    all_files = discover_log_files(Path(args.log_dir))
    selected_files: list[Path] = []
    skipped_files = 0
    skipped_bytes = 0
    total_bytes = 0

    for fp in all_files:
        size = fp.stat().st_size if fp.exists() else 0
        total_bytes += size
        f_start, f_end, _mode = probe_file_time_bounds(fp, default_year, max_window_end)
        if windows_overlap(f_start, f_end, windows):
            selected_files.append(fp)
        else:
            skipped_files += 1
            skipped_bytes += size

    # 2. 单趟流式扫描命中分片
    target_minute_buckets: set[int] = set()
    ref_minute_buckets: set[int] = set()
    target_lines_count = 0
    ref_lines_count = 0
    scanned_lines_total = 0

    target_tpl_counter: Counter[str] = Counter()
    ref_tpl_counter: Counter[str] = Counter()
    tpl_sample: dict[str, str] = {}

    target_tag_counter: Counter[str] = Counter()
    ref_tag_counter: Counter[str] = Counter()
    target_pid_counter: Counter[str] = Counter()
    ref_pid_counter: Counter[str] = Counter()
    target_err_counter: Counter[str] = Counter()

    kw_target_counts: Counter[str] = Counter()
    kw_ref_counts: Counter[str] = Counter()
    kw_hits: dict[str, list[dict[str, Any]]] = {kw: [] for kw in keywords}
    kw_lifecycle: dict[str, dict[str, Any]] = {
        kw: {"acquire_count": 0, "release_count": 0, "first_acquire": None, "last_release": None}
        for kw in keywords
    }

    context_lines = max(0, args.context_lines)
    max_hits = max(1, args.max_hits_per_keyword)

    with (
        target_slice_path.open("w", encoding="utf-8") as tfh,
        ref_slice_path.open("w", encoding="utf-8") as rfh,
    ):
        for fp in selected_files:
            ring: deque[str] = deque(maxlen=context_lines)
            pending: list[PendingHit] = []
            last_ts: Optional[datetime] = None

            for line_no, raw_line in enumerate(iter_lines(fp), start=1):
                scanned_lines_total += 1
                stripped = raw_line.rstrip("\r\n")

                # 先给待补齐后置上下文的命中记录喂行
                if pending:
                    still_pending: list[PendingHit] = []
                    for hit in pending:
                        hit.after.append(stripped)
                        hit.remaining_after -= 1
                        if hit.remaining_after > 0:
                            still_pending.append(hit)
                        else:
                            kw_hits[hit.keyword].append(
                                {
                                    "file": hit.file_name,
                                    "line_no": hit.line_no,
                                    "timestamp": hit.timestamp,
                                    "pid": hit.pid,
                                    "tag": hit.tag,
                                    "matched_line": hit.matched_line,
                                    "before": hit.before,
                                    "after": hit.after,
                                }
                            )
                    pending = still_pending

                ts = parse_timestamp(stripped, default_year)
                if ts is not None:
                    last_ts = ts
                else:
                    # 多行堆栈续行继承上一行时间戳
                    ts = last_ts

                if ts is None:
                    ring.append(stripped)
                    continue

                # 若单个大文件时间已明显超过所有窗口终点，可提前跳出（防大 .gz 尾部白读）
                if ts > max_window_end + timedelta(minutes=2):
                    break

                in_target_slice = slice_start <= ts <= target_end
                in_target_core = target_start <= ts <= target_end
                in_ref = bool(ref_window and ref_window[0] <= ts <= ref_window[1])

                if not in_target_slice and not in_ref:
                    ring.append(stripped)
                    continue

                # 噪音词过滤
                lower_line = stripped.lower()
                is_noise = any(nt in lower_line for nt in noise_terms)

                parsed = parse_line(stripped, default_year)
                tpl = ""
                if not is_noise:
                    tpl = f"{parsed.tag}: {normalize_template(parsed.message)}"

                if in_target_slice:
                    tfh.write(raw_line if raw_line.endswith("\n") else raw_line + "\n")
                    target_lines_count += 1
                    if in_target_core:
                        minute_idx = int((ts - target_start).total_seconds() // 60)
                        target_minute_buckets.add(minute_idx)
                    if not is_noise:
                        target_tpl_counter[tpl] += 1
                        if tpl not in tpl_sample:
                            tpl_sample[tpl] = stripped[:240]
                        target_tag_counter[parsed.tag] += 1
                        if parsed.pid:
                            target_pid_counter[parsed.pid] += 1
                        if parsed.level in {"E", "F"}:
                            target_err_counter[tpl] += 1

                        # 关键词命中与上下文捕获
                        for kw, pat in kw_patterns:
                            if pat.search(stripped):
                                kw_target_counts[kw] += 1
                                ts_str = ts.strftime("%Y-%m-%d %H:%M:%S")
                                lc = kw_lifecycle[kw]
                                if _RE_ACQUIRE.search(stripped):
                                    lc["acquire_count"] += 1
                                    if lc["first_acquire"] is None:
                                        lc["first_acquire"] = ts_str
                                if _RE_RELEASE.search(stripped):
                                    lc["release_count"] += 1
                                    lc["last_release"] = ts_str

                                active_count = len(kw_hits[kw]) + sum(1 for p in pending if p.keyword == kw)
                                if active_count < max_hits:
                                    hit_obj = PendingHit(
                                        keyword=kw,
                                        file_name=fp.name,
                                        line_no=line_no,
                                        timestamp=ts_str,
                                        pid=parsed.pid,
                                        tag=parsed.tag,
                                        matched_line=stripped[:320],
                                        before=list(ring),
                                        remaining_after=context_lines,
                                    )
                                    if context_lines == 0:
                                        kw_hits[kw].append(
                                            {
                                                "file": hit_obj.file_name,
                                                "line_no": hit_obj.line_no,
                                                "timestamp": hit_obj.timestamp,
                                                "pid": hit_obj.pid,
                                                "tag": hit_obj.tag,
                                                "matched_line": hit_obj.matched_line,
                                                "before": hit_obj.before,
                                                "after": [],
                                            }
                                        )
                                    else:
                                        pending.append(hit_obj)

                if in_ref:
                    rfh.write(raw_line if raw_line.endswith("\n") else raw_line + "\n")
                    ref_lines_count += 1
                    minute_idx = int((ts - ref_window[0]).total_seconds() // 60)  # type: ignore[index]
                    ref_minute_buckets.add(minute_idx)
                    if not is_noise:
                        ref_tpl_counter[tpl] += 1
                        ref_tag_counter[parsed.tag] += 1
                        if parsed.pid:
                            ref_pid_counter[parsed.pid] += 1
                        for kw, pat in kw_patterns:
                            if pat.search(stripped):
                                kw_ref_counts[kw] += 1

                ring.append(stripped)

            # 文件结束时把未满后置行数的命中直接落入结果
            for hit in pending:
                kw_hits[hit.keyword].append(
                    {
                        "file": hit.file_name,
                        "line_no": hit.line_no,
                        "timestamp": hit.timestamp,
                        "pid": hit.pid,
                        "tag": hit.tag,
                        "matched_line": hit.matched_line,
                        "before": hit.before,
                        "after": hit.after,
                    }
                )

    # 3. 计算覆盖率与止损判定
    total_target_minutes = max(1, int((target_end - target_start).total_seconds() // 60) + 1)
    coverage_pct = round(min(100.0, (len(target_minute_buckets) / total_target_minutes) * 100.0), 2)
    stop_early = coverage_pct < args.min_coverage_pct

    # 4. 计算 Target vs Ref 暴增模板与 Tag 差分（按小时速率归一化，避免两段时长不同失真）
    target_hours = max(1 / 60, (target_end - slice_start).total_seconds() / 3600.0)
    ref_hours = (
        max(1 / 60, (ref_window[1] - ref_window[0]).total_seconds() / 3600.0)
        if ref_window
        else None
    )

    surge_templates: list[dict[str, Any]] = []
    for tpl, t_cnt in target_tpl_counter.most_common(200):
        r_cnt = ref_tpl_counter.get(tpl, 0)
        t_rate = t_cnt / target_hours
        r_rate = (r_cnt / ref_hours) if ref_hours else 0.0
        if ref_hours is None:
            ratio = None
            score = t_rate
        elif r_rate == 0:
            ratio = round(t_rate, 2)
            score = t_rate * 10.0
        else:
            ratio = round(t_rate / r_rate, 2)
            if ratio < args.surge_multiplier:
                continue
            score = (t_rate - r_rate) * min(ratio, 50.0)

        surge_templates.append(
            {
                "template": tpl,
                "target_count": t_cnt,
                "ref_count": r_cnt,
                "target_per_hour": round(t_rate, 1),
                "ref_per_hour": round(r_rate, 1) if ref_hours is not None else None,
                "surge_ratio": ratio,
                "sample": tpl_sample.get(tpl, ""),
                "_score": score,
            }
        )

    surge_templates.sort(key=lambda x: x["_score"], reverse=True)
    for item in surge_templates:
        item.pop("_score", None)
    surge_templates = surge_templates[: args.top_k]

    top_surge_tags: list[dict[str, Any]] = []
    for tag, t_cnt in target_tag_counter.most_common(30):
        r_cnt = ref_tag_counter.get(tag, 0)
        t_rate = round(t_cnt / target_hours, 1)
        r_rate = round(r_cnt / ref_hours, 1) if ref_hours is not None else None
        top_surge_tags.append(
            {
                "tag": tag,
                "target_count": t_cnt,
                "ref_count": r_cnt,
                "target_per_hour": t_rate,
                "ref_per_hour": r_rate,
            }
        )
    top_surge_tags = top_surge_tags[:10]

    top_pids = [
        {"pid": pid, "target_count": cnt, "ref_count": ref_pid_counter.get(pid, 0)}
        for pid, cnt in target_pid_counter.most_common(10)
    ]

    top_errors = [
        {"template": tpl, "count": cnt, "sample": tpl_sample.get(tpl, "")}
        for tpl, cnt in target_err_counter.most_common(10)
    ]

    keyword_summary: list[dict[str, Any]] = []
    for kw in keywords:
        t_cnt = kw_target_counts.get(kw, 0)
        r_cnt = kw_ref_counts.get(kw, 0)
        lc = kw_lifecycle[kw]
        keyword_summary.append(
            {
                "keyword": kw,
                "target_hits": t_cnt,
                "ref_hits": r_cnt if ref_window else None,
                "ref_verdict": (
                    "无 Ref 参照段"
                    if not ref_window
                    else ("异常段独有/显著偏高" if t_cnt > 0 and (r_cnt == 0 or (t_cnt / target_hours) >= (r_cnt / (ref_hours or 1)) * 3) else "Ref 段同样常见，注意排除背景噪音")
                ),
                "lifecycle": lc,
                "samples": kw_hits[kw],
            }
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    rg_path = shutil.which("rg")

    digest: dict[str, Any] = {
        "schema_version": "1.0",
        "stop_early": stop_early,
        "stop_reason": (
            f"异常时间窗日志覆盖率仅 {coverage_pct}%（低于 {args.min_coverage_pct}% 门槛），"
            "日志大概率已被环形缓冲区冲掉，建议直接止损不再启动子代理翻日志。"
            if stop_early
            else None
        ),
        "windows": {
            "target_core": [target_start.strftime("%Y-%m-%d %H:%M:%S"), target_end.strftime("%Y-%m-%d %H:%M:%S")],
            "target_slice_with_preroll": [
                slice_start.strftime("%Y-%m-%d %H:%M:%S"),
                target_end.strftime("%Y-%m-%d %H:%M:%S"),
            ],
            "ref": (
                [ref_window[0].strftime("%Y-%m-%d %H:%M:%S"), ref_window[1].strftime("%Y-%m-%d %H:%M:%S")]
                if ref_window
                else None
            ),
        },
        "coverage": {
            "target_coverage_pct": coverage_pct,
            "covered_minutes": len(target_minute_buckets),
            "expected_minutes": total_target_minutes,
            "target_slice_lines": target_lines_count,
            "ref_slice_lines": ref_lines_count,
        },
        "pruning_stats": {
            "total_files": len(all_files),
            "scanned_files": len(selected_files),
            "skipped_files": skipped_files,
            "total_mb": round(total_bytes / (1024 * 1024), 2),
            "skipped_mb": round(skipped_bytes / (1024 * 1024), 2),
            "scanned_lines": scanned_lines_total,
            "elapsed_ms": elapsed_ms,
        },
        "engine_info": {
            "rg_available": bool(rg_path),
            "rg_path": rg_path,
            "target_slice_path": str(target_slice_path),
            "ref_slice_path": str(ref_slice_path) if ref_window else None,
        },
        "top_surge_templates": surge_templates,
        "top_tags": top_surge_tags,
        "top_pids": top_pids,
        "top_errors": top_errors,
        "keyword_evidence": keyword_summary,
    }

    digest_path = out_dir / "log_digest.json"
    digest_path.write_text(json.dumps(digest, ensure_ascii=False, indent=2), encoding="utf-8")
    return digest


def run_query_slice(args: argparse.Namespace) -> dict[str, Any]:
    """在已切出的纯文本热切片上执行极速补查（有 rg 用 rg，无 rg 走预编译正则）。"""
    t0 = time.perf_counter()
    slice_path = Path(args.query_slice)
    if not slice_path.is_file():
        raise FileNotFoundError(f"热切片文件不存在: {slice_path}")

    pattern = args.pattern
    if not pattern:
        raise ValueError("--query-slice 模式必须提供 --pattern")

    ctx = max(0, args.context_lines)
    max_matches = max(1, args.max_hits_per_keyword)
    rg_path = shutil.which("rg")

    matches: list[dict[str, Any]] = []
    engine = "python_regex"

    if rg_path:
        engine = "ripgrep"
        cmd = [
            rg_path,
            "-n",
            "-i",
            "-C",
            str(ctx),
            "-m",
            str(max_matches),
            pattern,
            str(slice_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        raw_out = proc.stdout.strip()
        if raw_out:
            for block in raw_out.split("\n--\n"):
                matches.append({"block": block.splitlines()})
    else:
        regex = re.compile(pattern, re.IGNORECASE)
        ring: deque[str] = deque(maxlen=ctx)
        pending: list[dict[str, Any]] = []

        with slice_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                line = raw_line.rstrip("\r\n")
                if pending:
                    still: list[dict[str, Any]] = []
                    for item in pending:
                        item["after"].append(line)
                        item["rem"] -= 1
                        if item["rem"] > 0:
                            still.append(item)
                        else:
                            item.pop("rem", None)
                            matches.append(item)
                    pending = still

                if len(matches) + len(pending) < max_matches and regex.search(line):
                    entry = {
                        "line_no": line_no,
                        "matched_line": line[:320],
                        "before": list(ring),
                        "after": [],
                        "rem": ctx,
                    }
                    if ctx == 0:
                        entry.pop("rem", None)
                        matches.append(entry)
                    else:
                        pending.append(entry)

                ring.append(line)
                if len(matches) >= max_matches and not pending:
                    break

        for item in pending:
            item.pop("rem", None)
            matches.append(item)

    return {
        "engine": engine,
        "slice_path": str(slice_path),
        "pattern": pattern,
        "match_count": len(matches),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "matches": matches,
    }


_RE_PID_INLINE = re.compile(r"\b(?:callerPid|caller_pid|pid)\s*[:=]\s*(\d+)\b", re.IGNORECASE)
_RE_ERR_WORD = re.compile(r"\b(?:error|err|fail|failed|abort|aborted|timeout|exception|retry|denied)\b", re.IGNORECASE)


def run_backtrack(args: argparse.Namespace) -> dict[str, Any]:
    """模式 3：不限死 10 分钟前移，往前追溯锁/资源的申请起点、释放记录与 callerPid。"""
    t0 = time.perf_counter()
    keyword = (args.backtrack or "").strip()
    if not keyword:
        raise ValueError("--backtrack 必须提供锁名或关键词")

    kw_re = re.compile(re.escape(keyword), re.IGNORECASE)
    lookback = max(0, int(args.lookback_min))
    target_start = parse_cli_datetime(args.start) if args.start else None
    target_end = parse_cli_datetime(args.end) if args.end else None
    default_year = target_start.year if target_start else datetime.now().year

    win_start: Optional[datetime] = None
    if target_start and lookback > 0:
        win_start = target_start - timedelta(minutes=lookback)
    windows: list[tuple[datetime, datetime]] = []
    if win_start and target_end:
        windows.append((win_start, target_end))
    max_window_end = target_end or datetime(2099, 12, 31)

    all_files = discover_log_files(Path(args.log_dir))
    selected_files: list[Path] = []
    for fp in all_files:
        if windows:
            f_start, f_end, _ = probe_file_time_bounds(fp, default_year, max_window_end)
            if not windows_overlap(f_start, f_end, windows):
                continue
        selected_files.append(fp)

    ctx = max(0, int(args.context_lines))
    max_samples = max(5, int(args.max_lines))
    acquire_events: list[dict[str, Any]] = []
    release_events: list[dict[str, Any]] = []
    other_events: list[dict[str, Any]] = []
    caller_pids: set[str] = set()
    total_hits = 0

    for fp in selected_files:
        ring: deque[str] = deque(maxlen=min(ctx, 10))
        last_ts: Optional[datetime] = None
        for line_no, raw_line in enumerate(iter_lines(fp), start=1):
            stripped = raw_line.rstrip("\r\n")
            parsed = parse_line(stripped, default_year)
            ts = parsed.ts or last_ts
            if parsed.ts:
                last_ts = parsed.ts

            if win_start and ts and ts < win_start:
                ring.append(stripped)
                continue
            if target_end and ts and ts > target_end:
                continue

            if kw_re.search(stripped):
                total_hits += 1
                pids_in_line = _RE_PID_INLINE.findall(stripped)
                for p in pids_in_line:
                    caller_pids.add(p)
                if parsed.pid and parsed.pid.isdigit():
                    pids_in_line = list(dict.fromkeys([*pids_in_line, parsed.pid]))

                rec = {
                    "file": fp.name,
                    "line_no": line_no,
                    "timestamp": ts.strftime("%Y-%m-%d %H:%M:%S") if ts else "",
                    "pid": parsed.pid,
                    "tag": parsed.tag,
                    "pids_mentioned": pids_in_line,
                    "line": stripped[:320],
                    "before": list(ring)[-3:],
                }
                if _RE_ACQUIRE.search(stripped):
                    if len(acquire_events) < max_samples:
                        acquire_events.append(rec)
                elif _RE_RELEASE.search(stripped):
                    if len(release_events) < max_samples:
                        release_events.append(rec)
                else:
                    if len(other_events) < 20:
                        other_events.append(rec)

            ring.append(stripped)

    return {
        "mode": "backtrack",
        "keyword": keyword,
        "window": {
            "search_start": win_start.strftime("%Y-%m-%d %H:%M:%S") if win_start else "file_begin",
            "search_end": target_end.strftime("%Y-%m-%d %H:%M:%S") if target_end else "file_end",
            "lookback_min": lookback,
        },
        "files_scanned": len(selected_files),
        "total_hits": total_hits,
        "acquire_count": len(acquire_events),
        "release_count": len(release_events),
        "caller_pids": sorted(caller_pids),
        "acquire_events": acquire_events,
        "release_events": release_events,
        "other_samples": other_events,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def run_trace_pid(args: argparse.Namespace) -> dict[str, Any]:
    """模式 4：自动做 包名 <-> PID 映射，并拉取目标 PID 在窗口内的完整关键业务日志。"""
    t0 = time.perf_counter()
    target = (args.trace_pid or "").strip()
    if not target:
        raise ValueError("--trace-pid 必须提供包名关键字或数字 PID")

    lookback = max(0, int(args.lookback_min))
    target_start = parse_cli_datetime(args.start) if args.start else None
    target_end = parse_cli_datetime(args.end) if args.end else None
    default_year = target_start.year if target_start else datetime.now().year

    win_start: Optional[datetime] = None
    if target_start and lookback > 0:
        win_start = target_start - timedelta(minutes=lookback)
    windows: list[tuple[datetime, datetime]] = []
    if win_start and target_end:
        windows.append((win_start, target_end))
    max_window_end = target_end or datetime(2099, 12, 31)

    all_files = discover_log_files(Path(args.log_dir))
    selected_files: list[Path] = []
    for fp in all_files:
        if windows:
            f_start, f_end, _ = probe_file_time_bounds(fp, default_year, max_window_end)
            if not windows_overlap(f_start, f_end, windows):
                continue
        selected_files.append(fp)

    target_pids: set[str] = set()
    binding_lines: list[dict[str, Any]] = []
    is_numeric_pid = target.isdigit()

    if is_numeric_pid:
        target_pids.add(target)
        bind_re = re.compile(rf"\b(?:callerPid|caller_pid|pid)\s*[:=]\s*{re.escape(target)}\b", re.IGNORECASE)
    else:
        bind_re = re.compile(re.escape(target), re.IGNORECASE)

    # 第 1 趟：收集 包名 <-> PID 绑定行（若传入包名，自动抽取绑定的 PID）
    for fp in selected_files:
        for line_no, raw_line in enumerate(iter_lines(fp), start=1):
            stripped = raw_line.rstrip("\r\n")
            if not bind_re.search(stripped):
                continue
            parsed = parse_line(stripped, default_year)
            if not is_numeric_pid:
                found_inline = _RE_PID_INLINE.findall(stripped)
                for p in found_inline:
                    target_pids.add(p)
                if not found_inline and parsed.pid and parsed.pid.isdigit():
                    target_pids.add(parsed.pid)
            if len(binding_lines) < 30:
                binding_lines.append(
                    {
                        "file": fp.name,
                        "line_no": line_no,
                        "timestamp": parsed.ts.strftime("%Y-%m-%d %H:%M:%S") if parsed.ts else "",
                        "line": stripped[:320],
                    }
                )

    # 第 2 趟：拉出目标 PID 的业务日志（按时间窗，优先完整保留 E/W 报错与首尾时间线）
    max_lines = max(10, int(args.max_lines))
    timeline_lines: list[str] = []
    error_lines: list[str] = []
    total_pid_lines = 0

    if target_pids:
        for fp in selected_files:
            last_ts: Optional[datetime] = None
            for raw_line in iter_lines(fp):
                stripped = raw_line.rstrip("\r\n")
                parsed = parse_line(stripped, default_year)
                ts = parsed.ts or last_ts
                if parsed.ts:
                    last_ts = parsed.ts
                if win_start and ts and ts < win_start:
                    continue
                if target_end and ts and ts > target_end:
                    continue

                if parsed.pid in target_pids:
                    total_pid_lines += 1
                    if len(timeline_lines) < max_lines:
                        timeline_lines.append(stripped[:320])
                    if (parsed.level in {"E", "W", "F"} or _RE_ERR_WORD.search(parsed.message)) and len(error_lines) < 40:
                        error_lines.append(stripped[:320])

    return {
        "mode": "trace_pid",
        "query": target,
        "resolved_pids": sorted(target_pids),
        "window": {
            "search_start": win_start.strftime("%Y-%m-%d %H:%M:%S") if win_start else "file_begin",
            "search_end": target_end.strftime("%Y-%m-%d %H:%M:%S") if target_end else "file_end",
            "lookback_min": lookback,
        },
        "files_scanned": len(selected_files),
        "binding_lines": binding_lines,
        "total_pid_lines": total_pid_lines,
        "error_or_warn_lines": error_lines,
        "timeline_sample": timeline_lines,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="power-review 阶段三高性能日志漏斗与预打包工具")
    # 模式 1：单趟预打包
    p.add_argument("--log-dir", help="原始日志目录或单文件路径（支持 .log/.txt/.gz）")
    p.add_argument("--start", help="异常主段开始时间，如 '2026-11-19 00:15:00'")
    p.add_argument("--end", help="异常主段结束时间，如 '2026-11-19 06:45:00'")
    p.add_argument("--ref-start", help="正常参照段 Ref 开始时间（可选）")
    p.add_argument("--ref-end", help="正常参照段 Ref 结束时间（可选）")
    p.add_argument("--pre-roll-min", type=int, default=10, help="异常段前移分钟数，用于抓锁申请现场（默认 10）")
    p.add_argument("--keywords", action="append", help="嫌犯/查证地图关键词（逗号分隔，可重复传参）")
    p.add_argument("--noise-keywords", action="append", help="知识库噪音词（逗号分隔，命中则忽略）")
    p.add_argument("--context-json", help="一阶段 result.json 或 context_ext.json 路径，自动提取关键词")
    p.add_argument("--output-dir", default=".", help="输出 log_digest.json 与热切片的目录")
    p.add_argument("--context-lines", type=int, default=20, help="关键词命中前后保留上下文行数（默认 20）")
    p.add_argument("--max-hits-per-keyword", type=int, default=5, help="每个关键词最多保留完整上下文条数（默认 5）")
    p.add_argument("--top-k", type=int, default=15, help="暴增模板输出 Top K（默认 15）")
    p.add_argument("--surge-multiplier", type=float, default=5.0, help="相对 Ref 暴增倍率门槛（默认 5.0）")
    p.add_argument("--min-coverage-pct", type=float, default=5.0, help="低于此覆盖率直接止损（默认 5.0）")

    # 模式 2：热切片极速补查
    p.add_argument("--query-slice", help="对已切出的 target_slice.log/ref_slice.log 执行极速补查")
    p.add_argument("--pattern", help="配合 --query-slice 使用的正则表达式")

    # 模式 3 & 4：顺藤摸瓜追查（回溯锁起点 / 包名<->PID 反查与业务链路拉取）
    p.add_argument("--backtrack", help="往前追溯锁/资源在异常段前的申请(Acquire)与释放(Release)记录及 callerPid")
    p.add_argument("--trace-pid", help="传入包名或数字 PID，自动反查 包名<->PID 绑定并拉取该 PID 的业务日志")
    p.add_argument("--lookback-min", type=int, default=180, help="配合 --backtrack/--trace-pid 往前追溯分钟数（默认 180，0 表示全目录）")
    p.add_argument("--max-lines", type=int, default=120, help="配合 --backtrack/--trace-pid 最多输出条数（默认 120）")
    return p


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    if args.query_slice:
        res = run_query_slice(args)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.backtrack:
        if not args.log_dir:
            parser.error("--backtrack 模式必须提供 --log-dir")
        res = run_backtrack(args)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.trace_pid:
        if not args.log_dir:
            parser.error("--trace-pid 模式必须提供 --log-dir")
        res = run_trace_pid(args)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if not args.log_dir or not args.start or not args.end:
        parser.error("预打包模式必须提供 --log-dir、--start 和 --end（或使用 --query-slice / --backtrack / --trace-pid）")

    digest = run_digest(args)
    # stdout 仅打印精简摘要，完整内容已写入 output_dir/log_digest.json
    summary = {
        "digest_path": str(Path(args.output_dir) / "log_digest.json"),
        "stop_early": digest["stop_early"],
        "stop_reason": digest["stop_reason"],
        "coverage": digest["coverage"],
        "pruning_stats": digest["pruning_stats"],
        "top_surge_count": len(digest["top_surge_templates"]),
        "keyword_hits": {k["keyword"]: {"target": k["target_hits"], "ref": k["ref_hits"]} for k in digest["keyword_evidence"]},
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
