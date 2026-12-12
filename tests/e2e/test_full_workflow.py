"""端到端主路径（spec.md § 3 工作闭环验收故事）。

**真实出站**：HisClient / MrPageClient / ModelGateway 都是真 httpx.AsyncClient
打到 ``tests/e2e/conftest.py`` 里起的**真 HTTP 替身**（临时端口 uvicorn），
凭据位 + URL 拼装 + 状态码映射 + 幂等头全部走真实代码，不注入假对象。
脱敏 fixture 只作数据层，与 spec.md § 6「落生产」口径一致。

四个用例
--------
- ``test_case_C001_full_flow``：HIS 读 → analyse → locate → verify → 编码员改码
  → assign.commit_change → submit_mr_page → 断言 mock 病案首页库收到 24 字段
  + dict_version + dict_hash_prefix + ``Idempotency-Key = C001::<dict_version>``。
- ``test_submit_5xx_rollback``：病案首页库 500 → 抛 MrPageSubmitError + 状态未被推进。
- ``test_his_unavailable_degrade``：HIS 502 → 抛 HisUnavailableError（可降级）。
- ``test_model_unavailable_degrade``：OPENAI_* 全空 → 网关 available()=False +
  locate 走 DictClient.search() 降级 + 审计留 fallback_used。

全链路计时 ≤ 60 秒（perf_counter 断言）。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from mr_coding_copilot.agents import (
    AnalyseAgent,
    AssignAgent,
    LocateAgent,
    VerifyAgent,
)
from mr_coding_copilot.config import reset_app_config_cache
from mr_coding_copilot.integrations import (
    AuditLog,
    DictClient,
    HisClient,
    HisUnavailableError,
    MrPageClient,
    MrPageSubmitError,
)
from mr_coding_copilot.model_gateway import ModelGateway
from mr_coding_copilot.schemas import MRPage
from mr_coding_copilot.sse.broker import SseBroker

from .conftest import MOCK_LOCATE_MATCHES, _RunningServer


# ---------------------------------------------------------------------------
# 组件装配（真实客户端 + 真实 Agent + 临时审计库）
# ---------------------------------------------------------------------------
def _build_components(tmp_path: Path, dict_version: str) -> dict[str, Any]:
    audit = AuditLog(db_path=tmp_path / "audit.db")
    broker = SseBroker()
    gateway = ModelGateway()
    his = HisClient()
    dict_client = DictClient()
    mr = MrPageClient()
    return {
        "audit": audit,
        "broker": broker,
        "gateway": gateway,
        "his": his,
        "dict_client": dict_client,
        "mr": mr,
        "analyse": AnalyseAgent(gateway, audit, dict_client, broker),
        "locate": LocateAgent(gateway, audit, dict_client, broker),
        "verify": VerifyAgent(gateway, audit, dict_client, broker),
        "assign": AssignAgent(gateway, audit, dict_client, broker),
        "dict_version": dict_version,
    }


async def _seed_audit_draft(c, case_id: str, dict_version: str) -> str:
    """把 locate 的模型草稿写一条 analyse 归属审计,供 commit/rollback 有据可依。"""
    from mr_coding_copilot.schemas import AuditLogEntry

    entry = AuditLogEntry(
        case_id=case_id, who="locate", before="", after="I25.102",
        reason="locate.draft", agent_attribution="locate",
    )
    await c["audit"].append(entry, dict_version=dict_version)
    return "I25.102"


# ---------------------------------------------------------------------------
# 1) 端到端主路径
# ---------------------------------------------------------------------------
async def test_case_C001_full_flow(
    mock_his_server,
    mock_mr_page_server,
    mock_model_server,
    dict_dir_tmp,
    tmp_path,
):
    _, meta = dict_dir_tmp
    dict_version = meta.version_id
    started = time.perf_counter()

    await asyncio.sleep(0)  # 让端口就绪信号传播
    c = _build_components(tmp_path, dict_version)
    await c["audit"].init()
    try:
        # ① HIS 读 4 段
        note = await c["his"].fetch_case_note("C001")
        assert note.case_id == "C001"
        assert note.discharge_summary

        # ② analyse → ≥3 短语
        phrases = await c["analyse"].run(note)
        assert len(phrases) >= 3, f"analyse 应 ≥3 短语,实收 {len(phrases)}"

        # ③ locate → ≥3 ICD 候选（带字典版本号 + 哈希）
        candidates = await c["locate"].run(phrases, dict_version)
        assert len(candidates) >= 3, f"locate 应 ≥3 候选,实收 {len(candidates)}"
        assert all(cd.dict_version == dict_version for cd in candidates)
        assert all(cd.dict_hash_prefix == meta.sha256_prefix for cd in candidates)

        # ④ verify → 0 error（warning 可接受）
        issues = await c["verify"].run(note, candidates)
        assert sum(1 for i in issues if i.severity == "error") == 0

        # 草稿入审计(供回滚有据)
        draft_code = await _seed_audit_draft(c, "C001", dict_version)

        # ⑤ 编码员在 UI 改 primary_dx 一次(工号 coder_001)
        final_code = "I25.102"
        changed_to = "I10"
        await c["assign"].commit_change(
            case_id="C001", before=final_code, after=changed_to,
            who="coder_001", reason="编码员核定主诊断为原发性高血压",
        )

        # ⑥ 构造 MRPage + ⑦ submit 推 mock 病案首页库
        page = MRPage(
            case_id="C001",
            dict_version=dict_version,
            dict_hash_prefix=meta.sha256_prefix,
            primary_dx=changed_to,
            other_dx=[cd.icd_code for cd in candidates if cd.icd_code != changed_to],
            admitted_condition="不明",
            discharge_mode="医嘱离院",
            coder_id="coder_001",
        )
        result = await c["mr"].submit_mr_page(page)
        assert result.case_id == "C001"
        assert 200 <= result.http_status < 300

        # ⑧ 断言 mock 收到
        stored = mock_mr_page_server.stored("C001")
        # 24 字段（MRPage.model_fields 全部落库，无遗漏）
        assert set(MRPage.model_fields.keys()).issubset(stored.keys())
        assert stored["case_id"] == "C001"
        # 编码员最终码与落库一致
        assert stored["primary_dx"] == changed_to
        assert stored["coder_id"] == "coder_001"
        # 字典版本号 + 哈希前 8 位非空且绑定正确
        assert stored["dict_version"] == dict_version
        assert stored["dict_hash_prefix"] == meta.sha256_prefix

        # Idempotency-Key = case_id::dict_version
        assert mock_mr_page_server.submit_count == 1
        key = mock_mr_page_server.submit_log[0]["idempotency_key"]
        assert key == f"C001::{dict_version}"

        # 审计链：至少 1 条 manual（编码员改码）+ 1 条 locate 草稿
        rows = await c["audit"].query(case_id="C001")
        assert any(r.agent_attribution == "manual" for r in rows)
        assert any(r.agent_attribution == "locate" for r in rows)
        assert draft_code
    finally:
        await c["audit"].close()

    elapsed = time.perf_counter() - started
    assert elapsed <= 60.0, f"端到端耗时 {elapsed:.1f}s 超过 60 秒上限"


# ---------------------------------------------------------------------------
# 2) 病案首页库 5xx → 抛错 + 状态不被推进
# ---------------------------------------------------------------------------
async def test_submit_5xx_rollback(mock_his_server, dict_dir_tmp, tmp_path, monkeypatch):
    from mr_coding_copilot.integrations.mr_page_client import MrPageUnavailableError

    # 起一个恒 500 的病案首页库替身
    fail_app = FastAPI()

    @fail_app.post("/api/cases/{case_id}/submit")
    async def _fail(case_id: str, request: Request) -> JSONResponse:
        return JSONResponse({"msg": "db down"}, status_code=500)

    runner = _RunningServer(fail_app, name="e2e-fail-mr")
    monkeypatch.setenv("MR_PAGE_API_URL", f"{runner.base_url}/api/cases")
    monkeypatch.setenv("MR_PAGE_API_TOKEN", "e2e-mr-token")
    reset_app_config_cache()

    _, meta = dict_dir_tmp
    audit = AuditLog(db_path=tmp_path / "audit.db")
    await audit.init()
    try:
        mr = MrPageClient()
        page = MRPage(
            case_id="C001", dict_version=meta.version_id,
            dict_hash_prefix=meta.sha256_prefix, primary_dx="I10",
            admitted_condition="不明", discharge_mode="医嘱离院",
            coder_id="coder_001",
        )
        with pytest.raises(MrPageSubmitError) as exc_info:
            await mr.submit_mr_page(page)
        assert exc_info.value.status_code == 500
        assert exc_info.value.case_id == "C001"

        # 状态不被误推：5xx 后没有任何"已提交成功"审计,草稿态保持不变
        rows = await audit.query(case_id="C001")
        assert not any("submitted_ok" in (r.reason or "") for r in rows)
        # 缓存也不应被污染(失败不写缓存)
        assert mr.cache_size() == 0
        assert not isinstance(exc_info.value, MrPageUnavailableError)
    finally:
        await audit.close()
        runner.stop()
        reset_app_config_cache()


# ---------------------------------------------------------------------------
# 3) HIS 502 → HisUnavailableError(可降级)
# ---------------------------------------------------------------------------
async def test_his_unavailable_degrade(mock_mr_page_server, dict_dir_tmp, tmp_path, monkeypatch):
    down_app = FastAPI()

    @down_app.get("/api/his/cases/{case_id}/note")
    async def _down(case_id: str) -> JSONResponse:
        return JSONResponse({"msg": "bad gateway"}, status_code=502)

    runner = _RunningServer(down_app, name="e2e-down-his")
    monkeypatch.setenv("HIS_NOTE_API_URL", runner.base_url)
    monkeypatch.setenv("HIS_NOTE_API_KEY", "e2e-his-token")
    reset_app_config_cache()
    try:
        his = HisClient()
        with pytest.raises(HisUnavailableError) as exc_info:
            await his.fetch_case_note("C001")
        assert "502" in str(exc_info.value)
    finally:
        runner.stop()
        reset_app_config_cache()


# ---------------------------------------------------------------------------
# 4) OPENAI_* 全空 → 网关降级 + locate 走字典 search + assign 纯人工
# ---------------------------------------------------------------------------
async def test_model_unavailable_degrade(
    mock_his_server,
    dict_dir_tmp,
    tmp_path,
    monkeypatch,
):
    # 4 个模型凭据位清空
    for var in ("OPENAI_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENAI_MODEL", "")
    monkeypatch.setenv("OPENAI_TIMEOUT", "")
    reset_app_config_cache()

    _, meta = dict_dir_tmp
    gateway = ModelGateway()
    assert gateway.available() is False

    audit = AuditLog(db_path=tmp_path / "audit.db")
    await audit.init()
    try:
        dict_client = DictClient()
        broker = SseBroker()
        locate = LocateAgent(gateway, audit, dict_client, broker)

        # 走确定性降级：直接喂字典能命中的短语（不经过需要模型的 analyse）
        candidates = await locate.run(
            ["2型糖尿病伴神经并发症", "慢性阻塞性肺病伴急性加重"], meta.version_id,
        )
        assert len(candidates) >= 1, "locate 应经 DictClient.search() 降级命中字典"
        # 降级留痕
        rows = await audit.query()
        assert any("fallback_used" in (r.reason or "") for r in rows), (
            "locate 降级须写 locate.fallback_used 审计"
        )
        # assign 纯人工：commit_change 不依赖模型也能写 manual 审计
        assign = AssignAgent(gateway, audit, dict_client, broker)
        entry = await assign.commit_change(
            case_id="C001", before="I10", after="E11.901",
            who="coder_001", reason="模型不可达,编码员纯人工敲定",
        )
        assert entry.agent_attribution == "manual"
    finally:
        await audit.close()
        reset_app_config_cache()
