# PORNHub 榜单（HotMap）+ 演员主页 URL 整改

> 2026-12-01 落地。两块内容：**① 新增「PORNHub · 榜单」页**（对齐 hotmap.cam 的增速树图）；
> **② 修复演员库「演员不存在」的根因之一**（主页 URL 是假 slug）。
>
> 涉及文件：
> - 后端 `app/db/pornhub_models.py`、`app/services/pornhub_hotmap.py`、
>   `app/services/pornhub_actor_urlfix.py`、`app/api/routes/pornhub_routes.py`
> - 前端 `src/views/pornhub/HotMap.vue`、`src/utils/treemap.js`、`src/api/pornhub.js`、
>   `src/views/pornhub/Actors.vue`、`src/router/routes.web.js`、`src/config/nav.js`、`src/views/Layout.vue`
> - 测试 `tests/test_pornhub_hotmap_2026-12-01.py`

---

## 一、为什么要做「榜单」

演员库只能回答「我本地有什么」，回答不了「现在谁在涨」。HotMap 的思路是
**按播放量增速而不是总量**排名：大前辈涨 1% 和小演员涨 30% 才有可比性。

榜单数据与演员表**完全解耦**（新表 `hotmap_snapshots`），抓榜单不会新增/修改
`actors`，也不会影响本地作品计数 —— 这一点和之前「扫描建演员 / 刮削建演员」两套
口径打架的历史教训有关，不再往演员表里混外部数据。

## 二、数据怎么来

| 环节 | 实现 |
|---|---|
| 榜单页 | `GET https://www.pornhub.com/pornstars?o=mv&gender={female\|male}`，翻页取前 N 位 |
| slug | **从 `href` 里取**（`/pornstar/{slug}`），不按名字猜 —— 这是本模块此前最大的坑 |
| 资料页 | `GET /pornstar/{slug}`：`<h1>` 显示名、`.videoViews[data-title="Video views: N"]` 累计播放、`#getAvatar` 头像、`Birth Place/Background` → 国家 |
| 限速 | 串行 + 1.2s 间隔（`DEFAULT_DELAY`），100 人约 3-5 分钟 |
| 落库 | `hotmap_snapshots`，`(snapshot_date, slug, gender)` 唯一；同一天重抓只更新不新增 |

**增速**：`(今日播放 - 基准日播放) / 基准日播放`，基准日 = 今日 - 1/7/30 天。
基准播放量 < 100 万的不参与排名（与 hotmap 一致，避免小数抖动）。

**分档**：头部 1-50、上升新星 51-250、遗珠 251-500。
**配色**：档内按增速算百分位（0 红 → 1 绿），树图面积 = 增速。

## 三、与本地库挂钩（2026-12-02）

榜单只回答「谁在涨」，还要回答「我们有没有」——对齐 LTX 模块「已拥有 / 缺失」的体验：

- 后端 `pornhub_hotmap.attach_local_library()` 给每条榜单挂 `local`：
  先按 `profile_url` 里的 slug 匹配本地 `actors`，匹配不到再按演员名（忽略大小写）；
- 三态：`owned`（本地有作品，带 `movie_count`）/ `known`（有演员记录但 0 部）/ `missing`（完全没有）；
- 返回汇总 `meta.local_summary = {owned, known, missing}`；
- 前端：方片白描边 + 右下角「已有」小标、明细表「本地」列、顶部三个计数、
  「只看未入库」过滤、「复制未入库名单」（`名字 | 主页` 逐行）；
- 点已入库的人，抽屉里直接给「打开本地演员页」按钮（跳 `/pornhub/actors/{id}`）。

## 四、身份区分与反向视角（2026-12-02 追加）

**身份**：PornHub 用两套路由表示身份，本地 `profile_url` 里就带着，不需要额外抓取：

- `/pornstar/{slug}` → 职业演员（`pornstar`）
- `/model/{slug}` → 认证模特 / 自上传（`model`，素人向）
- 判不出来 → `unknown`（不猜）

实现：`app/utils/pornhub_actor_type.py`；演员列表接口新增 `performer_type` 过滤参数，
演员库新增「身份」下拉与列标签。当前库分布：职业 58 / 素人 978 / 未知 393。

**榜单侧同步区分**（2026-12-02 补）：`/pornstars` 目录页标题就是
"Famous Female Pornstars and Models"，**同一页里职业(`/pornstar/`)和模特(`/model/`)混排**
（实测一页 109 条职业 + 34 条模特；`/models` 是 404，没有独立素人目录）。
所以抓取时两种路由都解析，`performer_type` 落库，rank 按「各自类型内」计数；
榜单页顶部可在「职业演员 / 认证模特」之间切换。此前只解析 `/pornstar/` 链接，
素人被整批丢弃——这正是演员库（978 素人）和榜单匹配不上的原因。

> 榜单只收 `/pornstar/`，所以「在榜但本地 URL 缺失」的演员会被判为职业。

**反向视角**：`GET /pornhub/actors` 每条现在带 `hotmap: {date, rank, total_views}`，
演员库表格新增「榜单」列（`#19` 这种），点它跳到 `/pornhub/hotmap?slug=xxx`，
榜单页读 `?slug=` 自动打开该演员的走势抽屉 —— 从「我的人」直接看「他在不在榜、第几」。

## 五、怎么用

1. 进 **媒体库 → PORNHub · 榜单**（`/#/pornhub/hotmap`）。
2. 选「抓 100 位」→「抓取今日榜单」，后台跑，页面每 5 秒轮询状态，完成后自动刷新。
3. **第一天只有基线，没有涨幅** —— 隔天再抓一次才会出现榜单。想立刻看到效果，
   可以用「导入 hotmap.cam data.json」把官方 CC0 快照导进来先垫上。
4. 点任意方块 → 右侧抽屉看该演员的播放量走势与名次历史。

> ⚠️ 抓取依赖 PornHub 出网（项目自带 xray 代理 + curl_cffi 指纹）。
> 如果服务器无法访问 `www.pornhub.com`，页面会显示空状态，先排查代理。

## 六、接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/pornhub/hotmap/status` | 有哪些日期、各多少条、最近一次抓取结果（含 `progress` 心跳） |
| GET | `/api/v1/pornhub/hotmap/board?mode=&gender=&window=&performer_type=` | 榜单数据（mode: rising/gems/celebs，window: 1d/7d/30d） |
| POST | `/api/v1/pornhub/hotmap/refresh?gender=&limit=&force=` | 后台抓一轮（limit ≤ 500；`force=false` 时同日续抓） |
| POST | `/api/v1/pornhub/hotmap/cancel` | 停止当前这一轮（协作式，已抓到的部分入库） |
| GET | `/api/v1/pornhub/hotmap/performer/{slug}` | 单人播放量历史 |
| POST | `/api/v1/pornhub/hotmap/import` | 导入 `{rows:[...]}`，兼容 hotmap.cam `data.json` |

## 六-补、2026-12-11 第二轮：抓取卡死 / 窗口拉不出来 / 演员不存在

用户实测两个现象：

1. 榜单页「抓 200 位」点了之后长期停在「抓取中…」；
2. `1 天 / 7 天 / 30 天` 三个窗口切过去常常一片空白；
3. 从「影片库」点进影片详情、再点演员，弹「演员不存在」。

### 1) 抓取为什么"卡住"，怎么修的

日志实测：`[hotmap] 完成 saved=199 failed=1 用时 1158s` —— 200 位跑了 **19 分钟**
（≈23s/人），而限速只有 1.2s/人。慢的不是并发数，是**每个请求都新建
`AsyncHttpClient`**（连接池/TLS/指纹每次重来），再叠上 PH 页面本身 ~1.5MB。
页面这边只在"有人抓完"时才写进度，单请求一慢，进度条就像死了。

| 改动 | 效果 |
|---|---|
| 整轮共用一个 client（`new_client()` + `close_client()`），单请求 20s 超时 / 1 次重试 | 连接与 TLS 复用，去掉每请求固定开销 |
| 并发 4 → 6 | 200 位从 19 分钟降到分钟级（视出口带宽） |
| 进度**每 3 秒心跳**一次（`asyncio.wait(timeout=3)`），带 `in_flight` / `last_saved` / `current` | 页面不再"十几秒不动" |
| `POST /hotmap/cancel` + 前端「停止抓取」按钮 | 不用等它跑完，可随时停；已抓到的部分照常入库 |
| 1 小时硬上限（`MAX_RUN_SECONDS`） | 绝不无限挂着 |
| 看门狗：`progress` 超过 300s 没更新 → `stale`，并自动发取消信号 | 「抓取中…」不会再永久禁用按钮 |
| **同日续抓**（`force=false` 默认）：今天已有快照的 slug 直接跳过 | 上次跑到 50/200 被中断，再点一次只补剩下的 150 |
| 名次先按完整榜单算好再过滤 | 续抓跳过前几位时，后面人的 `rank` 不会整体前移 |

> 想要"重抓今天的播放量"就勾「强制重抓」（`force=true`），行为与以前一致。

### 2) 1 天 / 7 天 / 30 天为什么空白

`compute_board` 原先要求基线日**严格 ≤ 今天-N 天**。榜单不是每天都抓（实测库里
只有 12-01/12-02/12-03，然后直接跳到 12-11），于是 1d/7d 找不到"昨天的快照"、
30d 更是永远找不到 → 整榜空。

现在：严格命中优先；**没有命中的时候退到已有快照里最接近的那一天**，并把真相放进
`meta`：`baseline_date` / `effective_days` / `baseline_fallback` / `available_days` /
`oldest_date`。前端在标题行写「基线 12-03（实际 8 天）」和一句琥珀色说明
「库里只有 4 天快照，没有 1 天前的基线，已按 8 天计算」——
**有数据，但不撒谎**。

### 3) 档位空白的说明（遗珠 / 模特榜）

新增 `meta.rank_max`（该身份榜本轮覆盖到的最大名次）。空状态不再只说"暂无数据"：

- 遗珠要 251-500 位、本轮只到第 46 位 → 「这一轮只覆盖到第 46 位」+ 提示调大抓取量；
- 「这一档空、别的档有数据」→ 直接给「看『头部』（50 位）」按钮，不用一格格试。

### 4) 「演员不存在」的真正来源

不是演员库坏了，是**影片 id 被当成演员 id 发了请求**。access log 抓到实锤：

```
15:44:32  GET /api/v1/pornhub/actors/761       200     ← 打开演员「Kandy Lux」
15:44:34  GET /api/v1/pornhub/movies/77010     200     ← 从她的作品列表点开这部片
15:44:34  GET /api/v1/pornhub/actors/77010     404     ← 同一次挂载里冒出来的
```

成因：`layouts/AdminLayout.vue` 的 keep-alive `exclude` 只在路径以 `/movie/`、
`/play/`、`/actors/` 开头时才排除详情页；模块页路径是 `/pornhub/movies/:id`，
条件永远不成立 ⇒ 演员详情页被缓存下来。它身上的
`watch(() => route.params.id)` 没有校验"当前路由还是不是演员页"，于是跳去影片
详情时被同一个 `:id` 参数触发，拿**影片 id** 去查演员表。

修复：

1. keep-alive 永久排除 `MovieDetail / Play / ActorDetail`（两个布局都改）；
2. `views/pornhub/ActorDetail.vue` 的 watcher 加 `route.name` 守卫（与通用
   `views/ActorDetail.vue`、`views/MovieDetail.vue` 已有的守卫一致）；
3. 演员 id 只接受**正整数**：`MovieDetail` 的 `goActor()` 拿不到数字 id 时退回
   「演员库按名字搜」（`/pornhub/actors?search=`，Actors.vue 已支持该参数）；
4. 演员页 404 时给一张明确的空状态卡（「这个演员在 PORNHub 演员库里不存在，
   可能已被合并/删除」+ 返回列表），不再是白屏 + 一句 toast。

## 七、演员主页 URL 整改（修「演员不存在」）

实测本机 `data/database/pornhub.db` 的 633 位演员：

| 问题 | 数量 |
|---|---|
| slug 含未编码空格（`/model/Abby Lovee7/videos`，请求必 404） | 49 |
| slug 含大写（`/model/798DS/videos`） | 64 |
| slug 不合规（下划线/特殊字符） | 47 |
| 没有主页，按名字补建 | 28 |
| 非 `pornhub.com` 域名（混进 `javdb.com`，清空） | 12 |
| 不是演员主页路径（清空） | 1 |
| 形态本来就合法 | 402 |

**入口**：演员库 → 「修复主页URL」按钮 → 先 `dry_run` 出方案（改写多少/清空多少/
保持多少、按原因分类）→ 确认后才落库。

规则（`app/services/pornhub_actor_urlfix.py`，纯离线、不发网络请求）：

1. 域名白名单：非 `*.pornhub.com` 一律清空；
2. slug 合法化：小写 + 连字符，空格/下划线/大写全部收敛；
3. 去外部库防重名尾号：`Abby Lovee7 → abby-lovee`（只在去掉后仍是有效名字时生效，
   `798DS`、`C0c0nutandavocad0` 这类不动）；
4. 空 URL 按名字重建，推不出有意义的 slug 就留空。

> 规范化只保证「URL 形态是对的」，不保证这人真的还在 PornHub。
> 源站下架/改名/地区封锁属于真·不存在，只能靠 `profile_status` 标记。

## 八、验证记录

- `tests/test_pornhub_hotmap_2026-12-01.py`：35 项全通过（解析 / 计算 / 分档 /
  百分位 / URL 规范化 / ORM 建表）。
- 服务层集成：临时 SQLite 跑通 `upsert_snapshot`（幂等）、`build_board`、`get_status`、
  `get_performer_history`、`import_rows`。
- 前端：`vite build` 通过；Playwright mock API 渲染 110 块树图、抽屉、空状态、
  演员库修复对话框（截图见 `qa-browser-shots/hotmap-2026-12-01/`）。
- 2026-12-11 第二轮：`tests/_scratch/check_hotmap_fix.py`（窗口回退 / 分档 / rank_max /
  低基线过滤）与 `tests/_scratch/check_hotmap_refresh.py`（心跳 / 取消 / 同日续抓 /
  名次不前移 / 看门狗）全通过；`vite build` 通过。

## 九、部署

1. 后端 2 个文件覆盖到服务器并重启：`app/services/pornhub_hotmap.py`、
   `app/api/routes/pornhub_routes.py`（本轮改动）。
   历史版本还涉及 `pornhub_models.py`、`pornhub_actor_urlfix.py`；
   新表由 `ModuleDatabase.init()` 的 `create_all` 自动创建，无需手写迁移。
2. 前端必须重新构建（`node node_modules/vite/bin/vite.js build --config vite.config.web.js`，
   产物直接落在 `MDCX-Server/static/`）并复制到服务器 `static/`，浏览器硬刷新。
3. 首次进榜单页先抓一次建基线；第二天再抓一次才有增速。

## 十、已知限制

- 榜单只覆盖 PornHub 官方 `/pornstar/{slug}` 路由；只在 `/model/` 下的素人/自上传
  演员不会出现在 top 榜（它们本来也不进官方榜单）。
- 抓取是**6 路并发 + 1.2s 限速**的（整轮复用连接）；耗时主要取决于出口带宽与 PH
  出网抖动，500 位分钟级到十几分钟不等。期间页面其它功能不受影响（后台任务），
  且可随时「停止抓取」。
- 窗口（1d/7d/30d）在快照不足时会退到最近可用基线，`meta.effective_days` 才是
  真实对比天数；要严格 1/7/30 天，就得每天抓一次。
- `data.json` 导入不带头像/国家，只有 slug/name/views/rank。
