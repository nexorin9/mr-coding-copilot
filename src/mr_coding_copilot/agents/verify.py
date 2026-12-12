"""verify Agent — 跨字段规则核验,产出 VerificationIssue 列表。

业务含义
--------
verify 是 4-Agent 流水线的第三段,接收 :class:`analyse` 的诊断短语列表
(经 :class:`locate` 落码为 :class:`CandidateICD`)+ 4 段 :class:`CaseNote`
+ 草稿态 :class:`MRPage`,逐条跑 5 条跨字段规则,产出
:class:`VerificationIssue` 交给第 4 栏 + 编码员在 assign 阶段裁定。

5 条规则(与 spec.md / task.json 对齐)
----------------------------------------
1. ``primary_unique`` — primary_dx 必须**有且唯一**;在 candidates 中
   primary_dx 出现 > 1 次 → error。
2. ``primary_op_unique`` — primary_op 必须**有且唯一**;在 candidates
   中 primary_op 出现 > 1 次 → error。
3. ``op_dx_consistency`` — primary_op 的领域必须在 primary_dx 的
   ICD 章节内(派生自 ICD 编码首字母 A-Z);不匹配 → error。
4. ``injury_code`` — 损伤中毒外部原因码仅在 case_note.exam_findings
   含「外伤/中毒/损伤」关键词时使用,否则 warning。
5. ``path_dx`` — 病理诊断码仅在 primary_dx 章节属于 C00-D49
   (肿瘤章节)时使用,否则 warning。

不变量
------
- **降级友好**:verify 不调模型,无 dict_client 依赖,主流程**不**抛,
  规则命中即追加 issue,全部规则都未命中 → 返回空列表。
- **审计与回放**:每次 run 走完即 audit 一条 ``verify.run_done`` 留痕,
  命中 error/warning 的规则编号落在 reason 内(便于病案室主任周报
  按规则分组统计)。
- **状态不被误推**:verify 只读 CaseNote + candidates + (可选草稿
  MRPage),**不**改码、**不**发 HTTP、**不**写病案首页库。
- **派生章节**:本地 ``_icd_chapter_letter`` 函数按 ICD-10-CM
  章节字母 A-Z 派生章节(测试可独立验证,字典不需带 chapter 字段)。
"""

from __future__ import annotations

import logging
from typing import Iterable

from ..schemas import (
    CandidateICD,
    CaseNote,
    MRPage,
    VerificationIssue,
    VerificationRuleId,
    VerificationSeverity,
)
from .base import BaseAgent

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 5 条规则的 rule_id 常量(便于测试 + 报告分组)
# ---------------------------------------------------------------------------
RULE_PRIMARY_UNIQUE: VerificationRuleId = "primary_unique"
RULE_PRIMARY_OP_UNIQUE: VerificationRuleId = "primary_op_unique"
RULE_OP_DX_CONSISTENCY: VerificationRuleId = "op_dx_consistency"
RULE_INJURY_CODE: VerificationRuleId = "injury_code"
RULE_PATH_DX: VerificationRuleId = "path_dx"


# ---------------------------------------------------------------------------
# ICD-10-CM 章节字母 → 章节中文名(派生用,无外部依赖)
# ---------------------------------------------------------------------------
# 字典 fixture 当前**不带** chapter 字段(只存 icd_code + icd_name);
# verify 规则 ③ 要求 "主要操作必须在主要诊断 ICD 章节内" ——
# 我们按 ICD-10-CM 章节字母 A-Z 派生章节,逻辑上等价于字典 chapter 字段
# 的本地化(医保版与 ICD-10-CM 章节划分一致,字母段稳定)。
_ICD_CHAPTER_NAMES: dict[str, str] = {
    "A": "传染病和寄生虫病",
    "B": "传染病和寄生虫病",
    "C": "肿瘤",
    "D": "肿瘤",
    "E": "内分泌、营养和代谢疾病",
    "F": "精神和行为障碍",
    "G": "神经系统疾病",
    "H": "眼和附器疾病 / 耳和乳突疾病",
    "I": "循环系统疾病",
    "J": "呼吸系统疾病",
    "K": "消化系统疾病",
    "L": "皮肤和皮下组织疾病",
    "M": "肌肉骨骼系统和结缔组织疾病",
    "N": "泌尿生殖系统疾病",
    "O": "妊娠、分娩和产褥期",
    "P": "起源于围产期的某些情况",
    "Q": "先天性畸形、变形和染色体异常",
    "R": "症状、体征和临床与实验室异常所见",
    "S": "损伤、中毒和外因",
    "T": "损伤、中毒和外因",
    "V": "外因导致的疾病和死亡",
    "Y": "外因导致的疾病和死亡",
    "Z": "影响健康状态和与保健机构接触的因素",
}

# 主要操作 ICD-9-CM-3 的两位数字大类(0-99)→ 所属"ICD-10-CM 章节"。
# 来源:ICD-9-CM-3 卷一操作分类目录,主要大类与 ICD-10 章节的大致对应
# (用作 verify 规则 ③ 的合理性启发,**不**作权威医学规则)。
_OP_BIGROUP_TO_CHAPTER_LETTER: dict[str, str] = {
    "00": "0",  # 非解剖部位类操作(影像/治疗/介入) — 用 sentinel,见 _op_letter_for_op
    # 01-05 神经系统
    "01": "G", "02": "G", "03": "G", "04": "G", "05": "G",
    # 06-07 内分泌系统
    "06": "E", "07": "E",
    # 08-16 眼
    "08": "H", "09": "H", "10": "H", "11": "H", "12": "H",
    "13": "H", "14": "H", "15": "H", "16": "H",
    # 18-20 耳
    "18": "H", "19": "H", "20": "H",
    # 21-29 鼻、口、咽
    "21": "J", "22": "J", "23": "J", "24": "J", "25": "J",
    "26": "J", "27": "J", "28": "J", "29": "J",
    # 30-34 呼吸系统
    "30": "J", "31": "J", "32": "J", "33": "J", "34": "J",
    # 35-39 心血管系统
    "35": "I", "36": "I", "37": "I", "38": "I", "39": "I",
    # 40-41 血液和淋巴系统
    "40": "C", "41": "C",
    # 42-54 消化系统
    "42": "K", "43": "K", "44": "K", "45": "K", "46": "K",
    "47": "K", "48": "K", "49": "K", "50": "K", "51": "K",
    "52": "K", "53": "K", "54": "K",
    # 55-59 泌尿系统
    "55": "N", "56": "N", "57": "N", "58": "N", "59": "N",
    # 60-64 男性生殖
    "60": "N", "61": "N", "62": "N", "63": "N", "64": "N",
    # 65-71 女性生殖
    "65": "N", "66": "N", "67": "N", "68": "N", "69": "N",
    "70": "N", "71": "N",
    # 72-75 产科操作
    "72": "O", "73": "O", "74": "O", "75": "O",
    # 76-84 肌肉骨骼
    "76": "M", "77": "M", "78": "M", "79": "M", "80": "M",
    "81": "M", "82": "M", "83": "M", "84": "M",
    # 85-86 皮肤 / 皮下组织
    "85": "L", "86": "L",
    # 87-99 影像 / 治疗 / 其他
    "87": "0", "88": "0", "89": "0",
    "90": "0", "91": "0", "92": "0", "93": "0", "94": "0",
    "95": "0", "96": "0", "97": "0", "98": "0", "99": "0",
}

# 损伤中毒外部原因码 V/W/X/Y 章节标识(用于规则 ④ 解析)
_INJURY_LETTERS: frozenset[str] = frozenset({"V", "W", "X", "Y"})

# 肿瘤 ICD 章节范围 C00-D48(病理诊断归属);D48 后属于 D49(未定行为肿瘤)
# 与 ICD-10-CM 一致;任务规约写为 C00-D49,故采用 D49 截止。
_TUMOR_LETTERS: frozenset[str] = frozenset({"C", "D"})


def _icd_chapter_letter(icd_code: str) -> str | None:
    """从 ICD 编码提取章节字母(A-Z),空 / 非字母返回 None。"""
    if not icd_code:
        return None
    ch = icd_code[0].upper()
    if "A" <= ch <= "Z":
        return ch
    return None


def _icd_chapter_name(icd_code: str) -> str:
    """章节字母 → 中文章节名(派生用,无外部依赖)。"""
    letter = _icd_chapter_letter(icd_code)
    if letter is None:
        return "未知章节"
    return _ICD_CHAPTER_NAMES.get(letter, "未知章节")


def _op_letter_for_op(op_code: str) -> str:
    """主要操作 ICD-9-CM-3 → 对应 ICD-10-CM 章节字母。

    返回:
    - 章节字母(``"A"-"Z"``):表示与某 ICD 章节对齐
    - ``"0"``:表示非解剖部位类(影像/治疗/介入),不对齐任何特定 ICD 章节
    - ``"?"``:表示无法解析
    """
    if not op_code or len(op_code) < 2:
        return "?"
    prefix = op_code[:2]
    if not prefix.isdigit():
        return "?"
    return _OP_BIGROUP_TO_CHAPTER_LETTER.get(prefix, "?")


def _is_tumor_chapter(icd_code: str) -> bool:
    """判断 ICD 编码是否落在肿瘤章节 C00-D49(用于规则 ⑤)。"""
    if not icd_code or len(icd_code) < 3:
        return False
    letter = icd_code[0].upper()
    if letter == "C":
        return True
    if letter == "D":
        # D 章节里 D00-D48 属于肿瘤,D50 起属于血液/免疫(非肿瘤);
        # 任务规约写为 C00-D49,采用 D49 截止 = D00-D49。
        try:
            two_digit = int(icd_code[1:3])
        except ValueError:
            return False
        return two_digit <= 49
    return False


def _is_injury_related(text: str) -> bool:
    """case_note.exam_findings / 任何含「外伤/中毒/损伤」关键词。"""
    if not text:
        return False
    return any(kw in text for kw in ("外伤", "中毒", "损伤"))


class VerifyAgent(BaseAgent):
    """第三段 Agent:跑 5 条跨字段规则,产出 :class:`VerificationIssue` 列表。"""

    # ---- 公开入口 ----

    async def run(
        self,
        case_note: CaseNote,
        candidates: Iterable[CandidateICD],
        draft: MRPage | None = None,
    ) -> list[VerificationIssue]:
        """跑 5 条规则,返回 :class:`VerificationIssue` 列表(可能为空)。

        Args:
            case_note: 4 段 :class:`CaseNote`,用于规则 ④(exam_findings
                关键词匹配)。
            candidates: locate Agent 产出的 ICD 候选列表(每条
                :class:`CandidateICD` 自身带 phrase/icd_code/icd_name/
                confidence);用于规则 ①② primary_dx / primary_op 计数
                + 规则 ③ 章节对照。
            draft: 可选草稿 :class:`MRPage`(编码员在 UI 第 4 栏敲定
                之前的暂存态);若为 None 时,规则 ①②③基于 candidates
                反推主诊断 / 主操作,规则 ④⑤ 仍可基于 case_note 跑。

        Returns:
            0-N 条 :class:`VerificationIssue`,按规则编号顺序追加。
            全部规则未命中时返回 ``[]``。
        """
        if not isinstance(case_note, CaseNote):
            raise TypeError(
                f"VerifyAgent.run 期望 CaseNote,实收 {type(case_note).__name__}"
            )
        try:
            cand_list: list[CandidateICD] = list(candidates)
        except TypeError as exc:
            raise TypeError(
                f"VerifyAgent.run candidates 不可迭代: {exc}"
            ) from exc

        issues: list[VerificationIssue] = []

        # ---- 推导主诊断 / 主操作(优先用 draft,否则用 candidates) ----
        primary_dx, primary_op = self._resolve_primary_dx_op(cand_list, draft)

        # ---- 规则 ① primary_dx 唯一性 ----
        primary_dx_count = sum(
            1 for c in cand_list if c.icd_code == primary_dx
        ) if primary_dx else 0
        if primary_dx_count > 1:
            issues.append(
                VerificationIssue(
                    case_id=case_note.case_id,
                    rule_id=RULE_PRIMARY_UNIQUE,
                    severity="error",
                    message=(
                        f"主要诊断 {primary_dx} 在候选中出现 {primary_dx_count} 次,"
                        f"病案首页要求主要诊断有且唯一"
                    ),
                    suggestion=(
                        "在第 4 栏中只保留一条 primary_dx;多余的相同编码"
                        "移到 other_dx 或删去重复候选"
                    ),
                )
            )

        # ---- 规则 ② primary_op 唯一性 ----
        primary_op_count = sum(
            1 for c in cand_list if c.icd_code == primary_op
        ) if primary_op else 0
        if primary_op_count > 1:
            issues.append(
                VerificationIssue(
                    case_id=case_note.case_id,
                    rule_id=RULE_PRIMARY_OP_UNIQUE,
                    severity="error",
                    message=(
                        f"主要操作 {primary_op} 在候选中出现 {primary_op_count} 次,"
                        f"病案首页要求主要操作有且唯一"
                    ),
                    suggestion=(
                        "在第 4 栏中只保留一条 primary_op;多余的相同编码"
                        "移到 other_op 或删去重复候选"
                    ),
                )
            )

        # ---- 规则 ③ op_dx_consistency ----
        if primary_dx and primary_op:
            dx_letter = _icd_chapter_letter(primary_dx)
            op_letter = _op_letter_for_op(primary_op)
            if dx_letter and op_letter not in ("0", "?") and op_letter != dx_letter:
                issues.append(
                    VerificationIssue(
                        case_id=case_note.case_id,
                        rule_id=RULE_OP_DX_CONSISTENCY,
                        severity="error",
                        message=(
                            f"主要操作 {primary_op}({_icd_chapter_name('X'+op_letter)})"
                            f"与主要诊断 {primary_dx}({_icd_chapter_name(primary_dx)})"
                            f"章节不一致"
                        ),
                        suggestion=(
                            "核对病案首页录入:主要操作通常与主要诊断同一系统;"
                            "若编码确实跨系统,需在第 4 栏附人工说明"
                        ),
                    )
                )

        # ---- 规则 ④ injury_code ----
        if draft is not None and draft.injury_code:
            injury_letter = _icd_chapter_letter(draft.injury_code)
            if injury_letter and injury_letter in _INJURY_LETTERS:
                if not _is_injury_related(case_note.exam_findings):
                    issues.append(
                        VerificationIssue(
                            case_id=case_note.case_id,
                            rule_id=RULE_INJURY_CODE,
                            severity="warning",
                            message=(
                                f"损伤中毒外部原因码 {draft.injury_code} 已录入,"
                                f"但检查所见段未出现「外伤/中毒/损伤」关键词"
                            ),
                            suggestion=(
                                "若病例确属外因导致,请在病程记录 / 检查所见中"
                                "补充外伤或中毒的描述;若非外因导致,请删除该码"
                            ),
                        )
                    )

        # ---- 规则 ⑤ path_dx ----
        if draft is not None and draft.path_dx and primary_dx:
            if not _is_tumor_chapter(primary_dx):
                issues.append(
                    VerificationIssue(
                        case_id=case_note.case_id,
                        rule_id=RULE_PATH_DX,
                        severity="warning",
                        message=(
                            f"病理诊断码 {draft.path_dx} 已录入,但主要诊断"
                            f" {primary_dx} 不属于肿瘤章节(C00-D49)"
                        ),
                        suggestion=(
                            "病理诊断码通常对应肿瘤 / 病理证实的肿瘤样病变;"
                            "若非肿瘤病例,删除该码或重新核对主要诊断"
                        ),
                    )
                )

        # ---- 审计 + SSE ----
        await self.audit(
            "verify",
            reason="verify.run_done",
            before="",
            after="",
            case_id=case_note.case_id,
            who="verify",
        )
        await self._emit(
            "verify.issues_ready",
            {
                "case_id": case_note.case_id,
                "count": len(issues),
                "error_count": sum(1 for i in issues if i.severity == "error"),
                "warning_count": sum(1 for i in issues if i.severity == "warning"),
                "rule_ids": [i.rule_id for i in issues],
            },
        )
        return issues

    # ---- 内部 helpers ----

    @staticmethod
    def _resolve_primary_dx_op(
        candidates: list[CandidateICD],
        draft: MRPage | None,
    ) -> tuple[str, str]:
        """决定主诊断 / 主操作(优先用 draft,否则 candidates[0])。"""
        if draft is not None:
            return (draft.primary_dx or "", draft.primary_op or "")
        if candidates:
            return (candidates[0].icd_code, "")
        return ("", "")


__all__ = [
    "VerifyAgent",
    "RULE_PRIMARY_UNIQUE",
    "RULE_PRIMARY_OP_UNIQUE",
    "RULE_OP_DX_CONSISTENCY",
    "RULE_INJURY_CODE",
    "RULE_PATH_DX",
    "_icd_chapter_letter",
    "_icd_chapter_name",
    "_op_letter_for_op",
    "_is_tumor_chapter",
    "_is_injury_related",
]
