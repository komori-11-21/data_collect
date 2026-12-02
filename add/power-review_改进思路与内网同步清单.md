# power-review 改进思路与内网同步清单

> **边界与安全提示**：
> - `power-review` 始终专注**单台设备**分析（多机批量调度、聚类与挑重点交由外围调度/看板）；报告格式继续沿用现有 `assets/templates/`。
> - `add/power-review/` 中**仅包含本次真正改动/新增的 9 个文件**。你在内网已经写好的 **`scripts/stage1_db/` 提取脚本** 与 **`scripts/stage3_log/parser_adapter.py`** **不在此同步包中**，回内网覆盖合并时**不会误伤你内网已有代码**。

---

## 一、核心改进思路速览（完整版见 `power-review/references/workflow_redesign_notes.md`）

1. **单机分清正常与异常（不靠单一固定 mA 红线一刀切）**：先认正常使用豁免（听歌/真下载/笔充、游戏/会议/高亮度/真分屏） $\rightarrow$ 优先抓明确异常行为信号（长持锁/低深睡/高频唤醒/高后台/高刷锁死/外设复充） $\rightarrow$ 再比同场景可比 `Ref`（或跨机已审核正常基线 P50），最后才用兜底红线。
2. **给 AI 减负**：精简 `SKILL.md` 和 3 份 `references/`，把指纹、撞库、基线沉淀、HTML 渲染和知识库回写归口到 `stage1_finalize.py` / `memory_store.py` 后处理，不干扰分析推理。
3. **松绑二阶段查日志**：取消“10 分钟前移”和“最多 3 轮”死枷锁；给 `log_funnel.py` 增量加上 `--backtrack`（往前追锁申请与 `callerPid`）和 `--trace-pid`（自动反查 `包名 ↔ PID` 拉业务链路），原参数 100% 不变。
4. **修复 4 处规则冲突 + 合并 `reverse` 严谨审校点**：`< 15s` 短亮屏不切断灭屏、亮屏硬红线调为 `2200 mA`、统一增量解释率/总覆盖率口径、同场景可比 `Ref`、`stop_early` 先查时间对齐与残留事件、防漏“单次申请长持锁”。

---

## 二、本次同步到 `add/power-review/` 的文件清单（共 9 个）

回内网直接把 `add/power-review/` 里的这 9 个文件按相同相对路径覆盖进内网 `power-review/` 即可：

| 相对路径（`power-review/` 下） | 变动类型 | 具体改了什么 |
| :--- | :--- | :--- |
| `SKILL.md` | 重构瘦身（v2.1.0） | 聚焦单机两阶段主线（`dubai_only` 单机体检收口 → `deep_log` 重点机放手查日志）；融合 `reverse` 严谨审校点；外围手续后置 |
| `references/general_guide.md` | 重构瘦身 | 去掉套娃条款；明确单机“正常使用 + 异常行为 + 可比 Ref”三层判定、统一增量解释率/总覆盖率口径、给出 5 类现象查日志动作 |
| `references/screen_off_rules.md` | 重构瘦身 | 补入 `< 15s` 短亮屏不切断灭屏、先认正常使用再抓异常行为、统一覆盖率口径 |
| `references/screen_on_rules.md` | 重构瘦身 | 亮屏优先抓无关后台与高刷/合成异常，不再用 `1400 mA` 一刀切（硬线调至 `2200 mA`），按同场景可比 `Ref` 对照 |
| `references/intranet_calibration_guide.md` | 新增归档 | 原内网对照修改指南（口径排错、探表提示词、4 条验收标准、基线审核说明） |
| `references/workflow_redesign_notes.md` | 新增文档 | 本次单机流程瘦身与“正常/异常”切分改进思路留档 |
| `assets/config/thresholds.json` | 增量微调 | 新增 `slicing.screen_off_ignore_brief_screen_on_sec: 15`；亮屏 `severe_i_real_ma` 从 `1400.0` 调为 `2200.0`；统一覆盖率注释 |
| `scripts/stage2_evidence/stage1_finalize.py` | 微调（1 处） | 默认兜底的 `screen_on.severe_i_real_ma` 同步由 `1400.0` 改为 `2200.0`（其余接口与看板契约 100% 不变） |
| `scripts/stage3_log/log_funnel.py` | 增量新增 | 原有预打包和 `--query-slice` 参数 100% 不变；新增 `--backtrack <锁名/词>` 与 `--trace-pid <包名/PID>` 两种追查模式 |

---

## 三、明确**未放入同步包**（避免覆盖你内网已有改动）

- `scripts/stage1_db/`（你内网已写好的全部 DUBAI 提取脚本，保持原样）
- `scripts/stage3_log/parser_adapter.py`（你内网已适配的日志格式解析，保持原样）
- `scripts/stage4_evolve/memory_store.py`（未改动，保持原样）
- `assets/templates/*`、`tests/*`（沿用现有模板与测试手册，保持原样）
