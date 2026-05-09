#!/usr/bin/env python3
"""
点点数据「关键词增长榜」(cover-*) 抓取主入口。

目标 URL 模式：
    https://app.diandian.com/rank/cover-2-1-{country_id}-1-140-0-0?time={time_ms}&device=1
    其中 140 = 关键词增长榜专属 genre_id（实测固定）

数据接口：/pc/app/v1/word/app_word_coverage_rank
    - URL query: market_id / rank_type / country_id / genre_id / device_id / time(秒) / category_id / page / ...
    - 翻页 = 同 query 但 page 递增
    - 没有「app 分类切换」概念（cover 榜按国家+时间出榜，无子分类轴）

输出格式与 updown 兼容：
    {by_category: {"关键词增长榜": [...]}, global_unique_count, ...}
    每个 item 带:
      - rank_increase  ← 映射自 words_increase（让 dashboard 复用 sort/filter 逻辑）
      - words_increase, words_count, top3/top10_words_increase, cover_ranking
      - raw           ← cover 接口里的 app 子对象（dashboard 卡片读 raw.logo / .developer / .genre / .rating / ...）
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from playwright.sync_api import BrowserContext, Page, Response, sync_playwright

from fetch_rank_apps import (
    CaptureStore,
    build_app_detail_url,
    months_ago_epoch,
    setup_request_interception,
)

from dd_common import (
    RankAPITracker,
    dump_aux,
    handle_login_if_needed,
    natural_scroll_round,
    record_api,
    wait_until_settled,
)


KEYWORD_RANK_API = "/pc/app/v1/word/app_word_coverage_rank"
COVER_URL_TEMPLATE = (
    "https://app.diandian.com/rank/cover-2-1-{country_id}-1-{genre_id}-0-0"
    "?time={time_ms}&device=1"
)

# 关键词增长榜的分类 → genre_id 完整映射（从 cover 页面 el-cascader-menu 扒出）
# URL 模板里的 {genre_id} 对应 cascader li 里 <input value="1,XXX"> 的 XXX 段
# (前缀 "1," 是 category_id=1=应用大类)
KEYWORD_CATEGORY_MAP: Dict[str, int] = {
    "全部应用":     173,
    "摄影与录像":   132,
    "娱乐":         134,
    "教育":         135,
    "效率":         136,
    "社交":         137,
    "生活":         138,
    "购物":         139,
    "工具":         140,
    "音乐":         141,
    "图书":         142,
    "商务":         143,
    "财务":         144,
    "美食佳饮":     145,
    "健康健美":     146,
    "报刊杂志":     147,
    "医疗":         148,
    "导航":         149,
    "新闻":         150,
    "参考资料":     151,
    "体育":         152,
    "旅游":         153,
    "天气":         154,
    "软件开发工具": 155,
    "儿童":         174,    # ★ 跳号
    "图形与设计":   156,
}

DEFAULT_GENRE_ID = 173      # 全部应用
DEFAULT_BUCKET = "全部应用"


# ============================================================
# CaptureStore 适配：把 cover 响应写入 store.pages[bucket][page]
# ============================================================

def add_cover_response(store: CaptureStore, url: str, payload: Dict[str, Any]) -> None:
    """从 URL query 取 page 号；把 data.list 写入当前 bucket。"""
    import re
    m = re.search(r"[?&]page=(\d+)", url)
    page_num = int(m.group(1)) if m else 1
    data = payload.get("data") or {}
    items = data.get("list") or []
    if not isinstance(items, list):
        return
    bucket = store.pages.setdefault(store.current_category, {})
    bucket[page_num] = items
    store.last_event_at = time.time()


# ============================================================
# 抓取节奏：固定翻 N 页（每滚一次都等响应回来）
# ============================================================

def scrape_fixed_pages(
    page,
    store: CaptureStore,
    tracker: RankAPITracker,
    category: str,
    target_pages: int,
    settle_grace_s: float = 10.0,
    trigger_window_s: float = 0.8,
    max_total_s: float = 90.0,
    max_empty_rounds: int = 3,
) -> int:
    """
    简化版滚动：目标翻 target_pages 页，每页都「滚 → 等响应回来」。
    与 scrape_category_continuous 的区别：不以 idle 判到底，而是固定页数。
    兜底：连续 max_empty_rounds 次空滚（既无 in-flight 也无新请求）→ 提早退出。
    """
    start = time.time()
    empty_rounds = 0

    while time.time() - start < max_total_s:
        cur = len(store.pages.get(category, {}))
        if cur >= target_pages:
            break

        # 加载中？等回来
        if tracker.in_flight > 0:
            wait_until_settled(page, tracker, timeout_s=settle_grace_s)
            empty_rounds = 0
            continue

        req_before = tracker.requests_total
        natural_scroll_round(page)
        page.wait_for_timeout(int(trigger_window_s * 1000))

        if tracker.requests_total > req_before:
            # 触发了请求，等响应回来再继续下一页
            wait_until_settled(page, tracker, timeout_s=settle_grace_s)
            empty_rounds = 0
        else:
            empty_rounds += 1
            if empty_rounds >= max_empty_rounds:
                print(f"  [info] 连续 {max_empty_rounds} 次空滚，提早退出（已抓 {cur}/{target_pages} 页）")
                break
    else:
        print(f"  [warn] 达到 max_total={max_total_s}s 仍未抓满 {target_pages} 页")
    return len(store.pages.get(category, {}))


# ============================================================
# 过滤 + 去重（cover 专用，按 words_increase）
# ============================================================

def flatten_keyword_results(
    items: List[Dict[str, Any]],
    release_after: int,
    top_n: int,
    country_id: int,
    bucket: str = DEFAULT_BUCKET,
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]]]:
    """
    过滤 + 去重 + 字段映射。

    关键词增长榜的语义：按 ranking 取前 N 名（不是按阈值过滤）。
    items 已经是接口按 ranking 升序返回的，这里再 sort 一遍以防万一。
    """
    seen: Set[str] = set()
    matched: List[Dict[str, Any]] = []

    # 按 ranking 升序排序（接口通常已经排好；防御性 sort）
    sorted_items = sorted(
        items,
        key=lambda it: (it.get("ranking") if isinstance(it.get("ranking"), (int, float)) else 1e9),
    )

    for it in sorted_items:
        app = it.get("app") or {}
        words_incr = it.get("words_increase")
        rel = app.get("release_time")

        # months 过滤（仍生效，控制 app 上架时间窗口）
        if rel is None or not isinstance(rel, (int, float)) or rel < release_after:
            continue

        # 去重 key（同 fetch_rank_apps.app_unique_key 顺序）
        key = (
            str(app.get("id"))
            if app.get("id") not in (None, "") else
            str(app.get("app_id") or app.get("bundle_id") or app.get("name"))
        )
        if key in seen:
            continue
        seen.add(key)

        rel_iso = (
            datetime.fromtimestamp(int(rel), tz=timezone.utc).isoformat()
            if rel else None
        )

        # words_increase 不是过滤条件，但仍存进字段（用于排序/展示）
        wi = float(words_incr) if isinstance(words_incr, (int, float)) else 0.0

        enriched = {
            "category": bucket,
            "id": app.get("id"),
            "name": app.get("name"),
            "app_id": app.get("app_id"),
            "bundle_id": app.get("bundle_id"),
            "release_time": rel,
            "release_time_iso": rel_iso,
            # ★ 关键映射：dashboard 卡片用 rank_increase 排序；这里给它 words_increase 的值
            "rank_increase": wi,
            # cover 榜的额外字段
            "words_increase": wi,
            "words_count": it.get("words_count"),
            "top3_words_increase": it.get("top3_words_increase"),
            "top10_words_increase": it.get("top10_words_increase"),
            "top3_words_count": it.get("top3_words_count"),
            "top10_words_count": it.get("top10_words_count"),
            "cover_ranking": it.get("ranking"),
            # detail_url 用 app 字段拼
            "detail_url": build_app_detail_url(
                app, fallback_market_id=1, fallback_country_id=country_id,
            ),
            # raw = app 子对象（dashboard 卡片读 raw.logo / raw.developer.name / raw.genre.name / ...）
            "raw": app,
        }
        matched.append(enriched)

        # 取前 N 名（top_n=0 不限）
        if top_n and len(matched) >= top_n:
            break

    by_category = {bucket: matched}
    global_unique = list(matched)  # 单桶，等价
    return by_category, global_unique


def write_outputs_keyword(
    by_category: Dict[str, List[Dict[str, Any]]],
    global_unique: List[Dict[str, Any]],
    out_dir: Path,
    extra_meta: Optional[Dict[str, Any]] = None,
) -> None:
    """与 updown 一致的输出文件名 + schema。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "rank_filtered_by_category.json"
    csv_path = out_dir / "rank_filtered_global_unique.csv"

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "category_count": len(by_category),
        "global_unique_count": len(global_unique),
        "by_category": by_category,
    }
    if extra_meta:
        payload.update(extra_meta)
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    fields = [
        "category", "id", "name", "app_id", "bundle_id",
        "release_time", "release_time_iso",
        "rank_increase", "words_increase", "words_count",
        "top3_words_increase", "top10_words_increase",
        "cover_ranking", "detail_url",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in global_unique:
            w.writerow({k: r.get(k) for k in fields})

    print(f"[OK] JSON: {json_path}")
    print(f"[OK] CSV : {csv_path}")
    print(f"[OK] Global unique: {len(global_unique)}")
    for cat, rows in by_category.items():
        print(f"  - {cat}: {len(rows)}")


# ============================================================
# 主流程
# ============================================================

def run(args: argparse.Namespace) -> int:
    profile_dir = Path(args.profile_dir).resolve()
    out_dir = Path(args.output).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    time_ms = args.time_ms or int(time.time() * 1000)

    # 决定要抓的分类列表（带 genre_id）
    selected_cats = [c.strip() for c in (args.categories or "").split(",") if c.strip()]
    if not selected_cats:
        # 没传 = 抓所有 mapping 已知的分类
        selected_cats = list(KEYWORD_CATEGORY_MAP.keys())
    cat_with_id: List[Tuple[str, int]] = []
    for c in selected_cats:
        gid = KEYWORD_CATEGORY_MAP.get(c)
        if gid is None:
            print(f"[WARN] 未知分类 {c!r}（KEYWORD_CATEGORY_MAP 缺映射），跳过", file=sys.stderr)
            continue
        cat_with_id.append((c, gid))
    if not cat_with_id:
        print("[ERROR] 没有可抓的分类（白名单与已知 mapping 无交集）", file=sys.stderr)
        return 1
    print(f"[INFO] 计划抓取分类: {[c for c, _ in cat_with_id]}")

    # 初始 URL（仅用于触发登录检测；用户传 --url 优先）
    initial_url = args.url or COVER_URL_TEMPLATE.format(
        country_id=args.country_id, genre_id=cat_with_id[0][1], time_ms=time_ms,
    )

    api_records: List[Dict[str, Any]] = []
    store = CaptureStore()
    tracker = RankAPITracker(KEYWORD_RANK_API)

    # 累计每个分类的原始 items
    items_by_cat: Dict[str, List[Dict[str, Any]]] = {}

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
            if KEYWORD_RANK_API not in url:
                return
            try:
                payload = resp.json()
            except Exception:
                return
            if isinstance(payload, dict) and payload.get("code") == 0:
                add_cover_response(store, url, payload)

        # 必须 BEFORE goto 才能捕获首页 page=1 请求
        page.on("request", tracker.on_request)
        page.on("response", tracker.on_response)
        page.on("response", on_response)

        # ---- 第一次 goto：触发登录检测 ----
        # 设当前 bucket = 第一个 cat，这样 goto 触发的响应能直接入桶
        first_cat, first_gid = cat_with_id[0]
        store.current_category = first_cat
        print(f"[INFO] 打开页面: {initial_url}")
        try:
            page.goto(initial_url, wait_until="networkidle", timeout=60_000)
        except Exception as exc:
            print(f"[WARN] networkidle 等待失败，回退到 load: {exc}", file=sys.stderr)
            try:
                page.wait_for_load_state("load", timeout=15_000)
            except Exception as exc2:
                print(f"[WARN] load 等待也失败（继续）: {exc2}", file=sys.stderr)
        print(f"[INFO] 加载完成，当前地址: {page.url}")
        handle_login_if_needed(
            page, initial_url,
            qr_dir=Path(args.qr_dir).resolve(),
            web_host=args.web_host,
            web_port=args.web_port,
            web_timeout_s=args.web_timeout,
            no_web=args.no_web,
        )

        # ---- 主循环：每个分类 navigate 到对应 URL 抓 N 页 ----
        for idx, (cat, gid) in enumerate(cat_with_id):
            cat_url = COVER_URL_TEMPLATE.format(
                country_id=args.country_id, genre_id=gid, time_ms=time_ms,
            )
            store.current_category = cat
            print(f"[INFO] [{idx+1}/{len(cat_with_id)}] 抓取分类: {cat} (genre_id={gid})")

            # 第一个 cat 已经在初始 goto 时加载过；后续 cat 需要 navigate
            need_goto = (idx > 0) or (initial_url != cat_url)
            if need_goto:
                # drain 上一次响应
                wait_until_settled(page, tracker, timeout_s=3.0)
                try:
                    page.goto(cat_url, wait_until="networkidle", timeout=45_000)
                except Exception:
                    try:
                        page.wait_for_load_state("load", timeout=15_000)
                    except Exception:
                        pass

            # 等首页 page=1 响应入库
            wait_until_settled(page, tracker, timeout_s=args.switch_timeout)

            # 固定翻 N 页
            n_pages = scrape_fixed_pages(
                page, store, tracker, cat,
                target_pages=args.target_pages,
                settle_grace_s=args.settle_grace,
                trigger_window_s=args.trigger_window,
                max_total_s=args.max_total_s,
            )

            # 把该分类的所有页面 items 拍平存起来
            page_map = store.pages.get(cat, {})
            cat_items: List[dict] = []
            for pn in sorted(page_map.keys()):
                cat_items.extend(page_map[pn])
            items_by_cat[cat] = cat_items
            print(f"  └─ {cat}: {n_pages} 页 / {len(cat_items)} 条 "
                  f"(rank API: {tracker.requests_total}↑/{tracker.responses_total}↓)")

        dump_aux(out_dir, page, context, api_records)

        print("[INFO] 关闭浏览器...")
        context.close()

    # ---- 过滤 + 去重 + 写出（每个 cat 单独 flatten 后合并） ----
    merged_by_cat: Dict[str, List[Dict[str, Any]]] = {}
    merged_global: List[Dict[str, Any]] = []
    seen_global: Set[str] = set()
    for cat, items in items_by_cat.items():
        bc, gu = flatten_keyword_results(
            items=items,
            release_after=months_ago_epoch(args.months),
            top_n=args.top_n,
            country_id=args.country_id,
            bucket=cat,
        )
        merged_by_cat[cat] = bc.get(cat, [])
        for r in gu:
            k = r.get("id") or r.get("app_id") or r.get("bundle_id") or r.get("name")
            if k in seen_global:
                continue
            seen_global.add(k)
            merged_global.append(r)
    by_category = merged_by_cat
    global_unique = merged_global

    write_outputs_keyword(
        by_category, global_unique, out_dir,
        extra_meta={
            "rank_type": "keyword",
            "filter_params": {
                "rank_type": "keyword",
                "url": initial_url,
                "country_id": args.country_id,
                "time_ms": time_ms,
                "months": int(args.months),
                "top_n": int(args.top_n),
                "target_pages": int(args.target_pages),
                "categories_white_list": [c for c, _ in cat_with_id],
                "category_genre_id_map": {c: g for c, g in cat_with_id},
            },
        },
    )

    print("[DONE] 完成。下次直接运行将复用 .playwright-profile/ 里的登录态。")
    return 0


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="点点关键词增长榜 (cover) scraper")
    parser.add_argument("--url", default="", help="目标页面 URL（空 = 按 country/time 拼）")
    parser.add_argument("--country-id", type=int, default=75,
                        help="国家 id（75=CN, 24=US）")
    parser.add_argument("--time-ms", type=int, default=0,
                        help="时间戳（毫秒；0 = now）")
    parser.add_argument("--profile-dir", default="./.playwright-profile", help="浏览器持久化目录")
    parser.add_argument("--output", default="./output", help="输出目录")
    parser.add_argument("--months", type=int, default=14, help="上架时间窗口（月）")
    parser.add_argument("--min-increase", type=float, default=0.0,
                        help="（兼容用，保留 CLI flag；keyword 榜不按此过滤）")
    parser.add_argument("--top-n", type=int, default=50,
                        help="取按 ranking 排序的前 N 名（0 = 不限）")
    parser.add_argument("--categories", default="",
                        help="逗号分隔的分类白名单（按 KEYWORD_CATEGORY_MAP 映射 genre_id）；"
                             "空 = 抓所有已知 mapping 的分类")
    parser.add_argument("--switch-timeout", type=float, default=12.0,
                        help="切换/首屏等 in-flight 0→1→0 完成的最大秒数")
    parser.add_argument("--settle-grace", type=float, default=10.0,
                        help="滚动期间，单次响应最长等多久（in_flight>0 时）")
    parser.add_argument("--trigger-window", type=float, default=0.8,
                        help="scroll 后等 request 出现的窗口（秒）")
    parser.add_argument("--target-pages", type=int, default=5,
                        help="固定翻多少页（默认 5）；每页约 50 条")
    parser.add_argument("--max-total-s", type=float, default=90.0,
                        help="抓取总时长硬上限（秒）")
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
