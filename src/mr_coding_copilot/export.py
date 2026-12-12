"""周报 ZIP 导出（病案室主任周一例会）。

业务对象
--------
病案室主任周一例会需要一份**可带走、可核对**的产物：本周改码统计
CSV（Excel 双击即开）+ 本周全部审计行 JSON + 本周用到的字典版本清单。
本模块从 :class:`~mr_coding_copilot.integrations.audit_log.AuditLog`
（唯一权威数据源）按 ISO 周聚合，不产生任何新的业务状态。

输出：ZIP 内固定 3 个文件
------------------------
- ``changes.csv`` — 改码统计。列（与 task 规约一致）::

      case_id, coder_id, primary_dx_old, primary_dx_new,
      changed(bool), dict_version, when_iso

  编码 utf-8-sig（带 BOM），Excel 打开中文列不乱码。``changed``
  写 ``true`` / ``false`` 小写字面量，Excel 里直接可筛选。
- ``audit_log.json`` — 本周**全部**审计行（含 ``dict_version`` 为 NULL
  的降级/系统留痕行），字段与 :class:`AuditLogEntry` 一致 + ISO 时间。
- ``dict_changelog.json`` — 本周出现过的字典版本号列表；能匹配到
  :class:`DictVersionMeta` 的附带 ``sha256_prefix`` / ``fetched_at`` /
  ``entry_count``，匹配不到的标注 ``known: false``（例如字典目录被清理）。

失败模型
--------
- 非法 week_iso → 透传 :class:`AuditLogSchemaError`（CLI 退码 3）。
- 配置缺失（HIS/MR_PAGE 必填位为空）→ CLI 退码 2；周报本身不连任何
  外部系统，审计库路径走 ``$AUDIT_DB_PATH`` / 默认 ``./var/audit.db``。

唯一硬红线
--------
输出文件里**不含**患者姓名 / 身份证 / 联系电话；数据源本身即无 PII。
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import logging
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .config import get_app_config
from .integrations.audit_log import AuditLog, AuditLogSchemaError

logger = logging.getLogger(__name__)

#: CSV 列顺序（task 规约锁定，不得增删改名）
CSV_COLUMNS: tuple[str, ...] = (
    "case_id",
    "coder_id",
    "primary_dx_old",
    "primary_dx_new",
    "changed",
    "dict_version",
    "when_iso",
)

ZIP_MEMBER_CSV = "changes.csv"
ZIP_MEMBER_AUDIT = "audit_log.json"
ZIP_MEMBER_DICT = "dict_changelog.json"


class WeeklyExporter:
    """按 ISO 周导出 ZIP 的无状态导出器。

    Args:
        audit_log: 权威审计库（SQLite）。构造器**不**调用 ``init()``；
            调用方保证表已建（app lifespan / 测试 fixture）。
        dict_client: 可选字典客户端，用于给 ``dict_changelog.json``
            补充 sha256 / 抓取时间；``None`` 时仅列版本号。
    """

    def __init__(self, audit_log: AuditLog, dict_client: Optional[Any] = None) -> None:
        self.audit_log = audit_log
        self.dict_client = dict_client

    # ---- 入口 ----

    async def export_weekly(self, week_iso: str, out_path: str) -> Path:
        """导出 ``week_iso``（如 ``2026-W42``）的周报 ZIP 到 ``out_path``。

        Returns:
            实际写出的 ZIP 文件路径（父目录自动创建）。

        Raises:
            AuditLogSchemaError: ``week_iso`` 不是合法 ``YYYY-Www``。
        """
        start, end = AuditLog._iso_week_range(week_iso)  # 非法格式在这里抛

        # 1) 改码统计行（weekly_summary 只收 dict_version 非空行）
        rows = await self.audit_log.weekly_summary(week_iso)

        # 2) 本周全部审计行（含 dict_version 为 NULL 的留痕行）
        all_entries = await self.audit_log.query(since=start, limit=100_000)
        all_entries = [e for e in all_entries if e.when <= end]

        # 3) 字典版本清单
        used_versions = sorted({r.dict_version for r in rows})
        dict_changelog = self._build_dict_changelog(used_versions)

        # ---- 组装 ZIP ----
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
            # CSV 必须真写 BOM（utf-8-sig）：zipfile.writestr(str) 只写无 BOM 的
            # UTF-8，Excel 双击会把中文列当 ANSI 乱码。这里显式 encode。
            zf.writestr(ZIP_MEMBER_CSV, self._render_csv(rows).encode("utf-8-sig"))
            zf.writestr(ZIP_MEMBER_AUDIT, self._render_audit_json(all_entries))
            zf.writestr(ZIP_MEMBER_DICT, json.dumps(dict_changelog, ensure_ascii=False, indent=2))

        logger.info(
            "WeeklyExporter.export_weekly 完成 week=%s rows=%d audit=%d out=%s",
            week_iso, len(rows), len(all_entries), target,
        )
        return target

    # ---- 渲染 helpers ----

    @staticmethod
    def _render_csv(rows: list[Any]) -> str:
        """WeeklyReportRow 列表 → utf-8-sig CSV 文本（含 BOM 头由写入方处理）。"""
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(CSV_COLUMNS)
        for r in rows:
            writer.writerow([
                r.case_id,
                r.coder_id,
                r.primary_dx_old,
                r.primary_dx_new,
                "true" if r.changed else "false",
                r.dict_version,
                r.when.astimezone(timezone.utc).isoformat(),
            ])
        # utf-8-sig：Excel 双击 CSV 识别 BOM，中文列名 / 工号不乱码
        return buf.getvalue()

    @staticmethod
    def _render_audit_json(entries: list[Any]) -> str:
        payload = [
            {
                "case_id": e.case_id,
                "who": e.who,
                "when_iso": e.when.astimezone(timezone.utc).isoformat(),
                "before": e.before,
                "after": e.after,
                "reason": e.reason,
                "agent_attribution": e.agent_attribution,
            }
            for e in entries
        ]
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def _build_dict_changelog(self, used_versions: list[str]) -> list[dict[str, Any]]:
        """本周用到的版本号 → 带元信息的 changelog 列表。"""
        meta_by_version: dict[str, Any] = {}
        if self.dict_client is not None:
            list_versions = getattr(self.dict_client, "list_versions", None)
            if list_versions is not None:
                try:
                    for meta in list_versions():
                        meta_by_version.setdefault(meta.version_id, meta)
                except Exception as exc:  # noqa: BLE001 — 字典目录坏了不拖垮导出
                    logger.warning("WeeklyExporter 读字典版本失败：%s", exc)

        out: list[dict[str, Any]] = []
        for version_id in used_versions:
            meta = meta_by_version.get(version_id)
            if meta is None:
                out.append({"version_id": version_id, "known": False})
                continue
            out.append({
                "version_id": meta.version_id,
                "sha256_prefix": meta.sha256_prefix,
                "fetched_at": meta.fetched_at.isoformat(),
                "entry_count": meta.entry_count,
                "known": True,
            })
        return out


# ---------------------------------------------------------------------------
# CLI: python -m mr_coding_copilot.export --week 2026-W42 --out var/exports/2026-W42.zip
# ---------------------------------------------------------------------------

def _current_iso_week() -> str:
    y, w, _ = datetime.now(timezone.utc).isocalendar()
    return f"{y}-W{w:02d}"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mr_coding_copilot.export",
        description="导出病案首页改码周报 ZIP（改码统计 CSV + 审计 JSON + 字典版本清单）",
    )
    parser.add_argument(
        "--week",
        default=_current_iso_week(),
        help="ISO 周号，如 2026-W42（默认：当前周）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="输出 ZIP 路径（默认 var/exports/<week>.zip）",
    )
    args = parser.parse_args(argv)

    out_path = args.out or f"var/exports/{args.week}.zip"

    audit_log = AuditLog()  # $AUDIT_DB_PATH / ./var/audit.db
    dict_client = None
    try:
        from .integrations.dict_client import DictClient

        dict_client = DictClient(get_app_config())
    except Exception as exc:  # noqa: BLE001 — 字典元信息是锦上添花，缺了不拖垮导出
        logger.warning("周报字典元信息不可用（仅列版本号）：%s", exc)

    async def _run() -> Path:
        # init() 幂等建表：全新机器上导出空周也不报错
        await audit_log.init()
        try:
            return await WeeklyExporter(audit_log, dict_client).export_weekly(
                args.week, out_path
            )
        finally:
            await audit_log.close()

    try:
        produced = asyncio.run(_run())
    except AuditLogSchemaError as exc:
        print(f"[export] 参数错误: {exc}", file=sys.stderr)
        return 3

    print(f"[export] OK week={args.week} out={produced}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
