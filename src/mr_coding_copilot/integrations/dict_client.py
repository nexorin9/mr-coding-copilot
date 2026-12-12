"""国家医保版 ICD 字典抓取客户端（入站 + 哈希落库）。

业务对象
--------
编码员在浏览器打开病案首页时，第 2 栏顶部会显式显示当前字典的
``版本号 + sha256 前 8 位 + 抓取时间``。本客户端负责把国家医保局
公示版 ZIP 抓回 ``DICT_VERSION_DIR/<发文字号>_<哈希前8>.json``，
并提供本地模糊检索 (短语 → 候选 ICD 列表)。

调用规范
--------
GET {CMS_FETCH_URL} → ZIP（utf-8 文件名；zip 内含 ``*.json`` 列表）

下载 / 落盘
-----------
1. 走 :class:`httpx` 流式下载到内存（hash 与解压共用同一份 bytes）
2. ``zipfile`` 解压第一个 ``*.json``（不写临时文件，零中间产物）
3. ``hashlib.sha256`` 算 sha256，取前 8 位 hex
4. 落盘路径 ``<DICT_VERSION_DIR><version_id>_<sha256前8>.json``，
   ``version_id`` 优先取 JSON 里的 ``version`` / ``发文字号`` 字段，
   否则取 URL 末段 stem

检索
----
- :meth:`DictClient.search` 输入中文短语 → 列表中 substring 匹配
  ``icd_name`` 字段，忽略大小写、忽略首尾空白
- 命中按 ``icd_code`` 升序去重；返回 :class:`CandidateICD` 列表

失败模型
--------
- 字段缺失 / 编码缺失：抛 :class:`DictFormatError`
- 鉴权 / 资源：抛 :class:`DictUnauthorizedError`
- 限流 / 5xx / 超时 / zip 解压失败：抛 :class:`DictUnavailableError`
- 哈希不匹配（落盘后重新算 != 落盘时算的）：抛 :class:`DictUnavailableError`

凭据 / 安全
-----------
CMS_FETCH_URL 可空：空时走 ``tests/fixtures/dict/nhsa_icd10_v2026.json``
本地替身（与 ``AppConfig.cms_fallback_active=True`` 一致）。
字典不涉及患者 PII；本模块不接触 case_id / patient_name / id_card。
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..config import AppConfig, get_app_config
from ..observability import ErrorCode, get_structured_logger
from ..schemas import CandidateICD

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 异常类
# ---------------------------------------------------------------------------

class DictClientError(Exception):
    """DictClient 异常公共基类。"""


class DictFormatError(DictClientError, ValueError):
    """字典 ZIP / JSON 内部格式错误：缺字段、编码缺失、非 dict 顶层。"""


class DictUnauthorizedError(DictClientError):
    """CMS_FETCH_URL 鉴权失败（401 / 403）。"""


class DictUnavailableError(DictClientError):
    """CMS 限流 / 5xx / 超时 / zip 解压失败 / 哈希不匹配。"""


# ---------------------------------------------------------------------------
# 字典版本元信息（落盘文件名前缀 + UI 第 2 栏顶部展示）
# ---------------------------------------------------------------------------
# 从 :mod:`mr_coding_copilot.schemas` re-export 同一个类,保持下游
# `from mr_coding_copilot.integrations.dict_client import DictVersionMeta`
# 仍可工作。schema 单一真源(schemas.py)保证序列化口径一致。
from ..schemas import DictVersionMeta  # noqa: E402,F401  (re-export)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

# 优先候选的元字段名（JSON 顶层可能用其中之一）
_VERSION_KEYS: tuple[str, ...] = ("version", "version_id", "发文字号", "fawen_hao")
_ENTRIES_KEYS: tuple[str, ...] = ("entries", "items", "rows", "records", "codes", "data")


def _compute_sha256_prefix(raw: bytes) -> str:
    """对内存 bytes 算 sha256 并返回前 8 位 hex。"""
    return hashlib.sha256(raw).hexdigest()[:8]


def _select_member(zf: zipfile.ZipFile) -> str:
    """从 zip 内挑出第一个 ``*.json`` 文件名；都挑不出抛 :class:`DictFormatError`。"""
    for name in zf.namelist():
        # 跳过目录项 / macOS 元数据
        if name.endswith("/") or name.startswith("__MACOSX/"):
            continue
        if name.lower().endswith(".json"):
            return name
    raise DictFormatError("字典 ZIP 内未发现 .json 成员")


def _extract_version_id(payload: dict[str, Any], *, fallback: str) -> str:
    """从 JSON payload 顶层挑 version_id；都缺则用 URL stem 兜底。"""
    for k in _VERSION_KEYS:
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return fallback


def _extract_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """从 JSON payload 顶层挑 entries 列表；找不到抛 :class:`DictFormatError`。"""
    for k in _ENTRIES_KEYS:
        v = payload.get(k)
        if isinstance(v, list):
            return v
    raise DictFormatError(
        f"字典 JSON 顶层缺 entries 列表（尝试过 {_ENTRIES_KEYS!r}）"
    )


def _normalize_entry(raw: dict[str, Any], *, idx: int) -> dict[str, str]:
    """把单条 entry dict 规整为 ``{icd_code, icd_name}``。

    - 缺 ``icd_code`` / ``icd_name`` 视为格式错误
    - 字段名兼容中英文
    """
    if not isinstance(raw, dict):
        raise DictFormatError(f"字典 entries[{idx}] 非 dict（实际 {type(raw).__name__}）")

    code_keys = ("icd_code", "code", "编码", "icd")
    name_keys = ("icd_name", "name", "名称", "diag_name", "title")

    code: Optional[str] = None
    for k in code_keys:
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            code = v.strip()
            break
    if code is None:
        raise DictFormatError(f"字典 entries[{idx}] 缺 icd_code / code 字段")

    name: Optional[str] = None
    for k in name_keys:
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            name = v.strip()
            break
    if name is None:
        raise DictFormatError(f"字典 entries[{idx}] 缺 icd_name / name 字段")

    return {"icd_code": code, "icd_name": name}


def _url_stem(url: str) -> str:
    """URL 末段去掉扩展名；用于 version_id 兜底。"""
    base = url.rstrip("/").rsplit("/", 1)[-1]
    stem = re.sub(r"\.(zip|json)$", "", base, flags=re.IGNORECASE)
    return stem or "nhsa_icd"


def _build_dict_path(
    version_id: str,
    sha8: str,
    dict_dir: Path,
) -> Path:
    """构造落盘路径 ``<dict_dir><version_id>_<sha8>.json``，sanitize 文件名。"""
    safe_vid = re.sub(r"[^\w一-鿿\-]+", "_", version_id).strip("_") or "nhsa_icd"
    return dict_dir / f"{safe_vid}_{sha8}.json"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _log_dict_error(exc: Exception, *, context: str) -> None:
    """字典客户端**抛异常前**统一记一条 DICT_UNAVAILABLE 结构化日志。

    只在 DictUnavailableError / DictUnauthorizedError 路径调用；DictFormatError
    （本地文件资产坏了）按"资产问题"另行归因，仍归到 DICT_UNAVAILABLE 错误码，
    因为对编码员而言都是「字典用不了」。
    """
    get_structured_logger().error(
        ErrorCode.DICT_UNAVAILABLE,
        f"{context}: {type(exc).__name__}: {exc}",
    )


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------

class DictClient:
    """国家医保版 ICD 字典抓取 / 加载 / 检索客户端。

    构造从 :class:`AppConfig` 读 ``CMS_FETCH_URL`` / ``DICT_VERSION_DIR`` /
    ``cms_fallback_active``。``cms_fallback_active=True`` 时
    :meth:`download_nhsa_icd_version` 走 fixture 替身（仅测试用）。

    使用方式::

        client = DictClient()
        meta = await client.download_nhsa_icd_version()
        # meta.version_id / sha256_prefix / fetched_at / entry_count
        entries = client.load_version(meta.version_id)
        candidates = client.search("冠状动脉粥样硬化性心脏病", meta.version_id)

    失败抛出 :class:`DictFormatError` / :class:`DictUnauthorizedError` /
    :class:`DictUnavailableError` 之一。
    """

    FIXTURE_RELATIVE_PATH: tuple[str, ...] = (
        "tests",
        "fixtures",
        "dict",
        "nhsa_icd10_v2026.json",
    )

    def __init__(self, config: Optional[AppConfig] = None) -> None:
        self._config = config or get_app_config()
        self.cms_url: str = self._config.CMS_FETCH_URL.strip()
        self.dict_dir: Path = self._config.dict_dir_path
        self.fallback_active: bool = self._config.cms_fallback_active

    # ---- 入口 1：下载（流式 + 哈希落库） ----

    async def download_nhsa_icd_version(
        self,
        url: Optional[str] = None,
    ) -> DictVersionMeta:
        """下载并落盘一个国家医保版 ICD 字典版本。

        Args:
            url: 显式覆盖 ``CMS_FETCH_URL``（单元测试 mock 时用）；
                为 None 时用 :attr:`self.cms_url`。
                当 ``cms_fallback_active=True`` 时，本参数被忽略，走 fixture。

        Returns:
            :class:`DictVersionMeta`（含 ``version_id`` / ``sha256_prefix`` /
            ``fetched_at`` / ``entry_count`` / ``source_url``）。

        Raises:
            DictFormatError: ZIP / JSON 格式错误。
            DictUnauthorizedError: 401 / 403。
            DictUnavailableError: 限流 / 5xx / 超时 / zip 解压失败 / 哈希校验失败。
        """
        # 走 fixture 替身（CMS_FETCH_URL 空 + 启动警告过）
        if self.fallback_active and not url:
            return self._load_from_fixture()

        target_url = (url or self.cms_url).strip()
        if not target_url:
            # 容错：URL 真的为空字符串而不是走 fixture 分支
            return self._load_from_fixture()

        timeout_s: float = 30.0  # 字典 ZIP 一般较小，30s 够用
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.get(target_url)
        except httpx.TimeoutException as exc:
            raise DictUnavailableError(
                f"字典下载超时（>{timeout_s:.0f}s）url={target_url!r}"
            ) from exc
        except httpx.HTTPError as exc:
            raise DictUnavailableError(
                f"字典传输失败：{type(exc).__name__} url={target_url!r}"
            ) from exc

        status = resp.status_code
        if status in (401, 403):
            raise DictUnauthorizedError(
                f"字典鉴权失败 status={status} url={target_url!r}"
            )
        if status == 429 or 500 <= status < 600:
            raise DictUnavailableError(
                f"字典暂时不可用 status={status} url={target_url!r}"
            )
        if status < 200 or status >= 300:
            raise DictUnavailableError(
                f"字典返回非 2xx status={status} url={target_url!r}"
            )

        raw: bytes = resp.content
        if not raw:
            raise DictUnavailableError("字典响应体为空 url={!r}".format(target_url))

        # ---- 解压 + JSON 解析 ----
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                member = _select_member(zf)
                with zf.open(member) as f:
                    json_bytes = f.read()
        except zipfile.BadZipFile as exc:
            raise DictUnavailableError(
                f"字典响应非合法 ZIP：{type(exc).__name__}"
            ) from exc
        except DictFormatError:
            raise

        # ---- 解析 JSON ----
        try:
            text = json_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise DictFormatError("字典 JSON 非 UTF-8 编码") from exc

        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DictFormatError(
                f"字典 JSON 解析失败（line {exc.lineno} col {exc.colno}）"
            ) from exc

        if not isinstance(payload, dict):
            raise DictFormatError(
                f"字典 JSON 顶层非 dict（实际 {type(payload).__name__}）"
            )

        version_id = _extract_version_id(payload, fallback=_url_stem(target_url))
        raw_entries = _extract_entries(payload)
        normalized = [_normalize_entry(e, idx=i) for i, e in enumerate(raw_entries)]
        entry_count = len(normalized)

        # ---- 算哈希 + 落盘 ----
        # _write_version 会先写一个临时目标（基于源 json_bytes 的 sha8），
        # 再因 enriched body 的 sha8 不同而改名 / 清理；返回**实际落盘文件**的 sha8。
        sha8 = _compute_sha256_prefix(json_bytes)
        target_path = _build_dict_path(version_id, sha8, self.dict_dir)
        final_path = self._write_version(
            target_path, payload, version_id, sha8, raw_entries
        )
        final_sha8 = final_path.stem.split("_")[-1]

        return DictVersionMeta(
            version_id=version_id,
            sha256_prefix=final_sha8,
            fetched_at=_now_utc(),
            entry_count=entry_count,
            source_url=target_url,
        )

    # ---- 入口 2：从 DICT_VERSION_DIR 读 ----

    def load_version(self, version_id: str) -> dict[str, Any]:
        """按 ``version_id`` 从 ``DICT_VERSION_DIR`` 读 JSON，校验哈希前 8 位。

        Args:
            version_id: 字典版本号（发文字号）；匹配 ``<version_id>_<sha8>.json``。

        Returns:
            字典 JSON 原始 dict（顶层含 ``version`` / ``entries`` 等）。

        Raises:
            DictFormatError: 找不到匹配文件 / JSON 格式错 / 哈希不匹配。
            DictUnavailableError: 哈希前 8 位与文件名不一致。
        """
        if not version_id or not version_id.strip():
            raise DictFormatError("version_id 必填且非空")
        version_id = version_id.strip()

        # 找匹配文件
        if not self.dict_dir.exists():
            raise DictFormatError(
                f"字典目录不存在 dir={self.dict_dir!s}（先跑 bootstrap_dict）"
            )

        prefix = re.sub(r"[^\w一-鿿\-]+", "_", version_id).strip("_")
        candidates = sorted(self.dict_dir.glob(f"{prefix}_*.json"))
        if not candidates:
            raise DictFormatError(
                f"字典目录无 version_id={version_id!r} 的文件 dir={self.dict_dir!s}"
            )
        # 多版本（同一发文字号不同 hash）取第一个
        path = candidates[0]

        # 文件名期望 <safe_vid>_<sha8>.json
        m = re.match(rf"^{re.escape(prefix)}_([0-9a-f]{{8}})\.json$", path.name)
        if not m:
            raise DictUnavailableError(
                f"字典文件名不符合 <version_id>_<sha8>.json 模板：{path.name!r}"
            )
        expected_sha8 = m.group(1)

        raw = path.read_bytes()
        actual_sha8 = _compute_sha256_prefix(raw)
        if actual_sha8 != expected_sha8:
            exc = DictUnavailableError(
                f"字典哈希不匹配 expected={expected_sha8} actual={actual_sha8} file={path.name!r}"
            )
            _log_dict_error(exc, context=f"字典哈希不匹配 file={path.name!r}")
            raise exc

        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise DictFormatError("字典文件非 UTF-8 编码") from exc

        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DictFormatError(
                f"字典 JSON 解析失败（line {exc.lineno} col {exc.colno}）"
            ) from exc

        if not isinstance(payload, dict):
            raise DictFormatError(
                f"字典 JSON 顶层非 dict（实际 {type(payload).__name__}）"
            )

        return payload

    # ---- 入口 3：扫目录 ----

    def list_versions(self) -> list[DictVersionMeta]:
        """扫 :attr:`dict_dir`，返回所有 ``<version_id>_<sha8>.json`` 的元信息。

        顺序：按 ``fetched_at`` 倒序（最近优先），缺失则按文件名倒序。
        """
        if not self.dict_dir.exists():
            return []

        out: list[DictVersionMeta] = []
        for p in sorted(self.dict_dir.glob("*.json")):
            m = re.match(r"^(?P<vid>.+)_(?P<sha>[0-9a-f]{8})\.json$", p.name)
            if not m:
                continue
            vid = m.group("vid")
            sha8 = m.group("sha")
            try:
                fetched_at = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            try:
                payload = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            entries = _extract_entries(payload)
            out.append(
                DictVersionMeta(
                    version_id=vid,
                    sha256_prefix=sha8,
                    fetched_at=fetched_at,
                    entry_count=len(entries),
                    source_url=None,
                )
            )
        out.sort(key=lambda m: m.fetched_at, reverse=True)
        return out

    # ---- 入口 4：本地模糊检索 ----

    def search(self, phrase: str, dict_version_id: str) -> list[CandidateICD]:
        """在指定字典版本里对 ``icd_name`` 做 substring 匹配。

        - phrase：诊断短语（中文 / 英文皆可），自动 strip
        - 命中按 ``icd_code`` 升序去重
        - 返回 :class:`CandidateICD` 列表（``dict_version`` / ``dict_hash_prefix``
          来自文件元信息，``confidence`` 固定 0.7 表示"字典 substring 命中"）

        Raises:
            DictFormatError: phrase 空 / version_id 缺 / 找不到 / 格式错。
        """
        if not isinstance(phrase, str) or not phrase.strip():
            raise DictFormatError("phrase 必填且非空")
        phrase = phrase.strip()

        payload = self.load_version(dict_version_id)

        # 算 sha8（load_version 已校验，再算一次取前缀）
        # 注意：load_version 已校验文件名 == sha8；这里再算一次是冗余但廉价
        # 真正用文件 sha 时应再读一次文件——为了性能仅用 load_version 返回值即可
        # 我们用 load_version 已校验的 sha8（即文件名 _ 后 8 位）
        if not self.dict_dir.exists():
            raise DictFormatError(f"字典目录不存在 dir={self.dict_dir!s}")
        prefix = re.sub(r"[^\w一-鿿\-]+", "_", dict_version_id.strip()).strip("_")
        candidates = sorted(self.dict_dir.glob(f"{prefix}_*.json"))
        if not candidates:
            raise DictFormatError(
                f"字典目录无 version_id={dict_version_id!r} 的文件"
            )
        sha8_match = re.match(
            rf"^{re.escape(prefix)}_([0-9a-f]{{8}})\.json$", candidates[0].name
        )
        sha8 = sha8_match.group(1) if sha8_match else "00000000"

        raw_entries = _extract_entries(payload)
        normalized = [_normalize_entry(e, idx=i) for i, e in enumerate(raw_entries)]

        needle = phrase.lower()
        seen: set[str] = set()
        results: list[CandidateICD] = []
        for entry in normalized:
            if needle in entry["icd_name"].lower():
                code = entry["icd_code"]
                if code in seen:
                    continue
                seen.add(code)
                results.append(
                    CandidateICD(
                        phrase=phrase,
                        icd_code=code,
                        icd_name=entry["icd_name"],
                        dict_version=dict_version_id.strip(),
                        dict_hash_prefix=sha8,
                        confidence=0.7,
                    )
                )
        results.sort(key=lambda c: c.icd_code)
        return results

    # ---- 私有：fixture 替身 ----

    def _load_from_fixture(self) -> DictVersionMeta:
        """从 ``tests/fixtures/dict/nhsa_icd10_v2026.json`` 替身加载。

        触发条件：``cms_fallback_active=True`` 且调用方未显式给 url。
        与 spec.md § 4 失败降级一致：CMS 不可用时落本地 fixture。
        """
        # 试图找到 fixture：项目根 / 仓库根 / 当前工作目录
        candidates = self._resolve_fixture_paths()
        for p in candidates:
            if p.is_file():
                raw = p.read_bytes()
                return self._write_fixture_to_dict_dir(raw, source_path=p)
        raise DictUnavailableError(
            "字典 fixture 替身找不到；尝试过："
            + ", ".join(str(p) for p in candidates)
        )

    def _resolve_fixture_paths(self) -> list[Path]:
        """生成 fixture 候选路径。"""
        out: list[Path] = []
        # 1) 相对 dict_dir 上溯
        cur = self.dict_dir
        for _ in range(6):
            out.append(cur / Path(*self.FIXTURE_RELATIVE_PATH))
            cur = cur.parent
            if cur == cur.parent:
                break
        # 2) 相对 cwd
        cwd = Path.cwd()
        out.append(cwd / Path(*self.FIXTURE_RELATIVE_PATH))
        # 3) 相对 mr-coding-copilot/
        out.append(cwd / "mr-coding-copilot" / Path(*self.FIXTURE_RELATIVE_PATH))
        return out

    def _write_fixture_to_dict_dir(
        self,
        raw: bytes,
        *,
        source_path: Path,
    ) -> DictVersionMeta:
        """把 fixture 写入 dict_dir，生成 ``<version_id>_<sha8>.json``。"""
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise DictFormatError("字典 fixture 非 UTF-8 编码") from exc

        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DictFormatError(
                f"字典 fixture JSON 解析失败（line {exc.lineno} col {exc.colno}）"
            ) from exc

        if not isinstance(payload, dict):
            raise DictFormatError(
                f"字典 fixture JSON 顶层非 dict（实际 {type(payload).__name__}）"
            )

        version_id = _extract_version_id(payload, fallback="nhsa_icd_v2026")
        raw_entries = _extract_entries(payload)
        entry_count = len(raw_entries)
        # 校验每条 entry
        [_normalize_entry(e, idx=i) for i, e in enumerate(raw_entries)]

        sha8 = _compute_sha256_prefix(raw)
        target_path = _build_dict_path(version_id, sha8, self.dict_dir)
        final_path = self._write_version(
            target_path, payload, version_id, sha8, raw_entries
        )
        final_sha8 = final_path.stem.split("_")[-1]

        return DictVersionMeta(
            version_id=version_id,
            sha256_prefix=final_sha8,
            fetched_at=_now_utc(),
            entry_count=entry_count,
            source_url=None,
        )

    # ---- 私有：写盘 ----

    def _write_version(
        self,
        target_path: Path,
        payload: dict[str, Any],
        version_id: str,
        sha8: str,
        raw_entries: list[dict[str, Any]],
    ) -> Path:
        """写盘：自动 mkdir -p；写 UTF-8 + ensure_ascii=False（中文 ICD 名不转义）。

        Returns:
            **实际落盘文件**的 :class:`Path`（enriched body 的 sha8 与文件名后缀一致）。
        """
        self.dict_dir.mkdir(parents=True, exist_ok=True)
        # 写盘：把 version 字段顺手写进 body（便于 list_versions / load_version 不再
        # 依赖文件名），但**不**把 _sha256_prefix 写进 body — 原因是 _sha256_prefix
        # 字段值本身影响 body 字节，会让 body 哈希产生不动点循环（无收敛解）。
        # 我们用**文件名**做版本哈希承诺：<version_id>_<sha8>.json 中 sha8 来自
        # 第一次序列化（payload + version 字段）后的 hexdigest 前 8 位。
        enriched = dict(payload)
        enriched["version"] = version_id
        body = json.dumps(enriched, ensure_ascii=False, indent=2).encode("utf-8")
        final_sha8 = _compute_sha256_prefix(body)
        safe_vid = re.sub(r"[^\w一-鿿\-]+", "_", version_id).strip("_") or "nhsa_icd"
        final_path = self.dict_dir / f"{safe_vid}_{final_sha8}.json"
        final_path.write_bytes(body)
        # 如果 target_path（用 src sha8）与 final_path（用 enriched body 的 sha8）不同，清理旧文件
        if target_path != final_path and target_path.exists():
            try:
                target_path.unlink()
            except OSError:
                pass
        return final_path


__all__ = [
    "DictClient",
    "DictClientError",
    "DictFormatError",
    "DictUnauthorizedError",
    "DictUnavailableError",
    "DictVersionMeta",
]
