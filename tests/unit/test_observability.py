"""可观测性单元测试（Task 32）。

StructuredLogger JSON 行格式 / 凭据打码 / ErrorCode 枚举齐全 /
MetricsCollector 并发正确性 / 运行摘要格式。
"""

from __future__ import annotations

import asyncio
import io
import json
import threading

import pytest

from mr_coding_copilot.observability import (
    ErrorCode,
    MetricsCollector,
    StructuredLogger,
)


# ---------------------------------------------------------------------------
# StructuredLogger
# ---------------------------------------------------------------------------
class TestStructuredLogger:
    def _logger(self) -> tuple[StructuredLogger, io.StringIO]:
        buf = io.StringIO()
        lg = StructuredLogger(name="test.obs.unique", stream=buf)
        # 每个用例用独立 logger name，避免 handler 复用
        lg.logger.handlers = [h for h in lg.logger.handlers]  # noqa: E501
        return lg, buf

    def test_json_format_info(self) -> None:
        lg, buf = self._logger()
        # stream 只在构造空 handlers 的 logger 上挂一次；这里强制重挂
        lg.logger.handlers.clear()
        import logging

        h = logging.StreamHandler(buf)
        h.setFormatter(logging.Formatter("%(message)s"))
        lg.logger.addHandler(h)
        lg.logger.setLevel(logging.INFO)

        lg.info("case_loaded", case_id="C001", agent="analyse")
        line = buf.getvalue().strip()
        rec = json.loads(line)
        assert rec["event"] == "case_loaded"
        assert rec["level"] == "info"
        assert rec["case_id"] == "C001"
        assert rec["agent"] == "analyse"
        assert "ts" in rec

    def test_json_format_error_with_code(self) -> None:
        import logging

        buf = io.StringIO()
        lg = StructuredLogger(name="test.obs.err")
        lg.logger.handlers.clear()
        h = logging.StreamHandler(buf)
        h.setFormatter(logging.Formatter("%(message)s"))
        lg.logger.addHandler(h)

        lg.error(ErrorCode.HIS_UNAVAILABLE, "HIS 病程拉取失败", case_id="C002")
        rec = json.loads(buf.getvalue().strip())
        assert rec["error_code"] == "his_unavailable"
        assert rec["level"] == "error"
        assert rec["case_id"] == "C002"

    def test_latency_ms_rounded(self) -> None:
        import logging

        buf = io.StringIO()
        lg = StructuredLogger(name="test.obs.lat")
        lg.logger.handlers.clear()
        h = logging.StreamHandler(buf)
        h.setFormatter(logging.Formatter("%(message)s"))
        lg.logger.addHandler(h)
        lg.info("done", latency_ms=12.3456)
        rec = json.loads(buf.getvalue().strip())
        assert rec["latency_ms"] == 12.35

    def test_sensitive_ctx_redacted(self) -> None:
        import logging

        buf = io.StringIO()
        lg = StructuredLogger(name="test.obs.redact")
        lg.logger.handlers.clear()
        h = logging.StreamHandler(buf)
        h.setFormatter(logging.Formatter("%(message)s"))
        lg.logger.addHandler(h)
        lg.warning("cfg", api_key="sk-secret", token="tok", base_url="http://x")
        rec = json.loads(buf.getvalue().strip())
        assert rec["api_key"] == "***"
        assert rec["token"] == "***"
        assert rec["base_url"] == "http://x"

    def test_cli_one_liner_outputs_json(self, capsys) -> None:
        # 验收步：python -c 'StructuredLogger().info("test")' 输出 JSON 行
        StructuredLogger(name="test.obs.cli").info("test")
        out = capsys.readouterr().out
        rec = json.loads(out.strip().splitlines()[-1])
        assert rec["event"] == "test"


# ---------------------------------------------------------------------------
# ErrorCode
# ---------------------------------------------------------------------------
class TestErrorCode:
    def test_all_seven_codes_present(self) -> None:
        expected = {
            "model_unavailable",
            "his_field_missing",
            "his_unavailable",
            "dict_unavailable",
            "mr_page_5xx",
            "idempotency_key_conflict",
            "assign_no_draft",
        }
        assert {c.value for c in ErrorCode} == expected

    def test_members_by_name(self) -> None:
        assert ErrorCode.MODEL_UNAVAILABLE.value == "model_unavailable"
        assert ErrorCode.ASSIGN_NO_DRAFT.value == "assign_no_draft"


# ---------------------------------------------------------------------------
# MetricsCollector
# ---------------------------------------------------------------------------
class TestMetricsCollector:
    def test_success_rate_and_avg(self) -> None:
        m = MetricsCollector()
        m.record(success=True, latency_ms=100)
        m.record(success=True, latency_ms=200)
        m.record(success=False, latency_ms=300, error_code=ErrorCode.HIS_UNAVAILABLE)
        s = m.snapshot()
        assert s["total"] == 3
        assert s["success"] == 2
        assert s["success_rate"] == pytest.approx(2 / 3, abs=1e-3)
        assert s["avg_latency_ms"] == pytest.approx(200.0, abs=0.1)
        assert s["errors"]["his_unavailable"] == 1

    def test_empty_snapshot(self) -> None:
        m = MetricsCollector()
        s = m.snapshot()
        assert s["total"] == 0
        assert s["success_rate"] is None
        assert s["avg_latency_ms"] is None

    def test_concurrent_record_no_loss(self) -> None:
        m = MetricsCollector()

        def worker() -> None:
            for _ in range(500):
                m.record(success=True, latency_ms=1.0)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 8*500 = 4000，允许跨分钟桶，用全桶汇总验证不丢
        total = sum(b.total for b in m._buckets.values())
        assert total == 4000

    def test_error_code_counts_aggregate(self) -> None:
        m = MetricsCollector()
        for _ in range(3):
            m.record(success=False, latency_ms=10, error_code=ErrorCode.DICT_UNAVAILABLE)
        m.record(success=True, latency_ms=10)
        s = m.snapshot()
        assert s["errors"].get("dict_unavailable") == 3

    def test_run_summary_format(self) -> None:
        m = MetricsCollector()
        m.record(success=True, latency_ms=100)
        m.record(success=False, latency_ms=100, error_code=ErrorCode.MODEL_UNAVAILABLE)
        line = m.summary_line()
        assert line.startswith("run_summary ")
        assert "success_rate=50.0%" in line
        assert "total=2" in line
        assert "model_unavailable" in line
