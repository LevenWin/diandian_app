# 点点数据（diandian.com）移动端 API 说明

文档基于 H5 抓包整理。**Base URL**：`https://api.diandian.com`

---

## 通用约定

| 项 | 说明 |
|----|------|
| 协议 | HTTPS |
| 数据格式 | JSON（`Accept: */*` 时服务端仍多为 JSON 正文） |
| 认证 / 签名 | 多数接口在 Query 中携带参数 **`k`**（签名字符串）。缺失、过期或计算错误时常见返回 **`code: 100009`**，**`msg: "sign error"`** |
| 客户端标识 | 请求头中常带 **`deviceId`**、**`platform`**；Cookie 中常见 **`deviceid`**、**`token`**、**`m_token`**（具体是否必填以线上为准） |

### 通用响应体（顶层）

所有接口返回 JSON 时，通常包含以下顶层字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `code` | `number` | 业务状态码。**`0`** 一般表示成功；非 `0` 表示失败或异常（如 **`100009`** 签名错误） |
| `msg` | `string` | 提示信息；成功时常见 **`success`** 或空字符串 |
| `data` | `object \| array \| null` | 业务数据；失败时可能为空或省略，成功时为具体载荷 |

### 错误示例（签名失败）

```json
{
  "code": 100009,
  "msg": "sign error"
}
```

| 字段 | 说明 |
|------|------|
| `code` | `100009`：签名校验失败 |
| `msg` | 固定或相近的英文错误文案 |

---

## 1. 应用详情

获取单个应用在指定市场、国家、语言下的详情信息。

### 请求

| 项 | 值 |
|----|-----|
| **Method** | `GET` |
| **Path** | `/m/app/v1/app/info` |

#### Query 参数

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `market_id` | `number` | 是 | 应用市场 / 商店维度 ID（例：`1`） |
| `id` | `string` | 是 | 应用唯一 ID（例：`jzumu6je77o2gcp`） |
| `country_id` | `number` | 是 | 国家或地区 ID（例：`75`） |
| `language_id` | `number` | 是 | 语言 ID（例：`3`） |
| `k` | `string` | 是 | URL 签名字符串（经编码；需与客户端一致且在有效期内） |

#### Headers（常见）

| Header | 示例 / 说明 |
|--------|-------------|
| `Accept` | `*/*` |
| `Origin` | `https://m.diandian.com` |
| `Referer` | `https://m.diandian.com/` |
| `User-Agent` | 移动端浏览器 UA（如 iPhone Safari） |
| `deviceId` | 设备 ID（与 Cookie 中 `deviceid` 可能对应） |
| `platform` | 平台标识（例：`4` 表示某一线移动端/H5） |
| `responseType` | 客户端约定字段（例：`text`） |
| `Cookie` | 可包含 `deviceid`、`token`、`m_token` 等会话与统计 Cookie |

> 其余如 `Accept-Language`、`Sec-Fetch-*`、`sec-ch-ua*` 为浏览器标准头，一般按浏览器默认即可。

### 响应

#### 成功时（真实结构）

`code === 0` 时，`msg` 多为 **`success`**，`data` 为**应用详情对象**（字段较多，含多地区上架、统计模块等）。

**顶层示例：**

```json
{
  "code": 0,
  "msg": "success",
  "data": { }
}
```

| 路径 | 类型 | 说明 |
|------|------|------|
| `code` | `number` | `0` 表示成功 |
| `msg` | `string` | 成功时多为 **`success`** |
| `data` | `object` | 应用详情主体，字段见下表 |

#### `data` — 基础信息

| 路径 | 类型 | 说明 |
|------|------|------|
| `id` | `string` | 点点侧应用唯一 ID（与请求参数 `id` 对应） |
| `name` | `string` | 应用名称 |
| `title` | `string` | 副标题 / 宣传语（商店 subtitle） |
| `logo` | `string` | 图标 URL（详情与列表字段名均为 `logo`） |
| `bundle_id` | `string` | 包名（Bundle ID） |
| `app_id` | `string` | 商店数字 ID；本接口为**字符串**（列表接口同一字段多为 **number**，解析时注意兼容） |
| `market_id` | `number` | 应用市场 ID |
| `version` | `string` | 当前版本号（如 `4.1.10`） |
| `size` | `string` | 安装包大小，数值字符串，单位一般为**字节**（如 `"33143808"`） |
| `country_id` | `number` | 当前请求语境下的国家/地区 ID（与 Query 中 `country_id` 一致） |

#### `data` — 价格与评分

| 路径 | 类型 | 说明 |
|------|------|------|
| `price` | `number` | 标价数字（免费常为 `0.0`） |
| `price_unit` | `string` | 货币符号或单位前缀（如 `$`） |
| `rating` | `number` | 评分（如 `3.0`） |
| `rating_count` | `number` | 评分人数 |

#### `data` — 分类与 Genre

| 路径 | 类型 | 说明 |
|------|------|------|
| `category_id` | `number` | 大类 ID（`1` 多为应用，`2` 多为游戏等，以线上为准） |
| `genre_id` | `number` | 主 Genre ID |
| `genre_ids` | `number[]` | 关联的全部 Genre ID |
| `genre` | `object` | 主 Genre 详情，结构见下「`genre`」 |
| `genres` | `array` | 全部 Genre 列表；元素通常含 `id`、`name`、`category_id`，部分条目含 `rank`，见下「`genres[]`」 |

**`data.genre`**

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | `number` | Genre ID |
| `name` | `string` | Genre 名称 |
| `category_id` | `number` | 所属大类 |
| `rank` | `object` | 排行相关；含 `genre_id` 等 |

**`data.genres[]`**

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | `number` | Genre ID |
| `name` | `string` | Genre 名称 |
| `category_id` | `number` | 所属大类 |
| `rank` | `object` | **可选**。部分元素含排行信息（如 `genre_id`） |

#### `data` — 时间与状态

| 路径 | 类型 | 说明 |
|------|------|------|
| `release_time` | `number` | **Unix 时间戳（秒）**；一般对应首次上架或较早关键时间点 |
| `last_release_time` | `number` | **Unix 时间戳（秒）**；最近版本/更新时间 |
| `status_id` | `number` | 应用状态（如 **`2`** 常见为正常上架；其它含义以产品枚举为准） |

#### `data` — 设备、语言与展示

| 路径 | 类型 | 说明 |
|------|------|------|
| `device_families` | `string[]` | 支持的设备族（如 `iphone`、`ipad`） |
| `languages` | `string[]` | 支持语言列表（展示名） |
| `is_ranktype` | `number` | 是否与排行类型相关（样本为 `1`；具体含义以产品为准） |
| `award_display` | `string` | 奖项或编辑推荐展示文案；无则为空字符串 |
| `top_in_apps` | `array` | 内购或「App 内购买」相关顶层条目；无数据时多为 **`[]`** |

#### `data.developer` 与变更记录

**`data.developer`**（与列表接口结构一致）

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | `string` | 开发者 ID |
| `name` | `string` | 开发者名称 |
| `web_url` | `string` | 官网或商店开发者页 |
| `logo` | `string` | 开发者头像 URL，可为空字符串 |

**`data.developer_change_logs[]`**

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | `string` | 当时开发者主体 ID |
| `name` | `string` | 当时显示名称 |
| `time` | `number` | 变更时间，**Unix 时间戳（秒）** |

#### `data` — 多地区上架与 ID 映射

| 路径 | 类型 | 说明 |
|------|------|------|
| `country_status` | `array` | 各国家/地区上架状态；元素为 `{ country_id, status_id }`。同一应用在不同地区 `status_id` 可能不同（如部分为 `5`、多为 `2`） |
| `online_country_ids` | `number[]` | 在线/可访问国家 ID 列表（与业务定义一致） |
| `set_online_country_ids` | `number[]` | 与上架范围相关的国家 ID 集合（样本与 `online_country_ids` 接近，细微差别以后端为准） |
| `id_map` | `array` | 与多地区 **App ID 映射**相关的数组；按索引与其它维度对应，空字符串表示该槽位无映射 |
| `id_maps` | `array` | 嵌套数组形式的多地区 ID 映射（如某地区对应多个字符串 ID） |
| `relation_id` | `string` | 关联实体 ID（如同一产品族关系） |

#### `data.prots_moudles`（接口字段名拼写如此）

产品侧**统计/功能模块**配置列表；元素结构大致如下（`stats`、`is_custom` 长度为 4 的整数数组；部分 `type` 带扩展字段）。

| 路径 | 类型 | 说明 |
|------|------|------|
| `prots_moudles` | `array` | 模块列表 |
| `prots_moudles[].type` | `number` | 模块类型 ID（如 `11`、`25`、`38` 等） |
| `prots_moudles[].stats` | `number[]` | 模块统计或开关类数值（长度多为 4） |
| `prots_moudles[].is_custom` | `number[]` | 是否自定义等标记（长度多为 3 或 4） |
| `prots_moudles[].power_data` | `number[]` | **可选**。部分 `type` 下的扩展数据 |

---

## 2. 上线应用列表

按时间范围、分类等条件分页查询「上线」应用列表。

### 请求

| 项 | 值 |
|----|-----|
| **Method** | `GET` |
| **Path** | `/m/app/v1/release` |

#### Query 参数

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `market_id` | `number` | 是 | 应用市场 ID（例：`1`） |
| `category_id` | `number` | 是 | 分类 ID；`0` 常表示不限或全部 |
| `genre_id` | `number` | 是 | genre / 子类 ID；`0` 常表示不限 |
| `country_id` | `number` | 是 | 国家或地区 ID（例：`24`） |
| `start_date` | `number` | 是 | 起始时间，**Unix 时间戳（秒）** |
| `end_date` | `number` | 是 | 结束时间，**Unix 时间戳（秒）** |
| `name` | `string` | 否 | 应用名称筛选；空字符串表示不按名称过滤 |
| `page` | `number` | 是 | 页码，从 `1` 开始 |
| `page_size` | `number` | 是 | 每页条数（例：`20`） |
| `type` | `number` | 是 | 列表类型；`0` 一般为默认列表类型 |
| `k` | `string` | 是 | URL 签名字符串 |

#### Headers

与「应用详情」接口类似，通常包含 `Origin`、`Referer`、`deviceId`、`platform`、`User-Agent` 及可选 `Cookie`。

### 响应

#### 成功时（真实结构）

`code === 0` 时，`data` 为列表容器：包含 **`list`**（当前页应用数组）与 **`count`**（符合条件的总条数）。分页参数在请求里，响应中不单独返回 `page` / `page_size`。

**顶层示例：**

```json
{
  "code": 0,
  "msg": "success",
  "data": {
    "list": [],
    "count": 29342
  }
}
```

| 路径 | 类型 | 说明 |
|------|------|------|
| `code` | `number` | `0` 表示成功 |
| `msg` | `string` | 成功时多为 **`success`** |
| `data` | `object` | 列表与总数 |
| `data.list` | `array` | 当前页的上线应用条目 |
| `data.count` | `number` | 满足查询条件的总记录数（全库计数，非仅当前页条数） |

#### `data.list[]` 单条应用字段

同一数组内条目字段可能略有差异（可选字段、或 `tag_ids` / `popular_category` 类型不一致），解析时宜做兼容。

| 路径 | 类型 | 说明 |
|------|------|------|
| `id` | `string` | 点点侧应用唯一 ID（请求详情等接口常用） |
| `name` | `string` | 应用名称 |
| `logo` | `string` | 图标 URL（列表字段名为 `logo`，非 `icon`） |
| `title` | `string` | 副标题 / 一句话描述；**可选**，部分应用无此字段 |
| `app_id` | `number` | 商店数字 ID（如 App Store `trackId`）；**应用详情**接口中同名字段为 **string**，需兼容 |
| `bundle_id` | `string` | 包名（Bundle ID） |
| `country_id` | `number` | 国家或地区 ID（与请求筛选一致） |
| `market_id` | `number` | 应用市场 ID（如 `1` 对应 iOS 等） |
| `category_id` | `number` | 大类：`1` 多为应用类，`2` 多为游戏类（以线上枚举为准） |
| `genre_id` | `number` | 当前展示用的主 Genre ID |
| `genre_ids` | `number[]` | 应用关联的全部 Genre ID |
| `genres` | `array` | Genre 明细列表，见下表「`genres[]`」 |
| `release_time` | `number` | 本条记录对应的上线/发布时间，**Unix 时间戳（秒）** |
| `status_id` | `number` | 状态；样本中出现 **`2`**（常见为已上架/正常）、**`3`**（可能为下架或其它状态，需结合 `offline_time`） |
| `offline_time` | `number` | **可选**。下架或状态变更时间戳（秒）；与 `status_id` 等配合使用 |
| `type` | `number` | 列表业务类型；样本中为 **`3`**（具体含义以产品为准） |
| `price` | `number` | **可选**。标价数字（与 `price_unit` 配合，付费应用可能出现，如 `1.99`） |
| `price_unit` | `string` | 货币符号或单位前缀，如 **`$`** |
| `languages` | `string[]` | 应用支持的语言列表（展示名，如 `English`） |
| `popular_category` | `array` | 「流行分类」标签；无则为 **`[]`**。元素结构见下「`popular_category[]`」 |
| `tag_ids` | `object \| array` | 标签 ID 集合；线上出现过 **`{}`**、**`[]`**，以及游戏侧**多级嵌套标签树**（见下「`tag_ids` 嵌套」） |
| `developer` | `object` | 开发者信息，见下表「`developer`」 |

**`data.list[].genres[]`**

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | `number` | Genre ID |
| `name` | `string` | Genre 中文或本地化名称（如 `工具`、`效率`） |
| `category_id` | `number` | 所属大类，与上层 `category_id` 对应 |

**`data.list[].popular_category[]`**

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | `number` | 流行分类节点 ID |
| `name` | `string` | 分类名称（如 `实用工具`、`商务办公`） |
| `category_id` | `number` | 所属大类 |
| `sub_ids` | `array` | 子级标签列表；元素多为 `{ id, name }` |

**`data.list[].developer`**

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | `string` | 开发者唯一 ID |
| `name` | `string` | 开发者名称 |
| `web_url` | `string` | 官网或商店开发者页 URL；可为空字符串 |
| `logo` | `string` | 开发者头像 URL；可为空字符串 |

**`tag_ids` 嵌套（游戏等场景）**

当 `tag_ids` 为数组时，可能出现多级结构：`id`、`name`、`category_id`、`sub_ids`（可继续嵌套），用于题材、玩法等标签树；解析时建议递归或按前端约定展平。

#### 空数据示例（无结果时）

在签名有效但查询无结果时，仍可能出现仅顶层壳、无列表字段的形式：

```json
{
  "code": 0,
  "msg": "",
  "data": {}
}
```

| 路径 | 说明 |
|------|------|
| `data` | 空对象时表示当前条件下无列表数据或未返回 `list`/`count`（以后端为准）；与有数据时的 `list` + `count` 形态并存 |

---

## 参考：原始 curl（便于本地复现）

<details>
<summary>应用详情</summary>

```bash
curl 'https://api.diandian.com/m/app/v1/app/info?market_id=1&id=jzumu6je77o2gcp&country_id=75&language_id=3&k=<签名>' \
  -H 'Accept: */*' \
  -H 'Origin: https://m.diandian.com' \
  -H 'Referer: https://m.diandian.com/' \
  -H 'deviceId: <设备ID>' \
  -H 'platform: 4' \
  -H 'User-Agent: <UA>'
```

</details>

<details>
<summary>上线应用列表</summary>

```bash
curl 'https://api.diandian.com/m/app/v1/release?market_id=1&category_id=0&genre_id=0&country_id=24&start_date=1774972800&end_date=1775663999&name=&page=1&type=0&page_size=20&k=<签名>' \
  -H 'Accept: */*' \
  -H 'Origin: https://m.diandian.com' \
  -H 'Referer: https://m.diandian.com/' \
  -H 'deviceId: <设备ID>' \
  -H 'platform: 4' \
  -H 'User-Agent: <UA>'
```

</details>

---

**说明**：「应用详情」「上线应用列表」响应结构均已按真实抓包整理；字段仍可能随产品迭代增减，以线上为准。
