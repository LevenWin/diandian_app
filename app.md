## 目标

从点点数据「上升/下降最快」页面抓取可滚动加载的 App 列表，并按分类筛选：

- 上架时间：过去 14 个月内
- 排名上升：大于 20
- 输出各分类数据，并做去重

页面示例：
`https://app.diandian.com/rank/updown-1-1-1-173-75-2?time=1774972800000-1775577599000&device=1&appType=0&genreRankStart=0&genreRankEnd=0&genreTypeRankStart=0&genreTypeRankEnd=0&rankStart=0&rankEnd=0`

---

## 已实现脚本

`fetch_rank_apps.py`

能力：
- 打开榜单页并监听 `pc/app/v1/rank/fastest` 接口响应
- 自动切换分类、滚动加载更多分页
- 交互节奏做随机停顿与分段滚动（更自然，不会高速连续操作）
- 过滤「过去 14 个月上架 + 排名上升 > 20」
- 分类内去重 + 全局去重
- 导出 JSON 与 CSV（含每条 app 的详情跳转链接 `detail_url`）

---

## 运行方式

1. 安装依赖
```bash
pip3 install playwright
python3 -m playwright install chromium
```

2. 运行脚本
```bash
python3 fetch_rank_apps.py \
  --url "https://app.diandian.com/rank/updown-1-1-1-173-75-2?time=1774972800000-1775577599000&device=1&appType=0&genreRankStart=0&genreRankEnd=0&genreTypeRankStart=0&genreTypeRankEnd=0&rankStart=0&rankEnd=0" \
  --months 14 \
  --min-increase 20 \
  --output ./output
```

2.1 复用系统 Chrome 已登录态（可选）
```bash
python3 fetch_rank_apps.py \
  --use-system-chrome-profile \
  --chrome-profile-name "Default" \
  --months 14 \
  --min-increase 20 \
  --output ./output
```

3. 输出结果
- `output/rank_filtered_by_category.json`
- `output/rank_filtered_global_unique.csv`

---

## 参数说明

- `--months`：上架时间窗口（月），默认 `14`
- `--min-increase`：排名上升阈值（严格大于），默认 `20`
- `--output`：输出目录，默认 `./output`
- `--profile-dir`：Playwright 登录态目录，默认 `./.playwright-profile`
- `--use-system-chrome-profile`：复用系统 Chrome 用户目录（已登录态）
- `--chrome-profile-name`：系统 Chrome Profile 名称，默认 `Default`
- `--headless`：无头模式（默认关闭）

---

## 注意事项

- 首次运行如果未登录，浏览器会打开登录页；登录成功后会复用 `--profile-dir` 下的会话。
- 若使用 `--use-system-chrome-profile`，建议先关闭你正在运行的 Chrome，避免用户目录被锁导致启动失败。
- 点点接口字段可能变动，脚本对“排名上升字段”做了多 key 容错提取（如 `rank_increase`、`incr_num` 等）。
