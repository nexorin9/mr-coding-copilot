"""analyse Agent — 从 4 段临床文书抽取候选诊断短语。

业务含义
--------
analyse 是 4-Agent 流水线的第一段,把 4 段 CaseNote（出院小结 / 病程记录 /
手术记录 / 检查发现）压缩成 8-32 字的诊断短语列表,交给下一段 locate 拿去
查 ICD 字典。**不**做语义判断、**不**直接生成 ICD 编码。

降级与不变量
------------
- 模型不可达 / 解析失败:不抛主流程,降级返回空列表 + AuditLog(
  reason='analyse.parse_failed') + 推 ``analyse.degraded`` SSE。
  locate 阶段拿到空列表会改走"全字段回退"。
- 短语长度过滤:每条 8-32 字,长度越界 / 非法 section 字段 /
  Pydantic 校验失败均按"过滤"路径处理 + AuditLog(
  reason='analyse.phrase_filtered')。**不**为追求数字塞词。
- 状态不被误推:任何降级路径**不**写病案首页库,locate 也不发起字典搜索。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..schemas import CaseNote, CandidatePhrase, NoteSection
from .base import BaseAgent

logger = logging.getLogger(__name__)


_ANALYSE_SYSTEM_PROMPT = """你是病案首页协同审核工作台的分析助手。
从给定的 4 段临床文书（出院小结 / 病程记录 / 手术记录 / 检查发现）
中抽取 3-10 条候选诊断相关的关键短语,每条 8-32 个汉字,按出现顺序。

要求:
1. 只输出与诊断、症状、合并症、并发症、病理、治疗措施相关的医学短语;
2. 不要输出"入院情况""出院医嘱""复查"等纯流程性短语;
3. JSON Schema 严格为 {"phrases": [{"text": "...", "section": "<4 个值之一>"}]};
4. section 必须是 discharge_summary / progress_note / surgery_note / exam_findings 之一;
5. 只返回 JSON,不要任何额外解释、Markdown 围栏或前后缀。
"""


_SECTION_LABEL_TO_ENUM: dict[str, NoteSection] = {
    "discharge_summary": NoteSection.DISCHARGE_SUMMARY,
    "progress_note": NoteSection.PROGRESS_NOTE,
    "surgery_note": NoteSection.SURGERY_NOTE,
    "exam_findings": NoteSection.EXAM_FINDINGS,
}


class _AnalyseParseError(Exception):
    """模型响应无法解析为符合 schema 的 phrases 列表。"""


class AnalyseAgent(BaseAgent):
    """第一段 Agent:从 :class:`CaseNote` 抽取候选诊断短语。"""

    # ---- 公开入口 ----

    async def run(self, case_note: CaseNote) -> list[CandidatePhrase]:
        if not isinstance(case_note, CaseNote):
            raise TypeError(
                f"AnalyseAgent.run 期望 CaseNote,实收 {type(case_note).__name__}"
            )

        messages = self._build_messages(case_note)

        # 1) 调模型;不可达 → 降级空列表
        try:
            response = await self.model_gateway.chat(
                messages,
                agent_attribution="analyse",
                response_format={"type": "json_object"},
            )
        except Exception as exc:  # noqa: BLE001
            await self._degrade(
                case_note.case_id, f"model_unavailable: {exc}"
            )
            return []

        # 2) 解析响应;非 JSON / schema 错 → 降级空列表
        try:
            phrases_raw = self._parse_phrases_payload(response)
        except _AnalyseParseError as exc:
            await self._degrade(case_note.case_id, f"parse_failed: {exc}")
            return []

        # 3) 过滤 + 校验;长度越界 / 非法 section / 纯标点 → 丢弃 + 审计
        out: list[CandidatePhrase] = []
        for item in phrases_raw:
            text = (item.get("text") or "").strip()
            section_str = (item.get("section") or "").strip()
            if not self._phrase_length_ok(text):
                await self._record_filter(
                    case_note.case_id, text or "<empty>", f"len={len(text)}"
                )
                continue
            section_enum = _SECTION_LABEL_TO_ENUM.get(section_str)
            if section_enum is None:
                await self._record_filter(
                    case_note.case_id,
                    f"{text}|{section_str}",
                    "invalid_section",
                )
                continue
            try:
                phrase = CandidatePhrase(text=text, section=section_enum)
            except Exception as exc:  # noqa: BLE001
                # Pydantic 校验失败（如纯标点）走过滤
                await self._record_filter(
                    case_note.case_id, text, f"schema: {exc}"
                )
                continue
            out.append(phrase)

        # 4) 推 SSE 通知前端"短语就绪"
        await self._emit(
            "analyse.phrases_ready",
            {"case_id": case_note.case_id, "count": len(out)},
        )
        return out

    # ---- 内部 helpers ----

    @staticmethod
    def _build_messages(case_note: CaseNote) -> list[dict[str, str]]:
        """拼 system + user 两条消息。4 段为空时只输出段头,不空跑。"""
        section_map: list[tuple[str, str]] = [
            ("discharge_summary", case_note.discharge_summary),
            ("progress_note", case_note.progress_note),
            ("surgery_note", case_note.surgery_note),
            ("exam_findings", case_note.exam_findings),
        ]
        parts: list[str] = []
        for label, content in section_map:
            parts.append(f"[{label}]\n{content or '（本段为空）'}")
        sections_text = "\n\n".join(parts)
        user_prompt = (
            f"病例 ID: {case_note.case_id}\n"
            f"病例文书如下:\n{sections_text}\n\n"
            "请按要求输出 JSON。"
        )
        return [
            {"role": "system", "content": _ANALYSE_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

    @staticmethod
    def _phrase_length_ok(text: str) -> bool:
        """8-32 字（含 CJK / ASCII 字符）—— 与 CandidatePhrase 一致。"""
        if not text:
            return False
        return 8 <= len(text) <= 32

    def _parse_phrases_payload(self, response: Any) -> list[dict[str, Any]]:
        """从 model_gateway 返回值抽出 phrases 列表。

        兼容三种结构:
        - ``response`` 已经是 dict (e.g. ``{"phrases": [...]}``)
        - ``response["choices"][0]["message"]["content"]`` 是 JSON 字符串
        - ``response["content"]`` 是 JSON 字符串（简化形态）
        """
        content = self._extract_content(response)
        if not content or not content.strip():
            raise _AnalyseParseError("模型响应内容为空")
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise _AnalyseParseError(f"响应非合法 JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise _AnalyseParseError(
                f"响应顶层不是 dict,实收 {type(payload).__name__}"
            )
        phrases = payload.get("phrases")
        if not isinstance(phrases, list):
            raise _AnalyseParseError(
                f"响应 phrases 字段不是 list,实收 {type(phrases).__name__}"
            )
        out: list[dict[str, Any]] = []
        for item in phrases:
            if isinstance(item, dict):
                out.append(item)
        return out

    @staticmethod
    def _extract_content(response: Any) -> str:
        """从 model_gateway 返回值抽出**原始 JSON 文本**供下游 json.loads。

        兼容三种真实形态:
        1. 纯字符串(直接给 JSON 文本);
        2. OpenAI wire shape ``{"choices":[{"message":{"content":"<json>"}}]}``
           (协议兼容性测试 / 某些替身会直接给这层);
        3. :class:`~mr_coding_copilot.model_gateway.ModelGateway.chat` 的**实际**
           返回——它已经把 content 解析成 dict 了(如 ``{"phrases":[...]}``)。
           这种情况下没有 choices/content 键,需把已解析的 dict 再序列化回文本,
           否则真实模型路径会被误判为「解析失败」而静默降级。
        """
        if isinstance(response, str):
            return response
        if not isinstance(response, dict):
            return ""
        choices = response.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                msg = first.get("message")
                if isinstance(msg, dict):
                    c = msg.get("content")
                    if isinstance(c, str):
                        return c
        c = response.get("content")
        if isinstance(c, str):
            return c
        # ModelGateway.chat 已解析过的 dict:回填成 JSON 文本交给 _parse
        if "phrases" in response:
            return json.dumps(response, ensure_ascii=False)
        return ""

    async def _degrade(self, case_id: str, reason_detail: str) -> None:
        """降级路径:审计 + SSE,主流程不抛。"""
        await self.audit(
            "analyse",
            reason="analyse.parse_failed",
            before="",
            after="",
            case_id=case_id,
            who="analyse",
        )
        await self._emit(
            "analyse.degraded",
            {"case_id": case_id, "reason": reason_detail},
        )
        logger.warning(
            "AnalyseAgent.run 降级: case_id=%s detail=%s", case_id, reason_detail
        )

    async def _record_filter(
        self, case_id: str, before_text: str, why: str
    ) -> None:
        """长度越界 / 非法 section / 纯标点的过滤审计。

        注:AuditLogEntry.before 受 ICD 正则约束,过滤事件**不**有 ICD 编码,
        故 before/after 留空,过滤原因编码在 :data:`reason` 内("analyse.phrase_filtered"),
        详细信息落在 logger.debug(原文不入库)。
        """
        await self.audit(
            "analyse",
            reason="analyse.phrase_filtered",
            before="",
            after="",
            case_id=case_id,
            who="analyse",
        )
        logger.debug(
            "AnalyseAgent.run 过滤短语: case_id=%s before=%s why=%s",
            case_id, before_text[:32], why,
        )


__all__ = ["AnalyseAgent"]
