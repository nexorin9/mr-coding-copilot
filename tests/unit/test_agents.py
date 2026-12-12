"""4-Agent 协同单元覆盖（Task 26）。

与各 Agent 的专项文件互补：这里聚焦**跨 Agent 串起来的接缝**——
analyse 的短语进 locate、locate 的候选进 verify、改码进 assign——
以及失败降级在整条链上的表现。外部依赖全部注入替身（假网关 / 内存审计 /
内存字典 / SSE 记录），不连网络。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

import pytest

from mr_coding_copilot.agents import (
    AssignAgent,
    AssignRollbackError,
    AssignValidationError,
    AnalyseAgent,
    LocateAgent,
    VerifyAgent,
)
from mr_coding_copilot.integrations import DictFormatError
from mr_coding_copilot.model_gateway import ModelUnavailableError
from mr_coding_copilot.schemas import (
    AuditLogEntry,
    CandidateICD,
    CaseNote,
    DictVersionMeta,
    MRPage,
    NoteSection,
)


# ---------------------------------------------------------------------------
# 替身
# ---------------------------------------------------------------------------
class FakeGateway:
    def __init__(self, responses: Optional[list[Any]] = None,
                 raise_exc: Optional[BaseException] = None) -> None:
        self._responses = list(responses or [])
        self._raise = raise_exc
        self.calls: list[str] = []

    def available(self) -> bool:
        return self._raise is None

    async def chat(self, messages, *, agent_attribution="analyse", **kw):
        self.calls.append(agent_attribution)
        if self._raise is not None:
            raise self._raise
        return self._responses.pop(0) if self._responses else {"phrases": [], "matches": []}


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[AuditLogEntry] = []
        self._n = 0

    async def append(self, entry, *, dict_version=None):
        self.entries.append(entry)
        self._n += 1
        return self._n

    async def query(self, *, case_id=None, **kw):
        if case_id is None:
            return list(self.entries)
        return [e for e in self.entries if e.case_id == case_id]


class FakeBroker:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    async def publish(self, event_type, payload):
        self.events.append((event_type, payload))
        return 1


class FakeDictClient:
    def __init__(self, meta: DictVersionMeta) -> None:
        self.meta = meta

    def list_versions(self):
        return [self.meta]

    def search(self, phrase, dict_version_id):
        table = {
            "2型糖尿病伴神经并发症": ("E11.401", "2型糖尿病伴神经并发症"),
            "冠状动脉粥样硬化性心脏病": ("I25.102", "冠状动脉粥样硬化性心脏病"),
        }
        hit = table.get(phrase)
        if not hit:
            return []
        return [CandidateICD(
            phrase=phrase, icd_code=hit[0], icd_name=hit[1],
            dict_version=dict_version_id, dict_hash_prefix=self.meta.sha256_prefix,
            confidence=0.7,
        )]


_META = DictVersionMeta(
    version_id="v2026", sha256_prefix="a1b2c3d4",
    fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc), entry_count=10,
)

_NOTE = CaseNote(
    case_id="C001",
    discharge_summary="冠状动脉粥样硬化性心脏病",
    progress_note="2型糖尿病伴神经并发症",
    surgery_note="", exam_findings="慢阻肺急性加重",
)


# ---------------------------------------------------------------------------
# analyse
# ---------------------------------------------------------------------------
class TestAnalyseIntegration:
    async def test_analyse_normal(self) -> None:
        resp = {"phrases": [
            {"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
            {"text": "型糖尿病伴神经并发症复诊", "section": "progress_note"},
            {"text": "慢阻肺急性加重住院治疗", "section": "exam_findings"},
        ]}
        agent = AnalyseAgent(FakeGateway([resp]), FakeAudit(), None, FakeBroker())
        phrases = await agent.run(_NOTE)
        assert len(phrases) == 3

    async def test_analyse_parse_fail_degrade(self) -> None:
        # 网关返回结构里没有 phrases → 过滤/降级为空
        gw = FakeGateway([{"unexpected": "shape"}])
        audit = FakeAudit()
        agent = AnalyseAgent(gw, audit, None, FakeBroker())
        phrases = await agent.run(_NOTE)
        assert phrases == []
        assert any("parse_failed" in (e.reason or "") for e in audit.entries)

    async def test_analyse_model_unavailable_degrade(self) -> None:
        gw = FakeGateway(raise_exc=ModelUnavailableError("no creds"))
        audit = FakeAudit()
        broker = FakeBroker()
        agent = AnalyseAgent(gw, audit, None, broker)
        assert await agent.run(_NOTE) == []
        assert any(et == "analyse.degraded" for et, _ in broker.events)


# ---------------------------------------------------------------------------
# locate
# ---------------------------------------------------------------------------
class TestLocateIntegration:
    async def test_locate_normal(self) -> None:
        resp = {"matches": [
            {"phrase": "冠状动脉粥样硬化性心脏病", "icd_code": "I25.102",
             "icd_name": "冠状动脉粥样硬化性心脏病", "confidence": 0.9},
            {"phrase": "2型糖尿病伴神经并发症", "icd_code": "E11.401",
             "icd_name": "2型糖尿病伴神经并发症", "confidence": 0.85},
            {"phrase": "慢性阻塞性肺病急性加重", "icd_code": "J44.001",
             "icd_name": "慢性阻塞性肺病伴急性加重", "confidence": 0.8},
        ]}
        agent = LocateAgent(FakeGateway([resp]), FakeAudit(),
                            FakeDictClient(_META), FakeBroker())
        cands = await agent.run(
            ["冠状动脉粥样硬化性心脏病", "2型糖尿病伴神经并发症", "慢性阻塞性肺病急性加重"], "v2026")
        assert len(cands) == 3
        assert all(c.dict_version == "v2026" for c in cands)

    async def test_locate_invalid_icd_filtered(self) -> None:
        resp = {"matches": [
            {"phrase": "冠状动脉粥样硬化性心脏病", "icd_code": "999BAD",
             "icd_name": "非法", "confidence": 0.9},
        ]}
        audit = FakeAudit()
        agent = LocateAgent(FakeGateway([resp]), audit, FakeDictClient(_META), FakeBroker())
        cands = await agent.run(["冠状动脉粥样硬化性心脏病"], "v2026")
        assert cands == []
        assert any("icd_filtered" in (e.reason or "") for e in audit.entries)

    async def test_locate_no_model_degrade_to_search(self) -> None:
        gw = FakeGateway(raise_exc=ModelUnavailableError("no creds"))
        audit = FakeAudit()
        agent = LocateAgent(gw, audit, FakeDictClient(_META), FakeBroker())
        cands = await agent.run(["2型糖尿病伴神经并发症"], "v2026")
        assert len(cands) == 1
        assert cands[0].icd_code == "E11.401"
        assert any("fallback_used" in (e.reason or "") for e in audit.entries)


# ---------------------------------------------------------------------------
# verify 5 rules
# ---------------------------------------------------------------------------
def _cand(code: str, name: str = "诊断", phrase: str = "冠状动脉粥样硬化性心脏病") -> CandidateICD:
    return CandidateICD(
        phrase=phrase, icd_code=code, icd_name=name,
        dict_version="v2026", dict_hash_prefix="a1b2c3d4", confidence=0.9,
    )


class TestVerifyIntegration:
    async def test_verify_5_rules(self) -> None:
        agent = VerifyAgent(FakeGateway(), FakeAudit(), None, FakeBroker())
        note = CaseNote(case_id="C001", discharge_summary="x", progress_note="y",
                        surgery_note="", exam_findings="")

        # ① primary_unique：重复主诊断
        issues = await agent.run(note, [_cand("I10"), _cand("I10")])
        assert any(i.rule_id == "primary_unique" and i.severity == "error" for i in issues)

        # ③ op_dx_consistency：主操作章节(I→35-39 心血管=I) 与诊断(K 消化)不一致
        draft = MRPage(case_id="C001", dict_version="v2026", dict_hash_prefix="a1b2c3d4",
                       primary_dx="K21.9", primary_op="37.22", admitted_condition="x",
                       discharge_mode="y", coder_id="c1")
        issues = await agent.run(note, [_cand("K21.9")], draft)
        assert any(i.rule_id == "op_dx_consistency" for i in issues)

        # ④ injury_code：外因码但检查所见无外伤关键词 → warning
        draft2 = MRPage(case_id="C001", dict_version="v2026", dict_hash_prefix="a1b2c3d4",
                        primary_dx="S72.001", injury_code="W10.9",
                        admitted_condition="x", discharge_mode="y", coder_id="c1")
        issues = await agent.run(note, [_cand("S72.001")], draft2)
        assert any(i.rule_id == "injury_code" for i in issues)

        # ⑤ path_dx：非肿瘤章节录入病理码 → warning
        draft3 = MRPage(case_id="C001", dict_version="v2026", dict_hash_prefix="a1b2c3d4",
                        primary_dx="I10", path_dx="M9599/3",
                        admitted_condition="x", discharge_mode="y", coder_id="c1")
        issues = await agent.run(note, [_cand("I10")], draft3)
        assert any(i.rule_id == "path_dx" for i in issues)

    async def test_verify_clean_returns_empty(self) -> None:
        agent = VerifyAgent(FakeGateway(), FakeAudit(), None, FakeBroker())
        issues = await agent.run(_NOTE, [_cand("I25.102")])
        assert issues == []


# ---------------------------------------------------------------------------
# assign
# ---------------------------------------------------------------------------
class TestAssignIntegration:
    async def test_assign_commit(self) -> None:
        audit = FakeAudit()
        agent = AssignAgent(FakeGateway(), audit, None, FakeBroker())
        entry = await agent.commit_change("C001", "I10", "E11.901", "coder_001", "核定")
        assert entry.agent_attribution == "manual"
        assert audit.entries[-1].after == "E11.901"

    async def test_assign_rollback(self) -> None:
        audit = FakeAudit()
        await audit.append(AuditLogEntry(case_id="C001", who="locate", before="",
                          after="E11.401", reason="draft", agent_attribution="locate"))
        await audit.append(AuditLogEntry(case_id="C001", who="coder_001", before="E11.401",
                          after="I10", reason="改码", agent_attribution="manual"))
        agent = AssignAgent(FakeGateway(), audit, None, FakeBroker())
        entry = await agent.rollback("C001", "coder_001")
        assert entry.after == "E11.401"
        assert entry.reason == "rollback_to_last_model"

    async def test_assign_no_draft_rollback_error(self) -> None:
        audit = FakeAudit()
        await audit.append(AuditLogEntry(case_id="C001", who="coder_001", before="I10",
                          after="I11", reason="纯人工", agent_attribution="manual"))
        agent = AssignAgent(FakeGateway(), audit, None, FakeBroker())
        with pytest.raises(AssignRollbackError):
            await agent.rollback("C001", "coder_001")

    async def test_assign_commit_before_equals_after(self) -> None:
        agent = AssignAgent(FakeGateway(), FakeAudit(), None, FakeBroker())
        with pytest.raises(AssignValidationError):
            await agent.commit_change("C001", "I10", "I10", "coder_001", "没改")


# ---------------------------------------------------------------------------
# 全链串起来：analyse → locate → verify → assign
# ---------------------------------------------------------------------------
async def test_full_agent_chain_with_fakes() -> None:
    audit = FakeAudit()
    broker = FakeBroker()
    d = FakeDictClient(_META)
    gw = FakeGateway([
        {"phrases": [{"text": "冠状动脉粥样硬化性心脏病", "section": "discharge_summary"},
                     {"text": "型糖尿病伴神经并发症复", "section": "progress_note"},
                     {"text": "慢阻肺急性加重住院", "section": "exam_findings"}]},
        {"matches": [
            {"phrase": "冠状动脉粥样硬化性心脏病", "icd_code": "I25.102",
             "icd_name": "冠状动脉粥样硬化性心脏病", "confidence": 0.9},
            {"phrase": "型糖尿病伴神经并发症复", "icd_code": "E11.401",
             "icd_name": "2型糖尿病伴神经并发症", "confidence": 0.8},
            {"phrase": "慢阻肺急性加重住院", "icd_code": "J44.001",
             "icd_name": "慢性阻塞性肺病伴急性加重", "confidence": 0.7},
        ]},
    ])
    phrases = await AnalyseAgent(gw, audit, d, broker).run(_NOTE)
    assert len(phrases) == 3
    cands = await LocateAgent(gw, audit, d, broker).run(phrases, "v2026")
    assert len(cands) == 3
    issues = await VerifyAgent(gw, audit, d, broker).run(_NOTE, cands)
    assert sum(1 for i in issues if i.severity == "error") == 0
    await AssignAgent(gw, audit, d, broker).commit_change(
        "C001", "I25.102", "I10", "coder_001", "核定")
    assert audit.entries[-1].agent_attribution == "manual"
