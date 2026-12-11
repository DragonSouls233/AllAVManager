export const getServerBaseUrl = () => {
  // Electron 桌面端:页面经 loadFile(file://) 加载,window.location.origin 是 file:// 而非后端地址,
  // 若仍用 origin 拼 URL 会得到 file:///api/v1/... → 封面/头像/媒体全部裂图。
  // 桌面端必须回退到 localStorage serverUrl(App.vue 启动时 detectBackend 自动探测写入,登录页/设置页也可手动设置)。
  const isElectron = typeof window !== 'undefined' && window.electronAPI?.isElectron
  if (isElectron) {
    const url = localStorage.getItem('serverUrl')
    return url ? url.replace(/\/$/, '') : ''
  }
  // Web 部署:媒体资源(封面/头像/文件代理)始终由托管当前页面的同一后端提供，
  // 因此固定使用页面真实来源(window.location.origin)，
  // 不受 localStorage 中 serverUrl 旧配置影响——
  // 否则一旦 serverUrl 被填成内网/旧地址，浏览器会从连不通的 host 取图→全部裂图。
  // API 请求仍由 src/api/index.js 单独读取 serverUrl 以支持跨域后端。
  return window.location.origin || ''
}

export const defaultAvatar = (name = '') => {
  const text = encodeURIComponent((name || '?').slice(0, 1).toUpperCase())
  return `data:image/svg+xml;charset=utf-8,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120' viewBox='0 0 120 120'%3E%3Crect width='120' height='120' rx='60' fill='%235468d4'/%3E%3Ctext x='60' y='70' text-anchor='middle' font-size='48' font-family='Arial' fill='white'%3E${text}%3C/text%3E%3C/svg%3E`
}

export const defaultCover = (code = '') => {
  const text = encodeURIComponent(code || 'MDCX')
  return `data:image/svg+xml;charset=utf-8,%3Csvg xmlns='http://www.w3.org/2000/svg' width='320' height='450' viewBox='0 0 320 450'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop stop-color='%23111827'/%3E%3Cstop offset='1' stop-color='%23374151'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='320' height='450' fill='url(%23g)'/%3E%3Ctext x='160' y='215' text-anchor='middle' font-size='28' font-family='Arial' font-weight='700' fill='%23ffffff'%3EMDCX%3C/text%3E%3Ctext x='160' y='255' text-anchor='middle' font-size='18' font-family='Arial' fill='%239ca3af'%3E${text}%3C/text%3E%3C/svg%3E`
}

export const getActorAvatarUrl = (actor, module) => {
  if (!actor?.id) {
    return defaultAvatar(actor?.name)
  }
  // 模块感知：优先用 actor.module_type（详情端点已返回）或显式传入的 module，
  // 与后端 get_module_actor_avatar_file（读取 DATA/avatars/{module}/actor_{id}.jpg）严格对应。
  // 这是修复"跨模块头像串图/裂图"的关键——6 个模块 actors 表 id 各自自增，
  // 必须按模块隔离读取，绝不能回退到默认 jav 端点去读别的模块文件。
  const mod = module || actor.module_type
  if (mod) {
    return `${getServerBaseUrl()}/api/v1/modules/${mod}/actors/${actor.id}/avatar/file`
  }
  if (actor.avatar_url) {
    if (/^https?:\/\//i.test(actor.avatar_url)) return actor.avatar_url
    return getFileProxyUrl(actor.avatar_url)
  }
  return `${getServerBaseUrl()}/api/v1/actors/${actor.id}/avatar/file`
}

/**
 * 按 actor_id 获取头像 URL(用于表格行中只有 actor_id 的场景)
 * @param {number|string} actorId - 演员 ID
 * @param {string} [module] - 模块名(jav/uncensored/fc2/...)，模块感知以对齐后端隔离存储
 * @param {string} [version] - 缓存版本参数(可选,避免浏览器缓存)
 */
export const getActorAvatarUrlById = (actorId, module, version) => {
  if (!actorId) return defaultAvatar()
  const v = version ? `?t=${encodeURIComponent(version)}` : ''
  const base = `${getServerBaseUrl()}/api/v1`
  // 模块感知：与后端 get_module_actor_avatar_file 对应；未指定 module 时回退到通用端点(默认 jav)
  if (module) {
    return `${base}/modules/${module}/actors/${actorId}/avatar/file${v}`
  }
  return `${base}/actors/${actorId}/avatar/file${v}`
}

/**
 * 获取文件代理 URL(用于在 <img>/<video> 标签中通过后端代理访问本地文件)
 * @param {string} path - 本地文件绝对路径
 */
export const getFileProxyUrl = (path) => {
  if (!path) return ''
  return `${getServerBaseUrl()}/api/v1/files/proxy?path=${encodeURIComponent(path)}`
}

/**
 * 获取模块影片封面 URL
 * 处理三种情况：
 *  1. cover_url 是 HTTP URL → 直接使用
 *  2. cover_url 是本地路径 → 通过文件代理
 *  3. cover_url 为空 → 返回占位图
 */
export const getCoverSrc = (movie) => {
  if (!movie) return defaultCover()
  // 模块数据库影片，走后端代理端点（避免浏览器直连外部CDN超时/防盗链问题）
  if (movie.id && movie.module_type) {
    return `${getServerBaseUrl()}/api/v1/${movie.module_type}/movies/${movie.id}/cover/file`
  }
  if (movie?.cover_url) {
    if (/^https?:\/\//i.test(movie.cover_url)) {
      return movie.cover_url
    }
    return getFileProxyUrl(movie.cover_url)
  }
  return defaultCover(movie.code || movie.title)
}

/**
 * 获取模块演员头像 URL
 * 处理三种情况：
 *  1. avatar_url 是 HTTP URL → 直接使用
 *  2. avatar_url 是本地路径 → 通过文件代理
 *  3. avatar_url 为空 → 返回占位图
 */
export const getAvatarSrc = (actor) => {
  if (!actor) return defaultAvatar()
  // 模块数据库演员，走后端代理端点（解决远程URL防盗链/跨域问题）
  if (actor.id && actor.module_type) {
    return `${getServerBaseUrl()}/api/v1/modules/${actor.module_type}/actors/${actor.id}/avatar/file`
  }
  if (actor.avatar_url) {
    if (/^https?:\/\//i.test(actor.avatar_url)) {
      return actor.avatar_url
    }
    return getFileProxyUrl(actor.avatar_url)
  }
  return defaultAvatar(actor.name)
}

/**
 * 获取字幕文件 URL(用于 Artplayer subtitle / <track> 标签加载 VTT/SRT)
 * @param {number|string} movieId - 影片 ID
 * @param {string} [subPath] - 字幕文件绝对路径(可选)
 * @param {string} [module] - 模块名(jav/fc2/uncensored/chinese/western/pornhub/anime)
 *   必须传：后端 /player/* 端点的 module 默认值是 jav，漏传会让非 jav 模块字幕 404。
 */
export const getSubtitleFileUrl = (movieId, subPath, module) => {
  const base = `${getServerBaseUrl()}/api/v1/player/${movieId}/subtitles/file`
  const params = []
  if (subPath) params.push(`path=${encodeURIComponent(subPath)}`)
  if (module) params.push(`module=${encodeURIComponent(module)}`)
  return params.length ? `${base}?${params.join('&')}` : base
}

/**
 * 获取影片封面 URL。
 * 关键修复：
 *  1. 始终用 window.location.origin（页面真实来源），不再依赖 localStorage 中可能被配错的 serverUrl，
 *     否则封面会请求到一个浏览器连不通的 host → 全部裂图。
 *  2. 不再拼接 ?t=Windows路径 参数——该参数含反斜杠+中文，经反向代理/隧道时易被错误转发导致 404。
 *     后端本身能凭 DB 中的 cover_url 直接解析封面（已验证不带 t 也返回 200 真实 JPEG）。
 *  只要 movie.id 存在就请求 /cover/file；仅当 id 缺失才返回占位图。
 */
export const getMovieCoverUrl = (movie) => {
  if (!movie) return ''
  // 有 module_type 的影片（JAV/FC2/无码等模块数据库），走模块的封面代理端点
  if (movie.id && movie.module_type) {
    return `${getServerBaseUrl()}/api/v1/${movie.module_type}/movies/${movie.id}/cover/file`
  }
  if (!movie?.id) {
    return defaultCover(movie?.code)
  }
  return `${getServerBaseUrl()}/api/v1/movies/${movie.id}/cover/file`
}

/**
 * 任意图片字段 → 可用的 <img src>。
 * 🔴 2026-11-30：库里/接口里的图 URL 有三种形态，直接塞 <img src> 会裂：
 *   ① 外部直链 http(s)（防盗链/被墙）② Windows 绝对路径 `E:\...\poster.jpg`（浏览器当 e: 协议）
 *   ③ 站内相对路径。
 * http 原样返回；本地绝对路径/UNC 走文件代理；其余原样。
 */
export const resolveAnyImageUrl = (raw) => {
  if (!raw || typeof raw !== 'string') return ''
  if (/^https?:\/\//i.test(raw)) return raw
  if (/^data:/i.test(raw)) return raw
  if (/^[a-zA-Z]:[\\/]/.test(raw) || raw.startsWith('\\\\')) return getFileProxyUrl(raw)
  return raw
}

/**
 * 通用封面解析（列表/卡片/推荐位统一入口）。
 * 优先级：
 *   1. 有 id + 模块 → 模块封面端点（后端本地缓存优先、缺图回源，绕过防盗链）
 *   2. cover_url/poster_url/thumb_url 是 http → 原样（外站数据，如 JavDB 榜单）
 *   3. 本地路径 → 文件代理
 *   4. 都没有 → 占位图
 * @param {object} item 影片对象
 * @param {string} [fallbackModule] 缺 module_type 时使用的模块名（默认 jav）
 */
export const resolveCoverSrc = (item, fallbackModule = 'jav') => {
  const m = item || {}
  const mod = m.module_type || m.module || fallbackModule
  const id = m.id ?? m.movie_id
  if (id != null && mod) {
    return `${getServerBaseUrl()}/api/v1/${mod}/movies/${id}/cover/file`
  }
  const raw = m.cover_url || m.poster_url || m.thumb_url || ''
  if (/^https?:\/\//i.test(raw)) return raw
  if (raw) return resolveAnyImageUrl(raw)
  return defaultCover(m.code || m.title)
}

export const getMoviePosterUrl = (movie) => {
  if (!movie) return ''
  if (movie.id && movie.module_type) {
    return `${getServerBaseUrl()}/api/v1/${movie.module_type}/movies/${movie.id}/cover/file`
  }
  if (movie.poster_url && /^https?:\/\//i.test(movie.poster_url)) {
    return movie.poster_url
  }
  if (movie.cover_url && /^https?:\/\//i.test(movie.cover_url)) {
    return movie.cover_url
  }
  if (!movie?.id) {
    return defaultCover(movie?.code)
  }
  return `${getServerBaseUrl()}/api/v1/movies/${movie.id}/poster/file`
}

export const getMovieThumbUrl = (movie) => {
  if (!movie) return ''
  if (movie.id && movie.module_type) {
    return `${getServerBaseUrl()}/api/v1/${movie.module_type}/movies/${movie.id}/cover/file`
  }
  if (movie.thumb_url && /^https?:\/\//i.test(movie.thumb_url)) {
    return movie.thumb_url
  }
  if (movie.cover_url && /^https?:\/\//i.test(movie.cover_url)) {
    return movie.cover_url
  }
  if (!movie?.id) {
    return defaultCover(movie?.code)
  }
  return `${getServerBaseUrl()}/api/v1/movies/${movie.id}/thumb/file`
}

/**
 * 根据图片模式获取影片主图 URL
 * @param {Object} movie - 影片对象
 * @param {string} imageMode - 'poster' | 'thumbnail'
 */
export const getMovieImageUrl = (movie, imageMode = 'poster') => {
  if (imageMode === 'thumbnail') {
    return getMovieThumbUrl(movie)
  }
  return getMovieCoverUrl(movie)
}

/**
 * 影片版本标记统一生成（封面墙 / 各模块影片库 / 演员详情共用）。
 * 与后端扫描/导入识别口径一一对应：
 *   -4K/-UHD → 4K；-Leak/-流出/-破解 → 破解；
 *   -C → 中文；-U → 无码；-UC（复合）→ 无码中文；
 *   -LTX → 高清无码；-C-LTX → 中文高清无码（2026-10-22 后端新增，画质高于普通 -U 破解版）
 * 返回 [{ text, type }]，type 用于 el-tag 颜色映射（chinese/uncensored/leak/uc/4k/hd/hdc）。
 */
export const getMovieVersionBadges = (movie) => {
  const list = []
  if (movie?.is_4k) list.push({ text: '4K', type: '4k' })
  if (movie?.is_leak) list.push({ text: '破解', type: 'leak' })
  // 🔴 高清无码（LTX）优先于普通无码：LTX 落库时 is_uncensored 也为 true，
  //    若先判 is_uncensored 就会显示成「无码」，把 LTX 混进普通无码里 —— 正是用户要求区分开的。
  if (movie?.is_hd_uncensored) {
    list.push({ text: movie?.is_chinese ? '中文高清无码' : '高清无码', type: 'hd' })
  } else if (movie?.is_chinese && movie?.is_uncensored) {
    list.push({ text: '无码中文', type: 'uc' })
  } else if (movie?.is_chinese) {
    list.push({ text: '中文', type: 'chinese' })
  } else if (movie?.is_uncensored) {
    list.push({ text: '无码', type: 'uncensored' })
  }
  // 🔴 2026-11-11：外挂字幕徽标（扫描时按同目录字幕判定并落库 has_subtitle）。
  //   独立成徽标，不与中字/无码混淆；播放器仍按需实时匹配字幕文件。
  if (movie?.has_subtitle) {
    list.push({ text: '字幕', type: 'sub' })
  } else if (!hasInnerSubtitle(movie)) {
    // 🔴 2026-12-05：无字幕徽标（用户要求直接看出哪些没字幕去补齐）。
    //   口径：外挂 has_subtitle=1；内置 = **文件名带 -C**（不能用 is_chinese 列，
    //   那列会被刮削元数据污染）。两者都没有才标记「无字幕」。
    list.push({ text: '无字幕', type: 'nosub' })
  }
  return list
}

/**
 * 文件名是否带内置字幕标记（-C / -C-LTX / -CH / -CN / -UC / 中字 / 中文）。
 * 与服务端 app/api/routes/movies.py 的 _filename_has_inner_subtitle 保持同一口径。
 * 注意 -CD1 这类分卷不能误判：C 后面必须是非字母或结束。
 */
export const hasInnerSubtitle = (movie) => {
  const fp = movie?.file_path || ''
  if (!fp) return false
  const base = String(fp).split(/[\\/]/).pop() || ''
  const stem = base.replace(/\.[^.]+$/, '')
  if (/中字|中文|chinese/i.test(stem)) return true
  return /[-_\s](?:C|CH|CN|CHS|CHT|UC)(?=[-_.\s]|LTX|$)/i.test(stem)
}

/** 版本标记 → el-tag type 颜色映射 */
export const versionBadgeType = (type) => {
  const map = {
    chinese: 'danger',
    leak: 'danger',
    uncensored: 'warning',
    uc: 'warning',
    '4k': 'success',
    hd: 'primary',
    sub: 'info',
    nosub: 'danger',
  }
  return map[type] || 'info'
}
