import { app } from 'electron'
import { appendFileSync, mkdirSync } from 'fs'
import { join } from 'path'

// ===== 日志（主进程统一写 userData/logs/desktop.log）=====
export function writeLog(message) {
  try {
    const logDir = join(app.getPath('userData'), 'logs')
    mkdirSync(logDir, { recursive: true })
    appendFileSync(join(logDir, 'desktop.log'), `[${new Date().toISOString()}] ${message}\n`, 'utf8')
  } catch (error) {
    console.error(error)
  }
}

// 加载失败兜底页（不依赖渲染层资源，直接 data URL 注入）
export function createErrorHtml(title, detail) {
  return `<!doctype html><html><head><meta charset="utf-8"><title>${title}</title><style>body{margin:0;background:#111827;color:#e5e7eb;font-family:Arial,"Microsoft YaHei",sans-serif;display:flex;align-items:center;justify-content:center;height:100vh}.box{max-width:760px;padding:32px;background:#1f2937;border-radius:16px;box-shadow:0 20px 60px rgba(0,0,0,.35)}h1{margin:0 0 16px;color:#60a5fa}pre{white-space:pre-wrap;color:#fca5a5;background:#111827;padding:16px;border-radius:8px}</style></head><body><div class="box"><h1>${title}</h1><p>MDCX Desktop start failed.</p><pre>${detail}</pre></div></body></html>`
}
