#!/usr/bin/env python3
"""
点点数据榜单 · 控制台

用法:
    python3 dashboard.py
    打开 http://localhost:5173/

功能:
    - 一键启动 / 停止 open_diandian.py 抓取
    - 实时显示状态（idle / starting / awaiting_login / scraping / done / error）
    - 登录环节：内嵌展示 .qr-tmp/qr.png 二维码，扫码即可
    - 数据展示：读取 output/rank_filtered_by_category.json，分类筛选 + 关键字搜索
"""

from __future__ import annotations

import csv
import copy
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional


HERE = Path(__file__).resolve().parent
QR_PATH = HERE / ".qr-tmp" / "qr.png"
LOG_PATH = HERE / ".qr-tmp" / "scrape.log"
SCRAPER_SCRIPT = HERE / "open_diandian.py"  # 兼容旧引用；实际由 RANK_TYPES 派发
OUTPUT_BASE = HERE / "output"

# 地区配置（country_id 对应点点 URL 路径里的第 5 段）
REGIONS: Dict[str, Dict[str, Any]] = {
    "CN": {"label": "中国", "country_id": 75},
    "US": {"label": "美国", "country_id": 24},
}

# 榜单类型配置（每个 type 对应一个 scraper 脚本）
RANK_TYPES: Dict[str, Dict[str, Any]] = {
    "updown":  {"label": "升降榜",       "script": "open_diandian.py",
                "supports_categories": True,  "time_mode": "range"},
    "keyword": {"label": "关键词增长榜", "script": "fetch_keyword_rank.py",
                "supports_categories": True,  "time_mode": "snapshot"},
}
DEFAULT_RANK_TYPE = "updown"

# 各 rank_type 的可选分类 fallback（前端 chip 多选用）
# updown: 从 page_full.html 扒出的「应用」大类下完整 26 项；CN/US 一致
UPDOWN_FALLBACK_CATS = [
    "全部应用", "摄影与录像", "娱乐", "教育", "效率", "社交", "生活", "购物",
    "工具", "音乐", "图书", "商务", "财务", "美食佳饮", "健康健美", "报刊杂志",
    "医疗", "导航", "新闻", "参考资料", "体育", "旅游", "天气", "软件开发工具",
    "儿童", "图形与设计",
]
# keyword: 与 fetch_keyword_rank.KEYWORD_CATEGORY_MAP 同步；从 cover 页面 cascader 扒全
KEYWORD_FALLBACK_CATS = [
    "全部应用", "摄影与录像", "娱乐", "教育", "效率", "社交", "生活", "购物",
    "工具", "音乐", "图书", "商务", "财务", "美食佳饮", "健康健美", "报刊杂志",
    "医疗", "导航", "新闻", "参考资料", "体育", "旅游", "天气", "软件开发工具",
    "儿童", "图形与设计",
]


def fallback_cats_for(rank_type: str) -> List[str]:
    if rank_type == "updown":
        return list(UPDOWN_FALLBACK_CATS)
    if rank_type == "keyword":
        return list(KEYWORD_FALLBACK_CATS)
    return []
URL_TEMPLATE = (
    "https://app.diandian.com/rank/updown-1-1-1-173-{country_id}-2"
    "?time={start_ms}-{end_ms}&device=1&appType=0"
    "&genreRankStart=0&genreRankEnd=0&genreTypeRankStart=0&genreTypeRankEnd=0"
    "&rankStart=0&rankEnd=0"
)


def build_url(region: str, start_ms: int, end_ms: int) -> str:
    if region not in REGIONS:
        raise ValueError(f"unknown region: {region}")
    return URL_TEMPLATE.format(
        country_id=REGIONS[region]["country_id"],
        start_ms=int(start_ms),
        end_ms=int(end_ms),
    )


def region_output_dir(rank_type: str, region: str) -> Path:
    """新路径: output/{rank_type}/{region}/。"""
    return OUTPUT_BASE / rank_type / region


def region_results_path(rank_type: str, region: str) -> Path:
    return region_output_dir(rank_type, region) / "rank_filtered_by_category.json"


def region_csv_path(rank_type: str, region: str) -> Path:
    return region_output_dir(rank_type, region) / "rank_filtered_global_unique.csv"


def migrate_legacy_output_dirs() -> None:
    """
    一次性把旧路径 output/{region}/ 迁移到新路径 output/updown/{region}/。
    新路径不存在 OR 为空目录时都允许迁移。
    """
    import shutil
    def is_empty_dir(p: Path) -> bool:
        return p.is_dir() and not any(p.iterdir())

    legacy_to_new = []
    for region in REGIONS.keys():
        old = OUTPUT_BASE / region
        new = OUTPUT_BASE / "updown" / region
        if not (old.exists() and old.is_dir()):
            continue
        if new.exists() and not is_empty_dir(new):
            continue   # 新路径已有数据，跳过避免覆盖
        legacy_to_new.append((old, new))
    if not legacy_to_new:
        return
    print(f"[INFO] 迁移旧路径到 output/updown/...")
    for old, new in legacy_to_new:
        try:
            if new.exists() and is_empty_dir(new):
                new.rmdir()  # 删空 dir，让 shutil.move 能直接 rename
            new.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old), str(new))
            print(f"  {old.name}/ → updown/{new.name}/")
        except Exception as e:
            print(f"  [WARN] 迁移 {old} 失败: {e}")


# ---------- 分类粒度缓存：合并 / 恢复 ----------

_CSV_FIELDS = [
    "category", "id", "name", "app_id", "bundle_id",
    "release_time", "release_time_iso", "rank_increase", "detail_url",
]


def _recompute_global_unique(by_category: Dict[str, List[dict]]) -> List[dict]:
    """跨分类按 id 去重，与 fetch_rank_apps.flatten_and_filter 一致的 key 顺序。"""
    seen, out = set(), []
    for items in by_category.values():
        for it in items:
            k = (it.get("id") or it.get("app_id")
                 or it.get("bundle_id") or it.get("name"))
            if k in seen:
                continue
            seen.add(k)
            out.append(it)
    return out


def _write_csv(path: Path, global_unique: List[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=_CSV_FIELDS)
        w.writeheader()
        for r in global_unique:
            w.writerow({k: r.get(k) for k in _CSV_FIELDS})


def snapshot_region_cache(rank_type: str, region: str) -> Dict[str, Any]:
    """读 master，深拷贝快照。供 ScraperManager 在 start 前保存，merge/restore 用。"""
    p = region_results_path(rank_type, region)
    if not p.exists():
        return {"by_category": {}, "category_cached_at": {}}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return {
            "by_category": copy.deepcopy(d.get("by_category") or {}),
            "category_cached_at": copy.deepcopy(d.get("category_cached_at") or {}),
        }
    except Exception:
        return {"by_category": {}, "category_cached_at": {}}


def merge_scrape_into_master(rank_type: str, region: str, snapshot: Dict[str, Any]) -> bool:
    """
    scraper 退出 rc=0 后调用。
    scraper 刚把它本次抓的分类写到 master 文件里（覆盖了旧的）。
    现在把 snapshot 中的旧分类（本次没抓的）补回去，本次抓的保留 fresh。
    并重算 global_unique + CSV。
    """
    p = region_results_path(rank_type, region)
    if not p.exists():
        return False
    try:
        fresh = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return False

    fresh_by_cat: Dict[str, List[dict]] = fresh.get("by_category") or {}
    fresh_gen: str = fresh.get("generated_at") or datetime.now(timezone.utc).isoformat()

    # 合并：先放 snapshot 旧的，再用 fresh 覆盖被本次抓的分类
    merged_by_cat = dict(snapshot.get("by_category") or {})
    merged_at = dict(snapshot.get("category_cached_at") or {})
    for cat, items in fresh_by_cat.items():
        # 若本次抓得到 0 条数据（可能是登录中断），保守保留旧的
        if items:
            merged_by_cat[cat] = items
            merged_at[cat] = fresh_gen
        elif cat not in merged_by_cat:
            merged_by_cat[cat] = items  # 第一次空就空着

    global_unique = _recompute_global_unique(merged_by_cat)
    payload = {
        "generated_at": fresh_gen,
        "rank_type": rank_type,
        "category_count": len(merged_by_cat),
        "global_unique_count": len(global_unique),
        "category_cached_at": merged_at,
        "by_category": merged_by_cat,
    }
    # 保留 fresh 的 filter_params（本次抓取生效的筛选条件）
    if "filter_params" in fresh:
        payload["filter_params"] = fresh["filter_params"]
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_csv(region_csv_path(rank_type, region), global_unique)
    return True


def restore_region_cache_from_snapshot(rank_type: str, region: str, snapshot: Dict[str, Any]) -> bool:
    """scraper 失败时回滚。把快照写回去，避免半个 partial 结果留在 master。"""
    p = region_results_path(rank_type, region)
    bc = snapshot.get("by_category") or {}
    if not bc:
        # 没快照可恢复；保留 scraper 写的（可能比无好）
        return False
    global_unique = _recompute_global_unique(bc)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "rank_type": rank_type,
        "category_count": len(bc),
        "global_unique_count": len(global_unique),
        "category_cached_at": snapshot.get("category_cached_at") or {},
        "by_category": bc,
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_csv(region_csv_path(rank_type, region), global_unique)
    return True


# ============================================================
# DeepSeek 自然语言解析筛选条件
# ============================================================

DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_TOKEN_FILE = HERE / ".deepseek-token"


def _build_deepseek_system_prompt() -> str:
    """每次都注入今天日期，让相对/绝对日期都可解析。"""
    today_iso = datetime.now().strftime("%Y-%m-%d")
    return (
        f"今天是 {today_iso}。\n"
        "从用户的中文/英文描述中提取榜单筛选参数，"
        "严格只输出一个 JSON 对象，不要任何额外文本：\n"
        '{"months": <整数, 仅保留过去 N 个月内上架的 app, 默认 14>,\n'
        ' "min_increase": <数字, rank 增量严格大于此值, 默认 20>,\n'
        ' "min_rating": <0~5 的小数, app 评分大于等于此值, 默认 0>,\n'
        ' "time_range": {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD"} 或 null}\n'
        "若描述里提到榜单查询的时间窗口（如 '近 7 天' / '上个月' / '2026 年 1 月到 2 月' / "
        "'2026-01-15 至 2026-02-15'），把折算后的具体日期写到 time_range；"
        "否则 time_range 设为 null。\n"
        "示例 1: '过去 6 个月，rank 上升超过 50' → "
        '{"months": 6, "min_increase": 50, "min_rating": 0, "time_range": null}\n'
        "示例 2: '2026 年 1 月到 2 月，评分 4.5 以上' → "
        '{"months": 14, "min_increase": 20, "min_rating": 4.5, '
        '"time_range": {"start": "2026-01-01", "end": "2026-02-28"}}\n'
        "示例 3: '近 7 天 rank 涨 100' → "
        f'{{"months": 14, "min_increase": 100, "min_rating": 0, '
        f'"time_range": {{...今天前 7 天到今天...}}}}'
    )


def read_deepseek_token() -> Optional[str]:
    """优先 env，其次本地文件。返回 None 表示未配置。"""
    env = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if env:
        return env
    if DEEPSEEK_TOKEN_FILE.exists():
        try:
            t = DEEPSEEK_TOKEN_FILE.read_text(encoding="utf-8").strip()
            return t or None
        except Exception:
            return None
    return None


def deepseek_token_source() -> Optional[str]:
    """'env' | 'file' | None —— 仅描述来源，不返回 token 本身。"""
    if os.environ.get("DEEPSEEK_API_KEY", "").strip():
        return "env"
    if DEEPSEEK_TOKEN_FILE.exists():
        try:
            if DEEPSEEK_TOKEN_FILE.read_text(encoding="utf-8").strip():
                return "file"
        except Exception:
            pass
    return None


def write_deepseek_token(token: str) -> None:
    DEEPSEEK_TOKEN_FILE.write_text(token.strip(), encoding="utf-8")
    try:
        os.chmod(DEEPSEEK_TOKEN_FILE, 0o600)
    except Exception:
        pass


def delete_deepseek_token_file() -> bool:
    if DEEPSEEK_TOKEN_FILE.exists():
        DEEPSEEK_TOKEN_FILE.unlink()
        return True
    return False
# 旧的静态 prompt 保留为占位（实际已由 _build_deepseek_system_prompt 动态构造）。
DEEPSEEK_SYSTEM_PROMPT = "(replaced at call time by _build_deepseek_system_prompt)"


def parse_filter_with_deepseek(nl_text: str, timeout_s: float = 20.0) -> Dict[str, Any]:
    """调 DeepSeek API 把自然语言转成 {months, min_increase, min_rating}。
    Token 来源：DEEPSEEK_API_KEY 环境变量，或本地 .deepseek-token 文件。"""
    api_key = read_deepseek_token()
    if not api_key:
        raise RuntimeError("未配置 DeepSeek token（设环境变量 DEEPSEEK_API_KEY 或在网页里保存）")
    if not nl_text or not nl_text.strip():
        raise ValueError("自然语言描述为空")

    payload = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": _build_deepseek_system_prompt()},
            {"role": "user", "content": nl_text.strip()},
        ],
        "temperature": 0,
        "max_tokens": 200,
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        DEEPSEEK_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    parsed = json.loads(content)

    months = max(1, min(120, int(parsed.get("months", 14))))
    min_increase = max(0.0, min(10000.0, float(parsed.get("min_increase", 20))))
    min_rating = max(0.0, min(5.0, float(parsed.get("min_rating", 0))))

    # time_range：校验 + 标准化
    time_range: Optional[Dict[str, str]] = None
    tr = parsed.get("time_range")
    if isinstance(tr, dict):
        s, e = tr.get("start"), tr.get("end")
        try:
            sd = datetime.strptime(s, "%Y-%m-%d").date() if s else None
            ed = datetime.strptime(e, "%Y-%m-%d").date() if e else None
            if sd and ed and sd <= ed:
                time_range = {"start": sd.isoformat(), "end": ed.isoformat()}
        except Exception:
            time_range = None

    usage = body.get("usage", {})
    return {
        "months": months,
        "min_increase": min_increase,
        "min_rating": min_rating,
        "time_range": time_range,   # 可能为 null
        "usage": usage,
        "raw": parsed,
    }


# ============================================================
# Subprocess scraper manager
# ============================================================

class ScraperManager:
    """统一管理 open_diandian.py 子进程：start/stop/status，从 stdout 解析状态。"""

    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None
        self.state: str = "idle"           # idle | starting | awaiting_login | scraping | done | error
        self.message: str = ""
        self.started_at: Optional[float] = None
        self.ended_at: Optional[float] = None
        self.current_rank_type: Optional[str] = None
        self.current_region: Optional[str] = None
        self.current_url: Optional[str] = None
        self.lock = threading.Lock()
        self._log_buf: List[str] = []
        self._max_log = 1000
        # scraper 启动前快照该 (rank_type, region) 的 master cache
        self._cache_snapshot: Dict[str, Any] = {}

    # ----- public

    def start(
        self,
        rank_type: str,
        region: str,
        start_ms: int,
        end_ms: int,
        months: int = 14,
        min_increase: float = 20.0,
        categories: Optional[List[str]] = None,
    ) -> bool:
        if rank_type not in RANK_TYPES:
            raise ValueError(f"unknown rank_type: {rank_type}")
        if region not in REGIONS:
            raise ValueError(f"unknown region: {region}")
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return False

            rt_cfg = RANK_TYPES[rank_type]
            script_path = HERE / rt_cfg["script"]
            out_dir = region_output_dir(rank_type, region)

            cmd: List[str] = [sys.executable, "-u", str(script_path), "--no-web",
                              "--output", str(out_dir),
                              "--months", str(int(months)),
                              "--min-increase", str(float(min_increase))]

            if rank_type == "updown":
                # updown 用 URL 模板（带 time 范围）+ 可选 categories 白名单
                url = build_url(region, start_ms, end_ms)
                cmd += ["--url", url]
                if categories:
                    seen, clean = set(), []
                    for c in categories:
                        c = (c or "").strip()
                        if c and c not in seen:
                            seen.add(c); clean.append(c)
                    if clean:
                        cmd += ["--categories", ",".join(clean)]
            elif rank_type == "keyword":
                # keyword/cover 单时刻；用 country_id + time_ms（取 end_ms 作为快照）
                # min_increase 在 keyword 语义里复用为「取前 N 名」
                # categories 通过 KEYWORD_CATEGORY_MAP 映射 → URL navigate
                country_id = REGIONS[region]["country_id"]
                top_n = max(0, int(min_increase))
                cmd += ["--country-id", str(country_id),
                        "--time-ms", str(int(end_ms)),
                        "--top-n", str(top_n)]
                if categories:
                    seen, clean = set(), []
                    for c in categories:
                        c = (c or "").strip()
                        if c and c not in seen:
                            seen.add(c); clean.append(c)
                    if clean:
                        cmd += ["--categories", ",".join(clean)]
                url = (
                    "https://app.diandian.com/rank/"
                    f"cover-2-1-{country_id}-1-140-0-0?time={int(end_ms)}&device=1"
                )
            else:
                raise ValueError(f"rank_type {rank_type} 没有 cmd 构造逻辑")

            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            self._cache_snapshot = snapshot_region_cache(rank_type, region)
            # 启动子进程；行缓冲，UTF-8
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(HERE),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self.state = "starting"
            self.message = ""
            self.started_at = time.time()
            self.ended_at = None
            self.current_rank_type = rank_type
            self.current_region = region
            self.current_url = url
            self._log_buf.clear()
            t = threading.Thread(target=self._watch, daemon=True)
            t.start()
        return True

    def stop(self) -> bool:
        with self.lock:
            if not self.proc or self.proc.poll() is not None:
                return False
            try:
                self.proc.terminate()
            except Exception:
                pass
        # 给 5s 优雅退出
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                self.proc.kill()
            except Exception:
                pass
        return True

    def status(self) -> Dict[str, Any]:
        running = bool(self.proc and self.proc.poll() is None)
        return {
            "state": self.state,
            "running": running,
            "message": self.message,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "elapsed_s": (
                (self.ended_at or time.time()) - self.started_at
                if self.started_at else None
            ),
            "qr_available": QR_PATH.exists(),
            "current_rank_type": self.current_rank_type,
            "current_region": self.current_region,
            "current_url": self.current_url,
            "log_tail": self._log_buf[-40:],
        }

    # ----- internal

    def _watch(self) -> None:
        proc = self.proc
        if not proc or not proc.stdout:
            return
        try:
            with LOG_PATH.open("w", encoding="utf-8") as logf:
                for raw in proc.stdout:
                    line = raw.rstrip("\n")
                    self._append_log(line)
                    try:
                        logf.write(line + "\n")
                        logf.flush()
                    except Exception:
                        pass
                    self._update_state_from_line(line)
        finally:
            rc = proc.wait()
            with self.lock:
                self.ended_at = time.time()
                rank_type = self.current_rank_type
                region = self.current_region
                snap = self._cache_snapshot
                if rc == 0:
                    self.state = "done"
                else:
                    if self.state != "done":
                        self.state = "error"
                        self.message = f"exit code {rc}"
            # ---- 缓存合并 / 回滚（在锁外做磁盘 I/O，避免阻塞 status 调用） ----
            if rank_type and region:
                try:
                    if rc == 0:
                        merge_scrape_into_master(rank_type, region, snap)
                    else:
                        restore_region_cache_from_snapshot(rank_type, region, snap)
                except Exception as e:
                    print(f"[WARN] scrape 后处理失败 (rc={rc}): {e}", file=sys.stderr)

    def _append_log(self, line: str) -> None:
        self._log_buf.append(line)
        if len(self._log_buf) > self._max_log:
            self._log_buf = self._log_buf[-self._max_log :]

    def _update_state_from_line(self, line: str) -> None:
        # 强信号：[STATE] xxx 是 open_diandian.py 显式发出的状态
        if "[STATE] awaiting_login" in line:
            self.state = "awaiting_login"
            return
        if "[STATE] login_done" in line:
            self.state = "scraping"
            return
        # 弱信号
        if "需要登录" in line or "qr-login-wrap 已可见" in line:
            if self.state in ("starting", "scraping"):
                self.state = "awaiting_login"
        elif "登录态有效" in line or "检测到已登录" in line:
            self.state = "scraping"
        elif "抓取分类:" in line:
            self.state = "scraping"
        elif "[DONE]" in line:
            self.state = "done"


# ============================================================
# Index HTML  (single-file SPA)
# ============================================================

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>点点数据榜单 · 控制台</title>
<style>
  /* === Design tokens (per design.md, Nike retail chrome) === */
  :root {
    --ink: #111111;
    --canvas: #ffffff;
    --soft-cloud: #f5f5f5;
    --hairline: #cacacb;
    --hairline-soft: #e5e5e5;
    --charcoal: #39393b;
    --ash: #4b4b4d;
    --mute: #707072;
    --stone: #9e9ea0;
    --sale: #d30005;
    --success: #007d48;

    --r-md: 24px;       /* search/date pill */
    --r-lg: 30px;       /* CTA pill */
    --r-full: 9999px;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; }
  /* HTML5 hidden 属性必须能压过 display:flex / grid / block 等类规则 */
  [hidden] { display: none !important; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Helvetica Neue", "PingFang SC", Helvetica, Arial, sans-serif;
    color: var(--ink); background: var(--canvas);
    line-height: 1.5; -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
  }
  a { color: inherit; text-decoration: none; }
  button { font-family: inherit; }

  /* === Topbar (utility + primary nav merged for this internal tool) === */
  .topbar {
    background: var(--canvas);
    border-bottom: 1px solid var(--hairline);
    padding: 24px 32px 22px;
  }
  .topbar h1 {
    margin: 0;
    font-size: 32px; font-weight: 500; line-height: 1.2;
    letter-spacing: -0.005em; text-transform: uppercase;
    color: var(--ink);
  }
  .topbar .sub {
    margin-top: 6px;
    font-size: 14px; color: var(--mute); font-weight: 500;
  }

  /* === Layout === */
  main {
    max-width: 1440px;
    margin: 0 auto;
    padding: 48px 32px 96px;
  }
  .stack > * + * { margin-top: 48px; }    /* section rhythm: 48px */

  /* === Card / section block === */
  .section { padding: 0; }
  .section-title {
    margin: 0 0 24px;
    font-size: 14px; font-weight: 500;
    letter-spacing: 0.06em; text-transform: uppercase;
    color: var(--ink);
  }
  .section-title .count {
    color: var(--mute);
    margin-left: 12px;
    font-weight: 500;
  }
  .divider { height: 1px; background: var(--hairline); margin: 0 0 24px; }

  /* === Buttons (pills) === */
  .btn {
    display: inline-flex; align-items: center; justify-content: center;
    height: 48px; padding: 0 32px;
    border: 1px solid var(--ink);
    border-radius: var(--r-lg);
    font-size: 16px; font-weight: 500; line-height: 1;
    background: var(--ink); color: var(--canvas);
    cursor: pointer;
    transition: opacity 0.15s, transform 0.15s;
    -webkit-appearance: none;
  }
  .btn:active { opacity: 0.55; transform: scale(0.97); }
  .btn:disabled { opacity: 0.35; cursor: not-allowed; }
  .btn.secondary {
    background: var(--soft-cloud); color: var(--ink); border-color: transparent;
  }
  .btn.outline {
    background: var(--canvas); color: var(--ink); border-color: var(--ink);
  }
  .btn.sm { height: 40px; padding: 0 20px; font-size: 14px; }

  /* === Filter chips === */
  .chips { display: flex; flex-wrap: wrap; gap: 8px; }
  .chip {
    display: inline-flex; align-items: center;
    height: 40px; padding: 0 16px;
    border: 1px solid var(--hairline);
    border-radius: var(--r-lg);
    background: var(--canvas); color: var(--ink);
    font-size: 14px; font-weight: 500;
    cursor: pointer;
    transition: background 0.12s, color 0.12s, border-color 0.12s;
  }
  .chip:active { transform: scale(0.97); }
  .chip.active {
    background: var(--ink); color: var(--canvas); border-color: var(--ink);
  }

  /* === Inputs (search + date) — soft-cloud pill === */
  .search, .date-input {
    height: 40px;
    padding: 0 16px;
    border: 1px solid transparent;
    border-radius: var(--r-md);
    background: var(--soft-cloud);
    color: var(--ink);
    font-family: inherit;
    font-size: 14px; font-weight: 500;
    outline: none;
    transition: background 0.12s, border-color 0.12s, box-shadow 0.12s;
  }
  .search { flex: 1; min-width: 200px; }
  .date-input { width: 160px; color-scheme: light; }
  .search::placeholder { color: var(--mute); font-weight: 400; }
  .search:focus, .date-input:focus {
    background: var(--canvas);
    border-color: var(--ink);
    /* signature "soft glove" focus halo from design.md */
    box-shadow: 0 0 0 6px var(--soft-cloud);
  }

  /* === Filter row layout === */
  .filter-line {
    display: flex; align-items: center; gap: 12px;
    margin-bottom: 12px; flex-wrap: wrap;
  }
  .filter-lbl {
    font-size: 12px; font-weight: 500;
    text-transform: uppercase; letter-spacing: 0.06em;
    color: var(--mute);
    min-width: 56px;
  }
  .filter-row { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin-bottom: 24px; }

  /* === Status — minimal text + dot === */
  .status-row { display: flex; flex-wrap: wrap; align-items: center; gap: 16px; margin-bottom: 24px; }
  .badge {
    display: inline-flex; align-items: center;
    font-size: 12px; font-weight: 500;
    text-transform: uppercase; letter-spacing: 0.06em;
    color: var(--mute);
  }
  .badge.dot::before {
    content: "";
    display: inline-block;
    width: 8px; height: 8px; border-radius: 50%;
    background: var(--stone); margin-right: 10px;
  }
  .badge.idle::before { background: var(--stone); }
  .badge.starting::before, .badge.scraping::before { background: var(--ink); animation: pulse 1.4s infinite; }
  .badge.starting, .badge.scraping { color: var(--ink); }
  .badge.awaiting_login::before { background: var(--sale); animation: pulse 1.4s infinite; }
  .badge.awaiting_login { color: var(--sale); }
  .badge.done::before { background: var(--success); }
  .badge.done { color: var(--success); }
  .badge.error::before { background: var(--sale); }
  .badge.error { color: var(--sale); }
  .meta { color: var(--mute); font-size: 12px; font-weight: 400; }
  @keyframes pulse {
    0%, 100% { opacity: 1; }
    50% { opacity: 0.4; }
  }

  /* === Action bar === */
  .actions { display: flex; flex-wrap: wrap; gap: 12px; }

  /* === Log === */
  details > summary {
    list-style: none; cursor: pointer;
    font-size: 12px; font-weight: 500;
    text-transform: uppercase; letter-spacing: 0.06em;
    color: var(--mute);
    padding: 16px 0;
    border-top: 1px solid var(--hairline-soft);
  }
  details > summary::-webkit-details-marker { display: none; }
  details > summary::after { content: " ↓"; }
  details[open] > summary::after { content: " ↑"; }
  .log-box {
    margin: 0;
    background: var(--ink);
    color: var(--soft-cloud);
    padding: 16px;
    border-radius: 0;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 12px;
    line-height: 1.55;
    max-height: 240px;
    overflow: auto;
    white-space: pre-wrap;
  }

  /* === QR banner — full-width above results === */
  .qr-banner {
    background: var(--soft-cloud);
    padding: 48px 32px;
    border-top: 1px solid var(--ink);
    border-bottom: 1px solid var(--ink);
    display: flex; flex-direction: column; align-items: center;
    text-align: center;
    gap: 24px;
  }
  .qr-banner h2 {
    margin: 0;
    font-size: 32px; font-weight: 500; line-height: 1.1;
    text-transform: uppercase; letter-spacing: -0.005em;
    color: var(--ink);
  }
  .qr-banner .qr-img-wrap {
    background: var(--canvas);
    width: 280px; height: 280px;
    display: flex; align-items: center; justify-content: center;
    padding: 20px;
  }
  .qr-banner img { display: block; width: 100%; height: auto; max-width: 240px; max-height: 240px; }
  .qr-banner .qr-instruction {
    font-size: 16px; font-weight: 500; color: var(--ink);
  }
  .qr-banner .qr-tip {
    font-size: 14px; color: var(--mute);
    max-width: 480px;
  }

  /* === Result grid === */
  .grid {
    display: grid;
    gap: 12px;
    /* 加宽到至少 460px，1440px 容器下约 3 列；窄屏自然降为 2 列 */
    grid-template-columns: repeat(auto-fill, minmax(460px, 1fr));
  }
  .app-card {
    display: grid;
    grid-template-columns: 88px 1fr auto;
    gap: 16px; align-items: start;
    padding: 18px 0;
    background: var(--canvas);
    border-radius: 0;
    border-bottom: 1px solid var(--hairline-soft);
    cursor: pointer;
    transition: background 0.12s;
  }
  .app-card:hover { background: var(--soft-cloud); }
  .app-icon {
    width: 88px; height: 88px;
    background: var(--soft-cloud) center/cover no-repeat;
    border-radius: 20px;            /* iOS-style 圆角 */
    flex-shrink: 0;
  }
  .app-body { min-width: 0; padding-right: 8px; padding-top: 2px; }
  .app-name {
    font-size: 16px; font-weight: 500; color: var(--ink);
    line-height: 1.35;
    margin-bottom: 4px;
    word-break: break-word;
  }
  .app-sub {
    font-size: 13px; color: var(--mute); font-weight: 500;
    word-break: break-word;
  }
  .app-tags {
    margin-top: 10px;
    display: flex; gap: 6px; flex-wrap: wrap;
  }
  .app-tag {
    display: inline-flex; align-items: center;
    height: 22px; padding: 0 10px;
    background: var(--soft-cloud); color: var(--ink);
    font-size: 12px; font-weight: 500;
    border-radius: var(--r-lg);
  }
  .app-tag.iap {
    background: var(--ink); color: var(--canvas);
  }
  .app-stats {
    margin-top: 10px;
    display: grid;
    grid-template-columns: 1fr 1fr;
    column-gap: 16px; row-gap: 4px;
    font-size: 12px; color: var(--mute); font-weight: 500;
  }
  .app-stats .row { display: flex; gap: 4px; align-items: baseline; min-width: 0; }
  .app-stats .lbl { color: var(--stone); text-transform: uppercase; letter-spacing: 0.04em; font-size: 10px; }
  .app-stats .val { color: var(--ink); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .app-stats .dim { color: var(--stone); font-weight: 500; }
  .rank-badge { text-align: right; min-width: 72px; align-self: start; padding-top: 2px; }
  .rank-badge .num {
    font-size: 28px; font-weight: 500; color: var(--ink);
    letter-spacing: -0.02em; line-height: 1;
  }
  .rank-badge .lbl {
    margin-top: 6px;
    font-size: 11px; color: var(--mute);
    text-transform: uppercase; letter-spacing: 0.06em; font-weight: 500;
  }

  .empty {
    text-align: center;
    padding: 96px 16px;
    color: var(--mute);
    font-size: 14px; font-weight: 500;
    text-transform: uppercase; letter-spacing: 0.06em;
  }

  /* fade for newly inserted rows */
  .fade-in { animation: fade-in 0.25s ease; }
  @keyframes fade-in { from { opacity: 0; } to { opacity: 1; } }

  /* === Responsive === */
  @media (max-width: 1023px) {
    main { padding: 32px 20px 64px; }
    .stack > * + * { margin-top: 32px; }
    .topbar { padding: 20px 20px 18px; }
    .topbar h1 { font-size: 28px; }
    .qr-banner { padding: 32px 20px; }
    .qr-banner h2 { font-size: 26px; }
  }
  @media (max-width: 599px) {
    main { padding: 24px 16px 48px; }
    .topbar h1 { font-size: 22px; }
    .grid { grid-template-columns: 1fr; }
    .qr-banner h2 { font-size: 22px; }
    .qr-banner .qr-img-wrap { width: 240px; height: 240px; }
  }
</style>
</head>
<body>

<header class="topbar">
  <h1>点点数据榜单</h1>
  <div class="sub">上升/下降最快榜 · 过去 14 个月上架 · rank 增量 &gt; 20</div>
</header>

<!-- QR banner: full-width, sits above main content when login required -->
<section class="qr-banner" id="qr-card" hidden>
  <h2>扫码登录</h2>
  <div class="qr-img-wrap"><img id="qr-img" alt="二维码"></div>
  <div class="qr-instruction">用微信扫一扫，关注公众号后即可完成登录</div>
  <div class="qr-tip">二维码每 4s 自动刷新；登录成功后将自动进入抓取阶段</div>
</section>

<main class="stack">
  <!-- 控制 -->
  <section class="section">
    <h2 class="section-title">Control</h2>
    <div class="divider"></div>

    <!-- 筛选：榜单类型 (rank type) -->
    <div class="filter-line">
      <span class="filter-lbl">Rank</span>
      <div class="chips" id="ranktype-chips"></div>
    </div>
    <!-- 筛选：地区 -->
    <div class="filter-line">
      <span class="filter-lbl">Region</span>
      <div class="chips" id="region-chips"></div>
    </div>
    <!-- 筛选：时间 -->
    <div class="filter-line">
      <span class="filter-lbl">Time</span>
      <div class="chips" id="time-chips">
        <span class="chip" data-time="7d">近 7 天</span>
        <span class="chip" data-time="14d">近 14 天</span>
        <span class="chip" data-time="30d">近 30 天</span>
        <span class="chip" data-time="custom">自定义</span>
      </div>
    </div>
    <div id="time-custom" class="filter-line" hidden>
      <span class="filter-lbl"></span>
      <input id="time-start" type="date" class="date-input">
      <span class="meta">至</span>
      <input id="time-end" type="date" class="date-input">
    </div>
    <div class="meta" id="time-readout" style="margin: 8px 0 16px;"></div>

    <!-- 抓取范围：分类多选（仅 updown 榜显示；keyword 榜没有分类轴） -->
    <div id="scrape-cat-block">
      <div class="filter-line">
        <span class="filter-lbl">分类</span>
        <div class="chips" id="scrape-cat-chips"></div>
        <button class="btn sm secondary" id="btn-cats-all">全选</button>
        <button class="btn sm secondary" id="btn-cats-none">清空</button>
      </div>
      <div class="meta" id="scrape-cat-status" style="margin: 6px 0 24px;"></div>
    </div>

    <!-- 筛选阈值：NL 解析 + 手动覆盖 -->
    <div class="filter-line">
      <span class="filter-lbl">规则</span>
      <input id="filter-nl" class="search" placeholder="自然语言描述（例：2026 年 1 月到 2 月，rank 涨 50，评分 4 分以上）">
      <button class="btn sm" id="btn-parse-filter">AI 解析</button>
    </div>
    <div class="filter-line">
      <span class="filter-lbl"></span>
      <span class="meta">过去</span>
      <input id="filter-months" type="number" class="date-input" min="1" max="120" value="14" style="width:88px;">
      <span class="meta" id="lbl-min-increase">月内上架，rank 增量 &gt;</span>
      <input id="filter-min-increase" type="number" class="date-input" min="0" max="10000" step="1" value="20" style="width:88px;">
      <span class="meta">，评分 ≥</span>
      <input id="filter-min-rating" type="number" class="date-input" min="0" max="5" step="0.1" value="0" style="width:80px;">
    </div>
    <div class="meta" id="parse-status" style="margin: 8px 0 24px;"></div>

    <div class="status-row">
      <span class="badge dot" id="status-badge">初始化</span>
      <span class="meta" id="status-meta"></span>
    </div>

    <div class="actions">
      <button class="btn" id="btn-start">开始抓取</button>
      <button class="btn outline" id="btn-stop" hidden>停止</button>
      <button class="btn secondary" id="btn-refresh-results">刷新结果</button>
    </div>

    <details style="margin-top:32px;">
      <summary>运行日志（最近 40 行）</summary>
      <pre class="log-box" id="log-box"></pre>
    </details>

    <details style="margin-top:8px;" id="ds-config-details">
      <summary>DeepSeek Token <span id="ds-status" class="meta" style="text-transform:none;letter-spacing:0;margin-left:8px;">检测中…</span></summary>
      <div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:12px;align-items:center;">
        <input id="ds-token-input" type="password" class="search" placeholder="sk-... 形式的 DeepSeek API Key" autocomplete="off" style="flex:1;min-width:240px;max-width:520px;">
        <button class="btn sm" id="btn-save-ds-token">保存</button>
        <button class="btn sm secondary" id="btn-clear-ds-token">清除</button>
      </div>
      <div class="meta" style="margin-top:8px;">
        优先级：环境变量 <code>DEEPSEEK_API_KEY</code> &gt; 本地 <code>.deepseek-token</code> 文件（自动 chmod 0600，不要 commit）
      </div>
      <div class="meta" id="ds-save-status" style="margin-top:6px;"></div>
    </details>
  </section>

  <!-- Results -->
  <section class="section">
    <h2 class="section-title">Results</h2>
    <div class="meta" id="results-summary" style="margin-bottom:16px;"></div>
    <div class="divider"></div>
    <div class="filter-row">
      <input id="search" class="search" placeholder="搜索 app 名 / 开发者 / bundle…">
      <div class="chips" id="cat-chips"></div>
    </div>
    <div id="grid" class="grid"></div>
  </section>
</main>

<script>
const STATE_LABELS = {
  idle:           "未启动",
  starting:       "启动中",
  awaiting_login: "等待扫码",
  scraping:       "抓取中",
  done:           "已完成",
  error:          "出错",
};

const elBadge   = document.getElementById('status-badge');
const elMeta    = document.getElementById('status-meta');
const elBtnStart= document.getElementById('btn-start');
const elBtnStop = document.getElementById('btn-stop');
const elBtnRefresh = document.getElementById('btn-refresh-results');
const elQrCard  = document.getElementById('qr-card');
const elQrImg   = document.getElementById('qr-img');
const elLog     = document.getElementById('log-box');
const elSearch  = document.getElementById('search');
const elChips   = document.getElementById('cat-chips');
const elGrid    = document.getElementById('grid');
const elSummary = document.getElementById('results-summary');

// 筛选 UI
const elRankTypeChips = document.getElementById('ranktype-chips');
const elScrapeCatBlock = document.getElementById('scrape-cat-block');
const elRegionChips  = document.getElementById('region-chips');
const elTimeChips    = document.getElementById('time-chips');
const elTimeCustom   = document.getElementById('time-custom');
const elTimeStart    = document.getElementById('time-start');
const elTimeEnd      = document.getElementById('time-end');
const elTimeReadout  = document.getElementById('time-readout');
const elScrapeCatChips  = document.getElementById('scrape-cat-chips');
const elScrapeCatStatus = document.getElementById('scrape-cat-status');
const elBtnCatsAll      = document.getElementById('btn-cats-all');
const elBtnCatsNone     = document.getElementById('btn-cats-none');
const elFilterNl        = document.getElementById('filter-nl');
const elFilterMonths    = document.getElementById('filter-months');
const elFilterMinIncr   = document.getElementById('filter-min-increase');
const elLblMinIncr      = document.getElementById('lbl-min-increase');
const elFilterMinRating = document.getElementById('filter-min-rating');
const elBtnParse        = document.getElementById('btn-parse-filter');
const elParseStatus     = document.getElementById('parse-status');
const elDsStatus        = document.getElementById('ds-status');
const elDsTokenInput    = document.getElementById('ds-token-input');
const elBtnSaveDsToken  = document.getElementById('btn-save-ds-token');
const elBtnClearDsToken = document.getElementById('btn-clear-ds-token');
const elDsSaveStatus    = document.getElementById('ds-save-status');
const elDsConfigDetails = document.getElementById('ds-config-details');

let resultsData = null;
let activeCategory = '__all__';
let regions = [];                 // 来自 /api/regions
let rankTypes = [];               // 来自 /api/rank-types
let activeRankType = localStorage.getItem('rankType') || 'updown';
let activeRegion = localStorage.getItem('region') || 'CN';
let timePreset = localStorage.getItem('timePreset') || '7d';
// 抓取范围（多选）：fallback 列表由后端 /api/categories 返回（按 rank_type）
// updown: 26 项「应用」大类下子分类；keyword: 与 KEYWORD_CATEGORY_MAP 同步
let availableScrapeCats = [];     // 该地区当前可选分类（cache 里有的 + fallback union）
let selectedScrapeCats = new Set(); // 当前选中

function fmtDate(d) {
  // YYYY-MM-DD
  return d.toISOString().slice(0, 10);
}
function dateInputToMs(input, endOfDay) {
  // input.value 是 YYYY-MM-DD（local），转毫秒 epoch
  if (!input.value) return null;
  const [y, m, d] = input.value.split('-').map(Number);
  // 用本地时区取 day boundary
  const dt = endOfDay
    ? new Date(y, m - 1, d, 23, 59, 59, 999)
    : new Date(y, m - 1, d, 0, 0, 0, 0);
  return dt.getTime();
}
function getTimeRange() {
  if (timePreset === 'custom') {
    const s = dateInputToMs(elTimeStart, false);
    const e = dateInputToMs(elTimeEnd,   true);
    return [s, e];
  }
  const days = { '7d': 7, '14d': 14, '30d': 30 }[timePreset] || 7;
  const now = new Date();
  const end = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 23, 59, 59, 999);
  const start = new Date(end.getTime() - days * 24 * 3600 * 1000 + 1);
  start.setHours(0, 0, 0, 0);
  return [start.getTime(), end.getTime()];
}
function regionLabel(key) {
  const r = regions.find(x => x.key === key);
  return r ? r.label : key;
}

function fmt(date) {
  if (!date) return '';
  const d = new Date(date * 1000);
  return d.toLocaleString('zh-CN', { hour12: false });
}

async function fetchStatus() {
  try {
    const r = await fetch('/api/status', { cache: 'no-store' });
    if (!r.ok) throw new Error(r.status);
    const s = await r.json();
    applyStatus(s);
  } catch (e) {
    elBadge.className = 'badge dot error';
    elBadge.textContent = '通讯失败';
  }
}

function applyStatus(s) {
  const lbl = STATE_LABELS[s.state] || s.state;
  elBadge.className = 'badge dot ' + s.state;
  elBadge.textContent = lbl;

  const parts = [];
  if (s.started_at) parts.push('开始: ' + fmt(s.started_at));
  if (s.elapsed_s != null) parts.push('已用 ' + Math.round(s.elapsed_s) + 's');
  if (s.message) parts.push(s.message);
  elMeta.textContent = parts.join(' · ');

  // buttons
  elBtnStart.disabled = s.running;
  elBtnStop.hidden = !s.running;

  // log
  elLog.textContent = (s.log_tail || []).join('\n');
  elLog.scrollTop = elLog.scrollHeight;

  // QR
  if (s.state === 'awaiting_login' && s.qr_available) {
    elQrCard.hidden = false;
    // refresh QR
    elQrImg.src = '/api/qr.png?t=' + Date.now();
  } else {
    elQrCard.hidden = true;
  }

  // results auto-load on done
  if (s.state === 'done' && resultsData == null) loadResults();
}

async function loadResults() {
  try {
    const r = await fetch('/api/results?rank_type=' + encodeURIComponent(activeRankType)
                          + '&region=' + encodeURIComponent(activeRegion),
                          { cache: 'no-store' });
    if (r.status === 404) {
      resultsData = { empty: true };
      renderResults();
      return;
    }
    if (!r.ok) {
      resultsData = { error: '加载失败 (HTTP ' + r.status + ')' };
      renderResults();
      return;
    }
    resultsData = await r.json();
    renderResults();
  } catch (e) {
    resultsData = { error: '加载失败: ' + e };
    renderResults();
  }
}

function renderResults() {
  if (!resultsData) {
    elSummary.textContent = '正在加载…';
    return;
  }
  if (resultsData.empty) {
    elSummary.textContent = '还没有「' + regionLabel(activeRegion) + '」的缓存数据';
    elGrid.innerHTML = '<div class="empty">点击上方「开始抓取」获取「' + regionLabel(activeRegion) + '」最新榜单</div>';
    elChips.innerHTML = '';
    return;
  }
  if (resultsData.error) {
    elSummary.textContent = resultsData.error;
    elGrid.innerHTML = '<div class="empty">' + resultsData.error + '</div>';
    elChips.innerHTML = '';
    return;
  }

  // 顶层 by_category 装的是「应用/游戏/教育」section，不是真正分类。
  // 真正分类是每个 item 的 raw.genre.name（如「摄影与录像」「工具」「财务」）。
  // 这里 flatten + dedup + 按 sub-genre 重新分组。
  const allRows = flattenAllRows();
  const genreCounts = {};
  for (const r of allRows) {
    const g = subGenre(r);
    genreCounts[g] = (genreCounts[g] || 0) + 1;
  }
  const sortedGenres = Object.entries(genreCounts)
    .sort((a, b) => b[1] - a[1])
    .map(([g]) => g);

  const gen = (resultsData.generated_at || '').slice(0, 19).replace('T', ' ');
  const filterDesc = formatFilterParams(resultsData);
  elSummary.textContent =
    (resultsData.rank_type_label || '') + ' · ' +
    (resultsData.region_label || regionLabel(activeRegion)) +
    '  ·  ' + allRows.length + ' 条 · ' + sortedGenres.length + ' 子分类' +
    (filterDesc ? '  ·  ' + filterDesc : '') +
    (gen ? '  ·  生成于 ' + gen : '');

  // render chips：「全部」+ 所有 sub-genre（按数量降序）
  const items = [
    { key: '__all__', label: '全部', count: allRows.length },
    ...sortedGenres.map(g => ({ key: g, label: g, count: genreCounts[g] })),
  ];
  // 切到不在新分类里的 active → 复位到全部
  if (activeCategory !== '__all__' && !sortedGenres.includes(activeCategory)) {
    activeCategory = '__all__';
  }
  elChips.innerHTML = '';
  for (const it of items) {
    const c = document.createElement('span');
    c.className = 'chip' + (activeCategory === it.key ? ' active' : '');
    c.textContent = it.label + ' · ' + it.count;
    c.onclick = () => { activeCategory = it.key; renderResults(); };
    elChips.appendChild(c);
  }

  renderGrid();
}

function formatFilterParams(data) {
  // 把 cache 里 filter_params 渲染成一行人类可读的 chip 串
  const fp = data && data.filter_params;
  if (!fp) return '';
  const parts = [];

  // 时间窗口
  if (fp.rank_type === 'updown' && fp.time_start_ms && fp.time_end_ms) {
    const fmt = (ms) => new Date(ms).toISOString().slice(0,10);
    parts.push(fmt(fp.time_start_ms) + ' → ' + fmt(fp.time_end_ms));
  } else if (fp.rank_type === 'keyword' && fp.time_ms) {
    parts.push('快照 ' + new Date(fp.time_ms).toISOString().slice(0,10));
  }

  // 上架时间窗口
  if (fp.months) parts.push('过去 ' + fp.months + ' 月上架');

  // 增量阈值（语义随 rank_type 变）
  if (fp.rank_type === 'updown' && fp.min_increase != null) {
    parts.push('rank 增量 > ' + fp.min_increase);
  } else if (fp.rank_type === 'keyword' && fp.top_n) {
    parts.push('取前 ' + fp.top_n + ' 名');
  }

  // 分类白名单
  if (Array.isArray(fp.categories_white_list) && fp.categories_white_list.length) {
    const n = fp.categories_white_list.length;
    parts.push(n <= 3
      ? '分类: ' + fp.categories_white_list.join('/')
      : '分类: ' + n + ' 个');
  }
  return parts.join(' · ');
}

function subGenre(r) {
  return (r.raw && r.raw.genre && r.raw.genre.name) || '其他';
}

function flattenAllRows() {
  // 把所有顶层 section 的 items 拍平 + 按 id 去重
  const seen = new Set();
  const out = [];
  for (const arr of Object.values(resultsData.by_category || {})) {
    for (const r of arr) {
      const k = r.id || r.app_id || r.bundle_id || r.name;
      if (seen.has(k)) continue;
      seen.add(k);
      out.push(r);
    }
  }
  return out;
}

function renderGrid() {
  const q = (elSearch.value || '').trim().toLowerCase();
  const minRating = parseFloat(elFilterMinRating.value) || 0;

  let rows = flattenAllRows();
  if (activeCategory !== '__all__') {
    rows = rows.filter(r => subGenre(r) === activeCategory);
  }
  // 显示侧评分过滤；min_rating > 0 时无 rating 字段的项也会被排除
  if (minRating > 0) {
    rows = rows.filter(r => {
      const v = r.raw && r.raw.rating;
      return typeof v === 'number' && v >= minRating;
    });
  }

  // sort: rank_increase desc
  rows.sort((a, b) => (b.rank_increase || 0) - (a.rank_increase || 0));

  // search
  if (q) {
    rows = rows.filter(r => {
      const blob = [
        r.name, r.bundle_id, r.app_id,
        r.raw && r.raw.developer && r.raw.developer.name,
        r.raw && r.raw.title,
        subGenre(r),
      ].filter(Boolean).join(' ').toLowerCase();
      return blob.includes(q);
    });
  }

  elGrid.innerHTML = '';
  if (!rows.length) {
    elGrid.innerHTML = '<div class="empty">没有匹配的 app</div>';
    return;
  }
  const frag = document.createDocumentFragment();
  for (const r of rows) {
    frag.appendChild(renderCard(r));
  }
  elGrid.appendChild(frag);
}

function fmtDateEpoch(sec) {
  if (!sec) return '';
  const d = new Date(sec * 1000);
  if (isNaN(d.getTime())) return '';
  return d.toISOString().slice(0, 10);
}

function fmtCount(n) {
  if (n == null) return '';
  if (n >= 10000) return (n / 10000).toFixed(n >= 100000 ? 0 : 1) + '万';
  return n.toLocaleString('en-US');
}

function renderCard(r) {
  const card = document.createElement('a');
  card.className = 'app-card fade-in';
  if (r.detail_url) { card.href = r.detail_url; card.target = '_blank'; card.rel = 'noopener'; }

  // icon
  const icon = document.createElement('div');
  icon.className = 'app-icon';
  const logo = r.raw && (r.raw.logo || r.raw.icon);
  if (logo) icon.style.backgroundImage = "url('" + logo + "')";

  // body
  const body = document.createElement('div');
  body.className = 'app-body';

  const name = document.createElement('div');
  name.className = 'app-name';
  name.textContent = r.name || '(unknown)';
  body.appendChild(name);

  const dev = r.raw && r.raw.developer && r.raw.developer.name;
  if (dev) {
    const sub = document.createElement('div');
    sub.className = 'app-sub';
    sub.textContent = dev;
    body.appendChild(sub);
  }

  // tags 行：分类 + 内购
  const tags = document.createElement('div');
  tags.className = 'app-tags';
  const genre = r.raw && r.raw.genre && r.raw.genre.name;
  if (genre) {
    const t = document.createElement('span'); t.className = 'app-tag'; t.textContent = genre;
    tags.appendChild(t);
  }
  const hasIap = r.raw && Array.isArray(r.raw.top_in_apps) && r.raw.top_in_apps.length > 0;
  if (hasIap) {
    const t = document.createElement('span'); t.className = 'app-tag iap';
    t.textContent = '内购 · ' + r.raw.top_in_apps.length;
    tags.appendChild(t);
  }
  body.appendChild(tags);

  // stats grid: 评分 / 评论 / 发布 / 更新
  const stats = document.createElement('div');
  stats.className = 'app-stats';
  function addStat(lbl, valHtml) {
    const row = document.createElement('div'); row.className = 'row';
    const l = document.createElement('span'); l.className = 'lbl'; l.textContent = lbl;
    const v = document.createElement('span'); v.className = 'val'; v.innerHTML = valHtml;
    row.appendChild(l); row.appendChild(v);
    stats.appendChild(row);
  }
  const rating = r.raw && r.raw.rating;
  const rcount = r.raw && r.raw.rating_count;
  if (rating != null) {
    addStat('评分', '★ ' + rating + (rcount != null ? ' <span class="dim">(' + fmtCount(rcount) + ')</span>' : ''));
  } else {
    addStat('评分', '<span class="dim">—</span>');
  }
  addStat('评论', rcount != null ? fmtCount(rcount) : '<span class="dim">—</span>');
  addStat('发布', fmtDateEpoch(r.release_time) || '<span class="dim">—</span>');
  const lastRel = r.raw && r.raw.last_release_time;
  addStat('更新', fmtDateEpoch(lastRel) || '<span class="dim">—</span>');

  body.appendChild(stats);

  // 右上角徽标：updown 显示 rank 增量；keyword 显示「关键词增长」
  const rank = document.createElement('div');
  rank.className = 'rank-badge';
  const n = document.createElement('div'); n.className = 'num';
  const lbl = document.createElement('div'); lbl.className = 'lbl';
  if (activeRankType === 'keyword') {
    // keyword: 用 words_increase（fallback rank_increase 因为已映射）
    const wi = (typeof r.words_increase === 'number') ? r.words_increase : (r.rank_increase || 0);
    n.textContent = '+' + Math.round(wi);
    lbl.textContent = '关键词 ↑';
  } else {
    n.textContent = '+' + Math.round(r.rank_increase || 0);
    lbl.textContent = 'Rank ↑';
  }
  rank.appendChild(n); rank.appendChild(lbl);

  card.appendChild(icon);
  card.appendChild(body);
  card.appendChild(rank);
  return card;
}

// ---------- 筛选 UI 渲染 ----------

function currentRankTypeCfg() {
  return rankTypes.find(rt => rt.key === activeRankType)
    || { key: activeRankType, label: activeRankType, supports_categories: true, time_mode: 'range' };
}

function renderRankTypeChips() {
  elRankTypeChips.innerHTML = '';
  for (const rt of rankTypes) {
    const c = document.createElement('span');
    c.className = 'chip' + (rt.key === activeRankType ? ' active' : '');
    c.textContent = rt.label;
    c.onclick = () => setRankType(rt.key);
    elRankTypeChips.appendChild(c);
  }
  // 应用 supports_categories：keyword 榜整段隐藏分类多选块
  applyRankTypeUIVisibility();
}

function lsKeyMinIncr() { return 'filterMinIncr_' + activeRankType; }

function applyRankTypeUIVisibility() {
  const cfg = currentRankTypeCfg();
  if (elScrapeCatBlock) elScrapeCatBlock.hidden = !cfg.supports_categories;
  // 关键词增长榜没有「rank 增量」概念，输入框语义改成"取前 N 名"
  if (elLblMinIncr) {
    elLblMinIncr.textContent = (cfg.key === 'keyword')
      ? '月内上架，取前'
      : '月内上架，rank 增量 >';
  }
  // 按 rank_type 切换数值（每种榜独立持久化）
  const saved = localStorage.getItem(lsKeyMinIncr());
  if (saved != null) {
    elFilterMinIncr.value = saved;
  } else {
    elFilterMinIncr.value = (cfg.key === 'keyword') ? '50' : '20';
  }
}

async function setRankType(key) {
  if (key === activeRankType) return;
  activeRankType = key;
  localStorage.setItem('rankType', key);
  renderRankTypeChips();
  resultsData = null;
  await loadResults();
  await loadScrapeCategories();
}

function renderRegionChips() {
  elRegionChips.innerHTML = '';
  for (const r of regions) {
    const c = document.createElement('span');
    c.className = 'chip' + (r.key === activeRegion ? ' active' : '');
    c.textContent = r.label;
    c.onclick = () => setRegion(r.key);
    elRegionChips.appendChild(c);
  }
}

function renderTimeChips() {
  for (const c of elTimeChips.children) {
    c.classList.toggle('active', c.dataset.time === timePreset);
  }
  elTimeCustom.hidden = (timePreset !== 'custom');
  updateTimeReadout();
}

function updateTimeReadout() {
  const [s, e] = getTimeRange();
  if (s == null || e == null) {
    elTimeReadout.textContent = '请选择起止日期';
    return;
  }
  const sd = new Date(s), ed = new Date(e);
  elTimeReadout.textContent = '范围: ' + fmtDate(sd) + ' → ' + fmtDate(ed);
}

async function setRegion(key) {
  if (key === activeRegion) return;
  activeRegion = key;
  localStorage.setItem('region', key);
  renderRegionChips();
  resultsData = null;
  await loadResults();
  await loadScrapeCategories();   // 切地区也要刷新可选分类
}

// ---------- 抓取分类多选 ----------

function lsKeyScrapeCats() { return 'scrapeCats_' + activeRankType + '_' + activeRegion; }

function readSelectedFromLS() {
  try {
    const s = JSON.parse(localStorage.getItem(lsKeyScrapeCats()) || 'null');
    if (Array.isArray(s)) return new Set(s);
  } catch (e) {}
  return null;
}

function persistSelectedScrapeCats() {
  localStorage.setItem(lsKeyScrapeCats(), JSON.stringify([...selectedScrapeCats]));
}

async function loadScrapeCategories() {
  // 从后端一次拿：cache 里的 + fallback（按 rank_type 不同）
  let fromCache = [];
  let fallback = [];
  try {
    const r = await fetch('/api/categories?rank_type=' + encodeURIComponent(activeRankType)
                          + '&region=' + encodeURIComponent(activeRegion));
    if (r.ok) {
      const j = await r.json();
      fromCache = j.categories || [];
      fallback  = j.fallback_categories || [];
    }
  } catch (e) {}
  const union = new Set([...fromCache, ...fallback]);
  availableScrapeCats = [...union].sort((a, b) => (a === '全部应用' ? -1 : b === '全部应用' ? 1 : a.localeCompare(b, 'zh')));
  // 3) 选中状态：已存 LS 用 LS，否则默认全选
  const lsSel = readSelectedFromLS();
  selectedScrapeCats = lsSel ? new Set([...lsSel].filter(c => union.has(c)))
                              : new Set(availableScrapeCats);
  renderScrapeCatChips();
}

function renderScrapeCatChips() {
  elScrapeCatChips.innerHTML = '';
  for (const c of availableScrapeCats) {
    const chip = document.createElement('span');
    chip.className = 'chip' + (selectedScrapeCats.has(c) ? ' active' : '');
    chip.textContent = c;
    chip.onclick = () => {
      if (selectedScrapeCats.has(c)) selectedScrapeCats.delete(c);
      else selectedScrapeCats.add(c);
      persistSelectedScrapeCats();
      renderScrapeCatChips();
    };
    elScrapeCatChips.appendChild(chip);
  }
  const n = selectedScrapeCats.size;
  elScrapeCatStatus.textContent = n
    ? `已选 ${n} / ${availableScrapeCats.length} 个分类`
    : `未选任何分类，开始抓取时将自动发现并抓所有可见分类`;
}

function setTimePreset(p) {
  timePreset = p;
  localStorage.setItem('timePreset', p);
  renderTimeChips();
}

// ---------- events ----------

for (const c of elTimeChips.children) {
  c.addEventListener('click', () => setTimePreset(c.dataset.time));
}
elTimeStart.addEventListener('change', updateTimeReadout);
elTimeEnd.addEventListener('change', updateTimeReadout);

async function parseFilterNL() {
  const nl = (elFilterNl.value || '').trim();
  if (!nl) { alert('请先填写自然语言描述'); return; }
  elBtnParse.disabled = true;
  elParseStatus.textContent = '解析中…';
  try {
    const r = await fetch('/api/parse-filter', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ nl }),
    });
    const j = await r.json();
    if (!j.ok) { elParseStatus.textContent = '解析失败：' + (j.error || r.status); return; }
    elFilterMonths.value = j.months;
    elFilterMinIncr.value = j.min_increase;
    elFilterMinRating.value = j.min_rating;
    localStorage.setItem('filterMonths', String(j.months));
    localStorage.setItem(lsKeyMinIncr(), String(j.min_increase));
    localStorage.setItem('filterMinRating', String(j.min_rating));

    // 时间范围：若 DeepSeek 提取到了，切到自定义模式 + 填日期
    let timeNote = '';
    if (j.time_range && j.time_range.start && j.time_range.end) {
      elTimeStart.value = j.time_range.start;
      elTimeEnd.value   = j.time_range.end;
      timePreset = 'custom';
      localStorage.setItem('timePreset', 'custom');
      renderTimeChips();
      timeNote = `，时间 ${j.time_range.start} → ${j.time_range.end}`;
    }

    const usage = j.usage || {};
    const tk = (usage.total_tokens != null) ? ' · ' + usage.total_tokens + ' tokens' : '';
    elParseStatus.textContent =
      `已解析：过去 ${j.months} 月，rank > ${j.min_increase}，评分 ≥ ${j.min_rating}${timeNote}${tk}`;
    if (resultsData) renderGrid();   // 评分变更立刻反映
  } catch (e) {
    elParseStatus.textContent = '解析失败：' + e;
  } finally {
    elBtnParse.disabled = false;
  }
}

elBtnParse.addEventListener('click', parseFilterNL);
elFilterNl.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') { e.preventDefault(); parseFilterNL(); }
});
elFilterMonths.addEventListener('change', () => {
  localStorage.setItem('filterMonths', elFilterMonths.value);
});
elFilterMinIncr.addEventListener('change', () => {
  localStorage.setItem(lsKeyMinIncr(), elFilterMinIncr.value);
});
// 评分阈值改变 → 立刻 re-render（不需要 re-scrape）
elFilterMinRating.addEventListener('input', () => {
  localStorage.setItem('filterMinRating', elFilterMinRating.value);
  if (resultsData) renderGrid();
});

elBtnCatsAll.addEventListener('click', () => {
  selectedScrapeCats = new Set(availableScrapeCats);
  persistSelectedScrapeCats();
  renderScrapeCatChips();
});
elBtnCatsNone.addEventListener('click', () => {
  selectedScrapeCats = new Set();
  persistSelectedScrapeCats();
  renderScrapeCatChips();
});

elBtnStart.addEventListener('click', async () => {
  const [start_ms, end_ms] = getTimeRange();
  if (start_ms == null || end_ms == null) { alert('请先选择时间范围'); return; }
  if (end_ms <= start_ms) { alert('结束时间必须晚于开始时间'); return; }
  const months = parseInt(elFilterMonths.value, 10) || 14;
  const min_increase = parseFloat(elFilterMinIncr.value) || 20;
  // 选中的分类作为白名单；keyword 榜不需要 categories
  const cats = currentRankTypeCfg().supports_categories ? [...selectedScrapeCats] : [];
  elBtnStart.disabled = true;
  try {
    const r = await fetch('/api/start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        rank_type: activeRankType,
        region: activeRegion, start_ms, end_ms, months, min_increase,
        ...(cats.length ? { categories: cats } : {}),
      }),
    });
    const j = await r.json();
    if (!j.ok) alert(j.error || '启动失败');
  } catch (e) { alert(e); }
  fetchStatus();
});
elBtnStop.addEventListener('click', async () => {
  if (!confirm('确认停止当前抓取？')) return;
  await fetch('/api/stop', { method: 'POST' });
  fetchStatus();
});
elBtnRefresh.addEventListener('click', () => { resultsData = null; loadResults(); });
elSearch.addEventListener('input', () => { if (resultsData && !resultsData.empty && !resultsData.error) renderGrid(); });

// 抓取完成后，如果完成的就是当前展示地区，自动刷新结果
const _origApplyStatus = applyStatus;
let _lastDoneAt = null;
applyStatus = function(s) {
  _origApplyStatus(s);
  if (s.state === 'done' && s.ended_at && s.ended_at !== _lastDoneAt) {
    _lastDoneAt = s.ended_at;
    if (s.current_region === activeRegion) loadResults();
  }
};

// ---------- DeepSeek token 配置 ----------

async function refreshDsStatus() {
  try {
    const r = await fetch('/api/config/deepseek', { cache: 'no-store' });
    const j = await r.json();
    if (j.configured) {
      const src = j.source === 'env' ? '环境变量' : '本地文件';
      elDsStatus.textContent = '✓ 已配置（' + src + '）';
      elDsStatus.style.color = 'var(--success)';
      elBtnParse.disabled = false;
    } else {
      elDsStatus.textContent = '未配置';
      elDsStatus.style.color = 'var(--mute)';
      elBtnParse.disabled = true;
      // 自动展开让用户能看到配置入口
      if (!elDsConfigDetails.open) elDsConfigDetails.open = true;
    }
    return j;
  } catch (e) {
    elDsStatus.textContent = '检测失败';
    elDsStatus.style.color = 'var(--sale)';
    return null;
  }
}

elBtnSaveDsToken.addEventListener('click', async () => {
  const token = (elDsTokenInput.value || '').trim();
  if (!token) { elDsSaveStatus.textContent = '请填写 token'; return; }
  elBtnSaveDsToken.disabled = true;
  elDsSaveStatus.textContent = '保存中…';
  try {
    const r = await fetch('/api/config/deepseek', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ token }),
    });
    const j = await r.json();
    if (j.ok) {
      elDsTokenInput.value = '';
      elDsSaveStatus.textContent = '已保存到 .deepseek-token（0600）';
      await refreshDsStatus();
    } else {
      elDsSaveStatus.textContent = '保存失败：' + (j.error || r.status);
    }
  } catch (e) {
    elDsSaveStatus.textContent = '保存失败：' + e;
  } finally {
    elBtnSaveDsToken.disabled = false;
  }
});

elBtnClearDsToken.addEventListener('click', async () => {
  if (!confirm('确认清除已保存的 DeepSeek token？')) return;
  try {
    const r = await fetch('/api/config/deepseek', { method: 'DELETE' });
    const j = await r.json();
    if (j.ok) {
      elDsSaveStatus.textContent = '已清除本地 token 文件';
    } else {
      elDsSaveStatus.textContent = '清除失败：' + (j.error || r.status);
    }
    await refreshDsStatus();
  } catch (e) {
    elDsSaveStatus.textContent = '清除失败：' + e;
  }
});

// ---------- boot ----------

(async function boot() {
  // 1a. 加载榜单类型列表
  try {
    const r = await fetch('/api/rank-types');
    rankTypes = await r.json();
    if (!rankTypes.find(x => x.key === activeRankType) && rankTypes.length) {
      activeRankType = rankTypes[0].key;
    }
  } catch (e) {
    rankTypes = [
      { key: 'updown',  label: '升降榜',       supports_categories: true,  time_mode: 'range' },
      { key: 'keyword', label: '关键词增长榜', supports_categories: false, time_mode: 'snapshot' },
    ];
  }

  // 1b. 加载地区列表
  try {
    const r = await fetch('/api/regions');
    regions = await r.json();
    if (!regions.find(x => x.key === activeRegion) && regions.length) activeRegion = regions[0].key;
  } catch (e) { regions = [{ key: 'CN', label: '中国' }]; }

  // 2. 自定义日期默认值（近 7 天）
  const [s0, e0] = (function() {
    const now = new Date();
    const end = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const start = new Date(end.getTime() - 7 * 24 * 3600 * 1000);
    return [start, end];
  })();
  elTimeStart.value = fmtDate(s0);
  elTimeEnd.value   = fmtDate(e0);

  // 恢复筛选阈值（localStorage；min-increase 由 applyRankTypeUIVisibility 按 rank_type 处理）
  const savedMonths    = localStorage.getItem('filterMonths');
  const savedMinRating = localStorage.getItem('filterMinRating');
  if (savedMonths)    elFilterMonths.value = savedMonths;
  if (savedMinRating) elFilterMinRating.value = savedMinRating;

  renderRankTypeChips();
  renderRegionChips();
  renderTimeChips();

  refreshDsStatus();             // 检查 DeepSeek token 是否已配置
  loadScrapeCategories();        // 加载该地区可选分类 + 恢复选中
  fetchStatus();
  loadResults();
  setInterval(fetchStatus, 1500);
  setInterval(() => {
    if (!elQrCard.hidden) { elQrImg.src = '/api/qr.png?t=' + Date.now(); }
  }, 4000);
})();
</script>
</body>
</html>
"""


# ============================================================
# HTTP Handler
# ============================================================

def make_handler(manager: ScraperManager):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args, **kwargs):  # 静默
            return

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, code: int, content_type: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _query_params(self) -> Dict[str, str]:
            from urllib.parse import urlparse, parse_qs
            q = urlparse(self.path).query
            return {k: v[0] for k, v in parse_qs(q).items() if v}

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                body = INDEX_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/status":
                self._send_json(200, manager.status())
            elif path == "/api/regions":
                payload = [
                    {"key": k, "label": v["label"], "country_id": v["country_id"]}
                    for k, v in REGIONS.items()
                ]
                self._send_json(200, payload)
            elif path == "/api/rank-types":
                payload = [
                    {"key": k, "label": v["label"],
                     "supports_categories": v["supports_categories"],
                     "time_mode": v["time_mode"]}
                    for k, v in RANK_TYPES.items()
                ]
                self._send_json(200, payload)
            elif path == "/api/qr.png":
                if QR_PATH.exists():
                    self._send_bytes(200, "image/png", QR_PATH.read_bytes())
                else:
                    self.send_response(404); self.end_headers()
            elif path == "/api/results":
                qp = self._query_params()
                rank_type = qp.get("rank_type", DEFAULT_RANK_TYPE)
                region = qp.get("region")
                if rank_type not in RANK_TYPES:
                    self._send_json(400, {"error": "invalid 'rank_type'"}); return
                if not region or region not in REGIONS:
                    self._send_json(400, {"error": "missing or invalid 'region'"}); return
                p = region_results_path(rank_type, region)
                if not p.exists():
                    self._send_json(404, {"error": "no cache",
                                          "rank_type": rank_type, "region": region}); return
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except Exception as e:
                    self._send_json(500, {"error": f"parse: {e}"}); return
                data["rank_type"] = rank_type
                data["rank_type_label"] = RANK_TYPES[rank_type]["label"]
                data["region"] = region
                data["region_label"] = REGIONS[region]["label"]
                self._send_json(200, data)
            elif path == "/api/log":
                lines = manager.status().get("log_tail") or []
                self._send_bytes(200, "text/plain; charset=utf-8", "\n".join(lines).encode("utf-8"))
            elif path == "/api/categories":
                qp = self._query_params()
                rank_type = qp.get("rank_type", DEFAULT_RANK_TYPE)
                region = qp.get("region")
                if rank_type not in RANK_TYPES:
                    self._send_json(400, {"error": "invalid 'rank_type'"}); return
                if not region or region not in REGIONS:
                    self._send_json(400, {"error": "missing or invalid 'region'"}); return
                cats: List[str] = []
                p = region_results_path(rank_type, region)
                if p.exists():
                    try:
                        data = json.loads(p.read_text(encoding="utf-8"))
                        cats = list((data.get("by_category") or {}).keys())
                    except Exception:
                        pass
                self._send_json(200, {
                    "rank_type": rank_type,
                    "region": region,
                    "categories": cats,
                    "fallback_categories": fallback_cats_for(rank_type),
                    "supports_categories": RANK_TYPES[rank_type]["supports_categories"],
                })
            elif path == "/api/config/deepseek":
                self._send_json(200, {"configured": read_deepseek_token() is not None,
                                       "source": deepseek_token_source()})
            else:
                self.send_response(404); self.end_headers()

        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/config/deepseek":
                if os.environ.get("DEEPSEEK_API_KEY", "").strip():
                    self._send_json(409, {"ok": False, "error": "环境变量 DEEPSEEK_API_KEY 仍生效；请先 unset"}); return
                ok = delete_deepseek_token_file()
                self._send_json(200, {"ok": ok})
            else:
                self.send_response(404); self.end_headers()

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/start":
                # body: { rank_type, region, start_ms, end_ms, months, min_increase, categories? }
                try:
                    body = self._read_json_body()
                except Exception as e:
                    self._send_json(400, {"ok": False, "error": f"invalid json: {e}"}); return
                rank_type = body.get("rank_type", DEFAULT_RANK_TYPE)
                region = body.get("region")
                start_ms = body.get("start_ms")
                end_ms = body.get("end_ms")
                months = body.get("months", 14)
                min_increase = body.get("min_increase", 20.0)
                categories = body.get("categories")
                if rank_type not in RANK_TYPES:
                    self._send_json(400, {"ok": False, "error": "invalid rank_type"}); return
                if region not in REGIONS:
                    self._send_json(400, {"ok": False, "error": "invalid region"}); return
                if not (isinstance(start_ms, (int, float)) and isinstance(end_ms, (int, float))):
                    self._send_json(400, {"ok": False, "error": "start_ms/end_ms required (ms epoch)"}); return
                if categories is not None and not isinstance(categories, list):
                    self._send_json(400, {"ok": False, "error": "categories must be array of strings"}); return
                try:
                    ok = manager.start(
                        rank_type, region, int(start_ms), int(end_ms),
                        months=int(months), min_increase=float(min_increase),
                        categories=categories,
                    )
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": str(e)}); return
                self._send_json(200, {
                    "ok": ok,
                    "error": None if ok else "已在运行",
                    "url": manager.current_url,
                    "region": manager.current_region,
                })
            elif path == "/api/stop":
                ok = manager.stop()
                self._send_json(200, {"ok": ok})
            elif path == "/api/parse-filter":
                # body: { nl: string }
                try:
                    body = self._read_json_body()
                except Exception as e:
                    self._send_json(400, {"ok": False, "error": f"invalid json: {e}"}); return
                nl = (body.get("nl") or "").strip()
                if not nl:
                    self._send_json(400, {"ok": False, "error": "nl 描述为空"}); return
                try:
                    parsed = parse_filter_with_deepseek(nl)
                except RuntimeError as e:
                    # 缺 API key
                    self._send_json(503, {"ok": False, "error": str(e)}); return
                except urllib.error.HTTPError as e:
                    self._send_json(502, {"ok": False, "error": f"DeepSeek HTTP {e.code}: {e.reason}"}); return
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"}); return
                self._send_json(200, {"ok": True, **parsed})
            elif path == "/api/config/deepseek":
                # body: { token: string }
                try:
                    body = self._read_json_body()
                except Exception as e:
                    self._send_json(400, {"ok": False, "error": f"invalid json: {e}"}); return
                token = (body.get("token") or "").strip()
                if not token:
                    self._send_json(400, {"ok": False, "error": "token 不能为空"}); return
                if len(token) < 16 or len(token) > 200:
                    self._send_json(400, {"ok": False, "error": "token 长度看起来不对"}); return
                try:
                    write_deepseek_token(token)
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": str(e)}); return
                self._send_json(200, {"ok": True, "source": deepseek_token_source()})
            else:
                self.send_response(404); self.end_headers()

    return Handler


# ============================================================
# main
# ============================================================

def main(argv: List[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="点点数据榜单 dashboard")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机）")
    parser.add_argument("--port", type=int, default=5173, help="监听端口")
    args = parser.parse_args(argv)

    # 旧版本路径迁移：output/{region}/ → output/updown/{region}/
    migrate_legacy_output_dirs()

    manager = ScraperManager()
    Handler = make_handler(manager)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)

    print("=" * 60)
    print(f"点点数据榜单控制台已启动")
    print(f"  → http://{args.host}:{args.port}/")
    print("=" * 60)

    def shutdown(*_):
        print("\n[INFO] 收到退出信号，正在关闭...")
        manager.stop()
        try:
            httpd.shutdown()
        except Exception:
            pass
        sys.exit(0)
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    try:
        httpd.serve_forever()
    finally:
        manager.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
