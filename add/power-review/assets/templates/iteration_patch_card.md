### 附：`power_memory.db` 知识库与正常基准沉淀提案 *(与 `scripts/stage4_evolve/memory_store.py apply` 字段 100% 对齐；仅当有新增或更正时输出)*

```json
{
  "map_updates": [
    {
      "entity_key": "{核心标识，如 RS_SURFACE_VSYNC_LOCK}",
      "entity_type": "app | wakelock | irq | thread | subsystem | peripheral",
      "aliases_and_tags": ["{日志真实 Tag / 进程名}"],
      "log_source_hint": "hilog | kernel | hiview_event",
      "trace_keywords": ["{追上游调用者或生命周期起止词}"],
      "noise_keywords": ["{经健康 Ref 段证实的无害背景刷屏词}"],
      "diff_reason": "{本次新增或更正的原因}"
    }
  ],
  "case_updates": [
    {
      "action": "ADD_CANDIDATE | HIT_EXISTING",
      "entity_key": "{归属模块标识}",
      "slot_category": "off_wakelock | off_wakeup | off_bg_run | off_blindspot | on_bg_run | on_cpu_gpu | on_refresh_display | on_peripheral_thermal | other",
      "case_title": "{一句话概括故障死法}",
      "symptom_in_db": "{DUBAI 典型数据表象}",
      "trigger_log_pattern": "{坐实该问题的日志特征}",
      "root_cause_detail": "{大白话根因链路说明}",
      "owner_team": "{建议转交研发团队}",
      "fingerprint": "{标准化物理指纹，用于一阶段精准撞库}",
      "fixed_in_version": "{修复合入版本号，未修复留空}"
    }
  ],
  "baseline_records": [
    {
      "model_spec": "{机型，如 MatePad Pro 13.2}",
      "os_version": "{系统版本，如 5.0.0.128}",
      "slice_type": "screen_off | screen_on",
      "scenario_bucket": "screen_off_idle | screen_off_audio | screen_on_light | screen_on_video | screen_on_game | screen_on_multiwin",
      "peripheral_state": "none | stylus | keyboard | stylus+keyboard",
      "device_id": "{设备编号}",
      "stat_date": "{YYYY-MM-DD}",
      "duration_sec": 3600,
      "sample_source": "auto_ref | exempt_normal",
      "real_ma": 15.6,
      "drop_rate_pct_per_h": 0.15,
      "ap_deep_sleep_pct": 94.2,
      "sim_coverage_pct": 84.0
    }
  ]
}
```
