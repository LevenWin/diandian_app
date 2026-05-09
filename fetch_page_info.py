#!/usr/bin/env python3
"""
获取点点数据榜单页面信息，自动复用登录状态：
1. 使用持久化浏览器上下文，首次登录后自动保存会话
2. 获取页面基础信息和 API 响应
3. 输出到 JSON 文件并整理 API 接口信息
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.sync_api import BrowserContext, Page, sync_playwright


TARGET_URL = (
    "https://app.diandian.com/rank/updown-1-1-1-173-75-2"
    "?time=1774972800000-1775577599000&device=1&appType=0"
    "&genreRankStart=0&genreRankEnd=0&genreTypeRankStart=0&genreTypeRankEnd=0"
    "&rankStart=0&rankEnd=0"
)


@dataclass
class PageInfo:
    """页面信息收集器"""
    title: str = ""
    url: str = ""
    cookies: List[Dict[str, Any]] = field(default_factory=list)
    api_responses: List[Dict[str, Any]] = field(default_factory=list)
    page_html: str = ""
    generated_at: str = ""


def resolve_context_options(args: argparse.Namespace) -> Dict[str, Any]:
    """获取浏览器上下文配置"""
    return {
        "headless": args.headless,
        "viewport": {"width": 1512, "height": 982},
        "channel": "chrome",
        "user_data_dir": str(Path(args.profile_dir).resolve()),
        "java_script_enabled": True,
    }


def is_login_page(page: Page) -> bool:
    """检测是否为登录页面"""
    # 检查 URL 是否包含登录相关路径
    if "/login" in page.url.lower() or "/signin" in page.url.lower():
        return True
    
    # 检查页面是否包含登录表单元素
    login_selectors = [
        'input[type="password"]',
        'input[type="email"]',
        'input[name*="username"]',
        'input[name*="password"]',
        'form#login',
        '.login-form',
        '#login-form',
    ]
    
    for selector in login_selectors:
        try:
            if page.locator(selector).count() > 0:
                return True
        except Exception:
            pass
    
    # 检查页面文本
    login_texts = [
        "请登录",
        "登录",
        "Sign In",
        "Signin",
        "Login",
        "用户名",
        "密码",
        "账号",
    ]
    
    for text in login_texts:
        try:
            if page.get_by_text(text).count() > 0:
                return True
        except Exception:
            pass
    
    return False


def wait_for_login(page: Page) -> None:
    """等待用户完成登录"""
    print("\n" + "="*60)
    print("[INFO] 检测到登录页面")
    print("[INFO] 请在打开的浏览器中完成登录")
    print("[INFO] 登录完成后按回车键继续...")
    print("="*60 + "\n")
    
    # 等待用户按回车
    input("")
    
    # 等待页面跳转和加载
    print("[INFO] 等待页面加载...")
    page.wait_for_timeout(3000)


def run(args: argparse.Namespace) -> int:
    out_dir = Path(args.output).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    
    page_info = PageInfo()
    
    with sync_playwright() as p:
        context_options = resolve_context_options(args)
        context: BrowserContext = p.chromium.launch_persistent_context(**context_options)
        page = context.pages[0] if context.pages else context.new_page()
        
        # 收集 API 响应
        api_responses = []
        
        def on_response(resp):
            url = resp.url
            # 只记录点点数据的 API
            if "diandian.com" in url and ("/api/" in url or "/v1/" in url):
                try:
                    payload = resp.json()
                    api_responses.append({
                        "url": url,
                        "method": resp.request.method,
                        "status": resp.status,
                        "headers": dict(resp.headers),
                        "response": payload,
                        "timestamp": time.time(),
                    })
                except Exception:
                    pass
        
        page.on("response", on_response)
        
        # 访问目标页面
        print(f"[INFO] 正在访问页面: {TARGET_URL}")
        page.goto(TARGET_URL, wait_until="networkidle")
        
        # 等待页面完全加载
        print("[INFO] 等待页面加载完成...")
        page.wait_for_timeout(3000)
        
        # 检查是否需要登录
        if is_login_page(page):
            wait_for_login(page)
        
        # 再次检查是否仍在登录页面（用户可能没登录就按回车）
        while is_login_page(page):
            print("[WARNING] 仍在登录页面，请完成登录后按回车")
            wait_for_login(page)
        
        print("[INFO] 已确认登录，开始收集数据...")
        
        # 等待页面完全稳定
        page.wait_for_timeout(2000)
        
        # 收集页面信息
        page_info.title = page.title()
        page_info.url = page.url
        page_info.cookies = context.cookies()
        page_info.api_responses = api_responses
        page_info.generated_at = datetime.now(timezone.utc).isoformat()
        
        # 获取页面 HTML（可选，用于调试）
        if args.include_html:
            page_info.page_html = page.content()
        
        # 提示用户操作完成
        print("\n[INFO] 数据收集完成，正在关闭浏览器...")
        context.close()
    
    # 整理 API 接口信息
    api_summary = []
    for api in api_responses:
        api_summary.append({
            "url": api["url"],
            "method": api["method"],
            "status": api["status"],
            "code": api["response"].get("code") if isinstance(api["response"], dict) else None,
            "msg": api["response"].get("msg") if isinstance(api["response"], dict) else None,
        })
    
    # 输出 JSON
    output = {
        "generated_at": page_info.generated_at,
        "page_title": page_info.title,
        "page_url": page_info.url,
        "cookie_count": len(page_info.cookies),
        "api_count": len(api_responses),
        "api_summary": api_summary,
        "api_responses": api_responses if args.include_full_api else [],
    }
    
    output_path = out_dir / "page_info.json"
    output_path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] 页面信息已保存到: {output_path}")
    
    # 输出 API 接口文档
    api_doc_path = out_dir / "api_doc.md"
    api_doc_content = generate_api_doc(api_summary, api_responses)
    api_doc_path.write_text(api_doc_content, encoding="utf-8")
    print(f"[OK] API 文档已保存到: {api_doc_path}")
    
    return 0


def generate_api_doc(summary: List[Dict[str, Any]], responses: List[Dict[str, Any]]) -> str:
    """生成 API 文档"""
    doc = f"""# 点点数据 API 接口文档

生成时间: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}

---

## 接口概览

共发现 {len(summary)} 个 API 接口：

| 序号 | 方法 | 状态 | URL |
|------|------|------|-----|
"""
    
    for i, api in enumerate(summary, 1):
        doc += f"| {i} | {api['method']} | {api['status']} | {api['url']} |\n"
    
    doc += "\n---\n\n## 接口详情\n\n"
    
    for api in responses:
        doc += f"### {api['method']} {api['url']}\n\n"
        doc += "**状态码**: " + str(api["status"]) + "\n\n"
        
        if isinstance(api["response"], dict):
            doc += "**响应示例**:\n\n```json\n"
            doc += json.dumps(api["response"], ensure_ascii=False, indent=2)
            doc += "\n```\n\n"
        doc += "---\n\n"
    
    return doc


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="获取点点数据页面信息并整理 API")
    parser.add_argument("--output", default="./output", help="输出目录")
    parser.add_argument("--profile-dir", default="./.playwright-profile", help="浏览器用户数据目录")
    parser.add_argument("--headless", action="store_true", help="无头模式")
    parser.add_argument("--include-html", action="store_true", help="包含页面 HTML")
    parser.add_argument("--include-full-api", action="store_true", help="包含完整 API 响应")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(run(parse_args(sys.argv[1:])))
