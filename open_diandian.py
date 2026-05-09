#!/usr/bin/env python3
"""
点点数据「升降榜」(updown-*) 抓取主入口。

目标 URL 模式：
    https://app.diandian.com/rank/updown-1-1-1-{genre_id}-{country_id}-2?time=START-END&...
    其中 genre_id=173 → 顶层「应用」/「全部应用」

数据接口：/pc/app/v1/rank/fastest（切分类 = page=1 + 新 genre_id；翻页 = 同 genre_id, page 递增）

抓取节奏（用 RankAPITracker 跟踪 in-flight 同步，详见 dd_common.py）：
    1) 切换分类 → 等首响应 0→1→0 → 进入连续滚动
    2) 滚动期间用 in_flight 状态机判到底（处理 "加载中滑动不触发新请求" 边界）
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.sync_api import BrowserContext, Response, sync_playwright

from fetch_rank_apps import (
    CaptureStore,
    flatten_and_filter,
    months_ago_epoch,
    setup_request_interception,
    write_outputs,
)

from dd_common import (
    RankAPITracker,
    discover_categories,
    dump_aux,
    handle_login_if_needed,
    has_login_overlay,
    record_api,
    scrape_category_continuous,
    switch_category_and_wait,
    wait_for_first_rank_response,
    wait_until_settled,
)


RANK_API_KEYWORD = "/pc/app/v1/rank/fastest"

TARGET_URL = (
    "https://app.diandian.com/rank/updown-1-1-1-173-75-2"
    "?time=1774972800000-1775577599000&device=1&appType=0"
    "&genreRankStart=0&genreRankEnd=0&genreTypeRankStart=0&genreTypeRankEnd=0"
    "&rankStart=0&rankEnd=0"
)

# 「应用」大类下完整 26 项子分类（CN/US 一致，从 page_full.html 验证）
FALLBACK_CATEGORIES = [
    "全部应用", "摄影与录像", "娱乐", "教育", "效率", "社交", "生活", "购物",
    "工具", "音乐", "图书", "商务", "财务", "美食佳饮", "健康健美", "报刊杂志",
    "医疗", "导航", "新闻", "参考资料", "体育", "旅游", "天气", "软件开发工具",
    "儿童", "图形与设计",
]

DEFAULT_LANDING_CAT = "全部应用"


def run(args: argparse.Namespace) -> int:
    profile_dir = Path(args.profile_dir).resolve()
    out_dir = Path(args.output).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)

    api_records: List[Dict[str, Any]] = []
    store = CaptureStore()
    tracker = RankAPITracker(RANK_API_KEYWORD)

    with sync_playwright() as p:
        context: BrowserContext = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel="chrome",
            headless=args.headless,
            viewport={"width": 1512, "height": 982},
            java_script_enabled=True,
        )
        if args.block_assets:
            setup_request_interception(context)

        page = context.pages[0] if context.pages else context.new_page()

        def on_response(resp: Response) -> None:
            record_api(resp, api_records)
            url = resp.url
            if RANK_API_KEYWORD not in url:
                return
            try:
                payload = resp.json()
            except Exception:
                return
            if isinstance(payload, dict) and payload.get("code") == 0:
                store.add_response(url, payload)

        # 必须 BEFORE goto 才能捕获首页的 page=1 请求
        page.on("request", tracker.on_request)
        page.on("response", tracker.on_response)
        page.on("response", on_response)

        print(f"[INFO] 打开页面: {args.url}")
        try:
            page.goto(args.url, wait_until="networkidle", timeout=60_000)
        except Exception as exc:
            print(f"[WARN] networkidle 等待失败，回退到 load: {exc}", file=sys.stderr)
            try:
                page.wait_for_load_state("load", timeout=15_000)
            except Exception as exc2:
                print(f"[WARN] load 等待也失败（继续）: {exc2}", file=sys.stderr)

        print(f"[INFO] 加载完成，当前地址: {page.url}")
        handle_login_if_needed(
            page, args.url,
            qr_dir=Path(args.qr_dir).resolve(),
            web_host=args.web_host,
            web_port=args.web_port,
            web_timeout_s=args.web_timeout,
            no_web=args.no_web,
        )

        got_rank = wait_for_first_rank_response(store, timeout_s=20.0)
        if not got_rank:
            print("[WARN] 未在 20s 内捕获到 rank/fastest 响应")

        categories, real_categories = discover_categories(page, FALLBACK_CATEGORIES)
        print(f"[INFO] 分类列表: {categories} (real_detected={real_categories})")

        # 应用用户的分类白名单
        selected = [c.strip() for c in (args.categories or "").split(",") if c.strip()]
        if selected:
            kept = [c for c in categories if c in selected]
            if kept:
                categories = kept
            else:
                print(f"[WARN] 用户白名单 {selected} 与探到 {categories} 无交集，按白名单试试")
                categories = selected
            print(f"[INFO] 应用白名单后实际抓取: {categories}")

        # 二次登录检测：覆层可能异步出现
        if not real_categories or not got_rank:
            print("[INFO] 数据/分类异常，等覆层异步出现后重检...")
            for _ in range(10):
                if has_login_overlay(page):
                    break
                time.sleep(0.5)
            if has_login_overlay(page):
                print("[INFO] 检测到延迟出现的登录覆层 → 进入登录流程")
                handle_login_if_needed(
                    page, args.url,
                    qr_dir=Path(args.qr_dir).resolve(),
                    web_host=args.web_host,
                    web_port=args.web_port,
                    web_timeout_s=args.web_timeout,
                )
                wait_for_first_rank_response(store, timeout_s=15.0)
                categories, real_categories = discover_categories(page, FALLBACK_CATEGORIES)
                if selected:
                    kept = [c for c in categories if c in selected]
                    if kept:
                        categories = kept
                print(f"[INFO] 登录后重探分类: {categories} (real_detected={real_categories})")

        category_items: Dict[str, List[dict]] = {}

        # 默认 URL 落在「全部应用」。若首选不是它，必须先 click 切到首选。
        first_cat = categories[0] if categories else DEFAULT_LANDING_CAT
        if first_cat == DEFAULT_LANDING_CAT:
            store.current_category = first_cat
            print(f"[INFO] 抓取分类: {first_cat}（默认页面，无需切换）")
            wait_until_settled(page, tracker, timeout_s=args.switch_timeout)
            first_ok = True
        else:
            print(f"[INFO] 切到首选分类: {first_cat}（默认是「{DEFAULT_LANDING_CAT}」）")
            first_ok = switch_category_and_wait(
                page, store, tracker, first_cat,
                switch_timeout_s=args.switch_timeout,
            )

        if first_ok:
            n_pages = scrape_category_continuous(
                page, store, tracker, first_cat,
                settle_grace_s=args.settle_grace,
                trigger_window_s=args.trigger_window,
                idle_rounds=args.idle_rounds,
                max_total_s=args.max_total_s,
                max_pages=args.max_pages,
            )
            category_items[first_cat] = store.get_category_items(first_cat)
            print(f"  └─ {first_cat}: {n_pages} 页 / {len(category_items[first_cat])} 条 "
                  f"(rank API: {tracker.requests_total}↑/{tracker.responses_total}↓)")
        else:
            print(f"[WARN] 首选分类 {first_cat} 切换失败，跳过本分类")

        # 后续分类
        for cat in categories[1:]:
            print(f"[INFO] 抓取分类: {cat}")
            if not switch_category_and_wait(
                page, store, tracker, cat,
                switch_timeout_s=args.switch_timeout,
            ):
                continue
            n_pages = scrape_category_continuous(
                page, store, tracker, cat,
                settle_grace_s=args.settle_grace,
                trigger_window_s=args.trigger_window,
                idle_rounds=args.idle_rounds,
                max_total_s=args.max_total_s,
                max_pages=args.max_pages,
            )
            category_items[cat] = store.get_category_items(cat)
            print(f"  └─ {cat}: {n_pages} 页 / {len(category_items[cat])} 条 "
                  f"(rank API: {tracker.requests_total}↑/{tracker.responses_total}↓)")

        dump_aux(out_dir, page, context, api_records)

        print("[INFO] 关闭浏览器...")
        context.close()

    by_category, global_unique = flatten_and_filter(
        category_items=category_items,
        release_after=months_ago_epoch(args.months),
        min_increase=args.min_increase,
        fallback_market_id=1,
        fallback_country_id=75,
    )
    write_outputs(by_category, global_unique, out_dir)

    # 把生效的筛选条件写到 master JSON，让 dashboard summary 能展示
    inject_filter_params(out_dir / "rank_filtered_by_category.json", {
        "rank_type": "updown",
        "url": args.url,
        "months": int(args.months),
        "min_increase": float(args.min_increase),
        "categories_white_list": [
            c.strip() for c in (args.categories or "").split(",") if c.strip()
        ],
        "time_start_ms": _extract_time_ms(args.url, 0),
        "time_end_ms": _extract_time_ms(args.url, 1),
    })

    print("[DONE] 完成。下次直接运行将复用 .playwright-profile/ 里的登录态。")
    return 0


def _extract_time_ms(url: str, idx: int) -> Optional[int]:
    """从 updown URL 的 ?time=START-END 取第 idx 个（0=start, 1=end）。"""
    import re
    m = re.search(r"[?&]time=(\d+)-(\d+)", url)
    if not m:
        return None
    try:
        return int(m.group(idx + 1))
    except Exception:
        return None


def inject_filter_params(json_path: Path, params: Dict[str, Any]) -> None:
    """读 JSON 加 filter_params 字段写回。失败静默。"""
    import json as _json
    if not json_path.exists():
        return
    try:
        data = _json.loads(json_path.read_text(encoding="utf-8"))
        data["filter_params"] = params
        json_path.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"[WARN] 写 filter_params 失败: {e}", file=sys.stderr)


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="点点升降榜 scraper：持久化登录 + 自然滚动 + 过滤去重")
    parser.add_argument("--url", default=TARGET_URL, help="目标页面 URL")
    parser.add_argument("--profile-dir", default="./.playwright-profile", help="浏览器持久化目录")
    parser.add_argument("--output", default="./output", help="输出目录")
    parser.add_argument("--months", type=int, default=14, help="上架时间窗口（月）")
    parser.add_argument("--min-increase", type=float, default=20.0, help="rank 增量阈值（严格大于）")
    parser.add_argument("--categories", default="",
                        help="逗号分隔的分类白名单；空=自动抓所有发现的分类")
    parser.add_argument("--switch-timeout", type=float, default=12.0,
                        help="切换分类后等 in-flight 0→1→0 完成的最大秒数")
    parser.add_argument("--settle-grace", type=float, default=10.0,
                        help="滚动期间，单次 rank 响应最长等多久（in_flight>0 时）")
    parser.add_argument("--trigger-window", type=float, default=0.8,
                        help="scroll 后等 request 出现的窗口（秒）")
    parser.add_argument("--idle-rounds", type=int, default=2,
                        help="连续多少轮稳定状态下滚仍无新 request 视为到底")
    parser.add_argument("--max-total-s", type=float, default=120.0,
                        help="单个分类总时长硬上限（秒）")
    parser.add_argument("--max-pages", type=int, default=200,
                        help="单个分类最多抓多少页（兜底防失控）")
    parser.add_argument("--headless", action="store_true", help="无头模式（首次登录不要用）")
    parser.add_argument("--block-assets", action="store_true", help="拦截图片/字体加速加载")
    # 远程扫码 web
    parser.add_argument("--qr-dir", default="./.qr-tmp", help="二维码截图临时目录")
    parser.add_argument("--web-host", default="0.0.0.0", help="QR web 监听地址")
    parser.add_argument("--web-port", type=int, default=8765, help="QR web 端口")
    parser.add_argument("--web-timeout", type=float, default=600.0, help="远程扫码最长等待秒数")
    parser.add_argument("--no-web", action="store_true",
                        help="不启动内置 QR web 服务（dashboard 子进程模式用）")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(run(parse_args(sys.argv[1:])))
