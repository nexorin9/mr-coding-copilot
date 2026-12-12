"""病案首页协同审核工作台（mr-coding-copilot）。

业务对象：医院编码员日频提交的住院病案首页审核与编码敲定。
核心机制：4 Agent 反转为人审 UI（analyse / locate / verify / assign）+ SSE 实时推送 +
强结构化输出 + 国家医保版 ICD 字典版本管理 + 真实写病案首页库 + AuditLog 审计链。

安全边界：不落患者姓名 / 身份证 / 联系电话等可识别明细；模型输出仅供编码员参考，
最终码由编码员在 UI 第 4 栏敲定；不自动签名或代签。
"""

from __future__ import annotations

__version__ = "0.1.0"

# 集中入口：让 `from mr_coding_copilot import AppConfig, ConfigError, get_app_config, ModelGateway, ...` 一次到位。
# get_app_config() 是延迟构造（首次调用才读环境变量 + 校验），方便测试 monkeypatch。
from .config import AppConfig, ConfigError, get_app_config, reset_app_config_cache
from .model_gateway import (
    ModelError,
    ModelGateway,
    ModelResponseParseError,
    ModelTimeoutError,
    ModelUnavailableError,
)

__all__ = [
    "__version__",
    "AppConfig",
    "ConfigError",
    "get_app_config",
    "reset_app_config_cache",
    "ModelGateway",
    "ModelError",
    "ModelUnavailableError",
    "ModelTimeoutError",
    "ModelResponseParseError",
]
