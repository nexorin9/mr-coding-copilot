"""端到端测试专用的 mock 外部系统 fixture。

为什么起**真实 HTTP 服务**而不是纯 ASGI 替身
--------------------------------------------
:class:`~mr_coding_copilot.integrations.his_client.HisClient` 与
:class:`~mr_coding_copilot.integrations.mr_page_client.MrPageClient` 各自
在方法内部 ``httpx.AsyncClient(...)``，**没有**传输层注入点——纯
``httpx.ASGITransport`` 替身挂不上去。要让端到端用例真正验证「凭据位 +
URL 拼装 + 状态码映射 + 幂等头」这条链路，mock 必须是**真的能通过 URL 访问
的 HTTP 服务**。

因此这里用 FastAPI app + uvicorn 在**临时端口**上起真实服务（后台守护线程），
同时保留 :class:`fastapi.testclient.TestClient` 供断言直查。两者打的是同一
个 app 实例，内存状态完全一致。

两个 fixture 与外部系统的对应关系
--------------------------------
=====================  ==========================================================
fixture                顶替的系统
=====================  ==========================================================
``mock_his_server``    HIS 出院小结接口 ``GET /api/his/cases/{case_id}/note``
``mock_mr_page_server`` 病案首页库 ``POST /api/cases/{case_id}/submit``
=====================  ==========================================================

URL 拼装口径（与两个 client 的实现严格对齐）
--------------------------------------------
- ``HisClient`` 拼的是 ``HIS_NOTE_API_URL.rstrip("/") + "/api/his/cases/{id}/note"``，
  所以凭据位放**不带路径后缀**的基址。
- ``MrPageClient`` 拼的是 ``MR_PAGE_API_URL.rstrip("/") + "/{case_id}/submit"``，
  所以凭据位**必须自带** ``/api/cases`` 前缀。

唯一硬红线
----------
mock 返回的数据全部来自 ``tests/fixtures/`` 下的脱敏 fixture，**不含**患者姓名 /
身份证 / 联系电话。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

# 与 tests/conftest.py 相同的 src-layout 引导（保证本文件可独立运行）
_SRC = Path(__file__).resolve().parent.parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from mr_coding_copilot.config import reset_app_config_cache  # noqa: E402

# ---------------------------------------------------------------------------
# mock OpenAI-compatible 模型服务返回的固定短语 / ICD 候选
# （全部命中 tests/fixtures/dict 里的真实条目，便于 locate→verify 贯通）
# ---------------------------------------------------------------------------
MOCK_ANALYSE_PHRASES: list[dict[str, str]] = [
    {"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
    {"text": "慢性阻塞性肺病伴急性加重", "section": "progress_note"},
    {"text": "2型糖尿病伴神经并发症", "section": "exam_findings"},
]

MOCK_LOCATE_MATCHES: list[dict[str, object]] = [
    {"phrase": "冠状动脉粥样硬化性心脏病", "icd_code": "I25.102",
     "icd_name": "冠状动脉粥样硬化性心脏病", "confidence": 0.92},
    {"phrase": "慢性阻塞性肺病伴急性加重", "icd_code": "J44.001",
     "icd_name": "慢性阻塞性肺病伴急性加重", "confidence": 0.88},
    {"phrase": "2型糖尿病伴神经并发症", "icd_code": "E11.401",
     "icd_name": "2型糖尿病伴神经并发症", "confidence": 0.85},
]


def _model_content(messages: list[dict[str, str]]) -> str:
    """按 system prompt 关键词判定这是 analyse 还是 locate 请求，返回 JSON 文本。"""
    sys_text = ""
    for m in messages:
        if m.get("role") == "system":
            sys_text = m.get("content", "")
            break
    if "分析助手" in sys_text or "抽取" in sys_text:
        return json.dumps({"phrases": MOCK_ANALYSE_PHRASES}, ensure_ascii=False)
    if "字典定位助手" in sys_text or "定位" in sys_text:
        return json.dumps({"matches": MOCK_LOCATE_MATCHES}, ensure_ascii=False)
    # 未知 prompt → 返回空结构（让 Agent 走过滤 / 降级，不抛）
    return json.dumps({"phrases": [], "matches": []}, ensure_ascii=False)


def _build_model_app() -> FastAPI:
    """OpenAI-compatible ``POST /chat/completions`` mock。

    返回标准 wire shape，:class:`ModelGateway` 会解析 content 成 dict 交给 Agent。
    校验 Bearer（凭据位真外发），不匹配 → 401。
    """
    app = FastAPI(title="mock OpenAI-compatible 模型服务")

    @app.post("/chat/completions")
    async def chat_completions(request: Request) -> JSONResponse:
        expected = os.environ.get("OPENAI_API_KEY", "")
        if expected and request.headers.get("authorization", "") != f"Bearer {expected}":
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "invalid json"}, status_code=422)
        messages = body.get("messages", []) or []
        content = _model_content(messages)
        return JSONResponse(
            {
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            }
        )

    return app


#: 病案首页绑定必需字段（缺任一 → mock 返回 422，与真实病案首页库一致）
_REQUIRED_SUBMIT_FIELDS = (
    "case_id",
    "dict_version",
    "dict_hash_prefix",
    "primary_dx",
    "admitted_condition",
    "discharge_mode",
    "coder_id",
)


# ---------------------------------------------------------------------------
# 后台线程里的 uvicorn 服务器
# ---------------------------------------------------------------------------
class _RunningServer:
    """在守护线程里跑一个 uvicorn 实例，绑定到临时端口。"""

    def __init__(self, app: FastAPI, *, name: str = "e2e-mock-server") -> None:
        import uvicorn

        self._config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,  # 由内核分配临时端口
            log_level="warning",
            lifespan="off",
        )
        self._server = uvicorn.Server(self._config)
        self._thread = threading.Thread(target=self._server.run, daemon=True, name=name)
        self._thread.start()

        deadline = time.monotonic() + 20.0
        while not self._server.started:
            if time.monotonic() > deadline:
                raise RuntimeError(f"mock 服务器 {name} 在 20s 内未启动")
            time.sleep(0.02)

        self.port: int = self._server.servers[0].sockets[0].getsockname()[1]
        self.base_url: str = f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        """让 uvicorn 优雅退出并回收线程。"""
        self._server.should_exit = True
        self._thread.join(timeout=20)


# ---------------------------------------------------------------------------
# fixture 句柄
# ---------------------------------------------------------------------------
@dataclass
class HisMockServer:
    """mock HIS 服务器句柄。"""

    base_url: str
    port: int
    app: FastAPI
    client: TestClient
    notes: dict[str, dict[str, Any]]

    def note_of(self, case_id: str) -> dict[str, Any]:
        """取某病案的 4 段病程原文。"""
        return self.notes[case_id]


@dataclass
class MrPageMockServer:
    """mock 病案首页库服务器句柄。"""

    base_url: str
    port: int
    app: FastAPI
    client: TestClient
    #: case_id → 已落库的 24 字段 payload
    store: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: 每次**真正落库**的提交记录（幂等命中不追加）
    submit_log: list[dict[str, Any]] = field(default_factory=list)
    #: Idempotency-Key → 首次提交的回执（幂等命中直接回放）
    idempotency: dict[str, dict[str, Any]] = field(default_factory=dict)

    def stored(self, case_id: str) -> dict[str, Any]:
        """取某病案已落库的 payload。"""
        return self.store[case_id]

    @property
    def submit_count(self) -> int:
        """真正落库的次数（幂等命中不计数）。"""
        return len(self.submit_log)


# ---------------------------------------------------------------------------
# app 构造
# ---------------------------------------------------------------------------
def _build_his_app(notes: dict[str, dict[str, Any]]) -> FastAPI:
    """构造 mock HIS app：``GET /api/his/cases/{case_id}/note``。"""
    app = FastAPI(title="mock HIS 出院小结接口")

    @app.get("/api/his/cases/{case_id}/note")
    def get_note(
        case_id: str,
        authorization: str = Header(default=""),
    ) -> JSONResponse:
        expected = os.environ.get("HIS_NOTE_API_KEY", "")
        if authorization != f"Bearer {expected}":
            return JSONResponse({"msg": "unauthorized"}, status_code=401)
        note = notes.get(case_id)
        if note is None:
            return JSONResponse({"msg": f"case {case_id} not found"}, status_code=404)
        return JSONResponse(note)

    return app


def _build_mr_page_app(server_store: dict[str, dict[str, Any]]) -> FastAPI:
    """构造 mock 病案首页库 app：``POST/GET /api/cases/{case_id}/submit``。"""
    app = FastAPI(title="mock 病案首页库")
    # 幂等表与提交日志挂在 app.state 上，测试句柄再取出来断言
    app.state.idempotency: dict[str, dict[str, Any]] = {}
    app.state.submit_log: list[dict[str, Any]] = []

    @app.post("/api/cases/{case_id}/submit")
    async def submit(
        case_id: str,
        request: Request,
        idempotency_key: str = Header(default=""),
    ) -> JSONResponse:
        expected = os.environ.get("MR_PAGE_API_TOKEN", "")
        if request.headers.get("authorization", "") != f"Bearer {expected}":
            return JSONResponse({"msg": "unauthorized"}, status_code=401)

        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 — 非法 JSON 一律按 422 处理
            return JSONResponse({"msg": "invalid json body"}, status_code=422)
        if not isinstance(payload, dict):
            return JSONResponse({"msg": "body must be a json object"}, status_code=422)

        missing = [f for f in _REQUIRED_SUBMIT_FIELDS if f not in payload]
        if missing:
            return JSONResponse({"msg": f"missing fields: {missing}"}, status_code=422)
        if payload.get("case_id") != case_id:
            return JSONResponse({"msg": "case_id mismatch"}, status_code=422)

        key = idempotency_key or f"{payload['case_id']}::{payload['dict_version']}"
        if key in app.state.idempotency:
            # 幂等命中：回放首次回执，不重复落库副作用
            return JSONResponse(app.state.idempotency[key])

        server_store[case_id] = payload
        app.state.submit_log.append(
            {"idempotency_key": key, "case_id": case_id, "payload": payload}
        )
        receipt = {
            "msg": "ok",
            "case_id": case_id,
            "dict_version": payload["dict_version"],
        }
        app.state.idempotency[key] = receipt
        return JSONResponse(receipt)

    @app.get("/api/cases/{case_id}/submit")
    def read_back(case_id: str) -> JSONResponse:
        if case_id not in server_store:
            return JSONResponse({"msg": "not found"}, status_code=404)
        return JSONResponse(server_store[case_id])

    return app


# ---------------------------------------------------------------------------
# pytest fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def mock_his_server(
    notes_batch: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[HisMockServer]:
    """起一个 mock HIS 服务器，并把 ``HIS_NOTE_API_URL`` 指过去。"""
    app = _build_his_app(notes_batch)
    runner = _RunningServer(app, name="e2e-mock-his")
    server = HisMockServer(
        base_url=runner.base_url,
        port=runner.port,
        app=app,
        client=TestClient(app),
        notes=notes_batch,
    )
    monkeypatch.setenv("HIS_NOTE_API_URL", runner.base_url)
    monkeypatch.setenv("HIS_NOTE_API_KEY", "e2e-his-token")
    reset_app_config_cache()
    try:
        yield server
    finally:
        runner.stop()
        reset_app_config_cache()


@pytest.fixture()
def mock_mr_page_server(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[MrPageMockServer]:
    """起一个 mock 病案首页库服务器，并把 ``MR_PAGE_API_URL`` 指过去。"""
    store: dict[str, dict[str, Any]] = {}
    app = _build_mr_page_app(store)
    runner = _RunningServer(app, name="e2e-mock-mr-page")
    server = MrPageMockServer(
        base_url=runner.base_url,
        port=runner.port,
        app=app,
        client=TestClient(app),
        store=store,
        submit_log=app.state.submit_log,
        idempotency=app.state.idempotency,
    )
    # MrPageClient 只追加 "/{case_id}/submit"，所以基址必须自带 /api/cases
    monkeypatch.setenv("MR_PAGE_API_URL", f"{runner.base_url}/api/cases")
    monkeypatch.setenv("MR_PAGE_API_TOKEN", "e2e-mr-token")
    reset_app_config_cache()
    try:
        yield server
    finally:
        runner.stop()
        reset_app_config_cache()


@pytest.fixture()
def mock_model_server(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """起一个 mock OpenAI-compatible 模型服务，把 ``OPENAI_BASE_URL`` 指过去。

    让端到端用例走**真实** :class:`ModelGateway.chat` HTTP 出站（凭据位 +
    Bearer + wire shape 解析），而不是注入假 gateway —— 与 spec.md § 6
    「真实出站客户端调用」口径一致。
    """
    app = _build_model_app()
    runner = _RunningServer(app, name="e2e-mock-model")
    monkeypatch.setenv("OPENAI_BASE_URL", runner.base_url)
    monkeypatch.setenv("OPENAI_API_KEY", "e2e-model-token")
    monkeypatch.setenv("OPENAI_MODEL", "mock-gpt")
    monkeypatch.setenv("OPENAI_TIMEOUT", "15")
    reset_app_config_cache()
    try:
        yield runner.base_url
    finally:
        runner.stop()
        reset_app_config_cache()


@pytest.fixture()
def dict_dir_tmp(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    """把 ``DICT_VERSION_DIR`` 指到临时目录并落一份脱敏字典，返回 (dir, meta)。

    走 DictClient 的 fixture 回退（CMS_FETCH_URL 空）→ 落
    ``<version_id>_<sha8>.json``，供 locate Agent 定位 + 提交时绑定版本号。
    """
    import asyncio

    from mr_coding_copilot.integrations.dict_client import DictClient

    dict_dir = tmp_path / "dict"
    dict_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DICT_VERSION_DIR", str(dict_dir) + "/")
    reset_app_config_cache()

    client = DictClient()
    meta = asyncio.run(client.download_nhsa_icd_version())
    return dict_dir, meta
