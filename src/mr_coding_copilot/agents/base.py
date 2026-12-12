"""4-Agent 公共基类。

每个 Agent 接收四件套依赖：

- ``model_gateway``：OpenAI-compatible 模型网关（缺凭据时 available()=False）。
- ``audit_log``：SQLite 审计日志（可选；None 时只打 logger.debug）。
- ``dict_client``：国家医保版 ICD 字典客户端（locate 阶段必须，其他 Agent 可传 None）。
- ``sse_broker``：SSE 实时推送 broker（可选；None 时只打 logger.debug）。

子 Agent 只需要实现自己的 ``async run(...)`` 业务方法，所有副作用（推 SSE、
写审计）走基类的两个 helper。**禁止**子 Agent 自行持有全局单例 ——
测试时统一构造新实例注入替身。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from ..schemas import AgentAttribution, AuditLogEntry

logger = logging.getLogger(__name__)


class BaseAgent:
    """4-Agent 公共基类。

    Args:
        model_gateway: OpenAI-compatible 模型网关；不可达时 Agent 须改走
            确定性降级路径（见 spec.md § 4 失败降级）。
        audit_log: SQLite 审计日志；``None`` 时 ``audit()`` 仅打 debug 日志。
        dict_client: 国家医保版 ICD 字典客户端；locate 阶段必传，其他 Agent 可传 None。
        sse_broker: SSE 实时推送 broker；``None`` 时 ``_emit()`` 仅打 debug 日志。
    """

    # 推送 / 审计失败时主流程**不**抛出 ——
    # SSE/Audit 都是辅助通道，关键业务（解析结果、过滤结果）由 Agent.run 自己负责。
    _SSE_FAIL_RETRIES: int = 0
    _AUDIT_FAIL_RETRIES: int = 0

    def __init__(
        self,
        model_gateway: Any,
        audit_log: Optional[Any] = None,
        dict_client: Optional[Any] = None,
        sse_broker: Optional[Any] = None,
    ) -> None:
        self.model_gateway = model_gateway
        self.audit_log = audit_log
        self.dict_client = dict_client
        self.sse_broker = sse_broker

    # ---- 子 Agent 唯一允许的副作用 helper ----

    async def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        """通过 SSE broker 推送一条事件给前端。

        broker 未注入或推送失败时**不**抛出（主流程继续），只打 warning 日志。
        业务关键事件由 Agent.run 自行持久化（落 audit_log），本通道仅作"实时显示"。
        """
        if self.sse_broker is None:
            logger.debug(
                "BaseAgent._emit broker 未注入: event=%s payload=%s",
                event_type, payload,
            )
            return
        try:
            publish = getattr(self.sse_broker, "publish", None)
            if publish is None:
                logger.warning(
                    "BaseAgent._emit broker 缺 publish() 方法: %s",
                    type(self.sse_broker).__name__,
                )
                return
            result = publish(event_type, payload)
            # 允许 broker.publish 是 async 或 sync；async 需 await
            if hasattr(result, "__await__"):
                await result
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "BaseAgent._emit 失败: event=%s err=%s",
                event_type, exc,
            )

    async def audit(
        self,
        agent_name: AgentAttribution,
        reason: str,
        *,
        before: str = "",
        after: str = "",
        case_id: str = "-",
        who: str = "agent",
    ) -> Optional[int]:
        """追加一条审计记录（业务级，非 model_gateway 级）。

        ``case_id`` 默认 ``"-"`` 表示非病例级调用（全局启动、降级原因等）；
        业务级调用须显式传 case_id。
        ``agent_attribution`` 必须落在 :data:`AgentAttribution` 五个值之一。
        AuditLog 未注入或 append 失败时**不**抛（主流程继续），仅打 warning 日志。

        Returns:
            AuditLog.append() 返回的 lastrowid；未注入或失败时为 None。
        """
        if self.audit_log is None:
            logger.debug(
                "BaseAgent.audit 未注入: agent=%s reason=%s",
                agent_name, reason,
            )
            return None
        try:
            entry = AuditLogEntry(
                case_id=case_id,
                who=who,
                before=before,
                after=after,
                reason=reason,
                agent_attribution=agent_name,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "BaseAgent.audit 构造 AuditLogEntry 失败: agent=%s reason=%s err=%s",
                agent_name, reason, exc,
            )
            return None
        try:
            append = getattr(self.audit_log, "append", None)
            if append is None:
                logger.warning(
                    "BaseAgent.audit audit_log 缺 append() 方法: %s",
                    type(self.audit_log).__name__,
                )
                return None
            result = append(entry)
            if hasattr(result, "__await__"):
                result = await result
            return int(result) if result is not None else None
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "BaseAgent.audit 追加失败: agent=%s reason=%s err=%s",
                agent_name, reason, exc,
            )
            return None


__all__ = ["BaseAgent"]
