"""Unit tests for AssignAgent — 编码员人工敲定 + rollback。

AssignAgent 不调模型(commit_change 纯本地校验 + 写 audit_log;rollback
查 audit_log 找最近一次模型草稿)。BaseAgent 接受 model_gateway /
audit_log / dict_client / sse_broker 四个依赖;本测试用最简 fake。

覆盖矩阵(任务规约 6 项 + 边缘):
- TestCommitChangeOk:    commit_change 正常(写 audit + 推 SSE)
- TestCommitChangeValidation:
    - who 空抛 AssignValidationError
    - reason 空抛 AssignValidationError
    - before == after 抛 AssignValidationError
    - case_id 空抛 AssignValidationError
    - before 不匹配 ICD 正则抛错
    - after 不匹配 ICD 正则抛错
    - who 超长抛错
    - reason 超长抛错
    - before/after 允许含 4 位小数(J18.9001 形式)
- TestCommitChangeFailSoft: audit_log 未注入 / append 抛错时**不**抛
- TestRollbackOk:         rollback 正常(查最近一次模型草稿 → 写 manual
                          audit + 推 SSE)
- TestRollbackNoDraft:    rollback 无草稿抛 AssignRollbackError
- TestRollbackValidation: case_id / who 空抛 AssignValidationError
- TestRollbackBeforeAny:  rollback 时有其他 manual 审计,before = last_after_any
- TestRollbackAuditOrder: rollback 选 agent ∈ {analyse, locate, verify} 中的
                          最近一条,assign/manual 草稿**不**作为回滚目标
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

# 让 `import mr_coding_copilot.*` 在不安装包时也能找到 src/
_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from mr_coding_copilot.agents.assign import (  # noqa: E402
    COMMIT_AGENT_ATTRIBUTION,
    ROLLBACK_REASON,
    AssignAgent,
    AssignAgentError,
    AssignRollbackError,
    AssignValidationError,
)
from mr_coding_copilot.schemas import (  # noqa: E402
    AgentAttribution,
    AuditLogEntry,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class _FakeModelGateway:
    """AssignAgent 不调模型,空实现占位。"""

    async def chat(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("AssignAgent 不应触发 model_gateway.chat")


class _FakeAuditLog:
    """伪 audit_log:append 同步写,query 按 case_id 过滤、按时间升序返回。"""

    def __init__(self) -> None:
        self.entries: list[AuditLogEntry] = []

    async def append(self, entry: AuditLogEntry) -> AuditLogEntry:
        self.entries.append(entry)
        return entry

    async def query(
        self,
        *,
        case_id: str | None = None,
        who: str | None = None,
        since: str | None = None,
        dict_version: str | None = None,
        limit: int = 1000,
    ) -> list[AuditLogEntry]:
        results: list[AuditLogEntry] = []
        for e in self.entries:
            if case_id is not None and e.case_id != case_id:
                continue
            results.append(e)
            if len(results) >= limit:
                break
        return results


class _FakeSSEBroker:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        self.events.append((event_type, payload))


class _RaisingAuditLog:
    """用于验证 fail-soft 行为:append 主动抛错也不应导致 commit 抛。"""

    async def append(self, entry: AuditLogEntry) -> AuditLogEntry:
        raise RuntimeError("simulated audit_log.append failure")

    async def query(self, **kwargs: Any) -> list[AuditLogEntry]:
        return []


def _make_assign_agent(
    *,
    audit: Any = None,
    sse: Any = None,
) -> tuple[AssignAgent, _FakeAuditLog, _FakeSSEBroker]:
    audit = audit if audit is not None else _FakeAuditLog()
    sse = sse if sse is not None else _FakeSSEBroker()
    agent = AssignAgent(
        model_gateway=_FakeModelGateway(),  # type: ignore[arg-type]
        audit_log=audit,
        dict_client=None,
        sse_broker=sse,
    )
    return agent, audit, sse  # type: ignore[return-value]


def _make_entry(
    *,
    case_id: str = "CASE-2026-001",
    who: str = "verifier",
    before: str = "",
    after: str = "J18.900",
    reason: str = "verify.run_done",
    agent: AgentAttribution = "verify",
) -> AuditLogEntry:
    return AuditLogEntry(
        case_id=case_id,
        who=who,
        before=before,
        after=after,
        reason=reason,
        agent_attribution=agent,
    )


# ---------------------------------------------------------------------------
# TestCommitChangeOk
# ---------------------------------------------------------------------------
class TestCommitChangeOk:
    """commit_change 正常路径:校验通过 + 写 audit + 推 SSE。"""

    @pytest.mark.asyncio
    async def test_commit_change_writes_manual_audit_entry(self) -> None:
        agent, audit, sse = _make_assign_agent()
        entry = await agent.commit_change(
            case_id="CASE-2026-001",
            before="J18.900",
            after="J18.901",
            who="coder-007",
            reason="核对首页后发现亚目需细化",
        )
        # ---- 落库 ----
        assert len(audit.entries) == 1
        saved = audit.entries[0]
        assert saved.case_id == "CASE-2026-001"
        assert saved.who == "coder-007"
        assert saved.before == "J18.900"
        assert saved.after == "J18.901"
        assert saved.reason == "核对首页后发现亚目需细化"
        assert saved.agent_attribution == "manual"
        # ---- 返回值与落库一致 ----
        assert entry is saved

    @pytest.mark.asyncio
    async def test_commit_change_emits_sse(self) -> None:
        agent, audit, sse = _make_assign_agent()
        await agent.commit_change(
            case_id="CASE-2026-001",
            before="I10.05",
            after="I10.06",
            who="coder-007",
            reason="高血压亚目调整",
        )
        assert len(sse.events) == 1
        event_type, payload = sse.events[0]
        assert event_type == "assign.commit_done"
        assert payload["case_id"] == "CASE-2026-001"
        assert payload["who"] == "coder-007"
        assert payload["before"] == "I10.05"
        assert payload["after"] == "I10.06"
        assert payload["reason"] == "高血压亚目调整"

    @pytest.mark.asyncio
    async def test_commit_change_strips_whitespace(self) -> None:
        agent, audit, _ = _make_assign_agent()
        await agent.commit_change(
            case_id="  CASE-2026-001  ",
            before="  J18.900  ",
            after="  J18.901  ",
            who="  coder-007  ",
            reason="  首尾空白需修剪  ",
        )
        saved = audit.entries[0]
        assert saved.case_id == "CASE-2026-001"
        assert saved.before == "J18.900"
        assert saved.after == "J18.901"
        assert saved.who == "coder-007"
        assert saved.reason == "首尾空白需修剪"

    @pytest.mark.asyncio
    async def test_commit_change_accepts_4_digit_decimal(self) -> None:
        agent, audit, _ = _make_assign_agent()
        await agent.commit_change(
            case_id="CASE-2026-001",
            before="S72.0010",
            after="S72.0011",
            who="coder-007",
            reason="股骨颈骨折亚目细化",
        )
        assert audit.entries[0].before == "S72.0010"
        assert audit.entries[0].after == "S72.0011"


# ---------------------------------------------------------------------------
# TestCommitChangeValidation
# ---------------------------------------------------------------------------
class TestCommitChangeValidation:
    """commit_change 入参强校验。"""

    @pytest.mark.asyncio
    async def test_who_empty_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="who 必填非空"):
            await agent.commit_change(
                case_id="CASE-2026-001",
                before="J18.900",
                after="J18.901",
                who="",
                reason="ok",
            )
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_who_whitespace_only_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="who 必填非空"):
            await agent.commit_change(
                case_id="CASE-2026-001",
                before="J18.900",
                after="J18.901",
                who="   ",
                reason="ok",
            )
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_reason_empty_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="reason 必填非空"):
            await agent.commit_change(
                case_id="CASE-2026-001",
                before="J18.900",
                after="J18.901",
                who="coder-007",
                reason="",
            )
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_before_equals_after_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="before == after"):
            await agent.commit_change(
                case_id="CASE-2026-001",
                before="J18.900",
                after="J18.900",
                who="coder-007",
                reason="无变化误触发",
            )
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_case_id_empty_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="case_id 必填非空"):
            await agent.commit_change(
                case_id="",
                before="J18.900",
                after="J18.901",
                who="coder-007",
                reason="ok",
            )
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_before_invalid_icd_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="不符合 ICD 正则"):
            await agent.commit_change(
                case_id="CASE-2026-001",
                before="not-an-icd",
                after="J18.901",
                who="coder-007",
                reason="before 非法",
            )
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_after_invalid_icd_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="不符合 ICD 正则"):
            await agent.commit_change(
                case_id="CASE-2026-001",
                before="J18.900",
                after="12345",
                who="coder-007",
                reason="after 非法",
            )
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_who_too_long_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="who 长度"):
            await agent.commit_change(
                case_id="CASE-2026-001",
                before="J18.900",
                after="J18.901",
                who="x" * 65,
                reason="who 超长",
            )
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_reason_too_long_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="reason 长度"):
            await agent.commit_change(
                case_id="CASE-2026-001",
                before="J18.900",
                after="J18.901",
                who="coder-007",
                reason="x" * 513,
            )
        assert audit.entries == []


# ---------------------------------------------------------------------------
# TestCommitChangeFailSoft
# ---------------------------------------------------------------------------
class TestCommitChangeFailSoft:
    """commit_change 落库失败不应抛(主流程继续)。"""

    @pytest.mark.asyncio
    async def test_audit_log_not_injected_returns_entry(self) -> None:
        # audit_log=None 走 fail-soft 分支
        agent = AssignAgent(
            model_gateway=_FakeModelGateway(),  # type: ignore[arg-type]
            audit_log=None,
            dict_client=None,
            sse_broker=_FakeSSEBroker(),
        )
        entry = await agent.commit_change(
            case_id="CASE-2026-001",
            before="J18.900",
            after="J18.901",
            who="coder-007",
            reason="audit_log 缺",
        )
        # 仍返回 entry,但不入库
        assert entry.case_id == "CASE-2026-001"
        assert entry.agent_attribution == "manual"

    @pytest.mark.asyncio
    async def test_audit_log_append_failure_does_not_raise(self) -> None:
        # append 抛错走 fail-soft 分支
        audit = _RaisingAuditLog()
        agent, _, _ = _make_assign_agent(audit=audit)
        # 不应抛
        entry = await agent.commit_change(
            case_id="CASE-2026-001",
            before="J18.900",
            after="J18.901",
            who="coder-007",
            reason="append 抛错",
        )
        assert entry.agent_attribution == "manual"


# ---------------------------------------------------------------------------
# TestRollbackOk
# ---------------------------------------------------------------------------
class TestRollbackOk:
    """rollback 正常路径:查最近一次模型草稿 → 写 manual audit + 推 SSE。"""

    @pytest.mark.asyncio
    async def test_rollback_to_latest_model_draft(self) -> None:
        agent, audit, sse = _make_assign_agent()
        # 预置:analyse → verify → assign(敲定 J18.900)→ 再 verify(改 J18.901)
        await audit.append(_make_entry(after="J18.900", agent="analyse"))
        await audit.append(_make_entry(after="J18.901", agent="verify"))
        await audit.append(
            _make_entry(after="I50.001", agent="manual", reason="commit_change")
        )
        await audit.append(_make_entry(after="J18.902", agent="locate"))

        entry = await agent.rollback(
            case_id="CASE-2026-001", who="coder-007",
        )
        # ---- 取最近一次模型草稿(analyse/locate/verify)→ locate J18.902 ----
        assert entry.case_id == "CASE-2026-001"
        assert entry.who == "coder-007"
        assert entry.after == "J18.902"
        assert entry.before == "J18.902"  # 最近任意审计的 after
        assert entry.reason == ROLLBACK_REASON
        assert entry.agent_attribution == "manual"
        # ---- 落库 + 推 SSE ----
        assert audit.entries[-1] is entry
        assert len(sse.events) == 1
        assert sse.events[0][0] == "assign.rollback_done"
        assert sse.events[0][1]["rolled_back_to"] == "J18.902"

    @pytest.mark.asyncio
    async def test_rollback_picks_model_not_manual(self) -> None:
        """rollback 不应回滚到 manual/assign 审计的 after,只看模型草稿。"""
        agent, audit, _ = _make_assign_agent()
        # 预置:verify 给 J18.901 → manual 改成 I50.001
        await audit.append(_make_entry(after="J18.901", agent="verify"))
        await audit.append(
            _make_entry(
                before="J18.901", after="I50.001", agent="manual",
                reason="commit_change",
            )
        )

        entry = await agent.rollback(case_id="CASE-2026-001", who="coder-007")
        # ---- 目标 = verify J18.901,不是 manual 的 I50.001 ----
        assert entry.after == "J18.901"
        assert entry.before == "I50.001"  # 最近任意审计的 after
        assert entry.reason == ROLLBACK_REASON

    @pytest.mark.asyncio
    async def test_rollback_when_no_manual_entry_yet(self) -> None:
        """尚未敲定(只有模型草稿)也能 rollback,before 默认空串。"""
        agent, audit, _ = _make_assign_agent()
        await audit.append(_make_entry(after="J18.900", agent="analyse"))
        await audit.append(_make_entry(after="J18.901", agent="verify"))

        entry = await agent.rollback(case_id="CASE-2026-001", who="coder-007")
        assert entry.after == "J18.901"
        assert entry.before == "J18.901"
        assert entry.reason == ROLLBACK_REASON

    @pytest.mark.asyncio
    async def test_rollback_does_not_pick_other_case(self) -> None:
        """不同 case 的模型草稿不应被当前 case 的 rollback 选中。"""
        agent, audit, _ = _make_assign_agent()
        await audit.append(_make_entry(case_id="CASE-OTHER", after="I50.001", agent="verify"))

        with pytest.raises(AssignRollbackError, match="找不到最近一次模型草稿"):
            await agent.rollback(case_id="CASE-2026-001", who="coder-007")


# ---------------------------------------------------------------------------
# TestRollbackNoDraft
# ---------------------------------------------------------------------------
class TestRollbackNoDraft:
    """rollback 找不到最近一次模型草稿时抛 AssignRollbackError。"""

    @pytest.mark.asyncio
    async def test_rollback_with_no_entries_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignRollbackError, match="找不到最近一次模型草稿"):
            await agent.rollback(case_id="CASE-2026-001", who="coder-007")
        # 不应落库
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_rollback_with_only_manual_raises(self) -> None:
        """只有 manual 审计,无模型草稿 → 抛错(回滚必须有据)。"""
        agent, audit, _ = _make_assign_agent()
        await audit.append(
            _make_entry(after="J18.900", agent="manual", reason="commit_change")
        )
        with pytest.raises(AssignRollbackError, match="找不到最近一次模型草稿"):
            await agent.rollback(case_id="CASE-2026-001", who="coder-007")
        assert len(audit.entries) == 1  # 仍是那 1 条 manual


# ---------------------------------------------------------------------------
# TestRollbackValidation
# ---------------------------------------------------------------------------
class TestRollbackValidation:
    """rollback 入参强校验。"""

    @pytest.mark.asyncio
    async def test_case_id_empty_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="case_id 必填非空"):
            await agent.rollback(case_id="", who="coder-007")
        assert audit.entries == []

    @pytest.mark.asyncio
    async def test_who_empty_raises(self) -> None:
        agent, audit, _ = _make_assign_agent()
        with pytest.raises(AssignValidationError, match="who 必填非空"):
            await agent.rollback(case_id="CASE-2026-001", who="")
        assert audit.entries == []


# ---------------------------------------------------------------------------
# 公共基类:基线不变量
# ---------------------------------------------------------------------------
class TestBaseInvariants:
    """公共基类 / 不变量。"""

    def test_exception_hierarchy(self) -> None:
        assert issubclass(AssignValidationError, AssignAgentError)
        assert issubclass(AssignRollbackError, AssignAgentError)
        assert issubclass(AssignAgentError, Exception)

    def test_constants_exported(self) -> None:
        assert ROLLBACK_REASON == "rollback_to_last_model"
        assert COMMIT_AGENT_ATTRIBUTION == "manual"
