import { app, screen } from 'electron'
import { existsSync, readFileSync, writeFileSync } from 'fs'
import { join } from 'path'
import { writeLog } from './logger.js'

// ===== 主窗口位置/尺寸记忆（userData/window-state.json）=====
const STATE_FILE = () => join(app.getPath('userData'), 'window-state.json')

// 与 createWindow 的 minWidth / minHeight 保持一致
const MIN_W = 1024
const MIN_H = 700
const DEFAULT_W = 1400
const DEFAULT_H = 900

// 校验保存的位置是否仍落在某个显示器的可见区域内（外接屏拔掉/分辨率变化后不把窗口丢到屏幕外）
function isVisibleOnSomeDisplay(bounds) {
  try {
    return screen.getAllDisplays().some((d) => {
      const a = d.workArea
      const overlapX = Math.min(bounds.x + bounds.width, a.x + a.width) - Math.max(bounds.x, a.x)
      const overlapY = Math.min(bounds.y + bounds.height, a.y + a.height) - Math.max(bounds.y, a.y)
      // 至少露出一条可抓取的标题栏区域
      return overlapX >= 120 && overlapY >= 80
    })
  } catch {
    return false
  }
}

export function loadWindowState() {
  const fallback = { width: DEFAULT_W, height: DEFAULT_H, isMaximized: false }
  try {
    if (!existsSync(STATE_FILE())) return fallback
    const raw = JSON.parse(readFileSync(STATE_FILE(), 'utf8'))
    const width = Math.max(MIN_W, Number(raw.width) || DEFAULT_W)
    const height = Math.max(MIN_H, Number(raw.height) || DEFAULT_H)
    const state = { width, height, isMaximized: !!raw.isMaximized }
    if (Number.isFinite(raw.x) && Number.isFinite(raw.y) && isVisibleOnSomeDisplay({ x: raw.x, y: raw.y, width, height })) {
      state.x = raw.x
      state.y = raw.y
    }
    return state
  } catch (e) {
    writeLog(`loadWindowState failed: ${e.message}`)
    return fallback
  }
}

export function saveWindowState(win) {
  try {
    if (!win || win.isDestroyed()) return
    const isMaximized = win.isMaximized()
    // 最大化/全屏时记录还原尺寸，避免下次把最大化尺寸当成普通尺寸恢复
    const bounds = isMaximized || win.isFullScreen() ? win.getNormalBounds() : win.getBounds()
    writeFileSync(STATE_FILE(), JSON.stringify({ ...bounds, isMaximized }, null, 2), 'utf8')
  } catch (e) {
    writeLog(`saveWindowState failed: ${e.message}`)
  }
}

// 拖动/缩放期间节流落盘，关闭时立即落盘
export function trackWindowState(win) {
  let timer = null
  const schedule = () => {
    clearTimeout(timer)
    timer = setTimeout(() => saveWindowState(win), 400)
  }
  win.on('resize', schedule)
  win.on('move', schedule)
  win.on('maximize', schedule)
  win.on('unmaximize', schedule)
  win.on('close', () => {
    clearTimeout(timer)
    saveWindowState(win)
  })
}
