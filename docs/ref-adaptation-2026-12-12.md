# 参考库 2026-12-12 同步盘点 · 可落地项提取

> 数据来源：`.references/MDCX-Project-Reference/sync_log_2026-12-12.md`
> （42 个项目 / 1325 提交 / 10648 文件；清理 4 个远端已消失的库，1 个 403）
> 做法：先按提交标题筛「可能是缺陷或能力缺口」的条目，再逐条到本仓代码里查证现状，
> 只保留「有证据表明我们缺 / 我们做错」的部分；已具备的显式列进 §2.1，明确不适配的列进第六节，避免重复造轮子。
> 标注约定：**已核** = 本次在代码里确认；**待实测** = 需要真实站点/真实数据才能定论。

## 一、结论速览

先说明两处镜像重复（提交哈希完全相同，按一个库看）：

- `ref17-JavBoss` ≡ `ref202-JavBoss`（`fbbe7b39 → e21da2cb`）
- `ref96-peach` ≡ `ref240-peach`（`9de47260 → 945ae9bb`）

| 项目 | 本轮变化 | 判定 | 与我们相关的点 |
|---|---|---|---|
| **ref43-Hazard804-mdcx** | 25 提交（同源分支） | 🟡 部分可移植 | 低清封面**真实超分**（我们目前是假超分）、Wikimedia 限流、ThePornDB 请求效率、演员头像来源/画质 |
| **ref141-javinizer-go** | 30 提交 | 🔴 高价值 | LibreDMM 评分刻度错（**已核，本次修**）、跨源「返回别的片」、超时重试、熔断恢复 |
| **ref206-JAVscraper** | 11 提交 | 🟡 高价值 | `code_match` 三级番号判定（**已核，本次落地判定层**）、`.01` 冲突重命名 |
| **ref220-MoviePilot-Plugins-AV** | 43 提交 | 🟡 高价值 | JavDB 图床变更、图片签名代理、请求序号防覆盖、IME 组合态、无码/破解优先 |
| **ref96/ref240-peach** | 142 提交 | 🟡 部分 | 更新前磁盘核对、托盘退避、SQLite UNC 只读、调度空转治理；OCR 无对应能力 |
| **ref30-Javdex** | 33 提交 | 🟡 部分 | Jellyfin 只读兼容、后台翻译工作流、JavDB 预览图过滤、启动密码 |
| **ref114-amane** | 10 提交 | 🟡 部分 | ThePornDB 双池检索、媒体尺寸/分辨率误判、扫描移除范围、主库写串行化 |
| **ref73-stash** | 4 提交 | 🟡 两条 | 按端点共享限流器、批量指纹提交、进度条不累计 |
| **ref190-miyabi** | 30 提交 | 🟡 多条 | 磁力「无码/破解优先」、播放副本故障切换、Emby 头像原图字节、索引优化 |
| **ref97-openaver** | 142 提交 | 🟡 多条 | 简介独立翻译链路、只补封面不写 NFO、DMM `<br>` 换行、本地字体 |
| **ref106-atlas** | 12 提交 | 🟡 两条 | JavDB 登录态过期校验/按天续期、定时抓取抖动 |
| **ref98/ref167-sakura*** | 30 / 24 提交 | 🟡 两条 | STRM 增量导出、封面向量搜索（我们 roadmap 已有「图片反查」） |
| **ref191-jvmeta** | 57 提交 | 🟡 两条 | 空闲 DB 连接释放、队列 claim 失败即释放 |
| **ref46-Medusa** | 30 提交 | 🟡 三条 | 调度失败后继续、并发建目录容错、缓存缩略图用本地图 |
| **ref50-harvestr** | 11 提交 | 🟡 机制 | 网络中断「一行日志 + 退避」、首次卡顿 WARNING 重复才 ERROR |
| **ref47-Pornhub-DL-Plugin** | 10 提交 | 🟡 条件 | HLS 截断续传 / 429 继续（仅当我们真做分片下载） |
| **ref37-metatube-sdk-go** | 3 提交 | 🟡 待实测 | FANZA 搜索优先 digital、mono 缩略图改版 |
| **ref24-CommunityScrapers** | 30 提交 | 🟡 声明式 | `series as studio`、站号入库、时长选择器健壮化 → 我们的 YAML 插件字段能力 |
| **ref07-EcoHub** | 59 提交（v3.2.9→v3.3.3） | 🟡 一条 | TVBox 搜索去重 / 片源分线展示（我们已有 `/tvbox/*`）；HLS 云端去广与卫视直播**不适用** |
| **ref144-jhs** | 38 提交 | ⚪ 大部分 | Android 原生重构；仅「115 登录态文件匹配」可参考 |
| **ref82-phdownloader** | 16 提交 | ⚪ 大部分 | 部署/ASR/集群；「先本地暂存再拷共享盘」可参考 |
| **ref113-lustpress** | 6 提交 | ⚪ 大部分 | Rust DOM 切片性能，架构不同 |
| **ref155-crawlerx** | 28 提交 | ⚪ 大部分 | yuira / aisex 站点改版（我们没有这两个源） |
| **ref15-javdb-cli** | 8 提交 | ⚪ 形态不同 | 本地验证码自动登录、片单增删（CLI 形态） |
| **ref32-Porn_Fetch** | 1 提交 | ⚪ 形态不同 | 供应商账号/会话（我们没有账号体系，JWT 已够） |
| **ref108-avm** | 8 提交 | ⚪ 大部分 | 官网静态站、标签订阅（我们已有订阅体系） |
| **ref100-javdbviewed** | 3 提交 | 🟡 一条 | 站点状态标签「按语义认」而非按文案 |
| **ref216-Jdb_Flutter** | 8 提交 | 🟡 一条 | 登录图形验证码（可选安全增强） |
| **ref17/ref202-JavBoss** | 18 提交 | 🟡 两条 | 演员侧栏筛选、重复视频检测（我们 12-01 已评估） |
| **ref203-JavdbEmbySkin** | 14 提交 | ⚪ 不适用 | Emby 皮肤/用户脚本，不是同一层 |
| **ref204/ref205/ref217/ref233/ref239/ref201** | 1~30 提交 | ⚪ 不适用 | 文案/截图/构建/数据站/Compose 预设；ref201 本轮只改 `GPT_AI.yaml`，与我们的 `nsfw_domains.py`（源自 `NSFW.list`）无关 |
| **ref06/ref14/ref74/xbmc** | 1~220 提交 | ⚪ 不适用 | 依赖大版本升级 / 播放器内核 C++，无对应层 |

> 清理的 4 个死库（ref94-ph-heatmap、ref161/ref180 JableTV 系、ref213-javdb-magnet）：
> 我们的 Pornhub 热度榜（`HotMap.vue`）当初对齐过 ref94 的页面口径，**功能不依赖该仓库**，
> 数据来自 Pornhub 自身接口，无需回滚；只是以后别再引用其脚本。

---

## 二、刮削源：更新 / 新增 / 复活

### 2.1 已具备（不需要重做）

| 源/能力 | 参考来源 | 本仓证据 |
|---|---|---|
| LibreDMM（公开 API，字段齐全） | ref43 `8ae13f8` | `app/crawlers/libredmm.py`（2026-12-01 从 ref141 接入，已注册进 `canon.py` / `source_order.py`） |
| FC2 番号「无 PPV」写法 | ref141 `2ce36f7` | `app/scraper/number.py` 的 `FC2_PATTERN` + `extract_fc2_id`（已覆盖 `fc2ppv1234567` / `FC2 PPV 1084614` / `(FC2)(424646)`） |
| 演员信息补全走 TMDb | ref43 `9783fbf` | `app/scraper/actor_profile_scrapers.py::TheMovieDBScraper` + `app/crawlers/fanart.py` |
| 字段来源溯源展示 | ref43 `4710c78` | `app/scraper/merger.py::_build_field_sources` → `raw_data["field_sources"]`，前端 `Play.vue` 有「字段来源」+ 预览应用 |
| 文件名当番号导入 | ref30 `29995cd` | `app/importer/number_matcher.py`（NFO → 目录名 → 文件名三级 `extract_number`） |
| 演员作品同番号去重 | ref190 `155aef7` | 演员库「同番号多版本只显示一条」（LTX → `-UC` → `-C` → `-U`） |
| ThePornDB 走 REST | ref114 `c508abe` | `app/crawlers/md/theporndb.py` 已用 `api.theporndb.net/scenes/{slug}`、`/scenes?parse=`、`/scenes/hash/` |
| SOCKS 代理并存 | ref14 `30e6df8` | `app/config/models.py` 的 `proxy.http / proxy.socks5` + `proxy_manager`（本来就有 SOCKS5，不需要照搬） |
| NSFW 规则集 | ref201 | `app/services/nsfw_domains.py`（由 `NSFW.list` 生成）；本轮 ref201 只动 `GPT_AI.yaml` |

### 2.2 值得动（按性价比）

#### (1) LibreDMM 评分刻度是 5 分制 → 必须 ×2　【已修，P0】
- 来源：ref141 `2ce36f7`「scale LibreDMM ratings」；参考实现 `Score: Average * 2`（注释写明 DMM 星级 1–5）。
- 我们现状：`app/crawlers/libredmm.py` 原样取 `review.average`，而 `merger._merge_rating` 只收 `0 < r <= 10`
  并取 **max** ⇒ 4.2 星的片子入库成 4.2 分，在多源合并里必然输给别的源。
- 处理：抽 `_map_review_rating()` 统一 ×2（本次已改），单测见第九节。

#### (2) JavDB 图床/预览图域名变更　【P1，机制化】
- 来源：ref220 `73e39e8`「补 JavDB 现役图床 `tp.mllsh.com`，修封面与预览图全 404」；
  ref43 `2676dd3/da3573e/ef2c27e`（ThePornDB 命中 Cloudflare 限流 / 搜索分页 422）。
- 我们现状（已核）：`app/services/javdb_api_client.py` 与 `cover_refill.py` 都硬编码
  `_JAVDB_CDN_BASE = https://c0.jdbstatic.com/covers`；下载走
  `app/utils/media_helpers.py::download_image_to_local`，其中
  - `_default_referer_for()` **只**给 javbus 补 Referer；
  - `_NO_REFERER_HOSTS` 是白名单式「不送 Referer」；
  - 非 200 **直接失败，没有「带 Referer 失败 → 去 Referer 重试 / 反之」回退**。
- 落地做法：把「图床域名 → Referer 策略」做成一张表（`c0.jdbstatic.com` 无需 Referer、
  javbus 需同源、新域名默认同源试一次），并在 403/401 时做**双向一次性回退**。
  这样站点再换图床时，是新增一行配置而不是又一轮「封面全 404」。
- 工作量：0.5 天（含一个 403 回退单测）。

#### (3) FANZA 搜索优先 digital　【P2，待实测】
- 来源：ref37 `7c837fb`「prefer digital search results」。
- 我们现状：`app/crawlers/md/src/dmm_new/__init__.py` 搜索走 `dmm.co.jp/search`，
  候选池顺序里已经出现 `Category.DIGITAL, Category.MONO`（约 634–647 行），
  **可能已等价实现**；但「同番号同时命中 digital 与 mono 时选谁」没有单测固化。
- 建议：先跑 20 个真实番号统计命中类别分布，再决定是否加显式排序断言。

#### (4) 新增源 javrate / muramura　【P2，阻塞】
- 来源：ref43 历史 `javrate`、ref114 `muramura`（本轮未新增，属遗留待办）。
- 我们现状：`grep` 全仓只有 `number.py` 注释提到 `muramura`，无爬虫；
  `number.py` 已能识别 `MYWIFE` 但无 javrate 类型。
- 阻塞原因：需要真实站点结构与出口验证。开发机不能出网，**不盲写**（沿 12-01 结论）。

#### (5) YAML 声明式插件的字段能力（来自 ref24 的打法）　【P2】
- 来源：ref24 本轮 30 条几乎全是「站点改版 → 改选择器/字段映射」：`series as studio`（r18）、
  `Add studio code to 1Pondo`、`Make duration scraping more robust`、`Handle redirects in AVMoo`。
- 我们现状：`app/crawlers/yaml_loader.py` + `app/config/site_registry.py` 支撑声明式站点。
- 可移植的三项字段能力（都是一次性投入、长期收益）：
  1. `studio_from: series`（r18 这类「系列即片商」的映射）；
  2. `studio_code` 独立输出（1Pondo 这类「片商 + 片商编号」）；
  3. `follow_redirects: true` + 时长选择器多候选（DOM 改版时不用改代码）。

---

## 三、BUG 修复（按「能确认是缺陷」排序）

### B1. 番号一致判定只有一级 → 同片判不同　【本次已落地判定层，P0】
- 来源：ref206 `b29fa75` `code_match`（三级判定 + 双向包含 + 边界校验）；ref141 `ca9735a`
  「DMM / JavDB / JavLibrary / R18.dev 返回别的片」、`5d6197b`（下划线边界 / `@` 前缀 / codec 否决）。
- 我们现状（已核）：`app/utils/code_verify.py::same_code` 只有
  「字母-数字 + 去前导零」的强等价一级。于是：
  - `heydouga-4030-2090` vs `4030-2090` → **False**（ref206 明确要 True）
  - `300MIUM-1437` vs `MIUM-1437` → **False**（我们 engine 专门写了 `_amateur_bare_code` 回退来绕这个）
  - `SSIS-001` vs `SSIS-001-C` → **False**（中文版后缀）
- 本次改动：新增 `is_consistent_code()`（旧口径 → 归一化直比 → 提取器加分 → 双向包含+边界），
  并让 `reverse_code_check()` 改用它。**关键性质：新判定 ⊇ 旧判定**，只放宽不收窄，
  存量命中不会丢（单测里专门有 4 条旧口径回归）。边界规则挡住 `XAB123`、`SSIS-0010`。
- 剩余（建议下一步）：`reverse_code_check` 目前只有 `javdb.py` / `javdb_new.py` 两个调用点，
  DMM / JavLibrary / javbus / r18 等源**没有任何反查**。建议在
  `ScraperEngine._scrape_with_crawler` 结果层加**影子校验**：番号对不上只记日志 +
  指标 + `raw_data["code_mismatch"]`，先跑一周看误杀率，再决定是否拒收。
  （直接拒收风险大：现网有大量源返回「去前缀/带后缀」写法。）

### B2. 图片下载没有 Referer 双向回退　【P1】
见 2.2(2)。同一处还会带来 javbus / JavDB 之外的站「封面突然全挂」的运维成本。

### B3. 图片请求失败分不清「防盗链 / 图没了 / 站点挂了」　【P2】
- 来源：ref43 `ef2c27e`（Cloudflare 限流）、ref220 `df08df9`（详情预览图分档重试 + 去掉永久模糊底）。
- 我们现状：`download_image_to_local` 只 `logger.warning(... HTTP {code})`，
  没有分类统计，也就无法在「封面缺口看板」里区分。
- 建议：把 403/404/429/超时落进 `failure_reason.py` 已有的分类枚举，供 GapFill 展示。

### B4. 调度器没有任何 `job_defaults`　【P1，机制】
- 来源：ref46 `6861f00`「keep scheduled tasks running after failures」；ref233 `5c5e43c`
  「Preserve monitor state after failed run」。
- 我们现状（已核）：`grep misfire_grace_time|coalesce=|max_instances` **零命中**。
  `AsyncIOScheduler()` 在 `app/main.py:518`（自动整理）、`app/tasks/scheduled.py:29`、
  `app/services/backup.py:411` 各建一份，全部用默认值。
  默认 `max_instances=1` + `coalesce` 关闭 ⇒ 任务超时后堆积的执行记录会被逐个补跑，
  慢机器上还会 `missed by ...`（`app/tasks/base_scanner.py:585` 的注释已经踩过）。
- 落地：抽一个 `make_scheduler()` 工厂，统一
  `job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 300}`，
  三处替换。工作量 0.5 天。

### B5. 站点状态标签按文案认，简体页认不出　【P1，前端】
- 来源：ref100 `f3f1333`「站点状态标签按『意思』认，简体页不再认不出已看/想看」。
- 我们现状：`app/services/view_status.py` 存在，但前端状态徽标是否依赖中文文案
  （「已看」/「想看」）未核。若依赖文案，站点改简体或改叫法就失效。
- 落地：判定改为「DOM 状态类名/属性优先，文案只做兜底」，并把文案表收在一处。

### B6. 缺少「同内容图片只推理一次」——等真有超分后才会暴露　【随 F1】
- 来源：ref43 `520175c`「同源图片只推理一次」。
- 现状：我们侧同一张图可能以 poster / thumb / fanart 多个身份各走一遍增强
  （ref43 的 fanart 默认就是 thumb 的副本）；一旦换成真实推理，就是白烧一份算力。

### B7. 任务进度不累计　【P2，待复现】
- 来源：ref73 `0e47cb0`「Job Progress bar Not Accumulating」。
- 我们现状：扫描/批刮进度分散在 `scan_control.py`、`tasks/queue.py`、`batch_scrape.py`，
  未发现统一的「进度累加器」。需要一次真实批刮复现（前端进度条是否会回跳/停住）。

### B8. 空闲 DB 连接 / 队列 claim 释放　【P2，机制】
- 来源：ref191 `74fe392`（释放队列 worker 的空闲 PostgreSQL 连接）、`968c0b6`
  （job 在启动前失败时立刻释放 claim 行）。
- 我们：SQLite + `tasks/queue.py`，语义不同，但「claim 后异常未释放 → 行永久卡住」这类
  缺陷同构。建议给队列加「claim 超时回收」，并把卡住行计入 `/metrics`。

---

## 四、功能增加

### F1. 封面/缩略图**真实**超分（我们目前是假超分）　【P1，高价值】
- 来源：ref43 `3bb3a8b`（新增低分辨率封面 AI 超分）、`520175c`（水位与阈值解耦、同图只推理一次）、
  `13cf026`（参数内部固化）、`c28c637`（Real-CUGAN → SRMD）。
- 我们现状（已核）：`app/services/poster_enhancer.py:127-129`
  ```python
  # 3. 可选：4K 超分辨率（简化版：仅放大）
  if config.poster_enhancer.enable_4k_upscale and img.size[0] < 2000:
      img = img.resize((img.size[0] * 2, img.size[1] * 2), Image.LANCZOS)
  ```
  这是纯 LANCZOS 插值：**不产生任何细节**，只是把 JPEG 块效应放大两倍，反而更糊。
- 参考实现（`ref43/mdcx/core/upscale.py`，473 行，可直接照结构移植）关键规格：
  - 引擎 `srmd-ncnn-vulkan`（随包分发 `win/` `mac/` + `models/models-srmd/*`，合计约 12MB）；
    实测选型依据：srmd `-n 3` PSNR 26.46 / SSIM 0.9232，高于 Real-CUGAN(24.13)、
    Real-ESRGAN(23.56)、SwinIR-M(23.90)、RealSR(23.6) —— 封面是「JPEG 块效应 + 轻模糊」，
    正是 srmd 的训练目标；GAN 系按 4x 感知损失训练，2x 下会为锐度破坏结构。
  - 固化参数：`SCALE=2`、`FLOOR_HEIGHT=700`、`HD_EDGE_LIMIT=2800`、`NOISE_LEVEL=3`、
    `ENGINE_TIMEOUT=120s`、`WORKER_LIMIT=2`。
  - **幂等靠尺寸水位**：只有「一次 2x 就能跨过 700px」的图才处理，处理完必然达标，下轮必跳过；
    `147→294→588` 这种跨不过的直接放弃。超分是破坏性操作，这一条是安全阀。
  - **同内容归组**：`(st_size, crc32(前 64KB))` 指纹，poster 与 fanart 是同一张图时只推理一次，
    其余 `shutil.copy2` 结果。
  - 流程：`verify()` → 判定 → 临时 PNG（唯一名）→ 尺寸校验（±2px 容差）→ 转 JPG(q95) →
    `os.replace` 原子替换；任一步失败**保留原图**并回报原因。
  - 首次使用跑 64x64 纯色图探针（ncnn 无 Vulkan 时不报可读错误，只能真跑一次）。
- 我们落地的差异点：后端是服务形态，建议
  1. 二进制放 `MDCX-Server/bin/srmd-ncnn-vulkan/`；
  2. 暴露 `POST /api/v1/poster-enhance/upscale`（单选/批选）+ 任务进度（走现有队列）；
  3. `enable_4k_upscale` 语义改为「真实超分」，旧配置加迁移说明（避免用户以为还是免费放大）。
- 风险：无 Vulkan 的机器要能优雅降级（参考实现是「跳过并说明原因」，不是崩）。

### F2. 磁力排序：无码 / 破解优先　【P2，低成本】
- 来源：ref190 `9ad73d3`「sort uncensored and cracked releases first」；ref220 `c347436`
  （破解/无码版优先默认关，排序键把 PT/BT 提到版本档之前）。
- 我们现状（已核）：`app/scraper/comparator.py::pick_best_magnet` 只「中文优先，其次第一个」；
  `app/services/actor_subscription_online.py` 选最佳中文磁力按「名含 -C 且体积最大」。
- 建议：抽一个显式排序键 `(无码/破解, 中文字幕, 体积, 做种数)`，配置项控制开关（默认关，
  与 ref220 的「默认关」一致，避免默认就把破解版推给用户）。

### F3. 简介翻译独立于标题　【P2，中等】
- 来源：ref97 `2578652`（简介翻译服务 + 四家 provider）、`992bb4a`（标题/简介各自判断）、
  `411e627`（定时整理先翻简介、写入处留译记录）、`872a20a`（DMM 简介 `<br>` → 换行）。
- 我们现状（已核）：`app/api/routes/translate.py` 已支持 `field: title|plot`，但 plot 的写回是
  ```python
  movie.plot = f"{movie.plot}\n\n[翻译]\n{translated}"
  ```
  ⇒ 原文与译文混在一个字段，前端无法只显示译文，重翻会**再追加一次**（幂等性缺陷）。
- 建议：加 `plot_translated` 字段（或 `raw_data["translate"]["plot"]`）+ 后台队列 +
  「译文质量粗判」（长度比例/重复字符，坏译不入库）。`<br>` → 换行属于爬虫侧一行修复，可先做。

### F4. STRM 增量导出 + 专用播放代理　【P2】
- 来源：ref167 `71143f0`（STRM 生态增量导出与专用代理播放服务）、`55352d5`（导出磁盘扫描开销优化）；
  ref98 `1e7e6f49`（双端 STRM 导出设置页 + 增量同步定时配置）。
- 我们现状（已核）：`app/api/routes/strm.py` 只有 `config / generate / cleanup / statistics`，
  没有「按上次同步时间增量」；`generate` 是全量。
- 建议：`.strm` 生成加 `mtime > last_sync` 增量 + 定时（复用调度器，带抖动）+ 失效清理。

### F5. Jellyfin 只读兼容细节　【P2】
- 来源：ref30 `d0f5f31`（提供 Jellyfin 兼容媒体并管理播放权限）、`e10c936`（按发行年份过滤）、
  `a5e60c0`（Filmly 海报与直链播放）、`dc1cddd`（跨站播放器请求）。
- 我们现状（已核）：`app/api/routes/emby_compat.py` 已实现 `/emby/System/Info(/Public)`、
  `/Items/{id}`、`/Items/{id}/Images/Primary|Backdrop` ⇒ Jellyfin 系客户端大多能连；
  差的是「直链 Range 播放 + 年份过滤 + 跨站 Origin」这类细节。
- 建议：拿 Filmly / Infuse 各连一次，把 404/403 抓出来逐条补；不要另起一套 `/jellyfin/*`。

### F6. 只读影片「只补封面」　【P2】
- 来源：ref97 `f8f0f6c`（只读片按 🔍 只补封面，NFO 与标题片商一个字不动）、`e2d5d97`（可写片同理）。
- 我们现状：`src/views/jav/Movies.vue` 的「批量补图」对「已刮削但缺封面/预览图」的影片是
  **完整重刮**（会连带覆盖人工修正过的字段）；`src/views/jav/GapFill.vue` 只是缺口看板。
- 建议：给 `batch_scrape` 加 `only_missing_cover` 模式（命中就只写 cover 相关字段），
  这同时解决盘点里「已刮削但缺封面 → 重刮覆盖人工修正」的老问题。

### F7. 登录态健康度（JavDB Cookie/Token 过期预警）　【P2】
- 来源：ref106 `38cfa2d`（保存 Cookie 时校验登录态并记录过期时间）、`247fac3`（按天自动续期、抓取抖动）、
  `d7b3a27`（Cookie 过期提醒）。
- 我们现状（已核）：`app/services/javdb_api_client.py` 只在收到 401 时被动 `_login()`，
  **不记录过期时间、不主动续期、前端没有账号状态徽标**（ref190 `caa73ed/2310022` 同款需求）。
- 建议：登录成功时把 `expires_at` 落盘，定时任务按 80% TTL 续期；失败时把
  「登录态失效」单列一种 `failure_reason`，前端显示徽标。

### F8. 前端通用防御（两条低成本）
- **请求序号防迟钝响应覆盖**：ref220 `81e97e0`「全局搜索加请求序号，迟到的旧响应不再覆盖新结果」。
  我们多数页面用 store 门控，但没有统一模式；建议在 `src/api/` 封装一个带 `seq` 的
  `latestOnly()`，搜索/筛选/翻页全部走它。
- **IME 组合态守卫**：ref220 `b419525`「六处输入框加 IME 组合态守卫，两处备注弹窗 Enter 不再改状态」。
  我们只有 `src/layouts/CinemaLayout.vue` 有 `compositionstart`；全局搜索框、命名模板、
  演员备注等仍可能在拼音上屏时误触发 Enter。建议做成 `useIME()` 组合式函数。

---

## 五、机制更新

| # | 机制 | 来源 | 我们现状 | 建议 |
|---|---|---|---|---|
| M1 | 调度 `coalesce/max_instances/misfire_grace_time` | ref46 `6861f00` | 全部默认值（已核） | 统一工厂，见 B4 |
| M2 | 定时抓取加抖动（错开整点） | ref106 `247fac3` | `IntervalTrigger(hours=1)` 无抖动 | `+ random(-10%, +10%)`，对站点友好 |
| M3 | 按端点共享限流器 | ref73 `227b872` | `http_client` 只有全局 20 req/s | 对 javdb/javmenu 这类「登录态 + 同域」的源做**按 host 分桶**，避免多 worker 各自打满 |
| M4 | 失败源单独重试 | ref96（12-01 遗留） | `batch_scrape` 整片重试 | 记录每个源的结果，支持 `retry_sources=["dmm"]` |
| M5 | 网络中断「一行日志 + 退避」；首次告警/重复 ERROR | ref50 `b1c069f`、`19f0c0e`、`bf04616` | 每源每次失败都 `logger.warning/error` | 同一 host 的同因失败在窗口内只记一行 + 计数；对超时**不重试**或只重试一次 |
| M6 | Wikimedia 官方限额 | ref43 `fb863a6` | `wikipedia_scraper.py` 无限流（已核：只有 URL 的 `limit` 参数） | 串行 1 req/s + 固定 UA + 429 退避；维基百科/维基数据分别计桶 |
| M7 | 更新/下载前核对剩余空间 | ref96 `839b12f` | `file_organize` 有 `disk_usage`，下载/更新路径没有 | 下载任务入队前校验 `free >= size*1.1`，不足时明确「哪个盘、需要多少」 |
| M8 | 托盘/子服务启动退避 | ref96 `42fa94b` | 未核 | 子服务起不来时逐次推迟补拉，避免前台刷错误 |
| M9 | 退出时计数只落盘、不提前提交 | ref96 `08af15a` | 不适用（无遥测） | — |
| M10 | 队列 claim 超时回收 | ref191 `968c0b6` | `tasks/queue.py` 未核 | 加回收 + 指标 |
| M11 | 批量指纹提交 / 不再送 MD5 | ref73 `8777c0b`、`6a55142` | 我们指纹是 pHash 内部去重，不上传 | 不适用（除非接 stash-box） |
| M12 | 并发建目录容错 | ref46 `56e0970` | `file_organize`/封面落盘多处 `mkdir` | 统一 `mkdir(parents=True, exist_ok=True)` + 捕获 `FileExistsError` |
| M13 | 缓存缩略图用本地原图 | ref46 `c377bf0` | 未核（`media_health`/缩略图服务） | 缩略图生成优先本地图，避免回源 404 |
| M14 | 日志「字段来源」规范化 | ref43 `4710c78` | 已有 `field_sources` | 只差统一输出格式，无需重做 |
| M15 | 图片/媒体目录「原子写 + 临时目录下沉」 | ref167 `a47bd83`、`bdc2c7a` | 各处各写一套 | 抽 `atomic_write_image()`，超分/裁剪/封面共用 |

---

## 六、明确不适配（写下来避免下次再评估一遍）

- **ref74-xbmc**：C++ 播放器内核（220 提交全是渲染/音频/job manager）。唯一可借的是
  「job 超时先摘 worker 再放锁」的思想，但我们没有线程池作业系统。
- **ref113-lustpress**：Rust + DOM 切片性能；我们是 lxml + Python，收益不可迁移。
- **ref144-jhs**：Android 原生 / Compose 重构，除非做移动端。
- **ref203-JavdbEmbySkin**：Emby 皮肤 + 油猴脚本，运行在别人的前端里。
- **ref47 / ref82 / ref155 / ref239**：浏览器扩展下载、部署脚本/ASR、站点改版、
  Compose 预设 —— 都是各自形态的特化内容。
- **ref96 的 OCR 三态缓存**：我们全仓**没有 OCR 能力**
  （`requirements.txt` 无 `pytesseract/paddleocr/easyocr`，`app/` 也无相关 import），
  没有「本机识别不可用」这个问题可修。
- **ref96 的遥测/诊断**：我们无遥测管线（只有 `/metrics`）。
- **ref206 的多附件（`943b42a`）**：我们没有「同扩展名附件」概念（字幕/NFO 已独立管理），
  但 `2708bfe` 的冲突重命名 `_01` → `.01` 值得记一笔：我们的视频重名冲突后缀若也是 `_01`，
  改成 `.01` 更不容易被再次识别成番号的一部分（低优先）。
- **ref30 的启动密码 / ref216 的图形验证码**：我们已有 JWT + 用户体系，属于「有需求再补」。

---

## 七、建议落地顺序

| 优先级 | 事项 | 理由 | 预估 |
|---|---|---|---|
| **P0** | B1 判定层 + B1 剩余（engine 影子校验） | 串号是最贵的错；先影后杀 | 已做 0.5 天 + 0.5 天 |
| **P0** | LibreDMM 评分 ×2 | 已做，影响所有 libredmm 命中片的评分 | 已完成 |
| **P1** | F1 真实超分（含 B6 同图归组） | 用户可感知的画质提升；我们现状是「假超分」 | 2~3 天（含二进制/模型分发） |
| **P1** | B4/M1 调度器统一默认值 | 3 处 3 份默认值，成本极低 | 0.5 天 |
| **P1** | B2 图片 Referer 表 + 403 回退 | 一次投入，挡住下一次「封面全 404」 | 0.5 天 |
| **P1** | F3 简介译文独立 + `<br>` 修复 | 12 月已知痛点（译文追加会重复） | 1 天 |
| **P2** | M6 Wikimedia 限流 / M5 告警降噪 / M7 磁盘核对 | 纯稳定性，无产品风险 | 各 0.5 天 |
| **P2** | F2 磁力排序 / F4 STRM 增量 / F6 只补封面 | 产品增强，需先定交互 | 各 1 天 |
| **P2** | F7 登录态过期 / F8 前端两条 | 体验与可维护性 | 1 天 |
| **P3** | 新增源 javrate / muramura | 需真实站点，当前无法验证 | 阻塞 |

---

## 八、本次已落地（可回滚的单点改动）

1. **`MDCX-Server/app/utils/code_verify.py`** —— 新增 `is_consistent_code()`：
   旧口径 → 归一化直比 → 提取器加分 → 双向包含 + 边界校验；
   `reverse_code_check()` 改用它。`same_code()` 行为**不变**。
   安全性质：新判定严格包含旧判定（只放宽），调用方（`crawlers/javdb.py:209/488`、
   `crawlers/md/src/javdb_new.py:80`）不会因升级丢命中。
2. **`MDCX-Server/app/crawlers/libredmm.py`** —— 抽出 `_map_review_rating()`，
   评分 ×2 对齐 10 分制（ref141 `2ce36f7`）。
3. **`tests/test_code_consistency_2026-12-12.py`** —— 25 条一致判定用例
   （含 7 条反例：数字/字母粘连）+ 4 条「旧口径必须仍为真」回归 + 7 条评分刻度用例。
   > 本仓 `.gitignore:153` 全局忽略 `test_*.py`（`MDCX-Server/tests/` 又整目录忽略），
   > 所以回归脚本和现有 100+ 个 `test_*_YYYY-MM-DD.py` 一样是**本地脚本**；
   > 若要进版本库需 `git add -f`。

运行方式（仓库根目录）：

```powershell
MDCX-Server\.venv\Scripts\python.exe tests\test_code_consistency_2026-12-12.py
MDCX-Server\.venv\Scripts\python.exe -m app.utils.code_verify   # 需先 cd MDCX-Server
```

结果：`code consistency: 25 项一致判定 + 4 项旧口径回归 全部通过`；
`test_number_parsing_2026-11-06.py` 32/32 仍通过（证明未影响番号解析链路）。
