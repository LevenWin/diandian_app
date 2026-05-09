#!/usr/bin/env python3
"""
点点数据榜单抓取的公共 helper（updown 榜 + cover 榜共享）。

提供：
  - 路由/重定向探测：is_still_on_target / target_path
  - 登录态检测：LOGGED_IN_MARKERS / NOT_LOGGED_IN_MARKERS / has_login_overlay
  - QR 扫码登录流程：QRWebServer / handle_login_if_needed / web_qr_login_loop
  - in-flight 同步：RankAPITracker / wait_until_settled
  - 自然滚动：natural_scroll_round
  - 持续抓取状态机：scrape_category_continuous
  - updown 专属切分类：discover_categories / switch_category_and_wait / TOP_LEVEL_TABS
  - 通用 dump：record_api / dump_aux

每个 scraper 自己持有 `RANK_API_KEYWORD`（不同接口路径）并把它传给 RankAPITracker。
"""

from __future__ import annotations

import json
import random
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from playwright.sync_api import BrowserContext, Page, Response

from fetch_rank_apps import CaptureStore, click_category


# ============================================================
# 路由/重定向探测
# ============================================================

API_DUMP_HINTS = ("/v1/", "/api/", "/pc/", "/m/")


def target_path(url: str) -> str:
    return urlparse(url).path or "/"


def is_still_on_target(current_url: str, target_url: str) -> bool:
    return target_path(current_url).rstrip("/") == target_path(target_url).rstrip("/")


def record_api(resp: Response, sink: List[Dict[str, Any]]) -> None:
    """把响应记录到 sink（用于辅助分析），失败静默。"""
    try:
        url = resp.url
        if "diandian.com" not in url:
            return
        ct = resp.headers.get("content-type", "").lower()
        if "json" not in ct and not any(h in url for h in API_DUMP_HINTS):
            return
        request = resp.request
        try:
            body: Any = resp.json()
        except Exception:
            try:
                body = resp.text()
            except Exception:
                body = None
        sink.append({
            "timestamp": time.time(),
            "url": url,
            "method": request.method,
            "status": resp.status,
            "request_post_data": request.post_data,
            "response_headers": dict(resp.headers),
            "response": body,
        })
    except Exception:
        pass


# ============================================================
# 分类切换：updown 榜专用（cover 榜不需要）
# ============================================================

# 顶层大类的 tab 文本——绝不能作为子分类被点击，否则会切到「游戏」整个大类
TOP_LEVEL_TABS = {"应用", "游戏", "Apps", "Games"}


def discover_categories(page: Page, fallback: List[str]) -> Tuple[List[str], bool]:
    """从页面下拉里发现「应用」大类下的子分类项。返回 (categories, real_detected)。
    自动剔除顶层 tab 自身（'应用' / '游戏'），防止后续 click_category 跳到游戏大类。"""
    try:
        page.get_by_text("应用", exact=True).first.click(timeout=1500)
        page.wait_for_timeout(400)
        options = page.locator("li, .el-select-dropdown__item, .ant-select-item-option")
        seen: Set[str] = set()
        for i in range(min(options.count(), 200)):
            t = options.nth(i).inner_text().strip()
            if t and len(t) <= 12 and t not in TOP_LEVEL_TABS:
                seen.add(t)
        if seen:
            cats = sorted(seen, key=lambda x: (0 if "全部" in x else 1, x))
            return cats, True
    except Exception:
        pass
    return [c for c in fallback if c not in TOP_LEVEL_TABS], False


def wait_for_first_rank_response(store: CaptureStore, timeout_s: float = 20.0) -> bool:
    """等到第一个 rank 接口响应入库（说明页面真的开始出数据）。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if any(store.pages.values()):
            return True
        time.sleep(0.4)
    return False


# ============================================================
# in-flight 同步
# ============================================================

class RankAPITracker:
    """
    跟踪某个数据接口的 in-flight 计数。

    每个 scraper 实例化时传入自己的 api_keyword（接口 path 子串）：
      - updown:  RankAPITracker("/pc/app/v1/rank/fastest")
      - cover:   RankAPITracker("/pc/app/v1/word/app_word_coverage_rank")

    通过分别 hook page.on("request") 和 page.on("response")，能区分:
      - in_flight > 0 : 正在加载（数据请求飞中），此时滑动不会触发新请求
      - in_flight == 0: 稳定状态，可以测试 scroll 是否触发新 request
    """
    def __init__(self, api_keyword: str) -> None:
        self.api_keyword = api_keyword
        self.in_flight = 0
        self.requests_total = 0
        self.responses_total = 0
        self.last_request_at = 0.0
        self.last_response_at = 0.0

    def on_request(self, req) -> None:
        if self.api_keyword in req.url:
            self.in_flight += 1
            self.requests_total += 1
            self.last_request_at = time.time()

    def on_response(self, resp) -> None:
        if self.api_keyword in resp.url:
            self.in_flight = max(0, self.in_flight - 1)
            self.responses_total += 1
            self.last_response_at = time.time()


def wait_until_settled(page: Page, tracker: RankAPITracker, timeout_s: float = 10.0) -> bool:
    """等 in_flight 归零（rank 接口请求全部回来）。
    用 page.wait_for_timeout 而非 time.sleep —— 后者不 pump 事件回调。"""
    deadline = int(timeout_s * 1000)
    waited = 0
    while waited < deadline:
        if tracker.in_flight == 0:
            return True
        page.wait_for_timeout(100)
        waited += 100
    return False


# ============================================================
# 自然下滑 + 持续抓取状态机
# ============================================================

def natural_scroll_round(page: Page) -> None:
    """模拟一轮自然下滑：2-4 次随机 wheel + 随机停顿。不等响应。"""
    for _ in range(random.randint(2, 4)):
        delta = random.randint(900, 2200)
        page.mouse.wheel(0, delta)
        page.wait_for_timeout(int(random.uniform(250, 600)))
    if random.random() < 0.22:
        page.wait_for_timeout(int(random.uniform(700, 1400)))


def scrape_category_continuous(
    page: Page,
    store: CaptureStore,
    tracker: RankAPITracker,
    category: str,
    settle_grace_s: float = 10.0,
    trigger_window_s: float = 0.8,
    idle_rounds: int = 2,
    max_total_s: float = 120.0,
    max_pages: int = 200,
) -> int:
    """
    状态机式滚动判定到底。处理「正在加载时滑动不触发新请求」的边界。

    每一轮：
      1. 若 in_flight > 0 → 还在加载，等响应回来再说，重置 idle 计数
      2. 否则（稳定状态）→ scroll 一轮，等 trigger_window_s 看是否触发新 request
         - 触发了 → 重置 idle，回到 1 等响应
         - 没触发 → idle 计数 +1，达到 idle_rounds 视为到底
    """
    start = time.time()
    no_trigger_rounds = 0

    while time.time() - start < max_total_s:
        if len(store.pages.get(category, {})) >= max_pages:
            print(f"  [info] 达到 max_pages={max_pages}，停止")
            break

        # ---- (1) 加载中？等回来 ----
        if tracker.in_flight > 0:
            wait_until_settled(page, tracker, timeout_s=settle_grace_s)
            no_trigger_rounds = 0
            continue

        # ---- (2) 稳定状态：测试 scroll 是否触发请求 ----
        req_before = tracker.requests_total
        natural_scroll_round(page)
        page.wait_for_timeout(int(trigger_window_s * 1000))

        if tracker.requests_total > req_before:
            no_trigger_rounds = 0
            continue

        no_trigger_rounds += 1
        if no_trigger_rounds >= idle_rounds:
            break
    else:
        print(f"  [warn] 达到 max_total={max_total_s}s 仍未判定到底")
    return len(store.pages.get(category, {}))


def switch_category_and_wait(
    page: Page,
    store: CaptureStore,
    tracker: RankAPITracker,
    category: str,
    switch_timeout_s: float = 12.0,
) -> bool:
    """
    切换到指定子分类（updown 榜专用）。流程：drain → 设新桶 → click → 等 0→1→0 完成。
    用 in_flight 计数判定切换完成度（而非 networkidle，后者会被图片/统计/广告打破）。
    """
    if category in TOP_LEVEL_TABS:
        print(f"  [skip] {category} 是顶层大类，不切换")
        return False

    wait_until_settled(page, tracker, timeout_s=3.0)

    store.current_category = category
    req_before = tracker.requests_total

    if not click_category(page, category):
        print(f"  [warn] 无法点击切换到 {category}")
        return False

    deadline = time.time() + switch_timeout_s
    while time.time() < deadline:
        if tracker.requests_total > req_before:
            break
        page.wait_for_timeout(100)
    else:
        print(f"  [warn] 切到 {category}：click 后未触发 rank 请求")
        return False

    if not wait_until_settled(page, tracker, timeout_s=switch_timeout_s):
        print(f"  [warn] 切到 {category}：响应在 {switch_timeout_s}s 内未全部返回")
        return False

    page.wait_for_timeout(int(random.uniform(300, 500)))
    return True


# ============================================================
# 登录态检测
# ============================================================

LOGGED_IN_MARKERS = (
    "退出登录",
)

NOT_LOGGED_IN_MARKERS = (
    "以下为示例图，登录后可查看真实数据",
    "登录/注册",
)


def has_login_overlay(page: Page) -> bool:
    """判定页面是否需要登录。
    优先看正向信号 `退出登录` —— 出现就是已登录，立即返回 False。
    然后看占位/入口文案 —— 出现且没有正向信号才算需要登录。"""
    try:
        html = page.content()
    except Exception:
        return False
    if any(marker in html for marker in LOGGED_IN_MARKERS):
        return False
    return any(marker in html for marker in NOT_LOGGED_IN_MARKERS)


# ============================================================
# QR 扫码登录 web 服务 + 主流程
# ============================================================

QR_INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>扫码登录 · 点点数据</title>
<style>
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
         background: #f3f4f6; color: #1f2937; min-height: 100vh; display: flex; flex-direction: column;
         align-items: center; justify-content: center; padding: 24px; }
  h1 { font-size: 18px; font-weight: 600; margin: 0 0 16px; color: #374151; }
  .card { background: #fff; padding: 20px; border-radius: 14px; box-shadow: 0 6px 20px rgba(0,0,0,.06); }
  img { display: block; max-width: 320px; width: 80vw; height: auto; }
  .muted { font-size: 12px; color: #9ca3af; margin-top: 12px; }
  .status { margin-top: 16px; font-size: 14px; color: #6b7280; }
  .ok { color: #059669; font-weight: 600; font-size: 16px; }
</style>
</head>
<body>
<h1>用微信扫码完成登录</h1>
<div class="card"><img id="qr" src="/qr.png?t=0" alt="QR" onerror="this.alt='二维码加载中...'"></div>
<div class="status" id="status">⏳ 等待扫码...</div>
<div class="muted">页面会自动刷新二维码。登录成功后无需手动操作。</div>
<script>
let stopped = false;
async function tick() {
  if (stopped) return;
  document.getElementById('qr').src = '/qr.png?t=' + Date.now();
  try {
    const r = await fetch('/status');
    const j = await r.json();
    if (j.logged_in) {
      stopped = true;
      const s = document.getElementById('status');
      s.className = 'status ok';
      s.textContent = '✓ 登录成功，可以关闭本页';
      return;
    }
  } catch (e) {}
  setTimeout(tick, 2500);
}
tick();
</script>
</body>
</html>
"""


def _is_useful_lan_ip(ip: str) -> bool:
    if not ip or ip.startswith("127.") or ip.startswith("169.254."):
        return False
    if ip.startswith("198.18.") or ip.startswith("198.19."):
        return False
    return True


def get_local_ip() -> str:
    """优先 macOS ipconfig getifaddr en0/en1，再 fallback UDP 路由探测。"""
    import subprocess
    for iface in ("en0", "en1", "en2"):
        try:
            r = subprocess.run(
                ["ipconfig", "getifaddr", iface],
                capture_output=True, text=True, timeout=2,
            )
            ip = (r.stdout or "").strip()
            if _is_useful_lan_ip(ip):
                return ip
        except Exception:
            continue
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        if _is_useful_lan_ip(ip):
            return ip
    except Exception:
        pass
    finally:
        s.close()
    return "127.0.0.1"


class QRWebServer:
    """轻量 HTTP server：/ 返回页面，/qr.png 返回最新截图，/status 返回登录状态。"""

    def __init__(self, qr_path: Path, host: str = "0.0.0.0", port: int = 8765) -> None:
        self.qr_path = qr_path
        self.host = host
        self.port = port
        self.logged_in = False
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        outer = self
        qr_path = self.qr_path

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args, **kwargs):
                return

            def do_GET(self):
                if self.path in ("/", "/index.html"):
                    body = QR_INDEX_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/qr.png"):
                    if qr_path.exists():
                        data = qr_path.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", "image/png")
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                    else:
                        self.send_response(404); self.end_headers()
                elif self.path == "/status":
                    body = json.dumps({"logged_in": outer.logged_in}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404); self.end_headers()

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
        self._httpd = None


QR_WRAP_SELECTOR = ".qr-login-wrap"
LOGIN_BTN_TEXT = "登录/注册"


def _try_click_locator(loc, label: str) -> bool:
    try:
        n = loc.count()
    except Exception:
        return False
    for i in range(min(n, 5)):
        el = loc.nth(i)
        try:
            el.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass
        for click_kwargs in ({}, {"force": True}):
            try:
                el.click(timeout=2000, **click_kwargs)
                print(f"[INFO] 点击成功: {label}#{i} {click_kwargs or ''}")
                return True
            except Exception:
                continue
    return False


def click_login_register(page: Page) -> bool:
    """点击「登录/注册」入口；若 qr-wrap 已可见则跳过。"""
    try:
        page.locator(QR_WRAP_SELECTOR).first.wait_for(state="visible", timeout=500)
        print("[INFO] qr-login-wrap 已可见，无需点击「登录/注册」")
        return True
    except Exception:
        pass

    candidates = [
        ("get_by_text exact",  lambda: page.get_by_text(LOGIN_BTN_TEXT, exact=True)),
        ("button has_text",    lambda: page.locator("button", has_text=LOGIN_BTN_TEXT)),
        ("a has_text",         lambda: page.locator("a", has_text=LOGIN_BTN_TEXT)),
        ("span has_text",      lambda: page.locator("span", has_text=LOGIN_BTN_TEXT)),
        ("div has_text",       lambda: page.locator("div", has_text=LOGIN_BTN_TEXT)),
    ]
    for label, getter in candidates:
        try:
            loc = getter()
        except Exception:
            continue
        if _try_click_locator(loc, label):
            return True
    return False


def screenshot_qr_wrap(page: Page, out_path: Path, timeout_s: float = 8.0) -> bool:
    """等 .qr-login-wrap 出现并截图到 out_path。"""
    el = page.locator(QR_WRAP_SELECTOR).first
    try:
        el.wait_for(state="visible", timeout=int(timeout_s * 1000))
    except Exception as e:
        try:
            attached = page.locator(QR_WRAP_SELECTOR).count() > 0
        except Exception:
            attached = False
        try:
            box = page.locator(QR_WRAP_SELECTOR).first.bounding_box()
        except Exception:
            box = None
        print(f"[DEBUG] qr-wrap 等可见失败: {type(e).__name__}: {e}; attached={attached}, box={box}")
        return False
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.parent / (out_path.stem + ".tmp" + out_path.suffix)
        el.screenshot(path=str(tmp), timeout=int(timeout_s * 1000))
        tmp.replace(out_path)
        return True
    except Exception as e:
        print(f"[DEBUG] qr-wrap 截图失败: {type(e).__name__}: {e}")
        return False


def web_qr_login_loop(
    page: Page,
    target_url: str,
    qr_dir: Path,
    host: str,
    port: int,
    refresh_every_s: float = 4.0,
    timeout_s: float = 600.0,
    no_web: bool = False,
) -> bool:
    """扫码登录主循环。no_web=True 时不起内置 web，由外部 dashboard 接管展示。"""
    qr_dir.mkdir(parents=True, exist_ok=True)
    qr_path = qr_dir / "qr.png"

    try:
        pre_html = qr_dir / "pre_login.html"
        pre_html.write_text(page.content(), encoding="utf-8")
        print(f"[INFO] 未登录态 HTML 已 dump → {pre_html}")
    except Exception as exc:
        print(f"[WARN] dump pre_login.html 失败: {exc}", file=sys.stderr)

    if not click_login_register(page):
        print("[WARN] 未能点到「登录/注册」按钮；可能 modal 已开 / 选择器不匹配")
    page.wait_for_timeout(2500)

    if not screenshot_qr_wrap(page, qr_path, timeout_s=10.0):
        print(f"[WARN] 未能截到 {QR_WRAP_SELECTOR}，可能 modal 未弹出 / class 不一致")
        try:
            (qr_dir / "post_click.html").write_text(page.content(), encoding="utf-8")
        except Exception:
            pass

    server: Optional[QRWebServer] = None
    if not no_web:
        server = QRWebServer(qr_path, host=host, port=port)
        server.start()
        bind_url = f"http://{get_local_ip()}:{port}/"
        print("=" * 60)
        print(f"[ACTION] 在手机/远端浏览器打开:  {bind_url}")
        print(f"          局域网其他设备也可用 {host}:{port}")
        print(f"[INFO] 二维码会每 {refresh_every_s:.0f}s 自动刷新；登录成功后会自动继续")
        print("=" * 60)
    else:
        print("[STATE] awaiting_login")
        print(f"[INFO] 二维码已写入 {qr_path}，由外部 dashboard 展示")

    deadline = time.time() + timeout_s
    last_shot_at = time.time()
    success = False
    try:
        while time.time() < deadline:
            if not has_login_overlay(page) and is_still_on_target(page.url, target_url):
                if server:
                    server.logged_in = True
                print("[INFO] 检测到已登录")
                print("[STATE] login_done")
                time.sleep(2.0)
                success = True
                break
            if time.time() - last_shot_at >= refresh_every_s:
                screenshot_qr_wrap(page, qr_path, timeout_s=2.0)
                last_shot_at = time.time()
            time.sleep(0.4)
        else:
            print(f"[WARN] 登录超时（{timeout_s:.0f}s）")
    finally:
        if server:
            server.stop()
    return success


def handle_login_if_needed(
    page: Page,
    target_url: str,
    qr_dir: Path,
    web_host: str,
    web_port: int,
    web_timeout_s: float,
    no_web: bool = False,
) -> None:
    """需要登录的两种情况：URL 重定向 OR 页面有登录覆层。"""
    redirected = not is_still_on_target(page.url, target_url)
    overlay = has_login_overlay(page)

    if not redirected and not overlay:
        print(f"[INFO] URL 未重定向且无登录覆层，登录态有效")
        return

    print("\n" + "=" * 60)
    if redirected:
        print(f"[INFO] 当前地址: {page.url}")
        print("[INFO] 检测到重定向 → 需要登录")
    if overlay:
        print("[INFO] 检测到页面登录/注册覆层 → 需要登录")
    print("=" * 60)

    success = web_qr_login_loop(
        page=page, target_url=target_url, qr_dir=qr_dir,
        host=web_host, port=web_port, timeout_s=web_timeout_s, no_web=no_web,
    )

    if not is_still_on_target(page.url, target_url):
        print("[INFO] 重新加载目标页面...")
        try:
            page.goto(target_url, wait_until="networkidle", timeout=60_000)
        except Exception:
            page.wait_for_load_state("load", timeout=15_000)
        print(f"[INFO] 加载完成，当前地址: {page.url}")

    if not success and has_login_overlay(page):
        print("[WARN] 登录未确认成功，继续尝试抓取（数据可能仍是占位）")


# ============================================================
# 通用 dump
# ============================================================

def dump_aux(out_dir: Path, page: Page, context: BrowserContext, api_records: List[Dict[str, Any]]) -> None:
    """额外落盘 api_dump + cookies + page_full.html，留作后续分析。"""
    out_dir.mkdir(parents=True, exist_ok=True)

    api_path = out_dir / "api_dump.json"
    api_path.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "page_url": page.url,
                "count": len(api_records),
                "records": api_records,
            },
            ensure_ascii=False, indent=2, default=str,
        ),
        encoding="utf-8",
    )
    print(f"[OK] api_dump ({len(api_records)} 条) → {api_path}")

    cookies_path = out_dir / "cookies.json"
    cookies = context.cookies()
    cookies_path.write_text(json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] cookies ({len(cookies)} 条) → {cookies_path}")

    try:
        html_path = out_dir / "page_full.html"
        html_path.write_text(page.content(), encoding="utf-8")
        print(f"[OK] HTML → {html_path}")
    except Exception as exc:
        print(f"[WARN] 写 HTML 失败: {exc}", file=sys.stderr)
