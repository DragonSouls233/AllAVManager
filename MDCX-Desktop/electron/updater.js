import { app } from 'electron'
import { existsSync } from 'fs'
import { join } from 'path'
import { createRequire } from 'module'
import { writeLog } from './logger.js'

// ESM 中加载 CommonJS 模块（electron-updater 是 CommonJS）
const require = createRequire(import.meta.url)

let autoUpdater = null

// 仅「已打包 + 存在 app-update.yml」时启用：
// 开发模式、dir/portable 产物不会生成 app-update.yml，直接调用 electron-updater
// 每次启动/检查都会抛 ENOENT 噪声日志，这里提前短路。
function resolveUpdater() {
  if (!app.isPackaged) return null
  const configPath = join(process.resourcesPath, 'app-update.yml')
  if (!existsSync(configPath)) {
    writeLog('app-update.yml not found (portable build), auto-update disabled')
    return null
  }
  try {
    return require('electron-updater').autoUpdater
  } catch (e) {
    writeLog('electron-updater not installed, auto-update disabled')
    return null
  }
}

export function getAutoUpdater() {
  return autoUpdater
}

export function setupAutoUpdater({ getWindow, autoCheck }) {
  autoUpdater = resolveUpdater()
  if (!autoUpdater) return

  autoUpdater.autoDownload = false
  autoUpdater.autoInstallOnAppQuit = true

  const sendUpdaterEvent = (type, payload = {}) => {
    const win = getWindow()
    if (win && !win.isDestroyed()) win.webContents.send('updater-event', { type, ...payload })
  }

  autoUpdater.on('checking-for-update', () => sendUpdaterEvent('checking'))
  autoUpdater.on('update-available', (info) => sendUpdaterEvent('available', { version: info.version, releaseNotes: info.releaseNotes }))
  autoUpdater.on('update-not-available', () => sendUpdaterEvent('not-available'))
  autoUpdater.on('download-progress', (progress) => sendUpdaterEvent('progress', { percent: progress.percent, transferred: progress.transferred, total: progress.total }))
  autoUpdater.on('update-downloaded', (info) => sendUpdaterEvent('downloaded', { version: info.version }))
  autoUpdater.on('error', (err) => sendUpdaterEvent('error', { message: err?.message || String(err) }))

  if (!autoCheck) return
  // 启动后 30 秒检查一次更新
  setTimeout(() => {
    autoUpdater.checkForUpdates().catch((e) => writeLog(`autoUpdater.checkForUpdates failed: ${e.message}`))
  }, 30_000)
}
