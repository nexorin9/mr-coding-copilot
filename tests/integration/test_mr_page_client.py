"""MrPageClient 集成测试（mocked httpx，不连真实网络）。

覆盖矩阵（spec.md § 2 + Task 8 description）：
1. 200 正常响应 → SubmitResult（含 case_id / dict_version / http_status / server_msg）
2. 201 Created → SubmitResult（2xx 视作成功）
3. 4xx 业务错误 → MrPageSubmitError（含 status_code + 前 500 字响应体）
4. 5xx 服务端故障 → MrPageSubmitError
5. 401 鉴权失败 → MrPageUnauthorizedError
6. 403 鉴权失败 → MrPageUnauthorizedError
7. 超时 → MrPageUnavailableError
8. 连接失败 → MrPageUnavailableError
9. 响应非 JSON（2xx） → MrPageSubmitError
10. Idempotency-Key 一致性：同一 (case_id, dict_version) 两次提交都用同一 Key
11. 重复 POST 命中缓存：第二次提交不发请求，直接返回缓存结果
12. 缓存条目数与提交次数一致
13. URL 路径模板正确：base_url/{case_id}/submit（base_url 通常已含 /cases 前缀）
14. Bearer token 出现在 Authorization 头
15. dict_version 变化 → 缓存不命中，外发新请求
16. response_body_preview 截 500 字上限
17. fixture expected_C001.json 与 POST 出去的 payload 字段一致
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from mr_coding_copilot.config import reset_app_config_cache
from mr_coding_copilot.integrations.mr_page_client import (
    MrPageClient,
    MrPageClientError,
    MrPageSubmitError,
    MrPageUnauthorizedError,
    MrPageUnavailableError,
)
from mr_coding_copilot.schemas import MRPage


# ---- fixture: 加载 C001 期望落库内容 ------------------------------------------------

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "mr_page"


def _load_expected(name: str = "expected_C001.json") -> dict[str, Any]:
    with (FIXTURE_DIR / name).open("r", encoding="utf-8") as f:
        return json.load(f)


def _build_mr_page(payload: dict[str, Any]) -> MRPage:
    """把 expected_C001.json 里的字段装配成 MRPage（drop 期望字段）。"""
    fields = {k: v for k, v in payload.items() if not k.startswith("expected_")}
    return MRPage(**fields)


def _build_response(
    status_code: int,
    body: bytes | str | dict,
    *,
    content_type: str = "application/json",
) -> httpx.Response:
    """Build an httpx.Response with usable .content / .json() / .status_code."""
    if isinstance(body, dict):
        body_bytes = json.dumps(body).encode("utf-8")
    elif isinstance(body, str):
        body_bytes = body.encode("utf-8")
    else:
        body_bytes = body
    request = httpx.Request("POST", "http://mrpage.test.local/cases/C001/submit")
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


@pytest.fixture
def expected_c001() -> dict[str, Any]:
    return _load_expected()


@pytest.fixture
def c001_mr_page(expected_c001: dict[str, Any]) -> MRPage:
    return _build_mr_page(expected_c001)


@pytest.fixture
def client() -> MrPageClient:
    return MrPageClient()


# =============================================================================
# 1. 200 正常响应
# =============================================================================

@pytest.mark.asyncio
async def test_submit_200_ok(client: MrPageClient, c001_mr_page: MRPage) -> None:
    response = _build_response(200, {"msg": "ok", "case_id": "C001", "dict_version": "nhsa_icd10_v2026"})

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=response)):
        result = await client.submit_mr_page(c001_mr_page)

    assert result.case_id == "C001"
    assert result.dict_version == "nhsa_icd10_v2026"
    assert result.http_status == 200
    assert result.server_msg == "ok"
    assert result.submitted_at.tzinfo is not None
    # 落库后应写入缓存
    assert client.cache_size() == 1


# =============================================================================
# 2. 201 Created（2xx 都算成功）
# =============================================================================

@pytest.mark.asyncio
async def test_submit_201_created(client: MrPageClient, c001_mr_page: MRPage) -> None:
    response = _build_response(201, {"message": "created"})

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=response)):
        result = await client.submit_mr_page(c001_mr_page)

    assert result.http_status == 201
    assert result.server_msg == "created"
    assert client.cache_size() == 1


# =============================================================================
# 3. 4xx 业务错误
# =============================================================================

@pytest.mark.asyncio
async def test_submit_4xx_raises_submit_error(client: MrPageClient, c001_mr_page: MRPage) -> None:
    response = _build_response(422, {"detail": "primary_dx 不在字典版本 nhsa_icd10_v2026 中"})

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=response)):
        with pytest.raises(MrPageSubmitError) as exc_info:
            await client.submit_mr_page(c001_mr_page)

    err = exc_info.value
    assert err.status_code == 422
    assert err.case_id == "C001"
    assert err.dict_version == "nhsa_icd10_v2026"
    assert "primary_dx" in err.response_body_preview
    # 失败不写缓存
    assert client.cache_size() == 0


# =============================================================================
# 4. 5xx 服务端故障
# =============================================================================

@pytest.mark.asyncio
async def test_submit_5xx_raises_submit_error(client: MrPageClient, c001_mr_page: MRPage) -> None:
    response = _build_response(503, "service unavailable")

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=response)):
        with pytest.raises(MrPageSubmitError) as exc_info:
            await client.submit_mr_page(c001_mr_page)

    assert exc_info.value.status_code == 503
    assert "service unavailable" in exc_info.value.response_body_preview
    assert client.cache_size() == 0


# =============================================================================
# 5 / 6. 401 / 403 鉴权失败
# =============================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_submit_unauthorized(
    client: MrPageClient, c001_mr_page: MRPage, status_code: int
) -> None:
    response = _build_response(status_code, {"detail": "token expired"})

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=response)):
        with pytest.raises(MrPageUnauthorizedError):
            await client.submit_mr_page(c001_mr_page)

    assert client.cache_size() == 0


# =============================================================================
# 7. 超时
# =============================================================================

@pytest.mark.asyncio
async def test_submit_timeout(client: MrPageClient, c001_mr_page: MRPage) -> None:
    with patch.object(
        httpx.AsyncClient, "post",
        new=AsyncMock(side_effect=httpx.TimeoutException("read timeout")),
    ):
        with pytest.raises(MrPageUnavailableError) as exc_info:
            await client.submit_mr_page(c001_mr_page)

    assert "超时" in str(exc_info.value)
    assert exc_info.value.__cause__ is not None
    assert client.cache_size() == 0


# =============================================================================
# 8. 连接失败
# =============================================================================

@pytest.mark.asyncio
async def test_submit_connect_error(client: MrPageClient, c001_mr_page: MRPage) -> None:
    with patch.object(
        httpx.AsyncClient, "post",
        new=AsyncMock(side_effect=httpx.ConnectError("connection refused")),
    ):
        with pytest.raises(MrPageUnavailableError):
            await client.submit_mr_page(c001_mr_page)

    assert client.cache_size() == 0


# =============================================================================
# 9. 2xx 响应非 JSON
# =============================================================================

@pytest.mark.asyncio
async def test_submit_2xx_invalid_json(client: MrPageClient, c001_mr_page: MRPage) -> None:
    response = _build_response(200, "<html>not json</html>")

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=response)):
        with pytest.raises(MrPageSubmitError) as exc_info:
            await client.submit_mr_page(c001_mr_page)

    assert exc_info.value.status_code == 200
    assert "<html>not json</html>" in exc_info.value.response_body_preview
    assert client.cache_size() == 0


# =============================================================================
# 10. Idempotency-Key 一致性
# =============================================================================

@pytest.mark.asyncio
async def test_idempotency_key_format(
    client: MrPageClient, c001_mr_page: MRPage
) -> None:
    captured: dict[str, Any] = {}

    async def _capture_post(url: str, **kwargs: Any) -> httpx.Response:
        captured["url"] = url
        captured["headers"] = kwargs.get("headers", {})
        captured["json"] = kwargs.get("json", {})
        return _build_response(200, {"msg": "ok"})

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(side_effect=_capture_post)):
        await client.submit_mr_page(c001_mr_page)

    headers = captured["headers"]
    assert headers["Idempotency-Key"] == "C001::nhsa_icd10_v2026"
    assert headers["Authorization"] == "Bearer test-mr-token"
    assert headers["Content-Type"] == "application/json"
    assert captured["url"] == "https://mrpage.test.local/cases/C001/submit"

    # body 关键字段
    body = captured["json"]
    assert body["case_id"] == "C001"
    assert body["dict_version"] == "nhsa_icd10_v2026"
    assert body["primary_dx"] == "E11.9"
    assert body["coder_id"] == "B-0023"


# =============================================================================
# 11. 重复 POST 命中缓存（不发外发）
# =============================================================================

@pytest.mark.asyncio
async def test_repeat_post_hits_cache(client: MrPageClient, c001_mr_page: MRPage) -> None:
    post_mock = AsyncMock(return_value=_build_response(200, {"msg": "ok"}))

    with patch.object(httpx.AsyncClient, "post", new=post_mock):
        r1 = await client.submit_mr_page(c001_mr_page)
        r2 = await client.submit_mr_page(c001_mr_page)
        r3 = await client.submit_mr_page(c001_mr_page)

    # 缓存命中：实际只发 1 次请求
    assert post_mock.call_count == 1
    assert r1.http_status == r2.http_status == r3.http_status == 200
    # 缓存条目数：1
    assert client.cache_size() == 1
    # 两次返回同一对象（同一 case_id + version）
    assert r1.case_id == r2.case_id == r3.case_id == "C001"


# =============================================================================
# 12. dict_version 变化 → 缓存不命中
# =============================================================================

@pytest.mark.asyncio
async def test_dict_version_change_misses_cache(client: MrPageClient) -> None:
    base = _load_expected()
    page_v1 = _build_mr_page(base)

    # 构造一个 v2（只改 dict_version）
    base_v2 = dict(base)
    base_v2["dict_version"] = "nhsa_icd10_v2027"
    base_v2["dict_hash_prefix"] = "aabbccdd"
    page_v2 = _build_mr_page(base_v2)

    post_mock = AsyncMock(side_effect=[
        _build_response(200, {"msg": "ok"}),
        _build_response(200, {"msg": "ok"}),
    ])

    with patch.object(httpx.AsyncClient, "post", new=post_mock):
        r1 = await client.submit_mr_page(page_v1)
        r2 = await client.submit_mr_page(page_v2)

    assert post_mock.call_count == 2
    assert r1.dict_version == "nhsa_icd10_v2026"
    assert r2.dict_version == "nhsa_icd10_v2027"
    assert client.cache_size() == 2


# =============================================================================
# 13. response_body_preview 截 500 字
# =============================================================================

@pytest.mark.asyncio
async def test_response_body_preview_truncated(client: MrPageClient, c001_mr_page: MRPage) -> None:
    long_body = "X" * 1200  # 超过 500
    response = _build_response(422, long_body)

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=response)):
        with pytest.raises(MrPageSubmitError) as exc_info:
            await client.submit_mr_page(c001_mr_page)

    # 截到 500 字（+1 个省略号）
    assert len(exc_info.value.response_body_preview) <= 501
    assert exc_info.value.response_body_preview.endswith("…")


# =============================================================================
# 14. fixture expected_C001.json 与 POST 字段一致
# =============================================================================

@pytest.mark.asyncio
async def test_fixture_matches_posted_body(
    client: MrPageClient, expected_c001: dict[str, Any]
) -> None:
    """验证 fixture 中的 dict_version / dict_hash_prefix / case_id / primary_dx
    确实出现在 POST body 里（即「期望落库内容」= 实际提交内容）。"""
    mr_page = _build_mr_page(expected_c001)
    captured: dict[str, Any] = {}

    async def _capture_post(url: str, **kwargs: Any) -> httpx.Response:
        captured["json"] = kwargs.get("json", {})
        captured["headers"] = kwargs.get("headers", {})
        return _build_response(200, {"msg": "ok"})

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(side_effect=_capture_post)):
        await client.submit_mr_page(mr_page)

    body = captured["json"]
    assert body["case_id"] == expected_c001["case_id"]
    assert body["dict_version"] == expected_c001["dict_version"]
    assert body["dict_hash_prefix"] == expected_c001["dict_hash_prefix"]
    assert body["primary_dx"] == expected_c001["primary_dx"]
    assert body["other_dx"] == expected_c001["other_dx"]
    assert body["coder_id"] == expected_c001["coder_id"]

    # Idempotency-Key 用 fixture 的 expected_submit
    assert captured["headers"]["Idempotency-Key"] == expected_c001["expected_submit"]["idempotency_key"]


# =============================================================================
# 15. URL 路径模板（base_url 末尾带 / 与不带 / 两种情况）
# =============================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url,expected_url",
    [
        ("https://mrpage.test.local/cases", "https://mrpage.test.local/cases/C001/submit"),
        ("https://mrpage.test.local/cases/", "https://mrpage.test.local/cases/C001/submit"),
    ],
)
async def test_submit_url_construction(
    base_url: str, expected_url: str, c001_mr_page: MRPage
) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg = AppConfig(
        HIS_NOTE_API_URL="https://his.test.local/note",
        HIS_NOTE_API_KEY="test-his-key",
        MR_PAGE_API_URL=base_url,
        MR_PAGE_API_TOKEN="test-mr-token",
    )
    cli = MrPageClient(config=cfg)

    captured: dict[str, Any] = {}

    async def _capture_post(url: str, **kwargs: Any) -> httpx.Response:
        captured["url"] = url
        return _build_response(200, {"msg": "ok"})

    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(side_effect=_capture_post)):
        await cli.submit_mr_page(c001_mr_page)

    assert captured["url"] == expected_url


# =============================================================================
# 16. 启动保护：MR_PAGE_API_URL 未配置
# =============================================================================

def test_constructor_requires_url() -> None:
    """MR_PAGE_API_URL 为空字符串时，AppConfig 启动校验应拒绝。

    保护点在 :class:`AppConfig._check_required_and_set_fallbacks`：缺失
    病案首页库端点直接抛错，MrPageClient 根本拿不到可用 config。pydantic
    v2 会把 model_validator 里抛的 ``ConfigError``（继承自 ``ValueError``）
    包装成 ``ValidationError``，因此这里用 ``Exception`` 兜底，校验错误
    消息里点名 ``MR_PAGE_API_URL``。
    """
    from mr_coding_copilot.config import AppConfig

    with pytest.raises(Exception) as exc_info:
        AppConfig(
            HIS_NOTE_API_URL="https://his.test.local/note",
            HIS_NOTE_API_KEY="test-his-key",
            MR_PAGE_API_URL="",
            MR_PAGE_API_TOKEN="test-mr-token",
        )
    # 错误信息应明确点名 MR_PAGE_API_URL
    assert "MR_PAGE_API_URL" in str(exc_info.value)


# =============================================================================
# 17. dict_version 不一致（服务端返回不同 dict_version）只记 warning
# =============================================================================

@pytest.mark.asyncio
async def test_dict_version_mismatch_logs_warning(
    client: MrPageClient, c001_mr_page: MRPage, caplog: pytest.LogCaptureFixture
) -> None:
    response = _build_response(
        200,
        {"msg": "ok", "case_id": "C001", "dict_version": "different_version"},
    )

    with caplog.at_level("WARNING"):
        with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=response)):
            result = await client.submit_mr_page(c001_mr_page)

    # 不阻断；以请求 dict_version 为准
    assert result.dict_version == "nhsa_icd10_v2026"
    assert any("dict_version 不一致" in rec.message for rec in caplog.records)


# =============================================================================
# 18. clear_cache 测试
# =============================================================================

@pytest.mark.asyncio
async def test_clear_cache(client: MrPageClient, c001_mr_page: MRPage) -> None:
    response = _build_response(200, {"msg": "ok"})
    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=response)):
        await client.submit_mr_page(c001_mr_page)
    assert client.cache_size() == 1

    client.clear_cache()
    assert client.cache_size() == 0


# =============================================================================
# Task 25 补充：409 幂等冲突归因 + 4xx 预览 + 缓存防重
# =============================================================================
@pytest.mark.asyncio
async def test_409_conflict_maps_idempotency(client: MrPageClient, c001_mr_page: MRPage) -> None:
    """服务端 409（同 Idempotency-Key 内容冲突）→ MrPageSubmitError + status_code=409。"""
    resp = _build_response(409, {"msg": "idempotency conflict"})
    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as m:
        m.return_value = resp
        with pytest.raises(MrPageSubmitError) as exc:
            await client.submit_mr_page(c001_mr_page)
    assert exc.value.status_code == 409
    assert "conflict" in exc.value.response_body_preview


@pytest.mark.asyncio
async def test_repeat_submit_sends_one_http(client: MrPageClient, c001_mr_page: MRPage) -> None:
    """同参重复提交：第二次命中缓存，HTTP 只发一次。"""
    resp = _build_response(200, {"msg": "ok"})
    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as m:
        m.return_value = resp
        await client.submit_mr_page(c001_mr_page)
        await client.submit_mr_page(c001_mr_page)
    assert m.call_count == 1
    assert client.cache_size() == 1


@pytest.mark.asyncio
async def test_idempotency_key_header_double_colon(client: MrPageClient, c001_mr_page: MRPage) -> None:
    captured: dict[str, str] = {}

    async def _capture(*args, **kwargs):
        captured.update({k.lower(): v for k, v in kwargs["headers"].items()})
        return _build_response(200, {"msg": "ok"})

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as m:
        m.side_effect = _capture
        await client.submit_mr_page(c001_mr_page)
    assert captured["idempotency-key"] == f"{c001_mr_page.case_id}::{c001_mr_page.dict_version}"
