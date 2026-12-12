# 对接现有系统（正式接口规范）

本工作台对接 **3 个真实外部接口 + 1 个模型网关**，凭据**全部从环境变量读取**，
代码 / 日志 / 异常里都不出现凭据值。下列路径口径与各客户端实现逐字一致。

脱敏样例只出现在 `tests/fixtures/`；正式接口规范在 `src/mr_coding_copilot/integrations/`。

## 1. HIS 出院小结 / 病程（入站只读）

- 客户端：`integrations/his_client.py` → `HisClient`
- 请求：`GET {HIS_NOTE_API_URL}/api/his/cases/{case_id}/note`
  - `Authorization: Bearer {HIS_NOTE_API_KEY}`
- 响应 2xx：UTF-8 优先、失败回退 GBK（兼容老 HIS）；解析为 4 段文本
  `discharge_summary` / `progress_note` / `surgery_note` / `exam_findings` + `case_id`
- 失败映射：

  | HTTP | 异常 | 处理 |
  |------|------|------|
  | 401 / 403 | `HisUnauthorizedError` | 提示编码员联系信息科，绝不静默重试 |
  | 422 | `HisFieldError(missing=[...])` | 缺字段清单回传 UI 红字提示 |
  | 429 / 5xx / 超时 | `HisUnavailableError` | 可重试或走降级 |
  | 2xx 零字节 | `HisFieldError(missing=['all'])` | 四段全缺，等价缺字段 |
  | 混合编码 | `HisEncodingError` | 拒绝把乱码喂给模型 |
  | 单段 > 1MB | 截断 + `AuditLog(reason='his.truncated')` | 不报错，保留前 1MB |

## 2. 国家医保版 ICD 字典（入站 + 哈希落库）

- 客户端：`integrations/dict_client.py` → `DictClient`
- 请求：`GET {CMS_FETCH_URL}`（直接返回 ZIP）
  - ZIP 内取第一个 `*.json` 成员解析
- 落盘：`{DICT_VERSION_DIR}/{version_id}_{sha256前8}.json`
  - `version_id` 取 JSON 顶层 `version` / `发文字号`；`sha256前8` 为落盘内容哈希前 8 位
  - 展示三元组：**版本号 + 哈希前 8 位 + 抓取时间（UTC ISO8601）**
- `CMS_FETCH_URL` 留空 → 用 `tests/fixtures/dict/nhsa_icd10_v2026.json` 本地脱敏替身
- 检索：`DictClient.search(短语, version_id)` 对 `icd_name` 做子串匹配，按 `icd_code` 升序去重

## 3. 病案首页库（出站 POST 写 + 幂等）

- 客户端：`integrations/mr_page_client.py` → `MrPageClient`
- 请求：`POST {MR_PAGE_API_URL}/{case_id}/submit`
  - `Authorization: Bearer {MR_PAGE_API_TOKEN}`
  - `Idempotency-Key: {case_id}::{dict_version}`（双冒号）
  - 请求体：24 字段 MRPage（含 `dict_version` + `dict_hash_prefix`）
  - 注：`MR_PAGE_API_URL` 约定已含 `/api/cases` 前缀，客户端只补 `/{case_id}/submit`
- 响应：2xx → `SubmitResult`；401/403 → `MrPageUnauthorizedError`；
  4xx → `MrPageSubmitError`（含上游状态码 + 前 500 字预览，不回显完整响应体）；
  5xx / 超时 → `MrPageSubmitError` / `MrPageUnavailableError`
- 幂等双保险：客户端 `(case_id, dict_version) → SubmitResult` 内存缓存（失败不缓存）；
  服务端按 `Idempotency-Key` 去重，重复 POST 返回 200 不重复写

## 4. OpenAI-compatible 模型网关（选填，单协议）

- 网关：`model_gateway.py` → `ModelGateway`（业务层只调它，不直连厂商 SDK）
- 请求：`POST {OPENAI_BASE_URL}/chat/completions`
  - `Authorization: Bearer {OPENAI_API_KEY}`
  - `{"model": {OPENAI_MODEL}, "messages": [...], "response_format": {"type": "json_object"}}`
- `OPENAI_BASE_URL` / `OPENAI_API_KEY` 任一为空 → `available()=False`，调用方走确定性降级
- 超时 `{OPENAI_TIMEOUT}`（默认 30s）；不可达 / 超时 / 不可解析显式抛异常，不静默返回空
- 每次成功调用写一条 `model_gateway` 归属审计（token 用量落 reason）
