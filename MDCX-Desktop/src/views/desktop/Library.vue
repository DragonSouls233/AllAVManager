<template>
  <section>
    <div class="cinema-page-head">
      <h1 class="cinema-page-title">{{ ltxOnly ? 'LTX 影片库' : '影片库' }}</h1>
      <span class="cinema-page-count">{{ ltxOnly ? 'JAV · 高清无码（-LTX / -C-LTX）' : lib.currentLabel }} · 共 {{ total }} 部</span>
    </div>

    <!-- 筛选条：排序 + 当前维度筛选（保留可清除，绝不清空用户输入） -->
    <div class="cinema-filters">
      <el-select v-model="sort" size="small" style="width: 170px" @change="reload">
        <el-option label="发行日期 ↓" value="-release_date" />
        <el-option label="发行日期 ↑" value="release_date" />
        <el-option label="评分 ↓" value="-rating" />
        <el-option label="评分 ↑" value="rating" />
        <el-option label="番号 ↑" value="code" />
        <el-option label="番号 ↓" value="-code" />
        <el-option label="播放最多 ↓" value="-play_count" />
        <el-option label="最近播放 ↓" value="-last_played_at" />
        <el-option label="时长 ↓" value="-duration" />
        <el-option label="文件大小 ↓" value="-file_size" />
        <el-option label="最近加入" value="-created_at" />
      </el-select>

      <!-- 首字母导航（通用接口支持 letter） -->
      <el-select v-if="moduleName === 'jav'" v-model="lib.filter.letter" size="small" style="width: 92px" clearable placeholder="首字母" @change="reload">
        <el-option v-for="c in LETTERS" :key="c" :label="c" :value="c === '#' ? '#' : c" />
      </el-select>

      <!-- 仅收藏（通用接口 is_favorite） -->
      <el-button v-if="moduleName === 'jav'" size="small" :type="lib.filter.is_favorite ? 'primary' : ''" @click="toggleFavorite">
        ★ 收藏
      </el-button>

      <!-- 随机：换一个 seed 触发可复现随机排序 -->
      <el-button v-if="moduleName === 'jav'" size="small" @click="reshuffle" title="可复现随机排序">
        🎲 随机
      </el-button>

      <el-tag v-if="lib.keyword" type="primary" closable @close="clearKeyword">
        搜索：{{ lib.keyword }}
      </el-tag>
      <el-tag v-if="lib.filter.genre" type="danger" closable @close="clearFilter('genre')">
        类别：{{ lib.filter.genre }}
      </el-tag>
      <el-tag v-if="lib.filter.series" type="success" closable @close="clearFilter('series')">
        系列：{{ lib.filter.series }}
      </el-tag>
      <el-tag v-if="lib.filter.actor" type="warning" closable @close="clearFilter('actor')">
        演员：{{ lib.filter.actor }}
      </el-tag>

      <!-- 高级筛选入口（drawer，对齐 Web）：仅 jav 模块后端支持全部维度，其余模块不显示以免误点 -->
      <el-button
        v-if="moduleName === 'jav' && !ltxOnly"
        size="small"
        class="cinema-filter-btn"
        @click="openFilterDrawer"
      >
        <el-icon style="margin-right: 4px"><Operation /></el-icon>
        筛选
        <span v-if="lib.advancedFilterCount" class="filter-count">{{ lib.advancedFilterCount }}</span>
      </el-button>
      <el-drawer
        v-model="filterPanelOpen"
        title="高级筛选"
        size="340px"
        :append-to-body="true"
        class="cinema-filter-drawer"
      >
        <div class="filter-panel">
          <div class="filter-row">
            <label>版本</label>
            <el-select v-model="lib.filter.is_hd_uncensored" size="small" clearable placeholder="全部">
              <el-option label="仅 LTX 高清无码" value="1" />
            </el-select>
          </div>
          <div class="filter-row">
            <label>码别</label>
            <el-select v-model="lib.filter.is_uncensored" size="small" clearable placeholder="全部">
              <el-option label="仅无码" value="1" />
            </el-select>
          </div>
          <div class="filter-row">
            <label>字幕</label>
            <el-select v-model="lib.filter.subtitle_state" size="small" clearable placeholder="全部">
              <el-option label="有字幕" value="has" />
              <el-option label="无字幕" value="none" />
            </el-select>
          </div>
          <div class="filter-row">
            <label>中字</label>
            <el-select v-model="lib.filter.is_chinese" size="small" clearable placeholder="全部">
              <el-option label="仅中字" value="1" />
            </el-select>
          </div>
          <div class="filter-row">
            <label>人数</label>
            <el-select v-model="lib.filter.solo" size="small" clearable placeholder="全部">
              <el-option label="仅单人" value="1" />
            </el-select>
          </div>
          <div class="filter-row">
            <label>信息</label>
            <el-select v-model="lib.filter.info_state" size="small" clearable placeholder="全部">
              <el-option label="信息完整" value="complete" />
              <el-option label="信息不全" value="incomplete" />
            </el-select>
          </div>
          <div class="filter-row">
            <label>评分</label>
            <div class="rating-range">
              <el-input-number
                v-model="minRatingModel"
                :min="0" :max="10" :step="0.5" :precision="1"
                size="small" controls-position="right" placeholder="最低"
              />
              <span class="range-sep">–</span>
              <el-input-number
                v-model="maxRatingModel"
                :min="0" :max="10" :step="0.5" :precision="1"
                size="small" controls-position="right" placeholder="最高"
              />
            </div>
          </div>
          <div class="filter-row">
            <label>标签</label>
            <el-select
              v-model="tagIdsModel"
              multiple
              collapse-tags
              collapse-tags-tooltip
              filterable
              :loading="tagsLoading"
              size="small"
              placeholder="选择标签（可多选）"
              style="width: 100%"
            >
              <el-option
                v-for="t in tagOptions"
                :key="t.id"
                :label="t.movie_count ? `${t.name}（${t.movie_count}）` : t.name"
                :value="t.id"
              />
            </el-select>
          </div>
          <div class="filter-row" v-if="tagIdsModel.length > 1">
            <label>标签匹配</label>
            <el-radio-group v-model="lib.filter.tag_mode" size="small">
              <el-radio-button value="OR">任一匹配</el-radio-button>
              <el-radio-button value="AND">全部匹配</el-radio-button>
            </el-radio-group>
          </div>
          <div class="filter-panel-foot">
            <el-button text size="small" type="primary" @click="resetAdvanced">重置筛选</el-button>
            <el-button size="small" type="primary" @click="filterPanelOpen = false">完成</el-button>
          </div>
        </div>
      </el-drawer>

      <el-tag v-if="!ltxOnly && lib.filter.is_hd_uncensored" closable @close="clearFilter('is_hd_uncensored')">LTX 高清</el-tag>
      <el-tag v-if="lib.filter.is_uncensored" closable @close="clearFilter('is_uncensored')">无码</el-tag>
      <el-tag v-if="lib.filter.subtitle_state" closable @close="clearFilter('subtitle_state')">
        字幕：{{ lib.filter.subtitle_state === 'has' ? '有' : '无' }}
      </el-tag>
      <el-tag v-if="lib.filter.is_chinese" closable @close="clearFilter('is_chinese')">中字</el-tag>
      <el-tag v-if="lib.filter.solo" closable @close="clearFilter('solo')">单人</el-tag>
      <el-tag v-if="lib.filter.info_state" closable @close="clearFilter('info_state')">
        信息：{{ lib.filter.info_state === 'complete' ? '完整' : '不全' }}
      </el-tag>
    </div>

    <!-- 信息筛选快捷条（对齐 Web 影片库 info-tabs；仅 jav 后端支持全部维度） -->
    <div v-if="moduleName === 'jav' && !ltxOnly" class="cinema-info-tabs">
      <el-radio-group v-model="infoTab" size="small">
        <el-radio-button value="">全部</el-radio-button>
        <el-radio-button value="chinese">有中文</el-radio-button>
        <el-radio-button value="no_chinese">没中文</el-radio-button>
        <el-radio-button value="uncensored">无码</el-radio-button>
        <el-radio-button value="hd_uncensored" title="高清无码（文件名 -LTX / -C-LTX）">高清无码</el-radio-button>
        <el-radio-button value="subtitle" title="有字幕（外挂 .srt 或文件名带 -C 内置中字）">有字幕</el-radio-button>
        <el-radio-button value="no_subtitle" title="无字幕（既没有外挂字幕，也不是 -C 中字版）">无字幕</el-radio-button>
        <el-radio-button value="solo">单人</el-radio-button>
        <el-radio-button value="complete">信息全</el-radio-button>
        <el-radio-button value="incomplete">信息不全</el-radio-button>
      </el-radio-group>
    </div>

    <!-- 错误态：保留全部筛选，只提示 + 重试 -->
    <div v-if="error" class="cinema-empty">
      <div class="cinema-empty-icon">⚠️</div>
      <div class="cinema-empty-text">{{ error }}</div>
      <el-button size="small" style="margin-top: 12px" @click="reload">重试</el-button>
    </div>

    <!-- 空态 -->
    <div v-else-if="!loading && !items.length" class="cinema-empty">
      <div class="cinema-empty-icon">🎬</div>
      <div class="cinema-empty-text">没有匹配的影片</div>
    </div>

    <!-- 有数据（或加载中）时：视图切换 + 海报网格，二者同属 error/empty 的 else 分支 -->
    <template v-else>
      <!-- 视图密度切换（仅视觉形态，不改变数据，过滤条件保留） -->
      <div class="cinema-viewbar">
        <span class="viewbar-label">视图</span>
        <el-button-group>
          <el-button size="small" :class="{ 'is-active': lib.viewMode === 'comfortable' }" @click="setView('comfortable')">
            <el-icon><Grid /></el-icon>
          </el-button>
          <el-button size="small" :class="{ 'is-active': lib.viewMode === 'compact' }" @click="setView('compact')">
            <el-icon><Files /></el-icon>
          </el-button>
        </el-button-group>
        <span class="viewbar-label" style="margin-left: 8px">海报</span>
        <el-button-group>
          <el-button size="small" :class="{ 'is-active': ui.posterMode === 'full' }" @click="ui.setPosterMode('full')">完整</el-button>
          <el-button size="small" :class="{ 'is-active': ui.posterMode === 'mosaic' }" @click="ui.setPosterMode('mosaic')">马赛克</el-button>
          <el-button size="small" :class="{ 'is-active': ui.posterMode === 'number_only' }" @click="ui.setPosterMode('number_only')">仅番号</el-button>
        </el-button-group>
        <span class="viewbar-label" style="margin-left: 8px">图片</span>
        <el-button-group>
          <el-button size="small" :class="{ 'is-active': ui.imageMode === 'poster' }" @click="ui.setImageMode('poster')">封面</el-button>
          <el-button size="small" :class="{ 'is-active': ui.imageMode === 'thumbnail' }" @click="ui.setImageMode('thumbnail')">缩略图</el-button>
        </el-button-group>
      </div>

      <!-- 海报网格 -->
      <div class="cinema-grid" :class="{ 'cinema-grid-compact': lib.viewMode === 'compact' }">
        <template v-if="loading && !items.length">
          <div v-for="n in 18" :key="`sk-${n}`" class="poster-skeleton" />
        </template>
        <PosterCard
          v-for="m in items"
          :key="`${m.module_name || moduleName}-${m.id}`"
          :movie="m"
          @open="openDetail"
          @play="playMovie"
        />
      </div>
    </template>

    <!-- 无限滚动哨兵 -->
    <div ref="sentinel" style="height: 1px" />
    <div v-if="loading && items.length" class="cinema-loading-more">加载中…</div>
    <div v-else-if="!hasMore && items.length" class="cinema-loading-more">已到底部</div>
  </section>
</template>

<script setup>
import { ref, computed, watch, onMounted, onBeforeUnmount, nextTick, onActivated } from 'vue'
import { useRouter } from 'vue-router'
import { Operation, Grid, Files } from '@element-plus/icons-vue'
import PosterCard from '@/components/cinema/PosterCard.vue'
import { enrichStatus } from '@/utils/browse'
import { useLibraryStore } from '@/stores/library'
import { useUiStore } from '@/stores/ui'
import { buildPlayLocation } from '@/utils/playerPref'
import { getJavMovies } from '@/api/jav'
import { getMovies as getGeneralMovies, getTags } from '@/api'
import { getFc2Movies } from '@/api/fc2'
import { getMovies as getUncensoredMovies } from '@/api/uncensored'
import { getChineseMovies } from '@/api/chinese'
import { getPornhubMovies } from '@/api/pornhub'
import { getWesternMovies } from '@/api/western'
import { getAnimeMovies } from '@/api/anime'

const props = defineProps({
  // LTX 影片库模式（/jav/ltx）：锁定 jav + 高清无码，不读写 store 的筛选，避免与普通影片库互相污染
  ltxOnly: { type: Boolean, default: false }
})

const PAGE = 48
const LETTERS = ['#', ...'ABCDEFGHIJKLMNOPQRSTUVWXYZ'.split('')]

// 各模块列表接口形状一致（{total, items}），仅参数命名略有差异
const FETCHERS = {
  jav: getJavMovies,
  fc2: getFc2Movies,
  uncensored: getUncensoredMovies,
  chinese: getChineseMovies,
  pornhub: getPornhubMovies,
  western: getWesternMovies,
  anime: getAnimeMovies
}

// jav 专属筛选：通用 /movies 接口不支持，命中时回退到 /jav/movies（字段精简但筛选全）。
// 其余情况一律走通用接口，拿到全字段（评分/日期/厂牌/时长/标签/图库…），与 Web 对齐。
const JAV_ONLY_FILTERS = ['is_chinese', 'no_chinese', 'solo', 'info_state']
function needsJavFallback(mod) {
  if (mod !== 'jav') return false
  return JAV_ONLY_FILTERS.some((k) => {
    const v = lib.filter[k]
    return v !== '' && v != null
  })
}

const router = useRouter()
const lib = useLibraryStore()
const ui = useUiStore()

// 当前生效模块：LTX 模式固定 jav，其余跟随 store
const moduleName = computed(() => (props.ltxOnly ? 'jav' : lib.currentModule))

const items = ref([])
const total = ref(0)
const loading = ref(false)
const error = ref('')
const hasMore = ref(true)
const sentinel = ref(null)
const sort = ref(lib.filter.sort || '-release_date')
const filterPanelOpen = ref(false)

let observer = null
let requestSeq = 0

// 高级筛选字段变化时也要触发重新加载（仅 jav 模块用得上，其余为空串不影响）
const ADV_KEYS = ['is_hd_uncensored', 'is_uncensored', 'subtitle_state', 'is_chinese', 'no_chinese', 'solo', 'info_state']
// 通用接口扩展筛选（P1）：这些字段变化时也要 reload
const EXTRA_KEYS = ['is_favorite', 'letter', 'min_rating', 'max_rating', 'seed', 'tag_ids', 'tag_mode']
const filtersKey = computed(() => {
  const f = lib.filter
  return [
    moduleName.value, lib.keyword, f.genre, f.series, f.actor, sort.value,
    ...ADV_KEYS.map(k => f[k]), ...EXTRA_KEYS.map(k => f[k])
  ].join('|')
})

// 评分区间（el-input-number 需要 number|undefined；store 里统一存字符串）
const minRatingModel = computed({
  get: () => (lib.filter.min_rating === '' || lib.filter.min_rating == null ? undefined : Number(lib.filter.min_rating)),
  set: (v) => lib.applyFilter({ min_rating: v == null || Number.isNaN(v) ? '' : String(v) })
})
const maxRatingModel = computed({
  get: () => (lib.filter.max_rating === '' || lib.filter.max_rating == null ? undefined : Number(lib.filter.max_rating)),
  set: (v) => lib.applyFilter({ max_rating: v == null || Number.isNaN(v) ? '' : String(v) })
})

// 标签筛选（懒加载：首次打开筛选抽屉才拉标签列表）
const tagOptions = ref([])
const tagsLoading = ref(false)
const tagsLoaded = ref(false)
const tagIdsModel = computed({
  get: () => String(lib.filter.tag_ids || '').split(',').filter(Boolean).map(Number),
  set: (arr) => lib.applyFilter({ tag_ids: (arr || []).join(',') })
})
async function loadTagsOnce() {
  if (tagsLoaded.value || tagsLoading.value) return
  tagsLoading.value = true
  try {
    const res = await getTags({ module: 'jav', page: 1, page_size: 200 })
    tagOptions.value = res?.items || (Array.isArray(res) ? res : [])
    tagsLoaded.value = true
  } catch {
    tagOptions.value = []
  } finally {
    tagsLoading.value = false
  }
}
function openFilterDrawer() {
  filterPanelOpen.value = true
  loadTagsOnce()
}

function toggleFavorite() {
  lib.applyFilter({ is_favorite: lib.filter.is_favorite ? '' : '1' })
}
function reshuffle() {
  // 随机种子：用当前时间生成，确保每次点击都换序；同时切到通用路径（jav 专属筛选会强制回退，
  // 此时 seed 仍被 jav 接口忽略——属可接受降级，因 jav 专属筛选与随机同时用的场景极少）
  lib.applyFilter({ seed: String(Date.now() % 100000) })
}

// 信息筛选快捷条（对齐 Web 影片库 info-tabs）：与 popover 共用同一组 lib.filter 字段
const INFO_TAB_KEYS = ['is_chinese', 'no_chinese', 'is_uncensored', 'is_hd_uncensored', 'subtitle_state', 'solo', 'info_state']
const INFO_TAB_PATCH = {
  '': {},
  chinese: { is_chinese: '1' },
  no_chinese: { no_chinese: '1' },
  uncensored: { is_uncensored: '1' },
  hd_uncensored: { is_hd_uncensored: '1' },
  subtitle: { subtitle_state: 'has' },
  no_subtitle: { subtitle_state: 'none' },
  solo: { solo: '1' },
  complete: { info_state: 'complete' },
  incomplete: { info_state: 'incomplete' }
}
const infoTab = computed({
  get() {
    const f = lib.filter
    if (f.is_chinese === '1') return 'chinese'
    if (f.no_chinese === '1') return 'no_chinese'
    if (f.is_uncensored === '1') return 'uncensored'
    if (f.is_hd_uncensored === '1') return 'hd_uncensored'
    if (f.subtitle_state === 'has') return 'subtitle'
    if (f.subtitle_state === 'none') return 'no_subtitle'
    if (f.solo === '1') return 'solo'
    if (f.info_state === 'complete') return 'complete'
    if (f.info_state === 'incomplete') return 'incomplete'
    return ''
  },
  set(value) {
    // 互斥切换：先清空整组信息筛选字段，再套用选中项（filtersKey 变化自动触发 reload）
    const patch = {}
    for (const k of INFO_TAB_KEYS) patch[k] = ''
    Object.assign(patch, INFO_TAB_PATCH[value] || {})
    lib.applyFilter(patch)
  }
})

async function loadMore() {
  if (loading.value || !hasMore.value) return
  const mod = moduleName.value
  const useFallback = needsJavFallback(mod)
  // jav 专属筛选命中 → 精简 jav 接口；否则 jav 走通用接口拿全字段
  const fetcher = useFallback ? getJavMovies : (mod === 'jav' ? getGeneralMovies : FETCHERS[mod])
  if (!fetcher) {
    error.value = `模块 ${mod} 暂不支持浏览`
    return
  }

  const seq = ++requestSeq
  loading.value = true
  error.value = ''

  const skip = items.value.length
  const params = {
    skip,
    limit: PAGE,
    sort: sort.value,
    // 通用接口用 page/page_size；精简 jav 接口用 skip/limit（多余参数后端忽略）
    page: Math.floor(skip / PAGE) + 1,
    page_size: PAGE
  }
  if (mod === 'jav') params.module = 'jav'
  if (lib.keyword) {
    // 通用接口用 search；精简 jav 接口用 keyword（后端参数名不同）
    if (mod === 'jav' && !useFallback) params.search = lib.keyword
    else params.keyword = lib.keyword
  }
  if (lib.filter.genre) params.genre = lib.filter.genre
  if (lib.filter.series) params.series = lib.filter.series
  if (lib.filter.actor) params.actor = lib.filter.actor
  // 高级筛选：空串不传。回退接口需要数字 bool；通用接口同样接受数字。
  if (mod === 'jav') {
    const NUM_KEYS = ['is_hd_uncensored', 'is_uncensored', 'is_chinese', 'no_chinese', 'solo']
    for (const k of ADV_KEYS) {
      const v = lib.filter[k]
      if (v !== '' && v != null) params[k] = NUM_KEYS.includes(k) ? Number(v) : v
    }
  }
  // LTX 影片库模式：强制锁定高清无码（覆盖 store 中同名字段，不改 store）
  if (props.ltxOnly) params.is_hd_uncensored = 1
  // P1 扩展筛选：仅通用接口路径支持（回退到 jav 精简接口时忽略）
  if (!useFallback && mod === 'jav') {
    if (lib.filter.is_favorite) params.is_favorite = true
    if (lib.filter.letter) params.letter = lib.filter.letter
    if (lib.filter.min_rating !== '') params.min_rating = Number(lib.filter.min_rating)
    if (lib.filter.max_rating !== '') params.max_rating = Number(lib.filter.max_rating)
    if (lib.filter.seed) {
      params.seed = Number(lib.filter.seed)
      // seed 存在时不传 sort，后端走可复现随机排序
      delete params.sort
    }
    if (lib.filter.tag_ids) {
      params.tag_ids = lib.filter.tag_ids
      params.tag_mode = lib.filter.tag_mode || 'OR'
    }
  }

  try {
    const res = await fetcher(params)
    if (seq !== requestSeq) return // 丢弃过期响应，避免竞态串页
    const list = res?.items || []
    items.value = skip === 0 ? list : items.value.concat(list)
    total.value = res?.total ?? items.value.length
    hasMore.value = list.length >= PAGE
    enrichStatus(list, mod) // 批量补角标/进度（静默失败）
  } catch (e) {
    if (seq !== requestSeq) return
    // 错误时保留已加载内容与全部筛选条件
    error.value = e?.response?.status === 401 ? '登录已失效，请重新登录' : '加载失败，请检查服务器连接'
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

function reload() {
  lib.applyFilter({ sort: sort.value })
  items.value = []
  total.value = 0
  hasMore.value = true
  error.value = ''
  loadMore()
}

function clearKeyword() {
  lib.setKeyword('')
  window.dispatchEvent(new CustomEvent('mdcx-library-sync'))
  reload()
}

function clearFilter(key) {
  lib.applyFilter({ [key]: '' })
  reload()
}

function resetAdvanced() {
  const patch = {}
  for (const k of ADV_KEYS) patch[k] = ''
  patch.min_rating = ''
  patch.max_rating = ''
  patch.tag_ids = ''
  patch.tag_mode = 'OR'
  lib.applyFilter(patch)
  filterPanelOpen.value = false
  reload()
}

function setView(mode) {
  lib.setViewMode(mode)
}

function openDetail(movie) {
  const mod = movie.module_name || moduleName.value
  router.push(`/movie/${mod}/${movie.id}`)
}

function playMovie(movie) {
  const mod = movie.module_name || moduleName.value
  router.push(buildPlayLocation(mod, movie.id))
}

onMounted(() => {
  loadMore()
  nextTick(() => {
    if (!sentinel.value) return
    observer = new IntersectionObserver((entries) => {
      if (entries[0].isIntersecting) loadMore()
    }, { rootMargin: '600px' })
    observer.observe(sentinel.value)
  })
})

// keep-alive 缓存：从详情/mpv 返回时重刷角标与续播进度（限最近 600）
onActivated(() => {
  if (items.value.length) enrichStatus(items.value, moduleName.value, 600)
})

onBeforeUnmount(() => {
  if (observer) observer.disconnect()
})

// 模块 / 关键词 / 维度筛选变化 → 重新加载
watch(filtersKey, () => reload())
</script>

<style scoped>
.cinema-loading-more {
  text-align: center;
  padding: 20px 0 8px;
  font-size: 12px;
  color: var(--text-3);
}

.rating-range { display: flex; align-items: center; gap: 6px; }
.rating-range :deep(.el-input-number) { width: 108px; }
.range-sep { color: var(--text-3); }

.cinema-filter-btn {
  background: var(--cinema-2);
  border-color: var(--cinema-line);
  color: var(--text-2);
}
.cinema-filter-btn:hover {
  color: var(--brand);
}

.filter-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  margin-left: 5px;
  border-radius: 8px;
  background: var(--brand);
  color: #fff;
  font-size: 11px;
  line-height: 1;
}

.cinema-viewbar {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  margin-bottom: 12px;
}
.viewbar-label {
  font-size: 12px;
  color: var(--text-3);
}
.cinema-viewbar :deep(.el-button) {
  background: var(--cinema-2);
  border-color: var(--cinema-line);
  color: var(--text-3);
}
.cinema-viewbar :deep(.el-button.is-active) {
  background: var(--brand);
  border-color: var(--brand);
  color: #fff;
}

/* 信息筛选快捷条（对齐 Web 影片库 info-tabs 的分段胶囊样式） */
.cinema-info-tabs {
  display: flex;
  margin-bottom: 12px;
}
.cinema-info-tabs :deep(.el-radio-group) {
  display: flex;
  flex-wrap: wrap;
  gap: 2px;
  padding: 3px;
  border-radius: 10px;
  background: var(--cinema-1);
  border: 1px solid var(--cinema-line);
}
.cinema-info-tabs :deep(.el-radio-button__inner) {
  background: transparent !important;
  border: none !important;
  box-shadow: none !important;
  color: var(--text-2) !important;
  font-size: 12px;
  font-weight: 500;
  padding: 4px 10px;
  border-radius: 7px !important;
}
.cinema-info-tabs :deep(.el-radio-button__inner:hover) {
  color: var(--text-1) !important;
}
.cinema-info-tabs :deep(.el-radio-button.is-active .el-radio-button__inner),
.cinema-info-tabs :deep(.el-radio-button__original-radio:checked + .el-radio-button__inner) {
  background: var(--brand) !important;
  color: #fff !important;
  box-shadow: none !important;
}

/* 紧凑视图：缩小卡片列宽与间距，提升单屏信息密度 */
.cinema-grid-compact {
  grid-template-columns: repeat(auto-fill, minmax(108px, 1fr));
  gap: 10px;
}
.cinema-grid-compact :deep(.poster-title) {
  font-size: 11px;
}
.cinema-grid-compact :deep(.poster-sub) {
  font-size: 10px;
}
.cinema-grid-compact :deep(.poster-code) {
  font-size: 9px;
  padding: 1px 4px;
}
</style>

<!-- popover 内容挂在 body 下，scoped 穿透不到，用全局类 -->
<style>
.cinema-filter-popper.el-popover.el-popper {
  background: var(--cinema-2);
  border: 1px solid var(--cinema-line);
  padding: 12px;
}
.cinema-filter-popper .filter-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 9px;
}
.cinema-filter-popper .filter-row label {
  width: 40px;
  flex: none;
  font-size: 12.5px;
  color: var(--text-2);
}
.cinema-filter-popper .filter-row .el-select {
  flex: 1;
}
.cinema-filter-popper .filter-row .el-select__wrapper {
  background: var(--cinema-1);
  box-shadow: 0 0 0 1px var(--cinema-line) inset;
  border-radius: 8px;
  min-height: 30px;
}
.cinema-filter-popper .filter-panel-foot {
  display: flex;
  justify-content: flex-end;
  border-top: 1px solid var(--cinema-line);
  padding-top: 8px;
  margin-top: 4px;
}
</style>
