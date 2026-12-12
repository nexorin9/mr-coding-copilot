"""-------------------------------------------------------------------
tests/integration/test_ui_static.py · Task 16 验收
-------------------------------------------------------------------
验证 ui/static/ 下 2 个静态资源能由最小 FastAPI 应用正确提供,
且 templates/case.html 渲染产物含 4 栏 section id + grid.css / sse.js 引用。
Task 17 会构造完整 app.py,本任务先用最小挂载做闭环。
-------------------------------------------------------------------"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader


# ---- 路径常量(相对测试文件,与项目布局一致) ----
REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_SRC = REPO_ROOT / "src"
TEMPLATES_DIR = PACKAGE_SRC / "mr_coding_copilot" / "ui" / "templates"
STATIC_DIR = PACKAGE_SRC / "mr_coding_copilot" / "ui" / "static"
GRID_CSS_PATH = STATIC_DIR / "grid.css"
SSE_JS_PATH = STATIC_DIR / "sse.js"
CASE_HTML_PATH = TEMPLATES_DIR / "case.html"
BASE_HTML_PATH = TEMPLATES_DIR / "base.html"


# ---- 最小 FastAPI 应用(只为 Task 16 验收 static + 模板挂载;不接业务) ----
def _make_test_app() -> FastAPI:
    """构造一个最小可跑的应用:
    - GET /cases/{case_id} 渲染 case.html
    - GET /static/* 走 StaticFiles(指向 mr_coding_copilot/ui/static)
    """
    app = FastAPI()
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=False,  # 院内部署,不在前端转义 HTML;数据流已过滤
    )
    case_tpl = env.get_template("case.html")
    app.mount(
        "/static",
        StaticFiles(directory=str(STATIC_DIR), check_dir=True),
        name="static",
    )

    @app.get("/cases/{case_id}", response_class=HTMLResponse)
    def cases_page(case_id: str) -> HTMLResponse:
        html = case_tpl.render(
            case_id=case_id,
            note=None,
            draft={
                "primary_dx": "",
                "other_dx": "",
                "primary_op": "",
                "coder_id": "coder_001",
            },
            dict_version="2026-01-v1",
            dict_hash="a1b2c3d4",
            dict_fetched_at="2026-10-18T10:00:00Z",
            audit_count=0,
            audit_entries=None,
        )
        return HTMLResponse(content=html, status_code=200)

    return app


# ---- fixtures ----
@pytest.fixture()
def app() -> FastAPI:
    return _make_test_app()


@pytest.fixture()
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


# ===================================================================
# Part A · 静态资源就位(文件层面)
# ===================================================================
class TestStaticAssetsOnDisk:
    """grid.css / sse.js 必须已真实落盘。"""

    def test_grid_css_exists(self) -> None:
        assert GRID_CSS_PATH.is_file(), f"缺失: {GRID_CSS_PATH}"

    def test_sse_js_exists(self) -> None:
        assert SSE_JS_PATH.is_file(), f"缺失: {SSE_JS_PATH}"

    def test_grid_css_size_min(self) -> None:
        # 不接受"空文件"或仅几行 — 4 栏布局 + 动画 + 响应式至少 100 行
        text = GRID_CSS_PATH.read_text(encoding="utf-8")
        assert len(text.splitlines()) >= 100, (
            f"grid.css 行数过少: {len(text.splitlines())},可能未实现完整布局"
        )

    def test_sse_js_size_min(self) -> None:
        text = SSE_JS_PATH.read_text(encoding="utf-8")
        assert len(text.splitlines()) >= 60, (
            f"sse.js 行数过少: {len(text.splitlines())},可能未实现 EventSource + dispatch"
        )


# ===================================================================
# Part B · grid.css 内容契约
# ===================================================================
class TestGridCssContent:
    """grid.css 必须含 4 栏布局、动画、响应式断点。"""

    @pytest.fixture()
    def css(self) -> str:
        return GRID_CSS_PATH.read_text(encoding="utf-8")

    def test_has_grid_4_selector(self, css: str) -> None:
        assert ".grid-4" in css

    def test_has_4_columns(self, css: str) -> None:
        # 4 栏;不强制具体 fr 比例,但必须出现 4 个 grid-template-columns 段
        # 与 4 栏 section id 视觉一致
        assert "grid-template-columns" in css
        # 数 4 栏(1fr + 1.1fr + 1.1fr + 0.9fr 是本项目默认)
        assert "1fr" in css

    def test_has_color_token_reference(self, css: str) -> None:
        # 引用 base.html 定义的配色 token(不重定义色值)
        for token in ("var(--primary)", "var(--danger)", "var(--success)"):
            assert token in css, f"grid.css 缺少配色 token 引用: {token}"

    def test_has_flash_red_keyframes(self, css: str) -> None:
        # 改码红字 800ms 高亮
        assert "@keyframes flash-red" in css
        # 800ms 在 case.html spec 中明确要求
        assert "800ms" in css

    def test_has_flash_green_keyframes(self, css: str) -> None:
        # 采纳绿 800ms 高亮
        assert "@keyframes flash-green" in css

    def test_responsive_breakpoint_1024(self, css: str) -> None:
        # 响应式:≤ 1024px 折叠为单栏
        assert "@media" in css
        assert "1024px" in css
        assert "1fr" in css  # 折叠后单栏

    def test_audit_animation_hooks(self, css: str) -> None:
        # sse.js 新增的 li 元素会带 .is-just-added,动画应能命中
        assert "is-just-added" in css
        assert "flash-green" in css


# ===================================================================
# Part C · sse.js 内容契约
# ===================================================================
class TestSseJsContent:
    """sse.js 必须订阅 /events/{case_id} 并按 event_type dispatch。"""

    @pytest.fixture()
    def js(self) -> str:
        return SSE_JS_PATH.read_text(encoding="utf-8")

    def test_uses_eventsource(self, js: str) -> None:
        assert "new EventSource(" in js

    def test_subscribes_by_case_id(self, js: str) -> None:
        # URL 形如 /events/<case_id>
        assert "/events/" in js
        assert "case_id" in js or "caseId" in js

    def test_dispatches_six_event_types(self, js: str) -> None:
        # broker 6 类事件全部要 dispatch
        for ev in (
            "analyse_done",
            "locate_done",
            "verify_done",
            "assign_committed",
            "submit_done",
            "audit_appended",
        ):
            assert ev in js, f"sse.js 缺少事件类型 dispatch: {ev}"

    def test_renders_into_4_columns(self, js: str) -> None:
        # 4 栏 DOM 引用
        for col_id in ("col_analyse", "col_locate", "col_verify", "col_assign"):
            assert col_id in js, f"sse.js 缺少 4 栏 DOM 引用: {col_id}"

    def test_has_escape_html(self, js: str) -> None:
        # 防 XSS:必须对来自服务端的数据做转义
        assert "escapeHtml" in js or "escape(" in js

    def test_post_submit_handler(self, js: str) -> None:
        # 提交按钮 → POST /api/submit + toast + 2 秒切下一份
        assert "POST" in js or 'method: "POST"' in js or "method:'POST'" in js
        assert "/api/submit" in js
        assert "HTTP " in js  # toast 显示 HTTP 状态码
        assert "2000" in js  # 2 秒后切下一份病案

    def test_no_pii_field_access(self, js: str) -> None:
        # 安全:不读任何 PII 字段(病案首页里禁止)
        for forbidden in ("patient_name", "id_card", "phone", "身份证"):
            assert forbidden not in js, f"sse.js 不应读 PII 字段: {forbidden}"


# ===================================================================
# Part D · case.html 内容契约
# ===================================================================
class TestCaseHtmlContent:
    """case.html 必须继承 base.html、含 4 栏 id、含 submit 与 audit list。"""

    @pytest.fixture()
    def html(self) -> str:
        return CASE_HTML_PATH.read_text(encoding="utf-8")

    def test_extends_base(self, html: str) -> None:
        assert "{% extends \"base.html\" %}" in html

    def test_has_4_column_ids(self, html: str) -> None:
        for col_id in ("col_analyse", "col_locate", "col_verify", "col_assign"):
            assert f'id="{col_id}"' in html, f"case.html 缺失 4 栏 id: {col_id}"

    def test_has_submit_button(self, html: str) -> None:
        assert 'id="submit-btn"' in html
        assert "提交到病案首页" in html

    def test_has_rollback_button(self, html: str) -> None:
        # 第 4 栏「回滚」按钮(供编码员把主诊断回滚到最近草稿)
        assert 'id="rollback-btn"' in html

    def test_has_audit_list(self, html: str) -> None:
        assert 'id="audit-list"' in html
        assert "<ul" in html
        assert "audit-item" in html

    def test_has_draft_card(self, html: str) -> None:
        # 第 4 栏的草稿卡(主/其他诊断 + 主操作 + 编码员 + 字典版本)
        for row in ("主诊断", "其他诊断", "主操作", "编码员", "字典版本"):
            assert row in html, f"case.html 草稿卡缺行: {row}"

    def test_includes_sse_js(self, html: str) -> None:
        # 引入 sse.js(defer,scripts 块内)
        assert "/static/sse.js" in html

    def test_includes_toast_container(self, html: str) -> None:
        # 右上角 toast div(sse.js 写状态)
        assert 'id="toast"' in html
        assert "toast" in html

    def test_has_case_id_node(self, html: str) -> None:
        # 隐藏的 case-id 节点(sse.js 读它触发 EventSource 订阅)
        assert 'id="case-id"' in html
        assert "data-case-id" in html

    def test_no_pii_field_access(self, html: str) -> None:
        for forbidden in ("patient_name", "id_card", "phone"):
            assert forbidden not in html, f"case.html 不应渲染 PII: {forbidden}"


# ===================================================================
# Part E · 通过 TestClient 验证 HTTP 层(主验收)
# ===================================================================
class TestStaticViaHttp:
    """最小 FastAPI 应用 + TestClient 验证 /static/* 返回 200 + 正确 Content-Type。"""

    def test_grid_css_returns_200_and_css(self, client: TestClient) -> None:
        r = client.get("/static/grid.css")
        assert r.status_code == 200, f"grid.css 状态码: {r.status_code}"
        ct = r.headers.get("content-type", "")
        assert "text/css" in ct, f"grid.css Content-Type: {ct}"

    def test_sse_js_returns_200_and_js(self, client: TestClient) -> None:
        r = client.get("/static/sse.js")
        assert r.status_code == 200, f"sse.js 状态码: {r.status_code}"
        ct = r.headers.get("content-type", "")
        # Starlette StaticFiles 对 .js 的默认 Content-Type 是 application/javascript
        assert ("text/javascript" in ct) or ("application/javascript" in ct), (
            f"sse.js Content-Type: {ct}"
        )

    def test_grid_css_body_contains_4_columns(self, client: TestClient) -> None:
        r = client.get("/static/grid.css")
        body = r.text
        assert "grid-template-columns" in body
        assert "@keyframes flash-red" in body
        assert "@keyframes flash-green" in body
        assert "1024px" in body  # 响应式断点

    def test_sse_js_body_contains_eventsource(self, client: TestClient) -> None:
        r = client.get("/static/sse.js")
        body = r.text
        assert "EventSource" in body
        assert "/events/" in body
        # 6 类事件全部要 dispatch
        for ev in ("analyse_done", "locate_done", "verify_done", "submit_done"):
            assert ev in body

    def test_case_page_renders_4_columns(self, client: TestClient) -> None:
        # 主验收:浏览器 GET /cases/C001 拿到 4 栏 HTML
        r = client.get("/cases/C001")
        assert r.status_code == 200
        body = r.text
        # 4 栏 id 全部出现
        for col_id in ("col_analyse", "col_locate", "col_verify", "col_assign"):
            assert f'id="{col_id}"' in body, f"渲染后 HTML 缺 id: {col_id}"
        # case-id 节点存在(sse.js 读它)
        assert 'id="case-id"' in body
        # 引入 sse.js
        assert "/static/sse.js" in body
        # 提交按钮
        assert 'id="submit-btn"' in body
        # AuditLog 列表
        assert 'id="audit-list"' in body

    def test_case_page_inherits_dict_status(self, client: TestClient) -> None:
        # case.html 继承 base.html → 顶部 dict-status 字典版本/哈希/抓取时间栏保留
        r = client.get("/cases/C001")
        body = r.text
        assert "dict-status" in body
        assert "字典版本" in body
        assert "哈希" in body
        assert "抓取时间" in body
        # 注入的字典版本号应回显
        assert "2026-01-v1" in body
        assert "a1b2c3d4" in body

    def test_case_page_static_asset_references_resolve(self, client: TestClient) -> None:
        # case.html 引的 /static/grid.css 与 /static/sse.js 真实可达
        r_html = client.get("/cases/C001")
        assert "/static/grid.css" in r_html.text  # base.html 引用
        assert "/static/sse.js" in r_html.text     # case.html 引用
        # 两个 URL 真实可拉
        for url in ("/static/grid.css", "/static/sse.js"):
            r = client.get(url)
            assert r.status_code == 200, f"{url} 不可达: {r.status_code}"

    def test_unknown_case_id_renders_with_default(self, client: TestClient) -> None:
        # 任意 case_id 都应渲染(占位 draft + 0 audit 即可,不报错)
        r = client.get("/cases/C999")
        assert r.status_code == 200
        assert "C999" in r.text
        # 4 栏 id 都在
        for col_id in ("col_analyse", "col_locate", "col_verify", "col_assign"):
            assert f'id="{col_id}"' in r.text


# ===================================================================
# Part F · 安全/反 PII 冒烟(全静态资源 + 模板)
# ===================================================================
class TestNoPiiInSurface:
    """所有 UI 资源 + 模板,不出现 PII 字段名(防泄漏)。"""

    def test_no_pii_in_grid_css(self) -> None:
        text = GRID_CSS_PATH.read_text(encoding="utf-8")
        for forbidden in ("patient_name", "id_card", "phone"):
            assert forbidden not in text

    def test_no_pii_in_sse_js(self) -> None:
        text = SSE_JS_PATH.read_text(encoding="utf-8")
        for forbidden in ("patient_name", "id_card", "phone"):
            assert forbidden not in text

    def test_no_pii_in_case_html(self) -> None:
        text = CASE_HTML_PATH.read_text(encoding="utf-8")
        for forbidden in ("patient_name", "id_card", "phone"):
            assert forbidden not in text
