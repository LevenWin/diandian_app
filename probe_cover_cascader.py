#!/usr/bin/env python3
"""
交互式探针：扒 cover 页面所有「分类 → genre_id」mapping。

操作流程:
    1. 跑这个脚本，浏览器打开 cover 页面
    2. 在浏览器里手动展开分类下拉（点击「应用」/分类切换器，让所有分类节点 mount 到 DOM）
    3. 回到终端按回车
    4. 脚本 dump 当前 DOM，自动解析 el-cascader-node 提取 mapping
    5. 输出到终端 + 写到 output/_keyword_probe/genre_mapping.json
"""

from __future__ import annotations
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright


HERE = Path(__file__).resolve().parent
PROFILE = HERE / ".playwright-profile"
OUT = HERE / "output" / "_keyword_probe"
TARGET_URL = (
    "https://app.diandian.com/rank/cover-2-1-75-1-140-0-0?time=1778311823496&device=1"
)


def parse_cascader_mapping(html: str) -> dict[str, int]:
    """
    解析每个 el-cascader-node li:
      <li class="...el-cascader-node...">
        <input ... value="142">      ← genre_id
        <span class="el-cascader-node__label">
          <div title="图书">图书</div>  OR  纯文本「图书」
        </span>
      </li>
    """
    mapping: dict[str, int] = {}
    for m in re.finditer(
        r'<li[^>]*class="[^"]*el-cascader-node[^"]*"[^>]*>(.*?)</li>',
        html, re.DOTALL,
    ):
        block = m.group(1)
        v = re.search(r'<input[^>]*value="(\d+)"', block)
        if not v:
            continue
        gid = int(v.group(1))
        # label：先优先 div title=""，其次 div 内文本，再 span 文本
        name = None
        m_title = re.search(
            r'<div[^>]*title="([^"]+)"',
            block,
        )
        if m_title:
            name = m_title.group(1).strip()
        if not name:
            m_text = re.search(
                r'class="[^"]*el-cascader-node__label[^"]*"[^>]*>\s*'
                r'(?:<[^>]+>)*\s*([^<>]{1,30})',
                block,
            )
            if m_text:
                name = re.sub(r'\s+', ' ', m_text.group(1)).strip()
        if name:
            mapping[name] = gid
    return mapping


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),
            channel="chrome",
            headless=False,
            viewport={"width": 1512, "height": 982},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        print(f"[INFO] 打开: {TARGET_URL}")
        try:
            page.goto(TARGET_URL, wait_until="networkidle", timeout=60_000)
        except Exception as e:
            print(f"[WARN] networkidle 超时（继续）: {e}")
            try:
                page.wait_for_load_state("load", timeout=15_000)
            except Exception:
                pass

        print("=" * 64)
        print("[ACTION] 现在请在浏览器里：")
        print("  1. 找到分类切换控件（cover 页面有「应用 > 子分类」级联下拉）")
        print("  2. 点开它让所有 26 个子分类显示出来")
        print("  3. 回到终端按回车继续")
        print("=" * 64)
        try:
            input("> 展开分类下拉后按回车: ")
        except EOFError:
            pass

        page.wait_for_timeout(500)
        html = page.content()
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        snap = OUT / f"page_with_cascader_{ts}.html"
        snap.write_text(html, encoding="utf-8")
        print(f"[OK] 当前 HTML → {snap}")

        mapping = parse_cascader_mapping(html)
        print(f"\n=== 解析到 {len(mapping)} 个 (name → genre_id) ===")
        for name, gid in sorted(mapping.items(), key=lambda x: x[1]):
            print(f"  {gid:>5} → {name!r}")

        out_json = OUT / "genre_mapping.json"
        out_json.write_text(
            json.dumps(mapping, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        print(f"\n[OK] mapping → {out_json}")

        # 已知 26 项的覆盖统计
        SUB = ["全部应用","摄影与录像","娱乐","教育","效率","社交","生活","购物",
               "工具","音乐","图书","商务","财务","美食佳饮","健康健美","报刊杂志",
               "医疗","导航","新闻","参考资料","体育","旅游","天气","软件开发工具",
               "儿童","图形与设计"]
        covered = [c for c in SUB if c in mapping]
        missing = [c for c in SUB if c not in mapping]
        print(f"\n26 项标准子分类中：覆盖 {len(covered)}，缺 {len(missing)}")
        if missing:
            print(f"  缺：{missing}")

        ctx.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
