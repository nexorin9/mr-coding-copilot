"""analyse Agent 单元测试。

覆盖点（与 task.json Task 10 验收一致）:
1. 正常响应:≥ 3 条短语,response_format=json_object 透传;
2. JSON 解析失败 / phrases 非 list / 模型不可达 → 降级空列表 + audit(reason='analyse.parse_failed');
3. 短语过短 / 过长 / 非法 section → 过滤 + audit(reason='analyse.phrase_filtered');
4. audit_log=None / sse_broker=None 时**不**崩;
5. 成功路径推 ``analyse.phrases_ready`` SSE;
6. BaseAgent.audit / _emit helper 自检。

测试替身
--------
- ``_FakeModelGateway`` —— 注入预设 response 或抛异常;记录每次 chat 的入参。
- ``_FakeAuditLog`` —— 同步 ``append(entry)`` 接口（async 也支持）。
- ``_FakeSSEBroker`` —— 同步 ``publish(event_type, payload)``。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

# 让 `import mr_coding_copilot.*` 在不安装包时也能找到 src/
_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from mr_coding_copilot.agents.analyse import AnalyseAgent  # noqa: E402
from mr_coding_copilot.agents.base import BaseAgent  # noqa: E402
from mr_coding_copilot.schemas import CaseNote, NoteSection  # noqa: E402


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
        agent_attribution: str = "analyse",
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
    """AuditLog 替身:仅记录 append 调用;同步或 async 都行。"""

    def __init__(self) -> None:
        self.entries: list[Any] = []

    async def append(self, entry, *, dict_version: Optional[str] = None):
        self.entries.append(entry)
        return len(self.entries)


class _FakeSSEBroker:
    """SSE broker 替身:同步 publish,记录事件。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def publish(self, event_type: str, payload: dict[str, Any]):
        self.events.append((event_type, payload))
        return None  # 同步返回 → BaseAgent._emit 不会 await


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def case_note() -> CaseNote:
    """一份完整的 4 段临床文书（脱敏样例,与 tests/fixtures/notes/C001_note.json 一致）。"""
    return CaseNote(
        case_id="C001",
        discharge_summary=(
            "患者主因反复胸闷胸痛3年,加重1周入院。诊断冠状动脉粥样硬化性心脏病,"
            "不稳定型心绞痛,高血压病3级,2型糖尿病。"
        ),
        progress_note="入院后予抗血小板、调脂、控制血压、控制血糖等治疗。",
        surgery_note="",
        exam_findings="冠脉造影示前降支狭窄80%,右冠状动脉狭窄50%。",
    )


def _ok_response(phrases: list[dict[str, str]]) -> dict[str, Any]:
    """构造一份合规的 OpenAI 风格响应。"""
    return {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {"phrases": phrases}, ensure_ascii=False
                    )
                }
            }
        ]
    }


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestAnalyseAgentHappyPath:
    @pytest.mark.asyncio
    async def test_normal_response_returns_phrases(self, case_note):
        response = _ok_response(
            [
                {"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
                {"text": "不稳定型心绞痛高血压病3级", "section": "discharge_summary"},
                {"text": "冠脉造影前降支狭窄80%", "section": "exam_findings"},
                {"text": "抗血小板调脂控制血压血糖", "section": "progress_note"},
            ]
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        sse = _FakeSSEBroker()
        agent = AnalyseAgent(
            model_gateway=gw, audit_log=audit, sse_broker=sse
        )
        phrases = await agent.run(case_note)

        assert len(phrases) >= 3
        assert all(isinstance(p.section, NoteSection) for p in phrases)
        # 4 条全部通过过滤
        assert len(phrases) == 4
        # 不应有 audit
        assert audit.entries == []
        # SSE 推送 phrases_ready
        assert any(et == "analyse.phrases_ready" for et, _ in sse.events)
        # 入参验证
        assert gw.calls, "model_gateway.chat 未被调用"
        call = gw.calls[0]
        assert call["agent_attribution"] == "analyse"
        assert call["response_format"] == {"type": "json_object"}
        assert call["messages"][0]["role"] == "system"
        assert call["messages"][1]["role"] == "user"
        assert "discharge_summary" in call["messages"][1]["content"]

    @pytest.mark.asyncio
    async def test_minimal_response_two_phrases_kept(self, case_note):
        """模型只返 2 条,AnalyseAgent 不强制要求 ≥ 3（locate 阶段会兜底）。"""
        response = _ok_response(
            [
                {"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
                {"text": "2型糖尿病血糖控制不佳", "section": "discharge_summary"},
            ]
        )
        agent = AnalyseAgent(model_gateway=_FakeModelGateway(response=response))
        phrases = await agent.run(case_note)
        assert len(phrases) == 2


# ---------------------------------------------------------------------------
# Degrade paths (parse failure / model unavailable)
# ---------------------------------------------------------------------------


class TestAnalyseAgentDegrade:
    @pytest.mark.asyncio
    async def test_non_json_response_degrades(self, case_note):
        response = {"choices": [{"message": {"content": "这不是 JSON"}}]}
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        sse = _FakeSSEBroker()
        agent = AnalyseAgent(
            model_gateway=gw, audit_log=audit, sse_broker=sse
        )
        phrases = await agent.run(case_note)
        assert phrases == []
        assert len(audit.entries) == 1
        entry = audit.entries[0]
        assert entry.reason == "analyse.parse_failed"
        assert entry.agent_attribution == "analyse"
        assert entry.case_id == case_note.case_id
        assert any(et == "analyse.degraded" for et, _ in sse.events)

    @pytest.mark.asyncio
    async def test_phrases_not_list_degrades(self, case_note):
        response = _ok_response([])  # 合法
        # 替换 phrases 为字符串
        response["choices"][0]["message"]["content"] = json.dumps(
            {"phrases": "not-a-list"}
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = AnalyseAgent(model_gateway=gw, audit_log=audit)
        phrases = await agent.run(case_note)
        assert phrases == []
        assert audit.entries[0].reason == "analyse.parse_failed"

    @pytest.mark.asyncio
    async def test_empty_content_degrades(self, case_note):
        response = {"choices": [{"message": {"content": ""}}]}
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = AnalyseAgent(model_gateway=gw, audit_log=audit)
        phrases = await agent.run(case_note)
        assert phrases == []
        assert audit.entries[0].reason == "analyse.parse_failed"

    @pytest.mark.asyncio
    async def test_model_unavailable_degrades(self, case_note):
        gw = _FakeModelGateway(raise_exc=RuntimeError("upstream 502"))
        audit = _FakeAuditLog()
        agent = AnalyseAgent(model_gateway=gw, audit_log=audit)
        phrases = await agent.run(case_note)
        assert phrases == []
        assert audit.entries[0].reason == "analyse.parse_failed"

    @pytest.mark.asyncio
    async def test_no_audit_log_does_not_crash_on_degrade(self, case_note):
        response = {"choices": [{"message": {"content": "not json"}}]}
        gw = _FakeModelGateway(response=response)
        agent = AnalyseAgent(model_gateway=gw, audit_log=None)
        phrases = await agent.run(case_note)
        assert phrases == []  # 不抛


# ---------------------------------------------------------------------------
# Phrase length / section filter
# ---------------------------------------------------------------------------


class TestAnalyseAgentFilter:
    @pytest.mark.asyncio
    async def test_phrase_too_short_filtered(self, case_note):
        response = _ok_response(
            [
                {"text": "胸痛", "section": "discharge_summary"},  # 2 字 < 8
                {"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
            ]
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = AnalyseAgent(model_gateway=gw, audit_log=audit)
        phrases = await agent.run(case_note)
        assert len(phrases) == 1
        assert phrases[0].text == "冠状动脉粥样硬化性心脏病"
        filtered = [
            e for e in audit.entries if e.reason == "analyse.phrase_filtered"
        ]
        assert len(filtered) == 1
        # 过滤事件 before/after 留空(ICD 正则约束),过滤原因走 reason
        assert filtered[0].before == ""
        assert filtered[0].after == ""
        assert filtered[0].case_id == case_note.case_id

    @pytest.mark.asyncio
    async def test_phrase_too_long_filtered(self, case_note):
        long_phrase = "A" * 33  # > 32
        response = _ok_response(
            [
                {"text": long_phrase, "section": "discharge_summary"},
                {"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
            ]
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = AnalyseAgent(model_gateway=gw, audit_log=audit)
        phrases = await agent.run(case_note)
        assert len(phrases) == 1
        assert phrases[0].text == "冠状动脉粥样硬化性心脏病"
        # 过滤事件 before/after 留空,过滤事件至少有 1 条
        assert any(
            e.reason == "analyse.phrase_filtered" and e.before == ""
            for e in audit.entries
        )

    @pytest.mark.asyncio
    async def test_invalid_section_filtered(self, case_note):
        response = _ok_response(
            [
                {"text": "冠状动脉粥样硬化性心脏病", "section": "wrong_value"},
                {"text": "高血压病3级极高危", "section": "discharge_summary"},
            ]
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = AnalyseAgent(model_gateway=gw, audit_log=audit)
        phrases = await agent.run(case_note)
        assert len(phrases) == 1
        assert phrases[0].text == "高血压病3级极高危"
        # 非法 section 触发 filter 审计,before/after 留空
        assert any(
            e.reason == "analyse.phrase_filtered" and e.before == ""
            for e in audit.entries
        )

    @pytest.mark.asyncio
    async def test_pure_punctuation_filtered_by_pydantic(self, case_note):
        """纯标点会触发 CandidatePhrase 的 _no_pure_punctuation 校验。"""
        response = _ok_response(
            [
                {"text": "！！！！！", "section": "discharge_summary"},
                {"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
            ]
        )
        gw = _FakeModelGateway(response=response)
        audit = _FakeAuditLog()
        agent = AnalyseAgent(model_gateway=gw, audit_log=audit)
        phrases = await agent.run(case_note)
        assert len(phrases) == 1
        # 纯标点被 Pydantic 校验拒,before/after 留空
        assert any(
            e.reason == "analyse.phrase_filtered" and e.before == ""
            for e in audit.entries
        )


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


class TestAnalyseAgentSSE:
    @pytest.mark.asyncio
    async def test_phrases_ready_event_payload_includes_count(self, case_note):
        response = _ok_response(
            [
                {"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
                {"text": "不稳定型心绞痛高血压病3级", "section": "discharge_summary"},
            ]
        )
        gw = _FakeModelGateway(response=response)
        sse = _FakeSSEBroker()
        agent = AnalyseAgent(model_gateway=gw, sse_broker=sse)
        await agent.run(case_note)
        ready = [p for et, p in sse.events if et == "analyse.phrases_ready"]
        assert len(ready) == 1
        assert ready[0]["case_id"] == "C001"
        assert ready[0]["count"] == 2

    @pytest.mark.asyncio
    async def test_no_sse_broker_does_not_crash(self, case_note):
        response = _ok_response(
            [
                {"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
            ]
        )
        agent = AnalyseAgent(
            model_gateway=_FakeModelGateway(response=response), sse_broker=None
        )
        phrases = await agent.run(case_note)
        assert len(phrases) == 1


# ---------------------------------------------------------------------------
# BaseAgent helpers
# ---------------------------------------------------------------------------


class TestBaseAgentHelpers:
    @pytest.mark.asyncio
    async def test_audit_helper_records_entry(self):
        gw = _FakeModelGateway()
        audit = _FakeAuditLog()
        agent = BaseAgent(model_gateway=gw, audit_log=audit)
        await agent.audit(
            "verify",
            reason="verify.rule_violation",
            case_id="C001",
            before="I20.000",
            after="I20.001",
            who="verify",
        )
        assert len(audit.entries) == 1
        e = audit.entries[0]
        assert e.case_id == "C001"
        assert e.reason == "verify.rule_violation"
        assert e.before == "I20.000"
        assert e.after == "I20.001"
        assert e.who == "verify"
        assert e.agent_attribution == "verify"

    @pytest.mark.asyncio
    async def test_audit_helper_with_no_log_returns_none(self):
        agent = BaseAgent(model_gateway=_FakeModelGateway())
        result = await agent.audit("analyse", reason="x")
        assert result is None

    @pytest.mark.asyncio
    async def test_emit_helper_with_no_broker_does_not_crash(self):
        agent = BaseAgent(model_gateway=_FakeModelGateway())
        await agent._emit("test.event", {"x": 1})  # 不抛

    @pytest.mark.asyncio
    async def test_emit_helper_invokes_broker_publish(self):
        sse = _FakeSSEBroker()
        agent = BaseAgent(model_gateway=_FakeModelGateway(), sse_broker=sse)
        await agent._emit("agent.event", {"foo": "bar"})
        assert ("agent.event", {"foo": "bar"}) in sse.events


# ---------------------------------------------------------------------------
# Type checks
# ---------------------------------------------------------------------------


class TestAnalyseAgentInputValidation:
    @pytest.mark.asyncio
    async def test_run_rejects_non_case_note(self):
        agent = AnalyseAgent(model_gateway=_FakeModelGateway())
        with pytest.raises(TypeError):
            await agent.run("not a CaseNote")  # type: ignore[arg-type]
