#!/usr/bin/env python3
"""
关键词增长榜 (cover-*) 页面的一次性 probe：
- 复用 .playwright-profile/ 的登录态打开页面
- 监听并 dump 所有 diandian.com 的请求/响应
- 扫各种 nav / dropdown 触发器 click 一遍，让动态 dropdown 渲染出 li
- 等 30s 收集数据
- dump 完整 HTML + 全量 api_dump.json + cookies

跑：
    python3 probe_cover_page.py
"""

from __future__ import annotations
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from playwright.sync_api import sync_playwright


HERE = Path(__file__).resolve().parent
PROFILE = HERE / ".playwright-profile"
OUT = HERE / "output" / "_keyword_probe"
TARGET_URL = (
    "https://app.diandian.com/rank/cover-2-1-75-1-140-0-0?time=1778311823496&device=1"
)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    api_records: List[Dict[str, Any]] = []
    in_flight: Dict[str, int] = {"n": 0}

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),
            channel="chrome",
            headless=False,
            viewport={"width": 1512, "height": 982},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_req(r):
            if "diandian.com" in r.url:
                in_flight["n"] += 1

        def on_resp(r):
            if "diandian.com" not in r.url:
                return
            in_flight["n"] = max(0, in_flight["n"] - 1)
            try:
                ct = r.headers.get("content-type", "").lower()
                body: Any = None
                if "json" in ct:
                    try:
                        body = r.json()
                    except Exception:
                        body = r.text()
                api_records.append({
                    "ts": time.time(),
                    "url": r.url,
                    "method": r.request.method,
                    "status": r.status,
                    "request_post_data": r.request.post_data,
                    "request_headers": dict(r.request.headers),
                    "response_headers": dict(r.headers),
                    "response": body,
                })
            except Exception as e:
                print(f"[WARN] 记录响应失败: {e}", file=sys.stderr)

        page.on("request", on_req)
        page.on("response", on_resp)

        print(f"[INFO] 打开: {TARGET_URL}")
        try:
            page.goto(TARGET_URL, wait_until="networkidle", timeout=60_000)
        except Exception as e:
            print(f"[WARN] networkidle 等待: {e}")
            try: page.wait_for_load_state("load", timeout=15_000)
            except Exception: pass
        page.wait_for_timeout(2000)
        print(f"[INFO] 加载完成: {page.url}")

        # 触发各种可能的下拉/筛选按钮，让动态选项进入 DOM
        triggers = [
            # 顶部 tab/筛选区（猜的 selector，按概率试）
            "button.el-dropdown-link",
            ".el-dropdown",
            "[class*='dropdown']:not([class*='menu'])",
            "[class*='filter']",
            "[class*='select']",
            "[class*='picker']",
            ".header-filter",
            ".aso-filter",
        ]
        for sel in triggers:
            try:
                loc = page.locator(sel)
                n = min(loc.count(), 8)
                for i in range(n):
                    try:
                        loc.nth(i).hover(timeout=400)
                        page.wait_for_timeout(200)
                        loc.nth(i).click(timeout=600)
                        page.wait_for_timeout(700)
                    except Exception:
                        continue
            except Exception:
                continue

        # 顺手滚两下，让懒加载的接口也跑起来
        for _ in range(3):
            page.mouse.wheel(0, 1500)
            page.wait_for_timeout(700)

        # 等所有 in-flight 完成
        deadline = time.time() + 8
        while time.time() < deadline and in_flight["n"] > 0:
            page.wait_for_timeout(200)

        # ---- dump ----
        page.wait_for_timeout(1000)
        try:
            (OUT / "page_full.html").write_text(page.content(), encoding="utf-8")
            print(f"[OK] HTML → {OUT / 'page_full.html'}")
        except Exception as e:
            print(f"[WARN] HTML dump 失败: {e}")

        (OUT / "api_dump.json").write_text(
            json.dumps({
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "page_url": page.url,
                "count": len(api_records),
                "records": api_records,
            }, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        print(f"[OK] api_dump ({len(api_records)} 条) → {OUT / 'api_dump.json'}")

        try:
            (OUT / "cookies.json").write_text(
                json.dumps(ctx.cookies(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

        ctx.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
