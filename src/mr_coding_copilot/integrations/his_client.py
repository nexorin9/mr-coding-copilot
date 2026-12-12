"""HIS 出院小结入站客户端（utf-8/gbk 双编码探测）。

业务对象
--------
编码员在浏览器打开病案首页时，本客户端按 case_id 从 HIS 抓 4 段文本：
  - 出院小结 (discharge_summary)
  - 病程记录 (progress_note)
  - 手术记录 (surgery_note)
  - 检查所见 (exam_findings)

调用规范
--------
GET {HIS_NOTE_API_URL}/api/his/cases/{case_id}/note
Authorization: Bearer {HIS_NOTE_API_KEY}

编码探测
--------
中国 HIS 出院小结常见 GBK，部分老院仍用 GBK。新院几乎都是 UTF-8。
本客户端先尝试 UTF-8；解不出来（UnicodeDecodeError）回退 GBK。
GBK 仍失败说明响应是混合编码产物，抛 HisEncodingError（HisUnavailableError
的子类，旧调用方无须改动）。**不**根据响应体里偶然出现的"utf-8" / "gbk"
字符串判定编码——只看能否真解出来。单段文本超过 1MB 字符即截断并写
AuditLog(reason='his.truncated') 留痕。

失败模型
--------
- 字段缺失：返回 422，body 含 ``missing=[...]`` → 抛 HisFieldError(missing=...)
- 2xx 空响应：四段全缺 → 抛 HisFieldError(missing=['all'])
- 鉴权失败：401 / 403 → 抛 HisUnauthorizedError（业务层必须显示给编码员去联系信息科）
- 限流 / 5xx：抛 HisUnavailableError（业务层可重试或走降级）
- 响应非 JSON：抛 HisUnavailableError
- 混合编码（utf-8 与 gbk 都解不出）：抛 HisEncodingError（HisUnavailableError 子类）
- 超时：抛 HisUnavailableError（包装 httpx.TimeoutException）
- 单段文本 > 1MB：截断 + AuditLog(reason='his.truncated')，**不**报错

凭据 / 安全
-----------
Bearer token 从 ``AppConfig.HIS_NOTE_API_KEY`` 读，**禁止**硬编码或写进日志。
response body 不会进 log；异常 message 仅含 case_id 与可观察的元数据。

唯一硬红线
--------
不落患者姓名 / 身份证 / 联系电话等可识别明细。本模块只取 4 段文本与
case_id / fetched_at；不会越界读取其他 HIS 字段。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import httpx

from ..config import AppConfig, get_app_config
from ..observability import ErrorCode, get_structured_logger
from ..schemas import CaseNote

logger = logging.getLogger(__name__)

# 单段文本上限：1MB 字符。HIS 老系统偶发把整份病历文本重复拼进一个字段，
# 超过上限即截断（保留前 1MB）+ warning 日志 + AuditLog(reason='his.truncated')
# 留痕，让编码员知道第 1 栏看到的是截断文本、需要调原文核对。
MAX_FIELD_CHARS: int = 1_048_576


# ---------------------------------------------------------------------------
# 异常类（业务层 catch 后走不同分支）
# ---------------------------------------------------------------------------

class HisClientError(Exception):
    """HIS 客户端异常的公共基类。"""


class HisFieldError(HisClientError, ValueError):
    """HIS 返回 422 / 缺字段。``missing`` 列出字段名清单（已脱敏）。"""

    def __init__(self, case_id: str, missing: list[str], *, message: Optional[str] = None) -> None:
        self.case_id = case_id
        self.missing: list[str] = list(missing)
        text = message or f"HIS 返回缺字段 case_id={case_id!r} missing={self.missing!r}"
        super().__init__(text)


class HisUnauthorizedError(HisClientError):
    """HIS 返回 401 / 403。业务层必须显示给编码员去联系信息科。"""


class HisUnavailableError(HisClientError):
    """HIS 限流（429）/ 5xx / 超时 / 编码双失败 / 响应非 JSON。"""


class HisEncodingError(HisUnavailableError):
    """utf-8 / gbk 双探测都解不出来 —— 典型为**混合编码**响应。

    继承 :class:`HisUnavailableError`，旧的 ``except HisUnavailableError``
    调用方（路由 / 降级逻辑）无须改动即可继续兜住本类型。
    """

    def __init__(self, message: str = "不支持混合编码：响应体既非 UTF-8 也非 GBK") -> None:
        super().__init__(message)


# ---------------------------------------------------------------------------
# 4 段文本字段名（HIS 返回 JSON 时的 key，与 CaseNote 字段同名）
# ---------------------------------------------------------------------------
_NOTE_FIELDS: tuple[str, ...] = (
    "discharge_summary",
    "progress_note",
    "surgery_note",
    "exam_findings",
)


def _normalize_note_payload(payload: dict[str, Any], *, case_id: str) -> dict[str, str]:
    """把 HIS 响应 dict 规整为 4 段文本 dict。

    - 缺字段：HisFieldError（含 missing 字段名清单）
    - 多余字段：忽略（不传给 CaseNote）
    - 字段值为 null：视为空串
    - 字段值非 str：转 str 后 strip
    """
    missing: list[str] = []
    result: dict[str, str] = {}
    for fname in _NOTE_FIELDS:
        if fname not in payload or payload[fname] is None:
            missing.append(fname)
            continue
        val = payload[fname]
        if not isinstance(val, str):
            # 老 HIS 偶有把字段包成 {"text": "..."} 的情况；尝试解
            if isinstance(val, dict) and isinstance(val.get("text"), str):
                val = val["text"]
            else:
                val = str(val)
        result[fname] = val.strip()
    if missing:
        raise HisFieldError(case_id=case_id, missing=missing)
    return result


# ---------------------------------------------------------------------------
# 编码探测
# ---------------------------------------------------------------------------

def _detect_and_decode(raw: bytes) -> str:
    """utf-8 优先；解不出来回退 GBK（中文医院老 HIS 常见 GBK）。

    探测口径是**严格解码**：先 utf-8（含 utf-8-sig 兼容 BOM），失败再 gbk；
    两者都失败说明字节流里同时存在两套编码的产物（混合编码），直接抛
    :class:`HisEncodingError` 让编码员 / 信息科处理，**绝不**用
    ``errors='replace'`` 兜底把乱码喂给 analyse Agent——垃圾进、垃圾出。
    """
    # 优先 utf-8（含 utf-8-sig，兼容 BOM）
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # 再试一次严格 utf-8（utf-8-sig 对非 BOM 输入等价，这里覆盖异常路径语义更清晰）
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
    # 回退 GBK
    try:
        return raw.decode("gbk")
    except (UnicodeDecodeError, LookupError) as exc:
        raise HisEncodingError(
            f"不支持混合编码：响应体既非 UTF-8 也非 GBK（len={len(raw)} bytes）"
        ) from exc


# 旧名保留为别名，避免外部排障脚本引用失败
_decode_dual_encoding = _detect_and_decode


def _truncate_fields(fields: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """单段文本超过 :data:`MAX_FIELD_CHARS` 即截断。

    Returns:
        (截断后的字段, 被截断的字段名列表)。空列表表示一切正常。
    """
    truncated: list[str] = []
    out: dict[str, str] = {}
    for name, value in fields.items():
        if len(value) > MAX_FIELD_CHARS:
            out[name] = value[:MAX_FIELD_CHARS]
            truncated.append(name)
        else:
            out[name] = value
    return out, truncated


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------

class HisClient:
    """HIS 出院小结入站客户端。

    构造时从 :class:`AppConfig` 读 ``HIS_NOTE_API_URL`` / ``HIS_NOTE_API_KEY`` /
    ``HIS_NOTE_API_TIMEOUT``，单例 / 多次调用都可。

    使用方式::

        client = HisClient()
        note = await client.fetch_case_note("C001")
        # note.discharge_summary / progress_note / surgery_note / exam_findings

    失败抛出 :class:`HisFieldError` / :class:`HisUnauthorizedError` /
    :class:`HisUnavailableError` 之一；业务层根据类型决定提示与降级。
    """

    NOTE_PATH_TEMPLATE: str = "/api/his/cases/{case_id}/note"

    def __init__(
        self,
        config: Optional[AppConfig] = None,
        audit_log: Optional[Any] = None,
    ) -> None:
        self._config = config or get_app_config()
        # 可选注入：超长字段截断时写 AuditLog(reason='his.truncated') 留痕；
        # 未注入（单测 / 旁路脚本）仅 logger.warning，不阻塞取数。
        self._audit_log = audit_log
        self.base_url: str = self._config.HIS_NOTE_API_URL.strip()
        self.api_key: str = self._config.HIS_NOTE_API_KEY.strip()
        self.timeout_s: float = float(self._config.HIS_NOTE_API_TIMEOUT)

        if not self.base_url:
            # 与 AppConfig 启动校验一致：HIS 必填
            raise HisUnavailableError("HIS_NOTE_API_URL 未配置，HisClient 不可用")

    # ---- URL 构造 ----

    def _note_url(self, case_id: str) -> str:
        if not case_id or not case_id.strip():
            raise ValueError("case_id 必填且非空")
        path = self.NOTE_PATH_TEMPLATE.format(case_id=case_id.strip())
        return self.base_url.rstrip("/") + path

    # ---- 入口 ----

    async def fetch_case_note(self, case_id: str) -> CaseNote:
        """从 HIS 抓 4 段文本并解为 :class:`CaseNote`。

        Args:
            case_id: 病案号（业务键）。

        Returns:
            :class:`CaseNote`：4 段文本 + case_id + fetched_at（UTC）。

        Raises:
            HisFieldError: 422 或响应缺字段（missing 含字段名清单）。
            HisUnauthorizedError: 401 / 403。
            HisUnavailableError: 429 / 5xx / 超时 / 编码双失败 / 响应非 JSON。
        """
        url = self._note_url(case_id)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.get(url, headers=headers)
        except httpx.TimeoutException as exc:
            logger.warning(
                "HisClient.fetch_case_note 超时 case_id=%s timeout=%.1fs",
                case_id, self.timeout_s,
            )
            get_structured_logger().error(
                ErrorCode.HIS_UNAVAILABLE,
                f"HIS 请求超时（>{self.timeout_s:.1f}s）",
                case_id=case_id,
            )
            raise HisUnavailableError(
                f"HIS 请求超时（>{self.timeout_s:.1f}s）case_id={case_id!r}"
            ) from exc
        except httpx.HTTPError as exc:
            # 连接失败 / DNS / TLS 等
            logger.warning(
                "HisClient.fetch_case_note 传输失败 case_id=%s err=%s",
                case_id, type(exc).__name__,
            )
            get_structured_logger().error(
                ErrorCode.HIS_UNAVAILABLE,
                f"HIS 传输失败：{type(exc).__name__}",
                case_id=case_id,
            )
            raise HisUnavailableError(
                f"HIS 传输失败：{type(exc).__name__} case_id={case_id!r}"
            ) from exc

        # ---- 状态码分支 ----
        status = resp.status_code

        # 401 / 403：鉴权失败 — 业务层必须让编码员联系信息科
        if status in (401, 403):
            raise HisUnauthorizedError(
                f"HIS 鉴权失败 status={status} case_id={case_id!r}"
            )

        # 422：业务字段缺失
        if status == 422:
            missing = self._extract_missing_field(resp, case_id)
            get_structured_logger().error(
                ErrorCode.HIS_FIELD_MISSING,
                f"HIS 返回 422 缺字段 missing={missing!r}",
                case_id=case_id,
            )
            raise HisFieldError(case_id=case_id, missing=missing)

        # 429：限流；5xx：服务端故障
        if status == 429 or 500 <= status < 600:
            get_structured_logger().error(
                ErrorCode.HIS_UNAVAILABLE,
                f"HIS 暂时不可用 status={status}",
                case_id=case_id,
            )
            raise HisUnavailableError(
                f"HIS 暂时不可用 status={status} case_id={case_id!r}"
            )

        # 其它非 2xx
        if status < 200 or status >= 300:
            raise HisUnavailableError(
                f"HIS 返回非 2xx status={status} case_id={case_id!r}"
            )

        # ---- 2xx：解码响应 ----
        raw: bytes = resp.content

        # 空响应（2xx 但零字节）：业务上等价于「四段全缺」，按缺字段处理，
        # 让编码员在 UI 上看到「缺 all」而不是一个 JSON 解析错误。
        if not raw.strip():
            raise HisFieldError(case_id=case_id, missing=["all"])

        try:
            text = _detect_and_decode(raw)
        except HisEncodingError as exc:
            get_structured_logger().error(
                ErrorCode.HIS_UNAVAILABLE,
                f"HIS 响应混合编码无法解析: {exc}",
                case_id=case_id,
            )
            raise
        except HisUnavailableError as exc:
            get_structured_logger().error(
                ErrorCode.HIS_UNAVAILABLE,
                f"HIS 响应编码探测失败: {exc}",
                case_id=case_id,
            )
            raise

        # ---- 解析 JSON ----
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            get_structured_logger().error(
                ErrorCode.HIS_UNAVAILABLE,
                "HIS 响应非合法 JSON",
                case_id=case_id,
            )
            raise HisUnavailableError(
                f"HIS 响应非合法 JSON case_id={case_id!r}（line {exc.lineno} col {exc.colno}）"
            ) from exc

        if not isinstance(payload, dict):
            raise HisUnavailableError(
                f"HIS 响应顶层非 dict（实际为 {type(payload).__name__}）case_id={case_id!r}"
            )

        # case_id 一致性：HIS 返回的 case_id 若与请求不一致，记 warning 但不阻断
        # （以请求 case_id 为准，避免 HIS 内部多版本时回错数据）
        if "case_id" in payload and isinstance(payload["case_id"], str):
            if payload["case_id"].strip() and payload["case_id"].strip() != case_id:
                logger.warning(
                    "HisClient.fetch_case_note case_id 不一致 requested=%s returned=%s",
                    case_id, payload["case_id"],
                )

        try:
            fields = _normalize_note_payload(payload, case_id=case_id)
        except HisFieldError as exc:
            get_structured_logger().error(
                ErrorCode.HIS_FIELD_MISSING,
                f"HIS 响应缺字段 missing={exc.missing!r}",
                case_id=case_id,
            )
            raise

        # 超长字段截断（≥1MB 的老 HIS 拼接怪）：保留前 1MB + 审计留痕，
        # 让第 1 栏照常工作，同时让编码员知道该调原文核对。
        fields, truncated_names = _truncate_fields(fields)
        if truncated_names:
            logger.warning(
                "HisClient.fetch_case_note 超长字段已截断 case_id=%s fields=%s limit=%d",
                case_id, truncated_names, MAX_FIELD_CHARS,
            )
            await self._record_truncation(case_id, truncated_names)

        return CaseNote(
            case_id=case_id,
            discharge_summary=fields["discharge_summary"],
            progress_note=fields["progress_note"],
            surgery_note=fields["surgery_note"],
            exam_findings=fields["exam_findings"],
        )

    async def _record_truncation(self, case_id: str, truncated_names: list[str]) -> None:
        """超长截断写审计（fail-soft：审计失败不影响取数结果返回）。"""
        if self._audit_log is None:
            return
        try:
            from ..schemas import AuditLogEntry  # 局部 import 避免循环

            entry = AuditLogEntry(
                case_id=case_id,
                who="his_client",
                before="",
                after="",
                reason=f"his.truncated fields={','.join(truncated_names)}",
                agent_attribution="manual",
            )
            result = self._audit_log.append(entry)
            if hasattr(result, "__await__"):
                await result
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "HisClient._record_truncation 审计失败 case_id=%s err=%s", case_id, exc,
            )

    # ---- helpers ----

    @staticmethod
    def _extract_missing_field(resp: httpx.Response, case_id: str) -> list[str]:
        """从 422 响应里解 missing 字段名清单。

        兼容两种格式：
        - ``{"missing": ["discharge_summary", ...]}``
        - ``{"detail": {"missing": [...]}}`` （FastAPI 默认）
        - ``{"fields": [...]}``（少见）
        - 兜底：用 4 段全空列表
        """
        try:
            payload = resp.json()
        except Exception:
            return []
        if not isinstance(payload, dict):
            return []
        for key in ("missing", "fields"):
            v = payload.get(key)
            if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
                return [x for x in v if x in _NOTE_FIELDS]
        # FastAPI 422 风格：detail 带错字段信息
        detail = payload.get("detail")
        if isinstance(detail, list):
            missing: list[str] = []
            for item in detail:
                if isinstance(item, dict) and isinstance(item.get("loc"), list):
                    loc = item["loc"]
                    # loc 形如 ["body", "surgery_note"] 或 ["query", "case_id"]
                    if len(loc) >= 2 and isinstance(loc[-1], str) and loc[-1] in _NOTE_FIELDS:
                        missing.append(loc[-1])
            if missing:
                # 去重保序
                seen: set[str] = set()
                uniq: list[str] = []
                for m in missing:
                    if m not in seen:
                        seen.add(m)
                        uniq.append(m)
                return uniq
        return []


__all__ = [
    "HisClient",
    "HisClientError",
    "HisEncodingError",
    "HisFieldError",
    "HisUnauthorizedError",
    "HisUnavailableError",
    "MAX_FIELD_CHARS",
]
