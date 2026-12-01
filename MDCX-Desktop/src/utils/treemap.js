/**
 * 平方化矩形树图布局（Squarified Treemap）
 * ========================================
 * 出处：Bruls, Huizing & van Wijk, "Squarifying Treemaps" (2000)。
 *
 * 为什么自己写而不用 echarts：本项目前端零图表依赖（package.json 里没有
 * echarts/d3），为一张榜单图引一整套图表库不划算；树图本身只有 60 行。
 *
 * 用法：
 *   const tiles = squarify(
 *     items.map(it => ({ ...it, value: it.growth_pct })),   // value 必须 > 0
 *     960, 540,
 *   )
 *   // -> [{ item, x, y, w, h }, ...]  单位与传入的宽高一致（可直接当 px 用）
 *
 * 约定：
 *   - value <= 0 的条目会被丢弃（树图面积不能表达负值）；
 *   - 返回顺序 = 面积从大到小，方便前端按序渲染（大块先画，文字更好压）；
 *   - 浮点误差可能导致缝隙，渲染时给每块 +1px 冗余即可盖住。
 */

/** 一行里「最差长宽比」——越小越接近正方形 */
function worstRatio(areas, side) {
  const sum = areas.reduce((a, b) => a + b, 0)
  if (sum <= 0 || side <= 0) return Infinity
  let max = areas[0]
  let min = areas[0]
  for (const a of areas) {
    if (a > max) max = a
    if (a < min) min = a
  }
  const s2 = side * side
  const sum2 = sum * sum
  return Math.max((s2 * max) / sum2, sum2 / (s2 * min))
}

/** 把当前这一行铺进 rect 的一条边，写进 out，并收缩 rect */
function layoutRow(row, rect, out) {
  const area = row.reduce((a, n) => a + n.area, 0)
  if (area <= 0) return
  if (rect.w >= rect.h) {
    // 竖条：宽度 = 面积 / 高度
    const colW = Math.min(rect.w, area / rect.h)
    let y = rect.y
    for (const n of row) {
      const h = colW > 0 ? n.area / colW : 0
      out.push({ item: n.item, x: rect.x, y, w: colW, h })
      y += h
    }
    rect.x += colW
    rect.w -= colW
  } else {
    // 横条：高度 = 面积 / 宽度
    const rowH = Math.min(rect.h, area / rect.w)
    let x = rect.x
    for (const n of row) {
      const w = rowH > 0 ? n.area / rowH : 0
      out.push({ item: n.item, x, y: rect.y, w, h: rowH })
      x += w
    }
    rect.y += rowH
    rect.h -= rowH
  }
}

/**
 * @param {Array<{value:number}>} items 每项至少带 value
 * @param {number} width  容器宽（px）
 * @param {number} height 容器高（px）
 * @param {{x?:number,y?:number}} [origin] 原点偏移
 * @returns {Array<{item:object,x:number,y:number,w:number,h:number}>}
 */
export function squarify(items, width, height, origin = {}) {
  const w = Number(width) || 0
  const h = Number(height) || 0
  const list = (items || [])
    .map((item) => ({ item, value: Number(item?.value) || 0 }))
    .filter((n) => n.value > 0)
  if (!list.length || w <= 0 || h <= 0) return []

  const total = list.reduce((s, n) => s + n.value, 0)
  if (total <= 0) return []

  const scale = (w * h) / total
  list.forEach((n) => { n.area = n.value * scale })
  list.sort((a, b) => b.area - a.area)

  const rect = { x: origin.x || 0, y: origin.y || 0, w, h }
  const out = []
  const queue = list.slice()
  let row = []
  let rowArea = 0

  while (queue.length) {
    const side = Math.min(rect.w, rect.h)
    if (side <= 0) break
    const next = queue[0]

    if (!row.length) {
      row.push(next)
      rowArea = next.area
      queue.shift()
      continue
    }

    const withNext = worstRatio([...row.map((n) => n.area), next.area], side)
    const without = worstRatio(row.map((n) => n.area), side)

    if (withNext <= without) {
      row.push(next)
      rowArea += next.area
      queue.shift()
    } else {
      layoutRow(row, rect, out)
      row = []
      rowArea = 0
    }
  }
  if (row.length) layoutRow(row, rect, out)
  return out
}

/**
 * 增速百分位 → 颜色。0 = 红（跑输同档），1 = 亮绿（跑赢同档）。
 * 与 hotmap 的观感对齐：饱和度高、整体偏暗，白字能压住。
 */
export function growthColor(percentile) {
  const p = Math.max(0, Math.min(1, Number(percentile) || 0))
  const hue = 4 + p * 128          // 4°红 → 132°绿
  const sat = 58 + p * 10
  const light = 33 + p * 7
  return `hsl(${hue.toFixed(0)} ${sat.toFixed(0)}% ${light.toFixed(0)}%)`
}
