"""病案首页库 POST 写客户端（Idempotency-Key + 失败回滚）。

业务对象
--------
编码员在浏览器点「确认落库」时，本客户端把 :class:`MRPage` 24 字段
POST 到病案首页库。落库成功后写 AuditLog；4xx / 5xx / 超时时抛
:class:`MrPageSubmitError` 让 UI 把 4 栏状态回滚到草稿态。

调用规范
--------
POST {MR_PAGE_API_URL}/{case_id}/submit
  - 约定：``MR_PAGE_API_URL`` 通常已经包含 ``/cases`` 前缀（如
    ``https://mrpage.test.local/cases``），本客户端只补
    ``/{case_id}/submit``，避免重复 ``/cases``。
Authorization: Bearer {MR_PAGE_API_TOKEN}
Idempotency-Key: {case_id}::{dict_version}
Content-Type: application/json

``Idempotency-Key = case_id + "::" + dict_version``：同一份编码结果重提
不会触发服务端副作用（服务端按 Idempotency-Key 去重）。客户端另维护一份
内存缓存：``(case_id, dict_version) → SubmitResult``，重复提交直接返回
缓存，避免任何外发调用。

失败模型
--------
- 200 / 201 / 204：返回 :class:`SubmitResult`（2xx 都算成功）
- 4xx：抛 :class:`MrPageSubmitError`（业务错误，含 status_code + 前 500 字
  响应体用于排查），UI 把 4 栏回滚到草稿态
- 5xx：抛 :class:`MrPageSubmitError`（服务端故障）
- 401 / 403：抛 :class:`MrPageUnauthorizedError`（业务层必须提示编码员
  联系信息科，绝不静默重试）
- 超时 / 连接失败：抛 :class:`MrPageUnavailableError`（可重试）
- 响应非 JSON / 顶层非 dict：抛 :class:`MrPageSubmitError`（解析失败）

凭据 / 安全
-----------
Bearer token 从 :class:`AppConfig.MR_PAGE_API_TOKEN` 读，**禁止**硬编码
或写进日志。响应体只截前 500 字进异常 message，**禁止**写进日志。
``Idempotency-Key`` 不含任何患者可识别信息（仅 case_id + dict_version）。

唯一硬红线
--------
不落患者姓名 / 身份证 / 联系电话。MRPage 24 字段本身就不含 PII，POST
body 也只含业务字段。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import httpx

from ..config import AppConfig, get_app_config
from ..observability import ErrorCode, get_structured_logger
from ..schemas import MRPage, SubmitResult

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 异常类（业务层 catch 后走不同分支）
# ---------------------------------------------------------------------------

class MrPageClientError(Exception):
    """病案首页库写客户端异常的公共基类。"""


class MrPageSubmitError(MrPageClientError):
    """病案首页库 4xx / 5xx / 解析失败。``status_code`` + ``response_body_preview``。

    前 500 字响应体只用于 UI 错误提示与排障，**禁止**写进日志。
    """

    def __init__(
        self,
        case_id: str,
        dict_version: str,
        status_code: int,
        response_body_preview: str,
        *,
        message: Optional[str] = None,
    ) -> None:
        self.case_id = case_id
        self.dict_version = dict_version
        self.status_code = int(status_code)
        # ``response_body_preview`` 已被 :func:`_truncate_body` 截到 ≤501 字符
        # （前 500 字 + 可选 1 个省略号）；此处不再二次截断，否则会吃掉
        # 末尾的省略号。调用方应只传 :func:`_truncate_body` 的返回值。
        self.response_body_preview: str = response_body_preview or ""
        text = (
            message
            or f"病案首页库提交失败 case_id={case_id!r} dict_version={dict_version!r} "
               f"status={self.status_code}"
        )
        super().__init__(text)


class MrPageUnauthorizedError(MrPageClientError):
    """病案首页库 401 / 403。业务层必须显示给编码员去联系信息科。"""


class MrPageUnavailableError(MrPageClientError):
    """病案首页库超时 / 连接失败 / 5xx（走重试或降级）。"""


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------

# 响应体截取长度
_RESPONSE_BODY_PREVIEW_LEN: int = 500


def _build_idempotency_key(case_id: str, dict_version: str) -> str:
    """Idempotency-Key = case_id + "::" + dict_version。

    服务端按此键去重：同一 case_id + dict_version 重提不触发副作用。
    """
    if not case_id or not case_id.strip():
        raise ValueError("case_id 必填且非空")
    if not dict_version or not dict_version.strip():
        raise ValueError("dict_version 必填且非空")
    return f"{case_id.strip()}::{dict_version.strip()}"


def _truncate_body(raw: bytes, *, limit: int = _RESPONSE_BODY_PREVIEW_LEN) -> str:
    """把响应体 bytes 截到前 ``limit`` 字符（先尝试 utf-8 解码，失败按 latin-1 兜底）。

    不写进日志；只进 :class:`MrPageSubmitError` 的 message 给 UI 排障。
    """
    if not raw:
        return ""
    try:
        text = raw.decode("utf-8", errors="replace")
    except LookupError:
        text = raw.decode("latin-1", errors="replace")
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _serialize_mr_page(mr_page: MRPage) -> dict[str, Any]:
    """把 :class:`MRPage` 序列化为可 POST 的 dict（datetime → ISO 8601）。"""
    return json.loads(mr_page.model_dump_json())


class MrPageClient:
    """病案首页库 POST 写客户端。

    构造时从 :class:`AppConfig` 读 ``MR_PAGE_API_URL`` / ``MR_PAGE_API_TOKEN`` /
    ``MR_PAGE_API_TIMEOUT``；维护一份 ``(case_id, dict_version) → SubmitResult``
    内存缓存，避免重复 POST。

    使用方式::

        client = MrPageClient()
        result = await client.submit_mr_page(mr_page)
        # result.case_id / dict_version / submitted_at / http_status / server_msg

    失败抛出 :class:`MrPageSubmitError` / :class:`MrPageUnauthorizedError` /
    :class:`MrPageUnavailableError` 之一；业务层根据类型决定 UI 提示与回滚。
    """

    SUBMIT_PATH_TEMPLATE: str = "/{case_id}/submit"

    def __init__(self, config: Optional[AppConfig] = None) -> None:
        self._config = config or get_app_config()
        self.base_url: str = self._config.MR_PAGE_API_URL.strip()
        self.api_token: str = self._config.MR_PAGE_API_TOKEN.strip()
        self.timeout_s: float = float(self._config.MR_PAGE_API_TIMEOUT)

        if not self.base_url:
            raise MrPageUnavailableError("MR_PAGE_API_URL 未配置，MrPageClient 不可用")

        # 进程级缓存：(case_id, dict_version) → SubmitResult
        # 用于防止重复 POST 触发服务端副作用。线程安全考量：
        #   - 本客户端方法都是 async（单线程事件循环）
        #   - 缓存读写都在事件循环线程内完成，无并发
        self._cache: dict[tuple[str, str], SubmitResult] = {}

    # ---- URL 构造 ----

    def _submit_url(self, case_id: str) -> str:
        if not case_id or not case_id.strip():
            raise ValueError("case_id 必填且非空")
        path = self.SUBMIT_PATH_TEMPLATE.format(case_id=case_id.strip())
        return self.base_url.rstrip("/") + path

    # ---- 缓存 helper ----

    def _cache_get(self, case_id: str, dict_version: str) -> Optional[SubmitResult]:
        return self._cache.get((case_id.strip(), dict_version.strip()))

    def _cache_put(self, result: SubmitResult) -> None:
        self._cache[(result.case_id.strip(), result.dict_version.strip())] = result

    def cache_size(self) -> int:
        """返回当前缓存条目数（测试 / 排障用）。"""
        return len(self._cache)

    def clear_cache(self) -> None:
        """清空缓存（测试 / 重置用）。"""
        self._cache.clear()

    # ---- 入口 ----

    async def submit_mr_page(self, mr_page: MRPage) -> SubmitResult:
        """把 :class:`MRPage` POST 到病案首页库。

        重复 POST 防御：
        - 缓存命中（同一 case_id + dict_version 已成功过）→ 直接返回缓存结果，
          **不**外发请求
        - 缓存未命中 → 外发 POST；2xx 后写入缓存

        Args:
            mr_page: 24 字段病案首页 payload。

        Returns:
            :class:`SubmitResult`：case_id + dict_version + submitted_at +
            http_status + server_msg。

        Raises:
            MrPageSubmitError: 4xx / 5xx / 解析失败（status_code + 前 500 字响应体）。
            MrPageUnauthorizedError: 401 / 403。
            MrPageUnavailableError: 超时 / 连接失败。
        """
        case_id = mr_page.case_id
        dict_version = mr_page.dict_version

        # ---- 缓存命中：直接返回（避免重复 POST 触发服务端副作用） ----
        cached = self._cache_get(case_id, dict_version)
        if cached is not None:
            logger.info(
                "MrPageClient.submit_mr_page 缓存命中 case_id=%s dict_version=%s "
                "http_status=%s",
                case_id, dict_version, cached.http_status,
            )
            return cached

        url = self._submit_url(case_id)
        idempotency_key = _build_idempotency_key(case_id, dict_version)
        payload = _serialize_mr_page(mr_page)

        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Idempotency-Key": idempotency_key,
        }

        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            logger.warning(
                "MrPageClient.submit_mr_page 超时 case_id=%s dict_version=%s timeout=%.1fs",
                case_id, dict_version, self.timeout_s,
            )
            raise MrPageUnavailableError(
                f"病案首页库提交超时（>{self.timeout_s:.1f}s）case_id={case_id!r} "
                f"dict_version={dict_version!r}"
            ) from exc
        except httpx.HTTPError as exc:
            # 连接失败 / DNS / TLS 等
            logger.warning(
                "MrPageClient.submit_mr_page 传输失败 case_id=%s dict_version=%s err=%s",
                case_id, dict_version, type(exc).__name__,
            )
            raise MrPageUnavailableError(
                f"病案首页库传输失败：{type(exc).__name__} case_id={case_id!r} "
                f"dict_version={dict_version!r}"
            ) from exc

        # ---- 状态码分支 ----
        status = resp.status_code

        # 401 / 403：鉴权失败 — 业务层必须让编码员联系信息科
        if status in (401, 403):
            raise MrPageUnauthorizedError(
                f"病案首页库鉴权失败 status={status} case_id={case_id!r} "
                f"dict_version={dict_version!r}"
            )

        # 5xx：服务端故障
        if 500 <= status < 600:
            preview = _truncate_body(resp.content)
            get_structured_logger().error(
                ErrorCode.MR_PAGE_5XX,
                f"病案首页库 5xx status={status}",
                case_id=case_id,
            )
            raise MrPageSubmitError(
                case_id=case_id,
                dict_version=dict_version,
                status_code=status,
                response_body_preview=preview,
            )

        # 4xx：业务错误
        if 400 <= status < 500:
            preview = _truncate_body(resp.content)
            # 409 Conflict 单独归因：服务端已有同 Idempotency-Key 但内容不一致，
            # 提示编码员"这份已提交过，勿重复改"，不与普通 4xx 混为一谈。
            if status == 409:
                get_structured_logger().error(
                    ErrorCode.IDEMPOTENCY_KEY_CONFLICT,
                    "病案首页库 Idempotency-Key 冲突（409）",
                    case_id=case_id,
                    dict_version=dict_version,
                )
            raise MrPageSubmitError(
                case_id=case_id,
                dict_version=dict_version,
                status_code=status,
                response_body_preview=preview,
            )

        # 其它非 2xx
        if status < 200 or status >= 300:
            preview = _truncate_body(resp.content)
            raise MrPageSubmitError(
                case_id=case_id,
                dict_version=dict_version,
                status_code=status,
                response_body_preview=preview,
            )

        # ---- 2xx：解析响应 ----
        raw: bytes = resp.content
        text_preview = _truncate_body(raw)
        server_msg: str = ""
        try:
            payload_resp = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            # 2xx 但响应非合法 JSON：视为服务端 bug，抛 submit error 让 UI 回滚
            raise MrPageSubmitError(
                case_id=case_id,
                dict_version=dict_version,
                status_code=status,
                response_body_preview=text_preview,
                message=f"病案首页库 2xx 但响应非合法 JSON case_id={case_id!r}",
            ) from exc

        if isinstance(payload_resp, dict):
            # 兼容 ``{"msg": "..."}`` / ``{"message": "..."}`` / ``{"server_msg": "..."}``
            for key in ("msg", "message", "server_msg"):
                v = payload_resp.get(key)
                if isinstance(v, str):
                    server_msg = v[:256]
                    break

            # 服务端若回 case_id / dict_version，做一致性提示
            returned_case = payload_resp.get("case_id")
            if isinstance(returned_case, str) and returned_case.strip() and returned_case.strip() != case_id:
                logger.warning(
                    "MrPageClient.submit_mr_page case_id 不一致 requested=%s returned=%s",
                    case_id, returned_case,
                )
            returned_version = payload_resp.get("dict_version")
            if isinstance(returned_version, str) and returned_version.strip() and returned_version.strip() != dict_version:
                logger.warning(
                    "MrPageClient.submit_mr_page dict_version 不一致 requested=%s returned=%s",
                    dict_version, returned_version,
                )
        # payload_resp 非 dict：忽略，按空 server_msg 处理

        result = SubmitResult(
            case_id=case_id,
            dict_version=dict_version,
            http_status=status,
            server_msg=server_msg,
        )

        # ---- 写入缓存（防止重复 POST 触发服务端副作用） ----
        self._cache_put(result)
        logger.info(
            "MrPageClient.submit_mr_page 成功 case_id=%s dict_version=%s http_status=%s",
            case_id, dict_version, status,
        )
        return result


__all__ = [
    "MrPageClient",
    "MrPageClientError",
    "MrPageSubmitError",
    "MrPageUnauthorizedError",
    "MrPageUnavailableError",
]
