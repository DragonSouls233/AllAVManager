<template>
  <article
    class="poster-card"
    tabindex="0"
    role="link"
    :data-cover="cover"
    :aria-label="`${movie.code || ''} ${title}`"
    @click="$emit('open', movie)"
    @keyup.enter="$emit('open', movie)"
    @mouseenter="onHover"
    @contextmenu.prevent="onContextMenu"
  >
    <div class="poster-frame" :class="{ 'is-number-only': isNumberOnly }">
      <!-- 海报纯净模式（仅番号）：不加载任何封面图，对齐 Web 的 posterMode=number_only -->
      <template v-if="isNumberOnly">
        <div class="poster-only-code">{{ movie.code || '未知番号' }}</div>
        <div class="poster-only-hint">MDCX</div>
      </template>
      <template v-else>
        <img
          v-if="cover && !failed"
          v-cover-fit="COVER_AR.poster"
          :src="cover"
          :alt="title"
          loading="lazy"
          decoding="async"
          :class="{ 'is-mosaic': isMosaic }"
          @error="onImgError"
        />
        <div v-else class="poster-fallback">
          <el-icon><Picture /></el-icon>
        </div>
        <span v-if="movie.code" class="poster-code">{{ movie.code }}</span>
        <!-- 版本徽标：与 Web MovieCard 同源 getMovieVersionBadges
             （LTX 高清无码 / 中文高清无码 / 无码 / 中文 / 4K / 破解 / 字幕 / 无字幕） -->
        <div v-if="versionBadges.length" class="poster-vbadges">
          <span
            v-for="b in versionBadges"
            :key="b.text"
            class="poster-vbadge"
            :class="`v-${b.type}`"
          >{{ b.text }}</span>
        </div>
      </template>

      <!-- 三态角标 + 续播进度条（数据来自 enrichStatus 批量查询） -->
      <span v-if="badge" class="poster-badge" :class="`pb-${badge.key}`">{{ badge.label }}</span>
      <div v-if="progressPct > 0" class="poster-progress" :title="progressTip">
        <i :style="{ width: progressPct + '%' }" />
      </div>
      <!-- 桌面端悬停播放按钮：直连原生 mpv -->
      <button
        v-if="isDesktop && !isNumberOnly"
        class="poster-play"
        type="button"
        title="用原生播放器播放"
        @click.stop="$emit('play', movie)"
      >
        <svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z" /></svg>
      </button>
    </div>
    <div class="poster-meta">
      <div class="poster-title">{{ title }}</div>
      <div class="poster-sub">{{ sub }}</div>
    </div>
  </article>
</template>

<script setup>
import { ref, computed } from 'vue'
import { Picture } from '@element-plus/icons-vue'
import { getCoverSrc, getMovieVersionBadges, getServerBaseUrl } from '@/utils/media'
import { isDesktop } from '@/config/flavor'
import { useLibraryStore } from '@/stores/library'
import { useUiStore } from '@/stores/ui'
import { showPosterMenu } from '@/utils/posterMenu'
import { preloadNeighbors } from '@/utils/preload'
import { vCoverFit, COVER_AR } from '@/utils/coverFit'

const props = defineProps({
  movie: { type: Object, required: true }
})

const emit = defineEmits(['open', 'play'])
const lib = useLibraryStore()
// 海报模式（完整/马赛克/仅番号）与 Web 共用同一份持久化设置（stores/ui.js）
const ui = useUiStore()
const isMosaic = computed(() => ui.posterMode === 'mosaic')
const isNumberOnly = computed(() => ui.posterMode === 'number_only')

// 所属模块：优先影片自带，否则取当前浏览模块
const moduleName = computed(
  () => props.movie.module_name || props.movie.module_type || lib.currentModule || ''
)

function onContextMenu(e) {
  if (!isDesktop) return // 仅桌面端启用右键菜单
  showPosterMenu(e, props.movie, moduleName.value)
}

function onHover(e) {
  preloadNeighbors(e.currentTarget, 4)
}

const failed = ref(false)
// 缩略图模式（ui.imageMode=thumbnail）：走后端通用 thumb/file（thumb_url/thumb.jpg → 回退 cover），
// 加载失败时回退到普通封面，保证不出现空图占位。
const thumbFailed = ref(false)
const cover = computed(() => {
  const m = props.movie
  if (ui.imageMode === 'thumbnail' && !thumbFailed.value && m?.id) {
    const mod = moduleName.value || 'jav'
    return `${getServerBaseUrl()}/api/v1/movies/${m.id}/thumb/file?module=${encodeURIComponent(mod)}`
  }
  return getCoverSrc(m) || ''
})
function onImgError() {
  if (ui.imageMode === 'thumbnail' && !thumbFailed.value) {
    thumbFailed.value = true // 缩略图缺失 → 回退封面再试一次
    return
  }
  failed.value = true
}
const title = computed(() => props.movie.title || props.movie.code || '未命名')
const sub = computed(() => {
  const parts = []
  if (props.movie.release_date) parts.push(String(props.movie.release_date).slice(0, 10))
  else if (props.movie.created_at) parts.push(String(props.movie.created_at).slice(0, 10))
  if (props.movie.rating) parts.push(`★ ${props.movie.rating}`)
  if (props.movie.studio) parts.push(props.movie.studio)
  // 精简接口（/jav/movies 等）没有日期/评分/厂牌时，用演员名兜底，别让副信息行空着
  if (!parts.length) {
    const actor = String(props.movie.actor || '').split(',')[0].trim()
    if (actor) parts.push(actor)
  }
  return parts.join(' · ')
})

// ---- 版本徽标（LTX / 中文 / 无码 / 4K / 破解 / 字幕 / 无字幕）----
const versionBadges = computed(() => getMovieVersionBadges(props.movie))

// ---- 三态角标 ----
const viewStatus = computed(() => props.movie._view_status || props.movie.view_status || '')
const BADGES = {
  wanted: { label: '想看', key: 'wanted' },
  watched: { label: '已看', key: 'watched' }
}
const badge = computed(() => BADGES[viewStatus.value] || null)
// ---- 续播进度条（browsed 但未看完时有进度；wanted/watched 用角标表达）----
const progressPct = computed(() => {
  if (viewStatus.value === 'wanted' || viewStatus.value === 'watched') return 0
  const p = Number(props.movie._progress ?? 0)
  if (!(p > 0) || p >= 0.98) return 0
  return Math.min(100, Math.round(p * 100))
})
const progressTip = computed(() => {
  const pos = Number(props.movie._position || 0)
  if (pos > 0) {
    const mm = Math.floor(pos / 60)
    const ss = pos % 60
    return `看到 ${mm}:${String(ss).padStart(2, '0')}`
  }
  return ''
})
</script>

<style scoped>
.poster-frame {
  position: relative;
}

/* 仅番号纯净模式 */
.poster-frame.is-number-only {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  background: linear-gradient(160deg, var(--cinema-2), var(--cinema-1));
}
.poster-only-code {
  font-size: 15px;
  font-weight: 700;
  letter-spacing: 0.5px;
  color: var(--text-1);
  text-align: center;
  padding: 0 8px;
  word-break: break-all;
}
.poster-only-hint {
  font-size: 10px;
  letter-spacing: 2px;
  color: var(--text-3);
}

/* 马赛克模式 */
.poster-frame img.is-mosaic {
  filter: blur(10px) saturate(1.15);
  transform: scale(1.1);
}

/* 版本徽标：左上角，让开右上角的三态角标 */
.poster-vbadges {
  position: absolute;
  top: 6px;
  left: 6px;
  z-index: 2;
  display: flex;
  flex-wrap: wrap;
  gap: 3px;
  max-width: calc(100% - 46px);
  pointer-events: none;
}
.poster-vbadge {
  display: inline-block;
  padding: 1px 5px;
  border-radius: 4px;
  font-size: 10px;
  line-height: 1.45;
  font-weight: 600;
  color: #fff;
  background: rgba(11, 14, 20, 0.72);
  backdrop-filter: blur(4px);
  white-space: nowrap;
}
.poster-vbadge.v-hd { background: rgba(0, 163, 255, 0.92); color: #041018; }
.poster-vbadge.v-chinese,
.poster-vbadge.v-leak { background: rgba(255, 77, 79, 0.92); }
.poster-vbadge.v-uc,
.poster-vbadge.v-uncensored { background: rgba(250, 140, 22, 0.94); }
.poster-vbadge.v-4k { background: rgba(82, 196, 26, 0.92); color: #071a04; }
.poster-vbadge.v-sub { background: rgba(114, 46, 209, 0.92); }
.poster-vbadge.v-nosub { background: rgba(96, 103, 114, 0.92); }

/* 桌面端悬停播放：中央圆形按钮，hover 海报时浮现 */
.poster-play {
  position: absolute;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%) scale(0.85);
  width: 52px;
  height: 52px;
  border-radius: 50%;
  border: none;
  background: rgba(0, 163, 255, 0.92);
  color: #fff;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  opacity: 0;
  transition: opacity 0.16s, transform 0.16s, background 0.16s;
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.45);
  z-index: 2;
}

.poster-play svg {
  width: 26px;
  height: 26px;
  fill: #fff;
  margin-left: 3px; /* 视觉居中三角形 */
}

.poster-card:hover .poster-play {
  opacity: 1;
  transform: translate(-50%, -50%) scale(1);
}

.poster-play:hover {
  background: #00a3ff;
}

.poster-play:active {
  transform: translate(-50%, -50%) scale(0.94);
}

/* 三态角标（右上角） */
.poster-badge {
  position: absolute;
  top: 6px;
  right: 6px;
  z-index: 3;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.5;
  color: #fff;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.35);
  backdrop-filter: blur(4px);
  pointer-events: none;
}
.pb-wanted { background: linear-gradient(135deg, #ffb020, #f5811a); }
.pb-watched { background: linear-gradient(135deg, #2fcf8a, #17a36b); }

/* 续播进度条（底部，越过后番号小角） */
.poster-progress {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 4px;
  background: rgba(11, 14, 20, 0.62);
  z-index: 3;
}
.poster-progress i {
  display: block;
  height: 100%;
  background: linear-gradient(90deg, #00a3ff, #4dc9ff);
  border-radius: 0 2px 2px 0;
}
</style>
