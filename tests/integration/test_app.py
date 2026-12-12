"""---
tests/integration/test_app.py · Task 18 验收
FastAPI 入口装配 + 全局异常处理 + 中间件行为。

覆盖：
1. ``/docs`` / ``/openapi.json`` 返回 200，OpenAPI schema 带齐 8 条业务路由
2. ``/cases/`` 列表页返回 200（HTML）
3. 12 类领域异常 → 各自 HTTP 状态码 + ``error_code``；兜底 ``Exception`` → 500
4. CORS 仅放行本机回环来源
5. GZip ≥500 字节压缩；``/events`` 前缀放行（SSE 不缓冲）
6. lifespan 启停建审计表
7. 缺必填凭据位 → 启动即失败（人话错误，不是裸堆栈）
---"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

# 模块级 ``app = AppFactory().build()`` 在 **import 期** 就会校验必填凭据位，
# 而 conftest 的 autouse fixture 要到测试 setup 才跑 —— 所以这里必须先兜底。
os.environ.setdefault("HIS_NOTE_API_URL", "https://his.test.local/note")
os.environ.setdefault("MR_PAGE_API_URL", "https://mrpage.test.local/cases")

import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mr_coding_copilot.app import (
    _GZIP_MINIMUM_SIZE,
    AppFactory,
    SelectiveGZipMiddleware,
    create_app,
)
from mr_coding_copilot.config import AppConfig, ConfigError, reset_app_config_cache
from mr_coding_copilot.integrations import (
    DictFormatError,
    DictUnauthorizedError,
    DictUnavailableError,
    HisFieldError,
    HisUnauthorizedError,
    HisUnavailableError,
    MrPageSubmitError,
    MrPageUnauthorizedError,
    MrPageUnavailableError,
)
from mr_coding_copilot.model_gateway import (
    ModelResponseParseError,
    ModelTimeoutError,
    ModelUnavailableError,
)

# 8 条业务路由（UiRoutes.router() 注册）+ FastAPI 自带的 /docs / openapi.json
_BUSINESS_PATHS = {
    "/cases",
    "/cases/{case_id}",
    "/events/{case_id}",
    "/api/analyse",
    "/api/locate",
    "/api/verify",
    "/api/assign",
    "/api/submit",
    "/api/rollback",
}


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------
@pytest.fixture()
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """装配一个隔离实例：病例目录 / 审计库都落在 tmp_path，不污染项目目录。"""
    monkeypatch.setenv("DICT_VERSION_DIR", str(tmp_path / "dict"))
    config = AppConfig()
    factory = AppFactory(
        config=config,
        cases_dir=tmp_path / "cases",
        audit_log_db_path=tmp_path / "audit.db",
    )
    return factory.build()


@pytest.fixture()
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


def _raiser_app(app: FastAPI, exc: Exception) -> FastAPI:
    """在 app 上挂一条「只负责抛出指定异常」的测试路由。"""
    async def _raise() -> Response:
        raise exc

    app.add_api_route("/_test/raise", _raise, methods=["GET"])
    return app


# ---------------------------------------------------------------------------
# 1) 入口装配
# ---------------------------------------------------------------------------
def test_module_level_app_is_importable() -> None:
    """``uvicorn mr_coding_copilot.app:app`` 能引到模块级实例。"""
    import mr_coding_copilot.app as app_module

    assert isinstance(app_module.app, FastAPI)
    assert app_module.app.title == "病案首页协同审核工作台"


def test_create_app_factory_returns_fastapi() -> None:
    """``uvicorn --factory mr_coding_copilot.app:create_app`` 入口可用。"""
    assert isinstance(create_app(), FastAPI)


def test_factory_components_are_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """同一个 AppFactory 只装配一次组件图（长生命周期对象不重复建）。"""
    monkeypatch.setenv("DICT_VERSION_DIR", str(tmp_path / "dict"))
    factory = AppFactory(
        config=AppConfig(),
        cases_dir=tmp_path / "cases",
        audit_log_db_path=tmp_path / "audit.db",
    )
    assert factory.components is factory.components


def test_component_graph_is_wired(app: FastAPI) -> None:
    """4 agent + 3 客户端 + SSE broker + 审计库都挂上了。"""
    comps = app.state.components
    assert comps.analyse_agent is not None
    assert comps.locate_agent is not None
    assert comps.verify_agent is not None
    assert comps.assign_agent is not None
    assert comps.his_client is not None
    assert comps.dict_client is not None
    assert comps.mr_page_client is not None
    assert comps.sse_broker is not None
    assert comps.audit_log is not None


# ---------------------------------------------------------------------------
# 2) 页面 / OpenAPI
# ---------------------------------------------------------------------------
def test_docs_returns_200(client: TestClient) -> None:
    resp = client.get("/docs")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


def test_openapi_schema_lists_business_routes(client: TestClient) -> None:
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    paths = set(resp.json()["paths"].keys())
    assert _BUSINESS_PATHS.issubset(paths), f"OpenAPI 缺业务路由: {_BUSINESS_PATHS - paths}"


def test_cases_page_returns_200(client: TestClient) -> None:
    """``/cases/`` 末尾斜杠 → 307 → ``/cases`` → 200（Starlette redirect_slashes）。"""
    resp = client.get("/cases/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


def test_static_assets_are_mounted(client: TestClient) -> None:
    resp = client.get("/static/grid.css")
    assert resp.status_code == 200
    assert "text/css" in resp.headers["content-type"]


# ---------------------------------------------------------------------------
# 3) 全局异常处理
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "exc, expected_status, expected_code",
    [
        (ModelUnavailableError("凭据缺失"), 503, "model_unavailable"),
        (ModelTimeoutError("读超时"), 504, "model_timeout"),
        (ModelResponseParseError("返回非 JSON"), 502, "model_response_invalid"),
        (HisFieldError("C001", ["discharge_summary"]), 422, "his_missing_fields"),
        (HisUnauthorizedError("401"), 502, "his_unauthorized"),
        (HisUnavailableError("5xx"), 502, "his_unavailable"),
        (DictFormatError("字典坏行"), 502, "dict_format_invalid"),
        (DictUnauthorizedError("401"), 502, "dict_unauthorized"),
        (DictUnavailableError("限流"), 502, "dict_unavailable"),
        (
            MrPageSubmitError("C001", "v2026-abc12345", 503, "upstream said no"),
            500,
            "mr_page_submit_failed",
        ),
        (MrPageUnauthorizedError("401"), 502, "mr_page_unauthorized"),
        (MrPageUnavailableError("连接失败"), 502, "mr_page_unavailable"),
    ],
)
def test_domain_exception_maps_to_status_and_code(
    app: FastAPI,
    exc: Exception,
    expected_status: int,
    expected_code: str,
) -> None:
    client = TestClient(_raiser_app(app, exc))
    resp = client.get("/_test/raise")
    assert resp.status_code == expected_status
    body = resp.json()
    assert body["error_code"] == expected_code
    assert isinstance(body["detail"], str) and body["detail"]


def test_his_field_error_body_carries_missing_fields(app: FastAPI) -> None:
    """HIS 缺字段 → 422，并把「缺哪几个字段」回给编码员。"""
    client = TestClient(_raiser_app(app, HisFieldError("C001", ["discharge_summary", "progress_note"])))
    resp = client.get("/_test/raise")
    assert resp.status_code == 422
    body = resp.json()
    assert body["error_code"] == "his_missing_fields"
    assert body["case_id"] == "C001"
    assert body["missing"] == ["discharge_summary", "progress_note"]


def test_mr_page_submit_error_body_carries_upstream_status(app: FastAPI) -> None:
    """写库失败 → 500，并把上游真实状态码单列一个字段带回。"""
    client = TestClient(
        _raiser_app(app, MrPageSubmitError("C001", "v2026-abc12345", 503, "upstream said no"))
    )
    resp = client.get("/_test/raise")
    assert resp.status_code == 500
    body = resp.json()
    assert body["error_code"] == "mr_page_submit_failed"
    assert body["case_id"] == "C001"
    assert body["dict_version"] == "v2026-abc12345"
    assert body["upstream_status_code"] == 503
    # 上游响应体正文不回显（可能含患者信息）
    assert "upstream said no" not in resp.text


def test_unexpected_exception_returns_500_without_stacktrace(app: FastAPI) -> None:
    """兜底：未预期异常 → 500 + internal_error，堆栈只进服务端日志。"""
    client = TestClient(_raiser_app(app, RuntimeError("boom")), raise_server_exceptions=False)
    resp = client.get("/_test/raise")
    assert resp.status_code == 500
    body = resp.json()
    assert body["error_code"] == "internal_error"
    assert "boom" not in resp.text
    assert "Traceback" not in resp.text


def test_error_body_never_carries_pii_fields(app: FastAPI) -> None:
    """错误体只带业务上下文，不带患者标识字段。"""
    client = TestClient(_raiser_app(app, HisFieldError("C001", ["patient_name"])))
    resp = client.get("/_test/raise")
    body = resp.json()
    assert set(body.keys()) == {"error_code", "detail", "case_id", "missing"}


# ---------------------------------------------------------------------------
# 4) 中间件：CORS / GZip
# ---------------------------------------------------------------------------
def test_cors_allows_loopback_origin(client: TestClient) -> None:
    resp = client.get("/cases/", headers={"Origin": "http://127.0.0.1:5173"})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"


def test_cors_blocks_foreign_origin(client: TestClient) -> None:
    resp = client.get("/cases/", headers={"Origin": "http://evil.example.com"})
    assert resp.status_code == 200
    assert "access-control-allow-origin" not in resp.headers


def test_cors_preflight_allows_post(client: TestClient) -> None:
    resp = client.options(
        "/api/analyse",
        headers={
            "Origin": "http://localhost:8080",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert resp.status_code == 200
    assert "POST" in resp.headers.get("access-control-allow-methods", "")


def test_gzip_compresses_large_response() -> None:
    """≥500 字节的响应走 gzip。"""
    probe = FastAPI()

    @probe.get("/big")
    def _big() -> Response:
        return Response(content="x" * 2000, media_type="text/plain")

    probe.add_middleware(SelectiveGZipMiddleware, minimum_size=_GZIP_MINIMUM_SIZE)
    resp = TestClient(probe).get("/big")
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    assert len(resp.content) == 2000


def test_gzip_exempts_events_path() -> None:
    """``/events`` 前缀放行：SSE 必须「事件一到就出」，不能被 zlib 缓冲。"""
    probe = FastAPI()

    @probe.get("/events/probe")
    def _events() -> Response:
        return Response(content="y" * 2000, media_type="text/event-stream")

    probe.add_middleware(SelectiveGZipMiddleware, minimum_size=_GZIP_MINIMUM_SIZE)
    resp = TestClient(probe).get("/events/probe")
    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers
    assert len(resp.content) == 2000


def test_selective_gzip_middleware_is_registered(app: FastAPI) -> None:
    assert any(m.cls is SelectiveGZipMiddleware for m in app.user_middleware)
    assert SelectiveGZipMiddleware.exempt_prefixes == ("/events",)


# ---------------------------------------------------------------------------
# 5) lifespan：审计表
# ---------------------------------------------------------------------------
def test_lifespan_creates_audit_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DICT_VERSION_DIR", str(tmp_path / "dict"))
    db_path = tmp_path / "audit.db"
    factory = AppFactory(
        config=AppConfig(),
        cases_dir=tmp_path / "cases",
        audit_log_db_path=db_path,
    )
    app = factory.build()

    with TestClient(app) as client:
        assert client.get("/docs").status_code == 200

    assert db_path.exists(), "lifespan 退出前应已建好审计库"
    conn = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "audit_log" in tables


# ---------------------------------------------------------------------------
# 6) 启动期配置校验
# ---------------------------------------------------------------------------
def test_missing_required_credential_fails_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺 HIS_NOTE_API_URL → 启动即失败（不是运行到一半才炸）。

    ``ConfigError`` 继承 ``ValueError``，在 pydantic 的 model_validator 里抛
    会被 pydantic v2 包成 ``ValidationError`` —— 这正是 ``app.py`` 两种都要
    接住的原因。
    """
    monkeypatch.setenv("HIS_NOTE_API_URL", "")
    with pytest.raises(ValidationError) as excinfo:
        AppConfig()
    assert "HIS_NOTE_API_URL" in str(excinfo.value)


def test_module_app_reports_missing_credential_in_plain_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实路径：清空凭据位 → 模块级构造给一句人话（SystemExit），不是裸堆栈。"""
    import mr_coding_copilot.app as app_module

    monkeypatch.setenv("HIS_NOTE_API_URL", "")
    reset_app_config_cache()
    try:
        with pytest.raises(SystemExit) as excinfo:
            app_module._build_module_app()
    finally:
        reset_app_config_cache()

    message = str(excinfo.value)
    assert "启动失败" in message
    assert "HIS_NOTE_API_URL" in message
    # 校验堆栈不该漏到用户面前
    assert "ValidationError" not in message


def test_module_app_converts_config_error_to_friendly_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """直接抛 ConfigError 的分支同样翻成 SystemExit。"""
    import mr_coding_copilot.app as app_module

    def _raise_config_error() -> AppConfig:
        raise ConfigError("HIS_NOTE_API_URL 是必填项")

    monkeypatch.setattr(app_module, "get_app_config", _raise_config_error)
    with pytest.raises(SystemExit) as excinfo:
        app_module._build_module_app()
    assert "启动失败" in str(excinfo.value)
    assert "HIS_NOTE_API_URL" in str(excinfo.value)
