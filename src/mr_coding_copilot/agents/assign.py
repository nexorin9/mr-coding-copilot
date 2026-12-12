"""assign Agent — 编码员人工敲定写审计 + 回滚到模型草稿。

业务含义
--------
assign 是 4-Agent 流水线的第四段,接收 verify 通过的草稿态 :class:`MRPage`
(候选码 + 草稿码),由编码员在 UI 第 4 栏人工敲定最终码后调用
:meth:`AssignAgent.commit_change` 写审计。**assign 本身不直接写病案首页库** ——
病案首页库 POST 落库由 UI 第 4 栏的 submit_mr_page 流程触发,assign
只负责在 ``audit_log`` 留一条"编码员敲定"的 ``manual`` 记录。

回滚 (:meth:`AssignAgent.rollback`):编码员发现敲定错了,调用 rollback 把
case 还原到**最近一次模型草稿态** (analyse / locate / verify 任一
``agent_attribution`` 的 ``after`` 值)。rollback 是**写一条新的人工审计**
而非删除历史记录 —— append-only 表禁止 DELETE,周报可按 ``reason`` 分组
统计回滚次数。

不变量
------
- **强校验**:
  - ``case_id`` / ``who`` 必填非空,长度 1-64。
  - ``reason`` 必填非空,长度 1-512。
  - ``commit_change.before`` / ``after`` 必填且匹配 :data:`ICD_PATTERN`;
    ``before != after``(没改就不该记)。
- **降级友好**:``audit_log`` 未注入或 append 失败时**不**抛,只打 warning
  日志 —— 主流程继续(业务层可走"提示人工补录"分支)。
- **状态不被误推**:
  - ``commit_change`` **不**写病案首页库(仅写 audit_log)。
  - ``rollback`` **不**直接修改前序审计(append-only);只追加一条新
    ``manual`` 审计指向回滚目标。
- **回滚语义**:无任何 analyse/locate/verify 草稿时**拒绝回滚**(抛
  :class:`AssignRollbackError`),避免"无据回滚 → 静默回退到空"。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from ..observability import ErrorCode, get_structured_logger
from ..schemas import AgentAttribution, AuditLogEntry, ICD_PATTERN
from .base import BaseAgent

logger = logging.getLogger(__name__)

_ICD_RE = re.compile(ICD_PATTERN)

# rollback 找最近一次模型草稿的 agent 范围(不含 assign / manual)
_MODEL_AGENTS: tuple[AgentAttribution, ...] = ("analyse", "locate", "verify")

# rollback 写入的 reason 字面量(便于病案室主任周报按 reason 分组统计)
ROLLBACK_REASON: str = "rollback_to_last_model"

# commit_change 写入的 agent_attribution(明确是"人"敲定,不是模型建议)
COMMIT_AGENT_ATTRIBUTION: AgentAttribution = "manual"

# 字段最大长度(对齐 AuditLogEntry / schemas.py)
_MAX_WHO_LEN: int = 64
_MAX_REASON_LEN: int = 512


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
class AssignAgentError(Exception):
    """assign 阶段公共异常。"""


class AssignValidationError(AssignAgentError):
    """commit_change / rollback 入参不合法(who / reason / before / after
    校验失败)。"""


class AssignRollbackError(AssignAgentError):
    """rollback 找不到最近一次模型草稿(analyse/locate/verify),无法回滚。"""


# ---------------------------------------------------------------------------
# AssignAgent
# ---------------------------------------------------------------------------
class AssignAgent(BaseAgent):
    """第四段 Agent:编码员人工敲定 + 回滚到模型草稿。"""

    # ---- 公开入口:commit_change ----

    async def commit_change(
        self,
        case_id: str,
        before: str,
        after: str,
        who: str,
        reason: str,
    ) -> AuditLogEntry:
        """写一条编码员敲定的 ``manual`` 审计记录。

        Args:
            case_id: 病例 ID(必填非空,长度 1-64)。
            before: 改码前 ICD-10-CM(必填,需匹配 :data:`ICD_PATTERN`)。
            after: 改码后 ICD-10-CM(必填,需匹配 :data:`ICD_PATTERN`)。
            who: 编码员工号(必填非空,长度 1-64)。
            reason: 改码原因(必填非空,长度 1-512)。

        Returns:
            刚追加的 :class:`AuditLogEntry` —— ``agent_attribution='manual'``。
            ``audit_log`` 未注入时**仍**返回构造好的 entry,但不落库(只打
            warning 日志,主流程继续)。

        Raises:
            AssignValidationError: 入参校验失败 —— ``case_id``/``who``/``reason``
                空、``before==after``、``before`` 或 ``after`` 不匹配 ICD 正则、
                任一字段超长。
        """
        # ---- 强校验 ----
        self._validate_case_id(case_id, fn="commit_change")
        self._validate_who(who, fn="commit_change")
        self._validate_reason(reason, fn="commit_change")
        self._validate_icd(before, field="before", fn="commit_change")
        self._validate_icd(after, field="after", fn="commit_change")
        if before == after:
            raise AssignValidationError(
                f"commit_change.before == after == {before!r},没有变更不应记录"
            )

        # ---- 构造 manual entry(谁、何时、改了什么、为什么)----
        entry = AuditLogEntry(
            case_id=case_id.strip(),
            who=who.strip(),
            before=before.strip(),
            after=after.strip(),
            reason=reason.strip(),
            agent_attribution=COMMIT_AGENT_ATTRIBUTION,
        )

        # ---- 落库(fail-soft:append 失败不抛,主流程继续)----
        await self._safe_append(entry, fn="commit_change")

        # ---- SSE 推送(给前端"已写入"回执;不阻塞主流程)----
        await self._emit(
            "assign.commit_done",
            {
                "case_id": case_id,
                "who": who,
                "before": before,
                "after": after,
                "reason": reason,
            },
        )

        return entry

    # ---- 公开入口:rollback ----

    async def rollback(
        self,
        case_id: str,
        who: str,
    ) -> AuditLogEntry:
        """回滚到最近一次模型草稿态,写一条 ``manual`` 审计。

        算法:
        1. 在 ``audit_log`` 中查该 case 最近一次 ``agent_attribution ∈
           {analyse, locate, verify}`` 的审计,取其 ``after`` 作为回滚目标
           ``target_after``。
        2. 在 ``audit_log`` 中查该 case 最近一次**任意**审计(便于把
           "回滚前最后一个 after" 作为新 entry 的 ``before``,串成完整时间线)。
        3. 追加新 ``manual`` entry:
           ``before = 最近任意审计的 after (默认空串)``,
           ``after = target_after``,
           ``reason = ROLLBACK_REASON``。

        Args:
            case_id: 病例 ID(必填非空)。
            who: 编码员工号(必填非空,长度 1-64)。

        Returns:
            刚追加的 :class:`AuditLogEntry` —— ``agent_attribution='manual'``,
            ``reason=ROLLBACK_REASON``。

        Raises:
            AssignValidationError: ``case_id`` / ``who`` 校验失败。
            AssignRollbackError: 找不到最近一次模型草稿(analyse/locate/verify),
                无法回滚。
        """
        # ---- 强校验 ----
        self._validate_case_id(case_id, fn="rollback")
        self._validate_who(who, fn="rollback")

        # ---- 找最近一次模型草稿(必须存在,否则抛 AssignRollbackError)----
        target_after = await self._find_last_after(case_id, agents=_MODEL_AGENTS)
        if target_after is None:
            get_structured_logger().error(
                ErrorCode.ASSIGN_NO_DRAFT,
                "无模型草稿可回滚",
                case_id=case_id,
                agent="assign",
            )
            raise AssignRollbackError(
                f"rollback 失败:case_id={case_id!r} 找不到最近一次模型草稿"
                f"(agent_attribution ∈ {_MODEL_AGENTS})"
            )

        # ---- 找最近一次任意审计(用于 before;找不到默认空串,表示从无码
        # 状态回滚到一个模型建议码)----
        last_after_any = await self._find_last_after(
            case_id, agents=("analyse", "locate", "verify", "assign", "manual"),
        )
        before_value = last_after_any or ""

        # ---- 构造 rollback manual entry ----
        entry = AuditLogEntry(
            case_id=case_id.strip(),
            who=who.strip(),
            before=before_value,
            after=target_after,
            reason=ROLLBACK_REASON,
            agent_attribution=COMMIT_AGENT_ATTRIBUTION,
        )

        # ---- 落库(fail-soft)----
        await self._safe_append(entry, fn="rollback")

        # ---- SSE 推送 ----
        await self._emit(
            "assign.rollback_done",
            {
                "case_id": case_id,
                "who": who,
                "rolled_back_to": target_after,
                "rolled_back_from": before_value,
            },
        )

        return entry

    # ---- 内部 helpers ----

    @staticmethod
    def _validate_case_id(case_id: Any, *, fn: str) -> None:
        if not isinstance(case_id, str) or not case_id.strip():
            raise AssignValidationError(
                f"{fn}.case_id 必填非空,实收 {case_id!r}"
            )

    @staticmethod
    def _validate_who(who: Any, *, fn: str) -> None:
        if not isinstance(who, str) or not who.strip():
            raise AssignValidationError(
                f"{fn}.who 必填非空(编码员工号),实收 {who!r}"
            )
        if len(who) > _MAX_WHO_LEN:
            raise AssignValidationError(
                f"{fn}.who 长度 {len(who)} 超过 {_MAX_WHO_LEN}"
            )

    @staticmethod
    def _validate_reason(reason: Any, *, fn: str) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise AssignValidationError(
                f"{fn}.reason 必填非空,实收 {reason!r}"
            )
        if len(reason) > _MAX_REASON_LEN:
            raise AssignValidationError(
                f"{fn}.reason 长度 {len(reason)} 超过 {_MAX_REASON_LEN}"
            )

    @staticmethod
    def _validate_icd(value: Any, *, field: str, fn: str) -> None:
        if not isinstance(value, str) or not value.strip():
            raise AssignValidationError(
                f"{fn}.{field} 必填非空,实收 {value!r}"
            )
        stripped = value.strip()
        if not _ICD_RE.match(stripped):
            raise AssignValidationError(
                f"{fn}.{field}={stripped!r} 不符合 ICD 正则 {ICD_PATTERN!r}"
            )

    async def _safe_append(self, entry: AuditLogEntry, *, fn: str) -> None:
        """append 一条 manual entry；未注入 / 缺方法 / 失败时只打 warning。

        改码审计**必须**带上当前字典版本号，否则 :class:`WeeklyExporter`
        的 ``weekly_summary``（只收 ``dict_version`` 非空行）会漏掉所有人工改码，
        周报「改码统计」CSV 变空 —— 这是病案室主任周一例会的核心产物。
        字典缺失时退回 None（宁可少一列也不编造版本号）。
        """
        if self.audit_log is None:
            logger.warning(
                "AssignAgent.%s audit_log 未注入,manual entry 仅返回未落库: case_id=%s",
                fn, entry.case_id,
            )
            return
        dict_version = await self._current_dict_version()
        try:
            append = getattr(self.audit_log, "append", None)
            if append is None:
                logger.warning(
                    "AssignAgent.%s audit_log 缺 append() 方法: %s",
                    fn, type(self.audit_log).__name__,
                )
                return
            try:
                result = append(entry, dict_version=dict_version)
            except TypeError:
                # 替身 append 可能不接受 dict_version 关键字
                result = append(entry)
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "AssignAgent.%s 追加 manual entry 失败: case_id=%s err=%s",
                fn, entry.case_id, exc,
            )

    async def _current_dict_version(self) -> Optional[str]:
        """从 dict_client 取最新落盘字典版本号（供改码审计绑定）。缺则 None。"""
        if self.dict_client is None:
            return None
        list_versions = getattr(self.dict_client, "list_versions", None)
        if list_versions is None:
            return None
        try:
            result = list_versions()
            if hasattr(result, "__await__"):
                result = await result
            versions = list(result) if result else []
        except Exception as exc:  # noqa: BLE001
            logger.debug("AssignAgent._current_dict_version 失败: %s", exc)
            return None
        return versions[0].version_id if versions else None

    async def _find_last_after(
        self,
        case_id: str,
        *,
        agents: tuple[AgentAttribution, ...],
    ) -> Optional[str]:
        """查 audit_log 中该 case 在 ``agents`` 集合内最近一条审计的 ``after``。

        实现说明:
            ``audit_log.query`` 当前未提供按 ``agent_attribution`` 过滤的
            入参;我们在 Python 端从 ``case_id`` 全量结果里筛,按时间
            升序排列的结果取最末条,等价于"最近一次"。``query`` 默认
            ``limit=1000`` 足够覆盖单病例在一轮审核期内的审计量。
        """
        if self.audit_log is None:
            return None
        query = getattr(self.audit_log, "query", None)
        if query is None:
            logger.warning(
                "AssignAgent._find_last_after audit_log 缺 query() 方法: %s",
                type(self.audit_log).__name__,
            )
            return None
        try:
            result = query(case_id=case_id, limit=1000)
            if hasattr(result, "__await__"):
                result = await result
            entries = list(result) if result else []
            matching = [e for e in entries if e.agent_attribution in agents]
            if not matching:
                return None
            return matching[-1].after
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "AssignAgent._find_last_after 查询失败: case_id=%s err=%s",
                case_id, exc,
            )
            return None


__all__ = [
    "AssignAgent",
    "AssignAgentError",
    "AssignValidationError",
    "AssignRollbackError",
    "ROLLBACK_REASON",
    "COMMIT_AGENT_ATTRIBUTION",
    "_MODEL_AGENTS",
]
