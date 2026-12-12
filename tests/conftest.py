"""全局 pytest 配置 + fixtures。

本文件提供 4 个全局 fixture（供 unit / integration / e2e 共用）：

=================  =====================================================
fixture            内容
=================  =====================================================
``case_batch``     50 份脱敏病案首页 payload（``tests/fixtures/cases/C001..C050.json``），
                   按 ``case_id`` 升序；元素是原始 JSON dict，调用
                   ``MRPage(**case)`` 即可做 schema 校验。
``notes_batch``    100 段病程 4 段文本（``tests/fixtures/notes/C001_note..C100_note.json``），
                   key = ``case_id``（C001..C100），value = 原始 JSON dict。
``dict_v1``        200 条 ICD-10-CM 字典 payload
                   （``tests/fixtures/dict/nhsa_icd10_v2026.json``），
                   顶层含 ``version`` / ``发文字号`` / ``entries``。
``audit_db_tmp``   每次测试独立的临时 SQLite 审计库路径（``tmp_path``）。
=================  =====================================================

外加一个 autouse 的 ``_default_env``：把所有外部系统地址指向**不可达的占位
域名**，确保单元/集成测试永远不会误连真实 HIS / 病案首页库 / CMS 字典服务。
端到端测试要真连的，由 ``tests/e2e/conftest.py`` 里的 mock 服务器覆盖。

唯一硬红线
----------
所有 fixture 数据**不含**患者姓名 / 身份证 / 联系电话。校验命令::

    grep -r 'patient_name\\|id_card\\|phone' tests/fixtures/

必须无结果。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

# 让 `import mr_coding_copilot` 直接可解析（不必 install -e 也能在 src-layout 下测试）
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

# ---- fixture 目录 ----
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
CASES_DIR = FIXTURES_DIR / "cases"
NOTES_DIR = FIXTURES_DIR / "notes"
MR_PAGE_DIR = FIXTURES_DIR / "mr_page"
DICT_FIXTURE_PATH = FIXTURES_DIR / "dict" / "nhsa_icd10_v2026.json"

#: 病案首页 fixture 份数
EXPECTED_CASE_COUNT = 50
#: 病程 fixture 段数
EXPECTED_NOTE_COUNT = 100
#: ICD-10-CM 字典条数
EXPECTED_DICT_ENTRY_COUNT = 200

# 默认把所有外部网络关闭：真实 HIS / 病案首页库 / CMS 字典抓取一律走 mock；缺关键凭据时报错而不是 502
_DEFAULT_TEST_ENV = {
    "HIS_NOTE_API_URL": "https://his.test.local/note",
    "HIS_NOTE_API_KEY": "test-his-key",
    "MR_PAGE_API_URL": "https://mrpage.test.local/cases",
    "MR_PAGE_API_TOKEN": "test-mr-token",
    "DICT_VERSION_DIR": "/tmp/mr-coding-copilot-test/dict",
    # OPENAI_* 全部留空：测试 model_gateway 不可达降级路径
    "OPENAI_BASE_URL": "",
    "OPENAI_API_KEY": "",
    "OPENAI_MODEL": "",
    "OPENAI_TIMEOUT": "",
}


def _reset_config_cache() -> None:
    """清掉 :func:`get_app_config` 的 ``lru_cache``。

    ``get_app_config()`` 带 ``lru_cache(maxsize=1)``，测试里用
    ``monkeypatch.setenv`` 改了凭据位之后必须显式清缓存，否则读到的还是
    上一次缓存的旧配置。
    """
    from mr_coding_copilot.config import reset_app_config_cache

    reset_app_config_cache()


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(autouse=True)
def _default_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    """把外部系统地址指向不可达占位域名，并让配置缓存实时反映环境变量。"""
    for k, v in _DEFAULT_TEST_ENV.items():
        monkeypatch.setenv(k, v)
    _reset_config_cache()
    yield
    # monkeypatch 撤销环境变量后，缓存里可能还留着 mock 服务器的 URL；
    # 统一再清一次，避免污染后续用例。
    _reset_config_cache()


@pytest.fixture(scope="session")
def case_batch() -> list[dict[str, Any]]:
    """50 份脱敏病案首页 payload（按 ``case_id`` 升序）。

    每个元素是 ``tests/fixtures/cases/Cxxx.json`` 的原始 dict，字段集合与
    :class:`mr_coding_copilot.schemas.MRPage` 一致（17 个业务字段），可用
    ``MRPage(**case)`` 直接做 schema 校验。**不含**患者姓名 / 身份证 / 联系电话。
    """
    files = sorted(CASES_DIR.glob("C*.json"))
    if len(files) != EXPECTED_CASE_COUNT:
        raise AssertionError(
            f"期望 {EXPECTED_CASE_COUNT} 份病案首页 fixture，实收 {len(files)} 份"
        )
    batch = [_load_json(p) for p in files]
    ids = [c["case_id"] for c in batch]
    if len(set(ids)) != EXPECTED_CASE_COUNT:
        raise AssertionError("病案首页 fixture 的 case_id 必须唯一")
    return batch


@pytest.fixture(scope="session")
def notes_batch() -> dict[str, dict[str, Any]]:
    """100 段病程 4 段文本，key = ``case_id``（C001..C100）。

    value 是 ``tests/fixtures/notes/Cxxx_note.json`` 的原始 dict，字段与
    :class:`mr_coding_copilot.schemas.CaseNote` 一致：``discharge_summary`` /
    ``progress_note`` / ``surgery_note`` / ``exam_findings`` 四段文本 +
    ``fetched_at`` 抓取时间。

    注意：病程的 ``case_id`` 与病案首页**不一一对应**（C051..C100 没有对应
    病案首页），这是刻意的——端到端测试用它做「批量覆盖」与「查无此案」
    两条路径。
    """
    files = sorted(NOTES_DIR.glob("C*_note.json"))
    if len(files) != EXPECTED_NOTE_COUNT:
        raise AssertionError(
            f"期望 {EXPECTED_NOTE_COUNT} 段病程 fixture，实收 {len(files)} 段"
        )
    out: dict[str, dict[str, Any]] = {}
    for p in files:
        note = _load_json(p)
        out[note["case_id"]] = note
    if len(out) != EXPECTED_NOTE_COUNT:
        raise AssertionError("病程 fixture 的 case_id 必须唯一")
    return out


@pytest.fixture(scope="session")
def dict_v1() -> dict[str, Any]:
    """200 条 ICD-10-CM 字典 payload。

    顶层结构与 :class:`mr_coding_copilot.integrations.dict_client.DictClient`
    期望的落盘文件一致::

        {"version": "nhsa_icd10_v2026", "发文字号": "...", "entries": [200 条]}

    每条 entry 是 ``{"icd_code": "J00", "icd_name": "急性鼻咽炎（普通感冒）"}``。
    """
    payload = _load_json(DICT_FIXTURE_PATH)
    entries = payload.get("entries")
    if not isinstance(entries, list) or len(entries) != EXPECTED_DICT_ENTRY_COUNT:
        raise AssertionError(
            f"期望 {EXPECTED_DICT_ENTRY_COUNT} 条 ICD-10-CM 条目，"
            f"实收 {len(entries) if isinstance(entries, list) else 'N/A'}"
        )
    return payload


@pytest.fixture()
def audit_db_tmp(tmp_path: Path) -> Path:
    """临时审计库文件路径（每个用例独立，测试结束由 pytest 回收）。"""
    return tmp_path / "audit.db"
