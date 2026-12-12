"""locate Agent 单元测试。

覆盖点（与 task.json Task 11 验收一致）:
1. 正常响应:≥ 3 条候选,response_format=json_object 透传;
2. JSON 解析失败 / matches 非 list / 模型不可达 → 走 DictClient.search() 降级
   + audit(reason='locate.fallback_used') + 推 ``locate.degraded`` SSE;
3. ICD 正则过滤:非法 icd_code → 丢 + audit(reason='locate.icd_filtered');
4. dict_version 元信息缺失 → 抛 RuntimeError;
5. 空短语列表 → 不调模型,直接返回 ``[]`` + 推 ``locate.candidates_ready`` ``count=0``;
6. audit_log=None / sse_broker=None 时**不**崩;
7. 成功路径推 ``locate.candidates_ready`` SSE,带 count;
8. dict_client=None → 抛 RuntimeError。

测试替身
--------
- ``_FakeModelGateway`` —— 注入预设 response 或抛异常;记录每次 chat 的入参。
- ``_FakeAuditLog`` —— 同步 ``append(entry)`` 接口（async 也支持）。
- ``_FakeSSEBroker`` —— 同步 ``publish(event_type, payload)``。
- ``_RealDictClient`` —— 走项目自带 fixture（tests/fixtures/dict/nhsa_icd10_v2026.json）,
  落盘到 tmp DICT_VERSION_DIR,启动期完成 bootstrap,提供 list_versions / search。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

import pytest

# 让 `import mr_coding_copilot.*` 在不安装包时也能找到 src/
_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from mr_coding_copilot.agents.locate import LocateAgent  # noqa: E402
from mr_coding_copilot.integrations.dict_client import (  # noqa: E402
    DictClient,
    DictVersionMeta,
)
from mr_coding_copilot.schemas import CandidatePhrase, NoteSection  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeModelGateway:
    """OpenAI-compatible ModelGateway 替身。"""

    def __init__(
        self,
        response: Any = None,
        raise_exc: Optional[BaseException] = None,
    ) -> None:
        self.response = response
        self.raise_exc = raise_exc
        self.calls: list[dict[str, Any]] = []

    async def chat(
        self,
        messages,
        *,
        agent_attribution: str = "locate",
        response_format: Any = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
    ):
        self.calls.append(
            {
                "messages": [dict(m) for m in messages],
                "agent_attribution": agent_attribution,
                "response_format": response_format,
                "model": model,
                "timeout": timeout,
            }
        )
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.response


class _FakeAuditLog:
    """AuditLog 替身:仅记录 append 调用。"""

    def __init__(self) -> None:
        self.entries: list[Any] = []

    async def append(self, entry, *, dict_version: Optional[str] = None):
        self.entries.append(entry)
        return len(self.entries)


class _FakeSSEBroker:
    """SSE broker 替身:同步 publish。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def publish(self, event_type: str, payload: dict[str, Any]):
        self.events.append((event_type, payload))
        return None


# ---------------------------------------------------------------------------
# Real DictClient fixture (走项目 fixture,落盘到 tmp)
# ---------------------------------------------------------------------------


@pytest.fixture
def dict_client_with_fixture() -> tuple[DictClient, DictVersionMeta]:
    """构造一个指向 tmp 目录、走项目 fixture 的 DictClient。"""
    tmp = Path(tempfile.mkdtemp(prefix="mr-coding-copilot-locate-"))
    try:
        # 用 cms_fallback_active 路径:URL 留空 → 走 fixture
        client = DictClient.__new__(DictClient)
        # 注入必要属性,跳过 AppConfig
        from mr_coding_copilot.config import AppConfig

        cfg = AppConfig(
            HIS_NOTE_API_URL="https://his.test.local/note",
            HIS_NOTE_API_KEY="k",
            MR_PAGE_API_URL="https://mrpage.test.local/cases",
            MR_PAGE_API_TOKEN="t",
            DICT_VERSION_DIR=str(tmp) + "/",
        )
        # 强制 cms_fallback_active=True(因为 CMS_FETCH_URL 空)
        object.__setattr__(cfg, "cms_fallback_active", True)
        client._config = cfg
        client.cms_url = ""
        client.dict_dir = tmp
        client.fallback_active = True
        meta = client._load_from_fixture()
        yield client, meta
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ok_response(matches: list[dict[str, Any]]) -> dict[str, Any]:
    """构造一份合规的 OpenAI 风格响应。"""
    return {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {"matches": matches}, ensure_ascii=False
                    )
                }
            }
        ]
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def phrases() -> list[CandidatePhrase]:
    """3 条诊断短语,长度均 ≥ 8(满足 CandidatePhrase.text 8-32 字符约束)。"""
    return [
        CandidatePhrase(text="冠状动脉粥样硬化性心脏病", section=NoteSection.DISCHARGE_SUMMARY),
        CandidatePhrase(text="不稳定型心绞痛高血压病3级", section=NoteSection.DISCHARGE_SUMMARY),
        CandidatePhrase(text="2型糖尿病血糖控制不佳", section=NoteSection.DISCHARGE_SUMMARY),
    ]


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestLocateAgentHappyPath:
    @pytest.mark.asyncio
    async def test_normal_response_returns_candidates(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        # 从 fixture 真实条目里挑合法 ICD(phrase 长度均 ≥ 8,满足 CandidateICD.min_length)
        response = _ok_response(
            [
                {
                    "phrase": "冠状动脉粥样硬化性心脏病",
                    "icd_code": "I25.103",
                    "icd_name": "冠状动脉粥样硬化性心脏病",
                    "confidence": 0.95,
                },
                {
                    "phrase": "不稳定型心绞痛高血压病3级",
                    "icd_code": "I20.004",
                    "icd_name": "不稳定型心绞痛高血压病3级",
                    "confidence": 0.92,
                },
                {
                    "phrase": "2型糖尿病血糖控制不佳",
                    "icd_code": "E11.901",
                    "icd_name": "2型糖尿病血糖控制不佳",
                    "confidence": 0.88,
                },
            ]
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        sse = _FakeSSEBroker()
        agent = LocateAgent(
            model_gateway=gw, audit_log=audit, dict_client=client, sse_broker=sse
        )
        candidates = await agent.run(phrases, meta.version_id)

        assert len(candidates) == 3
        assert all(c.dict_version == meta.version_id for c in candidates)
        assert all(c.dict_hash_prefix == meta.sha256_prefix for c in candidates)
        # 入参验证
        assert gw.calls, "model_gateway.chat 未被调用"
        call = gw.calls[0]
        assert call["agent_attribution"] == "locate"
        assert call["response_format"] == {"type": "json_object"}
        assert call["messages"][0]["role"] == "system"
        assert call["messages"][1]["role"] == "user"
        assert meta.version_id in call["messages"][1]["content"]
        # SSE 推送 candidates_ready
        ready = [p for et, p in sse.events if et == "locate.candidates_ready"]
        assert len(ready) == 1
        assert ready[0]["count"] == 3
        # 无降级审计
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_accepts_list_of_strings(
        self, dict_client_with_fixture
    ):
        """phrases 可以是 list[str](不限 CandidatePhrase)。"""
        client, meta = dict_client_with_fixture
        response = _ok_response(
            [
                {
                    "phrase": "冠状动脉粥样硬化性心脏病",
                    "icd_code": "I25.103",
                    "icd_name": "冠状动脉粥样硬化性心脏病",
                    "confidence": 0.95,
                },
            ]
        )
        gw = _FakeModelGateway(response=response)
        agent = LocateAgent(model_gateway=gw, dict_client=client)
        cands = await agent.run(["冠状动脉粥样硬化性心脏病"], meta.version_id)
        assert len(cands) == 1


# ---------------------------------------------------------------------------
# Empty phrases
# ---------------------------------------------------------------------------


class TestLocateAgentEmpty:
    @pytest.mark.asyncio
    async def test_empty_phrases_returns_empty_without_model_call(
        self, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        gw = _FakeModelGateway()
        sse = _FakeSSEBroker()
        agent = LocateAgent(
            model_gateway=gw, dict_client=client, sse_broker=sse
        )
        cands = await agent.run([], meta.version_id)
        assert cands == []
        assert gw.calls == []  # 模型未被调用
        # 仍然推 SSE count=0
        ready = [p for et, p in sse.events if et == "locate.candidates_ready"]
        assert len(ready) == 1
        assert ready[0]["count"] == 0

    @pytest.mark.asyncio
    async def test_whitespace_only_phrases_treated_as_empty(
        self, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        gw = _FakeModelGateway()
        agent = LocateAgent(model_gateway=gw, dict_client=client)
        cands = await agent.run(["   ", "\t", ""], meta.version_id)
        assert cands == []
        assert gw.calls == []


# ---------------------------------------------------------------------------
# Degrade paths (parse failure / model unavailable)
# ---------------------------------------------------------------------------


class TestLocateAgentDegrade:
    @pytest.mark.asyncio
    async def test_non_json_response_degrades_to_dict_search(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        response = {"choices": [{"message": {"content": "not json"}}]}
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        sse = _FakeSSEBroker()
        agent = LocateAgent(
            model_gateway=gw, audit_log=audit, dict_client=client, sse_broker=sse
        )
        cands = await agent.run(phrases, meta.version_id)

        # 降级路径:每个 phrase substring 命中多条,union
        assert len(cands) > 0
        # 全部带 dict_version + dict_hash_prefix
        assert all(c.dict_version == meta.version_id for c in cands)
        assert all(c.dict_hash_prefix == meta.sha256_prefix for c in cands)
        # audit 记录 fallback_used
        assert any(e.reason == "locate.fallback_used" for e in audit.entries)
        # SSE 推 degraded + candidates_ready
        assert any(et == "locate.degraded" for et, _ in sse.events)
        assert any(et == "locate.candidates_ready" for et, _ in sse.events)

    @pytest.mark.asyncio
    async def test_matches_not_list_degrades(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        response = _ok_response([])
        response["choices"][0]["message"]["content"] = json.dumps(
            {"matches": "not-a-list"}
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = LocateAgent(model_gateway=gw, audit_log=audit, dict_client=client)
        cands = await agent.run(phrases, meta.version_id)
        assert len(cands) > 0  # 走 fallback
        assert any(e.reason == "locate.fallback_used" for e in audit.entries)

    @pytest.mark.asyncio
    async def test_empty_content_degrades(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        response = {"choices": [{"message": {"content": ""}}]}
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = LocateAgent(model_gateway=gw, audit_log=audit, dict_client=client)
        cands = await agent.run(phrases, meta.version_id)
        assert len(cands) > 0
        assert any(e.reason == "locate.fallback_used" for e in audit.entries)

    @pytest.mark.asyncio
    async def test_model_unavailable_degrades(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        gw = _FakeModelGateway(raise_exc=RuntimeError("upstream 502"))
        audit = _FakeAuditLog()
        agent = LocateAgent(model_gateway=gw, audit_log=audit, dict_client=client)
        cands = await agent.run(phrases, meta.version_id)
        assert len(cands) > 0
        assert any(e.reason == "locate.fallback_used" for e in audit.entries)

    @pytest.mark.asyncio
    async def test_no_audit_log_does_not_crash_on_degrade(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        response = {"choices": [{"message": {"content": "not json"}}]}
        gw = _FakeModelGateway(response=response)
        agent = LocateAgent(model_gateway=gw, dict_client=client, audit_log=None)
        cands = await agent.run(phrases, meta.version_id)
        assert len(cands) > 0  # 不抛


# ---------------------------------------------------------------------------
# ICD regex / schema filter
# ---------------------------------------------------------------------------


class TestLocateAgentFilter:
    @pytest.mark.asyncio
    async def test_invalid_icd_code_filtered(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        # 4 条:1 合法 + 3 非法(全小写 / 数字开头 / 缺小数)
        response = _ok_response(
            [
                {
                    "phrase": "冠状动脉粥样硬化性心脏病",
                    "icd_code": "I25.103",
                    "icd_name": "冠状动脉粥样硬化性心脏病",
                    "confidence": 0.95,
                },
                {
                    "phrase": "不稳定型心绞痛",
                    "icd_code": "i20.004",  # 小写
                    "icd_name": "不稳定型心绞痛",
                    "confidence": 0.92,
                },
                {
                    "phrase": "2型糖尿病",
                    "icd_code": "111.9",  # 数字开头
                    "icd_name": "2型糖尿病",
                    "confidence": 0.88,
                },
                {
                    "phrase": "冠状动脉粥样硬化性心脏病",
                    "icd_code": "I20.0.1",  # 多于 1 个 .
                    "icd_name": "冠状动脉粥样硬化性心脏病",
                    "confidence": 0.9,
                },
            ]
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = LocateAgent(model_gateway=gw, audit_log=audit, dict_client=client)
        cands = await agent.run(phrases, meta.version_id)

        assert len(cands) == 1
        assert cands[0].icd_code == "I25.103"
        # 3 条非法 ICD 触发 filter 审计
        filtered = [e for e in audit.entries if e.reason == "locate.icd_filtered"]
        assert len(filtered) == 3
        # 过滤事件 before/after 留空(ICD 正则约束)
        for e in filtered:
            assert e.before == ""
            assert e.after == ""

    @pytest.mark.asyncio
    async def test_missing_field_filtered(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        response = _ok_response(
            [
                {
                    "phrase": "冠状动脉粥样硬化性心脏病",
                    "icd_code": "I25.103",
                    "icd_name": "冠状动脉粥样硬化性心脏病",
                    "confidence": 0.95,
                },
                {
                    "phrase": "不稳定型心绞痛",
                    "icd_code": "",  # 空
                    "icd_name": "不稳定型心绞痛",
                    "confidence": 0.9,
                },
                {
                    "phrase": "2型糖尿病",
                    "icd_code": "E11.901",
                    "icd_name": "",  # 空
                    "confidence": 0.9,
                },
            ]
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = LocateAgent(model_gateway=gw, audit_log=audit, dict_client=client)
        cands = await agent.run(phrases, meta.version_id)
        assert len(cands) == 1
        assert cands[0].icd_code == "I25.103"
        # 2 条缺字段触发 filter
        filtered = [e for e in audit.entries if e.reason == "locate.icd_filtered"]
        assert len(filtered) == 2

    @pytest.mark.asyncio
    async def test_confidence_out_of_range_filtered(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        response = _ok_response(
            [
                {
                    "phrase": "冠状动脉粥样硬化性心脏病",
                    "icd_code": "I25.103",
                    "icd_name": "冠状动脉粥样硬化性心脏病",
                    "confidence": 1.5,  # 越界
                },
                {
                    "phrase": "不稳定型心绞痛",
                    "icd_code": "I20.004",
                    "icd_name": "不稳定型心绞痛",
                    "confidence": -0.1,  # 越界
                },
            ]
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = LocateAgent(model_gateway=gw, audit_log=audit, dict_client=client)
        cands = await agent.run(phrases, meta.version_id)
        assert len(cands) == 0
        filtered = [e for e in audit.entries if e.reason == "locate.icd_filtered"]
        assert len(filtered) == 2


# ---------------------------------------------------------------------------
# Required dependencies / errors
# ---------------------------------------------------------------------------


class TestLocateAgentRequiredDeps:
    @pytest.mark.asyncio
    async def test_missing_dict_client_raises(self, phrases):
        gw = _FakeModelGateway()
        agent = LocateAgent(model_gateway=gw, dict_client=None)
        with pytest.raises(RuntimeError, match="缺少 dict_client"):
            await agent.run(phrases, "any_version")

    @pytest.mark.asyncio
    async def test_missing_version_id_raises(self, phrases, dict_client_with_fixture):
        client, _ = dict_client_with_fixture
        gw = _FakeModelGateway()
        agent = LocateAgent(model_gateway=gw, dict_client=client)
        with pytest.raises(RuntimeError, match="dict_version_id 必填"):
            await agent.run(phrases, "")

    @pytest.mark.asyncio
    async def test_unknown_version_id_raises(self, phrases, dict_client_with_fixture):
        client, _ = dict_client_with_fixture
        gw = _FakeModelGateway()
        agent = LocateAgent(model_gateway=gw, dict_client=client)
        with pytest.raises(RuntimeError, match="找不到 dict_version_id"):
            await agent.run(phrases, "不存在的版本号")

    @pytest.mark.asyncio
    async def test_non_iterable_phrases_raises(self, dict_client_with_fixture):
        client, meta = dict_client_with_fixture
        gw = _FakeModelGateway()
        agent = LocateAgent(model_gateway=gw, dict_client=client)
        with pytest.raises(TypeError):
            await agent.run(12345, meta.version_id)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# SSE / no-broker
# ---------------------------------------------------------------------------


class TestLocateAgentSSE:
    @pytest.mark.asyncio
    async def test_candidates_ready_event_payload(self, phrases, dict_client_with_fixture):
        client, meta = dict_client_with_fixture
        response = _ok_response(
            [
                {
                    "phrase": "冠状动脉粥样硬化性心脏病",
                    "icd_code": "I25.103",
                    "icd_name": "冠状动脉粥样硬化性心脏病",
                    "confidence": 0.95,
                },
                {
                    "phrase": "不稳定型心绞痛高血压病3级",
                    "icd_code": "I20.004",
                    "icd_name": "不稳定型心绞痛高血压病3级",
                    "confidence": 0.92,
                },
            ]
        )
        gw = _FakeModelGateway(response=response)
        sse = _FakeSSEBroker()
        agent = LocateAgent(model_gateway=gw, dict_client=client, sse_broker=sse)
        await agent.run(phrases, meta.version_id)
        ready = [p for et, p in sse.events if et == "locate.candidates_ready"]
        assert len(ready) == 1
        assert ready[0]["dict_version"] == meta.version_id
        assert ready[0]["count"] == 2

    @pytest.mark.asyncio
    async def test_no_sse_broker_does_not_crash(
        self, phrases, dict_client_with_fixture
    ):
        client, meta = dict_client_with_fixture
        response = _ok_response(
            [
                {
                    "phrase": "冠状动脉粥样硬化性心脏病",
                    "icd_code": "I25.103",
                    "icd_name": "冠状动脉粥样硬化性心脏病",
                    "confidence": 0.95,
                },
            ]
        )
        agent = LocateAgent(
            model_gateway=_FakeModelGateway(response=response),
            dict_client=client,
            sse_broker=None,
        )
        cands = await agent.run(phrases, meta.version_id)
        assert len(cands) == 1
