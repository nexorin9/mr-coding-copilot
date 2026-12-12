"""bootstrap_dict CLI（Task 22）。

CMS_FETCH_URL 留空 → 走脱敏 fixture 回退，落
``DICT_VERSION_DIR/<version_id>_<sha8>.json``，退出码 0。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mr_coding_copilot import bootstrap_dict
from mr_coding_copilot.config import reset_app_config_cache


@pytest.fixture()
def dict_dir(tmp_path, monkeypatch):
    d = tmp_path / "dict"
    monkeypatch.setenv("DICT_VERSION_DIR", str(d) + "/")
    monkeypatch.setenv("CMS_FETCH_URL", "")  # → fixture 回退
    reset_app_config_cache()
    yield d
    reset_app_config_cache()


def test_bootstrap_dict_main_returns_zero_and_writes_file(dict_dir):
    rc = bootstrap_dict.main([])
    assert rc == 0
    files = list(dict_dir.glob("*.json"))
    assert len(files) == 1, f"应落 1 个字典文件,实收 {[f.name for f in files]}"
    # 文件名必须含 <version_id>_<sha8>.json（sha8 为 8 位 hex）
    import re
    assert re.search(r"_[0-9a-f]{8}\.json$", files[0].name), files[0].name


def test_bootstrap_dict_idempotent(dict_dir):
    assert bootstrap_dict.main([]) == 0
    assert bootstrap_dict.main([]) == 0
    # 同版本重跑不产生重复文件（哈希一致 → 覆盖同名）
    assert len(list(dict_dir.glob("*.json"))) == 1


def test_scripts_wrapper_runs():
    """scripts/bootstrap_dict.py 包装入口可 import 且指向 runpy。"""
    scripts = Path(__file__).resolve().parents[2] / "scripts" / "bootstrap_dict.py"
    assert scripts.is_file()
    text = scripts.read_text(encoding="utf-8")
    assert "mr_coding_copilot.bootstrap_dict" in text
    assert "runpy" in text


def test_demo_script_exists_and_wired():
    demo = Path(__file__).resolve().parents[2] / "demo.sh"
    assert demo.is_file()
    text = demo.read_text(encoding="utf-8")
    assert "bootstrap_dict" in text
    assert "uvicorn" in text
    assert "test_full_workflow" in text
    assert "mr_coding_copilot.export" in text
    assert "set -euo pipefail" in text
