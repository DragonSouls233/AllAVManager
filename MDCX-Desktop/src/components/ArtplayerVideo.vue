<template>
  <div class="artplayer-video">
    <div ref="artplayerRef" class="artplayer-box"></div>
    <div v-if="!url" class="no-url">
      <el-empty description="未提供视频地址" :image-size="60" />
    </div>
  </div>
</template>

<script setup>
/**
 * Artplayer + Hls.js 可复用视频播放器组件
 *
 * v3.1 新增：
 * - 封装 Artplayer 5 + Hls.js 6 逻辑
 * - 自动检测 HLS（.m3u8 或 /hls/ 路径）
 * - 支持章节列表、外挂字幕、缩略图进度条
 * - 暴露 art 实例供父组件调用（seek/screenshot/currentTime）
 *
 * 用法：
 *   <ArtplayerVideo :url="videoUrl" :chapters="chapters" @ready="onReady" />
 */
import { ref, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { ElEmpty } from 'element-plus'
import Artplayer from 'artplayer'
import Hls from 'hls.js'
import { getServerBaseUrl } from '@/utils/media'

const props = defineProps({
  url: { type: String, default: '' },
  // 章节列表 [{ start: number, title: string }]
  chapters: { type: Array, default: () => [] },
  // 外挂字幕 URL
  subtitleUrl: { type: String, default: '' },
  subtitleType: { type: String, default: 'vtt' }, // vtt | srt
  // @deprecated 缩略图进度条 VTT URL（旧方案，hover 预览不生效）
  spriteVttUrl: { type: String, default: '' },
  // 缩略图进度条元数据（Artplayer 5 官方 thumbnails API）：
  // { sprite_url, count, cols, thumb_width, thumb_height }
  spriteMeta: { type: Object, default: null },
  // 主题色
  theme: { type: String, default: '#2396ef' },
  // 自动播放
  autoplay: { type: Boolean, default: false },
  // 默认音量 0-1
  volume: { type: Number, default: 0.7 },
  // 音轨列表 v3.5：[{ index, label, language, default }]
  audioTracks: { type: Array, default: () => [] },
  // HLS 自适应画质列表 v3.5：[{ bandwidth, width, height, label }]
  // 空数组表示单码率或直接播放
  qualities: { type: Array, default: () => [] },
  // 播放页专属右键菜单（Play.vue 注入，如"生成 GIF"）。
  // 每项 { html, click }，click 调用时传入 art 实例。
  extraContextmenu: { type: Array, default: () => [] },
})

const emit = defineEmits(['ready', 'timeupdate', 'screenshot', 'chapter-mark', 'error', 'ended'])

const artplayerRef = ref(null)
let art = null
let hls = null

// ===== 字幕样式（持久化，玩家可在设置面板实时调整）=====
const SUB_STYLE_KEY = 'mdcx_subtitle_style'
const SUB_SIZE_OPTIONS = [
  { html: '小', value: '22px' },
  { html: '中', value: '28px' },
  { html: '大', value: '36px' },
  { html: '特大', value: '46px' },
]
const SUB_STROKE_OPTIONS = [
  { html: '细', value: '1px' },
  { html: '中', value: '2px' },
  { html: '粗', value: '3.5px' },
]
const SUB_COLOR_OPTIONS = [
  { html: '纯白', value: '#ffffff' },
  { html: '米黄', value: '#ffe9a8' },
  { html: '青绿', value: '#a8f0d8' },
]

const loadSubStyle = () => {
  try {
    return Object.assign(
      { size: '28px', stroke: '2px', color: '#ffffff' },
      JSON.parse(localStorage.getItem(SUB_STYLE_KEY) || '{}')
    )
  } catch {
    return { size: '28px', stroke: '2px', color: '#ffffff' }
  }
}
const subStyle = ref(loadSubStyle())
const saveSubStyle = () => {
  try { localStorage.setItem(SUB_STYLE_KEY, JSON.stringify(subStyle.value)) } catch { /* 隐私模式忽略 */ }
}
// 生成 Artplayer subtitle.style（text-shadow 实现描边，兼容 artplayer 渲染）
const getSubtitleStyle = () => ({
  color: subStyle.value.color,
  'font-size': subStyle.value.size,
  'text-shadow': `0 0 ${subStyle.value.stroke} #000, 0 1px ${subStyle.value.stroke} #000, 1px 0 ${subStyle.value.stroke} #000, -1px 0 ${subStyle.value.stroke} #000`,
})
// 实时应用到当前字幕，不重建播放器
const applySubtitleStyle = () => {
  saveSubStyle()
  if (art && art.subtitle) {
    try { art.subtitle.style = getSubtitleStyle() } catch { /* 字幕未就绪时忽略 */ }
  }
}

const formatTime = (sec) => {
  if (sec == null || isNaN(sec)) return '--:--'
  const h = Math.floor(sec / 3600)
  const m = Math.floor((sec % 3600) / 60)
  const s = Math.floor(sec % 60)
  if (h > 0) return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

// v3.5: 构建播放器设置菜单（章节/音轨/画质）
const buildSettings = () => {
  const items = []

  // 章节跳转
  if (props.chapters.length) {
    items.push({
      html: '章节',
      tooltip: '跳转章节',
      selector: props.chapters.map((c) => ({
        html: `${formatTime(c.start)} - ${c.title || '未命名'}`,
        time: c.start,
      })),
      onSelect(item) {
        art.currentTime = item.time
        return item.html
      },
    })
  }

  // 音轨切换
  if (props.audioTracks.length > 1) {
    items.push({
      html: '音轨',
      tooltip: '切换音轨',
      selector: props.audioTracks.map((t) => ({
        html: t.label || `音轨 ${t.index + 1}`,
        value: t.index,
        default: !!t.default,
      })),
      onSelect(item) {
        switchAudioTrack(item.value)
        return item.html
      },
    })
  }

  // 画质切换（HLS自适应码率）
  if (props.qualities.length) {
    items.push({
      html: '画质',
      tooltip: '自适应码率',
      selector: [
        { html: '自动', value: -1, default: true },
        ...props.qualities.map((q, i) => ({
          html: q.label || `${q.height}p`,
          value: i,
        })),
      ],
      onSelect(item) {
        switchQuality(item.value)
        return item.html
      },
    })
  }

  // 字幕样式（字号 / 描边 / 颜色）——仅在外挂字幕加载时显示
  if (props.subtitleUrl) {
    items.push({
      html: '字幕字号',
      tooltip: '字幕大小',
      selector: SUB_SIZE_OPTIONS.map(o => ({ ...o, default: o.value === subStyle.value.size })),
      onSelect(item) {
        subStyle.value.size = item.value
        applySubtitleStyle()
        return item.html
      },
    })
    items.push({
      html: '字幕描边',
      tooltip: '描边粗细',
      selector: SUB_STROKE_OPTIONS.map(o => ({ ...o, default: o.value === subStyle.value.stroke })),
      onSelect(item) {
        subStyle.value.stroke = item.value
        applySubtitleStyle()
        return item.html
      },
    })
    items.push({
      html: '字幕颜色',
      tooltip: '字体颜色',
      selector: SUB_COLOR_OPTIONS.map(o => ({ ...o, default: o.value === subStyle.value.color })),
      onSelect(item) {
        subStyle.value.color = item.value
        applySubtitleStyle()
        return item.html
      },
    })
  }

  return items
}

// v3.5: 切换音轨
const switchAudioTrack = (trackIndex) => {
  if (!art) return
  const video = art.video
  if (hls) {
    // HLS 模式：通过 hls.js 切换
    try {
      hls.audioTrack = trackIndex
    } catch (e) {
      console.warn('音轨切换失败:', e)
    }
  } else if (video && video.audioTracks && video.audioTracks.length) {
    // 直接播放模式：通过 HTMLAudioTrack API 切换（Chrome/Edge 支持）
    for (let i = 0; i < video.audioTracks.length; i++) {
      video.audioTracks[i].enabled = i === trackIndex
    }
  } else {
    console.warn('当前浏览器或播放模式不支持音轨切换，建议使用 HLS 模式')
  }
}

// v3.5: 切换画质（HLS自适应码率）
const switchQuality = (levelIndex) => {
  if (!hls) {
    console.warn('画质切换仅支持 HLS 自适应码率模式')
    return
  }
  // hls.js: currentLevel = -1 表示自动（根据网络情况切换）
  // currentLevel = N 表示强制使用第 N 个画质
  hls.currentLevel = levelIndex
}

const initArtplayer = (videoUrl) => {
  if (!videoUrl) return
  if (art) {
    art.destroy(false)
    art = null
  }
  if (hls) {
    hls.destroy()
    hls = null
  }

  const isHls = videoUrl.includes('/hls/') || videoUrl.endsWith('.m3u8') || videoUrl.includes('.m3u8?')

  art = new Artplayer({
    container: artplayerRef.value,
    url: videoUrl,
    type: isHls ? 'm3u8' : 'video',
    customType: {
      m3u8: (video, url) => {
        if (Hls.isSupported()) {
          if (hls) hls.destroy()
          hls = new Hls({ enableWorker: true, lowLatencyMode: false })
          hls.loadSource(url)
          hls.attachMedia(video)
          hls.on(Hls.Events.ERROR, (event, data) => {
            if (data.fatal) {
              console.warn('HLS fatal error:', data.type, data.details)
            }
          })
        } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
          // Safari 原生支持 HLS
          video.src = url
        }
      }
    },
    volume: props.volume,
    autoplay: props.autoplay,
    autoSize: false,
    autoMini: false,
    screenshot: true,
    setting: true,
    loop: false,
    flip: true,
    playbackRate: true,
    aspectRatio: true,
    fullscreen: true,
    fullscreenWeb: true,
    subtitleOffset: true,
    miniProgressBar: true,
    mutex: true,
    backdrop: true,
    playsInline: true,
    autoPlayback: true,
    airplay: true,
    theme: props.theme,
    lang: 'zh-cn',
    moreVideoAttr: {
      crossOrigin: 'anonymous',
      preload: 'auto',
    },
    // 缩略图进度条：用 Artplayer 5 官方 thumbnails 选项，
    // 替换此前无效的 art.template.ingestedThumbnailCues 伪代码。
    ...(buildThumbnails() || {}),
    settings: buildSettings(),
    contextmenu: [
      {
        html: '标记此刻为章节',
        click() {
          emit('chapter-mark', art.currentTime)
        },
      },
      {
        html: '截图',
        click() {
          art.screenshot()
        },
      },
      // 合并播放页专属菜单（如"生成 GIF"），click 接收 art 实例
      ...props.extraContextmenu.map((item) => ({
        html: item.html,
        click() {
          item.click(art)
        },
      })),
    ],
    controls: [
      {
        name: 'mark-chapter',
        position: 'right',
        html: '<i class="art-icon">📍</i>',
        tooltip: '标记此刻',
        click() {
          emit('chapter-mark', art.currentTime)
        },
      },
    ],
  })

  // 加载外挂字幕（Artplayer 5 动态挂载必须走 subtitle.switch()：
  // 直接 art.subtitle = {...} 会覆盖组件实例，fetch 永不发生、字幕静默失效）
  if (props.subtitleUrl) {
    applySubtitle(props.subtitleUrl)
  }

  art.on('ready', () => {
    emit('ready', art)
  })

  art.on('video:timeupdate', () => {
    emit('timeupdate', art.currentTime)
  })

  art.on('video:screenshot', ({ dataURL }) => {
    emit('screenshot', dataURL)
  })

  // 播放错误（含 HLS 致命错误）→ 通知父组件触发连接胶囊重连态
  art.on('error', (e) => {
    emit('error', e)
  })

  // 播放结束 → 父组件据系列连播自动播放下一部
  art.on('video:ended', () => {
    emit('ended')
  })
}

// 构建 Artplayer 缩略图进度条配置（官方 thumbnails API）
const buildThumbnails = () => {
  const s = props.spriteMeta
  if (!s || !s.sprite_url) return false
  const url = /^https?:\/\//i.test(s.sprite_url)
    ? s.sprite_url
    : `${getServerBaseUrl()}${s.sprite_url}`
  return {
    url,
    number: s.count,
    column: s.cols,
    width: s.thumb_width,
    height: s.thumb_height,
  }
}

// 暴露 art 实例方法给父组件
defineExpose({
  art: () => art,
  seek: (t) => {
    if (art) art.currentTime = t
  },
  toggle: () => {
    if (art) art.toggle()
  },
  screenshot: () => {
    if (art) art.screenshot()
  },
  getCurrentTime: () => (art ? art.currentTime : 0),
  // v3.5: 音轨/画质切换
  switchAudioTrack,
  switchQuality,
  getHls: () => hls,
  destroy: () => {
    if (art) art.destroy(false)
    if (hls) hls.destroy()
    art = null
    hls = null
  },
})

// 监听 URL 变化重新初始化
watch(
  () => props.url,
  async (newUrl) => {
    if (newUrl) {
      await nextTick()
      initArtplayer(newUrl)
    }
  }
)

// 外挂字幕：播放器创建后父组件才异步拿到字幕列表，故监听 URL 变化动态加载，
// 不重建播放器（否则会打断播放/断点续播）。
// 外挂字幕：播放器创建后父组件才异步拿到字幕列表，故监听 URL 变化动态加载，
// 不重建播放器（否则会打断播放/断点续播）。
// 🔴 动态挂载必须走 art.subtitle.switch()——Artplayer 5.4 dist 无 set subtitle
//    拦截器，直接赋值会覆盖组件实例，导致字幕静默失效（2026-12-17 实测定位）。
const applySubtitle = (url) => {
  if (!art || !url) return
  art.subtitle.switch(url, {
    type: props.subtitleType || 'srt',
    encoding: 'utf-8',
    style: getSubtitleStyle(),
  })
}

watch(
  () => props.subtitleUrl,
  (url) => {
    if (url) applySubtitle(url)
  }
)

// v3.5: 监听音轨/画质/字幕URL变化，更新设置菜单
// 字幕异步加载：URL 到位后才需要显示「字幕样式」菜单项，故一并监听
watch(
  [() => props.audioTracks, () => props.qualities, () => props.subtitleUrl],
  () => {
    if (art) {
      art.setting.show = false
      // 重建 settings 需要重新初始化（Artplayer 限制）
      // 这里通过更新 art.setting 配置实现
      const newSettings = buildSettings()
      // Artplayer 5 支持 art.setting.update（如果可用）
      if (typeof art.setting.update === 'function') {
        art.setting.update(newSettings)
      }
    }
  },
  { deep: true }
)

onMounted(async () => {
  if (props.url) {
    await nextTick()
    initArtplayer(props.url)
  }
})

onUnmounted(() => {
  if (art) art.destroy(false)
  if (hls) hls.destroy()
})
</script>

<style scoped>
.artplayer-video {
  width: 100%;
  position: relative;
}

.artplayer-box {
  width: 100%;
  aspect-ratio: 16 / 9;
  max-height: 70vh;
  background: #000;
  border-radius: 8px;
  overflow: hidden;
}

.no-url {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: #000;
  border-radius: 8px;
}
</style>
