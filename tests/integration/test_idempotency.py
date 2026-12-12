"""幂等与重放（Task 28）。

- 客户端缓存：同 (case_id, dict_version) 重复 POST 只真实发一次 HTTP；
- 服务端幂等：同 Idempotency-Key 两次 → 200 + 只落库一次；
- 换 dict_version → 新幂等键 → 真实再发一次；
- AuditLog 断点续跑：崩溃(关连接)后重开继续追加,不重复旧行。

注意：mock 服务端的 `submit` 端点定义在**模块级**，让 FastAPI 的
`get_type_hints` 能解析 `Request` / `Header`（定义在测试方法内会因模块 globals
缺名而被误当成 query 参数）。
"""

from __future__ import annotations

import asyncio
import json as _json
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from ..e2e.conftest import _RunningServer
from mr_coding_copilot.config import AppConfig, reset_app_config_cache
from mr_coding_copilot.integrations import AuditLog, MrPageClient, MrPageSubmitError
from mr_coding_copilot.schemas import AuditLogEntry, MRPage


# ---------------------------------------------------------------------------
# 模块级 mock 服务端（SET 语义去重）——供 TestServerSideIdempotency 复用
# ---------------------------------------------------------------------------
def _build_idem_app() -> tuple[FastAPI, dict[str, dict], list[str]]:
    app = FastAPI()
    written: dict[str, dict] = {}
    keys: list[str] = []

    @app.post("/api/cases/{case_id}/submit")
    async def submit(
        case_id: str,
        request: Request,
        idempotency_key: str = Header(default=""),
    ) -> JSONResponse:
        raw = await request.body()
        body = _json.loads(raw) if raw else {}
        keys.append(idempotency_key)
        if idempotency_key in written:
            return JSONResponse({"msg": "replay", "case_id": case_id})
        written[idempotency_key] = body
        return JSONResponse({"msg": "ok", "case_id": case_id})

    return app, written, keys


def _cfg(base: str = "http://mr.test/cases") -> AppConfig:
    return AppConfig(
        HIS_NOTE_API_URL="http://his.test", HIS_NOTE_API_KEY="h",
        MR_PAGE_API_URL=base, MR_PAGE_API_TOKEN="tok",
        CMS_FETCH_URL="", OPENAI_BASE_URL="", OPENAI_API_KEY="",
        _env_file=None,
    )


def _page(case_id: str = "C001", version: str = "v2026") -> MRPage:
    return MRPage(
        case_id=case_id, dict_version=version, dict_hash_prefix="12345678",
        primary_dx="I10", admitted_condition="不明", discharge_mode="医嘱离院",
        coder_id="coder_001",
    )


def _receipt(case_id: str, version: str) -> dict[str, Any]:
    return {"msg": "ok", "case_id": case_id, "dict_version": version}


class TestClientSideIdempotency:
    @respx.mock
    async def test_repeat_post_hits_cache_single_http(self) -> None:
        route = respx.post("http://mr.test/cases/C001/submit").mock(
            return_value=httpx.Response(200, json=_receipt("C001", "v2026"))
        )
        client = MrPageClient(_cfg())
        r1 = await client.submit_mr_page(_page())
        r2 = await client.submit_mr_page(_page())
        assert route.call_count == 1, "第二次应命中客户端缓存,不再外发"
        assert r1.case_id == r2.case_id
        assert r2.submitted_at == r1.submitted_at

    @respx.mock
    async def test_idempotency_key_header_sent(self) -> None:
        seen_keys: list[str] = []

        def _capture(request: httpx.Request) -> httpx.Response:
            seen_keys.append(request.headers["Idempotency-Key"])
            return httpx.Response(200, json=_receipt("C001", "v2026"))

        respx.post("http://mr.test/cases/C001/submit").mock(side_effect=_capture)
        client = MrPageClient(_cfg())
        await client.submit_mr_page(_page())
        assert seen_keys == ["C001::v2026"]

    @respx.mock
    async def test_different_version_re_posts(self) -> None:
        route = respx.post("http://mr.test/cases/C001/submit").mock(
            return_value=httpx.Response(200, json={"msg": "ok"})
        )
        client = MrPageClient(_cfg())
        await client.submit_mr_page(_page(version="v2026"))
        await client.submit_mr_page(_page(version="v2027"))
        assert route.call_count == 2

    @respx.mock
    async def test_failure_not_cached_retries(self) -> None:
        route = respx.post("http://mr.test/cases/C001/submit").mock(
            return_value=httpx.Response(500, json={"msg": "boom"})
        )
        client = MrPageClient(_cfg())
        with pytest.raises(MrPageSubmitError):
            await client.submit_mr_page(_page())
        assert client.cache_size() == 0
        with pytest.raises(MrPageSubmitError):
            await client.submit_mr_page(_page())
        assert route.call_count == 2


class TestServerSideIdempotency:
    async def test_server_dedup_via_key(self, monkeypatch):
        app, written, keys = _build_idem_app()
        runner = _RunningServer(app, name="idem-server")
        monkeypatch.setenv("MR_PAGE_API_URL", f"{runner.base_url}/api/cases")
        monkeypatch.setenv("MR_PAGE_API_TOKEN", "t")
        reset_app_config_cache()
        try:
            # 两个独立客户端(绕开各自缓存)→ 同 Idempotency-Key 打同一服务端
            await MrPageClient().submit_mr_page(_page(version="vX"))
            await MrPageClient().submit_mr_page(_page(version="vX"))
        finally:
            runner.stop()
            reset_app_config_cache()

        assert keys == ["C001::vX", "C001::vX"], keys
        assert len(written) == 1, "服务端应按键去重,只落一次"

    async def test_two_keys_two_writes(self, monkeypatch):
        app, written, keys = _build_idem_app()
        runner = _RunningServer(app, name="idem-server2")
        monkeypatch.setenv("MR_PAGE_API_URL", f"{runner.base_url}/api/cases")
        monkeypatch.setenv("MR_PAGE_API_TOKEN", "t")
        reset_app_config_cache()
        try:
            await MrPageClient().submit_mr_page(_page(version="vA"))
            await MrPageClient().submit_mr_page(_page(version="vB"))
        finally:
            runner.stop()
            reset_app_config_cache()
        assert len(written) == 2, "不同 Idempotency-Key 应各落一次"


class TestAuditResumeAfterCrash:
    async def test_resume_no_duplicate(self, tmp_path):
        db = tmp_path / "audit.db"
        log = AuditLog(db_path=db)
        await log.init()
        first_ids = await asyncio.gather(*[
            log.append(AuditLogEntry(
                case_id=f"C{i:03d}", who="coder_001", before="", after="E11.901",
                reason="批次1", agent_attribution="manual",
            ), dict_version="v1")
            for i in range(50)
        ])
        await log.close()  # 模拟崩溃:关连接

        log2 = AuditLog(db_path=db)
        await log2.init()
        second_ids = await asyncio.gather(*[
            log2.append(AuditLogEntry(
                case_id=f"C{i:03d}", who="coder_001", before="", after="I10",
                reason="批次2", agent_attribution="manual",
            ), dict_version="v1")
            for i in range(50, 100)
        ])
        await log2.close()

        all_ids = list(first_ids) + list(second_ids)
        assert len(all_ids) == 100
        assert len(set(all_ids)) == 100, "id 必须全局唯一(续跑不重复旧行)"

        verify = AuditLog(db_path=db)
        await verify.init()
        rows = await verify.query(limit=1000)
        await verify.close()
        assert len(rows) == 100
