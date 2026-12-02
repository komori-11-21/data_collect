# DUBAI 一阶段快筛报告（{{device_id}} · {{stat_date}}）

> **机型**：`{{model_spec}}` | **版本**：`{{os_version}}` | **结论**：**{{power_verdict}}**（{{attribution_status}}） | **置信度**：`{{confidence}}`
> **标准化指纹**：`{{fingerprint}}` | **知识库分级**：`{{recall_grade_label}}`

---

## 一、一句话结论

**{{headline}}**

{{alert_block}}

---

## 二、发生了什么（大白话拆解）

{{bullets_block}}

---

## 三、全库有效放电切片逐段判定（{{slices_summary}}）

> 已剔除充电段及拔充回落干扰期；每段单独评判为 `正常` / `待观察` / `异常` / `正常豁免` / `Ref 参照段`，不再一刀切全标异常。

{{slices_table}}

---

## 四、核心证据对比（Target vs Ref）

{{comparison_table}}

---

## 五、下一步怎么处理

- **处理建议**：{{deep_log_advice}}
- **行动指引**：{{action_summary}}

{{transfer_comment_block}}
{{grep_cmd_block}}
{{baseline_review_block}}
