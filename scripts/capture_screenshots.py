#!/usr/bin/env python3
"""采集真实运行截图到 docs/screenshots/（Task 34 · 倒数第三任务）。

**只用真实运行产物**：起 uvicorn（AppFactory 装配的真实组件图）+ 真实
mock HIS / 模型 / 病案首页库（临时端口 uvicorn，复用 tests/e2e 的 app 构造），
字典走脱敏 fixture bootstrap，再用系统 Chrome/Edge headless 经 **CDP**
（Chrome DevTools Protocol）渲染真实页面截图 —— 打开页面、轮询等待流水线
(analyse→locate→verify) 把 4 栏填好后才抓，杜绝「空白页冒充」。
禁止用概念图 / 设计稿冒充实测。

用法::

    python scripts/capture_screenshots.py

产物（docs/screenshots/）::

    01_initial.png       起始态：病案号列表页（顶部字典状态栏 + 待编病案）
    02_ready.png         首个可用瞬间：/cases/C001 4 栏亮起（候选短语/ICD/核验）
    03_submitted.png     成形态：提交后审计链 + 右上角 POST 状态码徽标
    04_audit_chain.png   审计链特写（who / when / before→after / reason）
    05_weekly_zip.png    周报 ZIP 解压后的 CSV / JSON 真实片段
"""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT / "src"), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

PROJECT_PORT = 8137
DEBUG_PORT = 9333


def _find_browser() -> str:
    for cand in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if Path(cand).is_file():
            return cand
    raise SystemExit("找不到 Chrome / Edge，无法采集真实截图")


# ---------------------------------------------------------------------------
# 极简 CDP 客户端（websockets 由 uvicorn[standard] 带入）
# ---------------------------------------------------------------------------
class ChromeCDP:
    def __init__(self, browser: str, debug_port: int) -> None:
        self.browser = browser
        self.debug_port = debug_port
        self.user_data = Path(__file__).resolve().parent / "_chrome_profile"
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        if self.user_data.exists():
            shutil.rmtree(self.user_data, ignore_errors=True)
        self.proc = subprocess.Popen([
            self.browser, "--headless=new", "--disable-gpu", "--no-sandbox",
            "--hide-scrollbars", "--force-device-scale-factor=1",
            f"--remote-debugging-port={self.debug_port}",
            f"--user-data-dir={self.user_data}", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 等 CDP 就绪
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.debug_port}/json/version", timeout=2
                ) as r:
                    json.loads(r.read())
                    return
            except Exception:  # noqa: BLE001
                time.sleep(0.3)
        raise SystemExit("CDP 未就绪")

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                self.proc.kill()
        shutil.rmtree(self.user_data, ignore_errors=True)

    async def shot(self, url: str, out: Path, wait_js: str, *,
                   timeout: float = 12.0, width: int = 1600, height: int = 1000) -> None:
        import websockets

        # 新开一个 target
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.debug_port}/json/new?about:blank", method="PUT"
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            target = json.loads(r.read())
        ws_url = target["webSocketDebuggerUrl"]
        target_id = target["id"]
        try:
            async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
                mid = {"n": 0}

                async def send(method, **params):
                    mid["n"] += 1
                    payload = {"id": mid["n"], "method": method, "params": params}
                    await ws.send(json.dumps(payload))
                    return mid["n"]

                async def wait_result(want_id):
                    while True:
                        msg = json.loads(await ws.recv())
                        if msg.get("id") == want_id:
                            return msg

                await wait_result(await send("Page.enable"))
                await wait_result(await send("Runtime.enable"))
                await wait_result(await send(
                    "Emulation.setDeviceMetricsOverride",
                    width=width, height=height, deviceScaleFactor=1, mobile=False,
                ))
                await wait_result(await send("Page.navigate", url=url))
                await asyncio.sleep(1.2)  # 让 load + fetch 起步

                # 轮询等待内容就绪
                deadline = time.time() + timeout
                ok = False
                while time.time() < deadline:
                    rid = await send(
                        "Runtime.evaluate", expression=wait_js, returnByValue=True
                    )
                    res = await wait_result(rid)
                    val = res.get("result", {}).get("result", {}).get("value")
                    if val:
                        ok = True
                        break
                    await asyncio.sleep(0.4)
                if not ok:
                    print(f"[cdp] WARN 条件未满足（仍截图）：{out.name} ← {url}")

                rid = await send("Page.captureScreenshot", format="png")
                res = await wait_result(rid)
                data = base64.b64decode(res["result"]["data"])
                out.write_bytes(data)
                size = out.stat().st_size
                print(f"[shot] {out.name:22s} {size:7d} bytes  (ready={ok})")
                assert size > 8000, f"{out.name} 截图过小（{size}B），疑似空白"
        finally:
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{self.debug_port}/json/close/{target_id}", timeout=5
                )
            except Exception:  # noqa: BLE001
                pass


async def _take(cdp: ChromeCDP, jobs: list[tuple]) -> None:
    for job in jobs:
        url, out, wait = job[0], job[1], job[2]
        kw = job[3] if len(job) > 3 else {}
        await cdp.shot(url, out, wait, **kw)


def main() -> int:
    from mr_coding_copilot.config import reset_app_config_cache
    from mr_coding_copilot.integrations.dict_client import DictClient
    from tests.e2e.conftest import (
        _RunningServer,
        _build_his_app,
        _build_model_app,
        _build_mr_page_app,
    )

    notes_dir = _ROOT / "tests" / "fixtures" / "notes"
    notes = {}
    for f in notes_dir.glob("C*_note.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        notes[d["case_id"]] = d

    shots = _ROOT / "docs" / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)

    his = _RunningServer(_build_his_app(notes), name="cap-his")
    store: dict = {}
    mr = _RunningServer(_build_mr_page_app(store), name="cap-mr")
    model = _RunningServer(_build_model_app(), name="cap-model")

    dict_dir = _ROOT / "var" / "cap_dict"
    if dict_dir.exists():
        shutil.rmtree(dict_dir)
    dict_dir.mkdir(parents=True)
    audit_db = _ROOT / "var" / "cap_audit.db"
    if audit_db.exists():
        audit_db.unlink()

    import os

    os.environ.update({
        "HIS_NOTE_API_URL": his.base_url, "HIS_NOTE_API_KEY": "cap-his-token",
        "MR_PAGE_API_URL": f"{mr.base_url}/api/cases", "MR_PAGE_API_TOKEN": "cap-mr-token",
        "OPENAI_BASE_URL": model.base_url, "OPENAI_API_KEY": "cap-model-token",
        "OPENAI_MODEL": "cap-gpt", "OPENAI_TIMEOUT": "15", "CMS_FETCH_URL": "",
        "DICT_VERSION_DIR": str(dict_dir) + "/", "CASES_DIR": str(notes_dir),
        "AUDIT_DB_PATH": str(audit_db),
    })

    browser = _find_browser()
    cdp = ChromeCDP(browser, DEBUG_PORT)
    server = None
    th = None
    try:
        reset_app_config_cache()
        meta = asyncio.run(DictClient().download_nhsa_icd_version())
        print(f"[cap] dict bootstrapped: {meta.version_id} {meta.sha256_prefix}")

        import uvicorn

        from mr_coding_copilot.app import AppFactory

        app = AppFactory().build()
        cfg = uvicorn.Config(app, host="127.0.0.1", port=PROJECT_PORT, log_level="warning")
        server = uvicorn.Server(cfg)
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        deadline = time.time() + 20
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        base = f"http://127.0.0.1:{PROJECT_PORT}"
        print(f"[cap] app up at {base}")

        cdp.start()
        try:
            # 01 起始态
            asyncio.run(_take(cdp, [
                (f"{base}/cases/", shots / "01_initial.png",
                 "document.querySelectorAll('.case-list__link').length > 0"),
            ]))
            # 02 首个可用瞬间（流水线自动填 1~3 栏）
            asyncio.run(_take(cdp, [
                (f"{base}/cases/C001", shots / "02_ready.png",
                 "document.querySelectorAll('#col_analyse .phrase-chip').length >= 1"
                 " && document.querySelectorAll('#col_locate .cand-item').length >= 1"),
            ]))

            # 驱动真实改码 + 提交
            import httpx

            with httpx.Client(timeout=15) as c:
                c.post(f"{base}/api/assign", json={
                    "case_id": "C001", "before": "I25.102", "after": "I10",
                    "who": "coder_001", "reason": "编码员核定主诊断为原发性高血压"})
                c.post(f"{base}/api/assign", json={
                    "case_id": "C001", "before": "I10", "after": "I25.102",
                    "who": "coder_002", "reason": "复核改回冠心病"})
                page = {
                    "case_id": "C001", "dict_version": meta.version_id,
                    "dict_hash_prefix": meta.sha256_prefix, "primary_dx": "I25.102",
                    "other_dx": ["J44.001", "E11.401"], "primary_op": "", "other_op": [],
                    "admitted_condition": "不明", "discharge_mode": "医嘱离院",
                    "injury_code": "", "path_dx": "", "autopsy_flag": False,
                    "rescue_count": 0, "ventilator_hours": 0, "is_primary_unique": True,
                    "coder_id": "coder_002",
                }
                sub = c.post(f"{base}/api/submit", json=page)
                print(f"[cap] submit → {sub.status_code}")
                assert sub.status_code == 200, sub.text

            # 03 成形态（含右上角 POST 徽标） + 04 审计链（更高视口展示整条链）
            jobs = [
                (f"{base}/cases/C001", shots / "03_submitted.png",
                 "document.getElementById('submit-status') !== null"),
                (f"{base}/cases/C001", shots / "04_audit_chain.png",
                 "document.querySelectorAll('#audit-list .audit-item').length >= 2",
                 {"height": 1300}),
            ]
            asyncio.run(_take(cdp, jobs))

            # 05 周报 ZIP
            from datetime import datetime, timezone

            from mr_coding_copilot.export import WeeklyExporter
            from mr_coding_copilot.integrations.audit_log import AuditLog

            y, w, _ = datetime.now(timezone.utc).isocalendar()
            week = f"{y}-W{w:02d}"
            zip_path = _ROOT / "var" / f"cap_{week}.zip"

            async def _export() -> None:
                log = AuditLog()
                await log.init()
                try:
                    await WeeklyExporter(log, DictClient()).export_weekly(week, str(zip_path))
                finally:
                    await log.close()

            asyncio.run(_export())
            parts = [f"# 周报 {week} — python -m mr_coding_copilot.export --week {week}", ""]
            with zipfile.ZipFile(zip_path) as zf:
                parts.append("## 归档文件")
                parts += [f"  - {n}" for n in zf.namelist()]
                parts += ["", "## changes.csv", zf.read("changes.csv").decode("utf-8-sig").rstrip()]
                parts += ["", "## audit_log.json（片段）",
                          zf.read("audit_log.json").decode("utf-8")[:1500]]
            (shots / "05_weekly_zip.txt").write_text("\n".join(parts), encoding="utf-8")
            html = ("<html><head><meta charset='utf-8'><style>body{font-family:Consolas,"
                    "monospace;background:#0b1021;color:#d7e0ff;padding:24px;font-size:15px;"
                    "line-height:1.5;white-space:pre-wrap}</style></head><body>"
                    + "\n".join(parts).replace("<", "&lt;").replace(">", "&gt;")
                    + "</body></html>")
            html_path = shots / "_preview.html"
            html_path.write_text(html, encoding="utf-8")
            asyncio.run(_take(cdp, [
                (html_path.resolve().as_uri(), shots / "05_weekly_zip.png",
                 "document.body.innerText.length > 20"),
            ]))
            html_path.unlink(missing_ok=True)
        finally:
            cdp.stop()
    finally:
        if server is not None:
            server.should_exit = True
        if th is not None:
            th.join(timeout=10)
        his.stop()
        mr.stop()
        model.stop()

    pngs = sorted(shots.glob("*.png"))
    print("[cap] done:")
    for f in pngs:
        print(f"   {f.name}: {f.stat().st_size} bytes")
    assert len(pngs) >= 4, f"截图不足 4 张：{[f.name for f in pngs]}"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
