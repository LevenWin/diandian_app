#!/usr/bin/env python3
"""
抓取点点数据「上升/下降最快」榜单，按分类汇总并筛选：
1) 过去14个月内上架
2) 排名上升 > 20

实现思路：
- 使用 Playwright 打开页面（可复用本地登录态）
- 监听 /pc/app/v1/rank/fastest 接口响应，提取分页数据
- 自动切换分类并滚动加载更多
- 去重后输出 JSON + CSV
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from playwright.sync_api import BrowserContext, Page, sync_playwright


RANK_API_KEYWORD = "/pc/app/v1/rank/fastest"
DEFAULT_URL = (
    "https://app.diandian.com/rank/updown-1-1-1-173-75-2"
    "?time=1774972800000-1775577599000&device=1&appType=0"
    "&genreRankStart=0&genreRankEnd=0&genreTypeRankStart=0&genreTypeRankEnd=0"
    "&rankStart=0&rankEnd=0"
)


def find_running_chrome_debug_port() -> Optional[int]:
    """
    查找当前运行的 Chrome 实例的远程调试端口。
    先尝试常用端口 9222，再通过 lsof 查找其他端口。
    """
    import socket
    
    # 首先尝试最常用的端口 9222
    for port in [9222, 9223, 9224, 9225]:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                if s.connect_ex(("localhost", port)) == 0:
                    return port
        except Exception:
            continue
    
    # 如果没找到，尝试通过 lsof 查找
    try:
        import subprocess
        result = subprocess.run(
            ["lsof", "-i", "tcp:9222-9300"],
            capture_output=True,
            text=True
        )
        for line in result.stdout.split("\n"):
            if "Google Chrome" in line and "LISTEN" in line:
                parts = line.split()
                for part in parts:
                    if ":" in part and part.split(":")[-1].isdigit():
                        return int(part.split(":")[-1])
    except Exception:
        pass
    
    return None


def resolve_context_options(args: argparse.Namespace) -> Dict[str, Any]:
    """
    根据参数决定浏览器上下文配置：
    - 默认：复用系统 Chrome 用户目录（自动使用已登录会话）
    - 可选：使用脚本自己的 profile-dir（--use-local-profile）
    - 可选：连接到已运行的 Chrome 实例（--attach-to-running-chrome）
    """
    options: Dict[str, Any] = {
        "headless": args.headless,
        "viewport": {"width": 1512, "height": 982},
        "channel": "chrome",  # 始终使用 Chrome 以保证会话持久化兼容性
        "java_script_enabled": True,
        "ignore_https_errors": True,
    }

    if args.attach_to_running_chrome:
        # 连接到已运行的 Chrome 实例
        port = args.chrome_debug_port or find_running_chrome_debug_port()
        if port:
            options["args"] = [f"--remote-debugging-port={port}"]
            options["user_data_dir"] = None  # 不指定用户数据目录，使用已有实例
            return options
        else:
            print("[WARNING] 未找到运行中的 Chrome 实例，将使用系统用户目录")

    if args.use_local_profile:
        # 使用脚本自己的 profile-dir
        options["user_data_dir"] = str(Path(args.profile_dir).resolve())
    else:
        # 默认：复用系统 Chrome 用户目录（包含已登录会话）
        user_data_dir = (
            Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
        )
        options["user_data_dir"] = str(user_data_dir)
        options["args"] = [f"--profile-directory={args.chrome_profile_name}"]
        return options

    options["user_data_dir"] = str(Path(args.profile_dir).resolve())
    return options


def setup_request_interception(context: BrowserContext) -> None:
    """
    设置请求拦截，跳过不必要的资源以加速页面加载：
    - 仅拦截图片（最影响加载速度且不影响功能）
    - 第三方统计、广告脚本
    """
    blocked_types = {
        "image", "font", "media", "object",
        "texttrack", "websocket", "csp_report", "imageset"
    }
    
    blocked_domains = {
        "analytics.", "google-analytics.", "gtag.", "doubleclick.",
        "ads.", "advertising.", "tracking.", "pixel."
    }

    def handle_route(route):
        request = route.request
        resource_type = request.resource_type
        url = request.url.lower()

        # 阻止非关键静态资源（保留 CSS 和 JS）
        if resource_type in blocked_types:
            route.abort()
            return

        # 阻止第三方追踪/广告域名
        for domain in blocked_domains:
            if domain in url:
                route.abort()
                return

        route.continue_()

    context.route("**/*", handle_route)


@dataclass
class CaptureStore:
    """保存接口返回数据（按 category -> page -> list items）。"""

    current_category: str = "全部应用"
    pages: Dict[str, Dict[int, List[dict]]] = field(default_factory=dict)
    page_sizes: Dict[str, int] = field(default_factory=dict)
    last_event_at: float = 0.0

    def add_response(self, request_url: str, payload: Dict[str, Any]) -> None:
        page = _extract_query_int(request_url, "page", 1)
        data = payload.get("data") or {}
        items = data.get("list") or []
        if not isinstance(items, list):
            return
        bucket = self.pages.setdefault(self.current_category, {})
        bucket[page] = items
        self.page_sizes[self.current_category] = len(items)
        self.last_event_at = time.time()

    def get_category_items(self, category: str) -> List[dict]:
        page_map = self.pages.get(category, {})
        all_items: List[dict] = []
        for p in sorted(page_map.keys()):
            all_items.extend(page_map[p])
        return all_items


def _extract_query_int(url: str, key: str, default: int) -> int:
    m = re.search(rf"[?&]{re.escape(key)}=(\d+)", url)
    return int(m.group(1)) if m else default


def months_ago_epoch(months: int) -> int:
    # 使用 30.4375 天近似一个月，足够满足榜单筛选场景。
    seconds = int(months * 30.4375 * 24 * 3600)
    return int(time.time()) - seconds


def extract_rank_increase(item: Dict[str, Any]) -> Optional[float]:
    """容错提取“上升值”。字段在不同榜单可能不同。"""
    candidate_keys = [
        "rank_increase",
        "rank_incr",
        "rank_change",
        "incr",
        "incr_num",
        "up_rank",
        "up_num",
        "rise",
        "change_num",
        "updown",
    ]
    for k in candidate_keys:
        v = item.get(k)
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str) and re.fullmatch(r"-?\d+(\.\d+)?", v.strip()):
            return float(v.strip())

    # 兜底：扫描所有 key，只要像“incr/up/rise/change”且值是数字，就取第一个
    for k, v in item.items():
        lk = str(k).lower()
        if any(t in lk for t in ("incr", "up", "rise", "change")):
            if isinstance(v, (int, float)):
                return float(v)
            if isinstance(v, str) and re.fullmatch(r"-?\d+(\.\d+)?", v.strip()):
                return float(v.strip())
    return None


def extract_release_time(item: Dict[str, Any]) -> Optional[int]:
    for k in ("release_time", "last_release_time", "publish_time", "上线时间"):
        v = item.get(k)
        if isinstance(v, int):
            return v
        if isinstance(v, str) and v.isdigit():
            return int(v)
    return None


def human_pause(min_s: float = 0.25, max_s: float = 0.9) -> None:
    """更自然的随机停顿，避免机械式极速交互。"""
    time.sleep(random.uniform(min_s, max_s))


def build_app_detail_url(
    item: Dict[str, Any],
    fallback_market_id: int = 1,
    fallback_country_id: int = 75,
) -> Optional[str]:
    """
    构造 app 详情页跳转链接。
    优先使用接口中已有 URL 字段，否则按常见路由拼接：
    https://app.diandian.com/app/{id}/{ios|android}?market={market}&country={country}
    """
    for key in ("app_url", "detail_url", "url", "web_url"):
        v = item.get(key)
        if isinstance(v, str) and v.startswith("http"):
            return v

    app_id = item.get("id")
    if not app_id:
        return None

    market_id = item.get("market_id")
    country_id = item.get("country_id")
    try:
        market_id = int(market_id) if market_id is not None else fallback_market_id
    except Exception:
        market_id = fallback_market_id
    try:
        country_id = int(country_id) if country_id is not None else fallback_country_id
    except Exception:
        country_id = fallback_country_id

    platform = "ios" if market_id == 1 else "android"
    return (
        f"https://app.diandian.com/app/{app_id}/{platform}"
        f"?market={market_id}&country={country_id}"
    )


def app_unique_key(item: Dict[str, Any]) -> str:
    for k in ("id", "app_id", "bundle_id", "name"):
        v = item.get(k)
        if v not in (None, ""):
            return str(v)
    return json.dumps(item, ensure_ascii=False, sort_keys=True)


def click_category(page: Page, category_name: str) -> bool:
    """
    尝试切换分类。
    该页面控件可能会变，先点“应用/游戏”附近的下拉，再点目标文本。
    """
    try:
        anchor = page.get_by_text("应用", exact=True).first
        anchor.hover(timeout=1500)
        human_pause(0.15, 0.45)
        anchor.click(timeout=2200)
    except Exception:
        pass

    for _ in range(3):
        try:
            target = page.get_by_text(category_name, exact=True).first
            target.hover(timeout=1500)
            human_pause(0.15, 0.6)
            target.click(timeout=2800)
            human_pause(0.25, 0.75)
            return True
        except Exception:
            # 尝试先展开下拉再点击
            for t in ("应用", "游戏", "全部应用", "查看更多"):
                try:
                    anchor = page.get_by_text(t, exact=True).first
                    anchor.hover(timeout=800)
                    human_pause(0.1, 0.35)
                    anchor.click(timeout=1200)
                except Exception:
                    pass
            page.wait_for_timeout(int(random.uniform(350, 900)))
    return False


def scroll_until_stable(page: Page, store: CaptureStore, idle_rounds: int = 5) -> None:
    """滚动到底并等待分页请求，直到若干轮无新数据。"""
    same_rounds = 0
    last_snapshot = json.dumps(store.pages.get(store.current_category, {}), ensure_ascii=False)
    while same_rounds < idle_rounds:
        # 采用多次小幅滚动 + 随机停顿，模拟自然阅读下滚
        for _ in range(random.randint(2, 5)):
            delta = random.randint(900, 2200)
            page.mouse.wheel(0, delta)
            page.wait_for_timeout(int(random.uniform(250, 650)))
        # 偶发短暂停，减少机械节奏
        if random.random() < 0.22:
            page.wait_for_timeout(int(random.uniform(700, 1400)))

        now_snapshot = json.dumps(store.pages.get(store.current_category, {}), ensure_ascii=False)
        if now_snapshot == last_snapshot:
            same_rounds += 1
            # 无新数据时偶发微调滚动，触发懒加载临界区域
            if random.random() < 0.35:
                page.mouse.wheel(0, random.randint(200, 700))
                page.wait_for_timeout(int(random.uniform(260, 700)))
        else:
            same_rounds = 0
            last_snapshot = now_snapshot


def flatten_and_filter(
    category_items: Dict[str, List[dict]],
    release_after: int,
    min_increase: float,
    fallback_market_id: int,
    fallback_country_id: int,
) -> Tuple[Dict[str, List[dict]], List[dict]]:
    by_category: Dict[str, List[dict]] = {}
    global_seen: Set[str] = set()
    global_unique: List[dict] = []

    for category, items in category_items.items():
        local_seen: Set[str] = set()
        matched: List[dict] = []
        for item in items:
            rel = extract_release_time(item)
            inc = extract_rank_increase(item)
            if rel is None or inc is None:
                continue
            if rel < release_after:
                continue
            if inc <= min_increase:
                continue

            key = app_unique_key(item)
            if key in local_seen:
                continue
            local_seen.add(key)

            enriched = {
                "category": category,
                "id": item.get("id"),
                "name": item.get("name"),
                "app_id": item.get("app_id"),
                "bundle_id": item.get("bundle_id"),
                "release_time": rel,
                "release_time_iso": datetime.fromtimestamp(rel, tz=timezone.utc).isoformat(),
                "rank_increase": inc,
                "detail_url": build_app_detail_url(
                    item,
                    fallback_market_id=fallback_market_id,
                    fallback_country_id=fallback_country_id,
                ),
                "raw": item,
            }
            matched.append(enriched)

            if key not in global_seen:
                global_seen.add(key)
                global_unique.append(enriched)

        by_category[category] = matched
    return by_category, global_unique


def write_outputs(
    by_category: Dict[str, List[dict]],
    global_unique: List[dict],
    out_dir: Path,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "rank_filtered_by_category.json"
    csv_path = out_dir / "rank_filtered_global_unique.csv"

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "category_count": len(by_category),
        "global_unique_count": len(global_unique),
        "by_category": by_category,
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "category",
                "id",
                "name",
                "app_id",
                "bundle_id",
                "release_time",
                "release_time_iso",
                "rank_increase",
                "detail_url",
            ],
        )
        writer.writeheader()
        for row in global_unique:
            writer.writerow({k: row.get(k) for k in writer.fieldnames})

    print(f"[OK] JSON: {json_path}")
    print(f"[OK] CSV : {csv_path}")
    print(f"[OK] Global unique: {len(global_unique)}")
    for cat, rows in by_category.items():
        print(f"  - {cat}: {len(rows)}")


def run(args: argparse.Namespace) -> int:
    release_after = months_ago_epoch(args.months)
    out_dir = Path(args.output).resolve()

    with sync_playwright() as p:
        context: BrowserContext
        is_attached = False
        
        if args.attach_to_running_chrome:
            # 连接到已运行的 Chrome 实例
            # 如果用户没指定端口，默认尝试 9222
            if args.chrome_debug_port:
                port = args.chrome_debug_port
            else:
                port = find_running_chrome_debug_port() or 9222  # 默认使用 9222
            
            print(f"[INFO] 尝试连接到 Chrome 实例，端口: {port}")
            try:
                context = p.chromium.connect_over_cdp(f"http://localhost:{port}")
                is_attached = True
                print(f"[SUCCESS] 成功连接到已运行的 Chrome 实例")
            except Exception as e:
                print(f"[WARNING] 无法连接到端口 {port} 的 Chrome 实例: {str(e)}")
                print("[WARNING] 将使用新窗口模式")
                context_options = resolve_context_options(args)
                context = p.chromium.launch_persistent_context(**context_options)
                setup_request_interception(context)
        else:
            # 启动新的持久化上下文
            context_options = resolve_context_options(args)
            context = p.chromium.launch_persistent_context(**context_options)
            setup_request_interception(context)
        
        page = context.pages[0] if context.pages else context.new_page()
        store = CaptureStore()

        def on_response(resp) -> None:
            url = resp.url
            if RANK_API_KEYWORD not in url:
                return
            try:
                payload = resp.json()
            except Exception:
                return
            if isinstance(payload, dict) and payload.get("code") == 0:
                store.add_response(url, payload)

        page.on("response", on_response)
        # 等待所有网络请求完成，确保页面数据完整加载
        page.goto(args.url, wait_until="networkidle")
        page.wait_for_timeout(1800)  # 等待页面完全稳定

        # 尝试拿到分类选项（可见文本）
        category_candidates: List[str] = ["全部应用", "娱乐", "教育"]
        try:
            page.get_by_text("应用", exact=True).first.click(timeout=1500)
            page.wait_for_timeout(400)
            options = page.locator("li, .el-select-dropdown__item, .ant-select-item-option")
            seen: Set[str] = set()
            for i in range(min(options.count(), 200)):
                t = options.nth(i).inner_text().strip()
                if t and len(t) <= 12 and t not in seen:
                    seen.add(t)
            if seen:
                # 保证“全部应用”优先
                category_candidates = sorted(seen, key=lambda x: (0 if "全部" in x else 1, x))
        except Exception:
            pass

        category_items: Dict[str, List[dict]] = {}
        for cat in category_candidates:
            store.current_category = cat
            ok = click_category(page, cat)
            if not ok:
                continue
            page.wait_for_timeout(1200)
            scroll_until_stable(page, store, idle_rounds=5)
            category_items[cat] = store.get_category_items(cat)

        # 仅在新建浏览器时关闭，连接到已运行实例时不关闭
        if not is_attached:
            context.close()
        else:
            print("[INFO] 已连接到运行中的 Chrome 实例，不关闭浏览器")

    by_category, global_unique = flatten_and_filter(
        category_items=category_items,
        release_after=release_after,
        min_increase=args.min_increase,
        fallback_market_id=1,
        fallback_country_id=75,
    )
    write_outputs(by_category, global_unique, out_dir)
    return 0


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="抓取点点榜单并筛选 app")
    parser.add_argument("--url", default=DEFAULT_URL, help="榜单页面 URL")
    parser.add_argument("--months", type=int, default=14, help="上架时间窗口（月）")
    parser.add_argument("--min-increase", type=float, default=20.0, help="排名上升阈值（严格大于）")
    parser.add_argument("--output", default="./output", help="输出目录")
    parser.add_argument("--profile-dir", default="./.playwright-profile", help="Playwright 用户数据目录")
    parser.add_argument(
        "--use-local-profile",
        action="store_true",
        help="使用脚本本地的 profile-dir（默认使用系统 Chrome 用户目录）",
    )
    parser.add_argument(
        "--chrome-profile-name",
        default="Default",
        help="系统 Chrome 的 profile 名称（如 Default、Profile 1）",
    )
    parser.add_argument(
        "--attach-to-running-chrome",
        action="store_true",
        help="连接到已运行的 Chrome 实例（复用当前登录会话，不会关闭浏览器）",
    )
    parser.add_argument(
        "--chrome-debug-port",
        type=int,
        default=None,
        help="指定 Chrome 远程调试端口（默认自动检测 9222-9300）",
    )
    parser.add_argument("--headless", action="store_true", help="无头模式")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(run(parse_args(sys.argv[1:])))

