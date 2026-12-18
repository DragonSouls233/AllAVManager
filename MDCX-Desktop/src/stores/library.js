import { defineStore } from 'pinia'
import { getModules } from '@/api/modules'

/** 模块定义：桌面端模块切换器与影片库共用 */
export const MODULES = [
  { key: 'jav', label: 'JAV 有码', emoji: '🎬' },
  { key: 'uncensored', label: 'JAV 无码', emoji: '🔓' },
  { key: 'fc2', label: 'FC2', emoji: '📹' },
  { key: 'chinese', label: '国产', emoji: '🇨🇳' },
  { key: 'western', label: '欧美', emoji: '🌍' },
  { key: 'pornhub', label: 'PORNHub', emoji: '🌐' },
  { key: 'anime', label: '里番', emoji: '🎭' }
]

const STORAGE_KEY = 'mdcx_desktop_module'
const VIEW_KEY = 'mdcx_desktop_view'

export const useLibraryStore = defineStore('library', {
  state: () => ({
    /** 当前模块 key，'' 表示全部模块 */
    currentModule: localStorage.getItem(STORAGE_KEY) || 'jav',
    /** 后端返回的模块启用状态 */
    enabledModules: {},
    /** 全局搜索关键词（顶栏输入，影片库消费） */
    keyword: '',
    /** 影片库视图密度：comfortable（默认大图）/ compact（紧凑小图） */
    viewMode: localStorage.getItem(VIEW_KEY) || 'comfortable',
    /** 进入影片库时携带的维度筛选（类别/系列/演员 + 高级筛选 → Library） */
    filter: {
      genre: '',
      series: '',
      actor: '',
      sort: '-release_date',
      // 高级筛选：值统一用 1 / '' 表示「开启 / 关闭」，直接对齐 /jav/movies 参数
      is_hd_uncensored: '',   // 仅 LTX 高清无码
      is_uncensored: '',      // 仅无码
      is_chinese: '',         // 仅中字
      no_chinese: '',         // 仅没中文（/jav/movies 独有参数 no_chinese=1）
      subtitle_state: '',     // has=有字幕 / none=无字幕
      info_state: '',         // complete=信息全 / incomplete=信息不全
      solo: '',               // 仅单人作品
      // 通用接口（/movies）支持的扩展筛选（P1 工具栏）
      is_favorite: '',        // 1=仅收藏 / ''=全部
      letter: '',             // 番号首字母 A-Z / #
      min_rating: '',         // 评分下限
      max_rating: '',         // 评分上限
      seed: '',               // 可复现随机种子（点「随机」换一个值）
      tag_ids: '',            // 标签筛选：逗号分隔的标签 id（通用接口 tag_ids）
      tag_mode: 'OR'          // 标签匹配模式：OR 任一 / AND 全部
    }
  }),

  getters: {
    /** 可供切换的模块（后端未禁用即显示） */
    availableModules(state) {
      return MODULES.filter(m => state.enabledModules[m.key] !== false)
    },
    currentLabel(state) {
      if (!state.currentModule) return '全部'
      return (MODULES.find(m => m.key === state.currentModule) || {}).label || state.currentModule
    },
    hasFilter(state) {
      const f = state.filter
      return !!(f.genre || f.series || f.actor || f.is_hd_uncensored || f.is_uncensored ||
        f.is_chinese || f.no_chinese || f.subtitle_state || f.info_state || f.solo ||
        f.is_favorite || f.letter || f.min_rating || f.max_rating || f.tag_ids)
    },
    /** 高级筛选生效项数量（用于「筛选」按钮角标） */
    advancedFilterCount(state) {
      const f = state.filter
      let n = [f.is_hd_uncensored, f.is_uncensored, f.is_chinese, f.no_chinese, f.subtitle_state,
        f.info_state, f.solo].filter(v => v !== '' && v != null).length
      if (f.min_rating !== '' || f.max_rating !== '') n += 1
      if (f.tag_ids) n += 1
      return n
    }
  },

  actions: {
    setModule(key) {
      this.currentModule = key || ''
      localStorage.setItem(STORAGE_KEY, this.currentModule)
      // 切换模块时清空维度筛选，避免跨模块串味
      this.clearFilter()
    },

    /** 从类别/系列/演员页跳入影片库 */
    applyFilter(patch) {
      Object.assign(this.filter, patch)
    },

    clearFilter() {
      this.filter = {
        genre: '', series: '', actor: '', sort: this.filter.sort,
        is_hd_uncensored: '', is_uncensored: '', is_chinese: '', no_chinese: '',
        subtitle_state: '', info_state: '', solo: '',
        is_favorite: '', letter: '', min_rating: '', max_rating: '', seed: '',
        tag_ids: '', tag_mode: 'OR'
      }
    },

    setKeyword(kw) {
      this.keyword = kw || ''
    },

    setViewMode(mode) {
      this.viewMode = mode === 'compact' ? 'compact' : 'comfortable'
      localStorage.setItem(VIEW_KEY, this.viewMode)
    },

    async loadModules() {
      try {
        const data = await getModules()
        const list = Array.isArray(data) ? data : (data?.modules || data?.items || [])
        const map = {}
        for (const m of list) {
          const key = m.name || m.module_name || m.key
          if (key) map[key] = m.enabled !== false
        }
        if (Object.keys(map).length) this.enabledModules = map
      } catch {
        // 后端不可用时保持全部可用（乐观显示）
      }
    }
  }
})
