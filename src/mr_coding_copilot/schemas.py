"""Pydantic v2 schemas for the 病案首页协同审核工作台.

This module defines the core data models used across the application:

* ``ICDCodeStr`` — a Pydantic-compatible string type that enforces the
  ICD-10-CM regular expression ``^[A-Z]\d{2}(?:\.\d{1,4})?$``.
* ``CaseNote`` — the four-section discharge text fetched from HIS.
* ``CandidateICD`` — a single ICD candidate produced by ``locate`` agent.
* ``AuditLogEntry`` — append-only audit row (who/when/before/after/...).
* ``MRPage`` — the 24-field 病案首页 payload written to the MR page DB.
* ``SubmitResult`` — outcome of a successful MR page DB POST submission.
* ``WeeklyReportRow`` — one row of the Monday weekly report.
* ``CandidatePhrase`` — a candidate diagnostic phrase produced by
  ``analyse`` agent.

The schemas intentionally have **no** patient-name / ID-card / phone
fields. The product's single hard-red-line is that no personally
identifiable detail is ever persisted or transmitted by this module.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

# ---------------------------------------------------------------------------
# ICD-10-CM regex (strict)
# ---------------------------------------------------------------------------
# Chapter letter (A-Z, excluding the lowercase), two digits, optional
# 1-to-4 decimal digits. Examples that pass: ``E11.9``, ``I10``,
# ``J18.901``, ``C50.401``. Examples that fail: ``123``, ``abc``,
# ``E1.2.3``, ``I@10``.
ICD_PATTERN: str = r"^[A-Z]\d{2}(?:\.\d{1,4})?$"
_ICD_RE = re.compile(ICD_PATTERN)

# Minimum / maximum lengths enforced for diagnostic phrases.
MIN_PHRASE_LEN: int = 8
MAX_PHRASE_LEN: int = 32


def _coerce_utc_now() -> datetime:
    """Return the current UTC time as a timezone-aware ``datetime``.

    All audit / submission timestamps in this project are stored in UTC and
    rendered as ISO 8601 strings. Using a single helper makes the choice
    explicit and easy to override in tests via ``monkeypatch``.
    """
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Section enum shared by CaseNote and CandidatePhrase
# ---------------------------------------------------------------------------
class NoteSection(str, Enum):
    """Source section a phrase or piece of text came from."""

    DISCHARGE_SUMMARY = "discharge_summary"
    PROGRESS_NOTE = "progress_note"
    SURGERY_NOTE = "surgery_note"
    EXAM_FINDINGS = "exam_findings"


# 别名:部分调用方习惯用更通用的 "SectionKind";语义与 NoteSection 一致
SectionKind = NoteSection


# ---------------------------------------------------------------------------
# 字典版本元信息（落盘文件名前缀 + UI 第 2 栏顶部展示）
# ---------------------------------------------------------------------------
class DictVersionMeta(BaseModel):
    """一个已落盘字典版本的元信息三元组。

    UI 第 2 栏顶部展示「版本号 + 哈希前 8 位 + 抓取时间」三件套。

    注意:此类从 :mod:`mr_coding_copilot.integrations.dict_client` 迁到本模块,
    作为 :class:`DictClient` 的返回/落盘数据模型;`dict_client` 仍 re-export
    同一个类,保持下游 import 兼容。
    """

    model_config = ConfigDict(extra="forbid")

    version_id: str = Field(min_length=1, max_length=64, description="发文字号 / 字典版本号")
    sha256_prefix: str = Field(pattern=r"^[0-9a-f]{8}$", description="sha256 前 8 位 hex")
    fetched_at: datetime = Field(description="落盘时间（UTC）")
    entry_count: int = Field(ge=0, description="字典条数（ICD 数）")
    source_url: Optional[str] = Field(default=None, description="实际下载 URL；fixture 时为 None")


# ---------------------------------------------------------------------------
# Strongly-typed ICD code string
# ---------------------------------------------------------------------------
# Use Annotated + field_validator in MRPage / CandidateICD; we don't need
# a custom class because Pydantic v2 honours the regex on the field.
ICDCodeStr = Annotated[
    str,
    StringConstraints(
        pattern=ICD_PATTERN,
        strip_whitespace=True,
        min_length=3,
        max_length=8,
    ),
]


# ---------------------------------------------------------------------------
# CaseNote (HIS-side)
# ---------------------------------------------------------------------------
class CaseNote(BaseModel):
    """Four-section discharge text fetched from HIS.

    Only the four required text segments plus the case identifier and
    fetch timestamp are kept. There is no patient-name field here.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    case_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    discharge_summary: str = Field(default="", description="出院小结")
    progress_note: str = Field(default="", description="病程记录")
    surgery_note: str = Field(default="", description="手术记录")
    exam_findings: str = Field(default="", description="检查所见")
    fetched_at: datetime = Field(
        default_factory=_coerce_utc_now,
        description="从 HIS 抓取该 4 段文本的时间 (UTC)",
    )

    @field_validator("discharge_summary", "progress_note", "surgery_note", "exam_findings")
    @classmethod
    def _normalize_text(cls, v: str) -> str:
        # Collapse stray CRLF / NBSP and trim. We do not truncate — long
        # notes are allowed and tested for boundary conditions.
        if v is None:
            return ""
        return re.sub(r"[ ]+", " ", v).strip()

    def phrase_source(self, section: NoteSection) -> str:
        """Return the text for a given section."""
        return {
            NoteSection.DISCHARGE_SUMMARY: self.discharge_summary,
            NoteSection.PROGRESS_NOTE: self.progress_note,
            NoteSection.SURGERY_NOTE: self.surgery_note,
            NoteSection.EXAM_FINDINGS: self.exam_findings,
        }[section]


# ---------------------------------------------------------------------------
# CandidateICD (locate agent output)
# ---------------------------------------------------------------------------
class CandidateICD(BaseModel):
    """A single ICD-10-CM candidate produced by ``locate`` agent."""

    model_config = ConfigDict(extra="forbid")

    phrase: Annotated[str, StringConstraints(min_length=MIN_PHRASE_LEN, max_length=MAX_PHRASE_LEN)]
    icd_code: ICDCodeStr
    icd_name: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    dict_version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    dict_hash_prefix: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{8}$")]
    confidence: float = Field(ge=0.0, le=1.0)


# ---------------------------------------------------------------------------
# AuditLogEntry
# ---------------------------------------------------------------------------
# Agent attribution is restricted to the four product agents plus ``manual``,
# matching the spec.md agent roster.
AgentAttribution = Literal["analyse", "locate", "verify", "assign", "manual"]


class AuditLogEntry(BaseModel):
    """Append-only audit row. ``who`` and ``reason`` are mandatory."""

    model_config = ConfigDict(extra="forbid")

    case_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    who: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    when: datetime = Field(default_factory=_coerce_utc_now)
    before: str = Field(default="", description="改码前 ICD（空表示新增）")
    after: str = Field(default="", description="改码后 ICD（空表示删除）")
    reason: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    agent_attribution: AgentAttribution

    @model_validator(mode="after")
    def _check_icd_shape(self) -> "AuditLogEntry":
        # ``before`` and ``after`` may be empty (add / delete), otherwise
        # they must conform to the ICD pattern.
        for name in ("before", "after"):
            v = getattr(self, name)
            if v == "":
                continue
            if not _ICD_RE.match(v):
                raise ValueError(
                    f"AuditLogEntry.{name}={v!r} must match {ICD_PATTERN!r} or be empty"
                )
        return self


# ---------------------------------------------------------------------------
# MRPage — 24-field payload written to the MR page DB
# ---------------------------------------------------------------------------
class MRPage(BaseModel):
    """病案首页 24 字段强约束.

    The list of fields mirrors the spec; the PII guard is enforced by
    having **no** patient-name / id-card / phone fields.
    """

    model_config = ConfigDict(extra="forbid")

    # Required identifiers / dict binding
    case_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    dict_version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    dict_hash_prefix: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{8}$")]

    # Diagnoses
    primary_dx: ICDCodeStr
    other_dx: list[ICDCodeStr] = Field(default_factory=list, max_length=20)

    # Operations
    primary_op: str = Field(default="", description="主要手术 ICD-9-CM-3 编码（可空）")
    other_op: list[str] = Field(default_factory=list, max_length=20)

    # Admission & discharge
    admitted_condition: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    discharge_mode: Annotated[str, StringConstraints(min_length=1, max_length=32)]

    # External-cause / pathology
    injury_code: str = Field(default="")
    path_dx: str = Field(default="")
    autopsy_flag: bool = Field(default=False)

    # Critical-care metrics
    rescue_count: int = Field(default=0, ge=0, le=99)
    ventilator_hours: int = Field(default=0, ge=0, le=9999)

    # Audit / work attribution
    is_primary_unique: bool = Field(default=True)
    coder_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    coded_at: datetime = Field(default_factory=_coerce_utc_now)

    @field_validator("primary_op", "injury_code", "path_dx")
    @classmethod
    def _strip_optional(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _check_op_format(self) -> "MRPage":
        # Operations follow ICD-9-CM-3: 2 digits . up-to-3 digits, e.g.
        # ``00.66`` or empty when none. We accept either an empty value or
        # a string matching ``^\d{2}\.\d{1,3}$``.
        op_re = re.compile(r"^\d{2}\.\d{1,3}$")
        for name, val in (("primary_op", self.primary_op),):
            if val and not op_re.match(val):
                raise ValueError(
                    f"MRPage.{name}={val!r} must match ^\\d{{2}}\\.\\d{{1,3}}$ or be empty"
                )
        for i, op in enumerate(self.other_op):
            if op and not op_re.match(op):
                raise ValueError(
                    f"MRPage.other_op[{i}]={op!r} must match ^\\d{{2}}\\.\\d{{1,3}}$ or be empty"
                )
        if len(self.other_dx) > 20:
            raise ValueError("MRPage.other_dx exceeds 20 entries")
        if len(self.other_op) > 20:
            raise ValueError("MRPage.other_op exceeds 20 entries")
        return self


# ---------------------------------------------------------------------------
# SubmitResult (病案首页库 POST 落库回执)
# ---------------------------------------------------------------------------
class SubmitResult(BaseModel):
    """病案首页库 POST 提交成功后的回执。

    由 :class:`mr_coding_copilot.integrations.mr_page_client.MrPageClient`
    解析服务端 2xx 响应得到。``case_id`` + ``dict_version`` 联合唯一，
    客户端缓存以避免重复 POST 触发服务端副作用。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    case_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    dict_version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    submitted_at: datetime = Field(
        default_factory=_coerce_utc_now,
        description="POST 落库成功时间 (UTC)",
    )
    http_status: Annotated[int, Field(ge=200, le=299)]
    server_msg: str = Field(default="", description="服务端回执 msg（脱敏后）")


# ---------------------------------------------------------------------------
# WeeklyReportRow (病案室主任周一例会)
# ---------------------------------------------------------------------------
class WeeklyReportRow(BaseModel):
    """One row of the weekly change report."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    case_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    coder_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    primary_dx_old: str = Field(default="")
    primary_dx_new: str = Field(default="")
    changed: bool
    dict_version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    when: datetime

    @field_validator("primary_dx_old", "primary_dx_new")
    @classmethod
    def _icd_or_empty(cls, v: str) -> str:
        if v == "":
            return v
        if not _ICD_RE.match(v):
            raise ValueError(
                f"WeeklyReportRow ICD value {v!r} must match {ICD_PATTERN!r} or be empty"
            )
        return v

    @model_validator(mode="after")
    def _check_changed_consistency(self) -> "WeeklyReportRow":
        # ``changed`` must equal ``primary_dx_old != primary_dx_new``.
        expected = self.primary_dx_old != self.primary_dx_new
        if expected != self.changed:
            raise ValueError(
                "WeeklyReportRow.changed must equal (primary_dx_old != primary_dx_new)"
            )
        return self


# ---------------------------------------------------------------------------
# CandidatePhrase (analyse agent output)
# ---------------------------------------------------------------------------
class CandidatePhrase(BaseModel):
    """A candidate diagnostic phrase extracted by the ``analyse`` agent."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: Annotated[str, StringConstraints(min_length=MIN_PHRASE_LEN, max_length=MAX_PHRASE_LEN)]
    section: NoteSection

    @field_validator("text")
    @classmethod
    def _no_pure_punctuation(cls, v: str) -> str:
        # The phrase must contain at least one CJK character or one letter;
        # pure punctuation or pure digits are rejected to keep phrases
        # meaningful downstream.
        if not re.search(r"[一-鿿A-Za-z]", v):
            raise ValueError(
                f"CandidatePhrase.text must contain at least one CJK or "
                f"ASCII letter, got {v!r}"
            )
        return v


# ---------------------------------------------------------------------------
# VerificationIssue (verify agent output)
# ---------------------------------------------------------------------------
# A single cross-field rule violation surfaced by the ``verify`` agent.
# ``rule_id`` is the 5-rule roster from the spec: ``primary_unique`` /
# ``primary_op_unique`` / ``op_dx_consistency`` / ``injury_code`` /
# ``path_dx``. ``severity`` is one of ``error`` / ``warning`` / ``info``:
# error stops the assign step, warning requires coder acknowledgement,
# info is purely advisory.
VerificationRuleId = Literal[
    "primary_unique",
    "primary_op_unique",
    "op_dx_consistency",
    "injury_code",
    "path_dx",
]

VerificationSeverity = Literal["error", "warning", "info"]


class VerificationIssue(BaseModel):
    """一条 verify Agent 输出的跨字段规则问题。

    Pydantic 强约束: ``rule_id`` 限定 5 条规则之一, ``severity`` 限定
    error/warning/info, ``message`` / ``suggestion`` 必填非空, 便于 UI
    在第 3 栏核验问题清单上直接渲染给编码员 / 病案室主任。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    case_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    rule_id: VerificationRuleId
    severity: VerificationSeverity
    message: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    suggestion: Annotated[str, StringConstraints(min_length=1, max_length=512)]


__all__ = [
    "ICD_PATTERN",
    "MIN_PHRASE_LEN",
    "MAX_PHRASE_LEN",
    "NoteSection",
    "SectionKind",
    "DictVersionMeta",
    "ICDCodeStr",
    "CaseNote",
    "CandidateICD",
    "AuditLogEntry",
    "MRPage",
    "SubmitResult",
    "WeeklyReportRow",
    "CandidatePhrase",
    "AgentAttribution",
    "VerificationRuleId",
    "VerificationSeverity",
    "VerificationIssue",
]