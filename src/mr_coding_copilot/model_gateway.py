"""OpenAI-compatible 单一 ModelGateway 网关。

设计原则（spec.md § 4 + GITHUB_SEED「按需模型网关」）：
- 业务层只调用 ModelGateway，不直连任何厂商 SDK。
- 只支持 OpenAI-compatible chat/completions 协议：POST {base_url}/chat/completions
  + Authorization: Bearer {api_key} + messages + model + response_format。
- 4 关键变量全可空：OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL / OPENAI_TIMEOUT
  任一缺失时 available()=False，调用方须自己走确定性降级路径
  （locate 走 DictClient.search() + verify 规则守门 + assign 纯人工），状态不被误推。
- 模型不可达 / 超时 / 响应不可解析都显式抛异常，**不**静默返回空；抛异常前
  调 StructuredLogger 记一条 JSON 行（error_code=model_unavailable）。
- 每次成功调用追加 AuditLogEntry（agent_attribution + reason）以便审计。
- 凭据位只在请求头中传，**禁止**写入日志或异常 message。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import httpx
from pydantic import ValidationError

from .config import AppConfig, get_app_config
from .observability import ErrorCode, get_structured_logger
from .schemas import AgentAttribution, AuditLogEntry

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 异常类（业务层 catch 后走确定性降级）
# ---------------------------------------------------------------------------

class ModelError(Exception):
    """ModelGateway 异常的公共基类。"""


class ModelUnavailableError(ModelError):
    """模型凭据缺失或显式声明降级：业务层应改走确定性方案。"""


class ModelTimeoutError(ModelError):
    """httpx.TimeoutException / connect timeout / read timeout。"""


class ModelResponseParseError(ModelError):
    """响应非 JSON、JSON 不合规、或缺 choices[0].message.content。"""


# ---------------------------------------------------------------------------
# 单一 ModelGateway
# ---------------------------------------------------------------------------

class ModelGateway:
    """OpenAI-compatible 单一模型网关。

    构造时即从 AppConfig 读 OPENAI_* 凭据位并设 is_available。
    业务层先 ``available()`` 检查再调 ``chat``；不可达时显式抛
    ModelUnavailableError，**不**静默返回空串或 None。

    审计（可选）：构造时传 ``audit_log`` 句柄（Task 9 落盘），每次成功
    调用追加 AuditLogEntry(agent_attribution, reason) 一行。
    """

    DEFAULT_TIMEOUT_S: float = 30.0
    DEFAULT_MODEL: str = "gpt-4o-mini"
    # 协议固定路径：OpenAI-compatible chat/completions
    CHAT_COMPLETIONS_PATH: str = "/chat/completions"

    def __init__(
        self,
        config: Optional[AppConfig] = None,
        audit_log: Optional[Any] = None,
    ) -> None:
        """读 AppConfig + 初始化 is_available / 协议参数。

        ``audit_log`` 是延迟注入的占位：期望实现 ``append(entry: AuditLogEntry)``，
        Task 9 会落 SQLite 实现；Task 5 保持可选，确保本任务独立可测。
        """
        self._config = config or get_app_config()
        self._audit_log = audit_log  # Optional[AuditLog] 注入

        # 协议参数（从 AppConfig 读）
        self.base_url: str = self._config.OPENAI_BASE_URL.strip()
        self.api_key: str = self._config.OPENAI_API_KEY.strip()
        self.model: str = (self._config.OPENAI_MODEL or self.DEFAULT_MODEL).strip()
        self.timeout_s: float = float(self._config.OPENAI_TIMEOUT or self.DEFAULT_TIMEOUT_S)

        # 可用性：base_url + api_key 同时非空
        self.is_available: bool = bool(self.base_url) and bool(self.api_key)

    # ---- 业务层检查入口 ----

    def available(self) -> bool:
        """业务层在 chat() 前调用一次；缺凭据直接走确定性降级。

        缺 OPENAI_BASE_URL 或 OPENAI_API_KEY 时返回 False。
        不会抛异常。
        """
        return self.is_available

    # ---- 核心：单次 chat 调用 ----

    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        agent_attribution: AgentAttribution = "analyse",
        response_format: Optional[dict[str, str]] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        """调用 OpenAI-compatible chat/completions。

        Args:
            messages: OpenAI 标准 messages 列表（[{"role": ..., "content": ...}, ...]）。
            agent_attribution: 哪个 Agent 在调用（写审计用，必须是 spec 里的 5 个之一）。
            response_format: 默认 ``{"type": "json_object"}``；传 None 表示不强结构化。
            model: 覆盖默认 model；为 None 用 self.model。
            timeout: 覆盖默认 timeout_s；为 None 用 self.timeout_s。

        Returns:
            解析后的 dict（来自 choices[0].message.content 的 JSON 字符串）。

        Raises:
            ModelUnavailableError: OPENAI_* 凭据缺失。
            ModelTimeoutError: 任何超时。
            ModelResponseParseError: 响应非 JSON / 结构不匹配。
        """
        if not self.is_available:
            get_structured_logger().error(
                ErrorCode.MODEL_UNAVAILABLE,
                "model_unavailable: OPENAI_BASE_URL / OPENAI_API_KEY 为空，走确定性降级",
                agent=str(agent_attribution),
                model=self.model,
            )
            raise ModelUnavailableError(
                "ModelGateway 不可用：OPENAI_BASE_URL 或 OPENAI_API_KEY 为空，"
                "业务层应改走确定性降级（locate 走 DictClient.search() + "
                "verify 规则守门 + assign 纯人工）"
            )

        if not isinstance(messages, list) or not messages:
            raise ValueError("messages 必须是非空 list[dict[str, str]]")
        for m in messages:
            if not isinstance(m, dict) or "role" not in m or "content" not in m:
                raise ValueError(
                    f"messages 每项必须是含 'role' + 'content' 的 dict，got {m!r}"
                )

        url = self.base_url.rstrip("/") + self.CHAT_COMPLETIONS_PATH
        use_model = (model or self.model).strip()
        use_timeout = float(timeout) if timeout is not None else self.timeout_s
        # 强结构化 JSON 输出：默认开
        body: dict[str, Any] = {
            "model": use_model,
            "messages": messages,
        }
        if response_format is None:
            body["response_format"] = {"type": "json_object"}
        else:
            body["response_format"] = response_format

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        # 调试日志：禁止把 api_key 写入
        logger.debug(
            "ModelGateway.chat model=%s messages=%d timeout=%.1fs",
            use_model, len(messages), use_timeout,
        )

        try:
            async with httpx.AsyncClient(timeout=use_timeout) as client:
                resp = await client.post(url, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise ModelTimeoutError(
                f"ModelGateway chat 超时（>{use_timeout:.1f}s）：{type(exc).__name__}"
            ) from exc
        except httpx.HTTPError as exc:
            # 其他传输层错误（连接失败、DNS、TLS 等）— 视为不可用降级
            raise ModelUnavailableError(
                f"ModelGateway 传输失败：{type(exc).__name__}"
            ) from exc

        # 状态码非 2xx — 视为不可达
        if resp.status_code < 200 or resp.status_code >= 300:
            # 状态码本身可以记日志；响应体里可能有上游错误信息
            logger.warning(
                "ModelGateway chat 非 2xx：status=%d body_len=%d",
                resp.status_code, len(resp.content),
            )
            raise ModelUnavailableError(
                f"ModelGateway 上游返回 {resp.status_code}（model={use_model}）"
            )

        # 解析响应
        try:
            payload = resp.json()
        except json.JSONDecodeError as exc:
            raise ModelResponseParseError(
                f"ModelGateway 响应非合法 JSON：{exc.msg}（line {exc.lineno} col {exc.colno}）"
            ) from exc

        # 提取 content
        try:
            choices = payload["choices"]
            if not isinstance(choices, list) or not choices:
                raise KeyError("choices 为空")
            content = choices[0]["message"]["content"]
        except (KeyError, TypeError, IndexError) as exc:
            raise ModelResponseParseError(
                f"ModelGateway 响应缺 choices[0].message.content：{exc}"
            ) from exc

        # content 可能是 str（json_object 模式）或已经是 dict（少数代理会预处理）
        if isinstance(content, dict):
            parsed: dict[str, Any] = content
        elif isinstance(content, str):
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError as exc:
                raise ModelResponseParseError(
                    f"ModelGateway choices[0].message.content 非合法 JSON：{exc.msg}"
                ) from exc
        else:
            raise ModelResponseParseError(
                f"ModelGateway content 类型意外：{type(content).__name__}"
            )

        if not isinstance(parsed, dict):
            raise ModelResponseParseError(
                f"ModelGateway 解析后应为 dict，实际为 {type(parsed).__name__}"
            )

        # 审计：成功调用追加一行（agent_attribution + reason）
        usage = payload.get("usage", {}) or {}
        prompt_tokens = usage.get("prompt_tokens", 0) or 0
        completion_tokens = usage.get("completion_tokens", 0) or 0
        await self._record_audit(
            agent_attribution=agent_attribution,
            reason=(
                f"model={use_model}, prompt_tokens={prompt_tokens}, "
                f"completion_tokens={completion_tokens}"
            ),
        )

        return parsed

    # ---- 审计 hook（延迟注入） ----

    async def _record_audit(
        self,
        agent_attribution: AgentAttribution,
        reason: str,
    ) -> None:
        """成功调用后追加 AuditLogEntry。

        ``audit_log`` 由构造时注入（Task 9 落 SQLite），为 None 时仅打日志。
        真实 :class:`AuditLog.append` 是协程；测试替身可能是同步的 —— 这里同时
        兼容两者（``await`` 仅在返回 awaitable 时进行），否则真实网关每次成功
        调用都会泄漏一个未 await 的协程、审计永远不落库。
        AuditLogEntry 自身需要 case_id + who；本层不持有业务上下文，
        因此用 'system' 作为 who，case_id='-' 表示非病例级调用。
        业务层 Agent 会在调用 ModelGateway 后另写业务级 AuditLogEntry。
        """
        if self._audit_log is None:
            logger.debug(
                "ModelGateway 审计未注入：agent=%s reason=%s",
                agent_attribution, reason,
            )
            return
        entry = AuditLogEntry(
            case_id="-",
            who="model_gateway",
            before="",
            after="",
            reason=reason,
            agent_attribution=agent_attribution,
        )
        try:
            result = self._audit_log.append(entry)
            if hasattr(result, "__await__"):
                await result
        except Exception as exc:  # 审计失败不影响主流程
            logger.warning("ModelGateway 审计追加失败：%s", exc)


__all__ = [
    "ModelGateway",
    "ModelError",
    "ModelUnavailableError",
    "ModelTimeoutError",
    "ModelResponseParseError",
]
