"""SSE 内存 pub/sub broker 实现。

约定事件类型（6 类，由调用方保证落在这 6 个之一；broker 不强制校验）：

- ``analyse_done``：analyse Agent 抽完候选诊断短语。
- ``locate_done``：locate Agent 把短语映射到候选 ICD。
- ``verify_done``：verify Agent 跑完 5 条跨字段规则。
- ``assign_committed``：编码员在 UI 第 4 栏敲定一次改码（assign.commit_change）。
- ``submit_done``：病案首页库 POST 成功（submit_mr_page 200）。
- ``audit_appended``：审计链追加一条新行（assign / model_gateway 通用）。

调用示例：

    broker = SseBroker()
    q = broker.subscribe()
    await broker.publish("analyse_done", {"case_id": "C001", "count": 3})
    event = await q.get()           # {"type": "analyse_done", "data": {"case_id": "C001", "count": 3}}
    await broker.unsubscribe(q)
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable, Optional, TypedDict, Union

logger = logging.getLogger(__name__)


# 默认订阅者队列上限：超出后 broker 走「丢弃最旧」策略，UI 端只会丢早期事件
# 而不会被新事件阻塞。100 与原 spec 锁定一致。
SSE_MAX_QUEUE_SIZE: int = 100


class SseEvent(TypedDict):
    """推送给订阅者的事件统一形态。"""

    type: str
    data: dict[str, Any]


# 单个订阅者的实际对象：当前就是 asyncio.Queue，但留类型别名以便后续替换
# （比如改成 redis-pubsub 风格的 channel 句柄）。
SseSubscriber = asyncio.Queue


def build_sse_event(event_type: str, payload: dict[str, Any]) -> SseEvent:
    """构造一条 SSE 事件（type + data 两段式）。

    主要给 :class:`SseBroker` 内部和单测使用；UI 路由 ``/events/{case_id}``
    会再把 :class:`SseEvent` 序列化成 ``data: {json}\\n\\n`` 文本。
    """
    return SseEvent(type=event_type, data=payload)


class SseBroker:
    """内存 pub/sub broker：每个订阅者拿到一个独立的 :class:`asyncio.Queue`。

    线程 / 协程安全：

    - ``subscribe`` / ``unsubscribe`` 用 ``asyncio.Lock`` 串行化，避免
      ``set.add`` 与 ``set.remove`` 在并发 ``publish`` 过程中出现
      ``RuntimeError: Set changed size during iteration``。
    - ``publish`` 持锁时间极短，只做 **snapshot 拷贝** 后释放锁，再对每个
      queue 调 ``put_nowait``；snapshot 让 publisher 在慢订阅者阻塞
      ``put_nowait`` 期间仍能让后续 ``publish`` 顺利新增事件到其余订阅者。
    - 队列满时走「drop oldest」：``get_nowait()`` 队首 → 再 ``put_nowait()``。
      若 ``get_nowait()`` 也失败（极端：另一个协程同时清空），broker 直接
      ``logger.warning`` 后重新 ``put_nowait``，最多自旋 2 次。
    """

    # 「丢弃最旧」重试上限；超过后视为异常，logger.warning 后吞掉（保证
    # publisher 不被任何单订阅者拖垮）。
    _DROP_OLDEST_MAX_RETRIES: int = 2

    def __init__(self) -> None:
        # set 而非 list：subscribe / unsubscribe O(1)，且天然去重（同一 queue
        # 重复 subscribe 不会产生两个收件箱）。
        self._subscribers: set[asyncio.Queue] = set()
        # serialize mutations against concurrent publish snapshots
        self._lock: asyncio.Lock = asyncio.Lock()

    # ---- 订阅端 ----

    def subscribe(self) -> asyncio.Queue:
        """注册一个新订阅者，返回它的收件箱 :class:`asyncio.Queue`。

        调用方拿到 queue 后须自己消费（典型用法：UI 路由 ``/events/{case_id}``
        用 ``StreamingResponse`` 包装 ``queue.get()`` 循环，断线时调
        :func:`unsubscribe` 清理）。本方法**同步**、不阻塞，符合 FastAPI
        路由 ``def`` / ``async def`` 双形态。
        """
        queue: asyncio.Queue = asyncio.Queue(maxsize=SSE_MAX_QUEUE_SIZE)
        self._subscribers.add(queue)
        logger.debug(
            "SseBroker.subscribe 注册新订阅者；当前订阅者数=%d",
            len(self._subscribers),
        )
        return queue

    async def unsubscribe(self, queue: asyncio.Queue) -> None:
        """注销一个订阅者；若 queue 已满则丢弃最旧条目以避免内存泄漏。

        - 优先从 ``self._subscribers`` 移除（O(1)）；
        - 移除后该 queue 不再会被新事件 fan-out，可交给 GC 回收；
        - 若 queue 满，丢弃所有已堆积事件再返回（不阻塞调用方）。
        """
        async with self._lock:
            self._subscribers.discard(queue)

        drained = 0
        while True:
            try:
                queue.get_nowait()
                drained += 1
            except asyncio.QueueEmpty:
                break
        if drained:
            logger.debug(
                "SseBroker.unsubscribe 丢弃堆积事件: drained=%d", drained,
            )

    async def unsubscribe_all(self) -> int:
        """清空所有订阅者（用于 FastAPI lifespan 关闭时收尾）。

        与 :func:`unsubscribe` 保持一致:把每个 queue 里的堆积事件也一并
        丢弃,避免任何短时残留把订阅者 queue 撑成内存悬挂。

        Returns:
            被移除的订阅者数量。
        """
        async with self._lock:
            queues = list(self._subscribers)
            self._subscribers.clear()
            count = len(queues)

        for q in queues:
            drained = 0
            while True:
                try:
                    q.get_nowait()
                    drained += 1
                except asyncio.QueueEmpty:
                    break
            if drained:
                logger.debug(
                    "SseBroker.unsubscribe_all 丢弃堆积事件: queue=%s drained=%d",
                    id(q), drained,
                )
        return count

    # ---- 发布端 ----

    async def publish(self, event_type: str, payload: dict[str, Any]) -> int:
        """向 **当前所有** 订阅者推一条事件。

        Args:
            event_type: 事件类型字面量（``analyse_done`` 等 6 类之一）。
            payload: 事件数据（任意 JSON 可序列化 dict）。

        Returns:
            实际成功 ``put_nowait`` 到的订阅者数量（含丢弃最旧的最终
            成功情况）。若当前无订阅者，返回 0 且不抛错。
        """
        event = build_sse_event(event_type, payload)

        # 1. snapshot 当前订阅者集合（持锁期间不让 subscribe/unsubscribe 改 set）
        async with self._lock:
            targets: list[asyncio.Queue] = list(self._subscribers)

        if not targets:
            logger.debug(
                "SseBroker.publish 无订阅者: event_type=%s", event_type,
            )
            return 0

        # 2. 对每个订阅者做 fan-out；任何单订阅者的失败不得影响其他订阅者
        delivered = 0
        for q in targets:
            if self._enqueue_with_drop_oldest(q, event):
                delivered += 1
        return delivered

    def _enqueue_with_drop_oldest(
        self, queue: asyncio.Queue, event: SseEvent,
    ) -> bool:
        """把事件塞进订阅者 queue；满时丢弃最旧条目以保持「最新可见」语义。

        为什么不 await ``queue.put(...)``：
            SSE 端消费速度是 UI 渲染速度，慢订阅者会拖垮整个 publisher 链
            路；业务上「丢早期事件」比「阻塞 4 栏流水线」更可接受。
        """
        # fast path：直接 put_nowait 成功
        try:
            queue.put_nowait(event)
            return True
        except asyncio.QueueFull:
            pass

        # slow path：循环「丢弃队首 → 再 put_nowait」
        for _ in range(self._DROP_OLDEST_MAX_RETRIES):
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                # 极小概率：另一个协程刚好清空；直接 put_nowait 试一次
                pass
            try:
                queue.put_nowait(event)
                logger.debug(
                    "SseBroker.publish 触发 drop-oldest 策略: dropped=1",
                )
                return True
            except asyncio.QueueFull:
                # 极小概率：清出后又被并发塞满；继续循环
                continue
        logger.warning(
            "SseBroker.publish 推送失败,放弃该订阅者的事件: event_type=%s",
            event.get("type"),
        )
        return False

    # ---- 监控 / 调试 ----

    def subscriber_count(self) -> int:
        """当前订阅者数量（snapshot，非持锁；用于日志 / 监控 / 调试）。"""
        return len(self._subscribers)

    def has_subscriber(self, queue: asyncio.Queue) -> bool:
        """判断某个 queue 是否仍注册在 broker 上（多用于单测）。"""
        return queue in self._subscribers


# ---- 类型导出便利：让调用方可以 `from ... import SseSubscriber` 显式标注 ----
SubscriberQueue = Union[asyncio.Queue, Iterable[Any]]
OptionalSubscribers = Optional[set[asyncio.Queue]]


__all__ = [
    "SSE_MAX_QUEUE_SIZE",
    "SseBroker",
    "SseEvent",
    "SseSubscriber",
    "SubscriberQueue",
    "OptionalSubscribers",
    "build_sse_event",
]
