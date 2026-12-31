import { api } from './index'

export async function getJavActors(params = {}) {
  return api.get('/jav/actors', { params })
}

export async function getJavActor(id) {
  return api.get(`/jav/actors/${id}`)
}

/** JAV 影片列表。第二个参数收 `{ signal }`，由 Query 层传入用于中止过期响应。 */
export async function getJavMovies(params = {}, { signal } = {}) {
  return api.get('/jav/movies', { params, signal })
}

/** 线上 LTX 库 vs 本地高清无码的缺失对比（服务端计算，按演员分组）。404 = 尚无快照。 */
export async function getLtxGap() {
  return api.get('/jav/ltx-gap')
}

/** 按本地同目录字幕文件重算 LTX 影片的 has_subtitle（补完字幕点一下即可）。 */
export async function rescanLtxLocalSubtitles(limit = 3000) {
  return api.post('/jav/ltx/subtitle-rescan', null, { params: { limit }, timeout: 600000 })
}

/** 完整镜像：演员列表（头像 + 线上数 / 本地有 / 缺失）。 */
export async function getLtxLibrary() {
  return api.get('/jav/ltx-library')
}

/** 某演员名下全部作品（含本地是否已拥有）。 */
export async function getLtxActor(name) {
  return api.get('/jav/ltx-library/actor', { params: { name } })
}

// ---------------- LTX 片单（2026-12-02，本地片单） ----------------
export const getLtxPlaylists = () => api.get('/jav/ltx-playlists')
export const createLtxPlaylist = (data) => api.post('/jav/ltx-playlists', data)
export const updateLtxPlaylist = (id, data) => api.put(`/jav/ltx-playlists/${id}`, data)
export const deleteLtxPlaylist = (id) => api.delete(`/jav/ltx-playlists/${id}`)
export const getLtxPlaylistItems = (id) => api.get(`/jav/ltx-playlists/${id}/items`)
export const addLtxPlaylistItem = (id, code) => api.post(`/jav/ltx-playlists/${id}/items`, { code })
export const removeLtxPlaylistItem = (id, code) =>
  api.delete(`/jav/ltx-playlists/${id}/items/${encodeURIComponent(code)}`)

/** 服务器端抓取线上 LTX 库并写入 ltx_archive（走内置代理，增量 upsert + 后台下载封面/头像）。
 *  实测服务端一次完整刷新约 40s（拉 2.5MB + upsert 近 3000 行 + 头像映射），
 *  默认 60s 太紧，一旦超时前端拿不到结果就不会刷新列表，页面会停留在旧数据。 */
export async function refreshLtxSnapshot() {
  return api.post('/jav/ltx-snapshot/refresh', null, { timeout: 180000 })
}

/** 同步状态：上次尝试/上次成功/距上次成功多久/失败原因（无数据也返回 200）。 */
export async function getLtxSnapshotStatus() {
  return api.get('/jav/ltx-snapshot/status')
}

/** LTX 同步凭证状态（不含凭证值）：是否配置/到期时间/剩余天数/生效来源。 */
export async function getLtxCredential() {
  return api.get('/jav/ltx-snapshot/credential')
}

/** 自助更新同步凭证：保存后立即生效（服务端热读，无需重启）。
 *  data: { cookie, verify=true, refresh=false }；refresh 会顺带跑一次完整同步，较慢。 */
export async function saveLtxCredential(data) {
  return api.post('/jav/ltx-snapshot/credential', data, { timeout: 240000 })
}

/** LTX 账号密码（自动登录自动化）：查询/保存/立即登录/清除，均不回显密码。 */
export async function getLtxAccount() {
  return api.get('/jav/ltx-snapshot/account')
}
export async function saveLtxAccount(data) {
  return api.post('/jav/ltx-snapshot/account', data, { timeout: 120000 })
}
export async function loginLtxAccount(data = {}) {
  return api.post('/jav/ltx-snapshot/account/login', data, { timeout: 120000 })
}
export async function deleteLtxAccount() {
  return api.delete('/jav/ltx-snapshot/account')
}

/** 2026-12-29 源站改版：真实下载链接须按需领取（每日限额）。 */
export const getLtxClaimStatus = () => api.get('/jav/ltx/claim-status')
export const claimLtxLinks = (data = {}) =>
  api.post('/jav/ltx/claim-links', data, { timeout: 180000 })
export const checkinLtxNow = () =>
  api.post('/jav/ltx-snapshot/checkin', null, { timeout: 120000 })
export const triggerLtxJavdbFill = (limit = 40) =>
  api.post('/jav/ltx-javdb-fill', { limit }, { timeout: 30000 })

export async function getJavMovie(id) {
  return api.get(`/jav/movies/${id}`)
}

export async function scrapeJavMovie(id, force = false) {
  return api.post(`/jav/movies/${id}/scrape`, null, { params: { force }, timeout: 180000 })
}

// 特殊刮削：按番号 + 指定 JAVDB/JAVBUS 链接强制重刮（先清理旧数据再重新刮削）
export async function forceScrapeJavMovie(data = {}) {
  return api.post('/jav/movies/force-scrape', data, { timeout: 180000 })
}

export async function updateJavMovie(id, data) {
  return api.patch(`/jav/movies/${id}`, data)
}

export async function reloadJavMovieNfo(id) {
  return api.post(`/jav/movies/${id}/reload-nfo`)
}

export async function scrapeAllPendingJav() {
  return api.post('/jav/movies/scrape-all-pending')
}

// 缺图电影批量补刮（完整重刮 + 兑底，后台执行）
export async function scrapeMediaRefill(data = {}) {
  return api.post('/movies/scrape-media-refill', data)
}

// 单部影片重新下载图片（封面/背景图/缩略图），后台异步执行
export async function refillMovieImages(movieId, force = false) {
  return api.post(`/movies/${movieId}/refill-images`, null, { params: { force } })
}

// 单部影片从视频截取一帧生成 poster.jpg
export async function generateMoviePoster(movieId, overwrite = false) {
  return api.post(`/movies/${movieId}/generate-poster`, null, { params: { overwrite } })
}

export async function importJavNfo(params = {}) {
  return api.post('/jav/movies/import-nfo', null, { params })
}

// ===== 演员合并 =====

export async function mergeJavActors(data) {
  return api.post('/jav/actors/merge', data)
}

export async function searchSimilarActors(name) {
  return api.get('/jav/actors/similar', { params: { name } })
}

export async function getMergeCandidates(actorId) {
  return api.get(`/jav/actors/${actorId}/merge-candidates`)
}

// ===== 播放 =====

export async function getJavPlayInfo(movieId) {
  return api.get(`/jav/movies/${movieId}/play`)
}

export async function getJavPlayUrl(movieId, protocol = 'http') {
  return api.get(`/jav/movies/${movieId}/play/external`, { params: { protocol } })
}

export async function getRelatedMovies(movieId) {
  return api.get(`/jav/movies/${movieId}/related`)
}

export async function getMovieActors(movieId) {
  return api.get(`/jav/movies/${movieId}/actors`)
}

// ===== 演员作品/时间线/标签/头像 =====

export async function getJavActorMovies(id, params = {}) {
  return api.get(`/jav/actors/${id}/movies`, { params })
}

export async function getJavActorTimeline(id) {
  return api.get(`/jav/actors/${id}/timeline`)
}

export async function getJavActorTags(id) {
  return api.get(`/jav/actors/${id}/tags`)
}

/** 同台演员（按共同出演作品数降序）。关联表为空时后端返回空 items。 */
export async function getJavActorCostars(id, params = {}) {
  return api.get(`/jav/actors/${id}/costars`, { params })
}

export async function uploadJavActorAvatar(id, file) {
  const formData = new FormData()
  formData.append('file', file)
  return api.post(`/jav/actors/${id}/avatar`, formData, {
    headers: { 'Content-Type': 'multipart/form-data' }
  })
}

export async function getJavActorAvatarUrl(id) {
  return api.get(`/jav/actors/${id}/avatar/file`)
}

// ===== 番号提取测试 =====

export async function testCodeExtract(filename) {
  return api.post('/jav/code-extract-test', { filename })
}

// ===== 文件夹归属检测 / 回填 =====

export async function getJavFolderCheck(params = {}) {
  return api.get('/jav/folder-check', { params })
}

export async function fillJavFolderCheck(data = {}) {
  return api.post('/jav/folder-check/fill', data)
}

// ===== 缺口体检 + 一键补全 =====
// 2026-10-06：原「封面问题修复」「补全 NFO 缓存」两个页面已删除，能力并入此处。
//   · 封面损坏检测 → gaps 体检现在会验图片能否解码，不再只看文件在不在
//   · 离线拷本地图   → fillJavGaps 的 local_first（默认开）
// 因此 /jav/covers/* 与 /jav/scrape/refill-nfo-cache 的前端封装已移除，
// 后端端点保留（供脚本/历史链接使用）。

// 缺口体检（只读）：返回各类缺口数量 + 明细
export async function getJavGaps(params = {}) {
  return api.get('/jav/gaps/audit', { params, timeout: 300000 })
}

// 一键补全（后台执行）
export async function fillJavGaps(data = {}) {
  return api.post('/jav/gaps/fill', data, { timeout: 60000 })
}

// 补全进度
export async function getJavGapFillStatus() {
  return api.get('/jav/gaps/fill/status')
}

// 中止批量补全：当前这部跑完即停，不再启动下一部
export async function cancelJavGapFill() {
  return api.post('/jav/gaps/fill/cancel')
}

// 刮削源序（后端 canon 是唯一真相源，前端不再硬编码源名列表）
// 🔴 不要写 r.data：api/index.js 拦截器已 `response => response.data`，
//    返回值就是后端返回体，再取 .data 会变 undefined。
export async function getSourceOrder(code = 'ABC-123') {
  return api.get('/source-order', { params: { code } })
}

// ===== JavDB App TOP250（需登录；对照本地 jav 库）=====
export async function loginJavdbTop250(username, password) {
  return api.post('/jav/top250/login', { username, password })
}

export async function getJavTop250(params = {}) {
  return api.get('/jav/top250', { params })
}

/**
 * 🔴 2026-10-20 新增：4 个模块（JAV有码/无码/欧美/FC2）的 TOP250 收录体检总览。
 * 单个分区失败不影响其余分区（该分区 status=error）。
 */
export async function getJavTop250Overview(params = {}) {
  return api.get('/jav/top250/overview', { params })
}
