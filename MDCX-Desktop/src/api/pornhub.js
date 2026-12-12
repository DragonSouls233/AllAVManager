import { api } from './index'

export async function getPornhubActors() {
  return api.get('/pornhub/actors')
}

export async function getPornhubActor(id) {
  return api.get(`/pornhub/actors/${id}`)
}

/** PORNHUB 影片列表。
 *
 * 第二个参数收 `{ signal }`：Query 层可以用 `cancelQueries()` 真正中止在途请求；
 * 将来页面若从 `fetchQuery` 改成 `useQuery`（有 observer），组件卸载会自动中止。
 * 注意 `fetchQuery` 本身没有 observer，**不会**随页面切走自动取消 —— 竞态由 store 里的序号兜底。
 * 不传 signal 时行为和以前完全一致。 */
export async function getPornhubMovies(params = {}, { signal } = {}) {
  return api.get('/pornhub/movies', { params, signal })
}

export async function getPornhubMovie(id) {
  return api.get(`/pornhub/movies/${id}`)
}

/** 后台启动 PORNHub 断点续扫（目录级 checkpoint，可反复运行） */
export async function triggerPornhubResumableScan(rescan = false) {
  return api.post('/pornhub/scan', null, { params: { rescan } })
}

export async function updatePornhubMovie(id, data) {
  return api.patch(`/pornhub/movies/${id}`, data)
}

// 🔴 2026-10-13 补批量刮削入口：后端早有 /pornhub/movies/scrape-all-pending，
// 但前端从未绑定 ⇒ 影片库页面没有「批量刮削」按钮，86350 部 pending
// 只能一部部手点（这也是「补丁刮削没效果」的直接原因）。
// ⚠️ PH 详情页 1.5MB/次且限流严，后端是**串行**处理的，86350 部会跑很久。
export async function scrapeAllPendingPornhub() {
  return api.post('/pornhub/movies/scrape-all-pending')
}
export async function rescrapePornhubAll() {
  return api.post('/pornhub/movies/scrape-all-pending')
}

export async function scrapePornhubMovie(id, force = false) {
  return api.post(`/pornhub/movies/${id}/scrape`, null, { params: { force }, timeout: 180000 })
}

export async function reloadPornhubMovieNfo(id) {
  return api.post(`/pornhub/movies/${id}/reload-nfo`)
}

// ===== 演员资料/头像刮削 =====

export async function scrapePornhubActorProfile(id) {
  return api.post(`/pornhub/actors/${id}/scrape-profile`)
}

export async function scrapeAllPornhubActorProfilesEnhanced() {
  return api.post('/pornhub/actors/scrape-all-profiles-enhanced')
}

// ===== 对比查重 =====

export async function pornhubCompare(data) {
  return api.post('/pornhub/compare', data)
}

export async function pornhubCompareStatus() {
  return api.get('/pornhub/compare/status')
}

export async function pornhubTestNormalize(title) {
  return api.post('/pornhub/compare/test-normalize', { title })
}

export async function pornhubScanLocal(directory) {
  return api.post('/pornhub/compare/scan-local', { directory })
}

// ===== 播放 =====
export async function getPornhubPlayInfo(movieId) {
  return api.get(`/pornhub/movies/${movieId}/play`)
}
export async function getPornhubPlayUrl(movieId, protocol = 'http') {
  return api.get(`/pornhub/movies/${movieId}/play/external`, { params: { protocol } })
}

// ===== 演员列表增强 =====
export async function getPornhubActorsPage(params = {}, { signal } = {}) {
  return api.get('/pornhub/actors', { params, signal })
}
export async function getPornhubActorNationalities() {
  return api.get('/pornhub/actors/nationalities')
}
export async function setPornhubActorProfileUrl(id, url) {
  return api.post(`/pornhub/actors/${id}/set-profile-url`, { url })
}
export async function updatePornhubActor(id, data) {
  return api.patch(`/pornhub/actors/${id}`, data)
}
export function pornhubActorAvatarUrl(id) {
  return `/api/v1/pornhub/actors/${id}/avatar/file`
}

// ===== 影片-演员关联 =====
export async function getPornhubMovieActors(movieId) {
  return api.get(`/pornhub/movies/${movieId}/actors`)
}
export async function getPornhubActorMovies(actorId) {
  return api.get(`/pornhub/actors/${actorId}/movies`)
}
export async function syncPornhubMovieActors() {
  return api.post('/pornhub/movies/sync-actors')
}

// ===== 影片批量 =====
export async function batchPornhubRefetchCovers(params = {}) {
  return api.post('/pornhub/movies/batch/refetch-covers', null, { params })
}
export async function batchPornhubGeneratePreviews(params = {}) {
  return api.post('/pornhub/movies/batch/generate-previews', null, { params })
}
export async function batchPornhubDownloadAvatars(params = {}) {
  return api.post('/pornhub/actors/batch/download-avatars', null, { params })
}
export async function generatePornhubPreview(id, cols = 4, rows = 4, thumbW = 320) {
  return api.post(`/pornhub/movies/${id}/generate-cover`, null, {
    params: { cols, rows, thumb_w: thumbW }
  })
}
export async function generatePornhubCoverEnhanced(id, width = 480, quality = 85) {
  return api.post(`/pornhub/movies/generate-cover-enhanced/${id}`, null, {
    params: { width, quality }
  })
}
export async function rescrapePornhubMovie(id) {
  return api.post(`/pornhub/movies/${id}/rescrape`, null, { timeout: 180000 })
}
export function pornhubPreviewUrl(id) {
  return `/api/pornhub/movies/${id}/preview/file`
}

// ===== 外部 L:\data\PORNHUB\models.db =====
export async function pornhubExternalStatus() {
  return api.get('/pornhub/external/status')
}
export async function pornhubExternalSearch(name) {
  return api.get('/pornhub/external/search', { params: { name } })
}
export async function pornhubExternalSeedActor(name) {
  return api.post('/pornhub/external/seed-actor', { name })
}
export async function pornhubExternalSeedAll(limit = 200) {
  return api.post('/pornhub/external/seed-all', null, { params: { limit } })
}
export async function pornhubBackfillUrls() {
  return api.post('/pornhub/actors/backfill-urls')
}
export async function pornhubSeedFromExternal() {
  return api.post('/pornhub/actors/seed-from-external')
}

// ===== 内容去重 =====
export async function pornhubDedupStatus() {
  return api.get('/pornhub/dedup/status')
}
export async function pornhubDedupScan() {
  return api.post('/pornhub/dedup/scan')
}
export async function pornhubDedupApply() {
  return api.post('/pornhub/dedup/apply')
}

// ===== GraphQL 视频详情 =====
export async function pornhubGraphqlVideo(viewkey) {
  return api.get(`/pornhub/videos/graphql/${viewkey}`)
}
export async function pornhubVideoSearch(params = {}) {
  return api.get('/pornhub/videos/search', { params })
}
export async function pornhubVideoDownload(viewkey, quality = 'auto') {
  return api.post(`/pornhub/videos/download/${viewkey}`, { quality })
}

// ===== 榜单（HotMap）=====
// 对应 views/pornhub/HotMap.vue：按播放量增速的矩形树图 + 排行明细。

/** 榜单数据：mode=rising|gems|celebs，gender=female|male，window=1d|7d|30d */
export async function getHotmapBoard(params = {}, { signal } = {}) {
  return api.get('/pornhub/hotmap/board', { params, signal })
}

/** 快照概览：有哪几天、各多少条、最近一次抓取结果 */
export async function getHotmapStatus() {
  return api.get('/pornhub/hotmap/status')
}

/** 后台抓一轮榜单（6 路并发 + 限速；limit=200 约 3~6 分钟）
 *
 * `silent`：409（已有一轮在跑）由页面自己提示一次 —— 否则全局拦截器先弹一条、
 * 页面 catch 里再弹一条，连点三次就是六条一模一样的红条。
 */
export async function refreshHotmap(params = {}) {
  return api.post('/pornhub/hotmap/refresh', null, { params, silent: true })
}

/** 停止当前这一轮抓取（协作式：已抓到的部分会提交入库） */
export async function cancelHotmap() {
  return api.post('/pornhub/hotmap/cancel')
}

/** 单演员播放量历史（抽屉走势） */
export async function getPornhubHotmapPerformer(slug) {
  return api.get(`/pornhub/hotmap/performer/${encodeURIComponent(slug)}`)
}

/** 导入外部快照（兼容 hotmap.cam/data.json 行格式） */
export async function importHotmapRows(payload) {
  return api.post('/pornhub/hotmap/import', payload, { timeout: 180000 })
}

// ===== 演员主页 URL 整改 =====
/** 批量规范化演员 profile_url（dry_run 只出方案） */
export async function verifyPornhubActorUrls(params = {}) {
  return api.post('/pornhub/actors/verify-urls', null, { params })
}

// ===== 影片批量改字段（2026-12-01）=====
/** 把选中影片的同一字段统一改成同一个值（field 走后端白名单） */
export async function batchUpdatePornhubMovies(payload) {
  return api.patch('/pornhub/movies/batch-update', payload)
}
