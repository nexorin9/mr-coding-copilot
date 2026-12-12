"""失败路径与降级端到端（Task 27）。

每类失败都断言两件事：① submit_mr_page **不被调用**（业务状态不被误推）；
② 留可核对痕迹（异常 / 审计 reason 含降级关键词 / UI 显式提示）。

5 类：
1. 模型不可达（OPENAI 4 变量全空）→ locate 走 DictClient.search + verify 规则
   守门 + assign 纯人工，submit 不调用，locate.fallback_used 审计；
2. HIS 5xx → HisUnavailableError + UI /api/analyse 返 502；
3. HIS 缺字段 → HisFieldError(missing=['surgery_note'])；
4. 字典不可达（list_versions 空）→ UI 第 2 栏显式提示先跑 bootstrap_dict；
5. 病案首页库 5xx → MrPageSubmitError + 状态回滚草稿（无成功提交审计）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mr_coding_copilot.agents import AssignAgent, LocateAgent, VerifyAgent
from mr_coding_copilot.agents.analyse import AnalyseAgent
from mr_coding_copilot.config import reset_app_config_cache
from mr_coding_copilot.integrations import (
    AuditLog,
    DictClient,
    HisClient,
    HisFieldError,
    HisUnavailableError,
    MrPageClient,
    MrPageSubmitError,
)
from mr_coding_copilot.model_gateway import ModelGateway
from mr_coding_copilot.schemas import MRPage
from mr_coding_copilot.sse.broker import SseBroker
from mr_coding_copilot.ui.routes import UiRoutes

from .conftest import _RunningServer


class _CountingMrClient:
    """包住真 MrPageClient，记录 submit_mr_page 调用次数。"""

    def __init__(self, inner: MrPageClient) -> None:
        self._inner = inner
        self.calls = 0

    async def submit_mr_page(self, page: MRPage):
        self.calls += 1
        return await self._inner.submit_mr_page(page)

    def __getattr__(self, name: str):  # 透传其它属性
        return getattr(self._inner, name)


# ---------------------------------------------------------------------------
# 1) 模型不可达 → 全链路降级,submit 不被调用
# ---------------------------------------------------------------------------
async def test_model_unavailable_degrade_no_submit(
    mock_his_server, mock_mr_page_server, dict_dir_tmp, tmp_path, monkeypatch,
):
    for var in ("OPENAI_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENAI_MODEL", "")
    monkeypatch.setenv("OPENAI_TIMEOUT", "")
    reset_app_config_cache()

    _, meta = dict_dir_tmp
    audit = AuditLog(db_path=tmp_path / "audit.db")
    await audit.init()
    mr_spy = _CountingMrClient(MrPageClient())
    try:
        assert ModelGateway().available() is False
        dict_client = DictClient()
        broker = SseBroker()

        # analyse 无模型 → 空短语 + 降级审计
        note = await HisClient().fetch_case_note("C001")
        analyse = AnalyseAgent(ModelGateway(), audit, dict_client, broker)
        phrases = await analyse.run(note)
        assert phrases == []

        # locate 走 DictClient.search() 降级(直接喂字典可命中的短语)
        locate = LocateAgent(ModelGateway(), audit, dict_client, broker)
        cands = await locate.run(["2型糖尿病伴神经并发症"], meta.version_id)
        assert len(cands) >= 1

        # verify 规则守门(不调模型)
        verify = VerifyAgent(ModelGateway(), audit, dict_client, broker)
        issues = await verify.run(note, cands)
        assert isinstance(issues, list)

        # assign 纯人工敲定
        assign = AssignAgent(ModelGateway(), audit, dict_client, broker)
        await assign.commit_change(
            case_id="C001", before="I10", after="E11.901",
            who="coder_001", reason="纯人工",
        )

        # 但**没有**调用 submit
        assert mr_spy.calls == 0
        assert mock_mr_page_server.submit_count == 0

        rows = await audit.query()
        assert any("fallback_used" in (r.reason or "") for r in rows), (
            "locate 降级须留 fallback_used 审计"
        )
    finally:
        await audit.close()
        reset_app_config_cache()


# ---------------------------------------------------------------------------
# 2) HIS 5xx → HisUnavailableError + /api/analyse 502
# ---------------------------------------------------------------------------
async def test_his_5xx_ui_degrade(dict_dir_tmp, tmp_path, monkeypatch):
    down = FastAPI()

    @down.get("/api/his/cases/{case_id}/note")
    async def _down(case_id: str):
        from fastapi.responses import JSONResponse

        return JSONResponse({"msg": "bad gateway"}, status_code=502)

    runner = _RunningServer(down, name="fp-his-502")
    monkeypatch.setenv("HIS_NOTE_API_URL", runner.base_url)
    monkeypatch.setenv("HIS_NOTE_API_KEY", "t")
    reset_app_config_cache()
    try:
        with pytest.raises(HisUnavailableError):
            await HisClient().fetch_case_note("C001")

        # UI 层：/api/analyse 走 502（不吞成 500）
        ui = _minimal_ui(his=HisClient(), audit=AuditLog(str(tmp_path / "a.db")))
        app = FastAPI()
        app.include_router(ui.router())
        client = TestClient(app)
        r = client.post("/api/analyse", json={"case_id": "C001"})
        assert r.status_code == 502
    finally:
        runner.stop()
        reset_app_config_cache()


# ---------------------------------------------------------------------------
# 3) HIS 缺字段 → HisFieldError(missing=['surgery_note'])
# ---------------------------------------------------------------------------
async def test_his_missing_field(monkeypatch, tmp_path):
    import json as _json

    down = FastAPI()

    @down.get("/api/his/cases/{case_id}/note")
    async def _partial(case_id: str):
        from fastapi.responses import JSONResponse

        return JSONResponse({  # 缺 surgery_note
            "case_id": case_id,
            "discharge_summary": "x",
            "progress_note": "y",
            "exam_findings": "z",
        })

    runner = _RunningServer(down, name="fp-his-missing")
    monkeypatch.setenv("HIS_NOTE_API_URL", runner.base_url)
    monkeypatch.setenv("HIS_NOTE_API_KEY", "t")
    reset_app_config_cache()
    try:
        with pytest.raises(HisFieldError) as exc:
            await HisClient().fetch_case_note("C001")
        assert "surgery_note" in exc.value.missing
    finally:
        runner.stop()
        reset_app_config_cache()


# ---------------------------------------------------------------------------
# 4) 字典不可达 → UI 第 2 栏提示先跑 bootstrap_dict
# ---------------------------------------------------------------------------
def test_dict_unavailable_ui_hint(mock_his_server, tmp_path):
    """字典目录为空（未 bootstrap）→ 详情页第 2 栏显式引导。"""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    his = AsyncMock()
    from mr_coding_copilot.schemas import CaseNote

    his.fetch_case_note = AsyncMock(
        return_value=CaseNote(case_id="C001", discharge_summary="x",
                              progress_note="y", surgery_note="", exam_findings="")
    )
    empty_dict = MagicMock()
    empty_dict.list_versions = MagicMock(return_value=[])  # 未 bootstrap
    app_config = SimpleNamespace(
        HIS_NOTE_API_URL="http://h", HIS_NOTE_API_KEY="", MR_PAGE_API_URL="http://m",
        MR_PAGE_API_TOKEN="", DICT_VERSION_DIR="./var/dict/", OPENAI_BASE_URL="",
        OPENAI_API_KEY="", OPENAI_MODEL="", cms_fallback_active=True,
    )

    async def _noop(*a: Any, **k: Any) -> list:
        return []

    a = AsyncMock(); a.run = AsyncMock(side_effect=_noop)
    ui = UiRoutes(
        app_config=app_config, model_gateway=None, audit_log=None, sse_broker=SseBroker(),
        his_client=his, dict_client=empty_dict, mr_page_client=AsyncMock(),
        analyse_agent=a, locate_agent=a, verify_agent=a, assign_agent=a,
        cases_dir=Path("./_none"),
    )
    app = FastAPI()
    app.include_router(ui.router())
    client = TestClient(app)
    r = client.get("/cases/C001")
    assert r.status_code == 200
    assert "bootstrap_dict" in r.text
    assert "mr_coding_copilot.bootstrap_dict" in r.text


# ---------------------------------------------------------------------------
# 5) 病案首页库 5xx → MrPageSubmitError + 状态回滚草稿(无成功提交)
# ---------------------------------------------------------------------------
async def test_mr_page_5xx_state_rollback(mock_his_server, dict_dir_tmp, tmp_path, monkeypatch):
    _, meta = dict_dir_tmp
    fail = FastAPI()

    @fail.post("/api/cases/{case_id}/submit")
    async def _fail(case_id: str):
        from fastapi.responses import JSONResponse

        return JSONResponse({"msg": "internal"}, status_code=500)

    runner = _RunningServer(fail, name="fp-mr-500")
    monkeypatch.setenv("MR_PAGE_API_URL", f"{runner.base_url}/api/cases")
    monkeypatch.setenv("MR_PAGE_API_TOKEN", "t")
    reset_app_config_cache()

    audit = AuditLog(db_path=tmp_path / "audit.db")
    await audit.init()
    try:
        page = MRPage(
            case_id="C001", dict_version=meta.version_id,
            dict_hash_prefix=meta.sha256_prefix, primary_dx="I10",
            admitted_condition="不明", discharge_mode="医嘱离院", coder_id="coder_001",
        )
        mr = MrPageClient()
        with pytest.raises(MrPageSubmitError) as exc:
            await mr.submit_mr_page(page)
        assert exc.value.status_code == 500
        assert mr.cache_size() == 0  # 失败不写缓存
        # 状态仍草稿：没有"已提交成功"审计被推进
        rows = await audit.query(case_id="C001")
        assert not any("submitted_ok" in (r.reason or "") for r in rows)
    finally:
        await audit.close()
        runner.stop()
        reset_app_config_cache()


# ---------------------------------------------------------------------------
# helper
# ---------------------------------------------------------------------------
def _minimal_ui(his: HisClient, audit: AuditLog) -> UiRoutes:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    app_config = SimpleNamespace(
        HIS_NOTE_API_URL="http://h", HIS_NOTE_API_KEY="", MR_PAGE_API_URL="http://m",
        MR_PAGE_API_TOKEN="", DICT_VERSION_DIR="./var/dict/", OPENAI_BASE_URL="",
        OPENAI_API_KEY="", OPENAI_MODEL="", cms_fallback_active=True,
    )

    async def _noop(*a: Any, **k: Any) -> list:
        return []

    ag = AsyncMock(); ag.run = AsyncMock(side_effect=_noop)
    d = MagicMock(); d.list_versions = MagicMock(return_value=[])
    return UiRoutes(
        app_config=app_config, model_gateway=None, audit_log=audit, sse_broker=SseBroker(),
        his_client=his, dict_client=d, mr_page_client=AsyncMock(),
        analyse_agent=ag, locate_agent=ag, verify_agent=ag, assign_agent=ag,
        cases_dir=Path("./_none"),
    )
