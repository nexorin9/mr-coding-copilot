"""-------------------------------------------------------------------
tests/integration/test_routes.py · Task 17 验收
-------------------------------------------------------------------
验证 :class:`mr_coding_copilot.ui.routes.UiRoutes` 8 个 FastAPI 路由
在最小可跑环境下的 HTTP 行为契约:

- GET  /cases                   病案号列表页(扫描 cases_dir 下的 *_note.json)
- GET  /cases/{case_id}         4 栏详情页(HIS 成功 / 失败 两种路径)
- GET  /events/{case_id}        SSE 事件流(订阅 → publish → 客户端断线 unsubscribe)
- POST /api/analyse             启动 analyse Agent + 推 analyse_done
- POST /api/locate              启动 locate Agent + 推 locate_done
- POST /api/verify              启动 verify Agent + 推 verify_done
- POST /api/assign              编码员改码 + 写审计 + 推 audit_appended
- POST /api/submit              成功 → 200 推 submit_done;失败 → 502 推
                                submit_failed + 尝试 rollback 推
                                assign.rollback_done + audit_appended

**契约红线**(与项目主 README / CLAUDE.md 同步):

- 任一 POST 路由 body 含 PII 字段名 → 422(防泄漏)
- 任一 POST 路由 body 缺必填字段 → 422
- 失败路径(POST 病案首页库抛错)→ 502 + 推 submit_failed + 路由层尝试 rollback
- /events/{case_id} 走真实 SseBroker,客户端断线后 queue 必须被 unsubscribe

Mock 范围:4 Agent + 3 客户端(HisClient / DictClient / MrPageClient);SseBroker
与 AuditLog 走真实实例(内存 / 临时 SQLite),以保留 SSE 真实链路。
-------------------------------------------------------------------"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# conftest.py 已把 src/ 注入 sys.path
from mr_coding_copilot.ui.routes import UiRoutes, _PII_FIELD_NAMES  # noqa: E402
from mr_coding_copilot.schemas import (  # noqa: E402
    AuditLogEntry,
    CandidateICD,
    CandidatePhrase,
    CaseNote,
    DictVersionMeta,
    MRPage,
    SectionKind,
)
from mr_coding_copilot.sse.broker import SseBroker  # noqa: E402
from mr_coding_copilot.agents import AssignValidationError  # noqa: E402
from mr_coding_copilot.schemas import ICD_PATTERN  # noqa: E402


# ---------------------------------------------------------------------
# 事件循环 helper
# ---------------------------------------------------------------------
def _unsubscribe(broker: SseBroker, queue: asyncio.Queue) -> None:
    """在**独立事件循环**里注销 SSE 订阅者(同步测试用)。

    同步测试用 ``TestClient`` 发请求,请求跑在 Starlette portal 自己的事件
    循环里;测试回到主线程时,主线程往往已经没有 current event loop——
    Python 3.10 的 ``asyncio.get_event_loop()`` 找不到 loop 会直接抛
    ``RuntimeError: There is no current event loop in thread 'MainThread'``。

    ``SseBroker.unsubscribe`` 只做两件事:``async with self._lock`` 与
    ``queue.get_nowait()``。``asyncio.Lock.acquire`` 的**未争用**快路径不取
    loop(只有争用路径才 ``_get_loop()``),``asyncio.Queue.get_nowait`` 同样
    不取 loop,所以在一次性新建的 loop 上跑它是安全的。
    """
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(broker.unsubscribe(queue))
    finally:
        loop.close()


# ---------------------------------------------------------------------
# 路径常量 & 构造 helper
# ---------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_SRC = REPO_ROOT / "src"
TESTS_ROOT = REPO_ROOT / "tests"
FIXTURES_NOTES_DIR = TESTS_ROOT / "fixtures" / "notes"
FIXTURES_DICT_DIR = TESTS_ROOT / "fixtures" / "dict"


# ---------------------------------------------------------------------
# AuditLog:走真实临时 SQLite(避免 mock 不走主路径)
# ---------------------------------------------------------------------
def _make_audit_log(db_path: Path) -> Any:
    """构造一个真实 :class:`AuditLog` 实例(临时 SQLite)。

    :meth:`AuditLog.init` 是**唯一**执行建表 DDL 的入口,因此这里先用
    一个一次性实例把 ``audit_log`` 表建好,再把「已建表」的库交给调用方
    使用。建表与关闭都放在同一个 :func:`asyncio.run` 里,避免跨事件
    循环复用同一个 :class:`asyncio.Lock`。
    """
    from mr_coding_copilot.integrations.audit_log import AuditLog

    # AuditLog 自己负责建表;这里只确保 db_path 父目录存在
    db_path.parent.mkdir(parents=True, exist_ok=True)

    async def _bootstrap() -> None:
        bootstrap = AuditLog(str(db_path))
        await bootstrap.init()
        await bootstrap.close()

    asyncio.run(_bootstrap())
    return AuditLog(str(db_path))


# ---------------------------------------------------------------------
# Mock Agents
# ---------------------------------------------------------------------
def _make_mock_agents(sse_broker: SseBroker) -> dict[str, Any]:
    """构造 4 个 Agent mock;每个 run 方法都返回受控对象。"""
    # AnalyseAgent.run → list[CandidatePhrase]
    analyse = AsyncMock()
    analyse.run = AsyncMock(
        return_value=[
            CandidatePhrase(
                text="原发性高血压病三年",  # ≥8 chars
                section=SectionKind.DISCHARGE_SUMMARY,
            ),
            CandidatePhrase(
                text="冠状动脉粥样硬化性心脏病",
                section=SectionKind.DISCHARGE_SUMMARY,
            ),
        ]
    )
    # LocateAgent.run → list[CandidateICD]
    locate = AsyncMock()
    locate.run = AsyncMock(
        return_value=[
            CandidateICD(
                phrase="原发性高血压病三年",
                icd_code="I10",
                icd_name="原发性(特发性)高血压",
                dict_version="nhsa-icd10-2026-01",
                dict_hash_prefix="a1b2c3d4",
                confidence=0.9,
            ),
            CandidateICD(
                phrase="冠状动脉粥样硬化性心脏病",
                icd_code="I25.1",
                icd_name="动脉粥样硬化性心脏病",
                dict_version="nhsa-icd10-2026-01",
                dict_hash_prefix="a1b2c3d4",
                confidence=0.85,
            ),
        ]
    )
    # VerifyAgent.run → list[VerificationIssue]
    verify = AsyncMock()
    verify.run = AsyncMock(return_value=[])  # 默认无 issue;具体测试覆盖时再 set
    # AssignAgent.commit_change → AuditLogEntry(throw 与否具体测试覆盖)
    assign = AsyncMock()
    # 默认 commit_change 成功,返回一条 audit entry。
    # 校验口径与真实 AssignAgent.commit_change 保持一致(before==after 视为
    # 「没有变更不应记录」;before/after 必须匹配 ICD 正则),这样路由层的
    # 422 映射才是在真契约上被测,而不是在一条比真实实现更宽松的假路上。
    async def _commit(
        case_id: str, before: str, after: str, who: str, reason: str,
    ) -> AuditLogEntry:
        for field, value in (("before", before), ("after", after)):
            if not isinstance(value, str) or not value.strip():
                raise AssignValidationError(
                    f"commit_change.{field} 必填非空,实收 {value!r}"
                )
            if not re.match(ICD_PATTERN, value.strip()):
                raise AssignValidationError(
                    f"commit_change.{field}={value.strip()!r} 不符合 ICD 正则"
                )
        if before == after:
            raise AssignValidationError(
                f"commit_change.before == after == {before!r},没有变更不应记录"
            )
        return AuditLogEntry(
            case_id=case_id,
            who=who,
            when=datetime.now(tz=timezone.utc),
            before=before,
            after=after,
            reason=reason,
            agent_attribution="manual",
        )
    assign.commit_change = AsyncMock(side_effect=_commit)
    # rollback 成功路径
    async def _rollback(case_id: str, who: str) -> AuditLogEntry:
        return AuditLogEntry(
            case_id=case_id,
            who=who,
            when=datetime.now(tz=timezone.utc),
            before="E11.901",
            after="E11.901",
            reason="rollback_to_last_model",
            agent_attribution="manual",
        )
    assign.rollback = AsyncMock(side_effect=_rollback)
    return {"analyse": analyse, "locate": locate, "verify": verify, "assign": assign}


# ---------------------------------------------------------------------
# Mock Clients
# ---------------------------------------------------------------------
def _make_mock_his_client() -> Any:
    his = AsyncMock()
    his.fetch_case_note = AsyncMock(
        return_value=CaseNote(
            case_id="C001",
            fetched_at=datetime(2026, 10, 18, 9, 0, 0, tzinfo=timezone.utc),
            discharge_summary="出院诊断:原发性高血压,冠状动脉粥样硬化性心脏病",
            progress_note="病程中患者血压控制平稳,无明显胸痛发作。",
            surgery_note="",
            exam_findings="心电图示 ST 段压低。",
        )
    )
    return his


def _make_mock_dict_client() -> Any:
    dc = AsyncMock() if False else object()  # DictClient 是同步类;用 Mock
    from unittest.mock import MagicMock
    dc = MagicMock()
    dc.list_versions = MagicMock(
        return_value=[
            DictVersionMeta(
                version_id="nhsa-icd10-2026-01",
                sha256_prefix="a1b2c3d4",
                fetched_at=datetime(2026, 1, 15, 8, 0, 0, tzinfo=timezone.utc),
                entry_count=12345,
                source_url="https://example.invalid/nhsa-icd10-2026-01.json",
            ),
        ]
    )
    dc.search = MagicMock(return_value=[])
    return dc


def _make_mock_mr_page_client(ok: bool = True) -> Any:
    """构造 MrPageClient mock;``ok=True`` 时 submit 成功,``False`` 时抛错。"""
    from mr_coding_copilot.integrations.mr_page_client import MrPageSubmitError
    from mr_coding_copilot.schemas import SubmitResult
    mpc = AsyncMock()
    if ok:
        mpc.submit_mr_page = AsyncMock(
            return_value=SubmitResult(
                case_id="C001",
                dict_version="nhsa-icd10-2026-01",
                http_status=200,
                server_msg="ok",
                submitted_at=datetime(2026, 10, 18, 9, 30, 0, tzinfo=timezone.utc),
            )
        )
    else:
        mpc.submit_mr_page = AsyncMock(
            side_effect=MrPageSubmitError(
                "C001", "nhsa-icd10-2026-01", 502, "Bad Gateway",
            ),
        )
    return mpc


# ---------------------------------------------------------------------
# Fixture 工厂
# ---------------------------------------------------------------------
@pytest.fixture()
def sse_broker() -> SseBroker:
    return SseBroker()


@pytest.fixture()
def audit_db(tmp_path: Path) -> Path:
    return tmp_path / "audit.sqlite3"


@pytest.fixture()
def cases_dir(tmp_path: Path) -> Path:
    d = tmp_path / "notes"
    d.mkdir(parents=True, exist_ok=True)
    (d / "C001_note.json").write_text(
        json.dumps({"case_id": "C001", "summary": "高血压 + 冠心病"}),
        encoding="utf-8",
    )
    (d / "C002_note.json").write_text(
        json.dumps({"case_id": "C002", "summary": "糖尿病"}),
        encoding="utf-8",
    )
    (d / "ignored.txt").write_text("not a note", encoding="utf-8")
    return d


@pytest.fixture()
def ui_routes(
    sse_broker: SseBroker,
    audit_db: Path,
    cases_dir: Path,
) -> UiRoutes:
    """构造一个完整 UiRoutes(全部 mock / 真实内存,无外发)。"""
    audit_log = _make_audit_log(audit_db)
    his = _make_mock_his_client()
    dict_client = _make_mock_dict_client()
    mr_page = _make_mock_mr_page_client(ok=True)
    agents = _make_mock_agents(sse_broker)
    # model_gateway 在本测试里不真用;给一个 None 占位即可(routes 不会主动调它)
    model_gateway: Any = None
    # 构造最小 AppConfig(只用其字段引用;实际路由层只读 cases_dir / list_versions)
    from types import SimpleNamespace
    app_config = SimpleNamespace(
        HIS_NOTE_API_URL="http://his.invalid",
        HIS_NOTE_API_KEY="",
        MR_PAGE_API_URL="http://mr.invalid",
        MR_PAGE_API_TOKEN="",
        DICT_VERSION_DIR=str(FIXTURES_DICT_DIR),
        OPENAI_BASE_URL="",
        OPENAI_API_KEY="",
        OPENAI_MODEL="",
        cms_fallback_active=False,
    )
    return UiRoutes(
        app_config=app_config,
        model_gateway=model_gateway,
        audit_log=audit_log,
        sse_broker=sse_broker,
        his_client=his,
        dict_client=dict_client,
        mr_page_client=mr_page,
        analyse_agent=agents["analyse"],
        locate_agent=agents["locate"],
        verify_agent=agents["verify"],
        assign_agent=agents["assign"],
        cases_dir=cases_dir,
    )


@pytest.fixture()
def app(ui_routes: UiRoutes) -> FastAPI:
    a = FastAPI()
    a.include_router(ui_routes.router())
    return a


@pytest.fixture()
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


# ===================================================================
# Part A · GET /cases(列表页)
# ===================================================================
class TestListCases:
    def test_returns_200(self, client: TestClient) -> None:
        r = client.get("/cases")
        assert r.status_code == 200

    def test_returns_html(self, client: TestClient) -> None:
        r = client.get("/cases")
        ct = r.headers.get("content-type", "")
        assert "text/html" in ct

    def test_lists_case_ids_from_dir(self, client: TestClient) -> None:
        r = client.get("/cases")
        body = r.text
        # C001 / C002 都在 *_note.json 文件名里
        assert "C001" in body
        assert "C002" in body
        # ignored.txt 不应被识别为 case_id(只是出现 C001 / C002 即可,不要 fail)
        # 也没有 case_id = "ignored"

    def test_inherits_dict_status(self, client: TestClient) -> None:
        r = client.get("/cases")
        body = r.text
        # base.html 顶部应有字典状态栏
        assert "dict-status" in body or "字典版本" in body

    def test_case_id_query_redirects_to_detail(self, client: TestClient) -> None:
        # base.html 顶部「导入病案号」表单提交到 /cases/?case_id=xxx
        r = client.get("/cases", params={"case_id": "C001"}, follow_redirects=False)
        assert r.status_code == 307
        assert r.headers.get("location") == "/cases/C001"

    def test_case_id_query_reaches_4_columns(self, client: TestClient) -> None:
        r = client.get("/cases", params={"case_id": "C001"})
        assert r.status_code == 200
        for col_id in ("col_analyse", "col_locate", "col_verify", "col_assign"):
            assert f'id="{col_id}"' in r.text

    def test_invalid_case_id_returns_422(self, client: TestClient) -> None:
        r = client.get("/cases", params={"case_id": "../../etc/passwd"})
        assert r.status_code == 422

    def test_empty_cases_dir_renders_blank(self, tmp_path: Path) -> None:
        # 临时构造一个空 cases_dir
        empty_dir = tmp_path / "empty_notes"
        empty_dir.mkdir(parents=True, exist_ok=True)
        audit_db = tmp_path / "audit.sqlite3"
        sse = SseBroker()
        audit_log = _make_audit_log(audit_db)
        his = _make_mock_his_client()
        dict_client = _make_mock_dict_client()
        mr_page = _make_mock_mr_page_client()
        agents = _make_mock_agents(sse)
        from types import SimpleNamespace
        cfg = SimpleNamespace(
            HIS_NOTE_API_URL="x", HIS_NOTE_API_KEY="",
            MR_PAGE_API_URL="y", MR_PAGE_API_TOKEN="",
            DICT_VERSION_DIR="z", OPENAI_BASE_URL="", OPENAI_API_KEY="", OPENAI_MODEL="",
        )
        uir = UiRoutes(
            app_config=cfg, model_gateway=None, audit_log=audit_log,
            sse_broker=sse, his_client=his, dict_client=dict_client,
            mr_page_client=mr_page,
            analyse_agent=agents["analyse"], locate_agent=agents["locate"],
            verify_agent=agents["verify"], assign_agent=agents["assign"],
            cases_dir=empty_dir,
        )
        a = FastAPI()
        a.include_router(uir.router())
        c = TestClient(a)
        r = c.get("/cases")
        assert r.status_code == 200


# ===================================================================
# Part B · GET /cases/{case_id}(4 栏详情页)
# ===================================================================
class TestCasePage:
    def test_returns_200(self, client: TestClient) -> None:
        r = client.get("/cases/C001")
        assert r.status_code == 200

    def test_renders_4_columns(self, client: TestClient) -> None:
        r = client.get("/cases/C001")
        body = r.text
        for col_id in ("col_analyse", "col_locate", "col_verify", "col_assign"):
            assert f'id="{col_id}"' in body, f"case 详情页缺 4 栏 id: {col_id}"

    def test_includes_sse_js(self, client: TestClient) -> None:
        r = client.get("/cases/C001")
        assert "/static/sse.js" in r.text

    def test_dict_status_inherited(self, client: TestClient) -> None:
        r = client.get("/cases/C001")
        body = r.text
        assert "字典版本" in body
        # 注入的字典版本号应回显
        assert "nhsa-icd10-2026-01" in body
        # 哈希前缀
        assert "a1b2c3d4" in body

    def test_his_failure_returns_200_with_placeholder(
        self, ui_routes: UiRoutes, app: FastAPI,
    ) -> None:
        # 让 his_client.fetch_case_note 抛错 → 路由层降级占位 note
        from mr_coding_copilot.integrations.his_client import HisClientError
        ui_routes.his_client.fetch_case_note = AsyncMock(
            side_effect=HisClientError("HIS 502"),
        )
        c = TestClient(app)
        r = c.get("/cases/C001")
        assert r.status_code == 200
        body = r.text
        # 占位文案
        assert "暂无病程数据" in body or "占位" in body

    def test_audit_entries_rendered_when_present(
        self, ui_routes: UiRoutes, app: FastAPI, audit_db: Path,
    ) -> None:
        # 直接往 audit_db 写一条历史记录,然后访问 case 页应能渲染
        from mr_coding_copilot.integrations.audit_log import AuditLog

        async def _seed() -> None:
            log = AuditLog(str(audit_db))
            await log.init()
            await log.append(
                AuditLogEntry(
                    case_id="C001", who="coder_001",
                    when=datetime(2026, 10, 18, 8, 0, 0, tzinfo=timezone.utc),
                    before="I10", after="I10.1", reason="编码员修正主诊断",
                    agent_attribution="manual",
                )
            )
            await log.close()

        asyncio.run(_seed())
        c = TestClient(app)
        r = c.get("/cases/C001")
        body = r.text
        assert "audit-item" in body
        assert "I10" in body
        assert "coder_001" in body


# ===================================================================
# SSE 测试辅助
# ===================================================================
# 为什么不用 TestClient 直接读 SSE 流:
#   Starlette TestClient 会把整条响应体缓冲下来,只有在响应**结束**之后
#   才投递 http.disconnect;而 /events 是一条不主动结束的流,因此在
#   TestClient 里读它会一直阻塞到 sse_max_seconds(生产默认 900s)。
#   故本文件分三层验证:
#     ① HTTP 层:用「短命」实例(很短 sse_max_seconds)验证状态码 / 响应头;
#     ② 帧格式层:直接驱动 StreamingResponse.body_iterator,断言 SSE 帧格式;
#     ③ 生命周期层:断言流结束后从 broker 退订。
# ===================================================================
class _StubRequest:
    """最小 Request 替身:SSE 生成器只需要 ``is_disconnected()``。"""

    async def is_disconnected(self) -> bool:
        return False


def _short_lived_ui_routes(base: UiRoutes, **overrides: Any) -> UiRoutes:
    """基于 fixture 的 UiRoutes 造一个「短命」副本(SSE 很快自己收尾)。"""
    kwargs: dict[str, Any] = {
        "app_config": base.app_config,
        "model_gateway": base.model_gateway,
        "audit_log": base.audit_log,
        "sse_broker": base.sse_broker,
        "his_client": base.his_client,
        "dict_client": base.dict_client,
        "mr_page_client": base.mr_page_client,
        "analyse_agent": base.analyse_agent,
        "locate_agent": base.locate_agent,
        "verify_agent": base.verify_agent,
        "assign_agent": base.assign_agent,
        "cases_dir": base.cases_dir,
        "sse_max_seconds": 0.4,
        "sse_ping_interval": 0.1,
        "sse_poll_interval": 0.05,
        "sse_disconnect_probe_seconds": 0.05,
    }
    kwargs.update(overrides)
    return UiRoutes(**kwargs)


def _first_data_json(body: bytes) -> dict:
    """从 SSE 文本里取出第一条 ``data: `` 行的 JSON。"""
    for line in body.decode("utf-8").split("\n"):
        if line.startswith("data: "):
            return json.loads(line[len("data: "):])
    raise AssertionError(f"SSE 文本里没有 data: 行: {body[:300]!r}")


# ===================================================================
# Part C · GET /events/{case_id}(SSE 实时事件流)
# ===================================================================
class TestSseEvents:
    def test_http_stream_headers(self, ui_routes: UiRoutes) -> None:
        """HTTP 层:短命实例应返回 200 + 正确的 SSE 响应头。"""
        short = _short_lived_ui_routes(ui_routes)
        app = FastAPI()
        app.include_router(short.router())
        c = TestClient(app)
        r = c.get("/events/C001")
        assert r.status_code == 200
        assert "text/event-stream" in r.headers.get("content-type", "")
        assert r.headers.get("cache-control") == "no-cache"
        assert r.headers.get("x-accel-buffering") == "no"
        assert b": connected" in r.content

    async def test_frame_carries_event_type_and_data(
        self, ui_routes: UiRoutes, sse_broker: SseBroker,
    ) -> None:
        """帧格式层:broker.publish → SSE 帧,type 与 data 都在 JSON 顶层。"""
        response = await ui_routes.sse_events("C001", _StubRequest())
        assert response.media_type == "text/event-stream"
        it = response.body_iterator
        # 第一帧必须是连接提示注释
        first = await it.__anext__()
        assert first == b": connected\n\n"
        # 推一条事件,应被序列化成 "data: {json}\n\n"
        await sse_broker.publish(
            "analyse_done", {"case_id": "C001", "count": 2, "phrases": []},
        )
        frame = await asyncio.wait_for(it.__anext__(), timeout=5.0)
        assert frame.startswith(b"data: "), f"不是 data 帧: {frame!r}"
        payload = _first_data_json(frame)
        # 前端 sse.js 按 ev.type 分派、按 ev.data 渲染,两者都必须在顶层
        assert payload["type"] == "analyse_done"
        assert payload["data"]["case_id"] == "C001"
        await it.aclose()

    async def test_unsubscribe_when_stream_ends(
        self, ui_routes: UiRoutes, sse_broker: SseBroker,
    ) -> None:
        """生命周期层:流结束(达到 sse_max_events)后应从 broker 退订。"""
        short = _short_lived_ui_routes(ui_routes, sse_max_events=1)
        baseline = sse_broker.subscriber_count()
        response = await short.sse_events("C001", _StubRequest())
        assert sse_broker.subscriber_count() == baseline + 1
        it = response.body_iterator
        await it.__anext__()  # b": connected\n\n"
        await sse_broker.publish("analyse_done", {"case_id": "C001"})
        frame = await asyncio.wait_for(it.__anext__(), timeout=5.0)
        assert b"data:" in frame
        tail = await asyncio.wait_for(it.__anext__(), timeout=5.0)
        assert tail == b": closed\n\n"
        with pytest.raises(StopAsyncIteration):
            await it.__anext__()
        # 生成器收尾时应已 unsubscribe
        assert sse_broker.subscriber_count() == baseline


# ===================================================================
# Part D · POST /api/analyse
# ===================================================================
class TestApiAnalyse:
    def test_returns_phrases_list(self, client: TestClient) -> None:
        r = client.post("/api/analyse", json={"case_id": "C001"})
        assert r.status_code == 200
        body = r.json()
        assert body["case_id"] == "C001"
        assert body["count"] == 2
        assert isinstance(body["phrases"], list)
        assert body["phrases"][0]["text"] == "原发性高血压病三年"

    def test_calls_analyse_agent(self, client: TestClient, ui_routes: UiRoutes) -> None:
        client.post("/api/analyse", json={"case_id": "C001"})
        ui_routes.analyse_agent.run.assert_awaited_once()

    def test_publishes_analyse_done_sse(
        self, client: TestClient, sse_broker: SseBroker,
    ) -> None:
        # 订阅,然后 POST,验证 broker 上有事件
        queue = sse_broker.subscribe()
        try:
            client.post("/api/analyse", json={"case_id": "C001"})
            # broker 是异步的,需要给点时间让 publish 落盘
            import time
            time.sleep(0.1)
            # queue 现在应该至少有一条事件
            event = queue.get_nowait()
            assert event["type"] == "analyse_done"
            assert event["data"]["case_id"] == "C001"
            assert event["data"]["count"] == 2
        finally:
            _unsubscribe(sse_broker, queue)

    def test_missing_case_id_returns_422(self, client: TestClient) -> None:
        r = client.post("/api/analyse", json={})
        assert r.status_code == 422

    def test_pii_field_rejected(self, client: TestClient) -> None:
        r = client.post(
            "/api/analyse",
            json={"case_id": "C001", "patient_name": "张三"},
        )
        assert r.status_code == 422
        assert "PII" in r.json()["detail"] or "禁入" in r.json()["detail"]


# ===================================================================
# Part E · POST /api/locate
# ===================================================================
class TestApiLocate:
    def test_returns_candidates_list(self, client: TestClient) -> None:
        r = client.post(
            "/api/locate",
            json={
                "phrases": ["原发性高血压", "冠心病"],
                "dict_version": "nhsa-icd10-2026-01",
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 2
        assert body["candidates"][0]["icd_code"] == "I10"

    def test_calls_locate_agent(self, client: TestClient, ui_routes: UiRoutes) -> None:
        client.post(
            "/api/locate",
            json={"phrases": ["高血压"], "dict_version": "v1"},
        )
        ui_routes.locate_agent.run.assert_awaited_once()
        # 确认传入的 phrases 与 dict_version 一致
        call_args = ui_routes.locate_agent.run.await_args
        assert call_args.args[0] == ["高血压"]
        assert call_args.args[1] == "v1"

    def test_publishes_locate_done_sse(
        self, client: TestClient, sse_broker: SseBroker,
    ) -> None:
        queue = sse_broker.subscribe()
        try:
            client.post(
                "/api/locate",
                json={"phrases": ["高血压"], "dict_version": "v1"},
            )
            import time
            time.sleep(0.1)
            event = queue.get_nowait()
            assert event["type"] == "locate_done"
            assert event["data"]["dict_version"] == "v1"
            assert event["data"]["count"] == 2
        finally:
            _unsubscribe(sse_broker, queue)

    def test_empty_phrases_returns_422(self, client: TestClient) -> None:
        r = client.post(
            "/api/locate", json={"phrases": [], "dict_version": "v1"},
        )
        assert r.status_code == 422

    def test_missing_dict_version_returns_422(self, client: TestClient) -> None:
        r = client.post("/api/locate", json={"phrases": ["x"]})
        assert r.status_code == 422


# ===================================================================
# Part F · POST /api/verify
# ===================================================================
class TestApiVerify:
    def test_returns_issues_list(
        self, client: TestClient, ui_routes: UiRoutes,
    ) -> None:
        # 覆盖默认 verify agent 的返回值:返回 2 条 issue(1 error + 1 warning)
        from mr_coding_copilot.schemas import VerificationIssue
        ui_routes.verify_agent.run = AsyncMock(
            return_value=[
                VerificationIssue(
                    case_id="C001", rule_id="primary_unique", severity="error",
                    message="主诊断与其他诊断冲突",
                    suggestion="确认主诊断后重新提交",
                ),
                VerificationIssue(
                    case_id="C001", rule_id="primary_op_unique", severity="warning",
                    message="主操作未填",
                    suggestion="补填主要操作 ICD-9-CM-3",
                ),
            ]
        )
        r = client.post(
            "/api/verify",
            json={
                "case_id": "C001",
                "candidates": [
                    {
                        "phrase": "原发性高血压病三年",
                        "icd_code": "I10",
                        "icd_name": "原发性(特发性)高血压",
                        "dict_version": "nhsa-icd10-2026-01",
                        "dict_hash_prefix": "a1b2c3d4",
                        "confidence": 0.9,
                    },
                ],
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 2
        assert body["error_count"] == 1
        assert body["warning_count"] == 1
        # 5 条规则 id 取自 spec 的规则名册,不是随意编号
        assert {i["rule_id"] for i in body["issues"]} == {
            "primary_unique", "primary_op_unique",
        }
        # 每条 issue 必须带可执行的整改建议(前端第 3 栏直接渲染)
        assert all(i["suggestion"] for i in body["issues"])

    def test_calls_verify_agent(
        self, client: TestClient, ui_routes: UiRoutes,
    ) -> None:
        client.post(
            "/api/verify",
            json={"case_id": "C001", "candidates": []},
        )
        ui_routes.verify_agent.run.assert_awaited_once()

    def test_publishes_verify_done_sse(
        self, client: TestClient, sse_broker: SseBroker,
    ) -> None:
        queue = sse_broker.subscribe()
        try:
            client.post(
                "/api/verify",
                json={"case_id": "C001", "candidates": []},
            )
            import time
            time.sleep(0.1)
            event = queue.get_nowait()
            assert event["type"] == "verify_done"
            assert event["data"]["case_id"] == "C001"
        finally:
            _unsubscribe(sse_broker, queue)

    def test_invalid_candidate_returns_422(self, client: TestClient) -> None:
        r = client.post(
            "/api/verify",
            json={
                "case_id": "C001",
                "candidates": [{"code": "BAD"}],  # 缺 name/chapter 等必填
            },
        )
        assert r.status_code == 422


# ===================================================================
# Part G · POST /api/assign(编码员改码 + 审计 + SSE)
# ===================================================================
class TestApiAssign:
    def test_commit_returns_entry(self, client: TestClient) -> None:
        r = client.post(
            "/api/assign",
            json={
                "case_id": "C001",
                "before": "I10",
                "after": "E11.9",
                "who": "coder_001",
                "reason": "编码员确认主诊断",
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert "entry" in body
        assert body["entry"]["case_id"] == "C001"
        assert body["entry"]["before"] == "I10"
        assert body["entry"]["after"] == "E11.9"
        assert body["entry"]["who"] == "coder_001"
        assert body["entry"]["agent_attribution"] == "manual"

    def test_calls_assign_agent(self, client: TestClient, ui_routes: UiRoutes) -> None:
        client.post(
            "/api/assign",
            json={
                "case_id": "C001",
                "before": "I10",
                "after": "E11.9",
                "who": "coder_001",
                "reason": "x",
            },
        )
        ui_routes.assign_agent.commit_change.assert_awaited_once()

    def test_publishes_audit_appended_sse(
        self, client: TestClient, sse_broker: SseBroker,
    ) -> None:
        queue = sse_broker.subscribe()
        try:
            client.post(
                "/api/assign",
                json={
                    "case_id": "C001",
                    "before": "I10",
                    "after": "E11.9",
                    "who": "coder_001",
                    "reason": "test",
                },
            )
            import time
            time.sleep(0.1)
            event = queue.get_nowait()
            assert event["type"] == "audit_appended"
            assert event["data"]["case_id"] == "C001"
            assert event["data"]["who"] == "coder_001"
            assert event["data"]["reason"] == "test"
        finally:
            _unsubscribe(sse_broker, queue)

    def test_writes_to_audit_log(
        self, client: TestClient, ui_routes: UiRoutes, audit_db: Path,
    ) -> None:
        # 审计落库由 AssignAgent 独家负责（路由层不重复写），因此这里换上
        # **真实** AssignAgent 走主路径，而不是只验一个 mock 的返回值。
        from mr_coding_copilot.agents import AssignAgent

        ui_routes.assign_agent = AssignAgent(
            model_gateway=None,
            audit_log=ui_routes.audit_log,
            dict_client=None,
            sse_broker=ui_routes.sse_broker,
        )
        r = client.post(
            "/api/assign",
            json={
                "case_id": "C001",
                "before": "I10",
                "after": "E11.9",
                "who": "coder_007",
                "reason": "smoke",
            },
        )
        assert r.status_code == 200
        assert r.json()["entry"]["after"] == "E11.9"
        # 直接查 SQLite 验证
        conn = sqlite3.connect(str(audit_db))
        try:
            rows = conn.execute(
                "SELECT case_id, who, before, after, reason FROM audit_log "
                "WHERE case_id = ?",
                ("C001",),
            ).fetchall()
        finally:
            conn.close()
        assert len(rows) == 1
        assert rows[0][0] == "C001"
        assert rows[0][1] == "coder_007"
        assert rows[0][2] == "I10"
        assert rows[0][3] == "E11.9"
        assert rows[0][4] == "smoke"

    def test_before_equals_after_returns_422(
        self, client: TestClient,
    ) -> None:
        # before == after：没有变更不应记审计 → 422
        r = client.post(
            "/api/assign",
            json={
                "case_id": "C001",
                "before": "I10",
                "after": "I10",
                "who": "coder_001",
                "reason": "x",
            },
        )
        assert r.status_code == 422

    def test_non_icd_code_returns_422(self, client: TestClient) -> None:
        # before / after 必须匹配 ICD 正则，否则 422（不是 500）
        r = client.post(
            "/api/assign",
            json={
                "case_id": "C001",
                "before": "BAD-CODE",
                "after": "E11.9",
                "who": "coder_001",
                "reason": "x",
            },
        )
        assert r.status_code == 422

    def test_missing_field_returns_422(self, client: TestClient) -> None:
        r = client.post(
            "/api/assign",
            json={"case_id": "C001", "before": "I10"},  # 缺 after/who/reason
        )
        assert r.status_code == 422

    def test_pii_field_rejected(self, client: TestClient) -> None:
        r = client.post(
            "/api/assign",
            json={
                "case_id": "C001",
                "before": "I10",
                "after": "E11.9",
                "who": "coder_001",
                "reason": "x",
                "phone": "13800000000",  # PII
            },
        )
        assert r.status_code == 422


# ===================================================================
# Part H · POST /api/submit(成功路径)
# ===================================================================
class TestApiSubmitSuccess:
    def _valid_mr_page_payload(self) -> dict[str, Any]:
        # 严格对齐 MRPage（extra="forbid"）：字段名与 schemas.py 一致，
        # 多一个键少一个必填项都会被 422 挡掉。
        return {
            "case_id": "C001",
            "dict_version": "nhsa-icd10-2026-01",
            "dict_hash_prefix": "a1b2c3d4",
            "primary_dx": "I10",
            "other_dx": ["I25.1", "E11.901"],
            "primary_op": "00.66",
            "other_op": [],
            "admitted_condition": "高血压入院",
            "discharge_mode": "好转",
            "injury_code": "",
            "path_dx": "",
            "autopsy_flag": False,
            "rescue_count": 0,
            "ventilator_hours": 0,
            "is_primary_unique": True,
            "coder_id": "coder_001",
        }

    def test_submit_returns_200(self, client: TestClient) -> None:
        r = client.post("/api/submit", json=self._valid_mr_page_payload())
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["case_id"] == "C001"
        assert body["http_status"] == 200

    def test_calls_mr_page_client(self, client: TestClient, ui_routes: UiRoutes) -> None:
        client.post("/api/submit", json=self._valid_mr_page_payload())
        ui_routes.mr_page_client.submit_mr_page.assert_awaited_once()

    def test_publishes_submit_done_sse(
        self, client: TestClient, sse_broker: SseBroker,
    ) -> None:
        queue = sse_broker.subscribe()
        try:
            client.post("/api/submit", json=self._valid_mr_page_payload())
            import time
            time.sleep(0.1)
            event = queue.get_nowait()
            assert event["type"] == "submit_done"
            assert event["data"]["case_id"] == "C001"
            assert event["data"]["dict_version"] == "nhsa-icd10-2026-01"
        finally:
            _unsubscribe(sse_broker, queue)

    def test_invalid_mr_page_returns_422(self, client: TestClient) -> None:
        # 缺必填字段 primary_dx
        r = client.post(
            "/api/submit",
            json={"case_id": "C001"},
        )
        assert r.status_code == 422

    def test_pii_field_rejected(self, client: TestClient) -> None:
        payload = self._valid_mr_page_payload()
        payload["patient_name"] = "张三"  # 触发 PII 拒绝
        r = client.post("/api/submit", json=payload)
        assert r.status_code == 422


# ===================================================================
# Part I · POST /api/submit(失败路径 + 回滚)
# ===================================================================
class TestApiSubmitFailureRollback:
    def _valid_mr_page_payload(self) -> dict[str, Any]:
        # 与 TestApiSubmitSuccess 同口径：合法 MRPage 载荷
        return {
            "case_id": "C001",
            "dict_version": "nhsa-icd10-2026-01",
            "dict_hash_prefix": "a1b2c3d4",
            "primary_dx": "I10",
            "other_dx": ["I25.1"],
            "primary_op": "00.66",
            "other_op": [],
            "admitted_condition": "高血压入院",
            "discharge_mode": "好转",
            "injury_code": "",
            "path_dx": "",
            "autopsy_flag": False,
            "rescue_count": 0,
            "ventilator_hours": 0,
            "is_primary_unique": True,
            "coder_id": "coder_001",
        }

    def test_submit_failure_returns_502(
        self, ui_routes: UiRoutes, app: FastAPI,
    ) -> None:
        # 替换 mr_page_client 为失败版
        ui_routes.mr_page_client = _make_mock_mr_page_client(ok=False)
        c = TestClient(app)
        r = c.post("/api/submit", json=self._valid_mr_page_payload())
        assert r.status_code == 502
        body = r.json()
        assert body["ok"] is False
        assert "error" in body

    def test_submit_failure_publishes_submit_failed(
        self, ui_routes: UiRoutes, app: FastAPI, sse_broker: SseBroker,
    ) -> None:
        ui_routes.mr_page_client = _make_mock_mr_page_client(ok=False)
        c = TestClient(app)
        queue = sse_broker.subscribe()
        try:
            c.post("/api/submit", json=self._valid_mr_page_payload())
            import time
            time.sleep(0.1)
            event = queue.get_nowait()
            assert event["type"] == "submit_failed"
            assert event["data"]["case_id"] == "C001"
            assert "error" in event["data"]
        finally:
            _unsubscribe(sse_broker, queue)

    def test_submit_failure_attempts_rollback(
        self, ui_routes: UiRoutes, app: FastAPI,
    ) -> None:
        ui_routes.mr_page_client = _make_mock_mr_page_client(ok=False)
        c = TestClient(app)
        r = c.post("/api/submit", json=self._valid_mr_page_payload())
        # rollback 应被调
        ui_routes.assign_agent.rollback.assert_awaited_once()
        body = r.json()
        assert body["rolled_back"] is True
        assert body["rollback_entry"] is not None
        assert body["rollback_entry"]["reason"] == "rollback_to_last_model"

    def test_submit_failure_publishes_rollback_done_sse(
        self, ui_routes: UiRoutes, app: FastAPI, sse_broker: SseBroker,
    ) -> None:
        ui_routes.mr_page_client = _make_mock_mr_page_client(ok=False)
        c = TestClient(app)
        queue = sse_broker.subscribe()
        try:
            c.post("/api/submit", json=self._valid_mr_page_payload())
            import time
            time.sleep(0.1)
            # 至少有 submit_failed + assign.rollback_done + audit_appended
            # 顺序取决于内部实现
            events: list[dict[str, Any]] = []
            while True:
                try:
                    events.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            types = [e["type"] for e in events]
            assert "submit_failed" in types
            assert "assign.rollback_done" in types
            assert "audit_appended" in types
        finally:
            _unsubscribe(sse_broker, queue)

    def test_submit_failure_no_model_state_skip_rollback(
        self, ui_routes: UiRoutes, app: FastAPI,
    ) -> None:
        # 替换 assign_agent.rollback 让它抛 AssignRollbackError
        from mr_coding_copilot.agents import AssignRollbackError
        ui_routes.mr_page_client = _make_mock_mr_page_client(ok=False)
        ui_routes.assign_agent.rollback = AsyncMock(
            side_effect=AssignRollbackError("no model state"),
        )
        c = TestClient(app)
        r = c.post("/api/submit", json=self._valid_mr_page_payload())
        # 仍然 502(业务失败),但 rolled_back=False
        assert r.status_code == 502
        body = r.json()
        assert body["ok"] is False
        assert body["rolled_back"] is False
        assert body["rollback_entry"] is None


# ===================================================================
# Part J · PII 黑名单契约
# ===================================================================
class TestPiiRejection:
    @pytest.mark.parametrize("pii_field", list(_PII_FIELD_NAMES))
    def test_assign_rejects_each_pii_field(
        self, client: TestClient, pii_field: str,
    ) -> None:
        # 其余字段全部合法（真实改码），确保 422 只可能由 PII 黑名单触发
        r = client.post(
            "/api/assign",
            json={
                "case_id": "C001",
                "before": "I10",
                "after": "E11.9",
                "who": "coder_001",
                "reason": "x",
                pii_field: "sensitive_value",
            },
        )
        assert r.status_code == 422, (
            f"路由未拒绝 PII 字段: {pii_field}"
        )

    def test_pii_field_names_list_non_empty(self) -> None:
        # 防止后续被无意清空
        assert len(_PII_FIELD_NAMES) >= 5
        for essential in ("patient_name", "id_card", "phone"):
            assert essential in _PII_FIELD_NAMES
