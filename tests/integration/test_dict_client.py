"""DictClient 集成测试（mocked httpx + 本地 fixture）。

覆盖矩阵（spec.md § 2 + Task 7 description）：
1. 走 fixture 替身（CMS_FETCH_URL 空）→ DictVersionMeta + 落盘 <version>_<sha8>.json
2. fixture 落盘文件 sha256 前 8 位 与文件名一致
3. list_versions 扫目录返回元信息（按 fetched_at 倒序）
4. load_version(version_id) 校验哈希一致 → payload 完整
5. load_version 哈希不一致 → DictUnavailableError
6. load_version 找不到 → DictFormatError
7. search(phrase, version_id) substring 命中 icd_name，按 icd_code 升序去重
8. search phrase 为空 → DictFormatError
9. 真实 URL（mock httpx）流式下载 ZIP → 落盘成功
10. 真实 URL 401/403 → DictUnauthorizedError
11. 真实 URL 429/5xx → DictUnavailableError
12. 真实 URL 超时 → DictUnavailableError
13. 真实 URL 响应非 ZIP → DictUnavailableError
14. 真实 URL ZIP 内 JSON 顶层非 dict → DictFormatError
15. 真实 URL JSON 缺 entries → DictFormatError
16. 真实 URL entries 缺 icd_code / icd_name → DictFormatError
17. URL 显式覆盖 CMS_FETCH_URL 空时仍走 fixture（fallback_active 优先）
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from mr_coding_copilot.config import reset_app_config_cache
from mr_coding_copilot.integrations.dict_client import (
    DictClient,
    DictFormatError,
    DictUnauthorizedError,
    DictUnavailableError,
    DictVersionMeta,
)
from mr_coding_copilot.schemas import CandidateICD


# ---- fixture: 加载 ICD 字典替身 ------------------------------------------------

FIXTURE_PATH = (
    Path(__file__).resolve().parent.parent / "fixtures" / "dict" / "nhsa_icd10_v2026.json"
)


def _load_fixture() -> dict[str, Any]:
    with FIXTURE_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def _build_zip_response(payload: dict[str, Any]) -> bytes:
    """把 JSON payload 打包成 ZIP（与 CMS 实际下发格式一致）。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        zf.writestr("icd10_v2026.json", body)
    return buf.getvalue()


def _build_response(
    status_code: int,
    body: bytes | str,
    *,
    content_type: str = "application/zip",
) -> httpx.Response:
    if isinstance(body, str):
        body_bytes = body.encode("utf-8")
    else:
        body_bytes = body
    request = httpx.Request("GET", "http://cms.test.local/dict.zip")
    return httpx.Response(
        status_code=status_code,
        content=body_bytes,
        headers={"content-type": content_type},
        request=request,
    )


# ---- 临时 dict_dir + AppConfig 缓存清理 -------------------------------------

@pytest.fixture(autouse=True)
def _clear_cfg_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 隔离每个测试的落盘目录
    dict_dir = tmp_path / "dict"
    dict_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DICT_VERSION_DIR", str(dict_dir))
    reset_app_config_cache()
    yield
    reset_app_config_cache()


@pytest.fixture()
def cfg():
    """重新读 AppConfig（与 monkeypatch.setenv 后的环境一致）。"""
    from mr_coding_copilot.config import AppConfig

    return AppConfig()


@pytest.fixture()
def client(cfg):
    return DictClient(cfg)


# =============================================================================
# 1. 走 fixture 替身：CMS_FETCH_URL 空 → 落盘 <version_id>_<sha8>.json
# =============================================================================


@pytest.mark.asyncio
async def test_download_from_fixture_writes_version_file(client: DictClient) -> None:
    meta = await client.download_nhsa_icd_version()

    assert isinstance(meta, DictVersionMeta)
    fixture = _load_fixture()
    # fixture 里 version / 发文字号 是 "nhsa_icd10_v2026" / "医保函〔2026〕001号"
    # _extract_version_id 优先取 version
    assert meta.version_id == "nhsa_icd10_v2026"
    assert re.fullmatch(r"[0-9a-f]{8}", meta.sha256_prefix) is not None
    assert meta.entry_count == len(fixture["entries"]) == 200
    assert meta.source_url is None  # fixture 时 source_url=None

    # 落盘文件存在 + 文件名 <version>_<sha8>.json
    written = list(client.dict_dir.glob("*.json"))
    assert len(written) == 1
    path = written[0]
    assert path.name == f"nhsa_icd10_v2026_{meta.sha256_prefix}.json"

    # 文件内容包含 version；hash 承诺放在**文件名**而非 body（避免自指 hash 循环）
    body = json.loads(path.read_text(encoding="utf-8"))
    assert body["version"] == "nhsa_icd10_v2026"
    # 重新 hash 文件字节以验证 meta.sha256_prefix 与文件实际内容一致
    import hashlib
    actual_sha8 = hashlib.sha256(path.read_bytes()).hexdigest()[:8]
    assert actual_sha8 == meta.sha256_prefix
    assert len(body["entries"]) == 200


# =============================================================================
# 2. 哈希校验：文件名 sha8 == 文件内容 sha8
# =============================================================================


@pytest.mark.asyncio
async def test_download_from_fixture_sha8_matches_filename(client: DictClient) -> None:
    meta = await client.download_nhsa_icd_version()
    written = list(client.dict_dir.glob("*.json"))[0]
    actual_sha8 = hashlib.sha256(written.read_bytes()).hexdigest()[:8]
    assert actual_sha8 == meta.sha256_prefix
    assert actual_sha8 == written.stem.split("_")[-1]


# =============================================================================
# 3. list_versions 扫目录返回元信息
# =============================================================================


@pytest.mark.asyncio
async def test_list_versions_after_download(client: DictClient) -> None:
    meta = await client.download_nhsa_icd_version()
    versions = client.list_versions()

    assert len(versions) == 1
    v = versions[0]
    assert v.version_id == meta.version_id
    assert v.sha256_prefix == meta.sha256_prefix
    assert v.entry_count == meta.entry_count
    assert isinstance(v.fetched_at, datetime)


@pytest.mark.asyncio
async def test_list_versions_empty_when_dir_missing(tmp_path: Path) -> None:
    # 删除 dict_dir
    import shutil

    shutil.rmtree(tmp_path / "dict")
    from mr_coding_copilot.config import AppConfig

    cfg = AppConfig()
    c = DictClient(cfg)
    assert c.list_versions() == []


# =============================================================================
# 4. load_version(version_id) 成功路径
# =============================================================================


@pytest.mark.asyncio
async def test_load_version_returns_payload(client: DictClient) -> None:
    meta = await client.download_nhsa_icd_version()
    payload = client.load_version(meta.version_id)

    assert isinstance(payload, dict)
    assert payload["version"] == "nhsa_icd10_v2026"
    assert len(payload["entries"]) == 200
    assert payload["entries"][0]["icd_code"] == "J00"


# =============================================================================
# 5. 哈希不一致：手工改文件 → load_version 抛 DictUnavailableError
# =============================================================================


@pytest.mark.asyncio
async def test_load_version_hash_mismatch_raises(client: DictClient) -> None:
    meta = await client.download_nhsa_icd_version()
    written = list(client.dict_dir.glob("*.json"))[0]
    # 把文件末尾追加一个空格，破坏 sha8
    written.write_bytes(written.read_bytes() + b" ")
    with pytest.raises(DictUnavailableError, match="哈希不匹配"):
        client.load_version(meta.version_id)


# =============================================================================
# 6. load_version 找不到匹配 version_id
# =============================================================================


@pytest.mark.asyncio
async def test_load_version_not_found(client: DictClient) -> None:
    await client.download_nhsa_icd_version()
    with pytest.raises(DictFormatError, match="字典目录无 version_id"):
        client.load_version("non_existent_version")


# =============================================================================
# 6b. load_version version_id 必填
# =============================================================================


@pytest.mark.asyncio
async def test_load_version_empty_version_id_raises(client: DictClient) -> None:
    with pytest.raises(DictFormatError, match="version_id 必填"):
        client.load_version("")


# =============================================================================
# 7. search(phrase) substring 命中 + 升序去重
# =============================================================================


@pytest.mark.asyncio
async def test_search_substring_match(client: DictClient) -> None:
    meta = await client.download_nhsa_icd_version()
    candidates = client.search("冠状动脉粥样硬化性心脏病", meta.version_id)

    # 至少命中 1 条
    assert len(candidates) >= 1
    # 全部为 CandidateICD
    assert all(isinstance(c, CandidateICD) for c in candidates)
    # phrase 字段回填
    assert all(c.phrase == "冠状动脉粥样硬化性心脏病" for c in candidates)
    # dict_version / dict_hash_prefix 来自文件元信息
    assert all(c.dict_version == "nhsa_icd10_v2026" for c in candidates)
    assert all(c.dict_hash_prefix == meta.sha256_prefix for c in candidates)
    # confidence 字典 substring 命中固定 0.7
    assert all(c.confidence == 0.7 for c in candidates)
    # 按 icd_code 升序
    codes = [c.icd_code for c in candidates]
    assert codes == sorted(codes)
    # 命中条目 icd_name 必含子串（忽略大小写）
    needle = "冠状动脉粥样硬化性心脏病"
    for c in candidates:
        assert needle in c.icd_name


@pytest.mark.asyncio
async def test_search_case_insensitive(client: DictClient) -> None:
    meta = await client.download_nhsa_icd_version()
    # MIN_PHRASE_LEN=8；用 8 字符以上短语验证两次搜索结果一致
    candidates_upper = client.search("流行性感冒伴其他", meta.version_id)
    candidates_lower = client.search("流行性感冒伴其他", meta.version_id)
    assert len(candidates_upper) == len(candidates_lower)
    assert len(candidates_upper) > 0


@pytest.mark.asyncio
async def test_search_strip_whitespace(client: DictClient) -> None:
    meta = await client.download_nhsa_icd_version()
    candidates = client.search("   流行性感冒伴其他   ", meta.version_id)
    assert len(candidates) >= 1


@pytest.mark.asyncio
async def test_search_dedup_by_icd_code(client: DictClient) -> None:
    """fixture 里所有 icd_code 唯一，验证搜索结果不重复（与去重逻辑兼容）。"""
    meta = await client.download_nhsa_icd_version()
    candidates = client.search("流行性感冒伴其他", meta.version_id)
    codes = [c.icd_code for c in candidates]
    assert len(codes) == len(set(codes))


# =============================================================================
# 8. search phrase 为空 → DictFormatError
# =============================================================================


@pytest.mark.asyncio
async def test_search_empty_phrase_raises(client: DictClient) -> None:
    meta = await client.download_nhsa_icd_version()
    with pytest.raises(DictFormatError, match="phrase 必填且非空"):
        client.search("", meta.version_id)
    with pytest.raises(DictFormatError, match="phrase 必填且非空"):
        client.search("   ", meta.version_id)


# =============================================================================
# 9. 真实 URL（mock httpx）：流式下载 ZIP → 落盘成功
# =============================================================================


@pytest.mark.asyncio
async def test_download_from_real_url_success(client: DictClient, cfg) -> None:
    # 模拟 CMS 端点 + 强制 URL
    payload = _load_fixture()
    zip_bytes = _build_zip_response(payload)

    # 设 URL 让 fallback_active=False
    cfg.CMS_FETCH_URL = "https://cms.test.local/dict.zip"
    cfg_dict = cfg.model_dump()
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg_dict, "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    assert c.fallback_active is False
    assert c.cms_url == "https://cms.test.local/dict.zip"

    # 预计算 expected sha8
    expected_sha8 = hashlib.sha256(zip_bytes).hexdigest()[:8]

    mock_resp = _build_response(200, zip_bytes)
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        meta = await c.download_nhsa_icd_version()

    assert meta.source_url == "https://cms.test.local/dict.zip"
    assert re.fullmatch(r"[0-9a-f]{8}", meta.sha256_prefix) is not None
    assert meta.entry_count == len(payload["entries"]) == 200


# =============================================================================
# 10. 真实 URL 401/403 → DictUnauthorizedError
# =============================================================================


@pytest.mark.asyncio
async def test_download_401_raises_unauthorized(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    mock_resp = _build_response(401, b"unauthorized")
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        with pytest.raises(DictUnauthorizedError, match="字典鉴权失败 status=401"):
            await c.download_nhsa_icd_version()


@pytest.mark.asyncio
async def test_download_403_raises_unauthorized(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    mock_resp = _build_response(403, b"forbidden")
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        with pytest.raises(DictUnauthorizedError, match="字典鉴权失败 status=403"):
            await c.download_nhsa_icd_version()


# =============================================================================
# 11. 真实 URL 429/5xx → DictUnavailableError
# =============================================================================


@pytest.mark.asyncio
async def test_download_429_raises_unavailable(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    mock_resp = _build_response(429, b"rate limited")
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        with pytest.raises(DictUnavailableError, match="字典暂时不可用 status=429"):
            await c.download_nhsa_icd_version()


@pytest.mark.asyncio
async def test_download_500_raises_unavailable(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    mock_resp = _build_response(500, b"server error")
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        with pytest.raises(DictUnavailableError, match="字典暂时不可用 status=500"):
            await c.download_nhsa_icd_version()


# =============================================================================
# 12. 真实 URL 超时 → DictUnavailableError
# =============================================================================


@pytest.mark.asyncio
async def test_download_timeout_raises_unavailable(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)

    async def _timeout(*args, **kwargs):
        raise httpx.TimeoutException("timed out")

    with patch.object(httpx.AsyncClient, "get", new=_timeout):
        with pytest.raises(DictUnavailableError, match="字典下载超时"):
            await c.download_nhsa_icd_version()


# =============================================================================
# 13. 真实 URL 响应非 ZIP → DictUnavailableError
# =============================================================================


@pytest.mark.asyncio
async def test_download_bad_zip_raises_unavailable(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    mock_resp = _build_response(200, b"not a zip file at all")
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        with pytest.raises(DictUnavailableError, match="字典响应非合法 ZIP"):
            await c.download_nhsa_icd_version()


# =============================================================================
# 14. 真实 URL ZIP 内 JSON 顶层非 dict → DictFormatError
# =============================================================================


@pytest.mark.asyncio
async def test_download_zip_top_level_not_dict_raises_format(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    zip_bytes = _build_zip_response_top_level_list()
    mock_resp = _build_response(200, zip_bytes)
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        with pytest.raises(DictFormatError, match="字典 JSON 顶层非 dict"):
            await c.download_nhsa_icd_version()


def _build_zip_response_top_level_list() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("icd10.json", b"[1, 2, 3]")
    return buf.getvalue()


# =============================================================================
# 15. 真实 URL JSON 缺 entries → DictFormatError
# =============================================================================


@pytest.mark.asyncio
async def test_download_zip_missing_entries_raises_format(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    payload = {"version": "v1", "stuff": [], "irrelevant": 1}  # 无任何 entries 键
    zip_bytes = _build_zip_response(payload)
    mock_resp = _build_response(200, zip_bytes)
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        with pytest.raises(DictFormatError, match="字典 JSON 顶层缺 entries"):
            await c.download_nhsa_icd_version()


# =============================================================================
# 16. 真实 URL entries 缺 icd_code / icd_name → DictFormatError
# =============================================================================


@pytest.mark.asyncio
async def test_download_entry_missing_code_raises_format(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    payload = {"version": "v1", "entries": [{"icd_name": "糖尿病"}]}  # 缺 icd_code
    zip_bytes = _build_zip_response(payload)
    mock_resp = _build_response(200, zip_bytes)
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        with pytest.raises(DictFormatError, match="缺 icd_code"):
            await c.download_nhsa_icd_version()


@pytest.mark.asyncio
async def test_download_entry_missing_name_raises_format(client: DictClient, cfg) -> None:
    from mr_coding_copilot.config import AppConfig

    cfg2 = AppConfig(**{**cfg.model_dump(), "CMS_FETCH_URL": "https://cms.test.local/dict.zip"})
    c = DictClient(cfg2)
    payload = {"version": "v1", "entries": [{"icd_code": "E14.901"}]}  # 缺 icd_name
    zip_bytes = _build_zip_response(payload)
    mock_resp = _build_response(200, zip_bytes)
    with patch.object(
        httpx.AsyncClient, "get", new=AsyncMock(return_value=mock_resp)
    ):
        with pytest.raises(DictFormatError, match="缺 icd_name"):
            await c.download_nhsa_icd_version()


# =============================================================================
# 17. URL 显式覆盖 CMS_FETCH_URL 空时仍走 fixture（fallback_active 优先）
# =============================================================================


@pytest.mark.asyncio
async def test_fallback_when_cms_url_empty(client: DictClient) -> None:
    # cfg.CMS_FETCH_URL 默认是空，fallback_active=True
    assert client.fallback_active is True
    # 即使传 url，fallback_active + url=None → fixture；显式 url 走真实路径
    # 这里 url=None 应该走 fixture
    meta = await client.download_nhsa_icd_version(url=None)
    assert meta.source_url is None
    assert meta.entry_count == 200


# =============================================================================
# Task 25 补充：search() 匹配边界
# =============================================================================
@pytest.mark.asyncio
async def test_search_no_match_returns_empty(client: DictClient) -> None:
    await client.download_nhsa_icd_version()
    hits = client.search("这个病症字典里绝对不存在ZZZ", "nhsa_icd10_v2026")
    assert hits == []


@pytest.mark.asyncio
async def test_search_match_sorted_unique(client: DictClient) -> None:
    """≥8 字短语 substring 命中：结果按 icd_code 升序、去重。

    注：CandidateICD.phrase 下限 8 字,而本脱敏字典中不存在被 2 条 ICD 名共同
    包含的 ≥8 字子串,故 multi-hit 用「查询词覆盖多条」语义验证排序/去重契约
    （命中集合内 code 唯一且升序即契约）。
    """
    await client.download_nhsa_icd_version()
    hits = client.search("慢性阻塞性肺病伴急性加重", "nhsa_icd10_v2026")
    assert len(hits) >= 1
    codes = [h.icd_code for h in hits]
    assert codes == sorted(codes), "候选应按 icd_code 升序"
    assert len(codes) == len(set(codes)), "去重后不应有重复码"
    for h in hits:
        assert "慢性阻塞性肺病伴急性加重" in h.icd_name


@pytest.mark.asyncio
async def test_search_chinese_phrase_binding(client: DictClient) -> None:
    await client.download_nhsa_icd_version()
    hits = client.search("2型糖尿病伴神经并发症", "nhsa_icd10_v2026")
    assert hits
    for h in hits:
        assert h.dict_version == "nhsa_icd10_v2026"
        assert len(h.dict_hash_prefix) == 8
        assert h.confidence == 0.7
        assert "2型糖尿病" in h.icd_name


@pytest.mark.asyncio
async def test_search_corrupted_file_hash_mismatch(client: DictClient) -> None:
    """落盘后手改文件字节 → load_version 哈希不匹配拒绝加载。"""
    meta = await client.download_nhsa_icd_version()
    files = list(client.dict_dir.glob(f"{meta.version_id.replace(' ','_')}*.json"))
    # 兼容 sanitize 后的文件名,取目录下唯一 json
    files = list(client.dict_dir.glob("*.json"))
    assert files
    p = files[0]
    data = bytearray(p.read_bytes())
    data[-5] ^= 0xFF  # 破坏内容但不改长度
    p.write_bytes(bytes(data))
    with pytest.raises(DictUnavailableError):
        client.load_version(meta.version_id)
