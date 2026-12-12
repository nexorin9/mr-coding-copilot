"""周报 ZIP 导出端到端（spec.md § 1 病案室主任周一例会）。

5 条审计（含 1 条同码未改 + 4 条改码，全部带 dict_version）+ 1 个落盘字典版本
→ ``export_weekly('2026-W42', ...)`` → ZIP 含 3 文件 + changes.csv 数据行数 == 5。
"""

from __future__ import annotations

import csv
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from mr_coding_copilot.export import (
    ZIP_MEMBER_AUDIT,
    ZIP_MEMBER_CSV,
    ZIP_MEMBER_DICT,
    WeeklyExporter,
)
from mr_coding_copilot.integrations import AuditLog, DictClient
from mr_coding_copilot.schemas import AuditLogEntry

# 2026-W42 = 2026-10-12(Mon) ~ 2026-10-18(Sun)
_W42_MID = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)


def _entry(case_id: str, who: str, before: str, after: str) -> AuditLogEntry:
    return AuditLogEntry(
        case_id=case_id, who=who, before=before, after=after,
        reason="编码员核定主诊断", agent_attribution="manual", when=_W42_MID,
    )


async def test_export_weekly_zip(tmp_path, dict_dir_tmp):
    _, meta = dict_dir_tmp
    db = tmp_path / "audit.db"
    audit = AuditLog(db_path=db)
    await audit.init()
    try:
        seed = [
            _entry("C001", "coder_001", "I10", "E11.901"),
            _entry("C002", "coder_001", "J18.901", "J44.001"),
            _entry("C003", "coder_002", "I25.102", "I10"),
            _entry("C004", "coder_002", "E11.401", "E11.901"),
            # 同码二次提交 → changed=False
            _entry("C005", "coder_003", "I10", "I10"),
        ]
        for e in seed:
            await audit.append(e, dict_version=meta.version_id)

        out = tmp_path / "exports" / "W42.zip"
        exporter = WeeklyExporter(audit, DictClient())
        produced = await exporter.export_weekly("2026-W42", str(out))

        assert produced.exists()
        with zipfile.ZipFile(produced) as zf:
            names = set(zf.namelist())
            assert {ZIP_MEMBER_CSV, ZIP_MEMBER_AUDIT, ZIP_MEMBER_DICT} <= names

            # changes.csv：BOM + 表头 + 5 数据行
            csv_bytes = zf.read(ZIP_MEMBER_CSV)
            assert csv_bytes[:3] == b"\xef\xbb\xbf", "changes.csv 必须 utf-8-sig BOM"
            text = csv_bytes.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            rows = list(reader)
            assert len(rows) == 5
            assert set(reader.fieldnames or []) == {
                "case_id", "coder_id", "primary_dx_old", "primary_dx_new",
                "changed", "dict_version", "when_iso",
            }
            by_case = {r["case_id"]: r for r in rows}
            assert by_case["C001"]["changed"] == "true"
            assert by_case["C005"]["changed"] == "false"
            assert by_case["C001"]["dict_version"] == meta.version_id
            assert all(r["when_iso"].startswith("2026-10-14") for r in rows)

            # audit_log.json：5 条
            audit_rows = json.loads(zf.read(ZIP_MEMBER_AUDIT).decode("utf-8"))
            assert len(audit_rows) == 5

            # dict_changelog.json：本周用到的版本，带 sha + known=True
            changelog = json.loads(zf.read(ZIP_MEMBER_DICT).decode("utf-8"))
            assert len(changelog) == 1
            assert changelog[0]["version_id"] == meta.version_id
            assert changelog[0]["sha256_prefix"] == meta.sha256_prefix
            assert changelog[0]["known"] is True
    finally:
        await audit.close()


async def test_export_empty_week(tmp_path):
    """某周没有任何审计 → ZIP 仍生成，changes.csv 只有表头。"""
    audit = AuditLog(db_path=tmp_path / "a.db")
    await audit.init()
    try:
        out = tmp_path / "w.zip"
        await WeeklyExporter(audit, None).export_weekly("2026-W42", str(out))
        with zipfile.ZipFile(out) as zf:
            text = zf.read(ZIP_MEMBER_CSV).decode("utf-8-sig")
            assert len(list(csv.DictReader(io.StringIO(text)))) == 0
    finally:
        await audit.close()


async def test_export_invalid_week_raises(tmp_path):
    audit = AuditLog(db_path=tmp_path / "a.db")
    await audit.init()
    try:
        from mr_coding_copilot.integrations import AuditLogSchemaError

        with pytest.raises(AuditLogSchemaError):
            await WeeklyExporter(audit, None).export_weekly("2026/42", str(tmp_path / "x.zip"))
    finally:
        await audit.close()


async def test_manual_commit_appears_in_weekly_csv(tmp_path, dict_dir_tmp):
    """编码员改码经 AssignAgent.commit_change 落库 → 必须出现在改码统计 CSV。

    回归：commit_change 过去不带 dict_version，导致 weekly_summary 跳过人工改码，
    周报 CSV 恒空。现绑定当前字典版本后必须可见。
    """
    import csv
    import io
    import zipfile

    from mr_coding_copilot.agents import AssignAgent

    _, meta = dict_dir_tmp
    from mr_coding_copilot.integrations import DictClient

    audit = AuditLog(db_path=tmp_path / "audit.db")
    await audit.init()
    try:
        assign = AssignAgent(None, audit, DictClient(), None)
        await assign.commit_change(
            case_id="C001", before="I10", after="E11.901",
            who="coder_001", reason="核定主诊断为 2 型糖尿病",
        )
        # 人工改码审计应带上字典版本号
        rows = await audit.query(case_id="C001")
        assert rows and rows[0].case_id == "C001"

        out = tmp_path / "w.zip"
        await WeeklyExporter(audit, DictClient()).export_weekly("2026-W42", str(out))
        with zipfile.ZipFile(out) as zf:
            data_rows = list(csv.DictReader(io.StringIO(
                zf.read("changes.csv").decode("utf-8-sig"))))
        # commit_change 的 when=now（本周），落到当前周 → 用当前 ISO 周再导一次更稳
        if not data_rows:
            from datetime import datetime, timezone

            y, w, _ = datetime.now(timezone.utc).isocalendar()
            out2 = tmp_path / "w2.zip"
            await WeeklyExporter(audit, DictClient()).export_weekly(f"{y}-W{w:02d}", str(out2))
            with zipfile.ZipFile(out2) as zf:
                data_rows = list(csv.DictReader(io.StringIO(
                    zf.read("changes.csv").decode("utf-8-sig"))))
        assert len(data_rows) == 1, "人工改码必须出现在周报改码统计 CSV"
        assert data_rows[0]["case_id"] == "C001"
        assert data_rows[0]["changed"] == "true"
        assert data_rows[0]["dict_version"] == meta.version_id
    finally:
        await audit.close()
