/**
 * LTX 预览图切图算法（2026-12-02 逆向站点前端 ShotGallery）。
 *
 * 站点 shot 字段不是单张截图，而是一张「精灵图 / 雪碧图」：顶部约 88px
 * 是标题带，下面是 2 列 N 行的预览帧拼接大图。前端加载原图后按下列常量
 * 切成格子，用 CSS transform 定位每一帧（IPX-811 实测 40 帧）。
 *
 * 常量来自站点内联 JS：Ck=1200, wk=88, Tk=2, Ek=1.5, Dk=1, Ok=3,
 * kk=2.5, Ak=16/9, jk=2。
 */
const Ck = 1200
const wk = 88
const Tk = 2
const Ek = 1.5
const Dk = 1
const Ok = 3
const kk = 2.5
const Ak = 16 / 9
const jk = 2

/**
 * 计算精灵图的切帧参数。
 * @returns {{tiles: Array, cols: number, rows: number}|null} 无法切图时返回 null（当单图显示）
 */
export function sliceShotSheet(width, height) {
  if (!width || !height || width < 320 || height < 200) return null
  const n = width / Ck
  const r = Math.round(wk * n) // 顶部标题带高度
  const i = height - r // 可用于预览帧的高度
  if (i < 100) return null

  const a = width / jk // 每列宽度
  const o = (width - Tk * n) / jk / Ak + Ek * n // 估算单帧高度
  const s = Math.max(1, Math.round(i / o)) // 行数
  if (s < 2 && i / width < 0.7) return null

  const c = i / s // 单行实际高度
  const l = Dk * n // 左侧留白
  const u = Ok * n // 列间距
  const d = kk * n // 上下留白
  const f = a - l - u // 单帧宽
  const p = c - d * 2 // 单帧高
  if (f <= 20 || p <= 20) return null

  const m = f / width
  const h = p / height
  const g = f / p
  const tiles = []
  for (let row = 0; row < s; row++) {
    const y = (r + row * c + d) / height
    for (let col = 0; col < jk; col++) {
      const x = col === 0 ? l : l + a + u
      tiles.push({ index: tiles.length, x: x / width, y, w: m, h, ar: g })
    }
  }
  return { tiles, cols: jk, rows: s }
}

/** 单帧图片样式：配合外层 overflow:hidden 的裁剪容器使用。 */
export function tileImageStyle(tile) {
  return {
    width: `${100 / tile.w}%`,
    height: 'auto',
    transform: `translate3d(${-(tile.x * 100)}%, ${-(tile.y * 100)}%, 0)`,
  }
}

/**
 * 从 shot URL 加载图片并按算法切帧（失败返回 null）。
 * 使用 Image 对象读 naturalWidth/Height，不依赖站点接口。
 */
export function loadShotTiles(url) {
  return new Promise((resolve) => {
    if (!url) return resolve(null)
    const img = new Image()
    img.referrerPolicy = 'no-referrer'
    img.onload = () => resolve(sliceShotSheet(img.naturalWidth, img.naturalHeight))
    img.onerror = () => resolve(null)
    img.src = url
  })
}
