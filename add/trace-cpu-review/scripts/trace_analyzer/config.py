from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

DEFAULT_RULES: dict[str, Any] = {
    "version": "2.0.0",
    "chip_cpu_tiers": {
        "custom_cpu_tiers": {},
        "tier_power_weights": {"小核": 1.0, "中核": 2.2, "大核": 4.0},
    },
    "whitelists": {
        "normal_foreground_processes": [
            "com.tencent.tmgp",
            "com.mihoyo",
            "com.huawei.himovie",
            "com.ohos.video",
        ],
        "low_priority_noise_processes": ["kswapd0", "rcu_preempt", "rcu_sched"],
        "hiperf_system_lib_prefixes": [
            "libc",
            "libm",
            "libdl",
            "ld-musl",
            "libstdc++",
            "libc++",
            "libart",
            "libark",
            "libutils",
            "libunwind",
            "kernel",
            "[kernel]",
            "(unknown)",
        ],
        "hiperf_generic_symbols": [
            "memcpy",
            "memmove",
            "memset",
            "memcmp",
            "malloc",
            "free",
            "realloc",
            "calloc",
            "operator new",
            "pthread_mutex_lock",
            "pthread_mutex_unlock",
            "syscall",
            "__memcpy",
            "__memset",
            "__futex",
        ],
    },
    "thresholds": {
        "big_core_high_pct": 35.0,
        "one_core_high_pct": 35.0,
        "one_core_very_high_pct": 55.0,
        "multi_proc_high_all_pct": 20.0,
        "multi_proc_very_high_all_pct": 25.0,
        "low_load_one_core_pct": 15.0,
        "low_load_all_cores_pct": 5.0,
        "small_core_big_pct": 10.0,
        "small_core_all_pct": 8.0,
        "small_core_one_pct": 30.0,
        "sawtooth_max_avg_slice_ms": 2.0,
        "sawtooth_min_sched_per_sec": 60.0,
        "spin_min_avg_slice_ms": 8.0,
        "spin_min_one_core_pct": 65.0,
        "ipc_min_count": 20,
        "ipc_min_per_sec": 10.0,
        "ipc_min_dur_pct": 25.0,
        "ipc_min_count_pct": 30.0,
        "high_refresh_fps": 85.0,
        "low_memory_mb": 512.0,
        "gc_storm_total_ms": 200.0,
        "gc_storm_min_count": 10,
        "gc_storm_min_freq": 2.0,
        "auto_peak_min_duration_sec": 15.0,
        "auto_peak_ratio": 1.6,
    },
    "keywords": {
        "render_threads": [
            "render_service",
            "render-service",
            "renderthread",
            "rsmainthread",
            "hwc",
            "composer",
            "vsync",
        ],
        "render_slices": [
            "vsync",
            "drawframe",
            "docomposition",
            "choreographer",
            "flushbuild",
            "flushlayout",
            "flushrender",
            "flushframe",
            "preparedisplay",
            "repaint",
            "rsmainthread",
            "renderframe",
        ],
        "ipc_threads": ["binder", "os_ipc", "ipc_", "ipcworker"],
        "io_threads": [
            "decode",
            "encode",
            "codec",
            "thumb",
            "sqlite",
            "dex2oat",
            "mediastore",
            "medialibrary",
        ],
        "io_slices": [
            "decode",
            "encode",
            "codec",
            "ffmpeg",
            "sqlite",
            "sqlitestatement",
            "dex2oat",
            "aot",
            "compress",
            "decompress",
            "gzip",
            "zstd",
            "thumb",
            "pagefault",
            "fsync",
            "fdatasync",
            "mediastore",
            "medialibrary",
        ],
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def default_rules_path() -> Path:
    return Path(__file__).resolve().parents[2] / "assets" / "config" / "trace_rules.json"


def load_rules(rules_path: str | Path | None = None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_RULES)
    target = Path(rules_path) if rules_path else default_rules_path()
    if target.exists() and target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = _deep_merge(cfg, loaded)
        except Exception:
            pass
    return cfg
