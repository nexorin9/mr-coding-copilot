"""配置加载（AppConfig）的单元测试。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mr_coding_copilot.config import (
    AppConfig,
    ConfigError,
    get_app_config,
    reset_app_config_cache,
)


# 每次测试都清掉缓存（conftest 里 autouse _default_env 会先 setenv，再调 get_app_config）
@pytest.fixture(autouse=True)
def _clear_cfg_cache():
    reset_app_config_cache()
    yield
    reset_app_config_cache()


class TestAppConfigHappyPath:
    """全部凭据位都有值 → AppConfig 构造成功，无 fallback。"""

    def test_full_env_loads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CMS_FETCH_URL", "https://cms.example/icd.zip")
        monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")

        cfg = AppConfig()  # type: ignore[call-arg]

        assert cfg.HIS_NOTE_API_URL == "https://his.test.local/note"
        assert cfg.HIS_NOTE_API_KEY == "test-his-key"
        assert cfg.MR_PAGE_API_URL == "https://mrpage.test.local/cases"
        assert cfg.MR_PAGE_API_TOKEN == "test-mr-token"
        assert cfg.cms_fallback_active is False
        assert cfg.model_fallback_active is False
        assert cfg.is_model_available is True

    def test_default_test_fixtures_resolved(self) -> None:
        """conftest 默认 env：HIS + MR_PAGE 都齐，CMS 与 OPENAI_* 留空。"""
        cfg = AppConfig()  # type: ignore[call-arg]

        assert cfg.HIS_NOTE_API_TIMEOUT == 10.0
        assert cfg.MR_PAGE_API_TIMEOUT == 15.0
        assert cfg.DICT_VERSION_DIR.endswith("/")
        assert cfg.dict_dir_path.is_absolute()


class TestAppConfigRequiredFields:
    """HIS_NOTE_API_URL 或 MR_PAGE_API_URL 缺失 → 抛 ConfigError（pydantic 包裹为 ValidationError）。"""

    def test_his_url_missing_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("HIS_NOTE_API_URL", raising=False)
        monkeypatch.setenv("MR_PAGE_API_URL", "https://mrpage.test.local/cases")
        # pydantic v2 把 model_validator 抛的 ValueError 裹成 ValidationError
        with pytest.raises((ConfigError, ValidationError)) as exc_info:
            AppConfig()  # type: ignore[call-arg]
        assert "HIS_NOTE_API_URL" in str(exc_info.value)

    def test_mr_page_url_missing_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HIS_NOTE_API_URL", "https://his.test.local/note")
        monkeypatch.delenv("MR_PAGE_API_URL", raising=False)
        with pytest.raises((ConfigError, ValidationError)) as exc_info:
            AppConfig()  # type: ignore[call-arg]
        assert "MR_PAGE_API_URL" in str(exc_info.value)

    def test_both_missing_raises_combined_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("HIS_NOTE_API_URL", raising=False)
        monkeypatch.delenv("MR_PAGE_API_URL", raising=False)
        with pytest.raises((ConfigError, ValidationError)) as exc_info:
            AppConfig()  # type: ignore[call-arg]
        msg = str(exc_info.value)
        assert "HIS_NOTE_API_URL" in msg
        assert "MR_PAGE_API_URL" in msg


class TestAppConfigOptionalFallbacks:
    """CMS / OPENAI_* 缺失仅警告，构造成功 + 设 fallback flag。"""

    def test_cms_empty_triggers_fixture_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CMS_FETCH_URL", "")
        with pytest.warns(UserWarning, match="CMS_FETCH_URL"):
            cfg = AppConfig()  # type: ignore[call-arg]
        assert cfg.cms_fallback_active is True

    def test_openai_empty_triggers_model_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "")
        monkeypatch.setenv("OPENAI_API_KEY", "")
        with pytest.warns(UserWarning, match="OPENAI_"):
            cfg = AppConfig()  # type: ignore[call-arg]
        assert cfg.model_fallback_active is True
        assert cfg.is_model_available is False

    def test_openai_partial_triggers_model_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """仅 OPENAI_BASE_URL 有值，OPENAI_API_KEY 空 → 仍 fallback。"""
        monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "")
        with pytest.warns(UserWarning, match="OPENAI_"):
            cfg = AppConfig()  # type: ignore[call-arg]
        assert cfg.model_fallback_active is True
        assert cfg.is_model_available is False

    def test_openai_key_only_without_url_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-key")
        with pytest.warns(UserWarning, match="OPENAI_"):
            cfg = AppConfig()  # type: ignore[call-arg]
        assert cfg.model_fallback_active is True


class TestAppConfigValidators:
    """timeout / dict dir 字段约束。"""

    def test_dict_dir_appends_trailing_slash(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DICT_VERSION_DIR", "/tmp/dict-no-slash")
        cfg = AppConfig()  # type: ignore[call-arg]
        assert cfg.DICT_VERSION_DIR.endswith("/")

    def test_dict_dir_empty_uses_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DICT_VERSION_DIR", "")
        cfg = AppConfig()  # type: ignore[call-arg]
        assert cfg.DICT_VERSION_DIR == "./var/dict/"

    def test_dict_dir_whitespace_only_uses_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DICT_VERSION_DIR", "   ")
        cfg = AppConfig()  # type: ignore[call-arg]
        assert cfg.DICT_VERSION_DIR == "./var/dict/"

    def test_his_timeout_zero_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HIS_NOTE_API_TIMEOUT", "0")
        with pytest.raises(ValueError):
            AppConfig()  # type: ignore[call-arg]

    def test_his_timeout_negative_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HIS_NOTE_API_TIMEOUT", "-1")
        with pytest.raises(ValueError):
            AppConfig()  # type: ignore[call-arg]


class TestAppConfigRedact:
    """redact() 必须把所有 *TOKEN/*KEY 凭据位打码 — 防诊断接口泄漏。"""

    def test_redact_masks_tokens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
        cfg = AppConfig()  # type: ignore[call-arg]
        red = cfg.redact()
        assert red["HIS_NOTE_API_KEY"] == "***REDACTED***"
        assert red["MR_PAGE_API_TOKEN"] == "***REDACTED***"
        assert red["OPENAI_API_KEY"] == "***REDACTED***"
        # 非凭据位保留
        assert red["HIS_NOTE_API_URL"] == "https://his.test.local/note"
        assert red["OPENAI_MODEL"] == "gpt-4o-mini"

    def test_redact_empty_openai_marks_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "")
        monkeypatch.setenv("OPENAI_API_KEY", "")
        with pytest.warns(UserWarning):
            cfg = AppConfig()  # type: ignore[call-arg]
        red = cfg.redact()
        assert "fallback" in red["OPENAI_BASE_URL"]


class TestGetAppConfigSingleton:
    """lru_cache 单例行为 + 可被显式 reset。"""

    def test_get_app_config_returns_same_instance(self) -> None:
        a = get_app_config()
        b = get_app_config()
        assert a is b

    def test_reset_app_config_cache_reloads_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 第一次构造：model_fallback_active=True（OPENAI_* 全空）
        first = get_app_config()
        assert first.model_fallback_active is True

        # 改了 env 但不 reset
        monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-new")
        monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")
        still_first = get_app_config()
        assert still_first is first  # 缓存命中，旧值

        # reset 后重新构造：读到新 env
        reset_app_config_cache()
        second = get_app_config()
        assert second is not first
        assert second.model_fallback_active is False
        assert second.is_model_available is True
