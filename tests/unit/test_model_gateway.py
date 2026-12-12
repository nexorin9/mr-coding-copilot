"""ModelGateway 的单元测试 — mock httpx，覆盖：可用性 / 正常响应 / 超时 / 解析失败 / 审计。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from mr_coding_copilot.config import AppConfig, reset_app_config_cache
from mr_coding_copilot.model_gateway import (
    ModelGateway,
    ModelResponseParseError,
    ModelTimeoutError,
    ModelUnavailableError,
)
from mr_coding_copilot.schemas import AgentAttribution, AuditLogEntry


# ---------------------------------------------------------------------------
# 通用 fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clear_cfg_cache():
    reset_app_config_cache()
    yield
    reset_app_config_cache()


def _build_cfg(
    monkeypatch: pytest.MonkeyPatch,
    *,
    base_url: str = "https://llm.example/v1",
    api_key: str = "sk-test-key",
    model: str = "gpt-4o-mini",
    timeout: str = "30",
) -> AppConfig:
    """构造一份 OPENAI_* 全配齐的 AppConfig。"""
    monkeypatch.setenv("HIS_NOTE_API_URL", "https://his.test.local/note")
    monkeypatch.setenv("HIS_NOTE_API_KEY", "test-his-key")
    monkeypatch.setenv("MR_PAGE_API_URL", "https://mrpage.test.local/cases")
    monkeypatch.setenv("MR_PAGE_API_TOKEN", "test-mr-token")
    monkeypatch.setenv("DICT_VERSION_DIR", "/tmp/mr-coding-copilot-test/dict")
    monkeypatch.setenv("OPENAI_BASE_URL", base_url)
    monkeypatch.setenv("OPENAI_API_KEY", api_key)
    monkeypatch.setenv("OPENAI_MODEL", model)
    monkeypatch.setenv("OPENAI_TIMEOUT", timeout)
    return AppConfig()  # type: ignore[call-arg]


def _openai_response(content_dict: dict[str, Any], prompt_tokens: int = 10, completion_tokens: int = 5) -> dict[str, Any]:
    """构造一段合法的 OpenAI chat/completions 响应。"""
    return {
        "id": "chatcmpl-test-001",
        "object": "chat.completion",
        "model": "gpt-4o-mini",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": json.dumps(content_dict, ensure_ascii=False),
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


# ---------------------------------------------------------------------------
# 1) 可用性 / 降级（4 变量全空 或 任一关键缺）
# ---------------------------------------------------------------------------

class TestModelGatewayAvailability:
    """4 关键变量检查：缺一即降级。"""

    def test_all_openai_empty_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """conftest 默认 env：OPENAI_* 全空 → available()=False。"""
        gw = ModelGateway()
        assert gw.is_available is False
        assert gw.available() is False
        assert gw.base_url == ""
        assert gw.api_key == ""

    def test_openai_url_only_still_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """仅 OPENAI_BASE_URL 有值、API_KEY 空 → 仍不可用。"""
        monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "")
        monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")
        with pytest.warns(UserWarning):
            gw = ModelGateway()
        assert gw.available() is False

    def test_openai_key_only_still_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """仅 OPENAI_API_KEY 有值、BASE_URL 空 → 仍不可用。"""
        monkeypatch.setenv("OPENAI_BASE_URL", "")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        with pytest.warns(UserWarning):
            gw = ModelGateway()
        assert gw.available() is False

    def test_unavailable_raises_on_chat(self) -> None:
        """不可达时 chat() 抛 ModelUnavailableError，**不**静默返回空。"""
        gw = ModelGateway()
        with pytest.raises(ModelUnavailableError) as exc_info:
            import asyncio
            asyncio.run(
                gw.chat([{"role": "user", "content": "hi"}], agent_attribution="analyse")
            )
        assert "OPENAI_BASE_URL" in str(exc_info.value) or "OPENAI_API_KEY" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 2) 正常路径（mock httpx）
# ---------------------------------------------------------------------------

class TestModelGatewayHappyPath:
    """OPENAI_* 配齐 + mock /chat/completions 返回 200 + 合法 JSON。"""

    @pytest.mark.asyncio
    @respx.mock
    async def test_chat_returns_parsed_dict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json=_openai_response({"icd_code": "E11.9", "icd_name": "2 型糖尿病"}),
            )
        )
        gw = ModelGateway(config=cfg)
        result = await gw.chat(
            [{"role": "user", "content": "出院诊断"}],
            agent_attribution="locate",
        )
        assert result == {"icd_code": "E11.9", "icd_name": "2 型糖尿病"}

    @pytest.mark.asyncio
    @respx.mock
    async def test_chat_sends_bearer_and_json_object(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """请求头必须含 Bearer；body 必须含 response_format={type: json_object}。"""
        cfg = _build_cfg(monkeypatch)
        route = respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_openai_response({"ok": True}))
        )
        gw = ModelGateway(config=cfg)
        await gw.chat(
            [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            agent_attribution="verify",
        )
        assert route.called
        request = route.calls.last.request
        # 鉴权
        assert request.headers["authorization"] == "Bearer sk-test-key"
        assert request.headers["content-type"] == "application/json"
        # body
        body = json.loads(request.content)
        assert body["model"] == "gpt-4o-mini"
        assert body["response_format"] == {"type": "json_object"}
        assert len(body["messages"]) == 2
        assert body["messages"][0]["role"] == "system"

    @pytest.mark.asyncio
    @respx.mock
    async def test_chat_model_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """传 model= 时用传入的，否则用 self.model。"""
        cfg = _build_cfg(monkeypatch)
        route = respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_openai_response({"ok": True}))
        )
        gw = ModelGateway(config=cfg)
        await gw.chat(
            [{"role": "user", "content": "x"}],
            agent_attribution="analyse",
            model="claude-3-5-sonnet",
        )
        body = json.loads(route.calls.last.request.content)
        assert body["model"] == "claude-3-5-sonnet"

    @pytest.mark.asyncio
    @respx.mock
    async def test_chat_timeout_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """传 timeout= 时用传入的，否则用 self.timeout_s。"""
        cfg = _build_cfg(monkeypatch, timeout="30")
        # mock 立刻抛 TimeoutException
        respx.post("https://llm.example/v1/chat/completions").mock(
            side_effect=httpx.TimeoutException("simulated timeout")
        )
        gw = ModelGateway(config=cfg)
        with pytest.raises(ModelTimeoutError):
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="analyse",
                timeout=5.0,
            )


# ---------------------------------------------------------------------------
# 3) 失败路径 — 超时 / 不可达 / 解析失败
# ---------------------------------------------------------------------------

class TestModelGatewayFailurePaths:
    """httpx 异常 / 非 2xx / 响应非 JSON 都不静默。"""

    @pytest.mark.asyncio
    @respx.mock
    async def test_timeout_raises_model_timeout_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            side_effect=httpx.TimeoutException("read timeout")
        )
        gw = ModelGateway(config=cfg)
        with pytest.raises(ModelTimeoutError) as exc_info:
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="locate",
            )
        assert "30" in str(exc_info.value) or "超时" in str(exc_info.value)

    @pytest.mark.asyncio
    @respx.mock
    async def test_connect_error_raises_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            side_effect=httpx.ConnectError("simulated connect fail")
        )
        gw = ModelGateway(config=cfg)
        with pytest.raises(ModelUnavailableError):
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="locate",
            )

    @pytest.mark.asyncio
    @respx.mock
    async def test_5xx_raises_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(503, json={"error": "service unavailable"})
        )
        gw = ModelGateway(config=cfg)
        with pytest.raises(ModelUnavailableError) as exc_info:
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="locate",
            )
        assert "503" in str(exc_info.value)

    @pytest.mark.asyncio
    @respx.mock
    async def test_401_raises_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(401, json={"error": "invalid api key"})
        )
        gw = ModelGateway(config=cfg)
        with pytest.raises(ModelUnavailableError):
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="locate",
            )

    @pytest.mark.asyncio
    @respx.mock
    async def test_non_json_response_raises_parse_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, text="<html>not json</html>")
        )
        gw = ModelGateway(config=cfg)
        with pytest.raises(ModelResponseParseError):
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="locate",
            )

    @pytest.mark.asyncio
    @respx.mock
    async def test_missing_choices_raises_parse_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"id": "x"})  # 缺 choices
        )
        gw = ModelGateway(config=cfg)
        with pytest.raises(ModelResponseParseError):
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="locate",
            )

    @pytest.mark.asyncio
    @respx.mock
    async def test_content_not_json_string_raises_parse_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"role": "assistant", "content": "not a json string"}}
                    ]
                },
            )
        )
        gw = ModelGateway(config=cfg)
        with pytest.raises(ModelResponseParseError):
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="locate",
            )

    @pytest.mark.asyncio
    @respx.mock
    async def test_parsed_result_must_be_dict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """content 是合法 JSON 但顶层是 list 而不是 dict → 解析失败。"""
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"role": "assistant", "content": json.dumps([1, 2, 3])}}
                    ]
                },
            )
        )
        gw = ModelGateway(config=cfg)
        with pytest.raises(ModelResponseParseError):
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="locate",
            )

    @pytest.mark.asyncio
    @respx.mock
    async def test_content_already_dict_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """content 已经是 dict（少数代理会预处理）→ 也接受。"""
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": {"k": "v"}}}]},
            )
        )
        gw = ModelGateway(config=cfg)
        result = await gw.chat(
            [{"role": "user", "content": "x"}],
            agent_attribution="locate",
        )
        assert result == {"k": "v"}


# ---------------------------------------------------------------------------
# 4) 审计 hook
# ---------------------------------------------------------------------------

class _FakeAuditLog:
    """简单 append 收集器：供 ModelGateway 注入测试。"""

    def __init__(self) -> None:
        self.entries: list[AuditLogEntry] = []

    def append(self, entry: AuditLogEntry) -> None:
        self.entries.append(entry)


class TestModelGatewayAudit:
    """成功调用追加 AuditLogEntry；audit_log=None 不崩。"""

    @pytest.mark.asyncio
    @respx.mock
    async def test_successful_call_appends_audit_entry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json=_openai_response(
                    {"icd_code": "I10"}, prompt_tokens=42, completion_tokens=7
                ),
            )
        )
        audit = _FakeAuditLog()
        gw = ModelGateway(config=cfg, audit_log=audit)
        await gw.chat(
            [{"role": "user", "content": "x"}],
            agent_attribution="verify",
        )
        assert len(audit.entries) == 1
        entry = audit.entries[0]
        assert entry.agent_attribution == "verify"
        assert "gpt-4o-mini" in entry.reason
        assert "prompt_tokens=42" in entry.reason
        assert "completion_tokens=7" in entry.reason
        assert entry.who == "model_gateway"
        assert entry.case_id == "-"

    @pytest.mark.asyncio
    @respx.mock
    async def test_failed_call_does_not_audit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """失败路径（超时/解析失败）不追加审计。"""
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            side_effect=httpx.TimeoutException("simulated")
        )
        audit = _FakeAuditLog()
        gw = ModelGateway(config=cfg, audit_log=audit)
        with pytest.raises(ModelTimeoutError):
            await gw.chat(
                [{"role": "user", "content": "x"}],
                agent_attribution="locate",
            )
        assert audit.entries == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_no_audit_log_does_not_crash(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """audit_log 不传 → 调试日志 + 主流程照常工作。"""
        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_openai_response({"ok": 1}))
        )
        gw = ModelGateway(config=cfg, audit_log=None)
        result = await gw.chat(
            [{"role": "user", "content": "x"}],
            agent_attribution="analyse",
        )
        assert result == {"ok": 1}

    @pytest.mark.asyncio
    @respx.mock
    async def test_audit_append_failure_does_not_break_main_flow(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """audit.append 自身抛错时 — 主流程不应受牵连。"""

        class _BrokenAuditLog:
            def append(self, entry: AuditLogEntry) -> None:
                raise RuntimeError("disk full")

        cfg = _build_cfg(monkeypatch)
        respx.post("https://llm.example/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_openai_response({"ok": 1}))
        )
        gw = ModelGateway(config=cfg, audit_log=_BrokenAuditLog())
        # 不应抛
        result = await gw.chat(
            [{"role": "user", "content": "x"}],
            agent_attribution="analyse",
        )
        assert result == {"ok": 1}


# ---------------------------------------------------------------------------
# 5) 输入校验
# ---------------------------------------------------------------------------

class TestModelGatewayInputValidation:
    """messages 形状校验。"""

    @pytest.mark.asyncio
    async def test_empty_messages_raises_value_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = _build_cfg(monkeypatch)
        gw = ModelGateway(config=cfg)
        with pytest.raises(ValueError):
            await gw.chat([], agent_attribution="analyse")

    @pytest.mark.asyncio
    async def test_messages_not_list_raises_value_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _build_cfg(monkeypatch)
        gw = ModelGateway(config=cfg)
        with pytest.raises(ValueError):
            await gw.chat("not a list", agent_attribution="analyse")  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_messages_item_missing_role_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _build_cfg(monkeypatch)
        gw = ModelGateway(config=cfg)
        with pytest.raises(ValueError):
            await gw.chat(
                [{"content": "no role"}],  # type: ignore[list-item]
                agent_attribution="analyse",
            )
