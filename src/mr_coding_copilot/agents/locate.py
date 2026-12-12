"""locate Agent — 把诊断短语列表定位到国家医保版 ICD 字典条目。

业务含义
--------
locate 是 4-Agent 流水线的第二段,接收 :class:`analyse` Agent 抽出的
诊断短语列表,对每条短语在 ``dict_version_id`` 对应的国家医保版 ICD
字典里查候选 ICD 编码,产出 :class:`CandidateICD` 列表交给下一段
verify 做跨字段规则核验。

降级与不变量
------------
- **模型不可达** :主流程**不**抛,改走 :meth:`DictClient.search` 手工
  substring 检索每个短语;**仍**写审计 ``locate.fallback_used``。
- **JSON 解析失败 / schema 错** :同上走 DictClient.search 降级。
- **ICD 正则强约束** :每条候选 ``icd_code`` 必须严格匹配
  ``^[A-Z]\\d{2}(?:\\.\\d{1,4})?$``,否则丢弃 + 审计
  ``locate.icd_filtered``(不静默)。
- **字典版本不可知** :若 :attr:`dict_client` 拿不到 :class:`DictVersionMeta`,
  直接抛 :class:`RuntimeError`(业务上不应走到这一步——UI 层会先 bootstrap)。
- **状态不被误推** :locate 只产 CandidateICD 列表,**不**写病案首页库,
  也**不**改 AuditLogEntry.before/after(两者须是合法 ICD,本阶段未发生改码)。
- **空短语列表** :不调模型,不调字典,直接返回 ``[]`` + 推
  ``locate.candidates_ready`` ``count=0``。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterable, Union

from ..schemas import CandidateICD, CandidatePhrase, ICD_PATTERN
from ..integrations.dict_client import DictVersionMeta
from .base import BaseAgent

logger = logging.getLogger(__name__)


_LOCATE_SYSTEM_PROMPT = """你是病案首页协同审核工作台的字典定位助手。
给定一组诊断短语和当前国家医保版 ICD 字典版本号,请为每条短语定位
≥ 1 个最可能的 ICD-10-CM 候选编码(必须严格匹配字典条目)。

要求:
1. 只输出能严格匹配字典的 ICD 编码(章节字母 + 2 位数字 + 可选 .1-4 位小数);
2. icd_name 必须与字典条目**逐字一致**(不要复述、不要翻译、不要缩写);
3. confidence 取值 0.0-1.0,基于短语与 icd_name 的字面重合度;
4. 短语与诊断**无关**(纯流程词、入院情况、复查等)→ 不输出候选,跳过;
5. JSON Schema 严格为
   {"matches": [{"phrase": "...", "icd_code": "XNN(.X+)?", "icd_name": "...", "confidence": 0.0-1.0}]};
6. 一条 phrase 可对应多个候选,按 confidence 降序;
7. 只返回 JSON,不要任何额外解释、Markdown 围栏或前后缀。
"""


_ICD_RE = re.compile(ICD_PATTERN)


# 短语的多种接受形态:list[str] / list[CandidatePhrase] / 任意可迭代[str]
PhraseInput = Union[str, CandidatePhrase, Iterable[Union[str, CandidatePhrase]]]


class _LocateParseError(Exception):
    """模型响应无法解析为符合 schema 的 matches 列表。"""


def _coerce_phrase_to_text(p: Union[str, CandidatePhrase]) -> str:
    """把 list 元素统一为字符串短语。"""
    if isinstance(p, CandidatePhrase):
        return p.text
    if isinstance(p, str):
        return p
    raise TypeError(
        f"LocateAgent.run 期望短语元素为 str / CandidatePhrase,实收 {type(p).__name__}"
    )


class LocateAgent(BaseAgent):
    """第二段 Agent:把 :class:`CandidatePhrase` 列表定位到字典候选 ICD。"""

    # ---- 公开入口 ----

    async def run(
        self,
        phrases: PhraseInput,
        dict_version_id: str,
    ) -> list[CandidateICD]:
        """为每条短语定位 ICD 字典候选。

        Args:
            phrases: 诊断短语列表;接受 ``list[str]`` / ``list[CandidatePhrase]`` /
                任意可迭代;空列表直接返回 ``[]``。
            dict_version_id: 字典版本号(发文字号);用于 prompt + DictClient.search。

        Returns:
            :class:`CandidateICD` 列表;``dict_version`` / ``dict_hash_prefix``
            来自 :class:`DictVersionMeta`(若 dict_client 未注入或拿不到 meta,
            抛 :class:`RuntimeError`)。

        Raises:
            TypeError: phrases 不是可迭代 / 元素不是 str|CandidatePhrase。
            RuntimeError: dict_client 未注入 / 找不到 version_id 对应的 DictVersionMeta。
        """
        if self.dict_client is None:
            raise RuntimeError(
                "LocateAgent.run 缺少 dict_client 依赖(spec.md § 4 强制注入)"
            )
        if not isinstance(dict_version_id, str) or not dict_version_id.strip():
            raise RuntimeError(
                f"LocateAgent.run dict_version_id 必填且非空,实收 {dict_version_id!r}"
            )
        dict_version_id = dict_version_id.strip()

        # 1) 短语归一化(list 化 + strip)
        phrase_texts: list[str] = []
        try:
            iterator = iter(phrases)
        except TypeError as exc:
            raise TypeError(
                f"LocateAgent.run 期望可迭代的短语列表,实收 {type(phrases).__name__}"
            ) from exc
        for item in iterator:
            text = _coerce_phrase_to_text(item).strip()
            if text:
                phrase_texts.append(text)

        # 2) 拿字典版本元信息(落过盘的版本必有 sha256_prefix)
        meta = self._lookup_version_meta(dict_version_id)
        if meta is None:
            raise RuntimeError(
                f"LocateAgent.run 找不到 dict_version_id={dict_version_id!r} 的元信息"
            )

        # 3) 空短语 → 不调模型,直接推 SSE 返回空列表
        if not phrase_texts:
            await self._emit(
                "locate.candidates_ready",
                {"dict_version": dict_version_id, "count": 0},
            )
            return []

        # 4) 调模型;不可达 → DictClient.search 降级
        try:
            response = await self.model_gateway.chat(
                self._build_messages(phrase_texts, dict_version_id),
                agent_attribution="locate",
                response_format={"type": "json_object"},
            )
        except Exception as exc:  # noqa: BLE001
            await self._degrade(
                dict_version_id,
                f"model_unavailable: {exc}",
                reason_code="locate.fallback_used",
            )
            return await self._fallback_search(phrase_texts, dict_version_id, meta)

        # 5) 解析响应;非 JSON / schema 错 → 同样降级
        try:
            matches_raw = self._parse_matches_payload(response)
        except _LocateParseError as exc:
            await self._degrade(
                dict_version_id,
                f"parse_failed: {exc}",
                reason_code="locate.fallback_used",
            )
            return await self._fallback_search(phrase_texts, dict_version_id, meta)

        # 6) 过滤 + 校验;非法 icd_code → 丢 + 审计
        candidates: list[CandidateICD] = []
        for item in matches_raw:
            phrase = (item.get("phrase") or "").strip()
            icd_code = (item.get("icd_code") or "").strip()
            icd_name = (item.get("icd_name") or "").strip()
            confidence_raw = item.get("confidence", 0.0)
            if not phrase or not icd_code or not icd_name:
                await self._record_filter(
                    dict_version_id,
                    phrase or "<empty>",
                    icd_code,
                    "missing_field",
                )
                continue
            if not _ICD_RE.match(icd_code):
                await self._record_filter(
                    dict_version_id, phrase, icd_code, "icd_regex_mismatch"
                )
                continue
            try:
                confidence = float(confidence_raw)
            except (TypeError, ValueError):
                await self._record_filter(
                    dict_version_id, phrase, icd_code, "confidence_not_number"
                )
                continue
            if not (0.0 <= confidence <= 1.0):
                await self._record_filter(
                    dict_version_id, phrase, icd_code, "confidence_out_of_range"
                )
                continue
            try:
                cand = CandidateICD(
                    phrase=phrase,
                    icd_code=icd_code,
                    icd_name=icd_name,
                    dict_version=dict_version_id,
                    dict_hash_prefix=meta.sha256_prefix,
                    confidence=confidence,
                )
            except Exception as exc:  # noqa: BLE001
                await self._record_filter(
                    dict_version_id, phrase, icd_code, f"schema: {exc}"
                )
                continue
            candidates.append(cand)

        # 7) 推 SSE 通知前端"候选就绪"
        await self._emit(
            "locate.candidates_ready",
            {"dict_version": dict_version_id, "count": len(candidates)},
        )
        return candidates

    # ---- 内部 helpers ----

    @staticmethod
    def _build_messages(
        phrase_texts: list[str], dict_version_id: str
    ) -> list[dict[str, str]]:
        """拼 system + user 两条消息。"""
        phrases_block = "\n".join(f"- {p}" for p in phrase_texts)
        user_prompt = (
            f"当前国家医保版 ICD 字典版本: {dict_version_id}\n"
            f"诊断短语列表:\n{phrases_block}\n\n"
            "请按要求为每条短语定位候选 ICD 编码,严格匹配字典条目,返回 JSON。"
        )
        return [
            {"role": "system", "content": _LOCATE_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

    @staticmethod
    def _extract_content(response: Any) -> str:
        """从 model_gateway 返回值抽出字符串 content(同 :class:`AnalyseAgent` 兼容)。

        同样兼容 :class:`ModelGateway.chat` 已解析过的 dict(如 ``{"matches":[...]}``)——
        真实模型路径拿到的就是这层,不回填会把正常结果误判为解析失败。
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
        if "matches" in response:
            return json.dumps(response, ensure_ascii=False)
        return ""

    def _parse_matches_payload(self, response: Any) -> list[dict[str, Any]]:
        """从模型响应抽出 matches 列表。

        严格模式:顶层必须是 dict + matches 字段必须是 list;否则抛
        :class:`_LocateParseError` 让外层走 DictClient.search 降级。
        """
        content = self._extract_content(response)
        if not content or not content.strip():
            raise _LocateParseError("模型响应内容为空")
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise _LocateParseError(f"响应非合法 JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise _LocateParseError(
                f"响应顶层不是 dict,实收 {type(payload).__name__}"
            )
        matches = payload.get("matches")
        if not isinstance(matches, list):
            raise _LocateParseError(
                f"响应 matches 字段不是 list,实收 {type(matches).__name__}"
            )
        out: list[dict[str, Any]] = []
        for item in matches:
            if isinstance(item, dict):
                out.append(item)
        return out

    def _lookup_version_meta(self, dict_version_id: str) -> DictVersionMeta | None:
        """在 :attr:`dict_client.list_versions` 里按 version_id 找元信息。"""
        list_versions = getattr(self.dict_client, "list_versions", None)
        if list_versions is None:
            return None
        try:
            versions = list_versions()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "LocateAgent._lookup_version_meta list_versions 失败: err=%s", exc
            )
            return None
        for m in versions:
            if m.version_id == dict_version_id:
                return m
        return None

    async def _fallback_search(
        self,
        phrase_texts: list[str],
        dict_version_id: str,
        meta: DictVersionMeta,
    ) -> list[CandidateICD]:
        """DictClient.search 降级:每条短语 substring 检索,union + 保留最高 confidence。"""
        search = getattr(self.dict_client, "search", None)
        if search is None:
            logger.warning(
                "LocateAgent._fallback_search dict_client 缺 search(): version=%s",
                dict_version_id,
            )
            return []

        best: dict[tuple[str, str], CandidateICD] = {}
        for phrase in phrase_texts:
            try:
                hits = search(phrase, dict_version_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "LocateAgent._fallback_search search 失败: phrase=%s err=%s",
                    phrase, exc,
                )
                continue
            for cand in hits:
                key = (cand.phrase, cand.icd_code)
                if key not in best or cand.confidence > best[key].confidence:
                    best[key] = cand

        out = list(best.values())
        await self._emit(
            "locate.candidates_ready",
            {"dict_version": dict_version_id, "count": len(out)},
        )
        return out

    async def _degrade(
        self, dict_version_id: str, reason_detail: str, *, reason_code: str
    ) -> None:
        """模型不可达 / 解析失败 → 审计 + SSE,主流程不抛。"""
        await self.audit(
            "locate",
            reason=reason_code,
            before="",
            after="",
            case_id="-",
            who="locate",
        )
        await self._emit(
            "locate.degraded",
            {"dict_version": dict_version_id, "reason": reason_detail},
        )
        logger.warning(
            "LocateAgent.run 降级: dict_version=%s detail=%s",
            dict_version_id, reason_detail,
        )

    async def _record_filter(
        self,
        dict_version_id: str,
        phrase: str,
        icd_code: str,
        why: str,
    ) -> None:
        """ICD 正则不通过 / schema 错的过滤审计。"""
        await self.audit(
            "locate",
            reason="locate.icd_filtered",
            before="",
            after="",
            case_id="-",
            who="locate",
        )
        logger.debug(
            "LocateAgent.run 过滤候选: dict_version=%s phrase=%s icd=%s why=%s",
            dict_version_id, phrase[:32], icd_code, why,
        )


__all__ = ["LocateAgent"]
