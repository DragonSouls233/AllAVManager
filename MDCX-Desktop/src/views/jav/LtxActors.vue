<template>
  <div class="ltx-actors">
    <header class="page-hdr">
      <div class="hdr-l">
        <h2>JAV · LTX 演员</h2>
        <div class="sub">
          只列出名下有 <b>LTX（高清无码）</b> 影片的演员 ·
          共 <b>{{ total }}</b> 位
          <span v-if="keyword"> · 搜索「{{ keyword }}」</span>
        </div>
      </div>
      <div class="hdr-r">
        <el-input
          v-model="keyword"
          placeholder="搜索演员..."
          clearable
          style="width: 260px"
          @keyup.enter="search"
          @clear="search"
        >
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-button type="primary" @click="search">搜索</el-button>
        <el-button plain @click="router.push('/jav/ltx')">LTX 影片库</el-button>
        <el-button plain @click="router.push('/jav/ltx-gap')">LTX 补全</el-button>
      </div>
    </header>

    <div class="filter-bar">
      <el-radio-group v-model="movieCountFilter" size="small" @change="onFilterChange">
        <el-radio-button label="all">全部</el-radio-button>
        <el-radio-button label="multi">多部 LTX</el-radio-button>
        <el-radio-button label="single">仅 1 部</el-radio-button>
      </el-radio-group>
      <div class="threshold" v-if="movieCountFilter !== 'all'">
        <span class="muted">多部阈值</span>
        <el-input-number
          v-model="minMoviesForFilter"
          :min="1"
          :max="20"
          :step="1"
          size="small"
          controls-position="right"
          @change="onFilterChange"
        />
        <span class="muted">部</span>
      </div>
      <div class="threshold">
        <span class="muted">身高</span>
        <el-select
          v-model="heightBand"
          size="small"
          clearable
          placeholder="全部身高"
          style="width: 140px"
          @change="onFilterChange"
        >
          <el-option label="140-149cm" value="140_149" />
          <el-option label="150-155cm" value="150_155" />
          <el-option label="156-159cm" value="156_159" />
          <el-option label="160-165cm" value="160_165" />
          <el-option label="166-169cm" value="166_169" />
          <el-option label="170-175cm" value="170_175" />
          <el-option label="176-190cm" value="176_190" />
          <el-option label="未知身高" value="unknown" />
        </el-select>
      </div>
      <span class="grow" />
      <span class="muted">按 LTX 影片数降序</span>
    </div>

    <div class="actors-grid" v-loading="loading">
      <div
        v-for="actor in actors"
        :key="actor.id"
        class="actor-card"
        @click="goActorDetail(actor)"
      >
        <div class="actor-avatar">
          <img :src="getAvatarSrc(actor)" :alt="actor.name" @error="handleAvatarError">
        </div>
        <div class="actor-info">
          <div class="actor-name">{{ actor.name }}</div>
          <div class="actor-movies">
            <span class="ltx-num">{{ actor.ltx_count || 0 }}</span> 部 LTX
            <span v-if="actor.height"> · {{ actor.height }}cm</span>
          </div>
          <div class="actor-sub">总 {{ actor.movie_count || 0 }} 部</div>
          <el-tag v-if="mergedOf(actor).length" size="small" type="warning" effect="plain" class="merged-tag">
            含 {{ mergedOf(actor).length }} 个旧名
          </el-tag>
        </div>
      </div>
      <el-empty v-if="!loading && !actors.length" description="没有符合条件的 LTX 演员" />
    </div>

    <div class="pagination-wrap" v-if="total > pageSize">
      <el-pagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :total="total"
        :page-sizes="[60, 120, 240]"
        layout="total, sizes, prev, pager, next"
        @size-change="handleSizeChange"
        @current-change="loadActors"
      />
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Search } from '@element-plus/icons-vue'
import defaultAvatar from '@/assets/default-avatar.png'
import { getAvatarSrc } from '@/utils/media'
import { getJavActors } from '@/api/jav'

const router = useRouter()

const keyword = ref('')
const loading = ref(false)
const actors = ref([])
const page = ref(1)
const pageSize = ref(60)
const total = ref(0)

// 本页默认「全部」（≥1 部 LTX 即列出），与演员库的「多作品」默认值不同
const movieCountFilter = ref('all')
const minMoviesForFilter = ref(2)
const heightBand = ref('')

function mergedOf(actor) {
  if (!actor) return []
  if (Array.isArray(actor.merged_from)) return actor.merged_from
  if (!actor.alias) return []
  const self = String(actor.name || '').trim().toLowerCase()
  return String(actor.alias)
    .split(/[,，、;；|/／]+/)
    .map((s) => s.trim())
    .filter((s) => s && s.toLowerCase() !== self)
}

async function loadActors() {
  loading.value = true
  try {
    const res = await getJavActors({
      search: keyword.value || undefined,
      movie_count_filter: movieCountFilter.value,
      min_movies: minMoviesForFilter.value,
      height_band: heightBand.value || undefined,
      ltx_only: true,
      page: page.value,
      page_size: pageSize.value,
    })
    if (Array.isArray(res)) {
      actors.value = res
      total.value = res.length
    } else {
      actors.value = res.items || []
      total.value = res.total || 0
    }
  } catch (e) {
    ElMessage.error('加载 LTX 演员失败: ' + (e.message || e))
  } finally {
    loading.value = false
  }
}

function search() {
  page.value = 1
  loadActors()
}

function onFilterChange() {
  page.value = 1
  loadActors()
}

function handleSizeChange(val) {
  pageSize.value = val
  page.value = 1
  loadActors()
}

// 详情页带上 ltx=1：默认就停在「仅 LTX」，只看到名下 LTX 番号
function goActorDetail(actor) {
  router.push({ path: `/jav/ltx-actors/${actor.id}`, query: { ltx: '1' } })
}

function handleAvatarError(e) {
  e.target.src = defaultAvatar(e.target.alt || '?')
}

onMounted(loadActors)
</script>

<style scoped>
.ltx-actors { padding: 20px; }
.page-hdr { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; margin-bottom: 14px; flex-wrap: wrap; }
.page-hdr h2 { margin: 0 0 4px; font-size: 18px; color: var(--text-primary); }
.page-hdr .sub { font-size: 12px; color: var(--text-secondary); }
.page-hdr .sub b { color: var(--text-primary); }
.hdr-r { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.filter-bar { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }
.threshold { display: flex; align-items: center; gap: 6px; }
.grow { flex: 1; }
.muted { color: var(--text-secondary); font-size: 12px; }
.actors-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 18px; }
.actor-card { cursor: pointer; text-align: center; padding: 14px 12px 12px; border: 1px solid var(--hairline, var(--border-color)); border-radius: 14px; background: var(--bg-card); box-shadow: var(--shadow-kpi); transition: transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease; }
.actor-card:hover { transform: translateY(-3px); border-color: var(--card-border-hover); box-shadow: var(--shadow-card); }
.actor-avatar { width: 112px; height: 112px; margin: 0 auto 10px; border-radius: 50%; overflow: hidden; background: var(--bg-hover); box-shadow: 0 4px 14px -6px rgba(16,24,40,0.35); }
.actor-avatar img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform 0.3s ease; }
.actor-card:hover .actor-avatar img { transform: scale(1.05); }
.actor-name { font-size: 14px; font-weight: 600; color: var(--text-primary); }
.actor-movies { font-size: 12px; color: var(--text-secondary); }
.actor-movies .ltx-num { color: #d4a017; font-weight: 700; font-size: 13px; }
.actor-sub { font-size: 11px; color: #999; margin-top: 2px; }
.merged-tag { margin-top: 6px; }
.pagination-wrap { margin-top: 20px; display: flex; justify-content: center; }
</style>
