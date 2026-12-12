"""Bootstrap the National Healthcare Insurance ICD dictionary.

用法：
    python -m mr_coding_copilot.bootstrap_dict

行为：
    1. 读 AppConfig（凭据位全部从环境变量）
    2. 若 CMS_FETCH_URL 已配置，httpx 抓 ZIP + 解压 + 解析 → 落 DICT_VERSION_DIR
    3. 若 CMS_FETCH_URL 为空，回退到 tests/fixtures/dict/ 本地脱敏 fixture
    4. 落盘文件名：<sanitized_version_id>_<sha8>.json
    5. 打印三元组（version_id, sha8, fetched_at）到 stdout

退出码：
    0  成功落盘
    2  配置错误（环境变量缺失或非法）
    3  字典不可用（fixture 也找不到）
    4  字典格式错误（解析失败）
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timezone
from typing import Optional

from .config import ConfigError, get_app_config
from .integrations import (
    DictClient,
    DictClientError,
    DictFormatError,
    DictUnavailableError,
)


async def _run(url: Optional[str] = None) -> int:
    try:
        cfg = get_app_config()
    except ConfigError as exc:
        print(f"[bootstrap_dict] 配置错误: {exc}", file=sys.stderr)
        return 2

    client = DictClient(cfg)
    print(
        f"[bootstrap_dict] dict_dir = {client.dict_dir}",
        file=sys.stderr,
    )

    try:
        meta = await client.download_nhsa_icd_version(url=url)
    except DictUnavailableError as exc:
        print(f"[bootstrap_dict] 字典不可用: {exc}", file=sys.stderr)
        return 3
    except DictFormatError as exc:
        print(f"[bootstrap_dict] 字典格式错误: {exc}", file=sys.stderr)
        return 4
    except DictClientError as exc:
        print(f"[bootstrap_dict] 字典客户端错误: {exc}", file=sys.stderr)
        return 4

    ts = (
        meta.fetched_at.isoformat()
        if isinstance(meta.fetched_at, datetime)
        else datetime.fromtimestamp(meta.fetched_at, tz=timezone.utc).isoformat()
    )
    print(
        f"[bootstrap_dict] OK version_id={meta.version_id} "
        f"sha256_prefix={meta.sha256_prefix} "
        f"fetched_at={ts} "
        f"entry_count={meta.entry_count} "
        f"source_url={meta.source_url}",
    )
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mr_coding_copilot.bootstrap_dict",
        description="抓取国家医保版 ICD 字典到 DICT_VERSION_DIR（留空走脱敏 fixture 替身）",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="显式指定 CMS 抓取地址（默认读 CMS_FETCH_URL 环境变量；都空则走本地脱敏 fixture）",
    )
    # argv=None 时用真实命令行（-m 入口）；测试传 [] 或显式参数，避免误读 pytest 的 argv
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    return asyncio.run(_run(url=args.url))


if __name__ == "__main__":
    raise SystemExit(main())
