import { app } from 'electron'
import { existsSync, readFileSync, writeFileSync } from 'fs'
import { join } from 'path'
import { writeLog } from './logger.js'

// ===== 桌面偏好持久化（userData/desktop-prefs.json）=====
export const PREFS_FILE = () => join(app.getPath('userData'), 'desktop-prefs.json')

export const DEFAULT_PREFS = {
  // 系统托盘
  enable_tray: true,
  minimize_to_tray: true,        // 关闭窗口时最小化到托盘
  close_to_tray: true,           // 点击关闭按钮时最小化到托盘（vs 直接退出）
  // 全局快捷键（空字符串表示禁用）
  shortcut_show_hide: 'CommandOrControl+Shift+M',  // 显示/隐藏主窗口
  shortcut_play_pause: 'CommandOrControl+Shift+P', // 播放/暂停 mpv
  shortcut_screenshot: 'CommandOrControl+Shift+S', // mpv 截图
  // 自动更新
  auto_update: true,
  // 启动行为
  start_minimized: false,
  // 主题（与前端 localStorage mdcx_theme 同步）
  theme: 'system'                // light / dark / system
}

export function loadPrefs() {
  try {
    if (!existsSync(PREFS_FILE())) return { ...DEFAULT_PREFS }
    const data = JSON.parse(readFileSync(PREFS_FILE(), 'utf8'))
    return { ...DEFAULT_PREFS, ...data }
  } catch (e) {
    writeLog(`loadPrefs failed: ${e.message}`)
    return { ...DEFAULT_PREFS }
  }
}

export function savePrefs(prefs) {
  try {
    writeFileSync(PREFS_FILE(), JSON.stringify(prefs, null, 2), 'utf8')
  } catch (e) {
    writeLog(`savePrefs failed: ${e.message}`)
  }
}
