#!/usr/bin/env python3
"""设备日志行格式解析适配器（parser_adapter.py）。

职责边界：
- 本文件集中放置与真实设备日志（hilog / kernel_log）格式相关的解析逻辑；
- 在拿到内网脱敏真机日志前，提供通用时间戳 + 常见 Logcat/Hilog/Syslog 列格式兜底；
- 后续接入真机日志时，只需按实际列结构调整本文件中的正则与时钟换算，无需改动 log_funnel.py 主引擎。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

# =============================================================================
# 通用时间戳与行结构兜底正则（待回内网拿到真机 15~20 行样例后精确替换）
# =============================================================================

# 1) 完整日期：2026-11-19 00:15:23.456 或 2026/11/19T00:15:23.456
_RE_FULL_TS = re.compile(
    r"(?P<y>\d{4})[-/](?P<m>\d{2})[-/](?P<d>\d{2})[ T]"
    r"(?P<H>\d{2}):(?P<M>\d{2}):(?P<S>\d{2})(?:\.(?P<ms>\d{1,6}))?"
)

# 2) 无年份常见移动端/hilog 日期：11-19 00:15:23.456
_RE_SHORT_TS = re.compile(
    r"(?<!\d)(?P<m>\d{2})-(?P<d>\d{2})\s+"
    r"(?P<H>\d{2}):(?P<M>\d{2}):(?P<S>\d{2})(?:\.(?P<ms>\d{1,6}))?"
)

# 3) 通用 hilog / logcat 风格列兜底：
#    例：11-19 00:15:23.456  1234  5678 E SyncService: retry failed err=-2
#    例：2026-11-19 00:15:23.456 1234 5678 I C01700/SyncService: acquireWakeLock
_RE_COMMON_FIELDS = re.compile(
    r"^\s*(?:\d{4}[-/])?\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\s+"
    r"(?P<pid>\d+)\s+(?P<tid>\d+)\s+(?P<level>[VDIWEF])\s+"
    r"(?P<tag>[^\s:]+?)\s*:\s*(?P<msg>.*)$"
)

# 4) TODO(内网真机适配): kernel_log 单调时钟格式，例如 [ 12345.678901] ...
#    拿到真实 kernel_log 后，在此补充与墙上时钟（boot_epoch / suspend 偏移）的换算逻辑。
_RE_KERNEL_MONO = re.compile(r"^\s*\[\s*(?P<mono>\d+\.\d+)\]\s*(?P<msg>.*)$")

# 5) 文本变量归一化正则（通用，不依赖私有格式）
_RE_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b")
_RE_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_RE_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_RE_LONG_NUM = re.compile(r"(?<![A-Za-z_])-?\d+(?:\.\d+)?(?![A-Za-z_])")
_RE_MULTI_SPACE = re.compile(r"\s+")

# 文件名时间提示提取（如 hilog.20261119-001500.gz / log_2026-11-19_00-15-00.log）
_RE_FILENAME_TS = re.compile(
    r"(?P<y>20\d{2})[-_.]?(?P<m>\d{2})[-_.]?(?P<d>\d{2})[-_ T]?"
    r"(?P<H>\d{2})[-_.]?(?P<M>\d{2})[-_.]?(?P<S>\d{2})?"
)


@dataclass(slots=True)
class ParsedLogLine:
    """统一日志行结构。"""

    ts: Optional[datetime]
    pid: str
    tid: str
    level: str
    tag: str
    message: str


def parse_timestamp(line: str, default_year: int) -> Optional[datetime]:
    """从日志行提取时间戳；无年份时使用 default_year 补全。"""
    m = _RE_FULL_TS.search(line[:48])
    if m:
        ms_raw = (m.group("ms") or "0")[:6].ljust(6, "0")
        try:
            return datetime(
                int(m.group("y")),
                int(m.group("m")),
                int(m.group("d")),
                int(m.group("H")),
                int(m.group("M")),
                int(m.group("S")),
                int(ms_raw),
            )
        except ValueError:
            return None

    m = _RE_SHORT_TS.search(line[:32])
    if m:
        ms_raw = (m.group("ms") or "0")[:6].ljust(6, "0")
        try:
            return datetime(
                default_year,
                int(m.group("m")),
                int(m.group("d")),
                int(m.group("H")),
                int(m.group("M")),
                int(m.group("S")),
                int(ms_raw),
            )
        except ValueError:
            return None

    # TODO(内网真机适配): 如需解析 kernel_log 单调时钟，在此注入 boot_epoch 换算
    return None


def parse_line(line: str, default_year: int) -> ParsedLogLine:
    """解析单行日志。未知格式时安全回退为仅提取时间戳 + 原始正文。"""
    ts = parse_timestamp(line, default_year)
    m = _RE_COMMON_FIELDS.match(line)
    if m:
        return ParsedLogLine(
            ts=ts,
            pid=m.group("pid"),
            tid=m.group("tid"),
            level=m.group("level"),
            tag=m.group("tag"),
            message=m.group("msg").strip(),
        )

    mk = _RE_KERNEL_MONO.match(line)
    if mk:
        return ParsedLogLine(
            ts=ts,
            pid="kernel",
            tid="0",
            level="K",
            tag="kernel",
            message=mk.group("msg").strip(),
        )

    return ParsedLogLine(
        ts=ts,
        pid="",
        tid="",
        level="",
        tag="raw",
        message=line.strip(),
    )


def normalize_template(message: str, max_len: int = 160) -> str:
    """将动态变量归一化为占位符，用于统计异常段 vs Ref 段的高频刷屏模板。"""
    s = _RE_UUID.sub("<UUID>", message)
    s = _RE_HEX.sub("<HEX>", s)
    s = _RE_IP.sub("<IP>", s)
    s = _RE_LONG_NUM.sub("<NUM>", s)
    s = _RE_MULTI_SPACE.sub(" ", s).strip()
    if len(s) > max_len:
        return s[:max_len] + "..."
    return s


def extract_filename_time_hint(filename: str) -> Optional[datetime]:
    """尝试从轮转分片文件名提取起始时间提示（可选加速，不强制依赖）。"""
    m = _RE_FILENAME_TS.search(filename)
    if not m:
        return None
    try:
        return datetime(
            int(m.group("y")),
            int(m.group("m")),
            int(m.group("d")),
            int(m.group("H")),
            int(m.group("M")),
            int(m.group("S") or "0"),
        )
    except ValueError:
        return None
