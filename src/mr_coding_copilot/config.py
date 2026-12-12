"""配置加载（10 个凭据位从环境变量读）。

核心原则：
- 所有凭据位都从环境变量读取（项目内不写真值、`.env` 也只放替身）
- 启动时校验：HIS / MR_PAGE 必填（编码员无数据 + 写库链路核心）
- CMS / OPENAI_* 可空，缺走确定性降级（spec.md § 4 失败降级）
- 安全：禁凭据出现在日志 / 异常 / 序列化输出
"""

from __future__ import annotations

import warnings
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# 10 凭据位声明 -----------------------------------------------------------

class AppConfig(BaseSettings):
    """病案首页协同审核工作台配置。

    所有 10 个外部依赖凭据位都从这里读。环境变量名固定，详见字段描述。
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # 1) HIS 出院小结 + 病程 + 手术 + 检查阳性所见 — 入站只读 GET
    HIS_NOTE_API_URL: str = Field(
        default="",
        description="HIS 出院小结/病程/手术/检查阳性所见 API 基址（GET {base}/api/his/cases/{case_id}/note）",
    )
    HIS_NOTE_API_KEY: str = Field(
        default="",
        description="HIS 鉴权 Bearer token",
    )
    HIS_NOTE_API_TIMEOUT: float = Field(
        default=10.0,
        description="HIS 单次请求超时秒（浮点）",
    )

    # 2) 国家医保版 ICD 字典 — 入站 + 哈希落库（spec.md § 8）
    CMS_FETCH_URL: str = Field(
        default="",
        description="国家医保版 ICD 字典 ZIP 抓取入口；空走 tests/fixtures/dict/nhsa_icd10_v2026.json",
    )
    DICT_VERSION_DIR: str = Field(
        default="./var/dict/",
        description="字典落盘目录（值需包含发文字号+哈希前 8 位）",
    )

    # 3) 病案首页库 — 出站 POST 写（核心写库链路，无替代）
    MR_PAGE_API_URL: str = Field(
        default="",
        description="病案首页库 POST 端点（POST {base}/api/cases/{case_id}/submit）",
    )
    MR_PAGE_API_TOKEN: str = Field(
        default="",
        description="病案首页库鉴权 Bearer token",
    )
    MR_PAGE_API_TIMEOUT: float = Field(
        default=15.0,
        description="病案首页库单次请求超时秒",
    )

    # 4) OpenAI-compatible 模型网关（4 变量；全可空启动）
    OPENAI_BASE_URL: str = Field(
        default="",
        description="OpenAI-compatible 模型基址；空走确定性降级",
    )
    OPENAI_API_KEY: str = Field(
        default="",
        description="模型鉴权 Bearer token；空走降级",
    )
    OPENAI_MODEL: str = Field(
        default="gpt-4o-mini",
        description="模型名；缺省 gpt-4o-mini",
    )
    OPENAI_TIMEOUT: float = Field(
        default=30.0,
        description="模型超时秒",
    )

    # ---- 派生 fallback 标记（model_validator 后设置） ----
    cms_fallback_active: bool = Field(
        default=False,
        description="CMS_FETCH_URL 为空时 = True，使用本地 fixture 字典",
        exclude=True,
    )
    model_fallback_active: bool = Field(
        default=False,
        description="OPENAI_* 任一为空时 = True，ModelGateway 走确定性降级",
        exclude=True,
    )

    # ---- 校验 ----

    @field_validator("DICT_VERSION_DIR")
    @classmethod
    def _strip_dict_dir(cls, v: str) -> str:
        v = v.strip()
        if not v:
            return "./var/dict/"
        # 末尾追加 /
        if not v.endswith("/") and not v.endswith("\\"):
            v = v + "/"
        return v

    @field_validator(
        "HIS_NOTE_API_TIMEOUT",
        "MR_PAGE_API_TIMEOUT",
        "OPENAI_TIMEOUT",
        "OPENAI_MODEL",
        mode="before",
    )
    @classmethod
    def _coerce_empty_or_default(cls, v, info):
        """环境变量为空串时（conftest 默认替身 / 用户留空），回退到字段默认值。

        避免 pydantic v2 严格 float 解析在空串上报错；同时让 OPENAI_MODEL
        留空时自动用 gpt-4o-mini。
        """
        if isinstance(v, str) and not v.strip():
            defaults = {
                "HIS_NOTE_API_TIMEOUT": 10.0,
                "MR_PAGE_API_TIMEOUT": 15.0,
                "OPENAI_TIMEOUT": 30.0,
                "OPENAI_MODEL": "gpt-4o-mini",
            }
            return defaults[info.field_name]
        return v

    @field_validator("HIS_NOTE_API_TIMEOUT", "MR_PAGE_API_TIMEOUT", "OPENAI_TIMEOUT")
    @classmethod
    def _positive_timeout(cls, v: float) -> float:
        if v <= 0:
            raise ValueError(f"timeout must be > 0, got {v!r}")
        return float(v)

    @model_validator(mode="after")
    def _check_required_and_set_fallbacks(self) -> "AppConfig":
        """HIS / MR_PAGE 必填；缺 HIS_NOTE_API_URL 或 MR_PAGE_API_URL 直接抛 ConfigError。

        CMS_FETCH_URL 空 → 走 fixture + 设 cms_fallback_active=True
        OPENAI_* 任一为空 → 设 model_fallback_active=True（4 变量全空也仅警告）
        """
        errors: list[str] = []
        if not self.HIS_NOTE_API_URL.strip():
            errors.append("HIS_NOTE_API_URL 是必填项（编码员无 HIS 数据将无法开始审核）")
        if not self.MR_PAGE_API_URL.strip():
            errors.append(
                "MR_PAGE_API_URL 是必填项（核心写库链路：病案首页库 POST 提交端点缺失将无法落库）"
            )
        if errors:
            raise ConfigError("; ".join(errors))

        # CMS / OPENAI_*：空仅警告
        if not self.CMS_FETCH_URL.strip():
            self.cms_fallback_active = True
            warnings.warn(
                "CMS_FETCH_URL 未配置 — 字典抓取将回退到 tests/fixtures/dict/ 本地替身",
                stacklevel=2,
            )

        openai_blank = (
            not self.OPENAI_BASE_URL.strip()
            or not self.OPENAI_API_KEY.strip()
            or not self.OPENAI_MODEL.strip()
            or not str(self.OPENAI_TIMEOUT).strip()
        )
        # 注意：OPENAI_TIMEOUT 总是有默认值（30.0），所以这里只检查前三项
        openai_effectively_unset = (
            not self.OPENAI_BASE_URL.strip() or not self.OPENAI_API_KEY.strip()
        )
        if openai_blank or openai_effectively_unset:
            self.model_fallback_active = True
            warnings.warn(
                "OPENAI_* 任一关键变量为空 — ModelGateway.available()=False，"
                "locate 走 DictClient.search() + verify 规则守门 + assign 纯人工",
                stacklevel=2,
            )

        return self

    # ---- 派生属性 ----

    @property
    def is_model_available(self) -> bool:
        """ModelGateway 是否可调用。OPENAI_BASE_URL + OPENAI_API_KEY 同时非空才 True。"""
        return bool(self.OPENAI_BASE_URL.strip()) and bool(self.OPENAI_API_KEY.strip())

    @property
    def dict_dir_path(self) -> Path:
        return Path(self.DICT_VERSION_DIR).resolve()

    def redact(self) -> dict[str, str]:
        """对外只读视图（用于 /api/diagnostics 等）；凭据位全部打码。"""
        return {
            "HIS_NOTE_API_URL": self.HIS_NOTE_API_URL,
            "HIS_NOTE_API_KEY": "***REDACTED***",
            "HIS_NOTE_API_TIMEOUT": str(self.HIS_NOTE_API_TIMEOUT),
            "CMS_FETCH_URL": self.CMS_FETCH_URL or "(empty → fixture)",
            "DICT_VERSION_DIR": self.DICT_VERSION_DIR,
            "MR_PAGE_API_URL": self.MR_PAGE_API_URL,
            "MR_PAGE_API_TOKEN": "***REDACTED***",
            "MR_PAGE_API_TIMEOUT": str(self.MR_PAGE_API_TIMEOUT),
            "OPENAI_BASE_URL": self.OPENAI_BASE_URL or "(empty → fallback)",
            "OPENAI_API_KEY": "***REDACTED***",
            "OPENAI_MODEL": self.OPENAI_MODEL,
            "OPENAI_TIMEOUT": str(self.OPENAI_TIMEOUT),
            "cms_fallback_active": str(self.cms_fallback_active),
            "model_fallback_active": str(self.model_fallback_active),
        }


class ConfigError(ValueError):
    """启动时配置校验失败 — 必填凭据位缺失。"""


# ---- 全局懒加载实例 ----

@lru_cache(maxsize=1)
def get_app_config() -> AppConfig:
    """全局单例；首次调用时构造（可能抛 ConfigError）。"""
    return AppConfig()  # type: ignore[call-arg]


def reset_app_config_cache() -> None:
    """测试辅助：清掉 lru_cache，使下次 get_app_config() 重新读取环境变量。"""
    get_app_config.cache_clear()


__all__ = [
    "AppConfig",
    "ConfigError",
    "get_app_config",
    "reset_app_config_cache",
]
