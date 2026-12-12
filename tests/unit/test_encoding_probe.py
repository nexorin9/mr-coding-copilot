"""utf-8 / gbk 双编码探测单元测试（Task 29）。

覆盖 `_detect_and_decode` 的边界：纯 utf-8 中文、纯 gbk、混合编码拒绝、
空响应、生僻字（U+9FFF）、超长截断 + 审计留痕。不连 HIS，纯函数级验证。
"""

from __future__ import annotations

from typing import Any, Optional

import pytest

from mr_coding_copilot.integrations import his_client as hc
from mr_coding_copilot.integrations.his_client import (
    MAX_FIELD_CHARS,
    HisEncodingError,
    _detect_and_decode,
    _truncate_fields,
)


# ---------------------------------------------------------------------------
# _detect_and_decode
# ---------------------------------------------------------------------------
class TestDetectAndDecode:
    def test_utf8_chinese(self) -> None:
        raw = "冠状动脉粥样硬化性心脏病患者入院".encode("utf-8")
        assert _detect_and_decode(raw) == "冠状动脉粥样硬化性心脏病患者入院"

    def test_utf8_with_bom(self) -> None:
        raw = "出院小结正文".encode("utf-8-sig")
        assert _detect_and_decode(raw) == "出院小结正文"

    def test_gbk_simplified(self) -> None:
        raw = "健康检查数据".encode("gbk")
        assert _detect_and_decode(raw) == "健康检查数据"

    def test_gbk_traditional(self) -> None:
        raw = "健康檢查數據".encode("gbk")
        assert _detect_and_decode(raw) == "健康檢查數據"

    def test_mixed_encoding_raise(self) -> None:
        """前段 utf-8 + 后段 gbk：utf-8 解不动（后段非法），gbk 也解不动。"""
        raw = "健康检查数据模型服务".encode("utf-8") + "中华医院信息系统".encode("gbk")
        with pytest.raises(HisEncodingError) as exc:
            _detect_and_decode(raw)
        assert "混合编码" in str(exc.value)

    def test_empty_bytes_return_empty(self) -> None:
        # 空字节流本身可解（空串）；业务层的「空响应」另有 missing=['all'] 路径
        assert _detect_and_decode(b"") == ""

    def test_undecodable_bytes_raise_encoding(self) -> None:
        with pytest.raises(HisEncodingError):
            _detect_and_decode(b"\x80\x81\xfe\xff" * 4)

    def test_unicode_9fff(self) -> None:
        # U+9FFF 生僻字（龥）应能被 utf-8 正确解出
        s = "病" + "龥" * 12
        assert _detect_and_decode(s.encode("utf-8")) == s

    def test_old_alias_still_works(self) -> None:
        # 兼容旧函数名（外部排障脚本可能引用）
        assert hc._decode_dual_encoding("正常".encode("utf-8")) == "正常"


# ---------------------------------------------------------------------------
# _truncate_fields
# ---------------------------------------------------------------------------
class TestTruncateFields:
    def test_overlong_truncate(self) -> None:
        long_text = "数" * (MAX_FIELD_CHARS + 100)
        fields = {
            "discharge_summary": long_text,
            "progress_note": "正常长度病程",
            "surgery_note": "",
            "exam_findings": "",
        }
        out, truncated = _truncate_fields(fields)
        assert "discharge_summary" in truncated
        assert out["discharge_summary"] == "数" * MAX_FIELD_CHARS
        assert out["progress_note"] == "正常长度病程"
        assert out["surgery_note"] == ""

    def test_no_truncation_when_normal(self) -> None:
        fields = {
            "discharge_summary": "短",
            "progress_note": "也短",
            "surgery_note": "",
            "exam_findings": "",
        }
        out, truncated = _truncate_fields(fields)
        assert truncated == []
        assert out == fields


# ---------------------------------------------------------------------------
# HisClient 集成：超长截断 → AuditLog(reason='his.truncated')
# ---------------------------------------------------------------------------
class _CapturingAudit:
    def __init__(self) -> None:
        self.entries: list[Any] = []

    async def append(self, entry, *, dict_version: Optional[str] = None) -> int:
        self.entries.append(entry)
        return len(self.entries)


class _FakeResp:
    def __init__(self, status: int, body: bytes) -> None:
        self.status_code = status
        self.content = body


async def test_overlong_truncate_writes_audit(monkeypatch) -> None:
    """1.2MB 的病程字段 → 客户端截断到 1MB + 写 his.truncated 审计。"""
    from unittest.mock import AsyncMock, patch

    long_body = {
        "case_id": "C010",
        "discharge_summary": "出",
        "progress_note": "程" * (MAX_FIELD_CHARS + 5000),
        "surgery_note": "",
        "exam_findings": "",
    }
    import json

    raw = json.dumps(long_body, ensure_ascii=False).encode("utf-8")
    resp = _FakeResp(200, raw)

    monkeypatch.setenv("HIS_NOTE_API_URL", "https://his.invalid")
    monkeypatch.setenv("HIS_NOTE_API_KEY", "k")
    from mr_coding_copilot.config import reset_app_config_cache

    reset_app_config_cache()

    audit = _CapturingAudit()
    with patch.object(hc.httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = resp
        client = hc.HisClient(audit_log=audit)
        note = await client.fetch_case_note("C010")

    assert len(note.progress_note) == MAX_FIELD_CHARS
    assert any("his.truncated" in (e.reason or "") for e in audit.entries), (
        f"应写 his.truncated 审计,实收 {[(e.reason) for e in audit.entries]}"
    )
    reset_app_config_cache()


async def test_normal_note_no_truncation_audit(monkeypatch) -> None:
    from unittest.mock import AsyncMock, patch

    body = {
        "case_id": "C011",
        "discharge_summary": "正常",
        "progress_note": "正常病程",
        "surgery_note": "手术",
        "exam_findings": "所见",
    }
    import json

    resp = _FakeResp(200, json.dumps(body, ensure_ascii=False).encode("utf-8"))
    monkeypatch.setenv("HIS_NOTE_API_URL", "https://his.invalid")
    from mr_coding_copilot.config import reset_app_config_cache

    reset_app_config_cache()
    audit = _CapturingAudit()
    with patch.object(hc.httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = resp
        client = hc.HisClient(audit_log=audit)
        note = await client.fetch_case_note("C011")
    assert note.progress_note == "正常病程"
    assert audit.entries == []
    reset_app_config_cache()
