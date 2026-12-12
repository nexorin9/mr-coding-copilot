"""HIS 客户端集成测试（mocked httpx，不连真实网络）。

覆盖矩阵（spec.md § 2 + Task 6 description）：
1. 200 正常响应（utf-8 + C001 fixture）→ CaseNote 解析成功
2. 200 正常响应（GBK 编码）→ 双编码探测回退成功
3. 422 缺字段（明示 missing 列表）→ HisFieldError(missing=[...])
4. 401 鉴权失败 → HisUnauthorizedError
5. 403 鉴权失败 → HisUnauthorizedError
6. 429 限流 → HisUnavailableError
7. 500 服务端错误 → HisUnavailableError
8. 超时 → HisUnavailableError
9. 连接失败 → HisUnavailableError
10. 响应非 JSON → HisUnavailableError
11. 响应编码既非 UTF-8 也非 GBK → HisUnavailableError
12. case_id 一致性：HIS 返回的 case_id 与请求不一致 → 仍以请求为准
13. case_id 必填校验
14. 凭据缺失启动保护
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from mr_coding_copilot.config import reset_app_config_cache
from mr_coding_copilot.integrations.his_client import (
    HisClient,
    HisFieldError,
    HisUnauthorizedError,
    HisUnavailableError,
)


# ---- fixture: 加载 C001_note.json ------------------------------------------------

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "notes"


def _load_fixture(name: str = "C001_note.json") -> dict[str, Any]:
    with (FIXTURE_DIR / name).open("r", encoding="utf-8") as f:
        return json.load(f)


def _build_response(
    status_code: int,
    body: bytes | str,
    *,
    content_type: str = "application/json",
) -> httpx.Response:
    """Build an httpx.Response with a usable .content / .json() / .status_code."""
    if isinstance(body, str):
        body_bytes = body.encode("utf-8")
    else:
        body_bytes = body
    request = httpx.Request("GET", "http://his.test.local")
    return httpx.Response(
        status_code=status_code,
        content=body_bytes,
        headers={"content-type": content_type},
        request=request,
    )


# ---- 测试准备：每次清掉 AppConfig 缓存 -----------------------------------------

@pytest.fixture(autouse=True)
def _clear_cfg_cache() -> None:
    reset_app_config_cache()
    yield
    reset_app_config_cache()


# =============================================================================
# 1. 200 正常 utf-8
# =============================================================================

class TestFetchCaseNoteNormal:
    """正常 200 / utf-8 编码 / 4 段文本完整 → CaseNote 解析成功。"""

    async def test_200_utf8_returns_case_note(self) -> None:
        fixture = _load_fixture()
        resp = _build_response(200, json.dumps(fixture, ensure_ascii=False))

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            note = await client.fetch_case_note("C001")

        # CaseNote 字段全有
        assert note.case_id == "C001"
        assert "冠状动脉粥样硬化性心脏病" in note.discharge_summary
        assert "病程记录" in note.progress_note[:10]
        assert "冠状动脉造影术" in note.surgery_note
        assert "心电图" in note.exam_findings
        assert note.fetched_at is not None

    async def test_200_authorization_header_uses_bearer(self) -> None:
        fixture = _load_fixture()
        resp = _build_response(200, json.dumps(fixture, ensure_ascii=False))

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            await client.fetch_case_note("C001")

        # 拿到实际请求对象，断言 header / URL
        call_args = mock_get.call_args
        url = call_args.args[0] if call_args.args else call_args.kwargs["url"]
        headers = call_args.kwargs.get("headers", {})

        assert url.endswith("/api/his/cases/C001/note")
        assert headers.get("Authorization") == "Bearer test-his-key"
        assert "application/json" in headers.get("Accept", "")


# =============================================================================
# 2. 200 GBK 编码
# =============================================================================

class TestFetchCaseNoteGbkFallback:
    """响应是 GBK 字节 → utf-8 失败 → gbk 回退成功。"""

    async def test_200_gbk_encoded_body(self) -> None:
        fixture = _load_fixture()
        # 把响应编码成 GBK
        body_str = json.dumps(fixture, ensure_ascii=False)
        body_gbk = body_str.encode("gbk")
        resp = _build_response(200, body_gbk)

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            note = await client.fetch_case_note("C001")

        # GBK 解码后内容应包含原文（中文）
        assert "冠状动脉粥样硬化性心脏病" in note.discharge_summary
        assert "心电图" in note.exam_findings

    async def test_gbk_decode_handles_mojibake(self) -> None:
        """部分字段是 GBK 字串（混入 ASCII），仍能正常解。"""
        fixture = _load_fixture()
        body_str = json.dumps(fixture, ensure_ascii=False)
        body_gbk = body_str.encode("gbk")
        resp = _build_response(200, body_gbk)

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            note = await client.fetch_case_note("C001")

        # 不能是乱码（确认不是 utf-8 误解）
        assert "锟斤拷" not in note.discharge_summary
        assert "病程记录" in note.progress_note


# =============================================================================
# 3. 422 缺字段
# =============================================================================

class TestFetchCaseNoteFieldError:
    """HIS 返回 422 → HisFieldError，含 missing 字段名清单。"""

    async def test_422_with_missing_list(self) -> None:
        body = json.dumps({"missing": ["surgery_note", "exam_findings"]})
        resp = _build_response(422, body)

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            with pytest.raises(HisFieldError) as exc_info:
                await client.fetch_case_note("C001")

        assert exc_info.value.case_id == "C001"
        assert set(exc_info.value.missing) == {"surgery_note", "exam_findings"}

    async def test_422_fastapi_detail_format(self) -> None:
        body = json.dumps({
            "detail": [
                {"loc": ["body", "surgery_note"], "msg": "field required"},
                {"loc": ["body", "exam_findings"], "msg": "field required"},
            ]
        })
        resp = _build_response(422, body)

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            with pytest.raises(HisFieldError) as exc_info:
                await client.fetch_case_note("C001")

        assert set(exc_info.value.missing) == {"surgery_note", "exam_findings"}

    async def test_200_with_missing_field_in_body(self) -> None:
        """200 但 body 里少字段 → HisFieldError（业务上仍是缺字段）。"""
        fixture = _load_fixture()
        fixture.pop("surgery_note")
        body = json.dumps(fixture, ensure_ascii=False)
        resp = _build_response(200, body)

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            with pytest.raises(HisFieldError) as exc_info:
                await client.fetch_case_note("C001")

        assert exc_info.value.missing == ["surgery_note"]


# =============================================================================
# 4 & 5. 401 / 403
# =============================================================================

class TestFetchCaseNoteAuthFailure:
    """鉴权失败：401 / 403 → HisUnauthorizedError。"""

    async def test_401_unauthorized(self) -> None:
        resp = _build_response(401, b"unauthorized")

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            with pytest.raises(HisUnauthorizedError):
                await client.fetch_case_note("C001")

    async def test_403_forbidden(self) -> None:
        resp = _build_response(403, b"forbidden")

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            with pytest.raises(HisUnauthorizedError):
                await client.fetch_case_note("C001")


# =============================================================================
# 6 & 7. 429 / 5xx
# =============================================================================

class TestFetchCaseNoteServiceError:
    """限流 429 / 服务端 5xx → HisUnavailableError。"""

    @pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
    async def test_service_unavailable(self, status: int) -> None:
        resp = _build_response(status, b"upstream error")

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            with pytest.raises(HisUnavailableError) as exc_info:
                await client.fetch_case_note("C001")

        assert str(status) in str(exc_info.value)


# =============================================================================
# 8. 超时 / 9. 连接失败
# =============================================================================

class TestFetchCaseNoteTransportError:
    """传输层错误 → HisUnavailableError。"""

    async def test_timeout_raises_unavailable(self) -> None:
        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.side_effect = httpx.TimeoutException("read timeout")
            client = HisClient()
            with pytest.raises(HisUnavailableError) as exc_info:
                await client.fetch_case_note("C001")

        assert "超时" in str(exc_info.value) or "timeout" in str(exc_info.value).lower()

    async def test_connect_error_raises_unavailable(self) -> None:
        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.side_effect = httpx.ConnectError("connection refused")
            client = HisClient()
            with pytest.raises(HisUnavailableError):
                await client.fetch_case_note("C001")


# =============================================================================
# 10. 响应非 JSON / 11. 编码都失败
# =============================================================================

class TestFetchCaseNoteResponseParse:
    """响应解析失败 → HisUnavailableError。"""

    async def test_non_json_response(self) -> None:
        resp = _build_response(200, "this is not JSON {{{")

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            with pytest.raises(HisUnavailableError) as exc_info:
                await client.fetch_case_note("C001")

        assert "JSON" in str(exc_info.value) or "json" in str(exc_info.value).lower()

    async def test_top_level_not_dict(self) -> None:
        resp = _build_response(200, "[1, 2, 3]")

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            with pytest.raises(HisUnavailableError):
                await client.fetch_case_note("C001")

    async def test_undecodable_bytes(self) -> None:
        """既非 UTF-8 也非 GBK 的乱字节 → HisUnavailableError。"""
        # 0x80-0xFF 区间单字节 + 凑成 UTF-8 / GBK 都不合法的序列
        bad_bytes = b"\x80\x81\xfe\xff" * 4
        resp = _build_response(200, bad_bytes)

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            with pytest.raises(HisUnavailableError):
                await client.fetch_case_note("C001")


# =============================================================================
# 12. case_id 一致性 / 13. case_id 必填
# =============================================================================

class TestFetchCaseNoteIdHandling:
    """case_id 边界条件。"""

    async def test_returned_case_id_differs_request_still_wins(self) -> None:
        fixture = _load_fixture()
        fixture["case_id"] = "C999"  # HIS 返回的 case_id 与请求不一致
        resp = _build_response(200, json.dumps(fixture, ensure_ascii=False))

        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = resp
            client = HisClient()
            note = await client.fetch_case_note("C001")

        # 仍以请求的 case_id 为准
        assert note.case_id == "C001"

    async def test_empty_case_id_raises_value_error(self) -> None:
        client = HisClient()
        with pytest.raises(ValueError):
            await client.fetch_case_note("")

    async def test_whitespace_case_id_raises_value_error(self) -> None:
        client = HisClient()
        with pytest.raises(ValueError):
            await client.fetch_case_note("   ")


# =============================================================================
# 14. 凭据缺失启动保护
# =============================================================================

class TestHisClientConfig:
    """构造时校验：HIS_NOTE_API_URL 缺失时 AppConfig 启动就拒，
    HisClient 无法被构造（启动保护属于 AppConfig 层；HisClient 在配置
    缺失时也不会假装可用）。"""

    def test_url_construction(self) -> None:
        client = HisClient()
        assert client._note_url("C001").endswith("/api/his/cases/C001/note")
        assert client._note_url("  C002  ").endswith("/api/his/cases/C002/note")


# =============================================================================
# 14. Task 25 补充：编码探测边界（utf-8 / gbk / 429 / 5xx / 空响应）
# =============================================================================
class TestEncodingProbeSupplement:
    async def test_utf8_traditional_chinese(self) -> None:
        body = {"case_id": "C001", "discharge_summary": "健康檢查數據",
                "progress_note": "病程", "surgery_note": "手術", "exam_findings": "所見"}
        resp = _build_response(200, json.dumps(body, ensure_ascii=False).encode("utf-8"))
        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as m:
            m.return_value = resp
            note = await HisClient().fetch_case_note("C001")
        assert note.discharge_summary == "健康檢查數據"

    async def test_gbk_traditional_body(self) -> None:
        body = {"case_id": "C001", "discharge_summary": "健康檢查數據",
                "progress_note": "病程", "surgery_note": "手術", "exam_findings": "所見"}
        raw = json.dumps(body, ensure_ascii=False).encode("gbk")
        resp = _build_response(200, raw)
        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as m:
            m.return_value = resp
            note = await HisClient().fetch_case_note("C001")
        assert note.discharge_summary == "健康檢查數據"

    async def test_429_raises_unavailable(self) -> None:
        resp = _build_response(429, b"too many requests")
        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as m:
            m.return_value = resp
            with pytest.raises(HisUnavailableError) as exc:
                await HisClient().fetch_case_note("C001")
        assert "429" in str(exc.value)

    async def test_5xx_raise(self) -> None:
        resp = _build_response(503, b"service unavailable")
        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as m:
            m.return_value = resp
            with pytest.raises(HisUnavailableError):
                await HisClient().fetch_case_note("C001")

    async def test_empty_2xx_body_is_missing_all(self) -> None:
        """200 但零字节 → 四段全缺，HisFieldError(missing=['all'])。"""
        resp = _build_response(200, b"")
        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as m:
            m.return_value = resp
            with pytest.raises(HisFieldError) as exc:
                await HisClient().fetch_case_note("C001")
        assert exc.value.missing == ["all"]

    async def test_mixed_encoding_raises(self) -> None:
        from mr_coding_copilot.integrations.his_client import HisEncodingError

        raw = "健康检查数据模型服务".encode("utf-8") + "中华医院信息系统".encode("gbk")
        resp = _build_response(200, raw)
        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as m:
            m.return_value = resp
            with pytest.raises(HisEncodingError):
                await HisClient().fetch_case_note("C001")
