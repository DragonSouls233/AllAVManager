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

## 三、怎么用

1. 进 **媒体库 → PORNHub · 榜单**（`/#/pornhub/hotmap`）。
2. 选「抓 100 位」→「抓取今日榜单」，后台跑，页面每 5 秒轮询状态，完成后自动刷新。
3. **第一天只有基线，没有涨幅** —— 隔天再抓一次才会出现榜单。想立刻看到效果，
   可以用「导入 hotmap.cam data.json」把官方 CC0 快照导进来先垫上。
4. 点任意方块 → 右侧抽屉看该演员的播放量走势与名次历史。

> ⚠️ 抓取依赖 PornHub 出网（项目自带 xray 代理 + curl_cffi 指纹）。
> 如果服务器无法访问 `www.pornhub.com`，页面会显示空状态，先排查代理。

## 四、接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/pornhub/hotmap/status` | 有哪些日期、各多少条、最近一次抓取结果 |
| GET | `/api/v1/pornhub/hotmap/board?mode=&gender=&window=` | 榜单数据（mode: rising/gems/celebs，window: 1d/7d/30d） |
| POST | `/api/v1/pornhub/hotmap/refresh?gender=&limit=` | 后台抓一轮（limit ≤ 500） |
| GET | `/api/v1/pornhub/hotmap/performer/{slug}` | 单人播放量历史 |
| POST | `/api/v1/pornhub/hotmap/import` | 导入 `{rows:[...]}`，兼容 hotmap.cam `data.json` |

## 五、演员主页 URL 整改（修「演员不存在」）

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

## 六、验证记录

- `tests/test_pornhub_hotmap_2026-12-01.py`：35 项全通过（解析 / 计算 / 分档 /
  百分位 / URL 规范化 / ORM 建表）。
- 服务层集成：临时 SQLite 跑通 `upsert_snapshot`（幂等）、`build_board`、`get_status`、
  `get_performer_history`、`import_rows`。
- 前端：`vite build` 通过；Playwright mock API 渲染 110 块树图、抽屉、空状态、
  演员库修复对话框（截图见 `qa-browser-shots/hotmap-2026-12-01/`）。

## 七、部署

1. 后端 4 个文件覆盖到服务器并重启：`pornhub_models.py`、`pornhub_hotmap.py`、
   `pornhub_actor_urlfix.py`、`pornhub_routes.py`。新表由 `ModuleDatabase.init()` 的
   `create_all` 自动创建，无需手写迁移。
2. 前端必须重新构建（`node node_modules/vite/bin/vite.js build --config vite.config.web.js`）
   并复制产物到服务器 `static/`，浏览器硬刷新。
3. 首次进榜单页先抓一次建基线；第二天再抓一次才有增速。

## 八、已知限制

- 榜单只覆盖 PornHub 官方 `/pornstar/{slug}` 路由；只在 `/model/` 下的素人/自上传
  演员不会出现在 top 榜（它们本来也不进官方榜单）。
- 抓取是**串行**的，500 人约 15 分钟；期间页面其它功能不受影响（后台任务）。
- `data.json` 导入不带头像/国家，只有 slug/name/views/rank。
