"""UI 路由 —— 浏览器 4 栏协同审核工作台的 HTTP 入口。

本模块只承担 8 个 HTTP 路由的薄层职责：

- GET  /cases                 病案号列表页（基于 ``cases_dir`` 扫描 .json 病程文件）
- GET  /cases/{case_id}       单病案 4 栏详情页（先 HIS 拉病程 + 草稿/审计展示）
- GET  /events/{case_id}      SSE 实时事件流（``text/event-stream`` 协议）
- POST /api/analyse           启动 Analyse Agent 抽候选诊断短语
- POST /api/locate            启动 Locate Agent 把短语映射到候选 ICD
- POST /api/verify            启动 Verify Agent 跑 5 条跨字段规则
- POST /api/assign            编码员在 UI 敲定改码 → AuditLog 落库 + SSE 推送
- POST /api/submit            POST 病案首页库 → 成功 200 / 失败回滚 + SSE 推送
- POST /api/rollback          编码员「一键回滚到最后模型草稿」→ assign.rollback + SSE 推送

所有 8 个路由都**不**直接持有全局单例；测试时构造新实例注入替身即可。安全/反
PII 契约：路由层**不**接收也不回传 ``patient_name / id_card / phone`` 等 PII 字
段，case_id 之外的患者标识全部禁入 body（落库请求体内若出现则 422 拒绝）。

设计要点：

- ``UiRoutes`` 不挂载到 FastAPI app；调用方拿到 :meth:`router` 后自行
  ``app.include_router(ui.router())`` 或 ``app.include_router(ui.router, prefix=...)``。
- 模板由本模块自管 :class:`jinja2.Environment`（指向 ``mr_coding_copilot/ui/templates``），
  不污染其他包的全局 Jinja env。
- SSE 走 :class:`SseBroker.subscribe` 拿 :class:`asyncio.Queue`，按
  ``data: {json}\\n\\n`` 文本协议逐条 yield；客户端断线由 FastAPI 取消信号触发
  :meth:`SseBroker.unsubscribe`。
- :meth:`_normalize_note_for_template` 把 :class:`CaseNote` 4 段病程转成
  ``note.sections`` 列表（每段带占位 ``extracted_phrases=[]``，等待
  ``analyse_done`` SSE 推短语后由前端自行填入第 1 栏）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, AsyncGenerator, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from jinja2 import Environment, FileSystemLoader
from pydantic import ValidationError

from ..agents import (
    AssignAgent,
    AssignRollbackError,
    AssignValidationError,
    AnalyseAgent,
    LocateAgent,
    VerifyAgent,
)
from ..integrations import (
    AuditLog,
    DictClient,
    DictClientError,
    HisClient,
    HisClientError,
    MrPageClient,
)
from ..schemas import (
    CaseNote,
    DictVersionMeta,
    MRPage,
)
from ..sse.broker import SseBroker

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# 模板路径解析:不依赖 cwd,直接定位本包内 templates/
# ----------------------------------------------------------------------
_PACKAGE_DIR: Path = Path(__file__).resolve().parent
_TEMPLATES_DIR: Path = _PACKAGE_DIR / "templates"

# 12 项 PII / 强敏感字段名(路由层 body 校验 + 拒绝,只允许 case_id 之外的结构化字段)
_PII_FIELD_NAMES: frozenset[str] = frozenset({
    "patient_name",
    "id_card",
    "phone",
    "身份证",
    "姓名",
    "电话",
    "mobile",
    "name",
    "ssn",
})


def _build_jinja_env() -> Environment:
    """构造一个隔离的 Jinja 环境(只读本包 templates/ 目录)。

    autoescape=False:院内部署,数据流已在 schema 层 + Agent 层做过校验,
    不要再因 HTML 转义破坏表格/JSON 展示。
    """
    return Environment(
        loader=FileSystemLoader(str(_TEMPLATES_DIR)),
        autoescape=False,
    )


class UiRoutes:
    """8 路由薄层 —— 浏览器 4 栏协同审核工作台 HTTP 入口。

    Attributes:
        app_config:  :class:`AppConfig` 实例(HIS / MR_PAGE / OPENAI_* 凭据位)。
        model_gateway: OpenAI-compatible 模型网关(可空,空时 Agent 走降级)。
        audit_log:    :class:`AuditLog`(可空,空时审计改走 debug 日志)。
        sse_broker:   :class:`SseBroker`(可空,空时前端不收实时推送)。
        his_client:   :class:`HisClient`(必填,/cases/{case_id} 路由用它取病程)。
        dict_client:  :class:`DictClient`(可空,/api/locate 路由依赖其 search())。
        mr_page_client: :class:`MrPageClient`(必填,/api/submit 路由用它落库)。
        analyse_agent / locate_agent / verify_agent / assign_agent: 4-Agent 实例。
        cases_dir:    病程 JSON 目录路径(GET /cases 列表页的扫描源)。
    """

    def __init__(
        self,
        app_config: Any,
        model_gateway: Any,
        audit_log: Optional[AuditLog],
        sse_broker: SseBroker,
        his_client: HisClient,
        dict_client: Optional[DictClient],
        mr_page_client: MrPageClient,
        analyse_agent: AnalyseAgent,
        locate_agent: LocateAgent,
        verify_agent: VerifyAgent,
        assign_agent: AssignAgent,
        cases_dir: Path,
        sse_max_seconds: float = 900.0,
        sse_max_events: Optional[int] = None,
        sse_ping_interval: float = 15.0,
        sse_poll_interval: float = 0.5,
        sse_disconnect_probe_seconds: float = 0.5,
    ) -> None:
        """Construct the UI route set.

        Parameters
        ----------
        app_config, model_gateway, audit_log, sse_broker, his_client,
        dict_client, mr_page_client, analyse_agent, locate_agent,
        verify_agent, assign_agent, cases_dir:
            协作依赖(详见 spec.md / plan.md)。
        sse_max_seconds:
            单个 SSE 连接的最长存活秒数;超过即主动结束流。
            生产默认 900 秒(15 分钟),EventSource 客户端会自动重连。
        sse_max_events:
            单个 SSE 连接最多推送多少条 ``data:`` 事件后主动结束流。
            ``None`` 表示不限(由 ``sse_max_seconds`` 兜底)。
        sse_ping_interval:
            心跳 ``: ping`` 推送间隔秒数(默认 15 秒)。
        sse_poll_interval:
            等待下一条事件的轮询超时秒数(默认 0.5 秒);超时即回到循环顶部
            复查存活上限 / 心跳 / 客户端断线。
        sse_disconnect_probe_seconds:
            客户端断线探测的单次等待上限秒数(默认 0.5 秒)。
            ASGI 服务器的 ``receive()`` 在长连接下可能长时间不返回,
            这里加超时兜底,避免一次探测把整个事件流卡死。
        """
        self.app_config = app_config
        self.model_gateway = model_gateway
        self.audit_log = audit_log
        self.sse_broker = sse_broker
        self.his_client = his_client
        self.dict_client = dict_client
        self.mr_page_client = mr_page_client
        self.analyse_agent = analyse_agent
        self.locate_agent = locate_agent
        self.verify_agent = verify_agent
        self.assign_agent = assign_agent
        self.cases_dir = Path(cases_dir)
        self.sse_max_seconds = float(sse_max_seconds)
        self.sse_max_events = sse_max_events
        self.sse_ping_interval = float(sse_ping_interval)
        self.sse_poll_interval = float(sse_poll_interval)
        self.sse_disconnect_probe_seconds = float(sse_disconnect_probe_seconds)
        # case_id → 最近一次 /api/submit 回执（右上角徽标用；进程级、非权威状态）
        self._last_submit: dict[str, dict[str, Any]] = {}
        self._jinja_env = _build_jinja_env()
        self._case_tpl = self._jinja_env.get_template("case.html")
        self._base_tpl = self._jinja_env.get_template("base.html")

    # ------------------------------------------------------------------
    # 公共入口
    # ------------------------------------------------------------------
    def router(self) -> APIRouter:
        """返回挂好 8 路由的 :class:`APIRouter`;调用方 ``app.include_router`` 即可。"""
        r = APIRouter()
        r.add_api_route("/cases", self.list_cases, methods=["GET"], response_class=HTMLResponse)
        r.add_api_route("/cases/{case_id}", self.case_page, methods=["GET"], response_class=HTMLResponse)
        r.add_api_route("/events/{case_id}", self.sse_events, methods=["GET"])
        r.add_api_route("/api/analyse", self.api_analyse, methods=["POST"])
        r.add_api_route("/api/locate", self.api_locate, methods=["POST"])
        r.add_api_route("/api/verify", self.api_verify, methods=["POST"])
        r.add_api_route("/api/assign", self.api_assign, methods=["POST"])
        r.add_api_route("/api/submit", self.api_submit, methods=["POST"])
        r.add_api_route("/api/rollback", self.api_rollback, methods=["POST"])
        return r

    # ------------------------------------------------------------------
    # 1) GET /cases  病案号列表页
    # ------------------------------------------------------------------
    async def list_cases(self, request: Request) -> Response:
        """扫描 :attr:`cases_dir` 下的 ``<case_id>_note.json`` 文件,渲染 base.html + 列表。

        列表只展示 case_id + dict 状态(版本号 / 哈希 / 抓取时间),不展示病程正文。

        顶部「导入病案号」表单以 ``GET /cases/?case_id=...`` 提交(Starlette 会把
        末尾斜杠 307 到 ``/cases``,query 原样保留)。带上 case_id 时本页直接
        307 跳到 ``/cases/{case_id}`` 详情页——列表页只做入口,不再重复渲染。
        """
        raw_case_id = request.query_params.get("case_id", "").strip()
        if raw_case_id:
            if not re.match(r"^[A-Za-z0-9_\-]{1,64}$", raw_case_id):
                raise HTTPException(status_code=422, detail="case_id 格式非法")
            return RedirectResponse(url=f"/cases/{raw_case_id}", status_code=307)

        case_ids: list[str] = []
        if self.cases_dir.exists() and self.cases_dir.is_dir():
            for p in sorted(self.cases_dir.glob("*_note.json")):
                m = re.match(r"^(?P<cid>[A-Za-z0-9_\-]+)_note\.json$", p.name)
                if m:
                    case_ids.append(m.group("cid"))

        dict_meta = self._latest_dict_meta()
        html = self._base_tpl.render(
            case_ids=case_ids,
            dict_version=dict_meta.version_id,
            dict_hash=dict_meta.sha256_prefix,
            dict_fetched_at=_format_iso(dict_meta.fetched_at),
        )
        return HTMLResponse(content=html, status_code=200)

    # ------------------------------------------------------------------
    # 2) GET /cases/{case_id}  4 栏详情页
    # ------------------------------------------------------------------
    async def case_page(self, case_id: str, request: Request) -> HTMLResponse:
        """渲染单病案 4 栏工作台:病程 + 草稿 + 审计链。

        HIS 拉取失败(超时 / 401 / 字段缺失)时降级为占位 note,前端 SSE 后续可
        由 verify 流水线补充;**不**抛 502,以保证信息科能在 HIS 故障期继续
        浏览 / 提交其他病例。
        """
        try:
            note = await self.his_client.fetch_case_note(case_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "UiRoutes.case_page HIS 拉取失败: case_id=%s err=%s",
                case_id, exc,
            )
            note = None

        audit_count = 0
        audit_entries: list[dict[str, Any]] = []
        if self.audit_log is not None and note is not None:
            try:
                rows = await self.audit_log.query(case_id=case_id, limit=200)
                audit_count = len(rows)
                audit_entries = [
                    {
                        "who": r.who,
                        "when_iso": _format_iso(r.when),
                        "before": r.before,
                        "after": r.after,
                        "reason": r.reason,
                        "agent_attribution": r.agent_attribution,
                    }
                    for r in rows
                ]
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "UiRoutes.case_page audit_log.query 失败: case_id=%s err=%s",
                    case_id, exc,
                )

        dict_meta = self._latest_dict_meta()
        note_view = self._normalize_note_for_template(note) if note is not None else None

        # Task 31: 回滚按钮可用性 —— 审计链里存在 analyse/locate/verify 归属的行
        # 才有"模型草稿"可回滚；否则前端按钮置灰（后端仍兜底 AssignRollbackError）。
        has_model_draft = any(
            e.get("agent_attribution") in ("analyse", "locate", "verify")
            for e in audit_entries
        )

        html = self._case_tpl.render(
            case_id=case_id,
            note=note_view,
            draft={
                "primary_dx": "",
                "other_dx": "",
                "primary_op": "",
                "coder_id": "",
                "admitted_condition": "",
                "discharge_mode": "",
            },
            dict_version=dict_meta.version_id,
            dict_hash=dict_meta.sha256_prefix,
            dict_fetched_at=_format_iso(dict_meta.fetched_at),
            audit_count=audit_count,
            audit_entries=audit_entries,
            has_model_draft=has_model_draft,
            last_submit=self._last_submit.get(case_id),
        )
        return HTMLResponse(content=html, status_code=200)

    # ------------------------------------------------------------------
    # 3) GET /events/{case_id}  SSE 实时事件流
    # ------------------------------------------------------------------
    async def _client_gone(self, request: Request) -> bool:
        """探测客户端是否已断开;``receive()`` 长时间不返回时按「未断开」处理。

        长连接下 ASGI 服务器的 ``receive()`` 不一定立刻给回消息,这里加超时兜底,
        保证事件流不会被一次断线探测拖住。
        """
        try:
            return await asyncio.wait_for(
                request.is_disconnected(),
                timeout=self.sse_disconnect_probe_seconds,
            )
        except (asyncio.TimeoutError, TimeoutError):
            return False
        except Exception:  # noqa: BLE001
            return False

    async def sse_events(self, case_id: str, request: Request) -> StreamingResponse:
        """订阅 :class:`SseBroker`,逐条 ``data: {json}\\n\\n`` 推送。

        - 不做按 case_id 过滤(broker 是全局广播;前端按 event_type 自行 dispatch)。
        - 客户端断线 → ``request.is_disconnected()`` 返回 True → 循环退出
          + :meth:`SseBroker.unsubscribe`。
        - 每条事件前会发一条 ``: ping\\n\\n`` 心跳保活(默认每 15 秒)。
        - 连接最长存活 ``sse_max_seconds`` 秒 / 最多推送 ``sse_max_events`` 条,
          到点主动收尾(生产默认 15 分钟;浏览器 EventSource 会自动重连)。
        """
        queue = self.sse_broker.subscribe()
        logger.info(
            "UiRoutes.sse_events 订阅: case_id=%s queue=%s",
            case_id, id(queue),
        )

        async def event_stream() -> AsyncGenerator[bytes, None]:
            delivered = 0
            try:
                # 立即推一条 ping,告知前端连接已建立
                yield b": connected\n\n"
                last_ping = asyncio.get_event_loop().time()
                started = last_ping
                while True:
                    # 客户端断线检测(带超时兜底,避免 receive() 卡死整条流)
                    if await self._client_gone(request):
                        logger.info(
                            "UiRoutes.sse_events 客户端断线: case_id=%s",
                            case_id,
                        )
                        break
                    now = asyncio.get_event_loop().time()
                    # 存活上限:到点主动结束流(浏览器端会自动重连)
                    if self.sse_max_seconds > 0 and now - started >= self.sse_max_seconds:
                        logger.info(
                            "UiRoutes.sse_events 到达存活上限 %.3fs,收尾: case_id=%s delivered=%s",
                            self.sse_max_seconds, case_id, delivered,
                        )
                        yield b": closed\n\n"
                        break
                    # 心跳
                    if self.sse_ping_interval > 0 and now - last_ping >= self.sse_ping_interval:
                        yield b": ping\n\n"
                        last_ping = now
                    # 拉一条事件,带超时(让断线 / 心跳及时响应)
                    try:
                        event = await asyncio.wait_for(
                            queue.get(), timeout=self.sse_poll_interval
                        )
                    except asyncio.TimeoutError:
                        continue
                    # 整条 SseEvent(type + data)一起序列化到 JSON 顶层:
                    # 前端 sse.js 的 dispatch() 靠 ev.type 分派、靠 ev.data 渲染,
                    # 只推 data 会让 4 栏全部收不到(浏览器只会打印「未知事件类型」)。
                    payload_json = json.dumps(
                        {
                            "type": event.get("type", ""),
                            "data": event.get("data", {}),
                        },
                        ensure_ascii=False,
                    )
                    line = f"data: {payload_json}\n\n".encode("utf-8")
                    yield line
                    delivered += 1
                    # 事件数上限:到点主动结束流
                    if self.sse_max_events is not None and delivered >= self.sse_max_events:
                        logger.info(
                            "UiRoutes.sse_events 已推送 %s 条事件,收尾: case_id=%s",
                            delivered, case_id,
                        )
                        yield b": closed\n\n"
                        break
            finally:
                # 注销订阅(broker.unsubscribe 是 async,需要显式 await)
                try:
                    await self.sse_broker.unsubscribe(queue)
                    logger.debug(
                        "UiRoutes.sse_events unsubscribe 成功: case_id=%s queue=%s",
                        case_id, id(queue),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "UiRoutes.sse_events unsubscribe 失败: case_id=%s err=%s",
                        case_id, exc,
                    )

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",  # nginx: 关闭代理缓冲,事件秒到
                "Connection": "keep-alive",
            },
        )

    # ------------------------------------------------------------------
    # 4) POST /api/analyse  启动 Analyse Agent
    # ------------------------------------------------------------------
    async def api_analyse(self, request: Request) -> JSONResponse:
        """Body: ``{"case_id": "C001"}``。

        流程:HIS 拉病程 → AnalyseAgent 抽短语 → SSE 推 ``analyse_done`` →
        返回 ``{count, phrases}`` JSON。
        """
        body = await _read_json_body(request)
        case_id = _require_str(body, "case_id", min_len=1, max_len=64)
        _reject_pii(body, ctx="api_analyse")

        try:
            note = await self.his_client.fetch_case_note(case_id)
        except HisClientError as exc:
            # HIS 是上游系统:拉不到病程 → 502(上游网关不可用),不吞成 500
            logger.warning(
                "UiRoutes.api_analyse HIS 拉取失败: case_id=%s err=%s", case_id, exc,
            )
            raise HTTPException(
                status_code=502, detail=f"HIS 病程拉取失败: {exc}",
            ) from exc
        phrases = await self.analyse_agent.run(note)
        # 用户向事件名(前端 sse.js 按此 dispatch)
        await self._safe_publish(
            "analyse_done",
            {
                "case_id": case_id,
                "count": len(phrases),
                "phrases": [
                    {"text": p.text, "section": p.section.value} for p in phrases
                ],
            },
        )
        return JSONResponse(
            {
                "case_id": case_id,
                "count": len(phrases),
                "phrases": [
                    {"text": p.text, "section": p.section.value} for p in phrases
                ],
            },
            status_code=200,
        )

    # ------------------------------------------------------------------
    # 5) POST /api/locate  启动 Locate Agent
    # ------------------------------------------------------------------
    async def api_locate(self, request: Request) -> JSONResponse:
        """Body: ``{"phrases": [...], "dict_version": "v2026-01"}``。

        流程:LocateAgent.run(phrases, dict_version) → SSE 推 ``locate_done`` →
        返回 ``{candidates}`` JSON。
        """
        body = await _read_json_body(request)
        phrases = body.get("phrases")
        if not isinstance(phrases, list) or not phrases:
            raise HTTPException(status_code=422, detail="phrases 必须是非空 list")
        dict_version = _require_str(body, "dict_version", min_len=1, max_len=64)
        _reject_pii(body, ctx="api_locate")

        candidates = await self._run_locate(phrases, dict_version)
        # 用户向事件:前端按此 dispatch
        await self._safe_publish(
            "locate_done",
            {
                "dict_version": dict_version,
                "count": len(candidates),
                "candidates": [c.model_dump() for c in candidates],
            },
        )
        return JSONResponse(
            {
                "dict_version": dict_version,
                "count": len(candidates),
                "candidates": [c.model_dump() for c in candidates],
            },
            status_code=200,
        )

    # ------------------------------------------------------------------
    # 6) POST /api/verify  启动 Verify Agent
    # ------------------------------------------------------------------
    async def api_verify(self, request: Request) -> JSONResponse:
        """Body: ``{"case_id": "C001", "candidates": [...]}``。

        流程:HIS 拉病程 → VerifyAgent.run(note, candidates) → SSE 推
        ``verify_done`` → 返回 ``{issues, error_count, warning_count}`` JSON。
        """
        body = await _read_json_body(request)
        case_id = _require_str(body, "case_id", min_len=1, max_len=64)
        candidates_raw = body.get("candidates", [])
        if not isinstance(candidates_raw, list):
            raise HTTPException(status_code=422, detail="candidates 必须是 list")
        _reject_pii(body, ctx="api_verify")

        try:
            note = await self.his_client.fetch_case_note(case_id)
        except HisClientError as exc:
            logger.warning(
                "UiRoutes.api_verify HIS 拉取失败: case_id=%s err=%s", case_id, exc,
            )
            raise HTTPException(
                status_code=502, detail=f"HIS 病程拉取失败: {exc}",
            ) from exc
        # 还原 CandidateICD 列表(路由层只接 dict,不直接 Pydantic 解析以兼容前端)
        from ..schemas import CandidateICD  # 局部 import 避免循环
        candidates: list[Any] = []
        for idx, raw in enumerate(candidates_raw):
            try:
                candidates.append(CandidateICD.model_validate(raw))
            except ValidationError as exc:
                # 候选 ICD 结构不合法(缺 icd_code / 哈希前缀不合规等)→ 422,
                # 让前端把字段标红,而不是抛成 500 让编码员对着一句「内部错误」。
                raise HTTPException(
                    status_code=422,
                    detail=f"candidates[{idx}] 字段校验失败: {exc}",
                ) from exc
        issues = await self.verify_agent.run(note, candidates)
        error_count = sum(1 for i in issues if i.severity == "error")
        warning_count = sum(1 for i in issues if i.severity == "warning")
        rule_ids = sorted({i.rule_id for i in issues})
        # 用户向事件
        await self._safe_publish(
            "verify_done",
            {
                "case_id": case_id,
                "count": len(issues),
                "error_count": error_count,
                "warning_count": warning_count,
                "rule_ids": rule_ids,
                "issues": [i.model_dump() for i in issues],
            },
        )
        return JSONResponse(
            {
                "case_id": case_id,
                "count": len(issues),
                "error_count": error_count,
                "warning_count": warning_count,
                "issues": [i.model_dump() for i in issues],
            },
            status_code=200,
        )

    # ------------------------------------------------------------------
    # 7) POST /api/assign  编码员敲定改码
    # ------------------------------------------------------------------
    async def api_assign(self, request: Request) -> JSONResponse:
        """Body: ``{case_id, before, after, who, reason}``。

        流程:AssignAgent.commit_change → AuditLog 落库 + 内部推 ``assign.commit_done`` →
        路由额外推 ``audit_appended`` 给前端 → 返回 ``{entry}`` JSON。

        校验失败(空 / before==after / ICD 不匹配)→ 422,不落库、不推 SSE。
        """
        body = await _read_json_body(request)
        case_id = _require_str(body, "case_id", min_len=1, max_len=64)
        before = _require_str(body, "before", min_len=1, max_len=8)
        after = _require_str(body, "after", min_len=1, max_len=8)
        who = _require_str(body, "who", min_len=1, max_len=64)
        reason = _require_str(body, "reason", min_len=1, max_len=512)
        _reject_pii(body, ctx="api_assign")

        try:
            entry = await self.assign_agent.commit_change(
                case_id=case_id,
                before=before,
                after=after,
                who=who,
                reason=reason,
            )
        except AssignValidationError as exc:
            raise HTTPException(status_code=422, detail=f"assign 参数校验失败: {exc}") from exc
        except ValidationError as exc:
            # ICD 形态 / 审计行字段不合法属于「编码员填错了」,不是服务端故障:
            # 映射成 422 让 UI 把该行标红,而不是抛成 500 让编码员对着一句「内部错误」。
            raise HTTPException(
                status_code=422, detail=f"assign 参数校验失败: {exc}",
            ) from exc

        # 路由层额外推 audit_appended(前端 audit-list 用此事件追加 li)
        await self._safe_publish(
            "audit_appended",
            {
                "case_id": case_id,
                "who": entry.who,
                "when_iso": _format_iso(entry.when),
                "before": entry.before,
                "after": entry.after,
                "reason": entry.reason,
                "agent_attribution": entry.agent_attribution,
            },
        )
        return JSONResponse(
            {
                "entry": {
                    "case_id": entry.case_id,
                    "who": entry.who,
                    "when_iso": _format_iso(entry.when),
                    "before": entry.before,
                    "after": entry.after,
                    "reason": entry.reason,
                    "agent_attribution": entry.agent_attribution,
                },
            },
            status_code=200,
        )

    # ------------------------------------------------------------------
    # 8) POST /api/submit  病案首页库 POST + 失败回滚
    # ------------------------------------------------------------------
    async def api_submit(self, request: Request) -> JSONResponse:
        """Body: 24 字段 MRPage JSON。

        流程:

        1. 构造 :class:`MRPage` 校验(任一字段非法 → 422)。
        2. :meth:`MrPageClient.submit_mr_page` 落库。
        3. **成功** → SSE 推 ``submit_done`` + 返回 200。
        4. **失败** → SSE 推 ``submit_failed`` + :meth:`AssignAgent.rollback` 回到
           最近一次模型草稿,再推 ``assign.rollback_done`` + ``audit_appended`` →
           返回 502(业务失败语义)。
        """
        body = await _read_json_body(request)
        _reject_pii(body, ctx="api_submit")

        # Task 30: 字典版本号 / 哈希绑定。把状态栏显示的当前字典版本作为权威口径
        # 注入 / 校验提交的 MRPage,保证「UI 状态栏 == 落库 dict_version」:
        #   - body 未带 dict_version(空 / '—')→ 用最新落盘版本回填 + 其哈希;
        #   - body 带了 dict_version → 校验其哈希与落盘字典一致(防前端塞陈旧哈希)。
        # 字典客户端缺失 / 无落盘版本时不强校验(脱敏 fixture 路径),交给 schema。
        body = self._apply_dict_version_binding(body)

        try:
            mr_page = MRPage.model_validate(body)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=422, detail=f"MRPage 字段校验失败: {exc}",
            ) from exc

        try:
            result = await self.mr_page_client.submit_mr_page(mr_page)
        except Exception as exc:  # noqa: BLE001
            # 落库失败:回滚草稿 + 推 SSE
            logger.warning(
                "UiRoutes.api_submit 病案首页库 POST 失败: case_id=%s err=%s",
                mr_page.case_id, exc,
            )
            await self._safe_publish(
                "submit_failed",
                {
                    "case_id": mr_page.case_id,
                    "error": str(exc),
                    "rollback_attempted": False,
                },
            )
            # 尝试回滚(可能没模型草稿,AssignRollbackError 不算错)
            rolled_back = False
            rollback_entry: Optional[dict[str, Any]] = None
            try:
                rb = await self.assign_agent.rollback(
                    case_id=mr_page.case_id, who=mr_page.coder_id,
                )
                rolled_back = True
                rollback_entry = {
                    "case_id": rb.case_id,
                    "who": rb.who,
                    "when_iso": _format_iso(rb.when),
                    "before": rb.before,
                    "after": rb.after,
                    "reason": rb.reason,
                    "agent_attribution": rb.agent_attribution,
                }
                await self._safe_publish(
                    "assign.rollback_done",
                    {"case_id": rb.case_id, "after": rb.after},
                )
                await self._safe_publish(
                    "audit_appended",
                    {
                        "case_id": rb.case_id,
                        "who": rb.who,
                        "when_iso": _format_iso(rb.when),
                        "before": rb.before,
                        "after": rb.after,
                        "reason": rb.reason,
                        "agent_attribution": rb.agent_attribution,
                    },
                )
            except AssignRollbackError as rbe:
                logger.info(
                    "UiRoutes.api_submit 回滚跳过(无模型草稿): case_id=%s err=%s",
                    mr_page.case_id, rbe,
                )
            except Exception as rb_exc:  # noqa: BLE001
                logger.warning(
                    "UiRoutes.api_submit 回滚失败: case_id=%s err=%s",
                    mr_page.case_id, rb_exc,
                )

            self._last_submit[mr_page.case_id] = {
                "ok": False,
                "http_status": 502,
                "dict_version": mr_page.dict_version,
                "at": _format_iso(_now_utc()),
            }
            return JSONResponse(
                {
                    "ok": False,
                    "case_id": mr_page.case_id,
                    "error": str(exc),
                    "rolled_back": rolled_back,
                    "rollback_entry": rollback_entry,
                },
                status_code=502,
            )

        # 成功
        self._last_submit[mr_page.case_id] = {
            "ok": True,
            "http_status": result.http_status,
            "dict_version": mr_page.dict_version,
            "at": _format_iso(result.submitted_at),
        }
        await self._safe_publish(
            "submit_done",
            {
                "case_id": mr_page.case_id,
                "dict_version": mr_page.dict_version,
                "submitted_at": _format_iso(result.submitted_at),
                "http_status": result.http_status,
            },
        )
        return JSONResponse(
            {
                "ok": True,
                "case_id": mr_page.case_id,
                "submitted_at": _format_iso(result.submitted_at),
                "http_status": result.http_status,
                "server_msg": result.server_msg,
            },
            status_code=200,
        )

    # ------------------------------------------------------------------
    # 9) POST /api/rollback  编码员一键回滚到最后模型草稿
    # ------------------------------------------------------------------
    async def api_rollback(self, request: Request) -> JSONResponse:
        """Body: ``{case_id, who}``。

        流程:AssignAgent.rollback(case_id, who) → 找最近一次 analyse /
        locate / verify 归属的审计行,把 ``after`` 作为回滚目标 → 追加一条
        ``manual`` + ``reason='rollback_to_last_model'`` 审计(append-only,
        不删历史) → 推 ``audit_appended`` + ``assign.rollback_done`` 给前端。

        回滚目标由 :meth:`AssignAgent.rollback` 计算并写进返回 entry 的
        ``after``,**不**由前端传值(防"回滚到任意码"绕过审计链)。

        - 正常 → 200 + ``{entry}``(编码员据此刷新第 4 栏主诊断)
        - 该病案从无 analyse/locate/verify 草稿(纯人工改动)→ 409 +
          ``error_code='assign_no_draft'``,前端提示「无模型草稿可回滚」
        - case_id / who 缺失或含 PII → 422
        """
        body = await _read_json_body(request)
        case_id = _require_str(body, "case_id", min_len=1, max_len=64)
        who = _require_str(body, "who", min_len=1, max_len=64)
        _reject_pii(body, ctx="api_rollback")

        try:
            entry = await self.assign_agent.rollback(case_id=case_id, who=who)
        except AssignRollbackError as exc:
            # 无模型草稿:不算服务端故障,回 409 让前端给出准确文案而非"内部错误"
            logger.info(
                "UiRoutes.api_rollback 无模型草稿可回滚: case_id=%s err=%s",
                case_id, exc,
            )
            return JSONResponse(
                {
                    "ok": False,
                    "error_code": "assign_no_draft",
                    "detail": "无模型草稿可回滚(该病案尚无任何 analyse/locate/verify 归属的审计行)",
                },
                status_code=409,
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=422, detail=f"rollback 参数校验失败: {exc}",
            ) from exc

        await self._safe_publish(
            "audit_appended",
            {
                "case_id": entry.case_id,
                "who": entry.who,
                "when_iso": _format_iso(entry.when),
                "before": entry.before,
                "after": entry.after,
                "reason": entry.reason,
                "agent_attribution": entry.agent_attribution,
            },
        )
        await self._safe_publish(
            "assign.rollback_done",
            {
                "case_id": entry.case_id,
                "primary_dx": entry.after,
                "rolled_back_to": entry.after,
                "reason": entry.reason,
            },
        )
        return JSONResponse(
            {
                "ok": True,
                "entry": {
                    "case_id": entry.case_id,
                    "who": entry.who,
                    "when_iso": _format_iso(entry.when),
                    "before": entry.before,
                    "after": entry.after,
                    "reason": entry.reason,
                    "agent_attribution": entry.agent_attribution,
                },
            },
            status_code=200,
        )

    # ------------------------------------------------------------------
    # 内部 helper
    # ------------------------------------------------------------------
    def _apply_dict_version_binding(self, body: dict[str, Any]) -> dict[str, Any]:
        """把状态栏当前字典版本作为权威口径注入 / 校验提交体（Task 30）。

        返回处理后的 body（不修改入参引用之外的东西）。规则见 :meth:`api_submit`。
        """
        if self.dict_client is None:
            return body
        try:
            versions = self.dict_client.list_versions()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "UiRoutes._apply_dict_version_binding list_versions 失败: %s", exc,
            )
            return body
        if not versions:
            # 无落盘版本（脱敏 fixture 未 bootstrap）→ 不覆盖前端,交给 schema
            return body

        # 用最新一个版本作为状态栏口径
        current = versions[0]
        body = dict(body)  # 拷贝,避免污染调用方
        body_version = str(body.get("dict_version", "")).strip()
        body_hash = str(body.get("dict_hash_prefix", "")).strip()

        if not body_version or body_version == "—":
            body["dict_version"] = current.version_id
            body["dict_hash_prefix"] = current.sha256_prefix
        else:
            # 前端带了版本号 → 在已落盘版本里找它,校验哈希一致性
            match = next((v for v in versions if v.version_id == body_version), None)
            if match is not None and body_hash and body_hash != match.sha256_prefix:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"dict_hash_prefix={body_hash!r} 与字典版本 "
                        f"{body_version!r} 的落盘哈希 {match.sha256_prefix!r} 不一致"
                    ),
                )
            if match is not None and not body_hash:
                body["dict_hash_prefix"] = match.sha256_prefix
        return body

    def _latest_dict_meta(self) -> DictVersionMeta:
        """取最新一个字典版本元信息;字典目录不存在时回落到 ``(unknown, 00000000)``。"""
        if self.dict_client is None:
            return _empty_dict_meta()
        try:
            versions = self.dict_client.list_versions()
        except Exception as exc:  # noqa: BLE001
            logger.warning("UiRoutes._latest_dict_meta list_versions 失败: %s", exc)
            return _empty_dict_meta()
        if not versions:
            return _empty_dict_meta()
        return versions[0]

    @staticmethod
    def _normalize_note_for_template(note: CaseNote) -> dict[str, Any]:
        """把 :class:`CaseNote` 4 段病程转成模板期望的 ``sections`` 视图。

        模板 ``case.html`` 在第 1 栏按 ``note.sections`` 渲染,每段带
        ``extracted_phrases=[]`` 占位(由前端在 ``analyse_done`` SSE 事件到达
        后自行填充 UI chip)。
        """
        sections: list[dict[str, Any]] = []
        for label, text in (
            ("出院小结", note.discharge_summary),
            ("病程记录", note.progress_note),
            ("手术记录", note.surgery_note),
            ("检查所见", note.exam_findings),
        ):
            if text:
                sections.append(
                    {
                        "section": label,
                        "text": text,
                        "extracted_phrases": [],
                    }
                )
        return {
            "case_id": note.case_id,
            "fetched_at": _format_iso(note.fetched_at),
            "sections": sections,
        }

    async def _run_locate(
        self, phrases: Any, dict_version: str,
    ) -> list[Any]:
        """调 LocateAgent 并把失败映射成对前端友好的 HTTP 状态码。

        - ``RuntimeError``:字典版本不存在 / dict_client 未注入 → **422**
          (是调用方给的版本号不对,不是服务端故障)。
        - ``DictClientError``:字典服务不可达 / 401 → **502**(上游故障)。
        """
        try:
            return await self.locate_agent.run(phrases, dict_version)
        except RuntimeError as exc:
            logger.warning(
                "UiRoutes.api_locate LocateAgent 拒绝: dict_version=%s err=%s",
                dict_version, exc,
            )
            raise HTTPException(
                status_code=422, detail=f"字典版本不可用: {exc}",
            ) from exc
        except DictClientError as exc:
            logger.warning(
                "UiRoutes.api_locate 字典服务不可用: dict_version=%s err=%s",
                dict_version, exc,
            )
            raise HTTPException(
                status_code=502, detail=f"字典服务不可用: {exc}",
            ) from exc

    async def _safe_publish(self, event_type: str, payload: dict[str, Any]) -> None:
        """路由层 SSE 推送容错:broker 缺失 / 推送失败不抛,只打 warning。"""
        if self.sse_broker is None:
            return
        try:
            result = self.sse_broker.publish(event_type, payload)
            if hasattr(result, "__await__"):
                await result
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "UiRoutes._safe_publish 失败: event=%s err=%s",
                event_type, exc,
            )


# ----------------------------------------------------------------------
# 模块级 helper(不依赖 UiRoutes 实例)
# ----------------------------------------------------------------------
def _empty_dict_meta() -> DictVersionMeta:
    """无字典版本时回落元信息,避免模板渲染报变量未定义。"""
    from datetime import datetime, timezone
    return DictVersionMeta(
        version_id="—",
        sha256_prefix="00000000",
        fetched_at=datetime(1970, 1, 1, tzinfo=timezone.utc),
        entry_count=0,
        source_url=None,
    )


def _now_utc() -> Any:
    """UTC now（局部 import datetime，避免模块顶部新增顶层依赖影响既有用例）。"""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _format_iso(dt: Any) -> str:
    """统一时间戳格式:``datetime`` → ``YYYY-MM-DDTHH:MM:SSZ`` 字符串。"""
    if dt is None:
        return ""
    try:
        # 处理 naive datetime:视作 UTC
        if getattr(dt, "tzinfo", None) is None:
            from datetime import timezone
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:  # noqa: BLE001
        return str(dt)


async def _read_json_body(request: Request) -> dict[str, Any]:
    """读取并解析 JSON body;失败 → 422。"""
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422, detail=f"请求体不是合法 JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="请求体必须是 JSON object")
    return body


def _require_str(
    body: dict[str, Any], key: str, min_len: int, max_len: int,
) -> str:
    """从 body 中取一个非空字符串字段;缺/类型错/超长 → 422。"""
    v = body.get(key)
    if not isinstance(v, str):
        raise HTTPException(status_code=422, detail=f"{key} 必须是字符串")
    s = v.strip()
    if len(s) < min_len:
        raise HTTPException(status_code=422, detail=f"{key} 长度 < {min_len}")
    if len(s) > max_len:
        raise HTTPException(status_code=422, detail=f"{key} 长度 > {max_len}")
    return s


def _reject_pii(body: dict[str, Any], ctx: str) -> None:
    """拒绝 body 顶层出现任何 PII 字段名(防泄漏 + 防误传)。"""
    for k in body.keys():
        if k in _PII_FIELD_NAMES:
            raise HTTPException(
                status_code=422,
                detail=f"{ctx}: body 含禁入的 PII 字段 {k!r}",
            )


__all__ = [
    "UiRoutes",
    "PII_FIELD_NAMES_REJECTED",
]


# 给测试 / 上层引用方便
PII_FIELD_NAMES_REJECTED: frozenset[str] = _PII_FIELD_NAMES
