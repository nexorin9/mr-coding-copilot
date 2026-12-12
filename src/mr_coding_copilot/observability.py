"""可观测性 —— 结构化日志（JSON 行）+ 统一错误码 + 每分钟运行摘要。

为什么单独一层
--------------
信息科排查「今天 3 号窗口的编码员提交失败」时,需要的不是散文式日志,
而是能直接 grep / 灌进日志平台的**一行一条 JSON**::

    {"ts":"2026-10-18T09:30:00.123456+00:00","level":"error","event":"HIS 病程拉取失败",
     "case_id":"C001","agent":null,"latency_ms":null,"error_code":"his_unavailable"}

统一错误码表（ErrorCode）与 app.py 的全局异常处理共用同一批小写字符串,
编码员 / 信息科看 ``error_code`` 就能判断该找谁。

指标摘要（MetricsCollector）
----------------------------
按 **分钟桶**统计:成功率、平均延迟、各错误码计数。UI 排障页或运维脚本
随时可取某一分钟快照,不需要外部时序库。

不变量
------
- 本模块**只观测、不改状态**：任何记录动作都不抛、不阻塞业务路径。
- 日志行不含任何凭据位（token / api_key 一律禁止作为 ctx 传入,
  ``_sanitize_ctx`` 会把疑似密钥字段名打码）。
- 默认输出到 **stdout**（未配置 logging 的裸进程也能看到 JSON 行,
  满足 ``python -c 'StructuredLogger().info("test")' 输出 JSON 行``）。
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 统一错误码表
# ---------------------------------------------------------------------------


class ErrorCode(str, Enum):
    """全产品统一错误码（值与 app.py 全局异常处理的 ``error_code`` 字段对齐）。"""

    MODEL_UNAVAILABLE = "model_unavailable"
    HIS_FIELD_MISSING = "his_field_missing"
    HIS_UNAVAILABLE = "his_unavailable"
    DICT_UNAVAILABLE = "dict_unavailable"
    MR_PAGE_5XX = "mr_page_5xx"
    IDEMPOTENCY_KEY_CONFLICT = "idempotency_key_conflict"
    ASSIGN_NO_DRAFT = "assign_no_draft"


# ctx 里疑似凭据的字段名 → 打码（防误传）
_SENSITIVE_CTX_KEYS: frozenset[str] = frozenset({
    "api_key", "apikey", "token", "authorization", "bearer",
    "secret", "password", "openai_api_key",
})


def _sanitize_ctx(ctx: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in ctx.items():
        out[k] = "***" if str(k).lower() in _SENSITIVE_CTX_KEYS else v
    return out


# ---------------------------------------------------------------------------
# StructuredLogger
# ---------------------------------------------------------------------------


class StructuredLogger:
    """JSON 行结构化日志器。

    字段（固定顺序,空字段省略）::

        ts / level / event / case_id / agent / latency_ms / error_code / <自由 ctx...>

    默认往名为 ``mr_coding_copilot.observability`` 的 logger 上挂一个
    stdout StreamHandler（propagate=False,避免与 root handler 双写）。
    """

    LOGGER_NAME = "mr_coding_copilot.observability"

    def __init__(self, name: Optional[str] = None, stream: Any = None) -> None:
        self._logger = logging.getLogger(name or self.LOGGER_NAME)
        if not self._logger.handlers:
            handler = logging.StreamHandler(stream or sys.stdout)
            # 只要消息本身（已是完整 JSON 行）,不叠 logging 前缀
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._logger.addHandler(handler)
            self._logger.setLevel(logging.INFO)
            self._logger.propagate = False

    # ---- 核心 ----

    def _emit(
        self,
        level: int,
        event: str,
        *,
        case_id: Optional[str] = None,
        agent: Optional[str] = None,
        latency_ms: Optional[float] = None,
        error_code: Any = None,
        **ctx: Any,
    ) -> None:
        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": logging.getLevelName(level).lower(),
            "event": event,
        }
        if case_id is not None:
            record["case_id"] = case_id
        if agent is not None:
            record["agent"] = agent
        if latency_ms is not None:
            record["latency_ms"] = round(float(latency_ms), 2)
        if error_code is not None:
            record["error_code"] = (
                error_code.value if isinstance(error_code, ErrorCode) else str(error_code)
            )
        record.update(_sanitize_ctx(ctx))
        try:
            self._logger.log(level, json.dumps(record, ensure_ascii=False))
        except Exception:  # noqa: BLE001 — 观测层永不影响主流程
            pass

    def info(self, event: str, **ctx: Any) -> None:
        self._emit(logging.INFO, event, **ctx)

    def warning(self, event: str, **ctx: Any) -> None:
        self._emit(logging.WARNING, event, **ctx)

    def error(
        self,
        error_code: Any,
        message: str,
        *,
        case_id: Optional[str] = None,
        agent: Optional[str] = None,
        latency_ms: Optional[float] = None,
        **ctx: Any,
    ) -> None:
        """异常抛出**前**调用：``error_code`` + 人话 message + 上下文。"""
        self._emit(
            logging.ERROR,
            message,
            case_id=case_id,
            agent=agent,
            latency_ms=latency_ms,
            error_code=error_code,
            **ctx,
        )

    # 测试/排障便利
    @property
    def logger(self) -> logging.Logger:
        return self._logger


_default_logger: Optional[StructuredLogger] = None
_default_lock = threading.Lock()


def get_structured_logger() -> StructuredLogger:
    """进程级默认实例（线程安全的懒构造）。"""
    global _default_logger
    if _default_logger is None:
        with _default_lock:
            if _default_logger is None:
                _default_logger = StructuredLogger()
    return _default_logger


# ---------------------------------------------------------------------------
# MetricsCollector —— 每分钟成功率 / 平均延迟 / 错误码计数
# ---------------------------------------------------------------------------


class MinuteBucket:
    """单分钟累计桶（内部类）。"""

    __slots__ = ("total", "success", "latency_sum_ms", "errors")

    def __init__(self) -> None:
        self.total = 0
        self.success = 0
        self.latency_sum_ms = 0.0
        self.errors: Counter[str] = Counter()


class MetricsCollector:
    """线程安全的分钟桶指标收集器。

    用法::

        metrics = MetricsCollector()
        metrics.record(success=True, latency_ms=123.4)
        metrics.record(success=False, latency_ms=88.0, error_code=ErrorCode.HIS_UNAVAILABLE)
        metrics.snapshot()         # 当前分钟快照（dict）
        metrics.summary_line()     # 一行运行摘要（人读）
    """

    WINDOW_SECONDS: int = 60

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[int, MinuteBucket] = {}

    @staticmethod
    def _minute_key(now: Optional[float] = None) -> int:
        return int((time.time() if now is None else now) // MetricsCollector.WINDOW_SECONDS)

    def record(
        self,
        *,
        success: bool,
        latency_ms: float,
        error_code: Any = None,
    ) -> None:
        key = self._minute_key()
        code = error_code.value if isinstance(error_code, ErrorCode) else (
            str(error_code) if error_code is not None else None
        )
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = MinuteBucket()
                self._buckets[key] = bucket
                # 只保留最近 120 个分钟桶（2 小时）,防长跑内存涨
                if len(self._buckets) > 120:
                    for old in sorted(self._buckets)[: len(self._buckets) - 120]:
                        self._buckets.pop(old, None)
            bucket.total += 1
            if success:
                bucket.success += 1
            bucket.latency_sum_ms += max(0.0, float(latency_ms))
            if code:
                bucket.errors[code] += 1

    def snapshot(self, now: Optional[float] = None) -> dict[str, Any]:
        """某分钟（默认当前）的运行摘要。"""
        key = self._minute_key(now)
        with self._lock:
            bucket = self._buckets.get(key) or MinuteBucket()
            total = bucket.total
            success = bucket.success
            latency_sum = bucket.latency_sum_ms
            errors = dict(bucket.errors)
        return {
            "minute": key,
            "window_seconds": self.WINDOW_SECONDS,
            "total": total,
            "success": success,
            "success_rate": round(success / total, 4) if total else None,
            "avg_latency_ms": round(latency_sum / total, 2) if total else None,
            "errors": errors,
        }

    def summary_line(self, now: Optional[float] = None) -> str:
        """一行人类可读摘要（运维日志 / README 示例用）。"""
        s = self.snapshot(now)
        rate = "n/a" if s["success_rate"] is None else f"{s['success_rate'] * 100:.1f}%"
        avg = "n/a" if s["avg_latency_ms"] is None else f"{s['avg_latency_ms']}ms"
        return (
            f"run_summary minute={s['minute']} total={s['total']} "
            f"success_rate={rate} avg_latency_ms={avg} errors={s['errors']}"
        )

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


_default_metrics: Optional[MetricsCollector] = None
_metrics_lock = threading.Lock()


def get_metrics() -> MetricsCollector:
    global _default_metrics
    if _default_metrics is None:
        with _metrics_lock:
            if _default_metrics is None:
                _default_metrics = MetricsCollector()
    return _default_metrics


__all__ = [
    "ErrorCode",
    "StructuredLogger",
    "get_structured_logger",
    "MetricsCollector",
    "MinuteBucket",
    "get_metrics",
]
