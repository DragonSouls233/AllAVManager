# 参考库 2026-12-01 同步盘点 · 可适配性结论

> 数据来源：`.references/MDCX-Project-Reference/sync_log_2026-12-01.md`（60 个项目 / 3039 提交 / 22875 文件）
> 本文只记录「与 MDCX 现有能力对照后可落地的部分」，逐条给出证据，避免重复造轮子。

## 一、结论速览

| 参考项目 | 今日变化 | 判定 | 说明 |
|---|---|---|---|
| ref96/ref240 **peach** `v0.56.0→fd89ac74`（110 提交） | 名册建实体并批量归类、统一资料编辑窗口、索引页可切可排序表格、通知中心、启动预计算开关、失败来源单独重试 | 🟡 部分可移植 | 演员库目前只有卡片视图，**表格视图**值得移植；AI 助手/Brief 依赖其自有 LLM 体系，不适用 |
| ref30 **Javdex** `0.9.3` | 按功能分代理、卡片大小/分页、批量 AI 字幕+任务中心、**删片后"最近播放"仍计数** | 🟢 已落地 1 项 | 「继续观看」总数与已删影片不一致 → 本次修复（见下）；AI 字幕我们无本地生成能力 |
| ref114 **amane** `0.31.0` | 无码官网海报/剧照、评分统一十分制、演员名清理、随机排序、网盘挂载整理 | 🟢 多数已具备 | 评分：`dmm.py` ×2、`pornhub.py` 百分制转换、`merger.py` 0-10 过滤；演员名：`utils/actor_name_guard.py`；**片库随机排序**可补 |
| ref31 **mdcz** `v0.23.0` | Brief（LLM 建任务）、海报徽章/裁切来源、云挂载直写、**批量改一个字段**、NFO 只改编辑字段 | 🟡 部分可移植 | 「批量改一个字段」我们没有；NFO 增量保存需评估；Brief 不适用 |
| ref202 **JavBoss** | 字幕查询下载、媒体信息、网络目录模式、**各数据源自定义站点地址**、播放器悬停预览 | 🟡 部分可移植 | 自定义站点地址已有（`services/custom_source` 的 `base_url`）；**悬停预览**值得做 |
| ref43 **Hazard804-mdcx**（同源分支） | heyzo / caribbean / javarchive / avfan / javrate 源、LTX 标签 | 🟢 基本已具备 | 我们已有 `heyzo.py`/`javarchive.py`/`avfan.py`/`uncensored.py`(caribbean)；缺 `javrate`、`muramura` |
| ref94 **ph-heatmap** | 今日仅 `chore(data): daily snapshot` | ⚪ 无代码变化 | 榜单页上一轮已完成对齐 |
| ref14 **javbus-api** | 仅 Node LTS / pnpm / 依赖升级（4 文件） | ⚪ 不适用 | 纯运维升级，无功能 |
| ref15 **javdb-cli** | CLI 认证/日志/本地化统一（302 文件但集中在 changelog） | ⚪ 不适用 | 我们不是 CLI 形态 |

## 二、本次已落地的适配

### 1. 「继续观看」总数把已删影片算进去（来自 Javdex 0.9.3）

- 位置：`app/services/viewing_report.py::list_resume`
- 现象：`items` 走了 `INNER JOIN movies`，删掉的影片不会显示；但 `total` 只对
  `play_history` 分组计数 ⇒ 删片后前端「共 N 条」大于实际渲染数，翻页能翻到空页。
- 修法：`total` 用同一 JOIN 口径统计。
- 回归：`tests/test_viewing_resume_2026-12-01.py`（3 部片删 1 部 → total 必须是 2）。

### 2. 演员库「卡片 / 表格」双视图 + 可排序（来自 peach 0.64 索引页）

- 位置：`src/views/pornhub/Actors.vue`
- 动机：演员上千时卡片网格翻页效率低；表格一屏 50 行，可按作品数 / 名字 / 入库时间排序
  （后端 `/pornhub/actors` 的 `sort_by/sort_dir` 白名单早就支持，只是前端没用）。
- 细节：视图选择记在 `localStorage`；双击行也能进详情；表格行直接给「主页」外链。

### 3. 影片库多选 + 批量改字段（来自 mdcz v0.23.0）

- 后端：`PATCH /api/v1/pornhub/movies/batch-update`（`pornhub_routes.py`）
  - 白名单 `_BATCH_EDITABLE`：series / studio / maker / director / release_date / genre / uploader；
  - 单次 ≤ 500 部；`value` 传空串 = 清空该字段；只改这一个字段，不动 code/cover/file_path。
- 前端：`src/views/pornhub/Movies.vue` 工具栏「多选」→ 点卡片选中 / 全选本页 →
  「批量改字段」弹窗选字段 + 填新值。
- 动机：8 万部影片逐部进详情页改不现实，做一次「统一改片商」几乎不可行。

## 三、可移植但未做（按性价比排序）

1. **播放器悬停预览**（JavBoss #462）—— 列表 hover 播放 3 秒预览；我们已有
   `previews` 服务与 `trailer_url`，可直接复用。
2. **片库随机排序**（amane #888）—— `order_by=random`，一行后端 + 一个下拉项。
3. **失败来源单独重试**（peach #905）—— 批量刮削里某源失败时只重试该源，保留其它源结果；
   我们的 `batch_scrape` 目前是整片重试。
4. **NFO 增量保存**（mdcz）—— 编辑器只写被改过的字段，避免冲掉其它软件写入的节点；
   需要先确认现有 NFO 保存链路是否整文件重写。

## 四、明确不适配

- peach 的 **Brief / AI 助手**、mdcz 的 **Brief**：依赖各自的 LLM 会话与工具协议，
  引入等于重建一套 Agent，ROI 低。
- Javdex 的 **批量 AI 字幕**：我们没有本地图像/语音字幕生成管线，只有字幕下载。
- javbus-api / javdb-cli 的更新：无功能变化。

## 五、待评估

- **muramura / javrate 数据源**：amane v0.29 接入了 9 个无码厂牌官网，我们已有 1pondo /
  caribbean / 10musume / pacopacomama / heyzo / h4610 / c0930 / h0930，缺 muramura；
  ref43 新增了 javrate。两者都需要真实站点验证，当前开发机无法出网，暂不盲写爬虫。
