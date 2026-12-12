"""字典版本号 / 哈希显式 UI + 提交绑定（Task 30）。

验收：UI 状态栏显示的字典版本 == 提交到病案首页库的 MRPage.dict_version；
且 dict_hash_prefix 匹配落盘字典哈希。前端即便不传 / 传陈旧哈希，路由层按
权威 DictVersionMeta 回填 / 拒绝。
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mr_coding_copilot.agents import AnalyseAgent, AssignAgent, LocateAgent, VerifyAgent
from mr_coding_copilot.schemas import DictVersionMeta
from mr_coding_copilot.sse.broker import SseBroker
from mr_coding_copilot.ui.routes import UiRoutes

_META = DictVersionMeta(
    version_id="医保函〔2026〕001号",
    sha256_prefix="9903f819",
    fetched_at=datetime(2026, 10, 12, 8, 25, 0, tzinfo=timezone.utc),
    entry_count=200,
    source_url=None,
)


def _mock_his() -> Any:
    from mr_coding_copilot.schemas import CaseNote

    his = AsyncMock()
    his.fetch_case_note = AsyncMock(
        return_value=CaseNote(
            case_id="C001",
            discharge_summary="冠状动脉粥样硬化性心脏病",
            progress_note="慢阻肺急性加重",
            surgery_note="",
            exam_findings="2型糖尿病",
        )
    )
    return his


def _mock_dict() -> Any:
    d = MagicMock()
    d.list_versions = MagicMock(return_value=[_META])
    return d


def _mock_mr() -> Any:
    from mr_coding_copilot.schemas import SubmitResult

    m = AsyncMock()
    m.submit_mr_page = AsyncMock(
        return_value=SubmitResult(
            case_id="C001", dict_version=_META.version_id, http_status=200, server_msg="ok",
        )
    )
    return m


def _mock_agents() -> dict[str, Any]:
    from mr_coding_copilot.schemas import AuditLogEntry

    a = AsyncMock()
    a.run = AsyncMock(return_value=[])
    l = AsyncMock()
    l.run = AsyncMock(return_value=[])
    v = AsyncMock()
    v.run = AsyncMock(return_value=[])
    assign = AsyncMock()
    assign.rollback = AsyncMock(
        return_value=AuditLogEntry(
            case_id="C001", who="coder_001", before="I10", after="I25.102",
            reason="rollback_to_last_model", agent_attribution="manual",
        )
    )
    return {"analyse": a, "locate": l, "verify": v, "assign": assign}


@pytest.fixture()
def ui() -> UiRoutes:
    broker = SseBroker()
    app_config = SimpleNamespace(
        HIS_NOTE_API_URL="http://his.invalid", HIS_NOTE_API_KEY="",
        MR_PAGE_API_URL="http://mr.invalid", MR_PAGE_API_TOKEN="",
        DICT_VERSION_DIR="./var/dict/", OPENAI_BASE_URL="", OPENAI_API_KEY="",
        OPENAI_MODEL="", cms_fallback_active=True,
    )
    agents = _mock_agents()
    return UiRoutes(
        app_config=app_config, model_gateway=None, audit_log=None, sse_broker=broker,
        his_client=_mock_his(), dict_client=_mock_dict(), mr_page_client=_mock_mr(),
        analyse_agent=agents["analyse"], locate_agent=agents["locate"],
        verify_agent=agents["verify"], assign_agent=agents["assign"],
        cases_dir=__import__("pathlib").Path("./_none"),
    )


@pytest.fixture()
def client(ui: UiRoutes) -> TestClient:
    app = FastAPI()
    app.include_router(ui.router())
    return TestClient(app)


def _submit_body(**over: Any) -> dict[str, Any]:
    body = {
        "case_id": "C001",
        # 故意不带 dict_version / dict_hash_prefix → 路由应按权威 meta 回填
        "primary_dx": "I25.102",
        "other_dx": ["J44.001", "E11.401"],
        "admitted_condition": "不明",
        "discharge_mode": "医嘱离院",
        "coder_id": "coder_001",
    }
    body.update(over)
    return body


class TestStatusbarBinding:
    def test_case_page_shows_version_hash_time(self, client: TestClient) -> None:
        r = client.get("/cases/C001")
        assert r.status_code == 200
        # 状态栏显式三元组
        assert _META.version_id in r.text
        assert _META.sha256_prefix in r.text
        assert "抓取时间" in r.text

    def test_submit_without_version_backfills_from_meta(self, client: TestClient, ui: UiRoutes) -> None:
        r = client.post("/api/submit", json=_submit_body())
        assert r.status_code == 200, r.text
        sent_mr_page = ui.mr_page_client.submit_mr_page.call_args[0][0]
        # 落库 MRPage 绑定的字典版本 / 哈希 == 状态栏口径
        assert sent_mr_page.dict_version == _META.version_id
        assert sent_mr_page.dict_hash_prefix == _META.sha256_prefix

    def test_submit_with_matching_version_passes(self, client: TestClient, ui: UiRoutes) -> None:
        r = client.post(
            "/api/submit",
            json=_submit_body(dict_version=_META.version_id,
                              dict_hash_prefix=_META.sha256_prefix),
        )
        assert r.status_code == 200
        sent = ui.mr_page_client.submit_mr_page.call_args[0][0]
        assert sent.dict_version == _META.version_id

    def test_submit_with_stale_hash_rejected_422(self, client: TestClient, ui: UiRoutes) -> None:
        r = client.post(
            "/api/submit",
            json=_submit_body(dict_version=_META.version_id,
                              dict_hash_prefix="deadbeef"),  # 陈旧/错误哈希
        )
        assert r.status_code == 422
        assert "哈希" in r.text or "dict_hash" in r.text
        ui.mr_page_client.submit_mr_page.assert_not_called()
