# 病案首页协同审核工作台

> 编码员每日敲定 30–80 份病案首页：HIS 出院小结进来，4 个 Agent 各显一栏，编码员在第 4 栏敲定，写回病案首页库，留下一条带字典版本号的审计链。

面向中国医院编码员日频审核场景：病案首页的主要诊断 / 主要操作 / 损伤码 / 病理码从自然文本里抽出来，靠字典定位、跨字段核验、最后人工敲定，并可回滚到任一次模型草稿。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 编码员（病案室） | 每日敲定 30–80 份出院病案的首页编码 | 浏览器 4 栏实时显示 analyse / locate / verify / assign 候选，编码员在第 4 栏敲定后一键提交到病案首页库 |
| 质控员（病案室 / 医务科） | 抽查当日编码是否与字典版本一致、改码是否有据 | 按 ISO 周导出 ZIP：改码统计 CSV + 完整审计链 + 字典版本变更说明 |
| 病案室主任 | 周一例会看上周改码情况与字典升级影响 | 周报 ZIP 直接打开 Excel 看「改码统计」表，附完整审计链 JSON |
| 信息系统科 | 接入院内 HIS 出院小结 + 病案首页库 | 单一 OpenAI-compatible 网关 + 三个真实集成面（HIS 读 / 病案首页库 POST / 字典 CMS），凭据全部环境变量 |

> **表格纪律**：本表只写**岗位口语 + 业务时刻 + 可核对产出**；HL7/REST 路径、状态枚举、webhook 参数等放到「命令 / API / 配置说明」。

## 能力要点

- **4 栏实时 UI**：analyse 抽候选诊断短语、locate 字典定位、verify 跨字段规则核验、assign 编码员敲定；4 栏用 SSE 流式推送，编码员边看边改
- **字典版本绑定**：每次提交带字典发文字号 + sha256 前 8 位，3 个月后医保局升级字典，回溯审计仍能定位是哪一版字典出的码
- **可回滚审计链**：编码员改了 3 次码不满意，可一键回到任一次模型草稿，审计链追加 `rollback_to_last_model` 原因
- **真实写病案首页库**：POST 病案首页库时带 Idempotency-Key = `case_id::dict_version`，重复 POST 不重复写；5xx 失败自动回滚到草稿态
- **模型不可达降级**：4 个 OpenAI 凭据任一为空，locate 走本地字典模糊匹配、verify 走规则守门、assign 纯人工，状态不被误推
- **编码自适应取数**：HIS 病程 utf-8 / gbk 双探测；混合编码直接拒绝（不喂乱码给模型），单段超 1MB 截断并写 `his.truncated` 审计
- **可观测性**：全链路一行一条 JSON 结构化日志 + 7 个统一错误码，另有分钟级成功率 / 平均延迟 / 错误计数运行摘要
- **脱敏边界**：全程不写患者姓名 / 身份证 / 联系电话，仅用病案号（C001 等）做关联键

## 快速开始

### 依赖

- Python ≥ 3.11
- pip 或 uv（PEP 621 标准 `pyproject.toml`）

### 安装

```bash
cd mr-coding-copilot
pip install -e .[test]
```

### 配置

把以下 10 个变量写进 `.env`（参考 `.env.example`）：

| 变量名 | 是否必填 | 说明 |
|--------|----------|------|
| `HIS_NOTE_API_URL` | 必填 | HIS 出院小结 / 病程拉取地址 |
| `HIS_NOTE_API_KEY` | 必填 | HIS Bearer Token |
| `HIS_NOTE_API_TIMEOUT` | 选填 | 默认 30 秒 |
| `MR_PAGE_API_URL` | 必填 | 病案首页库 POST 提交地址 |
| `MR_PAGE_API_TOKEN` | 必填 | 病案首页库 Bearer Token |
| `CMS_FETCH_URL` | 选填 | 医保版 ICD 字典抓取地址，留空走脱敏 fixture |
| `DICT_VERSION_DIR` | 选填 | 默认 `./var/dict` |
| `OPENAI_BASE_URL` | 选填 | OpenAI-compatible 服务地址，留空走降级 |
| `OPENAI_API_KEY` | 选填 | 留空走降级 |
| `OPENAI_MODEL` | 选填 | 默认 `gpt-4o-mini` |
| `OPENAI_TIMEOUT` | 选填 | 默认 30 秒 |

### 启动与首屏（浏览器优先）

本产品以常驻 Web 工作台交付，日常操作全在浏览器完成，CLI 仅作运维与排障通道。

```bash
# 1) 抓字典到本地（留空走脱敏 fixture）
python -m mr_coding_copilot.bootstrap_dict

# 2) 启动常驻服务
uvicorn mr_coding_copilot.app:app --port 8080
```

然后浏览器打开 **`http://127.0.0.1:8080/cases/`**：

1. 顶部状态栏显示当前字典版本号 + sha256 前 8 位 + 抓取时间；
2. 在「导入病案号」框输入 `C001` 回车，进入 4 栏审核页；
3. 页面自动跑 analyse → locate → verify，第 1~3 栏依次亮起
   （候选诊断短语 / 字典候选 ICD / 跨字段核验）；
4. 点第 2 栏候选把主诊断带到第 4 栏 → 核对 / 改码 → 点「提交到病案首页」落库；
5. 改错了点「回滚」一键回到最近一次模型草稿，全程审计链自动追加。

### 命令行验证

```bash
# 跑端到端测试（HIS 读 → 4 Agent → 编码员改码 → 病案首页库落库）
pytest tests/e2e/test_full_workflow.py -q

# 导出周报 ZIP（改码统计 CSV + 审计 JSON + 字典变更说明）
python -m mr_coding_copilot.export --week 2026-W42 --out var/exports/2026-W42.zip

# 一键演示：抓字典 + 起服务 + 端到端 + 周报 + 关闭
bash demo.sh
```

### 主命令速查

```bash
python -m mr_coding_copilot.bootstrap_dict      # 抓医保版 ICD 字典到 DICT_VERSION_DIR
uvicorn mr_coding_copilot.app:app --port 8080    # 启动病案首页协同审核工作台
pytest tests/e2e/test_full_workflow.py -q        # 端到端验证：HIS → 4 Agent → 编码员 → 病案首页库
python -m mr_coding_copilot.export --week 2026-W42 --out var/exports/2026-W42.zip   # 周一例会导出 ZIP
bash demo.sh                                    # 一键演示：启动 + 验证 + 周报 + 关闭
```

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `HIS_NOTE_API_URL` | （必填） | HIS 出院小结 / 病程拉取基础地址 |
| `HIS_NOTE_API_KEY` | （必填） | HIS Bearer Token，从环境变量读 |
| `HIS_NOTE_API_TIMEOUT` | 30 | HIS 拉取超时（秒） |
| `MR_PAGE_API_URL` | （必填） | 病案首页库 POST 基础地址 |
| `MR_PAGE_API_TOKEN` | （必填） | 病案首页库 Bearer Token，从环境变量读 |
| `CMS_FETCH_URL` | （选填） | 医保版 ICD 字典抓取地址，留空走脱敏 fixture |
| `DICT_VERSION_DIR` | `./var/dict` | 字典落盘目录 |
| `OPENAI_BASE_URL` | （选填） | OpenAI-compatible 服务地址，留空走降级 |
| `OPENAI_API_KEY` | （选填） | 留空走降级 |
| `OPENAI_MODEL` | `gpt-4o-mini` | 模型名 |
| `OPENAI_TIMEOUT` | 30 | 模型调用超时（秒） |
| `DB_PATH` | `./var/audit.db` | AuditLog SQLite 路径 |

### CLI 子命令 / 接口端点

| 命令或路径 | 用途 | 关键参数 |
|------------|------|----------|
| `python -m mr_coding_copilot.bootstrap_dict` | 抓字典到本地 | `--url <CMS 抓取地址>`（可选，默认读环境变量） |
| `python -m mr_coding_copilot.export` | 周一例会周报导出 | `--week <ISO 周>` `--out <ZIP 路径>` |
| `GET /cases` | 病案号列表页 | 无 |
| `GET /cases/{case_id}` | 单病案 4 栏审核页 | `case_id` |
| `GET /events/{case_id}` | SSE 订阅，4 栏事件推送 | `case_id` |
| `POST /api/analyse` | 启动 analyse Agent | `{case_id}` |
| `POST /api/locate` | 启动 locate Agent | `{case_id, dict_version}` |
| `POST /api/verify` | 启动 verify Agent | `{case_id}` |
| `POST /api/assign` | 编码员改码触发审计 | `{case_id, before, after, who, reason}` |
| `POST /api/submit` | POST 病案首页库 | `{case_id, primary_dx, ...24 字段, dict_version, dict_hash_prefix}` |
| `POST /api/rollback` | 一键回滚到模型草稿 | `{case_id, who}` |

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| OPENAI 4 变量全空 | `ModelGateway.available() == False` | locate 走 `DictClient.search()` 本地模糊匹配；verify 走规则守门；assign 纯人工；状态不被误推 |
| HIS 5xx | `HisUnavailableError` | UI 第 1 栏显示「HIS 不可达，请稍后重试」，不调 submit_mr_page |
| HIS 缺字段 | `HisFieldError(missing=[...])` | 422 + missing 字段名清单，UI 第 1 栏红字提示 |
| 字典不可达 | `list_versions()` 返回空 | UI 第 2 栏显示「请先运行 `python -m mr_coding_copilot.bootstrap_dict`」 |
| 病案首页库 5xx | `MrPageSubmitError(status_code, body_preview)` | 500 + 自动回滚到草稿态，UI 弹 toast 显示后端报错前 500 字 |
| 重复 POST 提交 | Idempotency-Key 头一致 | 服务端 200 + 不重复写，客户端缓存命中不重发 HTTP |
| 编码员改码 3 次想回滚 | 一键回滚到模型草稿 | 审计链追加 `reason=rollback_to_last_model`，UI 第 4 栏 primary_dx 更新到最后模型草稿 |

### 对接现有系统

凭据全部从环境变量读取，代码 / 日志 / 异常都不出现凭据值。完整请求 / 响应 / 错误映射规范见
[`docs/integration.md`](docs/integration.md)：

| 外部系统 | 方向 | 端点（基址来自环境变量） | 凭据位 |
|----------|------|--------------------------|--------|
| HIS 出院小结 / 病程 | 入站只读 | `GET {HIS_NOTE_API_URL}/api/his/cases/{case_id}/note`（utf-8/gbk 自适应） | `HIS_NOTE_API_KEY` |
| 国家医保版 ICD 字典 | 入站 + 哈希落库 | `GET {CMS_FETCH_URL}`（ZIP）→ `{DICT_VERSION_DIR}/{版本号}_{sha256前8}.json` | 留空走脱敏 fixture |
| 病案首页库 | 出站 POST 写 | `POST {MR_PAGE_API_URL}/{case_id}/submit` + `Idempotency-Key: {case_id}::{dict_version}` | `MR_PAGE_API_TOKEN` |
| OpenAI-compatible 网关 | 出站（选填） | `POST {OPENAI_BASE_URL}/chat/completions`（`response_format=json_object`） | `OPENAI_API_KEY` |

## 典型场景

### 场景 1：编码员日频编码（C001 ~ C050）

1. 打开 `http://127.0.0.1:8080/cases/C001`，4 栏亮起（SSE 流式推送 analyse_done → locate_done → verify_done）
2. 第 1 栏：候选诊断短语（8-32 字，与诊断相关）
3. 第 2 栏：字典候选 ICD（带 confidence 0-1 + 字典版本号 + 哈希前 8 位）
4. 第 3 栏：跨字段规则核验（5 条规则：主要诊断唯一 / 主要操作唯一 / 手术与诊断一致性 / 损伤中毒码仅外伤 / 病理诊断码仅肿瘤）
5. 编码员在第 4 栏敲定 `primary_dx`，填工号 + 改码理由
6. 点「提交到病案首页」按钮：POST 病案首页库 + Idempotency-Key + 审计链追加一行
7. 2 秒后自动跳到 C002

```bash
# 启动 + 跑通
uvicorn mr_coding_copilot.app:app --port 8080 &
sleep 2
curl -s http://127.0.0.1:8080/cases/C001 -o /tmp/C001.html
grep -q 'col_analyse' /tmp/C001.html && grep -q 'col_locate' /tmp/C001.html
```

### 场景 2：质控员周抽审

1. 周五下班前，质控员从审计日志中查询本周所有 `agent_attribution='manual'` 的改码
2. 对照字典版本号，验证改码依据是否充分
3. 发现可疑改码 → 调 AuditLog 查完整 before / after / reason
4. 必要时打回编码员重审

```bash
# 按 ISO 周导出周报
python -m mr_coding_copilot.export --week 2026-W42 --out var/exports/2026-W42.zip
unzip -l var/exports/2026-W42.zip   # 应含 changes.csv + audit_log.json + dict_changelog.json
```

### 场景 3：病案室主任周一例会

1. 周一上午 8:00，病案室主任打开上周周报 ZIP
2. `changes.csv` 用 Excel 打开（utf-8-sig BOM），看上周改码统计：编码员 + 旧码 + 新码 + 是否改动 + 字典版本 + 时间
3. `audit_log.json` 看完整审计链（含模型草稿 + 编码员敲定 + 回滚记录）
4. `dict_changelog.json` 看上周是否升级过字典版本
5. 例会上讨论：上周改码次数最多的编码员 / 触发最多的规则 / 是否需要 ICD 培训

```bash
# 解压周报
cd var/exports && unzip 2026-W42.zip
head -10 changes.csv   # 应含表头 + 至少 1 行改码记录
```

## 输出样例

> 完整且与 `schemas.py` 逐字段对齐的样例见 [`docs/examples.md`](docs/examples.md)；
> 此处只放速览片段。所有样例均为脱敏产物，不含患者姓名 / 身份证 / 联系电话。

### 病案首页库 POST（节选）

```http
POST /api/cases/C001/submit HTTP/1.1
Authorization: Bearer <MR_PAGE_API_TOKEN>
Idempotency-Key: C001::nhsa_icd10_v2026

{"case_id": "C001", "primary_dx": "I10", "other_dx": ["E11.9", "J18.9"],
 "primary_op": "00.66", "dict_version": "nhsa_icd10_v2026",
 "dict_hash_prefix": "9903f819", "coder_id": "coder_001", "...": "共 24 字段"}
```

### 周报 changes.csv（节选）

```csv
case_id,coder_id,primary_dx_old,primary_dx_new,changed,dict_version,when_iso
C001,coder_001,I25.102,I10,true,nhsa_icd10_v2026,2026-10-13T00:56:00+00:00
C012,coder_001,I10,I10,false,nhsa_icd10_v2026,2026-10-14T06:42:00+00:00
```

### 审计链 audit_log.json（节选）

```json
[{"case_id": "C001", "who": "coder_001", "before": "I25.102", "after": "I10",
  "reason": "核定主诊断为原发性高血压", "agent_attribution": "manual"},
 {"case_id": "C001", "who": "coder_001", "before": "I10", "after": "I25.102",
  "reason": "rollback_to_last_model", "agent_attribution": "manual"}]
```

## 概念 / 实测对照

### 视觉目标

参见 `docs/concepts/visual-target-card.md`：起始态（空 4 栏 + 顶部输入框）、首个可用瞬间（4 栏亮起 + 字典版本号/哈希/抓取时间 + 改码审计链追加）、成形态（提交后 200 + 右上角 POST 状态码 + 2 秒切下一份病案）。

### 实测证据

`docs/screenshots/` 为真实运行截图，由 `python scripts/capture_screenshots.py` 启动完整服务
（真实 mock HIS / 模型 / 病案首页库 + 脱敏字典）后用无头浏览器经 CDP 采集，非设计稿：

![起始态：病案号列表 + 顶部字典状态栏](docs/screenshots/01_initial.png)

![首个可用瞬间：4 栏亮起（候选短语 / 字典候选 ICD / 跨字段核验 / 敲定区）](docs/screenshots/02_ready.png)

![成形态：提交后右上角「已提交 HTTP 200」徽标 + 审计链](docs/screenshots/03_submitted.png)

![审计链特写：who / when / before→after / reason（改码红字）](docs/screenshots/04_audit_chain.png)

![周报 ZIP 解压：改码统计 CSV + 审计 JSON + 字典变更说明](docs/screenshots/05_weekly_zip.png)

> **诚实标注**：左/上为视觉目标（`docs/concepts/`），右/下为真实实测（`docs/screenshots/`）。目标与实现在视觉上**必然有差距**，写清差在哪，**不声称两者完全一致**，也**不**生成「事后效果图」抹平差距。

## 架构与数据流

```
┌─────────────┐    GET /cases/C001/note     ┌─────────────┐
│  HIS 系统   │ ──────────────────────────> │ his_client  │
│ (出院小结)  │   utf-8 / gbk 双编码        │ (Bearer)    │
└─────────────┘                             └──────┬──────┘
                                                    │ 4 段文本
                                                    ▼
                                          ┌─────────────────┐
                                          │   AnalyseAgent   │ ──> col_analyse
                                          │   (抽诊断短语)   │     SSE 推送
                                          └────────┬────────┘
                                                   │ ≥3 短语
                                                   ▼
                                          ┌─────────────────┐
                                          │   LocateAgent    │ ──> col_locate
                                          │   (字典定位)     │     SSE 推送
                                          └────────┬────────┘
                                                   │ ≥3 ICD 候选
                                                   ▼
┌─────────────┐    字典版本/哈希                ┌─────────────────┐
│ 医保版 ICD  │ <───── bootstrap_dict ──────── │   DictClient    │
│   字典 CMS  │      sha256 前 8 位            │  (本地缓存)     │
└─────────────┘                                └────────┬────────┘
                                                        │ 字典条目
                                                        ▼
                                          ┌─────────────────┐
                                          │   VerifyAgent    │ ──> col_verify
                                          │  (跨字段规则)    │     SSE 推送
                                          └────────┬────────┘
                                                   │ 规则核验结果
                                                   ▼
┌─────────────┐    编码员敲定+工号+理由         ┌─────────────────┐
│ 编码员浏览器│ ────────────────────────────> │   AssignAgent   │ ──> col_assign
│  (4 栏 UI)  │    POST /api/assign           │  (写审计)       │     SSE 推送
└─────────────┘                                └────────┬────────┘
                                                        │ AuditLog 写入
                                                        ▼
┌─────────────┐    POST /submit                 ┌─────────────────┐
│ 病案首页库  │ <────────────────────────────  │ MrPageClient    │
│ (病案室)    │   Idempotency-Key              │ (POST 写)       │
└─────────────┘                                └─────────────────┘
```

### 关键不变量

- **字典版本绑定**：每次提交带字典发文字号 + sha256 前 8 位，3 个月后医保局升级字典，回溯审计仍能定位是哪一版字典出的码
- **Idempotency-Key 防重**：病案首页库 POST 带 `Idempotency-Key = case_id::dict_version`，重复 POST 不重复写
- **失败不静默改数据**：HIS 5xx / 字典不可达 / 病案首页库 5xx 时，业务状态停在草稿态，不写入、不回滚、不静默
- **模型不可达降级**：4 个 OPENAI 变量任一为空时，locate 走本地字典模糊匹配、verify 走规则守门、assign 纯人工，状态不被误推
- **人工确认门**：最终码必须由编码员在第 4 栏敲定，模型输出仅作候选，不自动写入病案首页库
- **脱敏边界**：全程不写患者姓名 / 身份证 / 联系电话，仅用病案号（C001 等）做关联键
- **审计可回滚**：编码员改了 3 次码不满意，可一键回到任一次模型草稿，审计链追加 `rollback_to_last_model` 原因

## 安全与合规边界

- **不写患者姓名 / 身份证 / 联系电话**：病案首页 schema 24 字段不包含 PII；HIS 出院小结中的姓名 / 身份证字段**仅作为入站只读上下文**，不写入 AuditLog / 病案首页库 / 周报
- **不自动签名或代签**：编码员敲定须在浏览器手动操作 + 填工号 + 填改码理由；模型输出仅作候选，最终码永远由编码员确认
- **不输出诊断或治疗建议**：analyse Agent 仅抽取「诊断短语」（与诊断相关的 8-32 字文本片段），不输出「建议诊断 / 建议治疗」
- **凭据全部环境变量**：HIS Token / 病案首页库 Token / OpenAI Key 全部从环境变量读取，不写入代码 / 配置文件 / 审计链

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 项目依赖可装 | `pip install -e .[test]` | 安装成功，输出 `Successfully installed mr-coding-copilot-0.1.0` |
| 抓字典成功 | `python -m mr_coding_copilot.bootstrap_dict` | `DICT_VERSION_DIR/nhsa_icd10_v2026_*.json` 落盘 ≥ 1 文件 |
| 启动服务 | `uvicorn mr_coding_copilot.app:app --port 8080 &` | `/docs` 返回 200 |
| 4 栏 HTML | `curl -s http://127.0.0.1:8080/cases/C001` | 含 `col_analyse` / `col_locate` / `col_verify` / `col_assign` |
| SSE 流式推送 | `curl -N http://127.0.0.1:8080/events/C001` | 收到 `data: {json}\n\n` 流式事件 |
| 端到端 | `pytest tests/e2e/test_full_workflow.py -q` | 全绿，4 个测试通过 |
| 周报导出 | `python -m mr_coding_copilot.export --week 2026-W42 --out /tmp/W42.zip` | ZIP 含 `changes.csv` + `audit_log.json` + `dict_changelog.json` |
| 失败路径 | `pytest tests/e2e/test_failure_paths.py -q` | 全绿，5 类失败场景断言业务状态不被误推 |
| 单元测试 | `pytest tests/unit/ -q` | 全绿，schema / audit / model_gateway / agents 全覆盖 |
| 覆盖率 | `pytest --cov=mr_coding_copilot --cov-report=term` | 整体 ≥ 70%，核心模块（agents / model_gateway / audit_log）≥ 80% |
| 真实截图 | `ls docs/screenshots/` | ≥ 4 张 PNG，每张 ≥ 50KB |
| 字典哈希绑定 | `pytest tests/integration/test_dict_version_binding.py -q` | 全绿：状态栏版本 == 落库 dict_version |
| Idempotency-Key | `pytest tests/integration/test_idempotency.py -q` | 全绿：客户端缓存 + 服务端去重 + 断点续跑 |
| 回滚到模型草稿 | `pytest tests/integration/test_rollback.py -q` | 全绿：有草稿 200 / 无草稿 409 / 审计链追加 |
| 编码探测 | `pytest tests/unit/test_encoding_probe.py -q` | 全绿：utf-8/gbk/混合拒绝/超长截断 |
| 可观测性 | `pytest tests/unit/test_observability.py -q` | 全绿：JSON 行 / 7 错误码 / 分钟运行摘要 |

## 项目结构

```
mr-coding-copilot/
├── docs/
│   ├── concepts/                  # 视觉目标（结构化视觉目标卡）
│   │   └── visual-target-card.md
│   └── screenshots/               # 实测截图（真实运行截图，禁止概念图冒充）
├── scripts/
│   ├── bootstrap_dict.py          # 抓字典 CLI 入口包装
│   └── capture_screenshots.py     # 真实运行截图采集（无头浏览器经 CDP）
├── tools/
│   ├── gen_case_fixtures.py       # 生成脱敏病案首页 / 病程样例
│   └── gen_dict_fixture.py        # 生成 200 条 ICD-10-CM 字典替身
├── src/
│   └── mr_coding_copilot/
│       ├── __init__.py
│       ├── app.py                 # FastAPI 入口 + lifespan + 全局异常处理
│       ├── config.py              # 10 凭据位从环境变量读
│       ├── schemas.py             # Pydantic v2 强约束（CaseNote / CandidateICD / AuditLogEntry / MRPage）
│       ├── model_gateway.py       # 单一 OpenAI-compatible 网关 + 降级
│       ├── sse/                   # SSE broker（内存 pub/sub）
│       ├── agents/                # 4 Agent：analyse / locate / verify / assign
│       ├── integrations/          # HIS / Dict / MR_PAGE / AuditLog 客户端
│       ├── ui/                    # FastAPI 路由 + Jinja2 模板 + 静态资源
│       ├── observability.py       # 结构化日志 + 错误码 + 运行摘要
│       ├── export.py              # 周一例会周报导出 ZIP
│       └── bootstrap_dict.py      # 抓字典 CLI 入口
├── tests/
│   ├── conftest.py                # 全局 fixtures
│   ├── fixtures/                  # 脱敏样例（50 病案 + 100 病程 + 1 字典）
│   ├── unit/                      # schema / agents / audit / observability 单元测试
│   ├── integration/               # clients / routes / UI 集成测试
│   └── e2e/                       # 端到端：HIS → 4 Agent → 编码员 → 病案首页库
├── LICENSE                        # MIT
├── README.md                      # 中文产品说明（本文件）
├── pyproject.toml                 # PEP 621 依赖声明
├── .python-version                # 3.10+
├── .env.example                   # 10 凭据位占位（禁真值）
├── .gitignore
├── qrcode.jpg                     # 公众号二维码
└── demo.sh                        # 一键演示脚本
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)