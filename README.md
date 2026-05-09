# 点点数据榜单抓取工具

> 抓取「点点数据」(diandian.com) 上**升降榜**与**关键词增长榜**，本地 dashboard 浏览、按地区/分类/时间/评分过滤，支持 DeepSeek 自然语言筛选。

```
点点数据                               过滤条件
==================================================
升降榜    | 关键词增长榜
中国 美国 | 26 子分类多选
近 7 天 / 14 天 / 30 天 / 自定义
过去 N 月内上架，rank 增量 > X，评分 ≥ Y
[ AI 解析 ]  自然语言一键填筛选
==================================================
                ↓
        本地 web dashboard
        ↓                ↓
   按分类筛选          按评分筛选
        ↓                ↓
        卡片网格（icon · 名称 · 开发者 · 内购 · 发布/更新 · 评分）
```

## 功能

- **两个榜单源**
  - 升降榜：按 rank 增量阈值过滤
  - 关键词增长榜：按 ranking 取前 N 名（26 个 app 子分类独立切换）
- **本地 web 控制台** (`dashboard.py`)
  - 顶部 tab 切换榜单类型 / 地区 / 时间 / 分类
  - 状态实时显示（启动中 → 等待扫码 → 抓取中 → 已完成）
  - 二维码内嵌显示，登录无需切换设备
  - 卡片网格：app 图标、开发者、评分(评论数)、发布/更新日期、内购标识
- **微信扫码登录** + 持久化会话
  - 首次手动扫码，后续复用 `.playwright-profile/` 自动登录
- **每地区 + 每分类独立缓存**
  - `output/{rank_type}/{region}/` 双层桶
  - 切地区/榜单瞬时切换显示，不必重抓
  - 重抓某分类只覆盖该分类的桶，其他分类历史保留
- **DeepSeek 自然语言筛选**（可选）
  - 「过去 6 个月，rank 涨 80，评分 4.5 以上」→ 自动填三个数字框
  - 「2026 年 1 月到 2 月」→ 自动设自定义时间范围
- **In-flight 同步抓取**
  - 跟踪 rank API 的 in-flight 计数，处理"加载中滑动不触发"边界
  - 切换分类等 0→1→0 完成；分页等响应回来再判断是否到底

## 快速开始

### 0) 准备

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

### 1) 启动 dashboard

```bash
python3 dashboard.py
```

打开 <http://127.0.0.1:5173/>。

### 2) 选筛选条件 → 开始抓取

- 顶部 tab 选「升降榜」或「关键词增长榜」
- 选地区（中国 / 美国）、时间窗口、分类
- 点「开始抓取」
- **首次会触发微信扫码登录**：dashboard 中段会出现二维码，扫码即可
- 抓完结果自动出现在下方卡片区

### 3) 配置 DeepSeek（可选）

控制卡底部「DeepSeek Token」展开 → 粘贴 `sk-...` → 保存（写到 `.deepseek-token` 本地文件，0600 权限）。

或者环境变量优先：

```bash
export DEEPSEEK_API_KEY=sk-...
python3 dashboard.py
```

填好后，「规则」框输入自然语言，按「AI 解析」自动填三个数字框 + 时间范围。

## 架构

```
diandian_app/
├── dashboard.py              # 本地 web 控制台 (port 5173)，单文件 SPA
├── open_diandian.py          # 升降榜 scraper（updown-* 路由）
├── fetch_keyword_rank.py     # 关键词增长榜 scraper（cover-* 路由）
├── dd_common.py              # 共享 helper：登录 / QR / in-flight 同步 / 滚动
├── fetch_rank_apps.py        # 旧版 scraper（一些 helper 仍被复用）
├── probe_cover_cascader.py   # 一次性工具：扒 cover 页面 26 项分类的 genre_id 映射
├── probe_cover_page.py       # 一次性工具：cover 页面 API 探测
├── fetch_page_info.py        # 早期 dump 工具
├── api.md                    # 点点数据 API 接口文档（前置研究）
├── app.md                    # 项目最初需求
└── design.md                 # UI 设计参考（Nike 简约风）
```

### 数据流

```
dashboard (web UI)
   │ 用户点击「开始抓取」(rank_type, region, time, categories, ...)
   ▼
ScraperManager.start()
   │ 按 rank_type 分发到对应 scraper
   ▼
   open_diandian.py            或     fetch_keyword_rank.py
   ├ 登录态判断（持久化 profile）
   ├ Playwright 打开 URL
   ├ in-flight 同步切分类 / 翻页
   └ 写 output/{rank_type}/{region}/rank_filtered_by_category.json
   ▼
ScraperManager 监听 stdout，scraper 退出后
   ├ rc=0：合并新结果到 master cache（旧分类保留）
   └ rc≠0：从 snapshot 回滚（不留 partial 数据）
   ▼
dashboard /api/results 返回 master JSON
   ▼
前端按 sub-genre 重新分组 + 显示侧过滤（评分）
```

### 接口

| Endpoint | 用途 |
|---|---|
| `GET /api/rank-types` | 列出榜单类型 |
| `GET /api/regions` | 列出地区 |
| `GET /api/categories?rank_type=...&region=...` | 列出分类（cache + fallback） |
| `GET /api/results?rank_type=...&region=...` | 当前缓存数据 |
| `GET /api/qr.png` | 二维码图片 |
| `GET /api/status` | 抓取状态 |
| `POST /api/start` | 启动抓取 (body: rank_type/region/time/months/min_increase/categories) |
| `POST /api/stop` | 停止当前抓取 |
| `GET /api/config/deepseek` | DeepSeek token 状态 |
| `POST /api/config/deepseek` | 保存 DeepSeek token |
| `DELETE /api/config/deepseek` | 删除本地 token |
| `POST /api/parse-filter` | DeepSeek 解析自然语言 |

## 开发

### 补 keyword 榜新分类

cover 页面用 `genre_id` 切分类，URL 是 `cover-2-1-{country_id}-1-{genre_id}-0-0`。

新分类（点点新加的、或别的国家专属的）：
1. 跑 `python3 probe_cover_cascader.py`，浏览器里展开 cascader 让所有节点 mount，回车
2. 输出 `output/_keyword_probe/genre_mapping.json` 含完整映射
3. 同步到两个地方：
   - `fetch_keyword_rank.py` 的 `KEYWORD_CATEGORY_MAP`
   - `dashboard.py` 的 `KEYWORD_FALLBACK_CATS`

### 抓取行为参数

`open_diandian.py` / `fetch_keyword_rank.py` CLI（dashboard 子进程模式不暴露这些，要直接命令行跑）：

| Flag | 默认 | 含义 |
|---|---|---|
| `--switch-timeout` | 12s | 切换分类后等响应总超时 |
| `--settle-grace` | 10s | 滚动期间单次响应最长等多久 |
| `--trigger-window` | 0.8s | scroll 后等 request 出现的窗口 |
| `--idle-rounds` | 2 | updown：连续多少轮空滚 = 到底 |
| `--target-pages` | 5 | keyword：固定翻多少页 |
| `--max-total-s` | 90~120s | 单分类总时长硬上限 |
| `--no-web` | off | 不起内置 QR web（dashboard 模式用） |

### 设计灵感

UI 取自 Nike 商品系统：纯黑/白/浅灰，无渐变无阴影，pill 几何，editorial 排版。详见 `design.md`。

## 已知限制

- 仅支持 iOS App Store 数据（Android / TapTap 暂未接）
- 中国 / 美国两个地区写死；要加更多地区改 `dashboard.py` 的 `REGIONS`
- 抓取时不能开两个浏览器并发（共享 `.playwright-profile`）
- 关键词增长榜的 `genre_id` 映射来自一次性 probe，点点新加分类需手动补
- 数据接口的签名 `k=...` 由点点页面 JS 即时生成，本工具不解析签名（依赖 Playwright 模拟用户行为，所以接口签名问题对我们透明）

## License

私人项目，未开源协议。仅供个人学习使用。请遵守点点数据的服务条款，不要高频抓取或商用。
