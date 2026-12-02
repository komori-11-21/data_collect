#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""trace_summary.py 零第三方依赖合成样本单元测试。"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
REPO_ROOT = SKILL_DIR.parents[2]
BETA_RUNNER_PATH = REPO_ROOT / "power-dashboard" / "backend" / "app" / "services" / "beta_runner.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import trace_summary  # noqa: E402


def _load_extract_result_fields():
    """直接从 beta_runner.py 加载 _extract_result_fields（无第三方依赖时走 AST 隔离提取）。"""
    source = BETA_RUNNER_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(BETA_RUNNER_PATH))
    target_nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in ("_to_float_opt", "_extract_result_fields")
    ]
    assert len(target_nodes) == 2, "未能从 beta_runner.py 找到 _to_float_opt / _extract_result_fields"
    mod = ast.Module(body=target_nodes, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns: dict[str, Any] = {"Any": Any}
    exec(compile(mod, str(BETA_RUNNER_PATH), "exec"), ns)
    return ns["_extract_result_fields"]


def _init_base_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE process (
            id INTEGER PRIMARY KEY,
            pid INTEGER,
            name TEXT
        );
        CREATE TABLE thread (
            id INTEGER PRIMARY KEY,
            tid INTEGER,
            name TEXT,
            ipid INTEGER
        );
        CREATE TABLE sched_slice (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER,
            dur INTEGER,
            cpu INTEGER,
            itid INTEGER
        );
        """
    )
    return conn


def _add_freq_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE cpu_measure_filter (
            id INTEGER PRIMARY KEY,
            name TEXT,
            cpu INTEGER
        );
        CREATE TABLE measure (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filter_id INTEGER,
            ts INTEGER,
            value INTEGER
        );
        """
    )


def _add_callstack_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE callstack (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER,
            dur INTEGER,
            name TEXT,
            callid INTEGER
        )
        """
    )


def _add_perf_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE data_dict (
            id INTEGER PRIMARY KEY,
            data TEXT
        );
        CREATE TABLE perf_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id INTEGER,
            serial_id INTEGER,
            path TEXT
        );
        CREATE TABLE perf_callchain (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            callchain_id INTEGER,
            depth INTEGER,
            name INTEGER,
            file_id INTEGER
        );
        CREATE TABLE perf_sample (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            callchain_id INTEGER,
            time_stamp INTEGER,
            thread_id INTEGER,
            event_count INTEGER
        );
        """
    )


def _seed_standard_freq(conn: sqlite3.Connection, start_ts: int, small_cpus=(0, 1, 2, 3), big_cpus=(6, 7)) -> None:
    _add_freq_tables(conn)
    for c in small_cpus:
        conn.execute("INSERT INTO cpu_measure_filter (id, name, cpu) VALUES (?, 'cpu_frequency', ?)", (c + 1, c))
        conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (?, ?, ?)", (c + 1, start_ts, 1200000))
    for c in big_cpus:
        conn.execute("INSERT INTO cpu_measure_filter (id, name, cpu) VALUES (?, 'cpu_frequency', ?)", (c + 1, c))
        conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (?, ?, ?)", (c + 1, start_ts, 2800000))


def _build_minimal_loop_db(db_path: Path, *, proc_name: str = "com.demo.app", th_name: str = "WorkerThread", tid: int = 2001) -> None:
    ns = 1_000_000_000
    t0 = 100 * ns
    conn = _init_base_db(db_path)
    try:
        conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 2000, ?)", (proc_name,))
        conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, ?, ?, 1)", (tid, th_name))
        _seed_standard_freq(conn, t0)
        # 在 CPU6（大核）跑 4 秒（每次 200ms），保障稳落入高负载 + 大核高频
        for i in range(20):
            conn.execute(
                "INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 6, 1)",
                (t0 + i * 250_000_000, 200_000_000),
            )
        # 在 5s 处放一个收尾切片定界
        conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 0, 1)", (t0 + 5 * ns - 1_000_000, 1_000_000))
        _add_callstack_table(conn)
        conn.execute("INSERT INTO callstack (ts, dur, name, callid) VALUES (?, ?, 'heavyCompute', 1)", (t0, 3_500_000_000))
        conn.commit()
    finally:
        conn.close()


class TestTraceSummary(unittest.TestCase):
    def test_01_output_contract_alignment(self) -> None:
        """场景 1：单机与批量模式下 result.json 顶层契约字段齐全，HTML/MD 无报错且 beta_runner 可无损提取。"""
        extract_fields = _load_extract_result_fields()
        required_keys = {
            "skill",
            "fingerprint",
            "power_verdict",
            "attribution_status",
            "owner_team",
            "confidence",
            "pattern_type",
            "summary",
            "transfer_comment",
            "trace_metrics",
        }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            batch_dir = root / "samples"
            batch_dir.mkdir()
            db1 = batch_dir / "sample_a.db"
            db2 = batch_dir / "sample_b.db"
            _build_minimal_loop_db(db1, proc_name="com.alpha.app", th_name="LoopA", tid=101)
            _build_minimal_loop_db(db2, proc_name="com.alpha.app", th_name="LoopA", tid=101)

            single_out = root / "single_out"
            r_single = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "trace_summary.py"), str(db1), "--output", str(single_out)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_single.returncode, 0, msg=r_single.stderr)
            single_json = json.loads((single_out / "result.json").read_text(encoding="utf-8"))
            self.assertTrue(required_keys.issubset(single_json.keys()), f"缺少字段: {required_keys - single_json.keys()}")
            self.assertEqual(single_json["skill"], "trace-cpu-review")
            self.assertTrue((single_out / "trace_evidence.md").read_text(encoding="utf-8").strip())
            self.assertIn("<html", (single_out / "trace_report.html").read_text(encoding="utf-8"))

            extracted_single = extract_fields(single_json)
            for k in ("fingerprint", "power_verdict", "attribution_status", "owner_team", "confidence", "summary", "transfer_comment"):
                self.assertEqual(extracted_single[k], single_json[k], f"单机字段 {k} 提取不一致")

            batch_out = root / "batch_out"
            r_batch = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "trace_summary.py"), str(batch_dir), "--output", str(batch_out)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_batch.returncode, 0, msg=r_batch.stderr)
            batch_json = json.loads((batch_out / "result.json").read_text(encoding="utf-8"))
            self.assertTrue(required_keys.issubset(batch_json.keys()), f"批量缺少字段: {required_keys - batch_json.keys()}")
            self.assertEqual(batch_json["mode"], "batch")
            self.assertEqual(batch_json["total"], 2)
            self.assertIsInstance(batch_json["trace_metrics"], dict)
            self.assertTrue((batch_out / "trace_evidence.md").read_text(encoding="utf-8").strip())
            self.assertIn("<html", (batch_out / "trace_report.html").read_text(encoding="utf-8"))

            extracted_batch = extract_fields(batch_json)
            for k in ("fingerprint", "power_verdict", "attribution_status", "owner_team", "confidence", "summary", "transfer_comment"):
                self.assertEqual(extracted_batch[k], batch_json[k], f"批量字段 {k} 提取不一致")

    def test_02_window_clipping_prefreq_cross_sec_and_short_ns(self) -> None:
        """场景 2：时间窗截断 + 窗前调频延续 + 跨秒拆分 + <10ms ns 短 Trace 单位判定。"""
        ns = 1_000_000_000
        with tempfile.TemporaryDirectory() as td:
            # 2A: 边界截断 + 窗前调频延续 + 跨 3 秒切片拆分
            db_path = Path(td) / "window_freq_split.db"
            t0 = 100 * ns
            conn = _init_base_db(db_path)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 3000, 'com.test.clip')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 3001, 'ClipRunner', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 3002, 'TailMarker', 1)")

                # 全长 0s ~ 10s，但 ClipRunner 在 CPU0 有一条从 1.0s 持续到 7.0s 的 6 秒长切片
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 0, 1)", (t0, 1_000_000))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 0, 1)", (t0 + 1 * ns, 6 * ns))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 1, 2)", (t0 + 9 * ns, 1 * ns))

                # 窗前调频：取 start_s=2.0, end_s=5.0（窗口即 [t0+2s, t0+5s]，总长 3s）
                # CPU0 在 t0+0.5s 设为 1000 MHz，t0+1.5s 设为 2000 MHz（最后一次窗前调频），窗内无任何频率采样
                # CPU1 在 t0+1.0s 设为 1000 MHz，在窗内 t0+3.5s 变为 2000 MHz（加权均值应为 1500 MHz）
                _add_freq_tables(conn)
                conn.execute("INSERT INTO cpu_measure_filter (id, name, cpu) VALUES (1, 'cpu_frequency', 0)")
                conn.execute("INSERT INTO cpu_measure_filter (id, name, cpu) VALUES (2, 'cpu_frequency', 1)")
                conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (1, ?, 1000000)", (t0 + int(0.5 * ns),))
                conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (1, ?, 2000000)", (t0 + int(1.5 * ns),))
                conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (2, ?, 1000000)", (t0 + int(1.0 * ns),))
                conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (2, ?, 2000000)", (t0 + int(3.5 * ns),))
                conn.commit()
            finally:
                conn.close()

            res = trace_summary.analyze_smartperf_db(db_path, start_s=2.0, end_s=5.0)
            ov = res["overview"]
            self.assertAlmostEqual(ov["window_duration_sec"], 3.0, places=2)

            cpu_map = {c["cpu"]: c for c in res["cpu_summary"]}
            self.assertLessEqual(cpu_map[0]["util_pct"], 100.0)
            self.assertAlmostEqual(cpu_map[0]["util_pct"], 100.0, places=1)
            self.assertAlmostEqual(cpu_map[0]["busy_ms"], 3000.0, places=1)
            # 窗前末次 2000 MHz 延续整窗
            self.assertEqual(cpu_map[0]["avg_mhz"], 2000.0)
            self.assertEqual(cpu_map[0]["max_mhz"], 2000.0)
            # CPU1: [2.0, 3.5] 为 1000 MHz，[3.5, 5.0] 为 2000 MHz -> 均频 1500 MHz
            self.assertEqual(cpu_map[1]["avg_mhz"], 1500.0)

            top_th = res["top_threads"][0]
            self.assertAlmostEqual(top_th["running_ms"], 3000.0, places=1)
            self.assertLessEqual(top_th["pct_of_one_core"], 100.0)

            # 跨 3 秒（2~3s, 3~4s, 4~5s）应均匀拆成 3 个 1s 桶，每桶 cores_used == 1.0
            tl = res["timeline_1s"]
            self.assertEqual(len(tl), 3)
            for b in tl:
                self.assertAlmostEqual(b["cores_used"], 1.0, places=2)

            # 2B: <10ms 的 ns 级短 Trace（总跨度 5ms）不应误判为 us
            short_db = Path(td) / "short_5ms.db"
            conn2 = _init_base_db(short_db)
            try:
                conn2.execute("INSERT INTO process (id, pid, name) VALUES (1, 4000, 'com.short.ns')")
                conn2.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 4001, 'ShortWorker', 1)")
                base_ns = 50_000_000_000  # 50s 处开机时间戳
                conn2.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 2000000, 0, 1)", (base_ns,))
                conn2.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 2000000, 0, 1)", (base_ns + 3_000_000,))
                conn2.commit()
            finally:
                conn2.close()

            res_short = trace_summary.analyze_smartperf_db(short_db)
            self.assertAlmostEqual(res_short["overview"]["window_duration_sec"], 0.005, places=4)

            # 2C: 低起点时间戳（ts 从 0 起，总跨度 5ms，含 1ms 切片）同样应判为 ns
            short_zero_db = Path(td) / "short_5ms_zero.db"
            conn3 = _init_base_db(short_zero_db)
            try:
                conn3.execute("INSERT INTO process (id, pid, name) VALUES (1, 4010, 'com.short.zero')")
                conn3.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 4011, 'ZeroWorker', 1)")
                conn3.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (0, 1000000, 0, 1)")
                conn3.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (4000000, 1000000, 0, 1)")
                conn3.commit()
            finally:
                conn3.close()

            res_short_z = trace_summary.analyze_smartperf_db(short_zero_db)
            self.assertAlmostEqual(res_short_z["overview"]["window_duration_sec"], 0.005, places=4)

    def test_03_waker_three_level_fallback(self) -> None:
        """场景 3：Waker 三级兜底（instant / thread_state.wakeup_from / raw + args）。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            # 3A: 仅含 instant
            db_instant = Path(td) / "waker_instant.db"
            conn = _init_base_db(db_instant)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 5000, 'com.wakee')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 5100, 'com.waker.instant')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 5001, 'WakeeThread', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 5101, 'WakerInst', 2)")
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 6, 1)", (t0, 2 * ns))
                conn.execute(
                    """
                    CREATE TABLE instant (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        name TEXT,
                        ref INTEGER,
                        wakeup_from INTEGER
                    )
                    """
                )
                for i in range(7):
                    conn.execute(
                        "INSERT INTO instant (ts, name, ref, wakeup_from) VALUES (?, 'sched_waking', 1, 2)",
                        (t0 + i * 100_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            res_inst = trace_summary.analyze_smartperf_db(db_instant)
            self.assertIn("wakeup_instant", res_inst["overview"]["capabilities"])
            w_inst = res_inst["top_wakers_by_tid"]["5001"]
            self.assertEqual(w_inst[0]["waker_process"], "com.waker.instant")
            self.assertEqual(w_inst[0]["waker_thread"], "WakerInst")
            self.assertEqual(w_inst[0]["wakeup_count"], 7)

            # 3B: 仅含 thread_state.wakeup_from
            db_ts = Path(td) / "waker_thread_state.db"
            conn = _init_base_db(db_ts)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 6000, 'com.wakee')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 6100, 'com.waker.ts')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 6001, 'WakeeThread', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 6101, 'WakerTS', 2)")
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 6, 1)", (t0, 2 * ns))
                conn.execute(
                    """
                    CREATE TABLE thread_state (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        dur INTEGER,
                        state TEXT,
                        itid INTEGER,
                        wakeup_from INTEGER
                    )
                    """
                )
                for i in range(9):
                    conn.execute(
                        "INSERT INTO thread_state (ts, dur, state, itid, wakeup_from) VALUES (?, 500000, 'R', 1, 2)",
                        (t0 + i * 100_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            res_ts = trace_summary.analyze_smartperf_db(db_ts)
            self.assertIn("wakeup_thread_state", res_ts["overview"]["capabilities"])
            w_ts = res_ts["top_wakers_by_tid"]["6001"]
            self.assertEqual(w_ts[0]["waker_process"], "com.waker.ts")
            self.assertEqual(w_ts[0]["waker_thread"], "WakerTS")
            self.assertEqual(w_ts[0]["wakeup_count"], 9)

            # 3C: 仅含 raw + args
            db_raw = Path(td) / "waker_raw_args.db"
            conn = _init_base_db(db_raw)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 7000, 'com.wakee')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 7100, 'com.waker.raw')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 7001, 'WakeeThread', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 7101, 'WakerRaw', 2)")
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 6, 1)", (t0, 2 * ns))
                conn.executescript(
                    """
                    CREATE TABLE raw (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        name TEXT,
                        itid INTEGER,
                        arg_setid INTEGER
                    );
                    CREATE TABLE args (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        argset INTEGER,
                        key TEXT,
                        int_value INTEGER
                    );
                    """
                )
                for i in range(11):
                    argset_id = 100 + i
                    conn.execute(
                        "INSERT INTO raw (ts, name, itid, arg_setid) VALUES (?, 'sched_waking', 2, ?)",
                        (t0 + i * 100_000_000, argset_id),
                    )
                    conn.execute(
                        "INSERT INTO args (argset, key, int_value) VALUES (?, 'pid', 7001)",
                        (argset_id,),
                    )
                conn.commit()
            finally:
                conn.close()

            res_raw = trace_summary.analyze_smartperf_db(db_raw)
            self.assertIn("wakeup_raw", res_raw["overview"]["capabilities"])
            w_raw = res_raw["top_wakers_by_tid"]["7001"]
            self.assertEqual(w_raw[0]["waker_process"], "com.waker.raw")
            self.assertEqual(w_raw[0]["waker_thread"], "WakerRaw")
            self.assertEqual(w_raw[0]["wakeup_count"], 11)

    def test_04_ipc_ratio_and_pattern_classification_guards(self) -> None:
        """场景 4：Binder/IPC 占比与死法判据防误伤及典型死法准确分类。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 4A: ipc_summary 计算 + 含 flushLog / readConfig / 偶发 1 次 ipc 的纯逻辑高载线程不误伤
            db_logic = root / "logic_guard.db"
            conn = _init_base_db(db_logic)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 8000, 'com.logic.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 8001, 'BizCalcThread', 1)")
                _seed_standard_freq(conn, t0)
                # 总窗 5s，线程在大核 CPU6 跑 4.5s (单核 90%, 单次均长 450ms)
                for i in range(10):
                    conn.execute(
                        "INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 6, 1)",
                        (t0 + i * 500_000_000, 450_000_000),
                    )
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 5 * ns - 1_000_000,))
                _add_callstack_table(conn)
                # 6 次 flushLog(共 600ms) + 3 次 readConfig(共 300ms) + 1 次 ipc_ping(100ms) -> 总 10 次 / 1000ms
                for i in range(6):
                    conn.execute("INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 100000000, 'flushLog', 1)", (t0 + i * 200_000_000,))
                for i in range(3):
                    conn.execute("INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 100000000, 'readConfig', 1)", (t0 + (i + 6) * 200_000_000,))
                conn.execute("INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 100000000, 'ipc_ping', 1)", (t0 + 2_000_000_000,))
                conn.commit()
            finally:
                conn.close()

            res_logic = trace_summary.analyze_smartperf_db(db_logic)
            ipc_sum = res_logic["top_slices_by_tid"]["8001"]["ipc_summary"]
            self.assertEqual(ipc_sum["ipc_count"], 1)
            self.assertEqual(ipc_sum["total_slice_count"], 10)
            self.assertAlmostEqual(ipc_sum["ipc_count_pct"], 10.0, places=1)
            self.assertAlmostEqual(ipc_sum["ipc_dur_pct"], 10.0, places=1)
            self.assertEqual(res_logic["pattern_type"], "纯逻辑死循环")

            # 4B: 低载线程（占单核 3%、大核 20%）-> 低耗电假警报 / 小核假警报
            db_low = root / "low_load.db"
            conn = _init_base_db(db_low)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 8100, 'com.idle.bg')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 8101, 'BgPoll', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 8102, 'Anchor', 1)")
                _seed_standard_freq(conn, t0)
                # 总窗 10s，BgPoll 运行 300ms (占单核 3%)：60ms 在 CPU6(大核, 占20%), 240ms 在 CPU0(小核, 占80%)
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 60000000, 6, 1)", (t0,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 240000000, 0, 1)", (t0 + 1 * ns,))
                # 用同进程或低载锚点切片撑开 10s 窗口
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 2)", (t0 + 10 * ns - 1_000_000,))
                conn.commit()
            finally:
                conn.close()

            res_low = trace_summary.analyze_smartperf_db(db_low)
            th_low = res_low["top_threads"][0]
            self.assertAlmostEqual(th_low["pct_of_one_core"], 3.0, places=1)
            self.assertAlmostEqual(th_low["big_core_pct"], 20.0, places=1)
            self.assertEqual(res_low["power_verdict"], "低耗电假警报")
            self.assertEqual(res_low["pattern_type"], "小核假警报")

            # 4C: 渲染死刷新
            db_render = root / "render.db"
            conn = _init_base_db(db_render)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 8200, 'com.ui.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 8201, 'MainUI', 1)")
                _seed_standard_freq(conn, t0)
                for i in range(10):
                    conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 400000000, 6, 1)", (t0 + i * 500_000_000,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 5 * ns - 1_000_000,))
                _add_callstack_table(conn)
                for i in range(20):
                    conn.execute("INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 80000000, 'Choreographer#doFrame DrawFrame', 1)", (t0 + i * 100_000_000,))
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(trace_summary.analyze_smartperf_db(db_render)["pattern_type"], "渲染死刷新")

            # 4D: IPC 风暴
            db_ipc = root / "ipc_storm.db"
            conn = _init_base_db(db_ipc)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 8300, 'com.ipc.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 8301, 'BizWorker', 1)")
                _seed_standard_freq(conn, t0)
                for i in range(10):
                    conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 400000000, 6, 1)", (t0 + i * 500_000_000,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 5 * ns - 1_000_000,))
                _add_callstack_table(conn)
                for i in range(60):
                    conn.execute("INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 30000000, 'binder transaction', 1)", (t0 + i * 50_000_000,))
                conn.commit()
            finally:
                conn.close()
            res_ipc = trace_summary.analyze_smartperf_db(db_ipc)
            self.assertEqual(res_ipc["pattern_type"], "IPC风暴")
            self.assertEqual(res_ipc["top_slices_by_tid"]["8301"]["ipc_summary"]["ipc_count"], 60)

            # 4E: 高频锯齿唤醒（avg_ms <= 2.0 且 sched_per_sec >= 60）
            db_saw = root / "sawtooth.db"
            conn = _init_base_db(db_saw)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 8400, 'com.saw.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 8401, 'SawWorker', 1)")
                _seed_standard_freq(conn, t0)
                # 2 秒内调度 200 次，每次 1.5ms（占单核 15%，但配合同进程多线程或大核占比 >=35% 且占单核<15%? 注意避开低负载线：
                # 800 次 * 1ms = 800ms / 2s = 40% 单核, 400次/s >= 60, avg=1ms <= 2.0, big_pct=100%）
                for i in range(800):
                    conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 6, 1)", (t0 + i * 2_500_000,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 2 * ns - 1_000_000,))
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(trace_summary.analyze_smartperf_db(db_saw)["pattern_type"], "高频锯齿唤醒")

            # 4F: 黑盒满载(缺HiPerf)
            db_black = root / "blackbox.db"
            conn = _init_base_db(db_black)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 8500, 'com.black.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 8501, 'BlackLoop', 1)")
                _seed_standard_freq(conn, t0)
                for i in range(10):
                    conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 450000000, 6, 1)", (t0 + i * 500_000_000,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 5 * ns - 1_000_000,))
                conn.commit()
            finally:
                conn.close()
            res_black = trace_summary.analyze_smartperf_db(db_black)
            self.assertEqual(res_black["pattern_type"], "黑盒满载(缺HiPerf)")
            self.assertEqual(res_black["power_verdict"], "需补抓HiPerf")
            self.assertTrue(res_black["diagnosis"]["need_hiperf"])

    def test_05_hiperf_weight_leaf_scope_and_clock_domain(self) -> None:
        """场景 5：HiPerf event_count 加权、depth=0/MAX(depth) 叶识别、all_device 防误归因、跨时钟域不返回 0 条。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 5A: event_count 加权排序 + MAX(depth) 为叶（depth=0 为 _start/__libc_init）
            db_max_leaf = root / "hiperf_max_leaf.db"
            conn = _init_base_db(db_max_leaf)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 9000, 'com.perf.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 9001, 'HotThread', 1)")
                _seed_standard_freq(conn, t0)
                for i in range(10):
                    conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 400000000, 6, 1)", (t0 + i * 500_000_000,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 5 * ns - 1_000_000,))

                _add_perf_tables(conn)
                conn.execute("INSERT INTO perf_files (file_id, serial_id, path) VALUES (1, 0, '/system/lib64/libbiz.so')")
                conn.execute("INSERT INTO data_dict (id, data) VALUES (10, '__libc_init')")
                conn.execute("INSERT INTO data_dict (id, data) VALUES (11, '_start')")
                conn.execute("INSERT INTO data_dict (id, data) VALUES (20, 'HeavyWeightedLeaf')")
                conn.execute("INSERT INTO data_dict (id, data) VALUES (21, 'ManyRowsLightLeaf')")

                # Callchain 1: depth=0 为 __libc_init，depth=1 为 HeavyWeightedLeaf（仅 2 行采样，但每行 event_count=500 -> 1000）
                conn.execute("INSERT INTO perf_callchain (callchain_id, depth, name, file_id) VALUES (1, 0, 10, 1)")
                conn.execute("INSERT INTO perf_callchain (callchain_id, depth, name, file_id) VALUES (1, 1, 20, 1)")
                # Callchain 2: depth=0 为 _start，depth=1 为 ManyRowsLightLeaf（6 行采样，但每行 event_count=1 -> 6）
                conn.execute("INSERT INTO perf_callchain (callchain_id, depth, name, file_id) VALUES (2, 0, 11, 1)")
                conn.execute("INSERT INTO perf_callchain (callchain_id, depth, name, file_id) VALUES (2, 1, 21, 1)")

                for i in range(2):
                    conn.execute(
                        "INSERT INTO perf_sample (callchain_id, time_stamp, thread_id, event_count) VALUES (1, ?, 9001, 500)",
                        (t0 + i * 100_000_000,),
                    )
                for i in range(6):
                    conn.execute(
                        "INSERT INTO perf_sample (callchain_id, time_stamp, thread_id, event_count) VALUES (2, ?, 9001, 1)",
                        (t0 + i * 100_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            res_max = trace_summary.analyze_smartperf_db(db_max_leaf)
            self.assertEqual(res_max["overview"]["perf_scope_kind"], "top_thread")
            syms = res_max["top_perf_symbols"]
            self.assertEqual(syms[0]["symbol"], "HeavyWeightedLeaf")
            self.assertEqual(syms[0]["samples"], 2)
            self.assertEqual(syms[0]["event_count"], 1000)
            self.assertEqual(syms[1]["symbol"], "ManyRowsLightLeaf")

            # 5B: depth=0 为叶 + 未命中头号线程 TID 回退 all_device + 异时钟域（不返回 0 条）
            db_zero_all = root / "hiperf_zero_all_diffclock.db"
            conn = _init_base_db(db_zero_all)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 9100, 'com.target.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 9101, 'BlindTopThread', 1)")
                _seed_standard_freq(conn, t0)
                for i in range(10):
                    conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 450000000, 6, 1)", (t0 + i * 500_000_000,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 5 * ns - 1_000_000,))

                _add_perf_tables(conn)
                conn.execute("INSERT INTO perf_files (file_id, serial_id, path) VALUES (1, 0, '/system/lib64/libother.so')")
                conn.execute("INSERT INTO data_dict (id, data) VALUES (30, 'OtherProcessLeaf')")
                conn.execute("INSERT INTO data_dict (id, data) VALUES (31, '__libc_init')")
                # depth=0 为叶函数，depth=1 为根函数
                conn.execute("INSERT INTO perf_callchain (callchain_id, depth, name, file_id) VALUES (1, 0, 30, 1)")
                conn.execute("INSERT INTO perf_callchain (callchain_id, depth, name, file_id) VALUES (1, 1, 31, 1)")
                # time_stamp 处于完全不同的时钟域（如 10s~12s，而 sched_slice 在 100s~105s），且 thread_id=9999 不属于头号线程
                for i in range(4):
                    conn.execute(
                        "INSERT INTO perf_sample (callchain_id, time_stamp, thread_id, event_count) VALUES (1, ?, 9999, 100)",
                        (10 * ns + i * 200_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            res_diff = trace_summary.analyze_smartperf_db(db_zero_all)
            self.assertEqual(res_diff["overview"]["perf_scope_kind"], "all_device")
            self.assertEqual(len(res_diff["top_perf_symbols"]), 1)
            self.assertEqual(res_diff["top_perf_symbols"][0]["symbol"], "OtherProcessLeaf")
            # 不可将全机符号误判为头号线程根因
            self.assertTrue(res_diff["diagnosis"]["need_hiperf"])
            self.assertEqual(res_diff["pattern_type"], "黑盒满载(缺HiPerf)")
            self.assertNotIn("OtherProcessLeaf", res_diff["fingerprint"])

            # 即使带 --start-s / --end-s 异时钟域也应能映射相对偏移并返回非空结果
            res_diff_win = trace_summary.analyze_smartperf_db(db_zero_all, start_s=0.0, end_s=2.0)
            self.assertEqual(len(res_diff_win["top_perf_symbols"]), 1)

    def test_06_htrace_conversion_keep_db_and_cleanup(self) -> None:
        """场景 6：.htrace 转换在 --output / --keep-db 时保留 .db 并体现 converted_db_path；都不传时不残留临时 .db。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            htrace_file = root / "demo_capture.htrace"
            htrace_file.write_bytes(b"\x00\x01\x02MOCK_HTRACE_BINARY")

            # 生成可被 _convert_htrace_to_db 调用的 mock trace_streamer（Python 帮手 + .cmd/.sh 包装）
            helper_py = root / "mock_streamer.py"
            helper_py.write_text(
                f"""import sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
import test_trace_summary as tts
args = sys.argv[1:]
out_db = Path(args[args.index("-e") + 1])
out_db.parent.mkdir(parents=True, exist_ok=True)
tts._build_minimal_loop_db(out_db, proc_name="com.htrace.app", th_name="HtraceWorker", tid=777)
""",
                encoding="utf-8",
            )
            if os.name == "nt":
                streamer_bin = root / "mock_trace_streamer.cmd"
                streamer_bin.write_text(f'@echo off\n"{sys.executable}" "{helper_py}" %*\n', encoding="utf-8")
            else:
                streamer_bin = root / "mock_trace_streamer.sh"
                streamer_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{helper_py}" "$@"\n', encoding="utf-8")
                streamer_bin.chmod(0o755)

            # 6A: 传 --output，自动保留到 <output>/converted_dbs/demo_capture.db
            out_dir = root / "out_with_db"
            r_out = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "trace_summary.py"),
                    str(htrace_file),
                    "--trace-streamer",
                    str(streamer_bin),
                    "--output",
                    str(out_dir),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_out.returncode, 0, msg=r_out.stderr)
            expected_out_db = (out_dir / "converted_dbs" / "demo_capture.db").resolve()
            self.assertTrue(expected_out_db.exists())
            rj = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(rj["converted_db_path"], str(expected_out_db))
            self.assertEqual(rj["overview"]["converted_db_path"], str(expected_out_db))
            self.assertIn(str(expected_out_db), (out_dir / "trace_evidence.md").read_text(encoding="utf-8"))
            self.assertIn(expected_out_db.name, (out_dir / "trace_report.html").read_text(encoding="utf-8"))

            # 6B: 仅传 --keep-db --html（不传 --output），保留在 .htrace 同目录
            html_keep = root / "keep_only.html"
            r_keep = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "trace_summary.py"),
                    str(htrace_file),
                    "--trace-streamer",
                    str(streamer_bin),
                    "--keep-db",
                    "--html",
                    str(html_keep),
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_keep.returncode, 0, msg=r_keep.stderr)
            expected_side_db = htrace_file.with_suffix(".db").resolve()
            self.assertTrue(expected_side_db.exists())
            kj = json.loads(r_keep.stdout)
            self.assertEqual(kj["converted_db_path"], str(expected_side_db))
            self.assertIn(expected_side_db.name, html_keep.read_text(encoding="utf-8"))
            expected_side_db.unlink()

            # 6C: 都不传时不残留 .db
            r_clean = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "trace_summary.py"),
                    str(htrace_file),
                    "--trace-streamer",
                    str(streamer_bin),
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_clean.returncode, 0, msg=r_clean.stderr)
            cj = json.loads(r_clean.stdout)
            self.assertIsNone(cj["converted_db_path"])
            self.assertIsNone(cj["overview"]["converted_db_path"])
            self.assertFalse(htrace_file.with_suffix(".db").exists())
            self.assertFalse(htrace_file.with_name("demo_capture.converted.db").exists())

    def test_07_text_ftrace_window_mark_ipc_cpu_timeline(self) -> None:
        """场景 7：文本 ftrace 窗口截断、B|/E| 配对耗时、ipc_summary、cpu_summary 与 timeline_1s。"""
        with tempfile.TemporaryDirectory() as td:
            ftrace_path = Path(td) / "sample.ftrace"
            # 全长 100.0 ~ 105.0 (5s)，测试 --start-s 1.0 --end-s 4.0（窗口 101.0 ~ 104.0，总长 3.0s）
            # FtraceThread(1001) 在 CPU4 上从 100.5 连续运行到 104.5（跨整个窗口，截断后应为 3000ms，跨 3 个 1s 桶）
            # 在 CPU4 上 B|/E| 配对：binder transaction 2 次（各 200ms），computeStep 1 次（500ms）
            lines = [
                "    swapper/4-0     [004] d..2. 100.000000: sched_switch: prev_comm=swapper/4 prev_pid=0 prev_prio=120 prev_state=R ==> next_comm=IdleMark next_pid=999 next_prio=120",
                "    IdleMark-999    [004] d..2. 100.500000: sched_switch: prev_comm=IdleMark prev_pid=999 prev_prio=120 prev_state=S ==> next_comm=FtraceThread next_pid=1001 next_prio=120",
                "    WakerSrc-2002   [001] d..3. 101.100000: sched_waking: comm=FtraceThread pid=1001 prio=120 target_cpu=004",
                "    FtraceThread-1001 [004] ....1 101.200000: tracing_mark_write: B|1000|binder transaction",
                "    FtraceThread-1001 [004] ....1 101.400000: tracing_mark_write: E|1000",
                "    FtraceThread-1001 [004] ....1 102.000000: tracing_mark_write: B|1000|computeStep",
                "    FtraceThread-1001 [004] ....1 102.500000: tracing_mark_write: E|1000",
                "    FtraceThread-1001 [004] ....1 103.100000: tracing_mark_write: B|1000|binder transaction",
                "    FtraceThread-1001 [004] ....1 103.300000: tracing_mark_write: E|1000",
                "    FtraceThread-1001 [004] d..2. 104.500000: sched_switch: prev_comm=FtraceThread prev_pid=1001 prev_prio=120 prev_state=S ==> next_comm=swapper/4 next_pid=0 next_prio=120",
                "    swapper/4-0     [004] d..2. 105.000000: sched_switch: prev_comm=swapper/4 prev_pid=0 prev_prio=120 prev_state=R ==> next_comm=swapper/4 next_pid=0 next_prio=120",
            ]
            ftrace_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            res = trace_summary.analyze_text_ftrace(ftrace_path, start_s=1.0, end_s=4.0)
            self.assertAlmostEqual(res["overview"]["total_duration_sec"], 5.0, places=2)
            self.assertAlmostEqual(res["overview"]["window_duration_sec"], 3.0, places=2)

            top_th = res["top_threads"][0]
            self.assertEqual(top_th["tid"], 1001)
            self.assertAlmostEqual(top_th["running_ms"], 3000.0, places=1)
            self.assertAlmostEqual(top_th["pct_of_one_core"], 100.0, places=1)

            cpu_map = {c["cpu"]: c for c in res["cpu_summary"]}
            self.assertAlmostEqual(cpu_map[4]["busy_ms"], 3000.0, places=1)
            self.assertAlmostEqual(cpu_map[4]["util_pct"], 100.0, places=1)

            tl = res["timeline_1s"]
            self.assertEqual(len(tl), 3)
            for b in tl:
                self.assertAlmostEqual(b["cores_used"], 1.0, places=2)

            slices = res["top_slices_by_tid"]["1001"]
            dur_map = {s["name"]: s for s in slices["by_duration"]}
            self.assertAlmostEqual(dur_map["computeStep"]["total_ms"], 500.0, places=1)
            self.assertAlmostEqual(dur_map["binder transaction"]["total_ms"], 400.0, places=1)
            self.assertEqual(dur_map["binder transaction"]["count"], 2)

            ipc = slices["ipc_summary"]
            self.assertEqual(ipc["ipc_count"], 2)
            self.assertEqual(ipc["total_slice_count"], 3)
            self.assertAlmostEqual(ipc["ipc_total_ms"], 400.0, places=1)
            self.assertAlmostEqual(ipc["ipc_count_pct"], 66.7, places=1)
            self.assertAlmostEqual(ipc["ipc_dur_pct"], 44.4, places=1)

            self.assertEqual(res["top_wakers_by_tid"]["1001"][0]["waker_process"], "WakerSrc")
            self.assertEqual(res["top_wakers_by_tid"]["1001"][0]["wakeup_count"], 1)

    def test_08_frame_high_refresh_and_jank(self) -> None:
        """场景 8：帧率/高刷与卡顿分析（frame_slice + hidump 以及无 frame_slice 时 H:ReceiveVsync 兜底）。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 8A: frame_slice（区分 type=0 Actual 与 type=1 Expected，flag=1 卡顿帧，App 与 render_service，>=90fps）+ hidump
            db_frame = root / "frame_high_refresh.db"
            conn = _init_base_db(db_frame)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 100, 'render_service')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 200, 'com.demo.feed')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 101, 'RSMainThread', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 201, 'RenderThread', 2)")
                _seed_standard_freq(conn, t0)

                # 2s 窗口 [t0, t0+2s]
                for i in range(4):
                    conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 400000000, 6, 1)", (t0 + i * 500_000_000,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 2)", (t0 + 2 * ns - 1_000_000,))

                conn.executescript(
                    """
                    CREATE TABLE frame_slice (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        dur INTEGER,
                        ipid INTEGER,
                        type INTEGER,
                        flag INTEGER
                    );
                    CREATE TABLE hidump (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        fps REAL
                    );
                    """
                )
                # render_service: 2s 内 240 个 type=0 Actual 帧 (120fps, 含 2 个 flag=1 卡顿帧) + 240 个 type=1 Expected 帧 (flag=1 不应计入)
                for i in range(240):
                    ts_f = t0 + i * 8_000_000
                    flg = 1 if i in (10, 20) else 0
                    conn.execute("INSERT INTO frame_slice (ts, dur, ipid, type, flag) VALUES (?, 6000000, 1, 0, ?)", (ts_f, flg))
                    conn.execute("INSERT INTO frame_slice (ts, dur, ipid, type, flag) VALUES (?, 8333333, 1, 1, 1)", (ts_f,))
                # App: 2s 内 190 个 type=0 Actual 帧 (95fps, 含 6 个 flag=1 卡顿帧) + 190 个 type=1 Expected 帧
                for i in range(190):
                    ts_f = t0 + i * 10_000_000
                    flg = 1 if i < 6 else 0
                    conn.execute("INSERT INTO frame_slice (ts, dur, ipid, type, flag) VALUES (?, 9000000, 2, 0, ?)", (ts_f, flg))
                    conn.execute("INSERT INTO frame_slice (ts, dur, ipid, type, flag) VALUES (?, 10000000, 2, 1, 0)", (ts_f,))

                for i, fps_v in enumerate((118.0, 120.0, 119.0)):
                    conn.execute("INSERT INTO hidump (ts, fps) VALUES (?, ?)", (t0 + i * 500_000_000, fps_v))
                conn.commit()
            finally:
                conn.close()

            res_f = trace_summary.analyze_smartperf_db(db_frame)
            fa = res_f["frame_analysis"]
            self.assertEqual(fa["source"], "frame_slice")
            self.assertAlmostEqual(fa["rs_fps"], 120.0, places=1)
            self.assertAlmostEqual(fa["app_max_fps"], 95.0, places=1)
            self.assertEqual(fa["total_frames"], 430)
            self.assertEqual(fa["jank_frames"], 8)
            self.assertEqual(fa["rs_jank_frames"], 2)
            self.assertEqual(fa["app_jank_frames"], 6)
            self.assertEqual(fa["jank_side"], "App应用侧超时为主")
            self.assertTrue(fa["high_refresh_suspected"])
            self.assertAlmostEqual(fa["hidump_fps"]["avg_fps"], 119.0, places=1)

            fm = res_f["trace_metrics"]["frame_summary"]
            self.assertEqual(fm["jank_frames"], 8)
            self.assertAlmostEqual(fm["rs_fps"], 120.0, places=1)
            self.assertTrue(fm["high_refresh_suspected"])

            md = trace_summary.render_single_markdown(res_f)
            html_doc = trace_summary.render_single_html(res_f)
            self.assertIn("## 7. 帧率、高刷与卡顿帧分析", md)
            self.assertIn("App应用侧超时为主", md)
            self.assertIn("7. 帧率、高刷与卡顿帧分析", html_doc)
            self.assertIn("hidump", html_doc)

            # 8B: 无 frame_slice，仅 callstack 含 H:ReceiveVsync 兜底
            db_vsync = root / "frame_vsync_fallback.db"
            conn = _init_base_db(db_vsync)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 300, 'com.demo.scroll')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 301, 'UIThread', 1)")
                _seed_standard_freq(conn, t0)
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 6, 1)", (t0, 2 * ns))
                _add_callstack_table(conn)
                for i in range(200):
                    conn.execute(
                        "INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 4000000, 'H:ReceiveVsync', 1)",
                        (t0 + i * 10_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            res_v = trace_summary.analyze_smartperf_db(db_vsync)
            fv = res_v["frame_analysis"]
            self.assertEqual(fv["source"], "callstack_vsync")
            self.assertAlmostEqual(fv["app_max_fps"], 100.0, places=1)
            self.assertTrue(fv["high_refresh_suspected"])

    def test_09_blocking_d_state_runnable_and_lock(self) -> None:
        """场景 9：阻塞与抢核链路分析（D 态 filemap_fault、Runnable 受害者、monitor contention 锁竞争）。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            db_blk = Path(td) / "blocking.db"
            conn = _init_base_db(db_blk)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 400, 'com.blk.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 401, 'CpuHog', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 402, 'IoVictim', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (3, 403, 'StarvedUI', 1)")
                _seed_standard_freq(conn, t0)

                # CpuHog 跑 2s，StarvedUI 只跑 100ms
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 6, 1)", (t0, 2 * ns))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 100000000, 0, 3)", (t0,))

                conn.execute(
                    """
                    CREATE TABLE thread_state (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        dur INTEGER,
                        state TEXT,
                        itid INTEGER,
                        blocked_function TEXT,
                        io_wait INTEGER
                    )
                    """
                )
                # IoVictim 在 D 态 filemap_fault (io_wait=1) 累计 5 * 60ms = 300ms
                for i in range(5):
                    conn.execute(
                        "INSERT INTO thread_state (ts, dur, state, itid, blocked_function, io_wait) VALUES (?, 60000000, 'D', 2, 'filemap_fault', 1)",
                        (t0 + i * 200_000_000,),
                    )
                # StarvedUI 在 R 态排队 10 * 30ms = 300ms（单次 30ms >= 10ms，ratio=3.0 >= 0.5）
                for i in range(10):
                    conn.execute(
                        "INSERT INTO thread_state (ts, dur, state, itid, blocked_function, io_wait) VALUES (?, 30000000, 'R', 3, NULL, 0)",
                        (t0 + i * 150_000_000,),
                    )

                _add_callstack_table(conn)
                for i in range(4):
                    conn.execute(
                        "INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 40000000, 'monitor contention with Thread-X', 3)",
                        (t0 + i * 300_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            res = trace_summary.analyze_smartperf_db(db_blk)
            ba = res["blocking_analysis"]
            d0 = ba["d_state_blockers"][0]
            self.assertEqual(d0["blocked_function"], "filemap_fault")
            self.assertTrue(d0["is_pagefault"])
            self.assertTrue(d0["is_io_wait"])
            self.assertAlmostEqual(d0["total_ms"], 300.0, places=1)

            rv0 = ba["runnable_victims"][0]
            self.assertEqual(rv0["tid"], 403)
            self.assertTrue(rv0["is_starved_victim"])
            self.assertAlmostEqual(rv0["runnable_ms"], 300.0, places=1)

            lc0 = ba["lock_contention_slices"][0]
            self.assertIn("monitor contention", lc0["name"])
            self.assertAlmostEqual(lc0["total_ms"], 160.0, places=1)

            bs = res["trace_metrics"]["blocking_summary"]
            self.assertIn("filemap_fault", bs["top_d_blocker"])
            self.assertIn("StarvedUI", bs["top_runnable_victim"])
            self.assertAlmostEqual(bs["lock_contention_total_ms"], 160.0, places=1)

            md = trace_summary.render_single_markdown(res)
            html_doc = trace_summary.render_single_html(res)
            self.assertIn("## 8. 阻塞函数、锁竞争与等核受害者", md)
            self.assertIn("filemap_fault", md)
            self.assertIn("8. 阻塞函数、锁竞争与等核受害者", html_doc)
            self.assertIn("monitor contention", html_doc)

    def test_10_memory_waterline_and_gc_storm(self) -> None:
        """场景 10：内存水位与 GC 抖动关联（mem.rss 字节增长、MemAvailable < 512MB、ArkGC 抖动且不误撞 OpenGLDraw）。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            db_mem = Path(td) / "memory_gc.db"
            conn = _init_base_db(db_mem)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 500, 'com.mem.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 501, 'ArkWorker', 1)")
                _seed_standard_freq(conn, t0)
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 6, 1)", (t0, 2 * ns))

                conn.executescript(
                    """
                    CREATE TABLE process_measure_filter (
                        id INTEGER PRIMARY KEY,
                        name TEXT,
                        ipid INTEGER,
                        unit TEXT
                    );
                    CREATE TABLE process_measure (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        filter_id INTEGER,
                        ts INTEGER,
                        value INTEGER
                    );
                    CREATE TABLE sys_mem_measure_filter (
                        id INTEGER PRIMARY KEY,
                        name TEXT
                    );
                    """
                )
                # 进程 mem.rss 从 100MB 涨到 350MB（字节单位）
                conn.execute("INSERT INTO process_measure_filter (id, name, ipid, unit) VALUES (1, 'mem.rss', 1, 'byte')")
                mib = 1024 * 1024
                for idx, mb_val in enumerate((100, 200, 350)):
                    conn.execute(
                        "INSERT INTO process_measure (filter_id, ts, value) VALUES (1, ?, ?)",
                        (t0 + idx * 800_000_000, mb_val * mib),
                    )

                # 系统 MemAvailable（KB 单位）：最低降至 400MB (< 512MB)
                conn.execute("INSERT INTO sys_mem_measure_filter (id, name) VALUES (10, 'MemAvailable')")
                for idx, kb_val in enumerate((600 * 1024, 400 * 1024, 480 * 1024)):
                    conn.execute(
                        "INSERT INTO measure (filter_id, ts, value) VALUES (10, ?, ?)",
                        (t0 + idx * 700_000_000, kb_val),
                    )

                # 高频 ArkGC（15 次 * 25ms = 375ms >= 200ms）+ 干扰项 OpenGLDraw
                _add_callstack_table(conn)
                for i in range(15):
                    conn.execute(
                        "INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 25000000, 'ArkGC::YoungGC', 1)",
                        (t0 + i * 100_000_000,),
                    )
                conn.execute("INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 500000000, 'OpenGLDraw', 1)", (t0,))
                conn.commit()
            finally:
                conn.close()

            res = trace_summary.analyze_smartperf_db(db_mem)
            mg = res["memory_gc_analysis"]
            pm0 = mg["process_memory"][0]
            self.assertEqual(pm0["process_name"], "com.mem.app")
            self.assertEqual(pm0["metric_name"], "mem.rss")
            self.assertAlmostEqual(pm0["peak_mb"], 350.0, places=1)
            self.assertAlmostEqual(pm0["delta_mb"], 250.0, places=1)

            self.assertAlmostEqual(mg["min_mem_available_mb"], 400.0, places=1)
            self.assertTrue(mg["low_memory_suspected"])
            self.assertEqual(mg["gc_count"], 15)
            self.assertAlmostEqual(mg["gc_total_ms"], 375.0, places=1)
            self.assertTrue(mg["gc_storm_suspected"])
            gc_names = [g["name"] for g in mg["gc_slices"]]
            self.assertEqual(gc_names, ["ArkGC::YoungGC"])
            self.assertNotIn("OpenGLDraw", gc_names)

            ms = res["trace_metrics"]["memory_gc_summary"]
            self.assertTrue(ms["low_memory_suspected"])
            self.assertTrue(ms["gc_storm_suspected"])
            self.assertAlmostEqual(ms["top_rss_mb"], 350.0, places=1)

            md = trace_summary.render_single_markdown(res)
            html_doc = trace_summary.render_single_html(res)
            self.assertIn("## 9. 内存水位与 GC 抖动关联", md)
            self.assertIn("ArkGC::YoungGC", md)
            self.assertIn("9. 内存水位与 GC 抖动关联", html_doc)

    def test_11_power_thermal_gpu_counters_peak_link(self) -> None:
        """场景 11：系统功耗、温控、GPU 计数器与 CPU 峰值窗联动及 HiSysEvent 电源事件。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            db_pwr = Path(td) / "power_counters.db"
            conn = _init_base_db(db_pwr)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 600, 'com.pwr.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 601, 'PowerHog', 1)")
                _seed_standard_freq(conn, t0)

                # 总长 10s：前 5s 极低载（每秒 10ms），后 5s [5s, 10s] 满核运行 -> CPU 峰值窗落在 5.0s ~ 10.0s
                for sec in range(5):
                    conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 10000000, 0, 1)", (t0 + sec * ns,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, ?, 6, 1)", (t0 + 5 * ns, 5 * ns))

                conn.executescript(
                    """
                    CREATE TABLE measure_filter (
                        id INTEGER PRIMARY KEY,
                        name TEXT
                    );
                    CREATE TABLE gpu_counter_object (
                        counter_id INTEGER PRIMARY KEY,
                        counter_name TEXT
                    );
                    CREATE TABLE gpu_counter (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        counter_id INTEGER,
                        value REAL
                    );
                    CREATE TABLE hisys_all_event (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        event_name TEXT
                    );
                    """
                )
                conn.execute("INSERT INTO measure_filter (id, name) VALUES (100, 'battery.current')")
                conn.execute("INSERT INTO measure_filter (id, name) VALUES (101, 'skin_temp')")

                # 前 5s 数值低，峰值窗 [5s, 10s] 数值显著升高
                for sec in range(10):
                    ts_s = t0 + sec * ns + 500_000_000
                    batt_v = 200.0 if sec < 5 else 1000.0
                    temp_v = 32.0 if sec < 5 else 42.0
                    gpu_v = 15.0 if sec < 5 else 85.0
                    conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (100, ?, ?)", (ts_s, batt_v))
                    conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (101, ?, ?)", (ts_s, temp_v))
                    conn.execute("INSERT INTO gpu_counter (ts, counter_id, value) VALUES (?, 1, ?)", (ts_s, gpu_v))

                conn.execute("INSERT INTO gpu_counter_object (counter_id, counter_name) VALUES (1, 'gpu_utilization')")
                for i in range(4):
                    conn.execute(
                        "INSERT INTO hisys_all_event (ts, event_name) VALUES (?, 'POWER_RUNNINGLOCK')",
                        (t0 + (5 + i) * ns,),
                    )
                conn.commit()
            finally:
                conn.close()

            res = trace_summary.analyze_smartperf_db(db_pwr)
            self.assertAlmostEqual(res["overview"]["peak_start_sec"], 5.0, places=1)
            self.assertAlmostEqual(res["overview"]["peak_end_sec"], 10.0, places=1)

            pwr = res["power_counter_analysis"]
            ctr_map = {c["name"]: c for c in pwr["counters"]}
            self.assertEqual(ctr_map["battery.current"]["category"], "电池/功耗")
            self.assertAlmostEqual(ctr_map["battery.current"]["peak_window_avg"], 1000.0, places=1)
            self.assertGreater(ctr_map["battery.current"]["peak_vs_overall_pct"], 0.0)

            self.assertEqual(ctr_map["skin_temp"]["category"], "温度/温控")
            self.assertAlmostEqual(ctr_map["skin_temp"]["peak_window_avg"], 42.0, places=1)
            self.assertGreater(ctr_map["skin_temp"]["peak_vs_overall_pct"], 0.0)

            self.assertEqual(ctr_map["gpu_utilization"]["category"], "GPU/DDR")
            self.assertAlmostEqual(ctr_map["gpu_utilization"]["peak_window_avg"], 85.0, places=1)
            self.assertGreater(ctr_map["gpu_utilization"]["peak_vs_overall_pct"], 0.0)

            self.assertEqual(pwr["hisys_power_events"][0]["event_name"], "POWER_RUNNINGLOCK")
            self.assertEqual(pwr["hisys_power_events"][0]["count"], 4)

            ps = res["trace_metrics"]["power_counter_summary"]
            self.assertEqual(ps["counter_count"], 3)
            self.assertEqual(ps["hisys_event_types"], 1)

            md = trace_summary.render_single_markdown(res)
            html_doc = trace_summary.render_single_html(res)
            self.assertIn("## 10. 系统功耗、温控与 GPU 计数器", md)
            self.assertIn("POWER_RUNNINGLOCK", md)
            self.assertIn("10. 系统功耗、温控与 GPU 计数器", html_doc)
            self.assertIn("gpu_utilization", html_doc)

    def test_12_freq_weighted_power_ranking_and_sort_by(self) -> None:
        """场景 12：频点加权能耗排序（小核 1.0GHz*1000ms vs 大核 2.8GHz*600ms）及 sort_by=power|time 切换。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "freq_power_rank.db"
            conn = _init_base_db(db_path)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 1100, 'com.small.app')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 1200, 'com.big.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 1101, 'SmallThread', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 1201, 'BigThread', 2)")

                _add_freq_tables(conn)
                # CPU0 小核 1.0GHz；CPU6 大核 2.8GHz
                conn.execute("INSERT INTO cpu_measure_filter (id, name, cpu) VALUES (1, 'cpu_frequency', 0)")
                conn.execute("INSERT INTO cpu_measure_filter (id, name, cpu) VALUES (2, 'cpu_frequency', 6)")
                conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (1, ?, 1000000)", (t0,))
                conn.execute("INSERT INTO measure (filter_id, ts, value) VALUES (2, ?, 2800000)", (t0,))

                # SmallThread 在 CPU0 跑 1000ms；BigThread 在 CPU6 跑 600ms；总长 2s
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000000, 0, 1)", (t0,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 600000000, 6, 2)", (t0 + 200_000_000,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 2 * ns - 1_000_000,))
                conn.commit()
            finally:
                conn.close()

            res_power = trace_summary.analyze_smartperf_db(db_path)
            self.assertEqual(res_power["overview"]["sort_by"], "power")
            th_p = {t["thread_name"]: t for t in res_power["top_threads"]}
            self.assertEqual(res_power["top_threads"][0]["thread_name"], "BigThread")
            self.assertEqual(res_power["top_processes"][0]["process_name"], "com.big.app")
            # 2800 MHz * 600 ms = 1,680,000 MHz·ms；1000 MHz * 1000 ms ≈ 1,001,000 MHz·ms
            self.assertAlmostEqual(th_p["BigThread"]["weighted_mhz_ms"], 1_680_000.0, delta=5_000.0)
            self.assertAlmostEqual(th_p["SmallThread"]["weighted_mhz_ms"], 1_001_000.0, delta=5_000.0)
            # 大核权重 4.0 vs 小核 1.0 -> BigThread 能耗占比约 87%
            self.assertGreater(th_p["BigThread"]["est_power_share_pct"], 80.0)
            self.assertLess(th_p["SmallThread"]["est_power_share_pct"], 20.0)
            total_share = sum(t["est_power_share_pct"] for t in res_power["top_threads"])
            self.assertAlmostEqual(total_share, 100.0, delta=0.5)

            res_time = trace_summary.analyze_smartperf_db(db_path, sort_by="time")
            self.assertEqual(res_time["overview"]["sort_by"], "time")
            self.assertEqual(res_time["top_threads"][0]["thread_name"], "SmallThread")
            self.assertEqual(res_time["top_processes"][0]["process_name"], "com.small.app")

    def test_13_hiperf_business_caller_unwind(self) -> None:
        """场景 13：HiPerf 业务层调用栈回溯（depth=0 叶 与 MAX(depth) 叶两种顺序），结论/指纹用业务调用者。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            for mode in ("zero_leaf", "max_leaf"):
                db_path = Path(td) / f"hiperf_unwind_{mode}.db"
                conn = _init_base_db(db_path)
                try:
                    conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 3100, 'com.gallery.app')")
                    conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 3101, 'DecodeWorker', 1)")
                    _seed_standard_freq(conn, t0)
                    for i in range(4):
                        conn.execute(
                            "INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 800000000, 6, 1)",
                            (t0 + i * ns,),
                        )
                    _add_perf_tables(conn)
                    conn.execute("INSERT INTO data_dict (id, data) VALUES (1, 'memcpy')")
                    conn.execute("INSERT INTO data_dict (id, data) VALUES (2, 'ImagePipeline::ResizeFrame')")
                    conn.execute("INSERT INTO data_dict (id, data) VALUES (3, 'start_thread')")
                    conn.execute("INSERT INTO perf_files (file_id, serial_id, path) VALUES (10, 0, '/system/lib/libc.so')")
                    conn.execute("INSERT INTO perf_files (file_id, serial_id, path) VALUES (20, 0, '/app/libgallery.so')")

                    if mode == "zero_leaf":
                        frames = [(1, 0, 1, 10), (1, 1, 2, 20), (1, 2, 3, 10)]
                    else:
                        frames = [(1, 0, 3, 10), (1, 1, 2, 20), (1, 2, 1, 10)]
                    for cid, dp, sym_id, fid in frames:
                        conn.execute(
                            "INSERT INTO perf_callchain (callchain_id, depth, name, file_id) VALUES (?, ?, ?, ?)",
                            (cid, dp, sym_id, fid),
                        )
                    for i in range(5):
                        conn.execute(
                            "INSERT INTO perf_sample (callchain_id, time_stamp, thread_id, event_count) VALUES (1, ?, 3101, 200)",
                            (t0 + i * 200_000_000,),
                        )
                    conn.commit()
                finally:
                    conn.close()

                res = trace_summary.analyze_smartperf_db(db_path)
                perfs = res["top_perf_symbols"]
                self.assertTrue(perfs, f"{mode}: 应返回 top_perf_symbols")
                p0 = perfs[0]
                self.assertEqual(p0["symbol"], "memcpy")
                self.assertTrue(p0["is_system_leaf"])
                self.assertEqual(p0["business_caller"], "ImagePipeline::ResizeFrame")
                self.assertEqual(p0["business_file"], "/app/libgallery.so")
                self.assertEqual(p0["caller_chain"], "ImagePipeline::ResizeFrame → memcpy")
                self.assertEqual(res["trace_metrics"]["business_caller"], "ImagePipeline::ResizeFrame")
                self.assertIn("ImagePipeline::ResizeFrame", res["fingerprint"])
                self.assertNotIn("memcpy", res["fingerprint"])

    def test_14_binder_cross_process_pairs(self) -> None:
        """场景 14：Binder 跨进程配对（binder_transaction / callstack+args dest_pid / waker_ipc_inferred）及 IPC 归属。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            # 14A: binder_transaction 表（Server 为头号 CPU 线程，归属应指向发起方 com.client.caller）
            db_bt = Path(td) / "binder_tx.db"
            conn = _init_base_db(db_bt)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 100, 'com.client.caller')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 200, 'com.server.svc')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 101, 'CallerMain', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 201, 'Binder:200_1', 2)")
                _seed_standard_freq(conn, t0)
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 2500000000, 6, 2)", (t0,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 100000000, 0, 1)", (t0,))
                conn.execute(
                    """
                    CREATE TABLE binder_transaction (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        dur INTEGER,
                        sending_pid INTEGER,
                        receiving_pid INTEGER,
                        code INTEGER
                    )
                    """
                )
                for i in range(30):
                    conn.execute(
                        "INSERT INTO binder_transaction (ts, dur, sending_pid, receiving_pid, code) VALUES (?, 5000000, 100, 200, 12)",
                        (t0 + i * 50_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            res_bt = trace_summary.analyze_smartperf_db(db_bt)
            bp_bt = res_bt["binder_pairs"]
            self.assertTrue(bp_bt)
            self.assertEqual(bp_bt[0]["client_process"], "com.client.caller")
            self.assertEqual(bp_bt[0]["server_process"], "com.server.svc")
            self.assertEqual(bp_bt[0]["source"], "binder_transaction")
            self.assertEqual(bp_bt[0]["count"], 30)
            self.assertEqual(res_bt["pattern_type"], "IPC风暴")
            self.assertIn("com.client.caller", res_bt["owner_team"])

            # 14B: callstack + args (dest_pid)
            db_args = Path(td) / "binder_args.db"
            conn = _init_base_db(db_args)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 100, 'com.client.caller')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 200, 'com.server.svc')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 101, 'CallerMain', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 201, 'Binder:200_1', 2)")
                _seed_standard_freq(conn, t0)
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 2500000000, 6, 2)", (t0,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 100000000, 0, 1)", (t0,))
                conn.executescript(
                    """
                    CREATE TABLE callstack (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        dur INTEGER,
                        name TEXT,
                        callid INTEGER,
                        arg_setid INTEGER
                    );
                    CREATE TABLE args (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        argset INTEGER,
                        key TEXT,
                        str_value TEXT,
                        int_value INTEGER
                    );
                    """
                )
                conn.execute("INSERT INTO args (argset, key, str_value, int_value) VALUES (77, 'dest_pid', NULL, 200)")
                for i in range(25):
                    conn.execute(
                        "INSERT INTO callstack (ts, dur, name, callid, arg_setid) VALUES (?, 4000000, 'binder transaction', 1, 77)",
                        (t0 + i * 60_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            res_args = trace_summary.analyze_smartperf_db(db_args)
            bp_args = res_args["binder_pairs"]
            self.assertTrue(bp_args)
            self.assertEqual(bp_args[0]["client_process"], "com.client.caller")
            self.assertEqual(bp_args[0]["server_process"], "com.server.svc")
            self.assertEqual(bp_args[0]["source"], "callstack_args")
            self.assertEqual(res_args["pattern_type"], "IPC风暴")
            self.assertIn("com.client.caller", res_args["owner_team"])

            # 14C: waker_ipc_inferred 兜底
            db_wk = Path(td) / "binder_waker.db"
            conn = _init_base_db(db_wk)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 100, 'com.client.caller')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 200, 'com.server.svc')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 101, 'CallerMain', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 201, 'OS_IPC_200_1', 2)")
                _seed_standard_freq(conn, t0)
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 2500000000, 6, 2)", (t0,))
                conn.execute("INSERT INTO instant (name, ref, wakeup_from, ts) VALUES ('sched_waking', 2, 1, ?)", (t0,)) if False else None
                conn.execute(
                    """
                    CREATE TABLE instant (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT,
                        ref INTEGER,
                        wakeup_from INTEGER,
                        ts INTEGER
                    )
                    """
                )
                for i in range(40):
                    conn.execute(
                        "INSERT INTO instant (name, ref, wakeup_from, ts) VALUES ('sched_waking', 2, 1, ?)",
                        (t0 + i * 30_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            res_wk = trace_summary.analyze_smartperf_db(db_wk)
            bp_wk = res_wk["binder_pairs"]
            self.assertTrue(bp_wk)
            self.assertEqual(bp_wk[0]["client_process"], "com.client.caller")
            self.assertEqual(bp_wk[0]["server_process"], "com.server.svc")
            self.assertEqual(bp_wk[0]["source"], "waker_ipc_inferred")
            self.assertEqual(res_wk["pattern_type"], "IPC风暴")
            self.assertIn("com.client.caller", res_wk["owner_team"])

    def test_15_auto_peak_and_peak_quick_view(self) -> None:
        """场景 15：25 秒长 Trace 中 10s~15s 短时尖峰：全段附带峰值快览且 --auto-peak 自动锁窗。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            db_peak = Path(td) / "long_25s_peak.db"
            conn = _init_base_db(db_peak)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 4100, 'com.bg.daemon')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 4200, 'com.spike.worker')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 4101, 'BgThreadA', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 4201, 'SpikeThreadB', 2)")
                _seed_standard_freq(conn, t0)

                # 全程 25 秒：线程 A 在小核 CPU0 每秒跑 150ms（低载背景）
                for sec in range(25):
                    conn.execute(
                        "INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 150000000, 0, 1)",
                        (t0 + sec * ns,),
                    )
                # 仅 10s~15s 出现线程 B 在大核 CPU6 连续跑满 5 秒
                for sec in range(10, 15):
                    conn.execute(
                        "INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000000, 6, 2)",
                        (t0 + sec * ns,),
                    )
                # 25s 定界切片
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 25 * ns - 1_000_000,))
                conn.commit()
            finally:
                conn.close()

            # 15A: 不加 --auto-peak
            res_full = trace_summary.analyze_smartperf_db(db_peak)
            self.assertFalse(res_full["overview"]["auto_peak_applied"])
            self.assertAlmostEqual(res_full["overview"]["peak_start_sec"], 10.0, places=1)
            self.assertAlmostEqual(res_full["overview"]["peak_end_sec"], 15.0, places=1)
            pk_list = res_full["peak_window_top_threads"]
            self.assertTrue(pk_list, "长 Trace 存在突出尖峰时应自动输出 peak_window_top_threads")
            self.assertEqual(pk_list[0]["thread_name"], "SpikeThreadB")
            self.assertGreaterEqual(pk_list[0]["pct_of_one_core"], 95.0)

            # 15B: 加 --auto-peak（分别测试函数调用与 CLI）
            out_dir = Path(td) / "auto_peak_out"
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "trace_summary.py"), str(db_peak), "--auto-peak", "--output", str(out_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            res_ap = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
            self.assertTrue(res_ap["overview"]["auto_peak_applied"])
            self.assertAlmostEqual(res_ap["overview"]["window_duration_sec"], 5.0, places=1)
            self.assertEqual(res_ap["top_threads"][0]["thread_name"], "SpikeThreadB")
            self.assertGreaterEqual(res_ap["top_threads"][0]["pct_of_one_core"], 95.0)

    def test_16_cpu_idle_irq_and_five_state_lifecycle(self) -> None:
        """场景 16：CPU Idle 深度（poor_deep_idle）、IRQ + irq/120-wifi 线程、五态生命周期及 HTML 渲染。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            db_idle = Path(td) / "idle_irq_5state.db"
            conn = _init_base_db(db_idle)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 5100, 'com.net.app')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 0, 'kernel')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 5101, 'NetWorker', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 120, 'irq/120-wifi', 2)")
                _seed_standard_freq(conn, t0)

                # NetWorker Running 600ms on CPU6; irq/120-wifi Running 200ms on CPU0
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 600000000, 6, 1)", (t0,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 200000000, 0, 2)", (t0 + 100_000_000,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 2 * ns - 1_000_000,))

                conn.executescript(
                    """
                    CREATE TABLE cpu_idle (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        dur INTEGER,
                        cpu INTEGER,
                        state INTEGER
                    );
                    CREATE TABLE irq (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts INTEGER,
                        dur INTEGER,
                        name TEXT
                    );
                    CREATE TABLE thread_state (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        itid INTEGER,
                        state TEXT,
                        ts INTEGER,
                        dur INTEGER,
                        io_wait INTEGER
                    );
                    """
                )
                # CPU0 & CPU6：50% Active (state=-1), 40% 浅睡 (state=0), 10% 深睡 (state=1) -> poor_deep_idle=True
                for c in (0, 6):
                    conn.execute("INSERT INTO cpu_idle (ts, dur, cpu, state) VALUES (?, 1000000000, ?, -1)", (t0, c))
                    conn.execute("INSERT INTO cpu_idle (ts, dur, cpu, state) VALUES (?, 800000000, ?, 0)", (t0 + ns, c))
                    conn.execute("INSERT INTO cpu_idle (ts, dur, cpu, state) VALUES (?, 200000000, ?, 1)", (t0 + 1_800_000_000, c))

                # 硬件中断 120-wifi 累计 200ms
                for i in range(4):
                    conn.execute("INSERT INTO irq (ts, dur, name) VALUES (?, 50000000, '120-wifi')", (t0 + i * 300_000_000,))

                # NetWorker 五态：Running ~601ms + R 300ms + S 700ms + D(io_wait=1) 250ms + D(io_wait=0) 150ms
                conn.execute("INSERT INTO thread_state (itid, state, ts, dur, io_wait) VALUES (1, 'R', ?, 300000000, 0)", (t0,))
                conn.execute("INSERT INTO thread_state (itid, state, ts, dur, io_wait) VALUES (1, 'S', ?, 700000000, 0)", (t0 + 300_000_000,))
                conn.execute("INSERT INTO thread_state (itid, state, ts, dur, io_wait) VALUES (1, 'D', ?, 250000000, 1)", (t0 + ns,))
                conn.execute("INSERT INTO thread_state (itid, state, ts, dur, io_wait) VALUES (1, 'D', ?, 150000000, 0)", (t0 + 1_250_000_000,))
                conn.commit()
            finally:
                conn.close()

            res = trace_summary.analyze_smartperf_db(db_idle)
            idle = res["cpu_idle_analysis"]
            self.assertAlmostEqual(idle["avg_active_pct"], 50.0, places=1)
            self.assertAlmostEqual(idle["avg_shallow_idle_pct"], 40.0, places=1)
            self.assertAlmostEqual(idle["avg_deep_idle_pct"], 10.0, places=1)
            self.assertTrue(idle["poor_deep_idle"])

            irq = res["irq_analysis"]
            self.assertEqual(irq["hw_irqs"][0]["name"], "120-wifi")
            self.assertAlmostEqual(irq["hw_irqs"][0]["total_ms"], 200.0, places=1)
            self.assertEqual(irq["kernel_irq_threads"][0]["thread_name"], "irq/120-wifi")

            th0 = res["top_threads"][0]
            self.assertEqual(th0["thread_name"], "NetWorker")
            self.assertAlmostEqual(th0["d_io_ms"], 250.0, places=1)
            self.assertAlmostEqual(th0["d_non_io_ms"], 150.0, places=1)
            sb = th0["state_breakdown_pct"]
            self.assertIsNotNone(sb)
            self.assertEqual(set(sb.keys()), {"running", "runnable", "sleep", "d_io", "d_non_io"})
            self.assertGreater(sb["d_io"], 0.0)
            self.assertGreater(sb["d_non_io"], 0.0)

            html_doc = trace_summary.render_single_html(res)
            self.assertIn("stack-bar", html_doc)
            self.assertIn("st-dio", html_doc)
            self.assertIn("st-dno", html_doc)
            self.assertIn("11. CPU Idle 休眠深度与内核硬件中断", html_doc)
            self.assertIn("irq/120-wifi", html_doc)
            self.assertIn("120-wifi", html_doc)

    def test_17_baseline_diff_mode_and_html(self) -> None:
        """场景 17：--baseline 双 Trace 对比劣化 Diff 模式（JSON/MD/HTML 与交互控件）。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_db = root / "baseline.db"
            tgt_db = root / "target.db"

            # 基线：5s Trace，com.demo.app 在 CPU0 跑 300ms (6%) + GC 20ms
            conn = _init_base_db(base_db)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 700, 'com.demo.app')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 701, 'WorkerMain', 1)")
                _seed_standard_freq(conn, t0)
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 300000000, 0, 1)", (t0,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 5 * ns - 1_000_000,))
                _add_callstack_table(conn)
                conn.execute("INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 20000000, 'ArkGC::YoungGC', 1)", (t0,))
                conn.commit()
            finally:
                conn.close()

            # 目标：5s Trace，com.demo.app 在大核 CPU6 飙到 4000ms (80%) + 新增 com.bad.helper 占 1000ms + GC 250ms
            conn = _init_base_db(tgt_db)
            try:
                conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 700, 'com.demo.app')")
                conn.execute("INSERT INTO process (id, pid, name) VALUES (2, 710, 'com.bad.helper')")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 701, 'WorkerMain', 1)")
                conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (2, 711, 'ExtraWorker', 2)")
                _seed_standard_freq(conn, t0)
                for i in range(4):
                    conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000000, 6, 1)", (t0 + i * ns,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000000, 7, 2)", (t0 + ns,))
                conn.execute("INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 1000000, 0, 1)", (t0 + 5 * ns - 1_000_000,))
                _add_callstack_table(conn)
                for i in range(10):
                    conn.execute(
                        "INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 25000000, 'ArkGC::YoungGC', 1)",
                        (t0 + i * 100_000_000,),
                    )
                conn.commit()
            finally:
                conn.close()

            out_dir = root / "diff_out"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "trace_summary.py"),
                    str(tgt_db),
                    "--baseline",
                    str(base_db),
                    "--output",
                    str(out_dir),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            diff_json = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(diff_json["mode"], "diff")
            self.assertEqual(diff_json["verdict"], "明显劣化")
            self.assertTrue(diff_json["process_diffs"])
            self.assertTrue(diff_json["thread_diffs"])
            self.assertTrue(diff_json["ext_diffs"])
            self.assertEqual(diff_json["process_diffs"][0]["process_name"], "com.demo.app")
            self.assertEqual(diff_json["process_diffs"][0]["status"], "显著劣化")
            self.assertTrue(any(e["metric"] == "GC 总耗时(ms)" and e["delta"] > 0 for e in diff_json["ext_diffs"]))

            md = (out_dir / "trace_evidence.md").read_text(encoding="utf-8")
            html_doc = (out_dir / "trace_report.html").read_text(encoding="utf-8")
            self.assertIn("双 Trace 对比劣化分析报告", md)
            self.assertIn("com.demo.app", md)
            self.assertIn("copyTransferText(this)", html_doc)
            self.assertIn("复制转单评语", html_doc)
            self.assertIn("filterTables(this.value)", html_doc)

    def test_18_power_memory_recall_and_external_rules(self) -> None:
        """场景 18：power_memory.db 只读撞库召回、外置 --rules 生效、以及批量代表样本推荐证据最全者。"""
        ns = 1_000_000_000
        t0 = 100 * ns
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 18A: 构造与真实 power_memory.db 一致结构的临时知识库
            mem_db = root / "power_memory.db"
            mconn = sqlite3.connect(str(mem_db))
            try:
                mconn.executescript(
                    """
                    CREATE TABLE module_lookup_map (
                        entity_key TEXT PRIMARY KEY,
                        aliases_and_tags TEXT,
                        trace_keywords TEXT
                    );
                    CREATE TABLE module_fault_cases (
                        case_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        entity_key TEXT,
                        slot_category TEXT,
                        case_title TEXT,
                        symptom_in_db TEXT,
                        trigger_log_pattern TEXT,
                        root_cause_detail TEXT,
                        owner_team TEXT,
                        status TEXT,
                        hit_count INTEGER,
                        last_ticket_id TEXT
                    );
                    """
                )
                mconn.execute(
                    "INSERT INTO module_lookup_map (entity_key, aliases_and_tags, trace_keywords) VALUES (?, ?, ?)",
                    ("com.custom.game", json.dumps(["CustomGame"]), json.dumps(["gameTick"])),
                )
                mconn.execute(
                    """
                    INSERT INTO module_fault_cases
                    (case_id, entity_key, slot_category, case_title, symptom_in_db, trigger_log_pattern,
                     root_cause_detail, owner_team, status, hit_count, last_ticket_id)
                    VALUES (88, 'com.custom.game', 'CPU高负载', '游戏引擎主循环大核高耗电', 'CPU0大核满载',
                            'gameTick', '帧率限制未生效导致 gameTick 持续占满大核', '游戏引擎组', 'confirmed', 5, 'ISSUE-8801')
                    """
                )
                mconn.execute(
                    """
                    INSERT INTO module_fault_cases
                    (case_id, entity_key, slot_category, case_title, symptom_in_db, trigger_log_pattern,
                     root_cause_detail, owner_team, status, hit_count, last_ticket_id)
                    VALUES (89, 'com.custom.game', 'CPU高负载', '未确认候选案例', '普通高载',
                            'other', '候选原因', '待定组', 'candidate', 1, 'ISSUE-8900')
                    """
                )
                mconn.commit()
            finally:
                mconn.close()

            # 18B: 自定义 --rules：将 CPU0 强制映射为大核，并将 com.custom.game 加入正常前台白名单
            rules_file = root / "custom_rules.json"
            rules_file.write_text(
                json.dumps(
                    {
                        "chip_cpu_tiers": {"custom_cpu_tiers": {"0": "大核", "1": "小核"}},
                        "whitelists": {"normal_foreground_processes": ["com.custom.game"]},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 18C: 构造批量目录（sparse vs rich 相同指纹但 rich 证据更全）
            batch_dir = root / "batch_samples"
            batch_dir.mkdir()
            sparse_db = batch_dir / "a_sparse.db"
            rich_db = batch_dir / "z_rich.db"

            def _make_sample(path: Path, *, rich: bool) -> None:
                conn = _init_base_db(path)
                try:
                    conn.execute("INSERT INTO process (id, pid, name) VALUES (1, 800, 'com.custom.game')")
                    conn.execute("INSERT INTO thread (id, tid, name, ipid) VALUES (1, 801, 'GameMain', 1)")
                    # 在 CPU0 上运行 5ms * 250 次 = 1250ms / 2s = 62.5%（非死循环 avg<8ms / 非锯齿）
                    for i in range(250):
                        conn.execute(
                            "INSERT INTO sched_slice (ts, dur, cpu, itid) VALUES (?, 5000000, 0, 1)",
                            (t0 + i * 8_000_000,),
                        )
                    _add_callstack_table(conn)
                    conn.execute("INSERT INTO callstack (ts, dur, name, callid) VALUES (?, 800000000, 'gameTick', 1)", (t0,))
                    if rich:
                        _seed_standard_freq(conn, t0, small_cpus=(1,), big_cpus=(0,))
                        conn.executescript(
                            """
                            CREATE TABLE instant (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                name TEXT,
                                ref INTEGER,
                                wakeup_from INTEGER,
                                ts INTEGER
                            );
                            CREATE TABLE thread_state (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                itid INTEGER,
                                state TEXT,
                                ts INTEGER,
                                dur INTEGER,
                                io_wait INTEGER
                            );
                            """
                        )
                        conn.execute("INSERT INTO instant (name, ref, wakeup_from, ts) VALUES ('sched_waking', 1, 1, ?)", (t0,))
                        conn.execute("INSERT INTO thread_state (itid, state, ts, dur, io_wait) VALUES (1, 'S', ?, 100000000, 0)", (t0,))
                    conn.commit()
                finally:
                    conn.close()

            _make_sample(sparse_db, rich=False)
            _make_sample(rich_db, rich=True)

            single_out = root / "single_mem_out"
            r1 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "trace_summary.py"),
                    str(rich_db),
                    "--rules",
                    str(rules_file),
                    "--memory-db",
                    str(mem_db),
                    "--output",
                    str(single_out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r1.returncode, 0, msg=r1.stderr)
            res1 = json.loads((single_out / "result.json").read_text(encoding="utf-8"))
            # 验证 custom_cpu_tiers 生效（CPU0 被归为大核）
            cpu0 = next(c for c in res1["cpu_summary"] if c["cpu"] == 0)
            self.assertEqual(cpu0["tier"], "大核")
            # 验证 normal_foreground_processes 白名单生效
            self.assertEqual(res1["power_verdict"], "正常前台重负载")
            # 验证 power_memory.db 召回 confirmed 案例且体现在结论 / MD / HTML
            self.assertTrue(res1["memory_matches"])
            self.assertEqual(res1["memory_matches"][0]["case_id"], 88)
            self.assertEqual(res1["memory_matches"][0]["status"], "confirmed")
            self.assertIn("游戏引擎组", res1["owner_team"])
            self.assertIn("#88", res1["owner_team"])

            md = (single_out / "trace_evidence.md").read_text(encoding="utf-8")
            html_doc = (single_out / "trace_report.html").read_text(encoding="utf-8")
            self.assertIn("知识库撞库命中", md)
            self.assertIn("游戏引擎主循环大核高耗电", md)
            self.assertIn("知识库撞库命中", html_doc)
            self.assertIn("游戏引擎主循环大核高耗电", html_doc)

            # 批量模式：验证推荐代表样本优先选证据最全的 z_rich.db 而非 a_sparse.db
            batch_out = root / "batch_mem_out"
            r2 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "trace_summary.py"),
                    str(batch_dir),
                    "--rules",
                    str(rules_file),
                    "--memory-db",
                    str(mem_db),
                    "--output",
                    str(batch_out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r2.returncode, 0, msg=r2.stderr)
            res_batch = json.loads((batch_out / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(res_batch["cluster_count"], 1)
            self.assertEqual(res_batch["clusters"][0]["recommended_representative"], "z_rich.db")

    def test_19_bugfix_regressions(self) -> None:
        """覆盖 6 处核心 Bug 修复：12GB内存单位、分散多线程功耗补算、idle窗前延续、raw+args兜底、突发高刷、目录htrace/db去重。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "reg.db"
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.executescript(
                """
                CREATE TABLE process (id INTEGER PRIMARY KEY, pid INTEGER, name TEXT);
                CREATE TABLE thread (id INTEGER PRIMARY KEY, tid INTEGER, name TEXT, ipid INTEGER);
                CREATE TABLE sched_slice (ts INTEGER, dur INTEGER, cpu INTEGER, itid INTEGER);
                CREATE TABLE cpu_measure_filter (id INTEGER PRIMARY KEY, cpu INTEGER, name TEXT);
                CREATE TABLE sys_mem_measure_filter (id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE measure (filter_id INTEGER, ts INTEGER, value REAL);
                CREATE TABLE frame_slice (ts INTEGER, dur INTEGER, ipid INTEGER, type INTEGER, flag INTEGER);
                CREATE TABLE raw (ts INTEGER, name TEXT, itid INTEGER, ref INTEGER, argset INTEGER);
                CREATE TABLE args (argset INTEGER, key TEXT, int_value INTEGER);
                """
            )
            # 1) 进程与线程：proc1 有 85 个大线程占满前 80，proc2 有 90 个分散小线程（单线程排 85 名以后，但合计很忙）
            cur.execute("INSERT INTO process VALUES (1, 1001, 'com.big.heavy')")
            cur.execute("INSERT INTO process VALUES (2, 2002, 'com.swarm.workers')")
            cur.execute("INSERT INTO process VALUES (3, 3003, 'render_service')")
            cur.execute("INSERT INTO process VALUES (4, 4004, 'com.waker.caller')")

            itid = 1
            # 85 个线程：Heavy_0 跑 35ms 确保进入 focus_threads[:5]，其余 84 个各跑 20ms 在小核 CPU0
            for i in range(85):
                dur_i = 35_000_000 if i == 0 else 20_000_000
                cur.execute("INSERT INTO thread VALUES (?, ?, ?, 1)", (itid, 10000 + i, f"Heavy_{i}"))
                cur.execute("INSERT INTO sched_slice VALUES (?, ?, 0, ?)", (10_000_000_000 + i * 25_000_000, dur_i, itid))
                itid += 1
            # 90 个分散小线程各跑 15ms 在大核 CPU7（单个 < 20ms 全被排在 Top 80 外，但合计 1350ms 在大核）
            for i in range(90):
                cur.execute("INSERT INTO thread VALUES (?, ?, ?, 2)", (itid, 20000 + i, f"Worker_{i}"))
                cur.execute("INSERT INTO sched_slice VALUES (?, ?, 7, ?)", (10_000_000_000 + i * 20_000_000, 15_000_000, itid))
                itid += 1
            # 30s 跨度锚点线程，保证窗口总时长 = 30s
            cur.execute("INSERT INTO thread VALUES (?, 30001, 'RS_Main', 3)", (itid,))
            cur.execute("INSERT INTO sched_slice VALUES (0, 5000000, 1, ?)", (itid,))
            cur.execute("INSERT INTO sched_slice VALUES (30000000000, 5000000, 1, ?)", (itid,))
            rs_itid = itid
            itid += 1
            cur.execute("INSERT INTO thread VALUES (?, 40001, 'WakerThr', 4)", (itid,))
            waker_itid = itid

            # 2) CPU 频点 + cpu_idle（CPU0 在窗口 t=5s 之前 t=1s 就已进入深睡 state=2，直到 t=15s 才唤醒）
            cur.execute("INSERT INTO cpu_measure_filter VALUES (1, 0, 'cpu_frequency')")
            cur.execute("INSERT INTO cpu_measure_filter VALUES (2, 7, 'cpu_frequency')")
            cur.execute("INSERT INTO cpu_measure_filter VALUES (3, 0, 'cpu_idle')")
            cur.execute("INSERT INTO measure VALUES (1, 0, 1000000)")
            cur.execute("INSERT INTO measure VALUES (2, 0, 2800000)")
            cur.execute("INSERT INTO measure VALUES (3, 1000000000, 2)")
            cur.execute("INSERT INTO measure VALUES (3, 15000000000, -1)")

            # 3) 12GB 大内存平板系统内存（KB 单位：12,582,912 KB = 12288 MB，旧版会误除成 12 MB）
            cur.execute("INSERT INTO sys_mem_measure_filter VALUES (10, 'MemAvailable')")
            cur.execute("INSERT INTO measure VALUES (10, 10000000000, 12582912)")
            cur.execute("INSERT INTO measure VALUES (10, 12000000000, 12400000)")

            # 4) 长 Trace 突发高刷：30s 窗口里只在 10s~12s（2s）跑 120fps（240 帧）
            for k in range(240):
                cur.execute("INSERT INTO frame_slice VALUES (?, 4000000, 3, 0, 0)", (10_000_000_000 + k * 8_333_333,))

            # 5) raw 表存在 ref 列但为 NULL，靠 args 兜底唤醒 Heavy_0 (tid=10000)
            for k in range(15):
                cur.execute("INSERT INTO raw VALUES (?, 'sched_waking', ?, NULL, ?)", (10_000_000_000 + k * 1_000_000, waker_itid, 500 + k))
                cur.execute("INSERT INTO args VALUES (?, 'pid', 10000)", (500 + k,))

            conn.commit()
            conn.close()

            # A. 全段分析验证：大内存不误报、分散多线程进程功耗不为 0、raw+args 兜底生效、突发高刷被检出
            res = trace_summary.analyze_smartperf_db(db_path, sort_by="power")
            mem = res["memory_gc_analysis"]
            self.assertGreater(mem["min_mem_available_mb"], 10000.0)
            self.assertFalse(mem["low_memory_suspected"])

            swarm_proc = next(p for p in res["top_processes"] if p["process_name"] == "com.swarm.workers")
            self.assertGreater(swarm_proc["weighted_mhz_ms"], 0.0)
            self.assertGreater(swarm_proc["est_power_share_pct"], 0.0)
            # 90 个大核高频小线程合计功耗分应高于 85 个小核低频线程，排在首位
            self.assertEqual(res["top_processes"][0]["process_name"], "com.swarm.workers")

            self.assertIn("10000", res["top_wakers_by_tid"])
            self.assertEqual(res["top_wakers_by_tid"]["10000"][0]["waker_process"], "com.waker.caller")

            frame = res["frame_analysis"]
            self.assertTrue(frame["high_refresh_suspected"])
            self.assertIsNotNone(frame.get("max_burst_fps"))
            self.assertGreaterEqual(frame["max_burst_fps"], 100.0)

            # B. 子时间窗 [5s, 15s] 应继承 t=1s 进入的深睡 state=2（整个 10s 都是深睡）
            res_sub = trace_summary.analyze_smartperf_db(db_path, start_s=5.0, end_s=15.0)
            self.assertGreaterEqual(res_sub["cpu_idle_analysis"]["avg_deep_idle_pct"], 95.0)

            # C. 目录批量去重：同目录同时有 reg.db 与 reg.htrace，只统计 1 份
            (root / "reg.htrace").write_bytes(b"fake htrace")
            batch_out = root / "batch_dedup"
            r_cli = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "trace_summary.py"), str(root), "--output", str(batch_out)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_cli.returncode, 0, msg=r_cli.stderr)
            batch_res = json.loads((batch_out / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(batch_res["total"], 1)

    def test_20_power_insights_extensions(self) -> None:
        """验证 Wattson/LISA 扩展能力：大核簇拖睡元凶、跨核簇频繁迁移、温控限频、持锁与供电域深睡及 MD/HTML 渲染。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "insights.db"
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.executescript(
                """
                CREATE TABLE process (id INTEGER PRIMARY KEY, pid INTEGER, name TEXT);
                CREATE TABLE thread (id INTEGER PRIMARY KEY, tid INTEGER, name TEXT, ipid INTEGER);
                CREATE TABLE sched_slice (ts INTEGER, dur INTEGER, cpu INTEGER, itid INTEGER);
                CREATE TABLE cpu_measure_filter (id INTEGER PRIMARY KEY, cpu INTEGER, name TEXT);
                CREATE TABLE measure_filter (id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE measure (filter_id INTEGER, ts INTEGER, value REAL);
                CREATE TABLE callstack (ts INTEGER, dur INTEGER, name TEXT, callid INTEGER);
                """
            )
            cur.execute("INSERT INTO process VALUES (1, 5001, 'com.cluster.holder')")
            cur.execute("INSERT INTO process VALUES (2, 5002, 'com.pingpong.app')")
            cur.execute("INSERT INTO thread VALUES (1, 50001, 'SoloKiller', 1)")
            cur.execute("INSERT INTO thread VALUES (2, 50002, 'PingPongThr', 2)")

            # 5 秒窗口 [0, 5s]：SoloKiller 独自在大核 CPU7 上跑满 3.6s（拖死大核簇深睡，且使 CPU7 负载 > 70%）
            cur.execute("INSERT INTO sched_slice VALUES (0, 3600000000, 7, 1)")
            # PingPongThr 在 3.7s ~ 5.0s 之间于 CPU0(小核) 和 CPU6(大核) 间来回跳 60 次
            for k in range(60):
                cpu_k = 0 if k % 2 == 0 else 6
                cur.execute("INSERT INTO sched_slice VALUES (?, 10000000, ?, 2)", (3_700_000_000 + k * 20_000_000, cpu_k))

            # 频点：CPU0 最高 1200 MHz，CPU6/CPU7 最高 2800 MHz（但 CPU7 绝大部分时间被压在 1400 MHz -> 触发温控限频检测）
            cur.execute("INSERT INTO cpu_measure_filter VALUES (1, 0, 'cpu_frequency')")
            cur.execute("INSERT INTO cpu_measure_filter VALUES (2, 6, 'cpu_frequency')")
            cur.execute("INSERT INTO cpu_measure_filter VALUES (3, 7, 'cpu_frequency')")
            cur.execute("INSERT INTO measure VALUES (1, 0, 1200000)")
            cur.execute("INSERT INTO measure VALUES (2, 0, 2800000)")
            cur.execute("INSERT INTO measure VALUES (3, 0, 2800000)")
            cur.execute("INSERT INTO measure VALUES (3, 100000000, 1400000)")

            # 壳温 46℃（毫摄氏度 46000）+ psci_domain_idle 计数
            cur.execute("INSERT INTO measure_filter VALUES (20, 'shell_thermal_temp')")
            cur.execute("INSERT INTO measure_filter VALUES (21, 'psci_domain_idle')")
            cur.execute("INSERT INTO measure VALUES (20, 1000000000, 46000)")
            cur.execute("INSERT INTO measure VALUES (20, 3000000000, 46000)")
            cur.execute("INSERT INTO measure VALUES (21, 500000000, 1)")
            cur.execute("INSERT INTO measure VALUES (21, 4500000000, 0)")

            # 持锁打点
            cur.execute("INSERT INTO callstack VALUES (100000000, 2500000000, 'RunningLock_MediaSync', 1)")

            conn.commit()
            conn.close()

            res = trace_summary.analyze_smartperf_db(db_path, sort_by="power")
            pi = res["power_insights"]

            # 1) 大核簇拖睡元凶
            cr = pi["cluster_residency"]
            self.assertTrue(cr["big_cluster_wake_blocked"])
            self.assertEqual(cr["top_big_cluster_sole_holders"][0]["thread_name"], "SoloKiller")
            self.assertGreaterEqual(cr["top_big_cluster_sole_holders"][0]["sole_holder_ms"], 3500.0)

            # 2) 跨核簇频繁迁移
            mig = pi["cpu_migration"]
            self.assertTrue(mig["frequent_migration_suspected"])
            self.assertEqual(mig["top_migrating_threads"][0]["thread_name"], "PingPongThr")
            self.assertGreaterEqual(mig["top_migrating_threads"][0]["cross_tier_migrations"], 55)
            self.assertGreaterEqual(mig["top_migrating_threads"][0]["big_small_jumps"], 55)

            # 3) 温控限频
            th = pi["thermal_throttling"]
            self.assertTrue(th["thermal_throttling_suspected"])
            self.assertEqual(th["max_temp_c"], 46.0)
            self.assertTrue(any(c["cpu"] == 7 for c in th["throttled_cpus"]))

            # 4) 持锁与供电域深睡
            wld = pi["wakelock_domain_idle"]
            self.assertTrue(any(w["name"] == "RunningLock_MediaSync" for w in wld["wakelocks"]))
            self.assertTrue(any(d["name"] == "psci_domain_idle" for d in wld["domain_idle_events"]))

            # 5) MD & HTML 均渲染第 12 节
            md = trace_summary.render_single_markdown(res)
            html_doc = trace_summary.render_single_html(res)
            self.assertIn("12. 深度功耗归因", md)
            self.assertIn("SoloKiller", md)
            self.assertIn("PingPongThr", md)
            self.assertIn("RunningLock_MediaSync", md)
            self.assertIn("12. 深度功耗归因", html_doc)
            self.assertIn("单线程拖死大核簇深睡", html_doc)
            self.assertIn("疑似温控限频/锁低频", html_doc)


if __name__ == "__main__":
    unittest.main()
