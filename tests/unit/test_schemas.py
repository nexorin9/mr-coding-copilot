"""Unit tests for ``mr_coding_copilot.schemas``.

These tests cover ICD regex behaviour, MRPage 24-field validation,
AuditLog who/reason constraints, CandidatePhrase length filtering and
WeeklyReportRow boolean consistency.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mr_coding_copilot.schemas import (
    AgentAttribution,  # noqa: F401 — re-exported for tests
    AuditLogEntry,
    CandidateICD,
    CandidatePhrase,
    CaseNote,
    MRPage,
    NoteSection,
    WeeklyReportRow,
)


# ---------------------------------------------------------------------------
# ICD-10-CM regex coverage
# ---------------------------------------------------------------------------
VALID_ICD_SAMPLES = [
    "E11.9",
    "I10",
    "J18.9",
    "J18.901",  # 3 decimals
    "C50.401",
    "Z00.0",
    "A01.0",
    "K35.80",
    "M54.5",
    "S72.001",
]

INVALID_ICD_SAMPLES = [
    "123",          # pure digits
    "abc",          # pure letters, no leading chapter
    "E1.2.3",       # too many decimal groups
    "",             # empty
    "I@10",         # special character
    "e11.9",        # lowercase chapter letter
    "I1",           # too short (1 digit)
    "I 10",         # whitespace inside
]


class TestICDCodeStr:
    @pytest.mark.parametrize("code", VALID_ICD_SAMPLES)
    def test_valid_10_examples(self, code: str) -> None:
        # Use CandidateICD as the most direct carrier of the regex.
        c = CandidateICD(
            phrase="心功能不全二例观察",
            icd_code=code,
            icd_name="测试诊断",
            dict_version="v2026",
            dict_hash_prefix="12345678",
            confidence=0.5,
        )
        assert c.icd_code == code.strip()

    @pytest.mark.parametrize("code", INVALID_ICD_SAMPLES)
    def test_invalid_5_examples(self, code: str) -> None:
        with pytest.raises(ValidationError):
            CandidateICD(
                phrase="心功能不全二例观察",
                icd_code=code,
                icd_name="测试诊断",
                dict_version="v2026",
                dict_hash_prefix="12345678",
                confidence=0.5,
            )


# ---------------------------------------------------------------------------
# MRPage 24-field validation
# ---------------------------------------------------------------------------
def _sample_mrpage_kwargs() -> dict:
    return dict(
        case_id="C001",
        dict_version="v2026",
        dict_hash_prefix="12345678",
        primary_dx="I10",
        other_dx=["E11.9"],
        primary_op="00.66",
        other_op=["88.50"],
        admitted_condition="高血压性心脏病",
        discharge_mode="治愈",
        injury_code="",
        path_dx="",
        autopsy_flag=False,
        rescue_count=0,
        ventilator_hours=0,
        is_primary_unique=True,
        coder_id="coder_001",
    )


class TestMRPage:
    def test_valid_24_fields_roundtrip(self) -> None:
        page = MRPage(**_sample_mrpage_kwargs())
        dumped = page.model_dump()
        restored = MRPage.model_validate(dumped)
        assert restored == page

    def test_missing_primary_dx_raises_422(self) -> None:
        kwargs = _sample_mrpage_kwargs()
        kwargs["primary_dx"] = ""
        with pytest.raises(ValidationError):
            MRPage(**kwargs)

    def test_missing_dict_version_raises_422(self) -> None:
        kwargs = _sample_mrpage_kwargs()
        kwargs["dict_version"] = ""
        with pytest.raises(ValidationError):
            MRPage(**kwargs)

    def test_missing_dict_hash_prefix_raises_422(self) -> None:
        kwargs = _sample_mrpage_kwargs()
        kwargs["dict_hash_prefix"] = "badhash"
        with pytest.raises(ValidationError):
            MRPage(**kwargs)

    def test_patient_fields_not_in_schema(self) -> None:
        # Hard red-line: no PII fields are exposed.
        fields = set(MRPage.model_fields.keys())
        for forbidden in ("patient_name", "id_card", "phone", "姓名", "身份证", "电话"):
            assert forbidden not in fields, (
                f"MRPage must not expose {forbidden!r}; schema fields={fields}"
            )

    def test_other_dx_too_many_raises(self) -> None:
        kwargs = _sample_mrpage_kwargs()
        kwargs["other_dx"] = [f"I{i:02d}" for i in range(21)]
        with pytest.raises(ValidationError):
            MRPage(**kwargs)

    def test_invalid_primary_op_format_raises(self) -> None:
        kwargs = _sample_mrpage_kwargs()
        kwargs["primary_op"] = "ABC"
        with pytest.raises(ValidationError):
            MRPage(**kwargs)


# ---------------------------------------------------------------------------
# AuditLog who/reason required
# ---------------------------------------------------------------------------
class TestAuditLog:
    def test_who_required(self) -> None:
        with pytest.raises(ValidationError):
            AuditLogEntry(
                case_id="C001",
                who="",
                before="I10",
                after="I11",
                reason="调整诊断",
                agent_attribution="manual",
            )

    def test_reason_required(self) -> None:
        with pytest.raises(ValidationError):
            AuditLogEntry(
                case_id="C001",
                who="coder_001",
                before="I10",
                after="I11",
                reason="",
                agent_attribution="manual",
            )

    def test_before_after_icd_pattern(self) -> None:
        with pytest.raises(ValidationError):
            AuditLogEntry(
                case_id="C001",
                who="coder_001",
                before="bad-code",
                after="I11",
                reason="调整",
                agent_attribution="manual",
            )

    def test_before_after_empty_allowed(self) -> None:
        entry = AuditLogEntry(
            case_id="C001",
            who="coder_001",
            before="",
            after="I11",
            reason="新增诊断",
            agent_attribution="manual",
        )
        assert entry.before == ""
        assert entry.after == "I11"


# ---------------------------------------------------------------------------
# CandidatePhrase 8-32 chars + section enum
# ---------------------------------------------------------------------------
class TestCandidatePhrase:
    def test_text_8_to_32_chars(self) -> None:
        phrase = CandidatePhrase(text="心功能不全二例观察", section=NoteSection.DISCHARGE_SUMMARY)
        assert phrase.text == "心功能不全二例观察"

    def test_text_too_short_raises(self) -> None:
        with pytest.raises(ValidationError):
            CandidatePhrase(text="短", section=NoteSection.DISCHARGE_SUMMARY)

    def test_text_too_long_raises(self) -> None:
        with pytest.raises(ValidationError):
            # 54 characters — well over the upper bound of 32.
            CandidatePhrase(
                text=(
                    "心功能不全二例观察"
                    "心功能不全二例观察"
                    "心功能不全二例观察"
                    "心功能不全二例观察"
                    "心功能不全二例观察"
                    "心功能不全二例观察"
                ),
                section=NoteSection.DISCHARGE_SUMMARY,
            )

    def test_section_enum(self) -> None:
        with pytest.raises(ValidationError):
            CandidatePhrase(text="心功能不全二例观察", section="other_section")  # type: ignore[arg-type]

    def test_pure_punctuation_rejected(self) -> None:
        with pytest.raises(ValidationError):
            CandidatePhrase(text="，，，，，，，", section=NoteSection.DISCHARGE_SUMMARY)


# ---------------------------------------------------------------------------
# WeeklyReportRow changed bool strict
# ---------------------------------------------------------------------------
class TestWeeklyReportRow:
    def test_changed_consistent_with_diff(self) -> None:
        from datetime import datetime, timezone

        row = WeeklyReportRow(
            case_id="C001",
            coder_id="coder_001",
            primary_dx_old="I10",
            primary_dx_new="I11",
            changed=True,
            dict_version="v2026",
            when=datetime.now(timezone.utc),
        )
        assert row.changed is True

    def test_changed_inconsistent_raises(self) -> None:
        from datetime import datetime, timezone

        with pytest.raises(ValidationError):
            # same ICD but changed=True — inconsistent.
            WeeklyReportRow(
                case_id="C001",
                coder_id="coder_001",
                primary_dx_old="I10",
                primary_dx_new="I10",
                changed=True,
                dict_version="v2026",
                when=datetime.now(timezone.utc),
            )

    def test_changed_false_when_equal(self) -> None:
        from datetime import datetime, timezone

        row = WeeklyReportRow(
            case_id="C001",
            coder_id="coder_001",
            primary_dx_old="I10",
            primary_dx_new="I10",
            changed=False,
            dict_version="v2026",
            when=datetime.now(timezone.utc),
        )
        assert row.changed is False

    def test_invalid_old_icd_rejected(self) -> None:
        from datetime import datetime, timezone

        with pytest.raises(ValidationError):
            WeeklyReportRow(
                case_id="C001",
                coder_id="coder_001",
                primary_dx_old="bad",
                primary_dx_new="I10",
                changed=True,
                dict_version="v2026",
                when=datetime.now(timezone.utc),
            )


# ---------------------------------------------------------------------------
# CaseNote convenience
# ---------------------------------------------------------------------------
class TestCaseNote:
    def test_phrase_source_dispatch(self) -> None:
        note = CaseNote(
            case_id="C001",
            discharge_summary="出院小结正文",
            progress_note="病程记录",
            surgery_note="手术记录",
            exam_findings="检查所见",
        )
        assert note.phrase_source(NoteSection.DISCHARGE_SUMMARY) == "出院小结正文"
        assert note.phrase_source(NoteSection.SURGERY_NOTE) == "手术记录"

    def test_extra_field_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            CaseNote(case_id="C001", unknown_field="oops")  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# 补充覆盖：SubmitResult / DictVersionMeta / VerificationIssue / CandidateICD
# 边界 / CaseNote 归一化（Task 23 深度扩覆盖）
# ---------------------------------------------------------------------------
class TestSubmitResult:
    def test_round_trip(self) -> None:
        from mr_coding_copilot.schemas import SubmitResult

        r = SubmitResult(case_id="C001", dict_version="v1", http_status=200, server_msg="ok")
        assert SubmitResult.model_validate(r.model_dump()) == r

    def test_http_status_range(self) -> None:
        from mr_coding_copilot.schemas import SubmitResult

        with pytest.raises(ValidationError):
            SubmitResult(case_id="C001", dict_version="v1", http_status=500)

    def test_extra_forbidden(self) -> None:
        from mr_coding_copilot.schemas import SubmitResult

        with pytest.raises(ValidationError):
            SubmitResult(case_id="C001", dict_version="v1", http_status=200,  # type: ignore[call-arg]
                         patient_name="x")


class TestDictVersionMeta:
    def test_valid(self) -> None:
        from datetime import datetime, timezone

        from mr_coding_copilot.schemas import DictVersionMeta

        m = DictVersionMeta(
            version_id="v2026", sha256_prefix="a1b2c3d4",
            fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc), entry_count=10,
        )
        assert m.entry_count == 10

    def test_sha_pattern(self) -> None:
        from datetime import datetime, timezone

        from mr_coding_copilot.schemas import DictVersionMeta

        with pytest.raises(ValidationError):
            DictVersionMeta(version_id="v", sha256_prefix="XYZ",  # 非 8 hex
                            fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                            entry_count=1)


class TestVerificationIssue:
    def test_rule_id_enum(self) -> None:
        from mr_coding_copilot.schemas import VerificationIssue

        with pytest.raises(ValidationError):
            VerificationIssue(case_id="C001", rule_id="bogus", severity="error",
                              message="m", suggestion="s")

    def test_valid(self) -> None:
        from mr_coding_copilot.schemas import VerificationIssue

        v = VerificationIssue(case_id="C001", rule_id="primary_unique", severity="warning",
                              message="重复", suggestion="删一个")
        assert v.severity == "warning"


class TestCandidateICDBounds:
    def test_confidence_range(self) -> None:
        with pytest.raises(ValidationError):
            from mr_coding_copilot.schemas import CandidateICD

            CandidateICD(phrase="冠状动脉粥样硬化性心脏病", icd_code="I10",
                         icd_name="x", dict_version="v", dict_hash_prefix="a1b2c3d4",
                         confidence=1.5)

    def test_hash_pattern(self) -> None:
        from mr_coding_copilot.schemas import CandidateICD

        with pytest.raises(ValidationError):
            CandidateICD(phrase="冠状动脉粥样硬化性心脏病", icd_code="I10",
                         icd_name="x", dict_version="v", dict_hash_prefix="nothex!!",
                         confidence=0.5)


class TestCaseNoteNormalize:
    def test_none_field_rejected_by_schema(self) -> None:
        # CaseNote 字段类型是 str；HIS 层已在 _normalize_note_payload 把 None→""，
        # schema 层不再接受 None（None 兜底在客户端，不在模型）。
        with pytest.raises(ValidationError):
            CaseNote(case_id="C001", discharge_summary=None)  # type: ignore[arg-type]

    def test_strip_whitespace_model(self) -> None:
        n = CaseNote(case_id="  C001  ", discharge_summary="  文本  ")
        assert n.case_id == "C001"


class TestMRPageExtra:
    def test_other_op_max_20(self) -> None:
        kwargs = _sample_mrpage_kwargs()
        kwargs["other_op"] = ["00.66"] * 21
        with pytest.raises(ValidationError):
            MRPage(**kwargs)

    def test_section_kind_alias(self) -> None:
        from mr_coding_copilot.schemas import NoteSection, SectionKind

        assert SectionKind is NoteSection