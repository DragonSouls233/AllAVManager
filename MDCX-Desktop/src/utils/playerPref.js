// 默认播放器偏好：决定桌面端「播放」入口走哪条链路
//  - web：网页播放器（Artplayer + hls.js，与 Web 端一致，支持拖动/最小化/全屏）
//  - mpv：本地独立 mpv 原生窗口（HEVC/10bit 硬解、零转码）
// 偏好存 localStorage，设置页可切换；mpv 不可用（非桌面端 / 无模块）时自动回退 web。
const KEY = 'mdcx_default_player'

export const PLAYER_WEB = 'web'
export const PLAYER_MPV = 'mpv'

export function getDefaultPlayer() {
  try {
    return localStorage.getItem(KEY) === PLAYER_MPV ? PLAYER_MPV : PLAYER_WEB
  } catch {
    return PLAYER_WEB
  }
}

export function setDefaultPlayer(mode) {
  const v = mode === PLAYER_MPV ? PLAYER_MPV : PLAYER_WEB
  try {
    localStorage.setItem(KEY, v)
  } catch {
    /* 隐私模式等场景写入失败不影响本次会话 */
  }
  return v
}

/**
 * 统一播放入口：按默认播放器偏好返回路由位置（给 router.push 用）。
 * @param {string} module 模块名（jav/uncensored/chinese/...）
 * @param {number|string} id 影片 id
 * @param {object} extra 额外 query（如 { start: 120 } 续播秒数）
 */
export function buildPlayLocation(module, id, extra = {}) {
  const mod = module || ''
  const canMpv = !!mod && typeof window !== 'undefined' && !!window.electronAPI?.mpvStart
  if (getDefaultPlayer() === PLAYER_MPV && canMpv) {
    const query = {}
    if (extra.start !== undefined && extra.start !== null && extra.start !== '') {
      query.start = extra.start
    }
    return { path: `/mpv/${mod}/${id}`, query }
  }
  const query = { ...extra }
  if (mod) query.module = mod
  return { path: `/play/${id}`, query }
}
