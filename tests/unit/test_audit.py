"""AuditLog SQLite + 周报汇总单元测试。

覆盖范围:
  1. 初始化幂等 / 自动建父目录
  2. append 返回 lastrowid / 字段往返 / who & reason 必填
  3. dict_version 缺失存 NULL / 空白字符串被拒 / agent_attribution 白名单
  4. 非 AuditLogEntry 入参抛 AuditLogSchemaError
  5. query 单条件 / 多条件 / limit / 顺序稳定
  6. weekly_summary 按 ISO 周 / 跨年 / 跳过 dict_version 空行
  7. 100 条并发 append → COUNT=100 + lastrowid 唯一
  8. EXPLAIN QUERY PLAN 命中 idx_case_when
  9. PII 字段硬红线:表 schema 不含 patient_name/id_card/phone
 10. 非法 week_iso 抛 AuditLogSchemaError

依赖:
  - pytest-asyncio auto mode(pyproject.toml),无装饰器。
  - tmp_path 隔离每个测试的数据库文件。
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from mr_coding_copilot.integrations import (
    AuditLog,
    AuditLogError,
    AuditLogSchemaError,
)
from mr_coding_copilot.schemas import AuditLogEntry, WeeklyReportRow


# ---------------------------------------------------------------------------
# 公共 fixture
# ---------------------------------------------------------------------------
@pytest.fixture
async def audit(tmp_path):
    """给每个测试一个独立 SQLite 文件 + 已 init 的 AuditLog。"""
    db = tmp_path / "audit.db"
    log = AuditLog(db_path=db)
    await log.init()
    yield log, db
    await log.close()


def _entry(
    case_id: str = "C001",
    who: str = "coder_001",
    before: str = "",
    after: str = "E11.9",
    reason: str = "调整主要诊断为 2 型糖尿病",
    agent: str = "manual",
    when: datetime | None = None,
) -> AuditLogEntry:
    """构造一条合法的 AuditLogEntry,默认值覆盖 happy path。"""
    return AuditLogEntry(
        case_id=case_id,
        who=who,
        before=before,
        after=after,
        reason=reason,
        agent_attribution=agent,
        when=when or datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc),
    )


# ---------------------------------------------------------------------------
# 1. 初始化
# ---------------------------------------------------------------------------
class TestAuditLogInit:
    async def test_init_empty_db_creates_table(self, tmp_path):
        db = tmp_path / "fresh.db"
        log = AuditLog(db_path=db)
        await log.init()
        # 验证表存在
        with sqlite3.connect(db) as c:
            rows = c.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','index') "
                "AND name LIKE 'audit_log%' OR name LIKE 'idx_%' ORDER BY name"
            ).fetchall()
        names = sorted({r[0] for r in rows})
        # 必含表 + 两条索引
        assert "audit_log" in names
        assert "idx_case_when" in names
        assert "idx_dict_version" in names
        await log.close()

    async def test_init_idempotent(self, tmp_path):
        """二次 init 不应丢表。"""
        db = tmp_path / "idem.db"
        log = AuditLog(db_path=db)
        await log.init()
        await log.append(_entry(), dict_version="v1")
        # 再 init
        await log.init()
        rows = await log.query()
        assert len(rows) == 1
        await log.close()

    async def test_init_creates_parent_dir(self, tmp_path):
        """不存在的父目录应当被自动创建。"""
        nested = tmp_path / "a" / "b" / "c" / "audit.db"
        log = AuditLog(db_path=nested)
        await log.init()
        assert nested.exists()
        await log.close()


# ---------------------------------------------------------------------------
# 2. append
# ---------------------------------------------------------------------------
class TestAppend:
    async def test_append_returns_int_lastrowid(self, audit):
        log, _ = audit
        eid = await log.append(_entry(), dict_version="v2026-abc12345")
        assert isinstance(eid, int)
        assert eid > 0

    async def test_append_roundtrip(self, audit):
        log, db = audit
        eid = await log.append(
            _entry(case_id="C007", who="coder_007",
                   before="I10", after="I10.1",  # 合法 ICD
                   reason="微调", agent="verify"),
            dict_version="v2026-deadbeef",
        )
        # 直读 SQLite 验证
        with sqlite3.connect(db) as c:
            row = c.execute(
                "SELECT case_id, who, before, after, reason, agent_attribution, "
                "dict_version FROM audit_log WHERE id = ?",
                (eid,),
            ).fetchone()
        assert row[0] == "C007"
        assert row[1] == "coder_007"
        assert row[2] == "I10"
        assert row[3] == "I10.1"
        assert row[4] == "微调"
        assert row[5] == "verify"
        assert row[6] == "v2026-deadbeef"

    async def test_append_valid_icd_after(self, audit):
        """after 字段是合法 ICD 时,写入成功。"""
        log, _ = audit
        eid = await log.append(
            _entry(before="", after="J18.901"),
            dict_version="v1",
        )
        assert eid > 0

    async def test_append_who_and_reason_required(self):
        """AuditLogEntry 自身的校验:who / reason 必填。"""
        with pytest.raises(ValidationError):
            AuditLogEntry(case_id="C1", who="", after="E11.9",
                          reason="x", agent_attribution="manual")
        with pytest.raises(ValidationError):
            AuditLogEntry(case_id="C1", who="x", after="E11.9",
                          reason="", agent_attribution="manual")

    async def test_append_dict_version_omitted_stores_null(self, audit):
        log, db = audit
        eid = await log.append(_entry(), dict_version=None)
        with sqlite3.connect(db) as c:
            dv = c.execute(
                "SELECT dict_version FROM audit_log WHERE id=?", (eid,)
            ).fetchone()[0]
        assert dv is None

    async def test_append_blank_dict_version_rejected(self, audit):
        log, _ = audit
        with pytest.raises(AuditLogSchemaError):
            await log.append(_entry(), dict_version="   ")

    async def test_append_invalid_agent_rejected(self, audit):
        log, _ = audit
        # 用 model_construct 绕过 Pydantic 字面量校验,验证 append 层白名单
        bad = AuditLogEntry.model_construct(
            case_id="C001", who="coder_001", before="", after="E11.9",
            reason="x", agent_attribution="hack",
            when=datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc),
        )
        with pytest.raises(AuditLogSchemaError):
            await log.append(bad, dict_version="v1")

    async def test_append_rejects_non_entry(self, audit):
        log, _ = audit
        with pytest.raises(AuditLogSchemaError):
            await log.append({"case_id": "C1", "who": "x", "reason": "y",
                              "agent_attribution": "manual"}, dict_version="v1")  # type: ignore[arg-type]

    async def test_append_sequential_ids(self, audit):
        log, _ = audit
        ids = []
        for i in range(5):
            ids.append(await log.append(_entry(case_id=f"C{i}"), dict_version="v1"))
        # 严格递增
        assert ids == sorted(ids)
        assert len(set(ids)) == 5


# ---------------------------------------------------------------------------
# 3. query
# ---------------------------------------------------------------------------
class TestQuery:
    async def _seed(self, log):
        """塞 6 条记录:C001 × 2 / C002 × 2 / C003 × 2。"""
        seed = [
            ("C001", "coder_A", "I10", "v1", datetime(2026, 10, 18, 8, 0, tzinfo=timezone.utc)),
            ("C001", "coder_B", "E11.9", "v1", datetime(2026, 10, 18, 9, 0, tzinfo=timezone.utc)),
            ("C002", "coder_A", "J18.901", "v2", datetime(2026, 10, 18, 10, 0, tzinfo=timezone.utc)),
            ("C002", "coder_B", "I25.101", "v2", datetime(2026, 10, 18, 11, 0, tzinfo=timezone.utc)),
            ("C003", "coder_A", "K35.801", "v1", datetime(2026, 10, 18, 12, 0, tzinfo=timezone.utc)),
            ("C003", "coder_B", "A09.901", "v1", datetime(2026, 10, 18, 13, 0, tzinfo=timezone.utc)),
        ]
        for cid, who, after, dv, when in seed:
            await log.append(
                _entry(case_id=cid, who=who, after=after, when=when),
                dict_version=dv,
            )

    async def test_query_no_filter_returns_all(self, audit):
        log, _ = audit
        await self._seed(log)
        rows = await log.query()
        assert len(rows) == 6
        # 时间升序
        whens = [r.when for r in rows]
        assert whens == sorted(whens)

    async def test_query_by_case_id(self, audit):
        log, _ = audit
        await self._seed(log)
        rows = await log.query(case_id="C001")
        assert len(rows) == 2
        assert {r.case_id for r in rows} == {"C001"}

    async def test_query_by_who(self, audit):
        log, _ = audit
        await self._seed(log)
        rows = await log.query(who="coder_A")
        assert len(rows) == 3
        assert {r.who for r in rows} == {"coder_A"}

    async def test_query_by_dict_version(self, audit):
        log, _ = audit
        await self._seed(log)
        rows = await log.query(dict_version="v2")
        assert len(rows) == 2
        assert {r.case_id for r in rows} == {"C002"}

    async def test_query_combined_filters(self, audit):
        log, _ = audit
        await self._seed(log)
        rows = await log.query(case_id="C002", who="coder_B")
        assert len(rows) == 1
        assert rows[0].case_id == "C002" and rows[0].who == "coder_B"

    async def test_query_since_filter(self, audit):
        log, _ = audit
        await self._seed(log)
        rows = await log.query(
            since=datetime(2026, 10, 18, 10, 30, tzinfo=timezone.utc)
        )
        assert len(rows) == 3  # 10:30 之后
        assert all(r.when >= datetime(2026, 10, 18, 10, 30, tzinfo=timezone.utc)
                   for r in rows)

    async def test_query_limit_caps(self, audit):
        log, _ = audit
        await self._seed(log)
        rows = await log.query(limit=2)
        assert len(rows) == 2


# ---------------------------------------------------------------------------
# 4. weekly_summary
# ---------------------------------------------------------------------------
class TestWeeklySummary:
    async def test_weekly_summary_empty(self, audit):
        log, _ = audit
        rows = await log.weekly_summary("2026-W42")
        assert rows == []

    async def test_weekly_summary_groups_by_week(self, audit):
        log, _ = audit
        # 2026-W42 = 2026-10-12(Mon) ~ 2026-10-18(Sun)
        await log.append(
            _entry(case_id="C1", who="coder_A", after="E11.9",
                   when=datetime(2026, 10, 14, 9, 0, tzinfo=timezone.utc)),
            dict_version="v1",
        )
        await log.append(
            _entry(case_id="C2", who="coder_B", after="I10",
                   when=datetime(2026, 10, 16, 14, 0, tzinfo=timezone.utc)),
            dict_version="v1",
        )
        # 2026-W43 = 2026-10-19 起 → 不该被 W42 收
        await log.append(
            _entry(case_id="C3", who="coder_A", after="J18.901",
                   when=datetime(2026, 10, 19, 8, 0, tzinfo=timezone.utc)),
            dict_version="v1",
        )
        rows = await log.weekly_summary("2026-W42")
        assert len(rows) == 2
        assert {r.case_id for r in rows} == {"C1", "C2"}

    async def test_weekly_summary_cross_year(self, audit):
        log, _ = audit
        # ISO 8601:2025-W52 = Mon 2025-12-22 ~ Sun 2025-12-28
        #           2026-W01 = Mon 2025-12-29 ~ Sun 2026-01-04
        # 跨年边界:2025-12-28(Sun,2025-W52 末)vs 2025-12-29(Mon,2026-W01 头)
        await log.append(
            _entry(case_id="C5", who="coder_X", after="E11.9",
                   when=datetime(2025, 12, 28, 23, 30, tzinfo=timezone.utc)),
            dict_version="v1",
        )
        await log.append(
            _entry(case_id="C6", who="coder_X", after="I10",
                   when=datetime(2025, 12, 29, 0, 30, tzinfo=timezone.utc)),
            dict_version="v1",
        )
        w52 = await log.weekly_summary("2025-W52")
        w01 = await log.weekly_summary("2026-W01")
        assert {r.case_id for r in w52} == {"C5"}
        assert {r.case_id for r in w01} == {"C6"}

    async def test_weekly_summary_skips_null_dict_version(self, audit):
        log, _ = audit
        await log.append(
            _entry(when=datetime(2026, 10, 14, 9, 0, tzinfo=timezone.utc)),
            dict_version=None,
        )
        rows = await log.weekly_summary("2026-W42")
        assert rows == []

    async def test_weekly_summary_changed_flag(self, audit):
        log, _ = audit
        # before != after → changed=True
        await log.append(
            _entry(case_id="C1", who="coder_A",
                   before="I10", after="E11.9",
                   when=datetime(2026, 10, 14, 9, 0, tzinfo=timezone.utc)),
            dict_version="v1",
        )
        # before == after → changed=False(同码二次提交)
        await log.append(
            _entry(case_id="C2", who="coder_B",
                   before="J18.901", after="J18.901",
                   when=datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc)),
            dict_version="v1",
        )
        rows = await log.weekly_summary("2026-W42")
        assert len(rows) == 2
        by_case = {r.case_id: r for r in rows}
        assert by_case["C1"].changed is True
        assert by_case["C2"].changed is False

    async def test_weekly_summary_invalid_week_iso_raises(self, audit):
        log, _ = audit
        with pytest.raises(AuditLogSchemaError):
            await log.weekly_summary("2026/42")
        with pytest.raises(AuditLogSchemaError):
            await log.weekly_summary("foo-bar")
        with pytest.raises(AuditLogSchemaError):
            await log.weekly_summary("2026-W99")  # 越界

    async def test_weekly_summary_returns_typed_rows(self, audit):
        log, _ = audit
        await log.append(
            _entry(when=datetime(2026, 10, 14, 9, 0, tzinfo=timezone.utc)),
            dict_version="v2026-aaaaaaaa",
        )
        rows = await log.weekly_summary("2026-W42")
        assert all(isinstance(r, WeeklyReportRow) for r in rows)
        r = rows[0]
        assert r.coder_id == "coder_001"
        assert r.dict_version == "v2026-aaaaaaaa"
        assert r.when.tzinfo is not None


# ---------------------------------------------------------------------------
# 5. 并发
# ---------------------------------------------------------------------------
class TestConcurrent:
    async def test_concurrent_appends_100(self, audit):
        """100 个 asyncio.gather 并发 append,最终 COUNT=100,id 全唯一。"""
        log, db = audit
        coros = [
            log.append(
                _entry(case_id=f"C{i:03d}",
                       when=datetime(2026, 10, 18, 12, i % 60, tzinfo=timezone.utc)),
                dict_version="v1",
            )
            for i in range(100)
        ]
        ids = await asyncio.gather(*coros)
        assert len(set(ids)) == 100
        assert min(ids) >= 1
        with sqlite3.connect(db) as c:
            count = c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        assert count == 100


# ---------------------------------------------------------------------------
# 6. 索引使用
# ---------------------------------------------------------------------------
class TestIndexUsage:
    async def test_query_by_case_id_uses_index(self, audit):
        """EXPLAIN QUERY PLAN 应当命中 idx_case_when。"""
        log, db = audit
        # 先塞一些数据让 planner 走索引
        for i in range(20):
            await log.append(_entry(case_id=f"C{i:03d}"), dict_version="v1")
        with sqlite3.connect(db) as c:
            plan = c.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM audit_log WHERE case_id = ? "
                "AND when_iso >= ?",
                ("C005", "2026-10-18T00:00:00+00:00"),
            ).fetchall()
        # plan 中应提到 idx_case_when
        plan_text = " ".join(str(p) for p in plan)
        assert "idx_case_when" in plan_text, f"未命中索引,plan={plan_text}"

    async def test_query_by_dict_version_uses_index(self, audit):
        log, db = audit
        for i in range(20):
            await log.append(_entry(case_id=f"C{i:03d}"),
                             dict_version="v1" if i % 2 else "v2")
        with sqlite3.connect(db) as c:
            plan = c.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM audit_log WHERE dict_version = ?",
                ("v1",),
            ).fetchall()
        plan_text = " ".join(str(p) for p in plan)
        assert "idx_dict_version" in plan_text, f"未命中索引,plan={plan_text}"


# ---------------------------------------------------------------------------
# 7. PII 硬红线
# ---------------------------------------------------------------------------
class TestPIIGuard:
    async def test_audit_log_table_has_no_pii_columns(self, audit):
        """audit_log 表 schema 绝不能含 patient_name / id_card / phone。"""
        log, db = audit
        with sqlite3.connect(db) as c:
            cols = [r[1] for r in c.execute("PRAGMA table_info(audit_log)").fetchall()]
        forbidden = {"patient_name", "id_card", "phone", "name", "mobile", "tel"}
        leaked = forbidden & set(cols)
        assert not leaked, f"audit_log 表泄露 PII 字段: {leaked}"

    async def test_audit_log_entry_has_no_pii_fields(self):
        """AuditLogEntry Pydantic schema 也不能含 PII 字段。"""
        fields = set(AuditLogEntry.model_fields.keys())
        forbidden = {"patient_name", "id_card", "phone", "name"}
        assert not (fields & forbidden)


# ---------------------------------------------------------------------------
# 8. DB 路径解析
# ---------------------------------------------------------------------------
class TestDBPathResolve:
    async def test_env_var_takes_effect(self, tmp_path, monkeypatch):
        """未传 db_path 时,使用 $AUDIT_DB_PATH。"""
        db = tmp_path / "env.db"
        monkeypatch.setenv("AUDIT_DB_PATH", str(db))
        log = AuditLog()  # 不传 db_path
        await log.init()
        assert db.exists()
        await log.close()

    async def test_explicit_arg_wins_over_env(self, tmp_path, monkeypatch):
        explicit = tmp_path / "explicit.db"
        env = tmp_path / "env.db"
        monkeypatch.setenv("AUDIT_DB_PATH", str(env))
        log = AuditLog(db_path=explicit)
        await log.init()
        assert explicit.exists()
        assert not env.exists()
        await log.close()


# ---------------------------------------------------------------------------
# 9. 周报聚合正确性（多编码员 / 多字典版本 / 跨年边界）
# ---------------------------------------------------------------------------
class TestWeeklyAggregation:
    async def test_multi_coder_multi_week_grouping(self, audit):
        """2 编码员 × 2 周 → weekly_summary 只收对应周,不串周。"""
        log, _ = audit
        # 2026-W42 = 10-12 ~ 10-18；2026-W43 = 10-19 ~ 10-25
        seed = [
            ("C001", "coder_A", "2026-10-13T09:00:00+00:00", "v42"),
            ("C002", "coder_B", "2026-10-14T09:00:00+00:00", "v42"),
            ("C003", "coder_A", "2026-10-15T09:00:00+00:00", "v42b"),
            ("C004", "coder_B", "2026-10-20T09:00:00+00:00", "v43"),
        ]
        for cid, who, when_iso, dv in seed:
            await log.append(
                _entry(case_id=cid, who=who, after="E11.901",
                       when=datetime.fromisoformat(when_iso)),
                dict_version=dv,
            )
        w42 = await log.weekly_summary("2026-W42")
        w43 = await log.weekly_summary("2026-W43")
        assert {r.case_id for r in w42} == {"C001", "C002", "C003"}
        assert {r.case_id for r in w43} == {"C004"}
        assert {r.dict_version for r in w42} == {"v42", "v42b"}

    async def test_weekly_summary_changed_aggregates(self, audit):
        """改码统计:changed True 计数正确。"""
        log, _ = audit
        rows = [
            ("C001", "I10", "E11.901"),  # changed
            ("C002", "I10", "I10"),      # not changed
            ("C003", "J18.901", "I10"),  # changed
        ]
        for cid, before, after in rows:
            await log.append(
                _entry(case_id=cid, before=before, after=after,
                       when=datetime(2026, 10, 14, 9, 0, tzinfo=timezone.utc)),
                dict_version="v1",
            )
        summary = await log.weekly_summary("2026-W42")
        changed = [r for r in summary if r.changed]
        assert len(changed) == 2
        assert {r.case_id for r in changed} == {"C001", "C003"}

    async def test_concurrent_append_with_query_consistency(self, audit):
        """并发写 100 条后 query(case_id) 一致可见。"""
        log, _ = audit
        await asyncio.gather(*[
            log.append(
                _entry(case_id=f"C{i:03d}", after="E11.901",
                       when=datetime(2026, 10, 18, 12, i % 60, tzinfo=timezone.utc)),
                dict_version="v1",
            )
            for i in range(100)
        ])
        rows = await log.query(case_id="C050")
        assert len(rows) == 1
        total = await log.query()
        assert len(total) == 100
