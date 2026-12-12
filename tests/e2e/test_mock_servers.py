"""mock 外部系统 + 端到端测试数据层的自检。

覆盖两件事：

1. ``tests/e2e/conftest.py`` 的两个 mock 服务器 fixture 真的能被产品代码访问：
   URL 拼装、鉴权头、状态码映射、幂等键去重，全部走**真实 HTTP**（临时端口上的
   uvicorn），不是内存替身。
2. ``tests/fixtures/`` 下的测试语料本身自洽：50 份病案首页 + 100 段病程全部
   符合 schema，字典 200 条且哈希前 8 位与病案首页里写的 ``dict_hash_prefix``
   一致。

真正的端到端用例（HIS → 4-Agent → 浏览器 4 栏 → 病案首页库 POST）在
``test_full_workflow.py`` 落地；本文件只盯「替身与语料」这一层。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mr_coding_copilot.integrations.dict_client import DictClient
from mr_coding_copilot.integrations.his_client import HisClient
from mr_coding_copilot.integrations.mr_page_client import MrPageClient
from mr_coding_copilot.schemas import MRPage, CaseNote


async def test_mock_his_serves_note_and_maps_status(mock_his_server) -> None:
    """mock HIS：带正确 token → 200；无 token → 401；查无此案 → 404。"""
    client = HisClient()
    note = await client.fetch_case_note("C001")
    assert isinstance(note, CaseNote)
    assert note.case_id == "C001"
    assert note.discharge_summary

    # 走真实 HTTP（不是 TestClient），确认端口真的可达
    assert mock_his_server.port > 0
    assert mock_his_server.base_url.startswith("http://127.0.0.1:")

    # 无 Authorization → 401
    r = mock_his_server.client.get("/api/his/cases/C001/note")
    assert r.status_code == 401

    # 正确 token 但病案不存在 → 404
    r = mock_his_server.client.get(
        "/api/his/cases/C999/note",
        headers={"Authorization": "Bearer e2e-his-token"},
    )
    assert r.status_code == 404


async def test_mock_mr_page_accepts_and_dedupes(mock_mr_page_server, case_batch) -> None:
    """mock 病案首页库：落库 + 读回 + 服务端幂等去重 + 缺字段 422。"""
    page = MRPage(**case_batch[0])  # C001
    assert page.case_id == "C001"

    client = MrPageClient()
    result = await client.submit_mr_page(page)
    assert result.http_status == 200
    assert result.case_id == "C001"
    assert mock_mr_page_server.submit_count == 1

    stored = mock_mr_page_server.stored("C001")
    assert stored["primary_dx"] == page.primary_dx
    assert stored["dict_hash_prefix"] == page.dict_hash_prefix

    # 换一个新 client（绕过客户端缓存）→ 服务端按 Idempotency-Key 去重
    client2 = MrPageClient()
    result2 = await client2.submit_mr_page(page)
    assert result2.http_status == 200
    assert mock_mr_page_server.submit_count == 1, "幂等命中不应重复落库"
    assert "C001::nhsa_icd10_v2026" in mock_mr_page_server.idempotency

    # 缺必需字段 → 422
    r = mock_mr_page_server.client.post(
        "/api/cases/C002/submit",
        json={"case_id": "C002"},
        headers={
            "Authorization": "Bearer e2e-mr-token",
            "Idempotency-Key": "C002::nhsa_icd10_v2026",
        },
    )
    assert r.status_code == 422

    # 无 token → 401
    r = mock_mr_page_server.client.post("/api/cases/C002/submit", json={"case_id": "C002"})
    assert r.status_code == 401


async def test_dict_client_fixture_fallback_hash(monkeypatch, tmp_path) -> None:
    """字典 fixture 替身：sha256 前 8 位 = 9903f819，与 50 份病案首页一致。"""
    monkeypatch.setenv("DICT_VERSION_DIR", str(tmp_path / "dict"))
    from mr_coding_copilot.config import reset_app_config_cache

    reset_app_config_cache()

    client = DictClient()
    meta = await client.download_nhsa_icd_version()
    assert meta.sha256_prefix == "9903f819"
    assert meta.version_id == "nhsa_icd10_v2026"
    assert meta.entry_count == 200


def test_all_case_fixtures_match_schema(case_batch) -> None:
    """50 份病案首页 fixture 全部符合 MRPage schema。"""
    assert len(case_batch) == 50
    for raw in case_batch:
        MRPage(**raw)


def test_all_note_fixtures_match_schema(notes_batch) -> None:
    """100 段病程 fixture 全部符合 CaseNote schema。"""
    assert len(notes_batch) == 100
    for raw in notes_batch.values():
        CaseNote(**raw)


def test_case_corpus_dict_binding_is_consistent(case_batch, dict_v1) -> None:
    """50 份病案首页绑定的字典版本 / 哈希前 8 位必须与字典 fixture 同源。"""
    versions = {raw["dict_version"] for raw in case_batch}
    prefixes = {raw["dict_hash_prefix"] for raw in case_batch}
    assert versions == {dict_v1["version"]} == {"nhsa_icd10_v2026"}
    assert prefixes == {"9903f819"}


def test_expected_mr_page_fixture_matches_case_fixture() -> None:
    """``expected_C001.json`` 的绑定字段与 C001 病案首页 fixture 一致。"""
    root = Path(__file__).resolve().parent.parent / "fixtures"
    expected = json.loads(
        (root / "mr_page" / "expected_C001.json").read_text(encoding="utf-8")
    )
    case = json.loads((root / "cases" / "C001.json").read_text(encoding="utf-8"))
    assert expected["dict_version"] == case["dict_version"]
    assert expected["dict_hash_prefix"] == case["dict_hash_prefix"]
    assert expected["primary_dx"] == case["primary_dx"]
    assert expected["expected_submit"]["idempotency_key"] == (
        f"{case['case_id']}::{case['dict_version']}"
    )
