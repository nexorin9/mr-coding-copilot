"""病案首页协同审核工作台 · 审计日志 + 周报汇总。

业务对象
--------
编码员在浏览器点击"确认提交"后,业务层立即把这条变更写入 ``audit_log``
表作为永久追溯。病案室主任周一例会需要按 ISO 周 + 编码员 + 字典版本聚
合"这周谁改了什么",即 :meth:`AuditLog.weekly_summary` 的输出。

调用规范
--------
表结构::

    audit_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        case_id TEXT NOT NULL,
        who TEXT NOT NULL,
        when_iso TEXT NOT NULL,           -- UTC ISO 8601
        before TEXT NOT NULL DEFAULT '',  -- 改码前 ICD（空=新增）
        after TEXT NOT NULL DEFAULT '',   -- 改码后 ICD（空=删除）
        reason TEXT NOT NULL,
        agent_attribution TEXT NOT NULL
            CHECK(agent_attribution IN ('analyse','locate','verify','assign','manual')),
        dict_version TEXT                  -- 字典版本（可为 NULL:旧记录/模型建议）
    )

索引::

    idx_case_when(case_id, when_iso)   -- 按 case 找时间序
    idx_dict_version(dict_version)     -- 按字典版本过滤(周报)

写入:单条 INSERT,返回 ``lastrowid`` 给业务层。查询:参数化 SELECT,可按
``case_id / who / since / dict_version`` 过滤,默认 ``limit=1000``。周报:给
定 ISO 周号(如 ``2026-W42``),返回该周内所有 ``dict_version`` 非空行,
按时间升序。

失败模型
--------
- :class:`AuditLogError`:父类。
- :class:`AuditLogSchemaError`:入参非 :class:`AuditLogEntry`、``agent_attribution``
  不在白名单、``dict_version`` 空白字符串或 ISO 周号格式错。
- ``sqlite3.OperationalError``(数据库不可写 / 锁)会**透传**,业务层 catch 后
  可走"审计写失败但 MR page 写已成功"的提示分支(由 Phase 3 流程决定)。

凭据 / 安全
-----------
本模块**不**接触任何外部凭据位。数据库文件路径从环境变量 ``AUDIT_DB_PATH``
读取,默认 ``./var/audit.db``。代码与日志里不出现绝对路径或患者标识。

唯一硬红线
--------
- ``audit_log`` 表**绝不**含 ``patient_name`` / ``id_card`` / ``phone`` 字段;
  ``who`` 字段只存编码员工号或模型网关名(如 ``model_gateway``),不含 PII。
- 所有时间统一 UTC,本地时区不参与存读。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from ..schemas import AuditLogEntry, WeeklyReportRow

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
class AuditLogError(Exception):
    """AuditLog 异常的公共基类。"""


class AuditLogSchemaError(AuditLogError):
    """入参 schema 校验失败(非 AuditLogEntry / 非法 agent_attribution /
    非法 week_iso / 空白 dict_version)。"""


# ---------------------------------------------------------------------------
# 默认 DB 路径
# ---------------------------------------------------------------------------
DEFAULT_DB_PATH = "./var/audit.db"
_ENV_DB_PATH = "AUDIT_DB_PATH"


def _resolve_db_path(db_path: Optional[str | Path]) -> str:
    """从入参 / 环境变量 / 默认值解析数据库文件路径。

    优先级:显式入参 > ``$AUDIT_DB_PATH`` > :data:`DEFAULT_DB_PATH`。
    返回值仅作 sqlite3 连接目标;不在日志中打印。
    """
    if db_path is not None:
        return str(db_path)
    env = os.environ.get(_ENV_DB_PATH, "").strip()
    return env or DEFAULT_DB_PATH


# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------
_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    who TEXT NOT NULL,
    when_iso TEXT NOT NULL,
    before TEXT NOT NULL DEFAULT '',
    after TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL,
    agent_attribution TEXT NOT NULL
        CHECK (agent_attribution IN ('analyse','locate','verify','assign','manual')),
    dict_version TEXT
);
"""

_INDEX_DDL = [
    "CREATE INDEX IF NOT EXISTS idx_case_when ON audit_log(case_id, when_iso);",
    "CREATE INDEX IF NOT EXISTS idx_dict_version ON audit_log(dict_version);",
]

_VALID_AGENTS: tuple[str, ...] = (
    "analyse",
    "locate",
    "verify",
    "assign",
    "manual",
)


# ---------------------------------------------------------------------------
# AuditLog
# ---------------------------------------------------------------------------
class AuditLog:
    """Append-only 审计日志 + 周报汇总。

    参数:
        db_path: SQLite 文件路径;``None`` 时读环境变量 ``$AUDIT_DB_PATH``,
            再回退到 ``./var/audit.db``。**仅本机使用**,不连任何外部数据库。

    用法::

        log = AuditLog()
        await log.init()
        eid = await log.append(
            AuditLogEntry(case_id="C001", who="coder_001", ...),
            dict_version="v2026-abc12345",
        )
        rows = await log.query(case_id="C001")
        monday = await log.weekly_summary("2026-W42")

    并发:同一 ``AuditLog`` 实例上的 ``init``/``append``/``close`` 走
    ``asyncio.Lock`` 串行化(底层 ``sqlite3`` 操作包到 ``asyncio.to_thread``
    避免阻塞事件循环);``query`` 与 ``weekly_summary`` 只读不持锁,依赖
    WAL 模式并发读。100 个 ``asyncio.gather`` 并发 ``append`` 测试可跑通
    且 lastrowid 唯一(``tests/unit/test_audit.py::TestConcurrent``)。
    """

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self._db_path = _resolve_db_path(db_path)
        self._lock = asyncio.Lock()
        self._conn: Optional[sqlite3.Connection] = None

    # ---- 连接管理 ----

    def _connect(self) -> sqlite3.Connection:
        """打开/复用 sqlite3 连接(设 WAL + busy_timeout)。

        同一 AuditLog 实例上只打开一次;``close()`` 后再 ``init()`` 会重开。
        """
        if self._conn is not None:
            return self._conn
        # 确保父目录存在
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self._db_path,
            check_same_thread=False,
            isolation_level=None,  # autocommit;我们用单语句 + Lock 串行
            timeout=5.0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn = conn
        return conn

    async def init(self) -> None:
        """建表 + 索引(幂等)。可重复调用,不会丢数据。"""
        async with self._lock:

            def _do() -> None:
                conn = self._connect()
                conn.executescript(_SCHEMA_DDL)
                for ddl in _INDEX_DDL:
                    conn.execute(ddl)

            await asyncio.to_thread(_do)
        logger.info("AuditLog.init 完成 db_path=%s", self._db_path)

    async def close(self) -> None:
        """关闭底层 sqlite3 连接(测试 / 进程退出时调用)。

        之后再次 ``init()`` / ``append()`` 会自动重开连接。
        """
        async with self._lock:

            def _do() -> None:
                if self._conn is not None:
                    try:
                        self._conn.close()
                    finally:
                        self._conn = None

            await asyncio.to_thread(_do)

    # ---- append ----

    async def append(
        self,
        entry: AuditLogEntry,
        *,
        dict_version: Optional[str] = None,
    ) -> int:
        """追加一条审计记录,返回 ``lastrowid``(>0)。

        Args:
            entry: 必须为 :class:`AuditLogEntry` 实例;非此类型抛
                :class:`AuditLogSchemaError`。
            dict_version: 关联的 ICD 字典版本(可空;空时该列存 NULL,
                周报查询会跳过)。空白字符串不允许。

        Returns:
            ``int`` — 新插入行的 PRIMARY KEY。

        Raises:
            AuditLogSchemaError: 入参类型错、``agent_attribution`` 不在白名单、
                ``dict_version`` 是空白字符串。
        """
        if not isinstance(entry, AuditLogEntry):
            raise AuditLogSchemaError(
                f"append 期望 AuditLogEntry,实收 {type(entry).__name__}"
            )
        if entry.agent_attribution not in _VALID_AGENTS:
            raise AuditLogSchemaError(
                f"agent_attribution={entry.agent_attribution!r} 不在白名单 {_VALID_AGENTS}"
            )
        if dict_version is not None and not str(dict_version).strip():
            raise AuditLogSchemaError("dict_version 非空时不允许空白字符串")

        when_iso = entry.when.astimezone(timezone.utc).isoformat()

        async with self._lock:

            def _do() -> int:
                conn = self._connect()
                cur = conn.execute(
                    """
                    INSERT INTO audit_log
                        (case_id, who, when_iso, before, after, reason,
                         agent_attribution, dict_version)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.case_id,
                        entry.who,
                        when_iso,
                        entry.before,
                        entry.after,
                        entry.reason,
                        entry.agent_attribution,
                        dict_version,
                    ),
                )
                return int(cur.lastrowid or 0)

            return await asyncio.to_thread(_do)

    # ---- query ----

    async def query(
        self,
        *,
        case_id: Optional[str] = None,
        who: Optional[str] = None,
        since: Optional[datetime] = None,
        dict_version: Optional[str] = None,
        limit: int = 1000,
    ) -> list[AuditLogEntry]:
        """按条件过滤审计记录,返回 Pydantic :class:`AuditLogEntry` 列表。

        所有过滤均可选,组合为 AND。``limit`` 默认 1000(防止把整张表一次
        拉回业务层);按时间升序 + id 升序保证顺序稳定。
        """
        where: list[str] = []
        params: list[Any] = []
        if case_id:
            where.append("case_id = ?")
            params.append(case_id)
        if who:
            where.append("who = ?")
            params.append(who)
        if since is not None:
            where.append("when_iso >= ?")
            params.append(since.astimezone(timezone.utc).isoformat())
        if dict_version is not None:
            where.append("dict_version = ?")
            params.append(dict_version)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        sql = (
            "SELECT case_id, who, when_iso, before, after, reason, "
            "agent_attribution "
            f"FROM audit_log {where_sql} "
            "ORDER BY when_iso ASC, id ASC LIMIT ?"
        )
        params.append(int(limit))

        def _do() -> list[AuditLogEntry]:
            conn = self._connect()
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_entry(r) for r in rows]

        return await asyncio.to_thread(_do)

    # ---- weekly_summary ----

    @staticmethod
    def _iso_week_range(week_iso: str) -> tuple[datetime, datetime]:
        """解析 ``'YYYY-Www'`` → (周一 00:00 UTC, 周日 23:59:59.999999 UTC)。

        支持跨年(``2025-W52`` 末 / ``2026-W01`` 头)。非法格式抛
        :class:`AuditLogSchemaError`。
        """
        if not isinstance(week_iso, str) or "-W" not in week_iso:
            raise AuditLogSchemaError(
                f"week_iso 必须是 'YYYY-Www' 格式,实收 {week_iso!r}"
            )
        try:
            year_s, week_s = week_iso.split("-W", 1)
            year_i, week_i = int(year_s), int(week_s)
        except ValueError as exc:
            raise AuditLogSchemaError(
                f"week_iso={week_iso!r} 无法解析为年份+ISO 周号"
            ) from exc
        if not (1 <= week_i <= 53):
            raise AuditLogSchemaError(
                f"week_iso={week_iso!r} 周号越界 [1, 53]"
            )
        try:
            start = datetime.fromisocalendar(year_i, week_i, 1).replace(
                tzinfo=timezone.utc
            )
        except ValueError as exc:
            raise AuditLogSchemaError(
                f"week_iso={week_iso!r} 非法的 ISO 周({exc})"
            ) from exc
        end = start + timedelta(days=7) - timedelta(microseconds=1)
        return start, end

    async def weekly_summary(self, week_iso: str) -> list[WeeklyReportRow]:
        """返回给定 ISO 周内、``dict_version`` 非空的审计行。

        每行 = 一条 audit_log 记录,字段映射:
        ``case_id / coder_id(=who) / primary_dx_old(=before) /
        primary_dx_new(=after) / changed(=before != after) /
        dict_version / when(UTC)``。

        ``dict_version`` 为 NULL 或空串的行被跳过(无法归并到任何字典版本)。
        """
        start, end = self._iso_week_range(week_iso)
        start_iso = start.isoformat()
        end_iso = end.isoformat()
        sql = (
            "SELECT case_id, who, when_iso, before, after, dict_version "
            "FROM audit_log "
            "WHERE when_iso >= ? AND when_iso <= ? "
            "  AND dict_version IS NOT NULL AND dict_version != '' "
            "ORDER BY when_iso ASC, id ASC"
        )

        def _do() -> list[WeeklyReportRow]:
            conn = self._connect()
            rows = conn.execute(sql, (start_iso, end_iso)).fetchall()
            out: list[WeeklyReportRow] = []
            for r in rows:
                dv = r["dict_version"]
                if not dv:
                    continue
                when = datetime.fromisoformat(r["when_iso"])
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                out.append(
                    WeeklyReportRow(
                        case_id=r["case_id"],
                        coder_id=r["who"],
                        primary_dx_old=r["before"],
                        primary_dx_new=r["after"],
                        changed=(r["before"] != r["after"]),
                        dict_version=dv,
                        when=when,
                    )
                )
            return out

        return await asyncio.to_thread(_do)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _row_to_entry(row: sqlite3.Row) -> AuditLogEntry:
    """sqlite3.Row → :class:`AuditLogEntry`,``when`` 字段从 ISO 串还原。"""
    when = datetime.fromisoformat(row["when_iso"])
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return AuditLogEntry(
        case_id=row["case_id"],
        who=row["who"],
        when=when,
        before=row["before"],
        after=row["after"],
        reason=row["reason"],
        agent_attribution=row["agent_attribution"],
    )


__all__ = [
    "AuditLog",
    "AuditLogError",
    "AuditLogSchemaError",
    "DEFAULT_DB_PATH",
    "ENV_DB_PATH" if False else _ENV_DB_PATH,  # noqa: F841 — re-export env var name
]
