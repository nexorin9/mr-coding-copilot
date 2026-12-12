# 输出样例（完整）

本文件收录病案首页协同审核工作台三类产物的**完整**样例，字段与
`src/mr_coding_copilot/schemas.py` 的强约束逐字对齐（脱敏，不含任何患者标识）。
README「输出样例」只保留速览片段，完整体在此。

## 1. 病案首页库 POST 请求（24 字段 MRPage）

真实提交时编码员工号、字典版本号 / 哈希均由服务端按当前状态栏绑定，不由前端臆造：

```http
POST /api/cases/C001/submit HTTP/1.1
Host: 127.0.0.1:8080
Authorization: Bearer <MR_PAGE_API_TOKEN>
Idempotency-Key: C001::nhsa_icd10_v2026
Content-Type: application/json

{
  "case_id": "C001",
  "primary_dx": "I10",
  "other_dx": ["E11.9", "J18.9"],
  "primary_op": "00.66",
  "other_op": [],
  "admitted_condition": "不明",
  "discharge_mode": "医嘱离院",
  "injury_code": "",
  "path_dx": "",
  "autopsy_flag": false,
  "rescue_count": 0,
  "ventilator_hours": 0,
  "is_primary_unique": true,
  "dict_version": "nhsa_icd10_v2026",
  "dict_hash_prefix": "9903f819",
  "coder_id": "coder_001",
  "coded_at": "2026-10-18T08:30:00+00:00"
}
```

字段约束要点（`schemas.MRPage`）：

- `primary_dx` / `other_dx` 必须匹配 ICD-10-CM 正则 `^[A-Z]\d{2}(?:\.\d{1,4})?$`；
- `primary_op` / `other_op` 匹配 ICD-9-CM-3 `^\d{2}\.\d{1,3}$` 或为空；
- `dict_hash_prefix` 必须是 8 位十六进制小写；
- `other_dx` / `other_op` 各最多 20 条；
- **无**患者姓名 / 身份证 / 联系电话字段（唯一硬红线）。

病案首页库成功响应 → `SubmitResult`：

```json
{
  "case_id": "C001",
  "dict_version": "nhsa_icd10_v2026",
  "submitted_at": "2026-10-18T08:30:01+00:00",
  "http_status": 200,
  "server_msg": "ok"
}
```

## 2. 周报 CSV（changes.csv，utf-8-sig BOM）

`python -m mr_coding_copilot.export --week 2026-W42 --out var/exports/2026-W42.zip` 解出：

```csv
case_id,coder_id,primary_dx_old,primary_dx_new,changed,dict_version,when_iso
C001,coder_001,I25.102,I10,true,nhsa_icd10_v2026,2026-10-13T00:56:00+00:00
C007,coder_002,J18.901,J18.001,true,nhsa_icd10_v2026,2026-10-14T02:15:00+00:00
C012,coder_001,I10,I10,false,nhsa_icd10_v2026,2026-10-14T06:42:00+00:00
```

- `changed` 为小写 `true` / `false`，恒等于 `primary_dx_old != primary_dx_new`；
- 仅统计带 `dict_version` 的改码行（`weekly_summary` 口径），NULL 版本留痕不进 CSV。

## 3. 审计链（audit_log.json，节选）

`AuditLogEntry` 字段：`before` / `after` 为空串表示新增 / 删除，否则须为合法 ICD：

```json
[
  {
    "case_id": "C001",
    "who": "locate",
    "when_iso": "2026-10-12T08:25:00+00:00",
    "before": "",
    "after": "I25.102",
    "reason": "locate.candidates_ready",
    "agent_attribution": "locate"
  },
  {
    "case_id": "C001",
    "who": "coder_001",
    "when_iso": "2026-10-12T08:30:00+00:00",
    "before": "I25.102",
    "after": "I10",
    "reason": "核定主诊断为原发性高血压",
    "agent_attribution": "manual"
  },
  {
    "case_id": "C001",
    "who": "coder_001",
    "when_iso": "2026-10-12T08:33:00+00:00",
    "before": "I10",
    "after": "I25.102",
    "reason": "rollback_to_last_model",
    "agent_attribution": "manual"
  }
]
```

## 4. 结构化日志行（observability，一行一条 JSON）

```json
{"ts":"2026-10-18T08:30:00.123456+00:00","level":"error","event":"HIS 暂时不可用 status=502","case_id":"C001","error_code":"his_unavailable"}
```

7 个统一错误码：`model_unavailable` / `his_field_missing` / `his_unavailable` /
`dict_unavailable` / `mr_page_5xx` / `idempotency_key_conflict` / `assign_no_draft`。
