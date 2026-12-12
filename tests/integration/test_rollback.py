"""错码改多次回滚到「最后模型草稿」（Task 31）。

用**真实** AssignAgent + 真实 SQLite AuditLog（tmp），mock his/dict/mr/其余 agents，
驱动 POST /api/rollback：
- 有模型草稿 → 200，主诊断回滚到最后一次 analyse/locate/verify 的 after，
  审计链追加一行 manual（reason=rollback_to_last_model）
- 无模型草稿 → 409 error_code=assign_no_draft，不追加审计

事件循环纪律
------------
`AuditLog` 内部有 `asyncio.Lock`，**首次使用**时绑定当前 running loop。
`TestClient` 的路由跑在它自己的 portal loop 里，所以：预置 / 统计审计行一律走
原生 `sqlite3`（不在 pytest 主 loop 里碰 AuditLog 实例），确保那个实例的锁只会被
绑定到 portal loop 一次。
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mr_coding_copilot.agents import AssignAgent
from mr_coding_copilot.integrations import AuditLog
from mr_coding_copilot.schemas import CaseNote
from mr_coding_copilot.sse.broker import SseBroker
from mr_coding_copilot.ui.routes import UiRoutes


# ---------------------------------------------------------------------------
# 原生 sqlite3 预置 / 读取（绕开 AuditLog 的 asyncio.Lock）
# ---------------------------------------------------------------------------
def _boot_schema(db: Path) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id TEXT NOT NULL, who TEXT NOT NULL, when_iso TEXT NOT NULL,
                before TEXT NOT NULL DEFAULT '', after TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL,
                agent_attribution TEXT NOT NULL
                    CHECK (agent_attribution IN ('analyse','locate','verify','assign','manual')),
                dict_version TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def _seed(db: Path, *, with_model_draft: bool) -> None:
    rows: list[tuple] = []
    if with_model_draft:
        rows.append(
            ("C001", "locate", "2026-10-18T09:00:00+00:00", "", "E11.901",
             "locate.draft", "locate", "v2026")
        )
    rows.append(
        ("C001", "coder_001", "2026-10-18T09:01:00+00:00", "E11.901", "I10",
         "编码员改码", "manual", "v2026")
    )
    conn = sqlite3.connect(db)
    try:
        conn.executemany(
            "INSERT INTO audit_log (case_id, who, when_iso, before, after, reason,"
            " agent_attribution, dict_version) VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _count_case(db: Path, case_id: str) -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE case_id=?", (case_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def _last_row(db: Path, case_id: str) -> tuple:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT who, before, after, reason, agent_attribution FROM audit_log "
            "WHERE case_id=? ORDER BY id DESC LIMIT 1",
            (case_id,),
        ).fetchone()
    finally:
        conn.close()


def _make_ui(tmp_path: Path, *, seed_model_draft: bool):
    db = tmp_path / "audit.db"
    _boot_schema(db)
    _seed(db, with_model_draft=seed_model_draft)

    audit = AuditLog(str(db))  # 交给路由的 portal loop 首次使用
    broker = SseBroker()
    his = AsyncMock()
    his.fetch_case_note = AsyncMock(
        return_value=CaseNote(case_id="C001", discharge_summary="x",
                              progress_note="y", surgery_note="", exam_findings="")
    )
    d = MagicMock()
    d.list_versions = MagicMock(return_value=[])
    mr = AsyncMock()

    async def _noop(*a: Any, **k: Any) -> list:
        return []

    analyse = AsyncMock(); analyse.run = AsyncMock(side_effect=_noop)
    locate = AsyncMock(); locate.run = AsyncMock(side_effect=_noop)
    verify = AsyncMock(); verify.run = AsyncMock(side_effect=_noop)
    assign = AssignAgent(None, audit, None, broker)  # 真实回滚逻辑

    app_config = SimpleNamespace(
        HIS_NOTE_API_URL="http://h", HIS_NOTE_API_KEY="", MR_PAGE_API_URL="http://m",
        MR_PAGE_API_TOKEN="", DICT_VERSION_DIR="./var/dict/", OPENAI_BASE_URL="",
        OPENAI_API_KEY="", OPENAI_MODEL="", cms_fallback_active=True,
    )
    ui = UiRoutes(
        app_config=app_config, model_gateway=None, audit_log=audit, sse_broker=broker,
        his_client=his, dict_client=d, mr_page_client=mr,
        analyse_agent=analyse, locate_agent=locate, verify_agent=verify,
        assign_agent=assign, cases_dir=Path("./_none"),
    )
    return ui, db


@pytest.fixture()
def with_draft(tmp_path: Path):
    ui, db = _make_ui(tmp_path, seed_model_draft=True)
    app = FastAPI()
    app.include_router(ui.router())
    yield TestClient(app), ui, db


@pytest.fixture()
def without_draft(tmp_path: Path):
    ui, db = _make_ui(tmp_path, seed_model_draft=False)
    app = FastAPI()
    app.include_router(ui.router())
    yield TestClient(app), ui, db


class TestRollbackRoute:
    def test_rollback_to_last_model_draft(self, with_draft) -> None:
        client, ui, db = with_draft
        r = client.post("/api/rollback", json={"case_id": "C001", "who": "coder_001"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["entry"]["after"] == "E11.901"  # 最近一次模型草稿
        assert body["entry"]["reason"] == "rollback_to_last_model"
        assert body["entry"]["agent_attribution"] == "manual"

    def test_audit_chain_appended(self, with_draft) -> None:
        client, ui, db = with_draft
        before = _count_case(db, "C001")
        client.post("/api/rollback", json={"case_id": "C001", "who": "coder_001"})
        after = _count_case(db, "C001")
        assert after == before + 1, "回滚应追加恰一条(append-only,不删历史)"
        who, b, a, reason, agent = _last_row(db, "C001")
        assert reason == "rollback_to_last_model"
        assert a == "E11.901"
        assert agent == "manual"

    def test_rollback_multiple_commits_rolls_back_to_model(self, tmp_path) -> None:
        """改 3 次码后回滚 → 回到模型草稿,而非上一次人工值。"""
        ui, db = _make_ui(tmp_path, seed_model_draft=True)
        app = FastAPI()
        app.include_router(ui.router())
        client = TestClient(app)
        # 再追加两次人工改动(I10→I25.102→J44.001)
        client.post("/api/assign", json={
            "case_id": "C001", "before": "I10", "after": "I25.102",
            "who": "coder_001", "reason": "改码2"})
        client.post("/api/rollback", json={"case_id": "C001", "who": "coder_001"})
        _, _, a, reason, _ = _last_row(db, "C001")
        assert reason == "rollback_to_last_model"
        assert a == "E11.901", "回滚必须回到 locate 模型草稿,不是上一次人工改码"

    def test_rollback_publishes_sse(self, with_draft) -> None:
        client, ui, db = with_draft
        # broker.subscribe 是同步的;publish 在 portal loop 里跑
        q = ui.sse_broker.subscribe()
        try:
            client.post("/api/rollback", json={"case_id": "C001", "who": "coder_001"})
            import time
            time.sleep(0.05)
            types = []
            while not q.empty():
                types.append(q.get_nowait()["type"])
            assert "audit_appended" in types
            assert "assign.rollback_done" in types
        finally:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(ui.sse_broker.unsubscribe(q))
            finally:
                loop.close()

    def test_rollback_no_model_draft_409(self, without_draft) -> None:
        client, ui, db = without_draft
        before = _count_case(db, "C001")
        r = client.post("/api/rollback", json={"case_id": "C001", "who": "coder_001"})
        assert r.status_code == 409, r.text
        assert r.json()["error_code"] == "assign_no_draft"
        assert _count_case(db, "C001") == before  # 失败不追加审计

    def test_rollback_missing_who_422(self, with_draft) -> None:
        client, ui, db = with_draft
        assert client.post("/api/rollback", json={"case_id": "C001"}).status_code == 422

    def test_rollback_pii_rejected(self, with_draft) -> None:
        client, ui, db = with_draft
        r = client.post("/api/rollback", json={
            "case_id": "C001", "who": "coder_001", "patient_name": "张三"})
        assert r.status_code == 422


class TestRollbackUiContract:
    def test_case_page_enables_rollback_with_draft(self, with_draft) -> None:
        client, ui, db = with_draft
        r = client.get("/cases/C001")
        assert r.status_code == 200
        seg = r.text.split('id="rollback-btn"')[1].split(">")[0]
        assert "disabled" not in seg

    def test_case_page_disables_rollback_without_draft(self, without_draft) -> None:
        client, ui, db = without_draft
        r = client.get("/cases/C001")
        seg = r.text.split('id="rollback-btn"')[1].split(">")[0]
        assert "disabled" in seg
