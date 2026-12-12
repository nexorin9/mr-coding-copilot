"""SSE 实时推送 broker —— 内存 pub/sub。

设计要点：

- 一个 :class:`~mr_coding_copilot.sse.broker.SseBroker` 实例对应一个 FastAPI 进程；
  不跨进程共享（订阅端走 EventSource 持久连接，跨实例需要另接 Redis / 消息中间件）。
- 每个订阅者拿到一个独立 :class:`asyncio.Queue`，``maxsize=100``；订阅者
  通过 :func:`SseBroker.subscribe` 注册，UI 端 EventSource 断线时调
  :func:`SseBroker.unsubscribe` 清理。
- 推送 :func:`SseBroker.publish` 默认是 ``async``，但允许 sync 形式以兼容
  ``BaseAgent._emit`` 的 ``publish(...)`` 直接调用（不 await）—— broker 内部
  既支持 ``async def publish`` 也支持 ``def publish`` 两种实现，调用方透明。
- 当某订阅者消费太慢、队列写满时，broker 走「**丢弃最旧**」策略：先把队首
  ``get_nowait()`` 掉再 ``put_nowait()`` 新事件，保证 publisher **不阻塞**、
  subscriber 总能看到「最新一段」事件流。
- 事件体统一为 ``{"type": event_type, "data": payload}``，event_type 必须落在
  业务约定的 6 类字面量之一（``analyse_done / locate_done / verify_done /
  assign_committed / submit_done / audit_appended``）；broker 本身不强制
  校验，调用方传入新字面量时下游 SSE 路由透传即可。

不允许：

- 在 broker 内做业务校验（如检查 payload schema）—— broker 只负责 fan-out。
- 在 broker 内 await 订阅者消费完成 —— 否则会被慢订阅者拖垮整条流水线。
"""

from __future__ import annotations

from .broker import (
    SSE_MAX_QUEUE_SIZE,
    SseBroker,
    SseEvent,
    SseSubscriber,
    build_sse_event,
)

__all__ = [
    "SSE_MAX_QUEUE_SIZE",
    "SseBroker",
    "SseEvent",
    "SseSubscriber",
    "build_sse_event",
]
