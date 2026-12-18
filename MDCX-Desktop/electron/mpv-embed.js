/**
 * mpv 独立原生窗口播放器（Electron 主进程侧）
 *
 * 方案 B（2026-12-17，参考 JavBoss）：mpv 自己开一个原生窗口，画面 + OSC 控制条
 * 全部由 mpv 与 Windows 原生管理，拖动/最小化/最大化/全屏 100% 可靠。
 * Electron 侧只保留一条 JSON IPC 控制通道（进度上报、暂停/跳转、退出回主窗口）。
 *
 * ⚠️ 不再使用旧架构的 `--wid` 嵌入：旧版把画面绘进 Electron 宿主窗口 HWND，
 *    再盖一个透明置顶 OSD 窗，三窗口叠加导致「有声音没画面 / 无法拖动 / 无法最小化」。
 *    独立窗口模式从根上消除——Windows 原生管窗口，mpv 原生管画面。
 *
 * 链路：
 *   mpv 独立原生窗口（画面 + 原生 OSC）
 *        └──(JSON IPC over \\.\pipe\)──► Electron 主进程 ──(mpv-state)──► 主窗口（进度上报）
 */
import { spawn } from 'child_process'
import net from 'net'
import fs from 'fs'
import path from 'path'
import { app } from 'electron'

/** 当前 mpv 子进程 */
let mpvProc = null
/** 与 mpv 的 JSON IPC 命名管道连接 */
let ipcSocket = null
/** 收到的 mpv 日志尾部（用于诊断硬解是否生效） */
let logTail = []
/** mpv 进程退出回调（主进程注入，用于回主窗口） */
let exitHandler = null

const OBSERVED = ['time-pos', 'pause', 'duration', 'volume', 'mute', 'path', 'speed', 'hwdec-current']

const state = {
  running: false,
  loaded: false,
  pause: true,
  timePos: 0,
  duration: 0,
  volume: 100,
  mute: false,
  speed: 1,
  path: '',
  hwdec: '',
  error: ''
}

/**
 * 定位 mpv.exe：
 *   1) 打包后 resources/vendor/mpv/mpv.exe
 *   2) 开发期 <project>/vendor/mpv/mpv.exe
 *   3) 用户在设置里指定的路径
 *   4) 系统常见安装位置 / PATH
 */
export function findMpvPath(customPath) {
  const candidates = []

  if (customPath) candidates.push(customPath)

  // 打包后（extraResources 会把 vendor 放到 resources/ 下）
  try {
    candidates.push(path.join(process.resourcesPath || '', 'vendor', 'mpv', 'mpv.exe'))
  } catch {
    /* resourcesPath 在某些场景不可用 */
  }
  // 开发期
  candidates.push(path.join(app.getAppPath(), 'vendor', 'mpv', 'mpv.exe'))
  // Windows 常见安装位置
  candidates.push(
    'C:\\Program Files\\mpv\\mpv.exe',
    'C:\\Program Files (x86)\\mpv\\mpv.exe',
    path.join(app.getPath('home'), 'scoop', 'apps', 'mpv', 'current', 'mpv.exe')
  )

  for (const p of candidates) {
    try {
      if (p && fs.existsSync(p)) return p
    } catch {
      /* 路径非法，跳过 */
    }
  }
  return null
}

function pushLog(line) {
  const text = String(line).trim()
  if (!text) return
  logTail.push(text)
  if (logTail.length > 200) logTail.shift()
}

/** 注册 mpv 进程退出回调（由主进程注入） */
export function setExitHandler(fn) {
  exitHandler = typeof fn === 'function' ? fn : null
}

function broadcast() {
  const payload = { ...state }
  // 主窗口经 global.__mpvMainReceiver 接收 mpv-state，做续播/进度上报
  const main = global.__mpvMainReceiver
  if (main && !main.isDestroyed()) main.webContents.send('mpv-state', payload)
}

function sendCommand(args) {
  if (!ipcSocket || ipcSocket.destroyed) return false
  try {
    ipcSocket.write(JSON.stringify({ command: args }) + '\n')
    return true
  } catch {
    return false
  }
}

function onIpcLine(line) {
  try {
    const msg = JSON.parse(line)
    if (msg.event === 'property-change' && msg.name) {
      switch (msg.name) {
        case 'time-pos': state.timePos = msg.data || 0; break
        case 'pause': state.pause = !!msg.data; break
        case 'duration': state.duration = msg.data || 0; break
        case 'volume': state.volume = msg.data ?? 100; break
        case 'mute': state.mute = !!msg.data; break
        case 'speed': state.speed = msg.data || 1; break
      case 'path': state.path = msg.data || ''; break
      case 'hwdec-current':
        // 实际生效的硬解方式（'no' 表示退回软件解码）
        state.hwdec = msg.data && msg.data !== 'no' ? msg.data : ''
        break
      default: break
      }
      broadcast()
    } else if (msg.event === 'file-loaded') {
      state.loaded = true
      broadcast()
    } else if (msg.event === 'end-file') {
      state.loaded = false
      broadcast()
    }
  } catch {
    /* 非 JSON 行忽略 */
  }
}

function connectIpc(pipePath, attempt = 0) {
  const sock = net.connect(pipePath)
  ipcSocket = sock

  let buf = ''
  sock.on('connect', () => {
    // 订阅需要回传的属性，之后 mpv 会主动推 property-change
    OBSERVED.forEach((name, i) => {
      sendCommand(['observe_property', i + 1, name])
    })
  })

  sock.on('data', (chunk) => {
    buf += chunk.toString('utf8')
    let idx
    while ((idx = buf.indexOf('\n')) >= 0) {
      onIpcLine(buf.slice(0, idx))
      buf = buf.slice(idx + 1)
    }
  })

  sock.on('error', () => { /* 管道未就绪，等 close 后重试 */ })
  sock.on('close', () => {
    ipcSocket = null
    // mpv 还在跑但管道尚未就绪 → 退避重试（最多 ~5s）
    if (attempt < 12 && mpvProc && !mpvProc.killed) {
      setTimeout(() => connectIpc(pipePath, attempt + 1), 400)
    }
  })
}

/**
 * 启动 mpv 独立原生窗口。
 * ⚠️ 不传 --wid / --no-border / --window-dragging —— 让 mpv 自己开原生窗口，
 *    用自带 OSC 控制条（--osc=yes），拖动/最小化/最大化/全屏由 Windows 原生处理。
 * @param {object} opts { url, start, mpvPath, subFile, title }
 */
export function startMpv(opts = {}) {
  stopMpv()

  const mpvPath = findMpvPath(opts.mpvPath)
  if (!mpvPath) {
    state.error = '未找到 mpv.exe：请安装 mpv，或在设置里指定 mpv 路径'
    state.running = false
    broadcast()
    return { ok: false, error: state.error }
  }

  const pipePath = `\\\\.\\pipe\\mdcx-mpv-${process.pid}`
  state.error = ''
  state.hwdec = ''
  logTail = []

  const args = [
    opts.url,
    '--force-window=yes',
    '--idle=yes',
    '--keep-open=always',
    `--input-ipc-server=${pipePath}`,
    '--hwdec=auto-safe',
    '--vo=gpu',
    '--gpu-api=d3d11',
    '--osc=yes',
    '--sub-auto=all',
    '--audio-file-auto=all',
    `--title=${opts.title || 'MDCX 播放器'}`,
    '--no-config'
  ]
  if (opts.start && opts.start > 0) args.push(`--start=${opts.start}`)
  if (opts.subFile) args.push(`--sub-file=${opts.subFile}`)

  mpvProc = spawn(mpvPath, args, { windowsHide: false })

  mpvProc.stdout?.on('data', (d) => pushLog(d.toString()))
  mpvProc.stderr?.on('data', (d) => pushLog(d.toString()))
  mpvProc.on('error', (e) => {
    state.error = `mpv 启动失败: ${e.message}`
    state.running = false
    broadcast()
  })
  mpvProc.on('exit', () => {
    state.running = false
    state.loaded = false
    mpvProc = null
    broadcast()
    // mpv 窗口已关闭（自然结束 / 用户按 q / 点 X）→ 通知主进程回主窗口
    if (exitHandler) {
      try { exitHandler() } catch { /* 忽略 */ }
    }
  })

  // mpv 要先起来才会监听管道，稍等再连
  setTimeout(() => connectIpc(pipePath), 600)

  state.running = true
  broadcast()
  return { ok: true, mpvPath, mode: 'standalone' }
}

export function commandMpv(args) {
  return sendCommand(args)
}

export function setProperty(name, value) {
  return sendCommand(['set_property', name, value])
}

export function stopMpv() {
  try {
    if (ipcSocket && !ipcSocket.destroyed) {
      ipcSocket.write(JSON.stringify({ command: ['quit'] }) + '\n')
      ipcSocket.end()
    }
  } catch {
    /* 忽略 */
  }
  ipcSocket = null

  if (mpvProc && !mpvProc.killed) {
    try { mpvProc.kill() } catch { /* 忽略 */ }
  }
  mpvProc = null
  state.running = false
  state.loaded = false
}

export function getMpvState() {
  return { ...state }
}

export function getMpvLog() {
  return logTail.slice(-60)
}
