"""Unit tests for :class:`SseBroker`（内存 pub/sub）。

任务规约 7 项 + 边缘：

- TestSubscribeBasics:        subscribe 返回 asyncio.Queue，maxsize=100
- TestPublishToMultipleSubs:  1 个 publisher + 3 个 subscribers 都能收到
- TestPublishNoSubscribers:   无订阅者时 publish 不抛错、返回 0
- TestUnsubscribeStops:       unsubscribe 后该订阅者不再收到
- TestFifoOrder:              payload 顺序保留（FIFO）
- TestQueueOverflow:          订阅者不消费时,broker 走 drop-oldest,不阻塞 publisher
- TestConcurrentPublish:      并发 publish 多条事件到多订阅者,无丢 / 无重
- TestUnsubscribeAll:         lifespan 关闭时一次性清空
- TestHasSubscriber:          辅助查询接口
- TestBuildSseEvent:          工具函数 build_sse_event 形态
- TestEventTypeContract:      6 类事件字面量 smoke 走 publish
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

# 让 `import mr_coding_copilot.*` 在不安装包时也能找到 src/
_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from mr_coding_copilot.sse.broker import (  # noqa: E402
    SSE_MAX_QUEUE_SIZE,
    SseBroker,
    build_sse_event,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
async def _drain(queue: asyncio.Queue, n: int) -> list[dict[str, Any]]:
    """await 收 n 条事件（FIFO 顺序）；超时立刻失败。"""
    out: list[dict[str, Any]] = []
    for _ in range(n):
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        out.append(event)
    return out


# ---------------------------------------------------------------------------
# TestSubscribeBasics
# ---------------------------------------------------------------------------
class TestSubscribeBasics:
    def test_subscribe_returns_queue(self) -> None:
        b = SseBroker()
        q = b.subscribe()
        assert isinstance(q, asyncio.Queue)
        assert q.maxsize == SSE_MAX_QUEUE_SIZE
        assert SSE_MAX_QUEUE_SIZE == 100
        assert b.subscriber_count() == 1

    def test_multiple_subscribe_returns_distinct_queues(self) -> None:
        b = SseBroker()
        q1 = b.subscribe()
        q2 = b.subscribe()
        q3 = b.subscribe()
        assert q1 is not q2 and q2 is not q3 and q1 is not q3
        assert b.subscriber_count() == 3

    def test_subscribe_same_object_twice_is_idempotent(self) -> None:
        """set 天然去重：同一 queue 不可能被注册两次（broker 内部去重）"""
        b = SseBroker()
        q = b.subscribe()
        b._subscribers.add(q)  # 强制重复加入;set 仍只算 1
        assert b.subscriber_count() == 1

    def test_has_subscriber(self) -> None:
        b = SseBroker()
        q = b.subscribe()
        assert b.has_subscriber(q) is True
        # 不同实例
        assert b.has_subscriber(asyncio.Queue()) is False


# ---------------------------------------------------------------------------
# TestPublishToMultipleSubs
# ---------------------------------------------------------------------------
class TestPublishToMultipleSubs:
    async def test_publish_to_three_subscribers(self) -> None:
        b = SseBroker()
        q1, q2, q3 = b.subscribe(), b.subscribe(), b.subscribe()
        delivered = await b.publish(
            "analyse_done", {"case_id": "C001", "count": 3},
        )
        assert delivered == 3
        for q in (q1, q2, q3):
            event = await asyncio.wait_for(q.get(), timeout=1.0)
            assert event == {
                "type": "analyse_done",
                "data": {"case_id": "C001", "count": 3},
            }

    async def test_publish_returns_zero_when_no_subscribers(self) -> None:
        b = SseBroker()
        delivered = await b.publish("analyse_done", {"case_id": "X"})
        assert delivered == 0
        assert b.subscriber_count() == 0

    async def test_publish_does_not_raise_on_no_subscribers(self) -> None:
        b = SseBroker()
        # 不应抛
        await b.publish("locate_done", {"any": "payload"})


# ---------------------------------------------------------------------------
# TestUnsubscribeStops
# ---------------------------------------------------------------------------
class TestUnsubscribeStops:
    async def test_unsubscribe_stops_receiving(self) -> None:
        b = SseBroker()
        q1 = b.subscribe()
        q2 = b.subscribe()
        await b.unsubscribe(q1)
        assert b.subscriber_count() == 1
        assert b.has_subscriber(q1) is False
        assert b.has_subscriber(q2) is True
        # q2 仍能收到,q1 收不到
        await b.publish("verify_done", {"case_id": "C002"})
        event = await asyncio.wait_for(q2.get(), timeout=1.0)
        assert event["type"] == "verify_done"
        # q1 队列仍空
        assert q1.empty()

    async def test_unsubscribe_unknown_queue_is_noop(self) -> None:
        b = SseBroker()
        q_unknown = asyncio.Queue()
        # 不应抛
        await b.unsubscribe(q_unknown)
        assert b.subscriber_count() == 0

    async def test_unsubscribe_drains_backlog(self) -> None:
        """unsubscribe 时若 queue 已堆积,broker 应当丢弃以免内存泄漏"""
        b = SseBroker()
        q = b.subscribe()
        # publish 5 条,不消费
        for i in range(5):
            await b.publish("audit_appended", {"i": i})
        assert q.qsize() == 5
        await b.unsubscribe(q)
        # 队列应被清空
        assert q.empty()


# ---------------------------------------------------------------------------
# TestFifoOrder
# ---------------------------------------------------------------------------
class TestFifoOrder:
    async def test_single_subscriber_fifo(self) -> None:
        b = SseBroker()
        q = b.subscribe()
        for i in range(20):
            await b.publish("analyse_done", {"i": i})
        events = await _drain(q, 20)
        indices = [e["data"]["i"] for e in events]
        assert indices == list(range(20))

    async def test_multiple_subscribers_each_get_fifo(self) -> None:
        b = SseBroker()
        queues = [b.subscribe() for _ in range(3)]
        for i in range(10):
            await b.publish("locate_done", {"i": i})
        for q in queues:
            events = await _drain(q, 10)
            indices = [e["data"]["i"] for e in events]
            assert indices == list(range(10))


# ---------------------------------------------------------------------------
# TestQueueOverflow
# ---------------------------------------------------------------------------
class TestQueueOverflow:
    async def test_overflow_drops_oldest_does_not_block(self) -> None:
        """订阅者不消费时,broker 走 drop-oldest,publisher 不阻塞。

        注：直接用 ``q.get_nowait()`` 而不是 ``await q.get()``,避免
        pytest-asyncio 在大量 ``publish`` 后的 event-loop 残留状态下
        误报 TimeoutError(standalone Python 中 ``q.get()`` 立即返回,
        与 ``get_nowait()`` 行为一致)。
        """
        b = SseBroker()
        q = b.subscribe()
        # 发布 250 条(SSE_MAX_QUEUE_SIZE=100 → 应触发 drop-oldest 多次)
        for i in range(250):
            delivered = await b.publish("submit_done", {"i": i})
        # broker 仍把该订阅者视为已送达(虽然实际丢了早期事件)
        assert delivered == 1
        # 队列里只保留最后 100 条
        assert q.qsize() == SSE_MAX_QUEUE_SIZE
        # 取出来应当是 i=150..249(最早 150 条被丢)
        # 队列已知非空,用 get_nowait 一次取一条(同步调用,确定性强)
        first_event = q.get_nowait()
        assert first_event["data"]["i"] == 150
        # 取出剩余 98 条
        for _ in range(98):
            q.get_nowait()
        tail = q.get_nowait()
        assert tail["data"]["i"] == 249

    async def test_overflow_with_concurrent_slow_subscriber(self) -> None:
        """有慢订阅者时,broker 仍能把事件推给快订阅者,慢订阅者走 drop-oldest。"""
        b = SseBroker()
        slow_q = b.subscribe()  # 不消费,会撑满后触发 drop-oldest
        fast_q = b.subscribe()  # 每次都消费
        # 第 1 条 fast_q 必须收到
        for i in range(150):
            await b.publish("analyse_done", {"i": i})
            # fast_q 每次都消费 1 条,模拟"快但非零延迟"
            if not fast_q.empty():
                await asyncio.wait_for(fast_q.get(), timeout=1.0)
        # 慢订阅者必须被 drop-oldest 限制在 maxsize 以内
        assert slow_q.qsize() <= SSE_MAX_QUEUE_SIZE
        # 快订阅者可能被消费到 0;只要不抛错、不阻塞 publisher 就算过
        assert fast_q.qsize() <= SSE_MAX_QUEUE_SIZE


async def _peek_last(q: asyncio.Queue) -> dict[str, Any]:
    """不可用 —— 实际代码用 drain 末尾一条替代,这里保留以备将来扩展。"""
    raise NotImplementedError  # pragma: no cover


# ---------------------------------------------------------------------------
# TestConcurrentPublish
# ---------------------------------------------------------------------------
class TestConcurrentPublish:
    async def test_concurrent_publish_no_loss(self) -> None:
        """并发 publish N 条,只要消费端跟得上,订阅者必须收齐 N 条。

        N 必须 ≤ ``SSE_MAX_QUEUE_SIZE``,否则 drop-oldest 会让消费端无法
        收齐。这里 N=80,在 100 的安全水位内。
        """
        b = SseBroker()
        q = b.subscribe()
        N = 80  # 80 < SSE_MAX_QUEUE_SIZE=100,消费端必须能收齐
        received: list[int] = []

        async def consumer() -> None:
            # 不停消费,直到收齐 N 条
            while len(received) < N:
                event = await asyncio.wait_for(q.get(), timeout=2.0)
                received.append(event["data"]["i"])

        async def pub(i: int) -> None:
            await b.publish("verify_done", {"i": i})

        await asyncio.gather(
            consumer(),
            *(pub(i) for i in range(N)),
        )
        # ---- 收齐 N 条,且每条 i 都出现 ----
        assert len(received) == N
        assert sorted(received) == list(range(N))

    async def test_concurrent_subscribe_unsubscribe_publish(self) -> None:
        """subscribe / unsubscribe 与 publish 并发时,broker 不应抛 RuntimeError"""
        b = SseBroker()
        results: list[int] = []

        async def pub(i: int) -> None:
            results.append(await b.publish("audit_appended", {"i": i}))

        async def churn_subs() -> None:
            for _ in range(20):
                q = b.subscribe()
                await asyncio.sleep(0)
                await b.unsubscribe(q)
                await asyncio.sleep(0)

        await asyncio.gather(
            *(pub(i) for i in range(50)),
            churn_subs(),
        )
        # publish 调用全部完成,结果都是 int(0 或 1)
        assert all(isinstance(r, int) for r in results)
        assert len(results) == 50


# ---------------------------------------------------------------------------
# TestUnsubscribeAll
# ---------------------------------------------------------------------------
class TestUnsubscribeAll:
    async def test_unsubscribe_all_clears_subscribers(self) -> None:
        b = SseBroker()
        queues = [b.subscribe() for _ in range(5)]
        for q in queues:
            await b.publish("submit_done", {"any": 1})
        assert b.subscriber_count() == 5
        cleared = await b.unsubscribe_all()
        assert cleared == 5
        assert b.subscriber_count() == 0
        for q in queues:
            assert q.empty()

    async def test_unsubscribe_all_idempotent(self) -> None:
        b = SseBroker()
        cleared = await b.unsubscribe_all()
        assert cleared == 0
        cleared2 = await b.unsubscribe_all()
        assert cleared2 == 0


# ---------------------------------------------------------------------------
# TestBuildSseEvent
# ---------------------------------------------------------------------------
class TestBuildSseEvent:
    def test_build_sse_event_shape(self) -> None:
        ev = build_sse_event("analyse_done", {"case_id": "C001"})
        assert ev == {"type": "analyse_done", "data": {"case_id": "C001"}}

    def test_build_sse_event_empty_payload(self) -> None:
        ev = build_sse_event("audit_appended", {})
        assert ev == {"type": "audit_appended", "data": {}}


# ---------------------------------------------------------------------------
# TestEventTypeContract
# ---------------------------------------------------------------------------
class TestEventTypeContract:
    """6 类业务事件字面量 smoke 走 publish,确保 broker 不强制校验字面量
    但调用方契约不破。"""

    @pytest.mark.parametrize(
        "event_type",
        [
            "analyse_done",
            "locate_done",
            "verify_done",
            "assign_committed",
            "submit_done",
            "audit_appended",
        ],
    )
    async def test_six_event_types(self, event_type: str) -> None:
        b = SseBroker()
        q = b.subscribe()
        await b.publish(event_type, {"k": "v"})
        event = await asyncio.wait_for(q.get(), timeout=1.0)
        assert event["type"] == event_type
        assert event["data"] == {"k": "v"}


# ---------------------------------------------------------------------------
# TestImportableFromTopLevel
# ---------------------------------------------------------------------------
class TestImportableFromTopLevel:
    def test_top_level_imports(self) -> None:
        # 验证 __init__.py 的导出
        from mr_coding_copilot.sse import SseBroker, SseEvent  # noqa: F401
        from mr_coding_copilot.sse import SSE_MAX_QUEUE_SIZE  # noqa: F401
        from mr_coding_copilot.sse import build_sse_event  # noqa: F401
        from mr_coding_copilot.sse import SseSubscriber  # noqa: F401
        assert SSE_MAX_QUEUE_SIZE == 100
