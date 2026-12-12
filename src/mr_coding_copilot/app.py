"""FastAPI 入口 —— 4-Agent + 3 外部客户端 + SSE + UI 路由的唯一装配点。

装配分两层：

- **同步层**（:meth:`AppFactory.build`）：建组件图 → 注册 8 条业务路由 →
  挂 ``/static`` → 挂中间件 → 注册全局异常处理。组件图在这里一次成型，
  所以 ``/docs``、``/cases`` 开机即可见，OpenAPI schema 也带得上业务路由。
- **异步层**（lifespan）：只做需要 await 的生命周期动作 —— 审计库建表
  （幂等）与进程退出时关连接。SSE broker 是纯内存对象，无须异步初始化。

启动方式::

    uvicorn mr_coding_copilot.app:app --port 8080       # 常规
    python -m mr_coding_copilot.app --port 8080          # 不依赖 uvicorn CLI
    uvicorn --factory mr_coding_copilot.app:create_app   # 工厂模式

凭据位全部来自环境变量（见 ``.env.example``）：缺 ``HIS_NOTE_API_URL`` 或
``MR_PAGE_API_URL`` 时**启动即失败**（编码员没有 HIS 数据 / 没有写库端点，
平台没有意义）；其余凭据缺失走确定性降级（规则 + 字典检索 + 人工敲定）。

错误约定：所有业务异常统一返回 ``{"error_code": ..., "detail": ...}``；
HTTP 状态码分三类 —— 上游数据本身不合格(422)、上游不可用(502/503/504)、
本服务自身写库失败(500)。编码员看 ``error_code`` 就能判断该找信息科
还是自己补数据。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import Receive, Scope, Send

from .agents import AnalyseAgent, AssignAgent, LocateAgent, VerifyAgent
from .config import AppConfig, ConfigError, get_app_config
from .integrations import (
    AuditLog,
    DictClient,
    DictFormatError,
    DictUnauthorizedError,
    DictUnavailableError,
    HisClient,
    HisFieldError,
    HisUnauthorizedError,
    HisUnavailableError,
    MrPageClient,
    MrPageSubmitError,
    MrPageUnauthorizedError,
    MrPageUnavailableError,
)
from .model_gateway import (
    ModelGateway,
    ModelResponseParseError,
    ModelTimeoutError,
    ModelUnavailableError,
)
from .sse import SseBroker
from .ui.routes import UiRoutes

logger = logging.getLogger(__name__)

APP_TITLE = "病案首页协同审核工作台"
APP_VERSION = "0.1.0"

_PACKAGE_DIR = Path(__file__).resolve().parent
_STATIC_DIR = _PACKAGE_DIR / "ui" / "static"

# 病程 JSON 扫描目录（GET /cases 列表页的数据源）。默认落在 ./var/cases/，
# 可用环境变量 CASES_DIR 覆盖（不是凭据位，故不进 AppConfig）。
_ENV_CASES_DIR = "CASES_DIR"
_DEFAULT_CASES_DIR = "./var/cases"

# 仅放行本机回环来源：编码员在自己机器上开 http://127.0.0.1:8080，
# 局域网内别的机器的页面不应能调本服务。
_LOOPBACK_ORIGIN_REGEX = r"^https?://(127\.0\.0\.1|localhost)(:\d{1,5})?$"

# GZip 压缩阈值（字节），与 Starlette 默认一致。
_GZIP_MINIMUM_SIZE = 500


# ---------------------------------------------------------------------------
# 中间件
# ---------------------------------------------------------------------------
class SelectiveGZipMiddleware(GZipMiddleware):
    """GZip 中间件，但给 SSE 长连接放行。

    Starlette 的 :class:`~starlette.middleware.gzip.GZipMiddleware` 对**流式**
    响应也会压缩。SSE 要求「事件一到就出」——zlib 缓冲会把心跳与业务事件
    攒住，前端看起来像卡死。所以 ``/events`` 前缀一律不压缩，其余响应
    （页面 / JSON / OpenAPI）在 ≥500 字节时才压。
    """

    exempt_prefixes: tuple[str, ...] = ("/events",)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope.get("type") == "http" and any(
            path.startswith(prefix) for prefix in self.exempt_prefixes
        ):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


# ---------------------------------------------------------------------------
# 全局异常处理
# ---------------------------------------------------------------------------
def _error_body(error_code: str, detail: str, **extra: Any) -> dict[str, Any]:
    """统一错误体：``error_code`` + ``detail`` + 少量上下文（None 字段丢弃）。"""
    body: dict[str, Any] = {"error_code": error_code, "detail": detail}
    for key, value in extra.items():
        if value is not None:
            body[key] = value
    return body


def _error_response(
    status_code: int, error_code: str, detail: str, **extra: Any
) -> JSONResponse:
    return JSONResponse(_error_body(error_code, detail, **extra), status_code=status_code)


async def handle_model_unavailable(
    request: Request, exc: ModelUnavailableError
) -> JSONResponse:
    """模型凭据缺失 / 上游拒绝 → 503（可重试；信息科补齐凭据后即可恢复）。"""
    logger.warning("模型不可用: path=%s err=%s", request.url.path, exc)
    return _error_response(
        503,
        "model_unavailable",
        "模型服务不可用（凭据缺失或上游拒绝），请联系信息科核对模型凭据位",
    )


async def handle_model_timeout(request: Request, exc: ModelTimeoutError) -> JSONResponse:
    """模型超时 → 504（上游慢，可重试）。"""
    logger.warning("模型超时: path=%s err=%s", request.url.path, exc)
    return _error_response(504, "model_timeout", "模型服务响应超时，请稍后重试")


async def handle_model_parse(request: Request, exc: ModelResponseParseError) -> JSONResponse:
    """模型返回不可解析 → 502（上游返回脏数据）。"""
    logger.warning("模型返回不可解析: path=%s err=%s", request.url.path, exc)
    return _error_response(
        502, "model_response_invalid", "模型返回内容不符合协议约定，无法解析"
    )


async def handle_his_field_error(request: Request, exc: HisFieldError) -> JSONResponse:
    """HIS 返回缺字段 → 422（数据不合格，编码员/信息科补数据）。"""
    missing = list(getattr(exc, "missing", []) or [])
    logger.warning(
        "HIS 返回缺字段: path=%s case_id=%s missing=%s",
        request.url.path, getattr(exc, "case_id", None), missing,
    )
    return _error_response(
        422,
        "his_missing_fields",
        f"HIS 返回的病历缺少必填字段，无法继续分析（缺 {len(missing)} 项）",
        case_id=getattr(exc, "case_id", None),
        missing=missing,
    )


async def handle_his_unauthorized(request: Request, exc: HisUnauthorizedError) -> JSONResponse:
    """HIS 鉴权失败 → 502（凭据位问题，提示找信息科）。"""
    logger.error("HIS 鉴权失败: path=%s err=%s", request.url.path, exc)
    return _error_response(502, "his_unauthorized", "HIS 接口鉴权失败，请联系信息科核对凭据")


async def handle_his_unavailable(request: Request, exc: HisUnavailableError) -> JSONResponse:
    """HIS 限流 / 5xx / 超时 → 502（上游不可用，可重试）。"""
    logger.error("HIS 不可用: path=%s err=%s", request.url.path, exc)
    return _error_response(502, "his_unavailable", "HIS 接口暂不可用，请稍后重试")


async def handle_dict_format(request: Request, exc: DictFormatError) -> JSONResponse:
    """ICD 字典文件格式不对 → 502（字典侧资产问题）。"""
    logger.error("ICD 字典格式错误: path=%s err=%s", request.url.path, exc)
    return _error_response(
        502, "dict_format_invalid", "ICD 字典文件格式不合规，请重新抓取字典版本"
    )


async def handle_dict_unauthorized(
    request: Request, exc: DictUnauthorizedError
) -> JSONResponse:
    """字典抓取鉴权失败 → 502。"""
    logger.error("ICD 字典鉴权失败: path=%s err=%s", request.url.path, exc)
    return _error_response(502, "dict_unauthorized", "ICD 字典抓取鉴权失败，请核对 CMS 凭据")


async def handle_dict_unavailable(request: Request, exc: DictUnavailableError) -> JSONResponse:
    """字典抓取限流 / 5xx / 哈希不符 → 502。"""
    logger.error("ICD 字典不可用: path=%s err=%s", request.url.path, exc)
    return _error_response(502, "dict_unavailable", "ICD 字典暂不可用，请稍后重试")


async def handle_mr_page_submit(request: Request, exc: MrPageSubmitError) -> JSONResponse:
    """病案首页库写库失败 → 500（写库是本服务核心链路，失败即内部错误）。

    上游真实状态码（4xx / 5xx）随响应体带给前端（字段名 ``upstream_status_code``，
    与本响应的 HTTP 状态码区分开），便于编码员判断是「数据不合格」还是
    「病案首页库挂了」；但**不**回显上游响应体正文（可能含患者信息），
    只保留截断预览供排障（不写日志）。
    """
    status_code = getattr(exc, "status_code", None)
    logger.error(
        "病案首页库提交失败: path=%s case_id=%s dict_version=%s status_code=%s",
        request.url.path,
        getattr(exc, "case_id", None),
        getattr(exc, "dict_version", None),
        status_code,
    )
    return _error_response(
        500,
        "mr_page_submit_failed",
        "病案首页库写入失败，草稿已保留，请稍后重试或联系信息科",
        case_id=getattr(exc, "case_id", None),
        dict_version=getattr(exc, "dict_version", None),
        upstream_status_code=status_code,
    )


async def handle_mr_page_unauthorized(
    request: Request, exc: MrPageUnauthorizedError
) -> JSONResponse:
    """病案首页库鉴权失败 → 502。"""
    logger.error("病案首页库鉴权失败: path=%s err=%s", request.url.path, exc)
    return _error_response(
        502, "mr_page_unauthorized", "病案首页库鉴权失败，请联系信息科核对凭据"
    )


async def handle_mr_page_unavailable(
    request: Request, exc: MrPageUnavailableError
) -> JSONResponse:
    """病案首页库超时 / 连接失败 / 5xx → 502。"""
    logger.error("病案首页库不可用: path=%s err=%s", request.url.path, exc)
    return _error_response(502, "mr_page_unavailable", "病案首页库暂不可用，请稍后重试")


async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    """兜底：任何未预期异常 → 500 + 固定错误码，绝不把堆栈吐给前端。

    堆栈写服务端日志（``logger.exception``），前端只拿到 ``error_code``。
    """
    logger.exception("未预期异常: path=%s", request.url.path)
    return _error_response(
        500, "internal_error", "服务内部错误，请联系信息科并提供发生时间"
    )


# ---------------------------------------------------------------------------
# 组件图
# ---------------------------------------------------------------------------
@dataclass
class AppComponents:
    """一次装配出来的全部长生命周期组件。

    ``app.state.components`` 挂的就是它，测试与排障可从中直接拿到
    ``audit_log`` / ``sse_broker`` 等实例。
    """

    config: AppConfig
    sse_broker: SseBroker
    audit_log: AuditLog
    model_gateway: ModelGateway
    his_client: HisClient
    dict_client: DictClient
    mr_page_client: MrPageClient
    analyse_agent: AnalyseAgent
    locate_agent: LocateAgent
    verify_agent: VerifyAgent
    assign_agent: AssignAgent
    ui_routes: UiRoutes


def _resolve_cases_dir(cases_dir: Optional[Path | str]) -> Path:
    """病程扫描目录：显式传入 > 环境变量 ``CASES_DIR`` > ``./var/cases``。"""
    if cases_dir is not None:
        return Path(cases_dir)
    env_value = os.environ.get(_ENV_CASES_DIR, "").strip()
    if env_value:
        return Path(env_value)
    return Path(_DEFAULT_CASES_DIR)


class AppFactory:
    """按依赖顺序装配出可运行的 :class:`FastAPI` 实例。

    Args:
        config:      配置；``None`` 时取 :func:`get_app_config` 全局单例。
        cases_dir:   病程 JSON 扫描目录；``None`` 时按环境变量 / 默认值解析。
        audit_log_db_path: 审计库 SQLite 路径；``None`` 时由
            :class:`AuditLog` 按 ``AUDIT_DB_PATH`` 环境变量 / 默认值解析。
    """

    def __init__(
        self,
        config: Optional[AppConfig] = None,
        cases_dir: Optional[Path | str] = None,
        audit_log_db_path: Optional[Path | str] = None,
    ) -> None:
        self._config = config
        self._cases_dir = cases_dir
        self._audit_log_db_path = audit_log_db_path
        self._components: Optional[AppComponents] = None

    # ---- 组件图 ----

    @property
    def config(self) -> AppConfig:
        if self._config is None:
            self._config = get_app_config()
        return self._config

    @property
    def components(self) -> AppComponents:
        """已装配好的组件图（幂等，首次调用时构造）。"""
        if self._components is None:
            self._components = self._build_components()
        return self._components

    def _build_components(self) -> AppComponents:
        config = self.config
        sse_broker = SseBroker()
        audit_log = AuditLog(self._audit_log_db_path)
        model_gateway = ModelGateway(config=config, audit_log=audit_log)
        his_client = HisClient(config=config)
        dict_client = DictClient(config=config)
        mr_page_client = MrPageClient(config=config)

        analyse_agent = AnalyseAgent(model_gateway, audit_log, dict_client, sse_broker)
        locate_agent = LocateAgent(model_gateway, audit_log, dict_client, sse_broker)
        verify_agent = VerifyAgent(model_gateway, audit_log, dict_client, sse_broker)
        assign_agent = AssignAgent(model_gateway, audit_log, dict_client, sse_broker)

        ui_routes = UiRoutes(
            app_config=config,
            model_gateway=model_gateway,
            audit_log=audit_log,
            sse_broker=sse_broker,
            his_client=his_client,
            dict_client=dict_client,
            mr_page_client=mr_page_client,
            analyse_agent=analyse_agent,
            locate_agent=locate_agent,
            verify_agent=verify_agent,
            assign_agent=assign_agent,
            cases_dir=_resolve_cases_dir(self._cases_dir),
        )
        logger.info(
            "组件装配完成: model_available=%s cms_fallback=%s cases_dir=%s",
            config.is_model_available, config.cms_fallback_active, ui_routes.cases_dir,
        )
        return AppComponents(
            config=config,
            sse_broker=sse_broker,
            audit_log=audit_log,
            model_gateway=model_gateway,
            his_client=his_client,
            dict_client=dict_client,
            mr_page_client=mr_page_client,
            analyse_agent=analyse_agent,
            locate_agent=locate_agent,
            verify_agent=verify_agent,
            assign_agent=assign_agent,
            ui_routes=ui_routes,
        )

    # ---- 装配 ----

    def build(self) -> FastAPI:
        """返回装配完成的 :class:`FastAPI` 实例。"""
        components = self.components

        @asynccontextmanager
        async def lifespan(app: FastAPI) -> AsyncIterator[None]:
            """进程生命周期：建审计表 → 服务 → 关连接。"""
            await components.audit_log.init()
            logger.info("服务启动完成")
            try:
                yield
            finally:
                await components.audit_log.close()
                logger.info("服务已停止，审计库连接关闭")

        app = FastAPI(
            title=APP_TITLE,
            version=APP_VERSION,
            description=(
                "病案首页协同审核工作台：HIS 出院小结 → 4-Agent 抽取/定位/核验 → "
                "编码员人工敲定 → 提交病案首页库。模型与字典缺凭据时自动降级。"
            ),
            lifespan=lifespan,
        )
        app.state.components = components

        self._add_middleware(app)
        self._add_exception_handlers(app)

        app.include_router(components.ui_routes.router())
        if _STATIC_DIR.is_dir():
            app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
        else:  # pragma: no cover - 打包漏了静态目录时的兜底
            logger.warning("静态资源目录缺失，跳过 /static 挂载: %s", _STATIC_DIR)
        return app

    @staticmethod
    def _add_middleware(app: FastAPI) -> None:
        """挂中间件。

        ``add_middleware`` 是「后加的在外层」，所以先加 GZip 再加 CORS ——
        CORS 在最外层，才能给被压缩的响应补上 ``Access-Control-*`` 头。
        """
        app.add_middleware(
            SelectiveGZipMiddleware,
            minimum_size=_GZIP_MINIMUM_SIZE,
        )
        app.add_middleware(
            CORSMiddleware,
            allow_origin_regex=_LOOPBACK_ORIGIN_REGEX,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
        )

    @staticmethod
    def _add_exception_handlers(app: FastAPI) -> None:
        """注册全局异常处理（业务异常 → 固定 HTTP 状态码 + 错误码）。"""
        handlers = (
            (ModelUnavailableError, handle_model_unavailable),
            (ModelTimeoutError, handle_model_timeout),
            (ModelResponseParseError, handle_model_parse),
            (HisFieldError, handle_his_field_error),
            (HisUnauthorizedError, handle_his_unauthorized),
            (HisUnavailableError, handle_his_unavailable),
            (DictFormatError, handle_dict_format),
            (DictUnauthorizedError, handle_dict_unauthorized),
            (DictUnavailableError, handle_dict_unavailable),
            (MrPageSubmitError, handle_mr_page_submit),
            (MrPageUnauthorizedError, handle_mr_page_unauthorized),
            (MrPageUnavailableError, handle_mr_page_unavailable),
            (Exception, handle_unexpected),
        )
        for exc_class, handler in handlers:
            app.add_exception_handler(exc_class, handler)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _describe_config_error(exc: Exception) -> str:
    """把配置校验错误压成一句能发给信息科的话。

    :class:`~mr_coding_copilot.config.ConfigError` 是在 pydantic 的
    ``model_validator`` 里抛的（``ConfigError`` 继承 ``ValueError``），
    pydantic v2 会把它包成 :class:`pydantic.ValidationError` 再抛出 ——
    所以启动失败时**实际**看到的是 ValidationError，不是 ConfigError。
    两种都要接住，否则缺凭据位时用户看到的是一堆 pydantic 校验堆栈。
    """
    if isinstance(exc, ConfigError):
        return str(exc)
    if isinstance(exc, ValidationError):
        messages = [
            str(err.get("msg", "")).replace("Value error, ", "").strip()
            for err in exc.errors()
        ]
        messages = [m for m in messages if m]
        if messages:
            return "; ".join(messages)
    return str(exc)


def create_app() -> FastAPI:
    """工厂函数（``uvicorn --factory mr_coding_copilot.app:create_app``）。"""
    try:
        return AppFactory().build()
    except (ConfigError, ValidationError) as exc:
        raise SystemExit(
            "启动失败：必填凭据位缺失（详见 .env.example）—— " + _describe_config_error(exc)
        ) from exc


def _build_module_app() -> FastAPI:
    """模块级 ``app`` 构造：缺必填凭据位时给一句人话，而不是裸堆栈。"""
    try:
        return AppFactory().build()
    except (ConfigError, ValidationError) as exc:
        raise SystemExit(
            "启动失败：必填凭据位缺失（详见 .env.example）—— " + _describe_config_error(exc)
        ) from exc


#: 模块级实例，供 ``uvicorn mr_coding_copilot.app:app`` 引用。
app = _build_module_app()


def main(argv: Optional[list[str]] = None) -> int:
    """``python -m mr_coding_copilot.app`` 入口。"""
    parser = argparse.ArgumentParser(
        prog="python -m mr_coding_copilot.app",
        description="启动病案首页协同审核工作台（FastAPI + SSE）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8080, help="监听端口（默认 8080）")
    parser.add_argument("--log-level", default="info", help="uvicorn 日志级别")
    args = parser.parse_args(argv)

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


if __name__ == "__main__":  # pragma: no cover - 进程入口
    sys.exit(main())
