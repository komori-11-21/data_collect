from __future__ import annotations

import html
from collections import defaultdict
from datetime import datetime
from typing import Any

from .diagnosis import _score_representative


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


_HTML_CSS = """
:root {
  --bg: #f5f7fb;
  --card: #ffffff;
  --border: #e2e8f0;
  --text: #0f172a;
  --muted: #64748b;
  --red: #dc2626;
  --red-bg: #fef2f2;
  --amber: #d97706;
  --amber-bg: #fffbeb;
  --green: #15803d;
  --green-bg: #f0fdf4;
  --blue: #2563eb;
  --blue-bg: #eff6ff;
  --purple: #7c3aed;
  --purple-bg: #f5f3ff;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 24px 20px 48px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.55;
  font-size: 14px;
}
.container { max-width: 1260px; margin: 0 auto; }
.topbar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
  margin-bottom: 14px;
}
.topbar h1 { margin: 0; font-size: 20px; font-weight: 700; }
.topbar .meta { color: var(--muted); font-size: 12px; }
.toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  margin-bottom: 14px;
}
.search-input {
  flex: 1 1 280px;
  max-width: 420px;
  padding: 7px 12px;
  border: 1px solid #cbd5e1;
  border-radius: 8px;
  font-size: 13px;
  background: #fff;
}
.btn {
  cursor: pointer;
  border: 1px solid #cbd5e1;
  background: #fff;
  color: var(--text);
  border-radius: 8px;
  padding: 6px 12px;
  font-size: 12.5px;
  font-weight: 600;
}
.btn:hover { background: #f1f5f9; }
.btn-primary { background: var(--blue); color: #fff; border-color: var(--blue); }
.btn-primary:hover { background: #1d4ed8; }
.copy-box {
  margin-top: 10px;
  padding: 8px 12px;
  background: #f8fafc;
  border: 1px solid var(--border);
  border-radius: 8px;
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  justify-content: space-between;
}
.copy-text { flex: 1 1 500px; font-size: 12.5px; color: #334155; word-break: break-word; }
.card {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px 18px;
  margin-bottom: 16px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
.card h2 {
  margin: 0 0 12px;
  font-size: 15px;
  font-weight: 700;
  border-left: 3px solid var(--blue);
  padding-left: 8px;
}
.card h3 { margin: 12px 0 6px; font-size: 13.5px; color: var(--text); }
.verdict-card { border-left: 4px solid var(--blue); }
.verdict-card.sev-high { border-left-color: var(--red); background: linear-gradient(90deg, #fff8f8 0%, #ffffff 35%); }
.verdict-card.sev-mid { border-left-color: var(--amber); background: linear-gradient(90deg, #fffdf5 0%, #ffffff 35%); }
.verdict-card.sev-low { border-left-color: var(--green); background: linear-gradient(90deg, #f6fef9 0%, #ffffff 35%); }
.memory-card { border-left: 4px solid var(--purple); background: linear-gradient(90deg, #faf5ff 0%, #ffffff 40%); }
.headline { font-size: 16px; font-weight: 700; margin: 6px 0 10px; }
.badges { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.badge {
  display: inline-block;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  border: 1px solid transparent;
}
.badge-red { background: var(--red-bg); color: var(--red); border-color: #fecaca; }
.badge-amber { background: var(--amber-bg); color: var(--amber); border-color: #fde68a; }
.badge-green { background: var(--green-bg); color: var(--green); border-color: #bbf7d0; }
.badge-blue { background: var(--blue-bg); color: var(--blue); border-color: #bfdbfe; }
.badge-purple { background: var(--purple-bg); color: var(--purple); border-color: #ddd6fe; }
.badge-gray { background: #f1f5f9; color: #334155; border-color: #cbd5e1; }
.fp-box {
  font-family: var(--mono);
  font-size: 12.5px;
  background: #f8fafc;
  border: 1px dashed #cbd5e1;
  border-radius: 6px;
  padding: 6px 10px;
  margin: 8px 0 10px;
  word-break: break-all;
}
.kv-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 10px;
  margin-bottom: 12px;
}
.kv {
  background: #f8fafc;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 12px;
}
.kv .k { font-size: 11.5px; color: var(--muted); }
.kv .v { font-size: 14px; font-weight: 700; margin-top: 2px; word-break: break-word; }
.clues { margin: 8px 0 0; padding-left: 18px; }
.clues li { margin: 4px 0; }
.table-wrap { overflow-x: auto; }
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}
th, td {
  padding: 7px 9px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  vertical-align: middle;
}
th {
  background: #f8fafc;
  color: #334155;
  font-weight: 600;
  white-space: nowrap;
}
tr:hover td { background: #f8fafc; }
.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
code {
  font-family: var(--mono);
  font-size: 12px;
  background: #f1f5f9;
  padding: 1px 5px;
  border-radius: 4px;
}
.bar-cell { min-width: 96px; }
.bar-track {
  width: 100%;
  height: 8px;
  background: #e2e8f0;
  border-radius: 999px;
  overflow: hidden;
  margin-top: 3px;
}
.bar-fill { height: 100%; border-radius: 999px; background: var(--blue); }
.bar-fill.high { background: var(--red); }
.bar-fill.mid { background: var(--amber); }
.bar-fill.low { background: #10b981; }
.stack-bar {
  display: flex;
  width: 110px;
  height: 10px;
  border-radius: 999px;
  overflow: hidden;
  background: #e2e8f0;
}
.st-run { background: #15803d; }
.st-r { background: #86efac; }
.st-s { background: #cbd5e1; }
.st-dio { background: #f97316; }
.st-dno { background: #92400e; }
.warn-num { color: var(--red); font-weight: 700; }
.ok-num { color: var(--green); font-weight: 700; }
.two-col { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; }
.sub-card {
  background: #f8fafc;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
}
.sub-card ul { margin: 6px 0 0; padding-left: 18px; font-size: 12.5px; }
.sub-card li { margin: 3px 0; }
.svg-wrap { width: 100%; overflow-x: auto; }
.legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); margin-top: 6px; }
.dot { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; vertical-align: middle; }
details.sample-detail {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 10px;
  margin-bottom: 12px;
  padding: 10px 14px;
}
details.sample-detail summary {
  cursor: pointer;
  font-weight: 600;
  font-size: 13.5px;
  list-style: none;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
details.sample-detail summary::-webkit-details-marker { display: none; }
details.sample-detail[open] summary { margin-bottom: 12px; padding-bottom: 8px; border-bottom: 1px solid var(--border); }
.tips { font-size: 12.5px; color: #334155; }
.tips ul { margin: 6px 0 0; padding-left: 18px; }
@media print {
  body { background: #fff; padding: 0; }
  .toolbar, .btn { display: none; }
  .card, details.sample-detail { box-shadow: none; break-inside: avoid; }
}
"""

_HTML_JS = """
function copyTransferText(btn) {
  var box = btn.closest('.copy-box');
  if (!box) return;
  var txt = box.querySelector('.copy-text').textContent || '';
  var done = function() {
    var orig = btn.textContent;
    btn.textContent = '已复制';
    setTimeout(function() { btn.textContent = orig; }, 1600);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(done).catch(function() { fallbackCopy(txt, done); });
  } else {
    fallbackCopy(txt, done);
  }
}
function fallbackCopy(txt, cb) {
  var ta = document.createElement('textarea');
  ta.value = txt;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand('copy'); } catch (e) {}
  document.body.removeChild(ta);
  cb();
}
function filterTables(kw) {
  var q = (kw || '').trim().toLowerCase();
  var rows = document.querySelectorAll('table.filterable tbody tr');
  for (var i = 0; i < rows.length; i++) {
    var text = (rows[i].textContent || '').toLowerCase();
    rows[i].style.display = (!q || text.indexOf(q) !== -1) ? '' : 'none';
  }
}
"""


def _sev_class(diag: dict[str, Any]) -> tuple[str, str]:
    pv = str(diag.get("power_verdict") or "")
    sv = str(diag.get("severity_verdict") or "")
    if "真高耗电" in sv or "明显劣化" in sv:
        return "sev-high", "badge-red"
    if "假警报" in pv or "假警报" in sv or "优化改善" in sv:
        return "sev-low", "badge-green"
    return "sev-mid", "badge-amber"


def _bar_html(pct: float, label: str | None = None) -> str:
    clamped = max(0.0, min(100.0, float(pct or 0.0)))
    cls = "high" if clamped >= 65.0 else ("mid" if clamped >= 30.0 else "low")
    txt = label if label is not None else f"{pct:.1f}%"
    return (
        f'<div class="bar-cell"><div>{_esc(txt)}</div>'
        f'<div class="bar-track"><div class="bar-fill {cls}" style="width:{clamped:.1f}%"></div></div></div>'
    )


def _state_stack_html(state_pct: dict[str, float] | None) -> str:
    if not state_pct:
        return "-"
    tip = (
        f"Running {state_pct['running']}% / Runnable {state_pct['runnable']}% / "
        f"Sleep {state_pct['sleep']}% / D-IO {state_pct['d_io']}% / D-non-IO {state_pct['d_non_io']}%"
    )
    return (
        f'<div class="stack-bar" title="{_esc(tip)}">'
        f'<span class="st-run" style="width:{state_pct["running"]}%"></span>'
        f'<span class="st-r" style="width:{state_pct["runnable"]}%"></span>'
        f'<span class="st-s" style="width:{state_pct["sleep"]}%"></span>'
        f'<span class="st-dio" style="width:{state_pct["d_io"]}%"></span>'
        f'<span class="st-dno" style="width:{state_pct["d_non_io"]}%"></span>'
        "</div>"
    )


def _copy_box_html(comment: str) -> str:
    if not comment:
        return ""
    return (
        '<div class="copy-box">'
        f'<div class="copy-text">{_esc(comment)}</div>'
        '<button type="button" class="btn btn-primary" onclick="copyTransferText(this)">复制转单评语</button>'
        "</div>"
    )


def _render_timeline_svg(timeline: list[dict[str, Any]], num_cpus: int) -> str:
    if not timeline:
        return ""
    width = 960
    height = 170
    pad_l, pad_r, pad_t, pad_b = 44, 16, 16, 28
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    max_cores = max(float(num_cpus), max((float(x["cores_used"]) for x in timeline), default=1.0), 1.0)
    n = len(timeline)
    step = plot_w / max(n, 1)
    bar_w = max(2.0, step * 0.78)

    grid_lines: list[str] = []
    for frac in (0.25, 0.5, 0.75, 1.0):
        y = pad_t + plot_h * (1.0 - frac)
        lbl = f"{max_cores * frac:.1f}核"
        grid_lines.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            f'stroke="#e2e8f0" stroke-dasharray="3,3" />'
            f'<text x="{pad_l - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="10" fill="#64748b">{lbl}</text>'
        )

    bars: list[str] = []
    x_labels: list[str] = []
    label_every = max(1, n // 8)
    for idx, pt in enumerate(timeline):
        cores = float(pt["cores_used"])
        h = max(1.5, (cores / max_cores) * plot_h) if cores > 0 else 0.0
        x = pad_l + idx * step + (step - bar_w) / 2.0
        y = pad_t + plot_h - h
        color = "#dc2626" if pt.get("is_peak") else "#3b82f6"
        tip = f"{pt['offset_sec']}s（+{pt.get('span_sec', 1)}s）: {cores:.2f} 核 ({pt['util_pct']}%)"
        bars.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{h:.1f}" rx="1.5" fill="{color}">'
            f"<title>{_esc(tip)}</title></rect>"
        )
        if idx % label_every == 0 or idx == n - 1:
            x_labels.append(
                f'<text x="{x + bar_w / 2:.1f}" y="{height - 8}" text-anchor="middle" '
                f'font-size="10" fill="#64748b">{pt["offset_sec"]:.0f}s</text>'
            )

    return (
        f'<div class="svg-wrap"><svg viewBox="0 0 {width} {height}" style="width:100%;max-height:210px;display:block">'
        f"{''.join(grid_lines)}"
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{width - pad_r}" y2="{pad_t + plot_h}" stroke="#94a3b8" />'
        f"{''.join(bars)}{''.join(x_labels)}</svg></div>"
        '<div class="legend">'
        '<span><i class="dot" style="background:#dc2626"></i>自动识别峰值窗口</span>'
        '<span><i class="dot" style="background:#3b82f6"></i>其余时段每秒平均占用核数（悬停柱条可看明细）</span>'
        "</div>"
    )


def _render_single_html_body(summary: dict[str, Any]) -> str:
    if summary.get("error"):
        return (
            '<div class="card verdict-card sev-high">'
            f'<h2>Trace 解析失败：{_esc(summary.get("source_name") or summary.get("source_path"))}</h2>'
            f'<p>{_esc(summary["error"])}</p></div>'
        )

    ov = summary.get("overview") or {}
    diag = summary.get("diagnosis") or {}
    sev_cls, sev_badge = _sev_class(diag)
    conf = str(diag.get("confidence") or "低")
    conf_badge = "badge-green" if conf == "高" else ("badge-amber" if conf == "中" else "badge-gray")

    parts: list[str] = []

    # 知识库撞库卡片
    mem_hits = summary.get("memory_matches") or []
    if mem_hits:
        m_li = "".join(
            f'<li><span class="badge {"badge-purple" if m.get("status") == "confirmed" else "badge-gray"}">'
            f'{"已确认" if m.get("status") == "confirmed" else "候选"} #{m["case_id"]}</span> '
            f'<strong>{_esc(m["case_title"])}</strong>（归属：{_esc(m.get("owner_team") or "未指定")}）：{_esc(m.get("root_cause_detail"))}</li>'
            for m in mem_hits[:3]
        )
        parts.append(f'<div class="card memory-card"><h2>知识库撞库命中（power_memory.db 只读召回）</h2><ul class="clues">{m_li}</ul></div>')

    # 顶部结论卡片
    clues_html = "".join(f"<li>{_esc(c)}</li>" for c in (diag.get("clues") or []))
    conv_db_kv = (
        f'<div class="kv"><div class="k">已保留转换 .db</div><div class="v"><code>{_esc(ov.get("converted_db_path"))}</code></div></div>'
        if ov.get("converted_db_path")
        else ""
    )
    elapsed_kv = (
        f'<div class="kv"><div class="k">分析耗时 / 排序模式</div><div class="v">{_esc(ov.get("analysis_elapsed_ms"))} ms / {_esc(ov.get("sort_by") or "power")}</div></div>'
        if ov.get("analysis_elapsed_ms") is not None
        else ""
    )
    parts.append(
        f'<div class="card verdict-card {sev_cls}">'
        '<div class="badges">'
        f'<span class="badge {sev_badge}">{_esc(diag.get("severity_verdict"))}</span>'
        f'<span class="badge badge-blue">死法：{_esc(diag.get("pattern_type"))}</span>'
        f'<span class="badge {conf_badge}">置信度：{_esc(conf)}</span>'
        f'<span class="badge badge-gray">归属：{_esc(diag.get("owner_team"))}</span>'
        "</div>"
        f'<div class="headline">{_esc(diag.get("headline"))}</div>'
        f'<div class="fp-box"><strong>标准化共性指纹：</strong>{_esc(diag.get("fingerprint"))}</div>'
        '<div class="kv-grid">'
        f'<div class="kv"><div class="k">分析时间窗</div><div class="v">{_esc(ov.get("window_range_desc"))}</div></div>'
        f'<div class="kv"><div class="k">自动定位峰值窗</div><div class="v">{_esc(ov.get("peak_window"))}</div></div>'
        f'<div class="kv"><div class="k">CPU 核数 / 过滤条件</div><div class="v">{_esc(ov.get("num_cpus"))} 核 / {_esc(ov.get("process_filter") or "全机")}</div></div>'
        f'<div class="kv"><div class="k">检测到的数据表能力</div><div class="v">{_esc(", ".join(ov.get("capabilities") or []) or "无")}</div></div>'
        f"{elapsed_kv}{conv_db_kv}"
        "</div>"
        f'<div><strong>核心线索：</strong><ul class="clues">{clues_html}</ul></div>'
        f'{_copy_box_html(str(diag.get("transfer_comment") or ""))}'
        "</div>"
    )

    # 峰值 5 秒 Top 5 线程快览
    peak_top = summary.get("peak_window_top_threads") or []
    if peak_top:
        pt_rows = "".join(
            f"<tr><td><code>{_esc(pt['process_name'])}</code> / <strong>{_esc(pt['thread_name'])}</strong></td>"
            f'<td class="num">{pt["tid"]}</td><td class="num">{pt["running_ms"]}</td>'
            f"<td>{_bar_html(float(pt['pct_of_one_core']))}</td><td class=\"num\">{pt['sched_count']}</td></tr>"
            for pt in peak_top
        )
        parts.append(
            f'<div class="card"><h2>峰值 5 秒窗口 Top 5 线程快览（{_esc(ov.get("peak_window"))}）</h2>'
            '<div class="table-wrap"><table class="filterable"><thead><tr><th>进程 / 线程</th><th class="num">TID</th>'
            '<th class="num">Running(ms)</th><th>占单核</th><th class="num">调度次数</th></tr></thead>'
            f"<tbody>{pt_rows}</tbody></table></div></div>"
        )

    # 每秒 CPU 负载时间线
    timeline = summary.get("timeline_1s") or []
    if timeline:
        parts.append(
            '<div class="card"><h2>CPU 每秒负载趋势（红色为自动定位峰值窗）</h2>'
            f'{_render_timeline_svg(timeline, int(ov.get("num_cpus") or 1))}</div>'
        )

    # 1. 各 CPU 核负载与频率
    cpu_sum = summary.get("cpu_summary") or []
    if cpu_sum:
        rows = []
        for c in cpu_sum:
            tier = c.get("tier") or ""
            t_cls = "badge-red" if tier == "大核" else ("badge-amber" if tier == "中核" else "badge-gray")
            avg_m = f"{c['avg_mhz']:.0f}" if c.get("avg_mhz") is not None else "无数据"
            max_m = f"{c['max_mhz']:.0f}" if c.get("max_mhz") is not None else "无数据"
            hi_p = f"{c['high_freq_pct']:.1f}%" if c.get("high_freq_pct") is not None else "无数据"
            rows.append(
                f"<tr><td><strong>CPU{c['cpu']}</strong></td>"
                f'<td><span class="badge {t_cls}">{_esc(tier)}</span></td>'
                f"<td>{_bar_html(float(c['util_pct']))}</td>"
                f'<td class="num">{c["busy_ms"]}</td>'
                f'<td class="num">{_esc(avg_m)}</td>'
                f'<td class="num">{_esc(max_m)}</td>'
                f'<td class="num">{_esc(hi_p)}</td></tr>'
            )
        parts.append(
            '<div class="card"><h2>1. 各 CPU 核负载与频率分布</h2><div class="table-wrap"><table>'
            "<thead><tr><th>CPU</th><th>核簇</th><th>利用率</th><th class=\"num\">忙碌(ms)</th>"
            '<th class="num">均频(MHz)</th><th class="num">最高频(MHz)</th><th class="num">高频占比</th></tr></thead>'
            f"<tbody>{''.join(rows)}</tbody></table></div></div>"
        )

    # 2. 进程级 Top 10
    procs = summary.get("top_processes") or []
    if procs:
        rows = []
        for p in procs[:10]:
            wm = f"{p['weighted_mhz_ms']:.0f}" if p.get("weighted_mhz_ms") is not None else "-"
            ep = f"{p['est_power_share_pct']}%" if p.get("est_power_share_pct") is not None else "-"
            rows.append(
                f"<tr><td><code>{_esc(p['process_name'])}</code></td>"
                f'<td class="num">{p["pid"]}</td>'
                f'<td class="num">{p["active_threads"]}</td>'
                f'<td class="num">{p["running_ms"]}</td>'
                f"<td>{_bar_html(float(p['pct_of_one_core']))}</td>"
                f'<td class="num">{p["pct_of_all_cores"]}%</td>'
                f'<td class="num">{_esc(wm)}</td>'
                f'<td class="num"><strong>{_esc(ep)}</strong></td>'
                f'<td class="num">{p["sched_count"]}</td></tr>'
            )
        parts.append(
            '<div class="card"><h2>2. 进程级 CPU Running Top 10（含频点加权算力）</h2><div class="table-wrap"><table class="filterable">'
            '<thead><tr><th>进程名</th><th class="num">PID</th><th class="num">活跃线程</th>'
            '<th class="num">Running(ms)</th><th>占单核</th><th class="num">占全机</th>'
            '<th class="num">频点算力(MHz·ms)</th><th class="num">估算能耗占比</th><th class="num">调度</th></tr></thead>'
            f"<tbody>{''.join(rows)}</tbody></table></div></div>"
        )

    # 3. 线程级 Top 15（含五态堆叠条与频点加权算力）
    threads = summary.get("top_threads") or []
    if threads:
        rows = []
        for t in threads[:15]:
            r_val = t.get("runnable_ms")
            d_val = t.get("uninterruptible_ms")
            r_cls = "warn-num" if (r_val is not None and float(r_val) >= 200.0) else ""
            d_cls = "warn-num" if (d_val is not None and float(d_val) >= 200.0) else ""
            r_txt = f"{r_val}" if r_val is not None else "-"
            d_txt = f"{d_val}" if d_val is not None else "-"
            wm = f"{t['weighted_mhz_ms']:.0f}" if t.get("weighted_mhz_ms") is not None else "-"
            ep = f"{t['est_power_share_pct']}%" if t.get("est_power_share_pct") is not None else "-"
            rows.append(
                f"<tr><td><code>{_esc(t['process_name'])}</code> / <strong>{_esc(t['thread_name'])}</strong></td>"
                f'<td class="num">{t["tid"]}</td>'
                f'<td class="num">{t["running_ms"]}</td>'
                f"<td>{_bar_html(float(t['pct_of_one_core']))}</td>"
                f"<td>{_bar_html(float(t['big_core_pct']))}</td>"
                f'<td class="num">{_esc(wm)}</td>'
                f'<td class="num"><strong>{_esc(ep)}</strong></td>'
                f'<td class="num">{t["sched_count"]}</td>'
                f'<td class="num">{t["avg_slice_ms"]}</td>'
                f'<td class="num {r_cls}">{_esc(r_txt)}</td>'
                f'<td class="num {d_cls}">{_esc(d_txt)}</td>'
                f"<td>{_state_stack_html(t.get('state_breakdown_pct'))}</td>"
                f"<td>{_esc(t['cpu_dist'])}</td></tr>"
            )
        parts.append(
            '<div class="card"><h2>3. 线程级 CPU Running Top 15（含频点算力与五态生命周期）</h2>'
            '<div class="legend" style="margin-bottom:8px">'
            '<span><i class="dot" style="background:#15803d"></i>Running</span>'
            '<span><i class="dot" style="background:#86efac"></i>Runnable</span>'
            '<span><i class="dot" style="background:#cbd5e1"></i>Sleep</span>'
            '<span><i class="dot" style="background:#f97316"></i>D-IO</span>'
            '<span><i class="dot" style="background:#92400e"></i>D-non-IO</span>'
            "</div>"
            '<div class="table-wrap"><table class="filterable">'
            '<thead><tr><th>进程 / 线程</th><th class="num">TID</th><th class="num">Running(ms)</th>'
            '<th>占单核</th><th>大核占比</th><th class="num">MHz·ms</th><th class="num">能耗占比</th>'
            '<th class="num">调度</th><th class="num">均长(ms)</th><th class="num">Runnable</th>'
            '<th class="num">D态(ms)</th><th>五态占比</th><th>主要核落点</th></tr></thead>'
            f"<tbody>{''.join(rows)}</tbody></table></div></div>"
        )

    # 4. 打点方法
    slices_map = summary.get("top_slices_by_tid") or {}
    if slices_map:
        cards = []
        for tid_str, info in slices_map.items():
            ipc = info.get("ipc_summary") or {}
            ipc_html = (
                f'<div style="margin-bottom:6px"><span class="badge badge-amber">'
                f'Binder/IPC：{ipc["ipc_count"]}/{ipc["total_slice_count"]} 次（{ipc["ipc_count_pct"]}%）'
                f' · {ipc["ipc_total_ms"]}ms（占打点耗时 {ipc["ipc_dur_pct"]}%）</span></div>'
                if ipc.get("ipc_count", 0) > 0
                else ""
            )
            dur_li = "".join(
                f"<li><code>{_esc(s['name'])}</code>：累计 <strong>{s['total_ms']}ms</strong>"
                f"（{s['count']} 次，均 {s['avg_ms']}ms，最大 {s['max_ms']}ms）</li>"
                for s in (info.get("by_duration") or [])[:6]
            )
            cnt_li = "".join(
                f"<li><code>{_esc(s['name'])}</code>：<strong>{s['count']} 次</strong>（累计 {s['total_ms']}ms）</li>"
                for s in (info.get("by_count") or [])[:5]
            )
            cards.append(
                f'<div class="sub-card"><h3>TID={_esc(tid_str)}</h3>'
                + ipc_html
                + (f"<div><strong>按累计耗时 Top</strong><ul>{dur_li}</ul></div>" if dur_li else "")
                + (f'<div style="margin-top:8px"><strong>按调用频次 Top</strong><ul>{cnt_li}</ul></div>' if cnt_li else "")
                + "</div>"
            )
        parts.append(f'<div class="card"><h2>4. 头号线程打点方法（Slice / callstack）</h2><div class="two-col">{"".join(cards)}</div></div>')

    # 5. HiPerf 火焰图热点 + 业务调用链回溯
    perfs = summary.get("top_perf_symbols") or []
    if perfs:
        scope_txt = ov.get("perf_scope") or "全机汇总"
        rows = []
        for p in perfs[:15]:
            biz_html = (
                f'<span class="badge badge-purple">{_esc(p["business_caller"])}</span>'
                if p.get("business_caller")
                else "-"
            )
            chain_html = f'<code>{_esc(p["caller_chain"])}</code>' if p.get("caller_chain") else "-"
            rows.append(
                f"<tr><td><code>{_esc(p['symbol'])}</code></td>"
                f"<td>{biz_html}</td>"
                f"<td><code>{_esc(p['file_path'])}</code></td>"
                f'<td class="num">{p["samples"]}</td>'
                f'<td class="num">{p.get("event_count", p["samples"])}</td>'
                f"<td>{_bar_html(float(p['share_pct']))}</td>"
                f"<td>{chain_html}</td></tr>"
            )
        parts.append(
            f'<div class="card"><h2>5. HiPerf 火焰图平顶热点与业务调用链回溯（范围：{_esc(scope_txt)}）</h2>'
            '<div class="table-wrap"><table class="filterable">'
            '<thead><tr><th>热点叶函数</th><th>业务层回溯调用者</th><th>所在模块 (.so)</th>'
            '<th class="num">采样行</th><th class="num">加权计数</th><th>占比</th><th>调用栈链路</th></tr></thead>'
            f"<tbody>{''.join(rows)}</tbody></table></div></div>"
        )

    # 6. 唤醒链路 + Binder 跨进程 A->B 配对
    wakers_map = summary.get("top_wakers_by_tid") or {}
    binder_pairs = summary.get("binder_pairs") or []
    if wakers_map or binder_pairs:
        w_blocks: list[str] = []
        for tid_str, wlist in wakers_map.items():
            badges = " ".join(
                f'<span class="badge badge-gray">{_esc(w["waker_process"])}/{_esc(w["waker_thread"])} ({w["wakeup_count"]}次)</span>'
                for w in wlist[:6]
            )
            w_blocks.append(f'<div style="margin:6px 0"><strong>TID={_esc(tid_str)}</strong> 被唤醒 Top：{badges}</div>')
        if binder_pairs:
            bp_rows = "".join(
                f"<tr><td><code>{_esc(bp['client_process'])}</code></td>"
                f"<td><code>{_esc(bp['server_process'])}</code></td>"
                f'<td class="num">{bp["count"]}</td><td class="num">{bp["total_ms"]}</td>'
                f'<td class="num">{bp["max_ms"]}</td><td><span class="badge badge-gray">{_esc(bp["source"])}</span></td></tr>'
                for bp in binder_pairs[:10]
            )
            w_blocks.append(
                '<h3>Binder 跨进程调用对（发起方 → 服务端）</h3><div class="table-wrap"><table class="filterable">'
                '<thead><tr><th>发起方 (Client)</th><th>服务端 (Server)</th><th class="num">次数</th>'
                '<th class="num">累计(ms)</th><th class="num">最长(ms)</th><th>来源</th></tr></thead>'
                f"<tbody>{bp_rows}</tbody></table></div>"
            )
        parts.append(f'<div class="card"><h2>6. 唤醒链路与 Binder 跨进程配对</h2>{"".join(w_blocks)}</div>')

    # 7. 帧率 / 高刷 / 卡顿帧
    frame_info = summary.get("frame_analysis") or {}
    if frame_info:
        hi_badge = (
            '<span class="badge badge-red">疑似高刷锁死</span>'
            if frame_info.get("high_refresh_suspected")
            else '<span class="badge badge-green">刷新率正常</span>'
        )
        jank_b_cls = "badge-red" if float(frame_info.get("jank_pct") or 0.0) >= 5.0 else "badge-gray"
        f_kv = (
            '<div class="badges">'
            f"{hi_badge}"
            f'<span class="badge {jank_b_cls}">卡顿：{frame_info.get("jank_frames", 0)}/{frame_info.get("total_frames", 0)} ({frame_info.get("jank_pct", 0.0)}%) · {_esc(frame_info.get("jank_side"))}</span>'
            f'<span class="badge badge-blue">RS 帧率：{_esc(frame_info.get("rs_fps") if frame_info.get("rs_fps") is not None else "无数据")} fps</span>'
            f'<span class="badge badge-blue">App 最高：{_esc(frame_info.get("app_max_fps") if frame_info.get("app_max_fps") is not None else "无数据")} fps</span>'
            "</div>"
        )
        f_rows = "".join(
            f"<tr><td><code>{_esc(fp['process_name'])}</code></td>"
            f'<td><span class="badge {"badge-amber" if fp["side"] == "RS合成侧" else "badge-blue"}">{_esc(fp["side"])}</span></td>'
            f'<td class="num">{fp["frame_count"]}</td><td class="num"><strong>{fp["est_fps"]}</strong></td>'
            f'<td class="num">{fp["jank_count"]}</td><td>{_bar_html(float(fp["jank_pct"]))}</td>'
            f'<td class="num">{fp["avg_frame_ms"]}</td><td class="num">{fp["max_frame_ms"]}</td></tr>'
            for fp in (frame_info.get("by_process") or [])[:10]
        )
        f_table = (
            '<div class="table-wrap"><table class="filterable">'
            '<thead><tr><th>进程名</th><th>归属侧</th><th class="num">帧数</th><th class="num">估算FPS</th>'
            '<th class="num">卡顿帧</th><th>卡顿比</th><th class="num">均耗时(ms)</th><th class="num">最长帧(ms)</th></tr></thead>'
            f"<tbody>{f_rows}</tbody></table></div>"
            if f_rows
            else ""
        )
        parts.append(
            f'<div class="card"><h2>7. 帧率、高刷与卡顿帧分析（来源：{_esc(frame_info.get("source"))}）</h2>{f_kv}{f_table}</div>'
        )

    # 8. 阻塞函数、锁竞争与抢核受害者
    blk_info = summary.get("blocking_analysis") or {}
    if blk_info:
        b_blocks: list[str] = []
        if blk_info.get("d_state_blockers"):
            d_rows = "".join(
                f"<tr><td><code>{_esc(d['process_name'])}</code> / <strong>{_esc(d['thread_name'])}</strong></td>"
                f'<td class="num">{d["tid"]}</td><td><code>{_esc(d["blocked_function"])}</code></td>'
                f'<td><span class="badge {"badge-red" if (d.get("is_pagefault") or d.get("is_io_wait")) else "badge-gray"}">'
                f'{"PageFault/IO" if (d.get("is_pagefault") or d.get("is_io_wait")) else "内核阻塞"}</span></td>'
                f'<td class="num">{d["count"]}</td><td class="num">{d["total_ms"]}</td><td class="num">{d["max_ms"]}</td></tr>'
                for d in blk_info["d_state_blockers"][:10]
            )
            b_blocks.append(
                '<h3>8A. D 态阻塞函数 Top 10</h3><div class="table-wrap"><table class="filterable">'
                '<thead><tr><th>进程 / 线程</th><th class="num">TID</th><th>阻塞函数</th><th>类型</th>'
                '<th class="num">次数</th><th class="num">累计(ms)</th><th class="num">最长(ms)</th></tr></thead>'
                f"<tbody>{d_rows}</tbody></table></div>"
            )
        if blk_info.get("runnable_victims"):
            r_rows = "".join(
                f"<tr><td><code>{_esc(r['process_name'])}</code> / <strong>{_esc(r['thread_name'])}</strong></td>"
                f'<td class="num">{r["tid"]}</td>'
                f'<td class="num {"warn-num" if r.get("is_starved_victim") else ""}">{r["runnable_ms"]}</td>'
                f'<td class="num">{r["runnable_count"]}</td><td class="num">{r["max_runnable_ms"]}</td>'
                f'<td class="num">{r["running_ms"]}</td>'
                f'<td><span class="badge {"badge-red" if r.get("is_starved_victim") else "badge-gray"}">'
                f'{"严重等核" if r.get("is_starved_victim") else "正常"}</span></td></tr>'
                for r in blk_info["runnable_victims"][:10]
            )
            b_blocks.append(
                '<h3>8B. Runnable（等核排队）受害者 Top 10</h3><div class="table-wrap"><table class="filterable">'
                '<thead><tr><th>进程 / 线程</th><th class="num">TID</th><th class="num">Runnable(ms)</th>'
                '<th class="num">排队次数</th><th class="num">最长单次(ms)</th><th class="num">Running(ms)</th><th>评估</th></tr></thead>'
                f"<tbody>{r_rows}</tbody></table></div>"
            )
        if blk_info.get("lock_contention_slices"):
            l_rows = "".join(
                f"<tr><td><code>{_esc(lc['process_name'])}</code> / <strong>{_esc(lc['thread_name'])}</strong></td>"
                f'<td class="num">{lc["tid"]}</td><td><code>{_esc(lc["name"])}</code></td>'
                f'<td class="num">{lc["count"]}</td><td class="num">{lc["total_ms"]}</td><td class="num">{lc["max_ms"]}</td></tr>'
                for lc in blk_info["lock_contention_slices"][:10]
            )
            b_blocks.append(
                '<h3>8C. 锁竞争 / 同步等待打点 Top 10</h3><div class="table-wrap"><table class="filterable">'
                '<thead><tr><th>进程 / 线程</th><th class="num">TID</th><th>锁/等待打点</th>'
                '<th class="num">次数</th><th class="num">累计(ms)</th><th class="num">最长(ms)</th></tr></thead>'
                f"<tbody>{l_rows}</tbody></table></div>"
            )
        parts.append(f'<div class="card"><h2>8. 阻塞函数、锁竞争与等核受害者（D态 / Runnable / Lock）</h2>{"".join(b_blocks)}</div>')

    # 9. 内存水位与 GC 抖动关联
    mem_info = summary.get("memory_gc_analysis") or {}
    if mem_info:
        m_badges = []
        if mem_info.get("gc_count", 0) > 0:
            gc_cls = "badge-red" if mem_info.get("gc_storm_suspected") else "badge-amber"
            m_badges.append(
                f'<span class="badge {gc_cls}">GC：{mem_info["gc_count"]} 次 / {mem_info["gc_total_ms"]}ms ({mem_info["gc_freq_per_sec"]}/s)</span>'
            )
        if mem_info.get("min_mem_available_mb") is not None:
            lm_cls = "badge-red" if mem_info.get("low_memory_suspected") else "badge-green"
            m_badges.append(
                f'<span class="badge {lm_cls}">系统最低可用内存：{mem_info["min_mem_available_mb"]} MB</span>'
            )
        m_blocks: list[str] = [f'<div class="badges">{"".join(m_badges)}</div>'] if m_badges else []
        if mem_info.get("process_memory"):
            pm_rows = "".join(
                f"<tr><td><code>{_esc(pm['process_name'])}</code></td><td class=\"num\">{pm['pid']}</td>"
                f"<td><code>{_esc(pm['metric_name'])}</code></td><td class=\"num\">{pm['min_mb']}</td>"
                f'<td class="num"><strong>{pm["peak_mb"]}</strong></td>'
                f'<td class="num {"warn-num" if pm["delta_mb"] >= 50.0 else ""}">{pm["delta_mb"]:+.2f}</td></tr>'
                for pm in mem_info["process_memory"][:10]
            )
            m_blocks.append(
                '<h3>9A. 进程内存峰值与窗口变化</h3><div class="table-wrap"><table class="filterable">'
                '<thead><tr><th>进程名</th><th class="num">PID</th><th>指标</th>'
                '<th class="num">最低(MB)</th><th class="num">峰值(MB)</th><th class="num">窗口变化(MB)</th></tr></thead>'
                f"<tbody>{pm_rows}</tbody></table></div>"
            )
        if mem_info.get("gc_slices"):
            g_rows = "".join(
                f"<tr><td><code>{_esc(g['process_name'])}</code> / <strong>{_esc(g['thread_name'])}</strong></td>"
                f'<td class="num">{g["tid"]}</td><td><code>{_esc(g["name"])}</code></td>'
                f'<td class="num">{g["count"]}</td><td class="num">{g["total_ms"]}</td><td class="num">{g["max_ms"]}</td></tr>'
                for g in mem_info["gc_slices"][:10]
            )
            m_blocks.append(
                '<h3>9B. GC 抖动打点 Top 10</h3><div class="table-wrap"><table class="filterable">'
                '<thead><tr><th>进程 / 线程</th><th class="num">TID</th><th>GC 打点</th>'
                '<th class="num">次数</th><th class="num">累计(ms)</th><th class="num">最长(ms)</th></tr></thead>'
                f"<tbody>{g_rows}</tbody></table></div>"
            )
        parts.append(f'<div class="card"><h2>9. 内存水位与 GC 抖动关联（Memory / GC）</h2>{"".join(m_blocks)}</div>')

    # 10. 系统功耗、温控与 GPU 计数器
    pwr_info = summary.get("power_counter_analysis") or {}
    if pwr_info:
        p_blocks: list[str] = []
        if pwr_info.get("counters"):
            c_rows_list = []
            for c in pwr_info["counters"][:15]:
                p_vs_val = c.get("peak_vs_overall_pct")
                p_vs_txt = f"{p_vs_val:+.1f}%" if p_vs_val is not None else "-"
                p_avg_txt = c["peak_window_avg"] if c.get("peak_window_avg") is not None else "-"
                c_rows_list.append(
                    f'<tr><td><span class="badge badge-blue">{_esc(c["category"])}</span></td>'
                    f"<td><code>{_esc(c['name'])}</code></td>"
                    f'<td class="num">{c["samples"]}</td><td class="num">{c["min_val"]}</td>'
                    f'<td class="num">{c["avg_val"]}</td><td class="num">{c["max_val"]}</td>'
                    f'<td class="num">{_esc(p_avg_txt)}</td>'
                    f'<td class="num {"warn-num" if (p_vs_val or 0.0) >= 20.0 else ""}">{_esc(p_vs_txt)}</td></tr>'
                )
            p_blocks.append(
                '<div class="table-wrap"><table class="filterable">'
                '<thead><tr><th>类别</th><th>计数器</th><th class="num">采样</th><th class="num">最小</th>'
                '<th class="num">全段均值</th><th class="num">最大</th><th class="num">CPU峰值窗均值</th><th class="num">峰值较全段</th></tr></thead>'
                f"<tbody>{''.join(c_rows_list)}</tbody></table></div>"
            )
        if pwr_info.get("hisys_power_events"):
            ev_badges = " ".join(
                f'<span class="badge badge-amber">{_esc(e["event_name"])} ({e["count"]}次)</span>'
                for e in pwr_info["hisys_power_events"][:10]
            )
            p_blocks.append(f'<div style="margin-top:10px"><strong>HiSysEvent 电源/持锁/温控事件：</strong>{ev_badges}</div>')
        parts.append(f'<div class="card"><h2>10. 系统功耗、温控与 GPU 计数器（含 CPU 峰值窗联动）</h2>{"".join(p_blocks)}</div>')

    # 11. CPU Idle 深度与内核硬件中断 IRQ
    idle_info = summary.get("cpu_idle_analysis") or {}
    irq_info = summary.get("irq_analysis") or {}
    if idle_info or irq_info:
        ii_blocks: list[str] = []
        if idle_info:
            poor_b = '<span class="badge badge-red">深睡偏低（疑似高频唤醒）</span>' if idle_info.get("poor_deep_idle") else '<span class="badge badge-green">深睡正常</span>'
            ii_blocks.append(
                '<div class="badges">'
                f"{poor_b}"
                f'<span class="badge badge-gray">Active: {idle_info["avg_active_pct"]}%</span>'
                f'<span class="badge badge-amber">浅睡(WFI): {idle_info["avg_shallow_idle_pct"]}%</span>'
                f'<span class="badge badge-green">深睡(C1+): {idle_info["avg_deep_idle_pct"]}%</span>'
                "</div>"
            )
            if idle_info.get("by_cpu"):
                ic_rows = "".join(
                    f"<tr><td><strong>CPU{ic['cpu']}</strong></td><td>{_esc(ic['tier'])}</td>"
                    f'<td class="num">{ic["active_pct"]}%</td><td class="num">{ic["shallow_idle_pct"]}%</td>'
                    f"<td>{_bar_html(float(ic['deep_idle_pct']))}</td></tr>"
                    for ic in idle_info["by_cpu"]
                )
                ii_blocks.append(
                    '<div class="table-wrap"><table><thead><tr><th>CPU</th><th>核簇</th>'
                    '<th class="num">Active</th><th class="num">浅睡</th><th>深睡占比</th></tr></thead>'
                    f"<tbody>{ic_rows}</tbody></table></div>"
                )
        if irq_info and irq_info.get("hw_irqs"):
            iq_rows = "".join(
                f"<tr><td><code>{_esc(iq['name'])}</code></td><td class=\"num\">{iq['count']}</td>"
                f'<td class="num">{iq["total_ms"]}</td><td class="num">{iq["avg_ms"]}</td>'
                f'<td class="num">{iq["max_ms"]}</td><td class="num">{iq["pct_of_one_core"]}%</td></tr>'
                for iq in irq_info["hw_irqs"][:12]
            )
            ii_blocks.append(
                '<h3>硬件中断 IRQ Top 12</h3><div class="table-wrap"><table class="filterable">'
                '<thead><tr><th>中断源</th><th class="num">触发次数</th><th class="num">累计(ms)</th>'
                '<th class="num">均耗时(ms)</th><th class="num">最长(ms)</th><th class="num">占单核</th></tr></thead>'
                f"<tbody>{iq_rows}</tbody></table></div>"
            )
        if irq_info and irq_info.get("kernel_irq_threads"):
            k_badges = " ".join(
                f'<span class="badge badge-gray">{_esc(k["thread_name"])} ({k["running_ms"]}ms / {k["sched_count"]}次)</span>'
                for k in irq_info["kernel_irq_threads"][:8]
            )
            ii_blocks.append(f'<div style="margin-top:8px"><strong>内核中断/工作线程：</strong>{k_badges}</div>')
        parts.append(f'<div class="card"><h2>11. CPU Idle 休眠深度与内核硬件中断（Idle / IRQ）</h2>{"".join(ii_blocks)}</div>')

    # 12. 深度功耗归因（核簇拖睡、跨核迁移、温控降频、持锁与供电域深睡）
    pi_info = summary.get("power_insights") or {}
    if pi_info:
        pi_blocks: list[str] = []
        badges: list[str] = []
        cr = pi_info.get("cluster_residency") or {}
        mig = pi_info.get("cpu_migration") or {}
        th = pi_info.get("thermal_throttling") or {}
        wld = pi_info.get("wakelock_domain_idle") or {}

        if cr.get("big_cluster_wake_blocked"):
            badges.append('<span class="badge badge-red">单线程拖死大核簇深睡</span>')
        if mig.get("frequent_migration_suspected"):
            badges.append('<span class="badge badge-amber">疑似高频跨核簇迁移</span>')
        if th.get("thermal_throttling_suspected"):
            badges.append('<span class="badge badge-red">疑似温控限频/锁低频</span>')
        if th.get("max_temp_c") is not None:
            badges.append(f'<span class="badge badge-gray">最高温: {th["max_temp_c"]}℃</span>')
        if badges:
            pi_blocks.append(f'<div class="badges">{"".join(badges)}</div>')

        if th.get("summary_note"):
            pi_blocks.append(f'<div style="margin:6px 0"><strong>温控限频判断：</strong>{_esc(th["summary_note"])}</div>')

        if cr.get("top_big_cluster_sole_holders"):
            h_rows = "".join(
                f"<tr><td>{_esc(h['tier'])}</td><td><code>{_esc(h['process_name'])}</code> / <code>{_esc(h['thread_name'])}</code></td>"
                f'<td class="num">{h["tid"]}</td><td class="num"><strong>{h["sole_holder_ms"]}</strong></td>'
                f'<td class="num">{h["sole_share_of_cluster_pct"]}%</td><td class="num">{h["sole_pct_of_window"]}%</td></tr>'
                for h in cr["top_big_cluster_sole_holders"][:8]
            )
            pi_blocks.append(
                '<h3>独自撑住大/中核簇无法下电的元凶线程（Last-Man-Standing）</h3>'
                '<div class="table-wrap"><table class="filterable"><thead><tr>'
                '<th>核簇</th><th>进程 / 线程</th><th class="num">TID</th><th class="num">独占拖睡(ms)</th>'
                '<th class="num">占核簇活跃</th><th class="num">占窗口</th></tr></thead>'
                f"<tbody>{h_rows}</tbody></table></div>"
            )

        if mig.get("top_migrating_threads"):
            m_rows = "".join(
                f"<tr><td><code>{_esc(m['process_name'])}</code> / <code>{_esc(m['thread_name'])}</code></td>"
                f'<td class="num">{m["tid"]}</td><td class="num">{m["total_migrations"]}</td>'
                f'<td class="num"><strong>{m["cross_tier_migrations"]}</strong></td>'
                f'<td class="num">{m["big_small_jumps"]}</td><td class="num">{m["cross_tier_per_sec"]}/s</td></tr>'
                for m in mig["top_migrating_threads"][:8]
            )
            pi_blocks.append(
                '<h3>跨核簇频繁迁移线程（Cross-Tier Migration）</h3>'
                '<div class="table-wrap"><table class="filterable"><thead><tr>'
                '<th>进程 / 线程</th><th class="num">TID</th><th class="num">总迁移</th>'
                '<th class="num">跨核簇迁移</th><th class="num">大小核直跳</th><th class="num">频率</th></tr></thead>'
                f"<tbody>{m_rows}</tbody></table></div>"
            )

        if wld.get("wakelocks"):
            wl_badges = " ".join(
                f'<span class="badge badge-amber">{_esc(w["name"])} ({w["count"]}次'
                + (f' / {w["total_ms"]}ms)' if w.get("total_ms") is not None else ")")
                + "</span>"
                for w in wld["wakelocks"][:8]
            )
            pi_blocks.append(f'<div style="margin-top:8px"><strong>持锁事件：</strong>{wl_badges}</div>')

        if wld.get("domain_idle_events"):
            di_badges = " ".join(
                f'<span class="badge badge-gray">{_esc(d["name"])} ({d["samples"]}次)</span>'
                for d in wld["domain_idle_events"][:6]
            )
            pi_blocks.append(f'<div style="margin-top:6px"><strong>供电域深睡：</strong>{di_badges}</div>')

        if pi_blocks:
            parts.append(f'<div class="card"><h2>12. 深度功耗归因：核簇拖睡、跨核迁移、温控降频与持锁</h2>{"".join(pi_blocks)}</div>')

    # SmartPerf 复核速查与缺失表提示
    missing = ov.get("missing_tables") or []
    miss_line = f"<li><strong>本次 Trace 缺失表：</strong>{_esc(', '.join(missing))}</li>" if missing else ""
    parts.append(
        '<div class="card tips"><h2>SmartPerf-Host 人工复核速查</h2><ul>'
        f"{miss_line}"
        "<li><strong>快捷键：</strong><code>W</code> 放大、<code>S</code> 缩小、<code>A/D</code> 左右平移、<code>M</code> 框选高亮选中块边界及耗时。</li>"
        "<li><strong>5 种线程状态：</strong>深绿 <code>Running</code>（执行中）、浅绿 <code>Runnable</code>（排队等核，长则说明被抢核）、白 <code>Sleep</code>（等锁/IPC）、橙 <code>D-IO</code>（磁盘 IO / 低内存 pageFault 读 page cache）、棕 <code>D-non-IO</code>（内核内存管理等阻塞）。</li>"
        "</ul></div>"
    )
    return "\n".join(parts)


def _wrap_html_doc(title: str, subtitle: str, body_html: str) -> str:
    gen_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{_esc(title)}</title>\n"
        f"<style>{_HTML_CSS}</style>\n</head>\n<body>\n"
        '<div class="container">\n'
        '<div class="topbar">'
        f"<h1>{_esc(title)}</h1>"
        f'<div class="meta">{_esc(subtitle)} ｜ 生成时间：{_esc(gen_at)} ｜ 纯离线单文件报告</div>'
        "</div>\n"
        '<div class="toolbar">'
        '<input type="search" class="search-input" placeholder="按进程 / 线程 / 打点 / 中断名实时筛选表格..." oninput="filterTables(this.value)">'
        "</div>\n"
        f"{body_html}\n"
        "</div>\n"
        f"<script>{_HTML_JS}</script>\n"
        "</body>\n</html>\n"
    )


def render_single_html(summary: dict[str, Any]) -> str:
    name = summary.get("source_name") or "Trace"
    return _wrap_html_doc(
        f"CPU Trace 分析报告：{name}",
        f"来源：{summary.get('source_path') or name}",
        _render_single_html_body(summary),
    )


def render_batch_html(results: list[dict[str, Any]]) -> str:
    clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    high_sev_cnt = 0
    for r in results:
        diag = r.get("diagnosis") or {}
        fp = diag.get("fingerprint", "TRACE_CPU | unknown")
        clusters[fp].append(r)
        if "真高耗电" in str(diag.get("severity_verdict") or ""):
            high_sev_cnt += 1

    total = len(results)
    sorted_clusters = sorted(clusters.items(), key=lambda kv: -len(kv[1]))
    top_share = round(len(sorted_clusters[0][1]) * 100.0 / total, 1) if (sorted_clusters and total) else 0.0

    cluster_rows = []
    for idx, (fp, items) in enumerate(sorted_clusters, start=1):
        best_rep = max(items, key=_score_representative)
        d0 = best_rep.get("diagnosis") or {}
        pct = round(len(items) * 100.0 / total, 1) if total else 0.0
        _, sev_b = _sev_class(d0)
        cluster_rows.append(
            f'<tr><td class="num"><strong>#{idx}</strong></td>'
            f"<td><code>{_esc(fp)}</code></td>"
            f"<td>{_bar_html(pct, f'{len(items)} 份 ({pct}%)')}</td>"
            f'<td><span class="badge {sev_b}">{_esc(d0.get("pattern_type"))}</span></td>'
            f"<td>{_esc(d0.get('owner_team'))}</td>"
            f"<td><code>{_esc(best_rep.get('source_name'))}</code></td></tr>"
        )

    overview_html = (
        '<div class="card"><h2>批量共性概览</h2><div class="kv-grid">'
        f'<div class="kv"><div class="k">总样本数</div><div class="v">{total} 份</div></div>'
        f'<div class="kv"><div class="k">聚出共性指纹簇</div><div class="v">{len(sorted_clusters)} 类</div></div>'
        f'<div class="kv"><div class="k">头号共性占比</div><div class="v">{top_share}%</div></div>'
        f'<div class="kv"><div class="k">真高耗电 / 大核高频样本</div><div class="v">{high_sev_cnt} 份</div></div>'
        "</div>"
        '<div class="table-wrap"><table class="filterable">'
        '<thead><tr><th class="num">排名</th><th>标准化共性指纹</th><th>命中占比</th>'
        "<th>死法模式</th><th>建议责任方向</th><th>推荐代表样本（证据最全）</th></tr></thead>"
        f"<tbody>{''.join(cluster_rows)}</tbody></table></div></div>"
    )

    detail_blocks = []
    for idx, r in enumerate(results, start=1):
        diag = r.get("diagnosis") or {}
        _, sev_b = _sev_class(diag)
        open_attr = " open" if idx == 1 else ""
        detail_blocks.append(
            f'<details class="sample-detail"{open_attr}><summary>'
            f'<span>#{idx} {_esc(r.get("source_name"))}</span>'
            f'<span class="badge {sev_b}">{_esc(diag.get("pattern_type"))}</span>'
            f'<span class="badge badge-gray">{_esc(diag.get("owner_team"))}</span>'
            f'<span style="color:#64748b;font-weight:400;font-size:12px">{_esc(diag.get("fingerprint"))}</span>'
            f"</summary>{_render_single_html_body(r)}</details>"
        )

    body = overview_html + '<h2 style="margin:18px 0 10px;font-size:16px">各样本明细（点击展开/收起）</h2>' + "\n".join(detail_blocks)
    return _wrap_html_doc(
        f"批量 CPU Trace 共性聚类报告（共 {total} 份）",
        f"聚出 {len(sorted_clusters)} 个指纹簇",
        body,
    )


def render_diff_html(diff: dict[str, Any]) -> str:
    ov = diff["overview_diff"]
    sev_cls, sev_b = _sev_class({"power_verdict": diff.get("power_verdict"), "severity_verdict": diff.get("verdict")})
    big_mhz_delta = f"{ov['delta_big_avg_mhz']:+.0f} MHz" if ov.get("delta_big_avg_mhz") is not None else "-"

    parts: list[str] = [
        f'<div class="card verdict-card {sev_cls}">'
        '<div class="badges">'
        f'<span class="badge {sev_b}">对比结论：{_esc(diff["verdict"])}</span>'
        f'<span class="badge badge-blue">目标：{_esc(diff["target_name"])}</span>'
        f'<span class="badge badge-gray">基线：{_esc(diff["baseline_name"])}</span>'
        f'<span class="badge badge-gray">归属：{_esc(diff["owner_team"])}</span>'
        "</div>"
        f'<div class="headline">{_esc(diff["summary"])}</div>'
        f'<div class="fp-box"><strong>对比指纹：</strong>{_esc(diff["fingerprint"])}</div>'
        '<div class="kv-grid">'
        f'<div class="kv"><div class="k">全机占核变化</div><div class="v">{ov["baseline_cores_used"]} → {ov["target_cores_used"]} 核 ({ov["delta_cores_used"]:+.2f})</div></div>'
        f'<div class="kv"><div class="k">大核利用率变化</div><div class="v">{ov["baseline_big_util_pct"]}% → {ov["target_big_util_pct"]}% ({ov["delta_big_util_pct"]:+.1f}%)</div></div>'
        f'<div class="kv"><div class="k">大核均频变化</div><div class="v">{_esc(big_mhz_delta)}</div></div>'
        f'<div class="kv"><div class="k">频点算力变化 (MHz·ms/s)</div><div class="v">{ov["delta_weighted_mhz_per_s"]:+.1f}</div></div>'
        "</div>"
        f'{_copy_box_html(str(diff.get("transfer_comment") or ""))}'
        "</div>"
    ]

    if diff.get("process_diffs"):
        p_rows = []
        for p in diff["process_diffs"][:15]:
            dp = p["delta_pct_one_core"]
            cls = "warn-num" if dp >= 10.0 else ("ok-num" if dp <= -5.0 else "")
            b_cls = "badge-red" if p["status"] in ("新增热点", "显著劣化") else ("badge-green" if p["status"] == "明显回落" else "badge-gray")
            dw = f"{p['delta_weighted_mhz_per_s']:+.1f}" if p.get("delta_weighted_mhz_per_s") is not None else "-"
            p_rows.append(
                f"<tr><td><code>{_esc(p['process_name'])}</code></td>"
                f'<td class="num">{p["baseline_pct_one_core"]}%</td>'
                f'<td class="num">{p["target_pct_one_core"]}%</td>'
                f'<td class="num {cls}">{dp:+.1f}%</td>'
                f'<td class="num">{_esc(dw)}</td>'
                f'<td><span class="badge {b_cls}">{_esc(p["status"])}</span></td></tr>'
            )
        parts.append(
            '<div class="card"><h2>1. 进程级负载变化 Top 15（按劣化增量排序）</h2>'
            '<div class="table-wrap"><table class="filterable">'
            '<thead><tr><th>进程名</th><th class="num">基线占单核</th><th class="num">目标占单核</th>'
            '<th class="num">占单核变化</th><th class="num">频点算力变化</th><th>状态</th></tr></thead>'
            f"<tbody>{''.join(p_rows)}</tbody></table></div></div>"
        )

    if diff.get("thread_diffs"):
        t_rows = []
        for t in diff["thread_diffs"][:15]:
            dp = t["delta_pct_one_core"]
            cls = "warn-num" if dp >= 10.0 else ("ok-num" if dp <= -5.0 else "")
            t_rows.append(
                f"<tr><td><code>{_esc(t['process_name'])}</code> / <strong>{_esc(t['thread_group'])}</strong></td>"
                f'<td class="num">{t["baseline_pct_one_core"]}%</td>'
                f'<td class="num">{t["target_pct_one_core"]}%</td>'
                f'<td class="num {cls}">{dp:+.1f}%</td>'
                f'<td class="num">{t["target_big_core_pct"]}%</td>'
                f'<td><span class="badge {"badge-red" if t["status"] in ("新增热点", "显著劣化") else "badge-gray"}">{_esc(t["status"])}</span></td></tr>'
            )
        parts.append(
            '<div class="card"><h2>2. 线程级负载变化 Top 15</h2>'
            '<div class="table-wrap"><table class="filterable">'
            '<thead><tr><th>进程 / 线程组</th><th class="num">基线占单核</th><th class="num">目标占单核</th>'
            '<th class="num">占单核变化</th><th class="num">目标大核占比</th><th>状态</th></tr></thead>'
            f"<tbody>{''.join(t_rows)}</tbody></table></div></div>"
        )

    if diff.get("ext_diffs"):
        e_rows = "".join(
            f'<tr><td><span class="badge badge-blue">{_esc(e["dimension"])}</span></td>'
            f"<td><code>{_esc(e['metric'])}</code></td>"
            f'<td class="num">{e["baseline"]}</td><td class="num">{e["target"]}</td>'
            f'<td class="num"><strong>{e["delta"]:+}</strong></td></tr>'
            for e in diff["ext_diffs"]
        )
        parts.append(
            '<div class="card"><h2>3. 扩展维度变化（帧率 / 内存 GC / CPU 休眠 / 功耗计数器）</h2>'
            '<div class="table-wrap"><table class="filterable">'
            '<thead><tr><th>维度</th><th>指标</th><th class="num">基线</th><th class="num">目标</th><th class="num">变化量</th></tr></thead>'
            f"<tbody>{e_rows}</tbody></table></div></div>"
        )

    parts.append(
        f'<details class="sample-detail"><summary>展开目标 Trace 完整明细：{_esc(diff["target_name"])}</summary>'
        f'{_render_single_html_body(diff["target"])}</details>'
        f'<details class="sample-detail"><summary>展开基线 Trace 完整明细：{_esc(diff["baseline_name"])}</summary>'
        f'{_render_single_html_body(diff["baseline"])}</details>'
    )

    return _wrap_html_doc(
        f"双 Trace 对比劣化报告：{diff['target_name']} vs {diff['baseline_name']}",
        f"结论：{diff['verdict']} ｜ 全机占核变化 {ov['delta_cores_used']:+.2f} 核",
        "\n".join(parts),
    )
