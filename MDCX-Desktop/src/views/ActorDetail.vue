<template>
  <div class="actor-detail" v-loading="loading">
    <el-button class="back-button" @click="router.back()">
      <el-icon><ArrowLeft /></el-icon>
      返回
    </el-button>

    <!--
      资料卡走通用 EntityHero（与 jav 演员页同一块）。
      原先那一堆彩色 el-tag 排成的元信息，换成 peach 那种「一行读数 + 右侧资料表」：
      信息一条没少（作品数/主演/共演/合并/cup/身高/年龄），只是不再用七种颜色抢视线。
      头像、订阅、检测新片、补充资料、修正名称、标签全部原地保留在槽里。
    -->
    <EntityHero
      v-if="actor"
      :name="actor.name"
      :kind-label="moduleLabel"
      :avatar="getActorAvatar(actor)"
      :meta="heroMeta"
      :facts="heroFacts"
      :links="heroLinks"
      :related="costars"
      related-label="同台演员"
      @pick-related="goCostar"
    >
      <template #portrait>
        <div class="profile-avatar" @click="triggerAvatarUpload" title="点击更换头像">
          <img :src="getActorAvatar(actor)" :alt="actor.name" @error="handleAvatarError">
          <div class="avatar-overlay">
            <el-icon><Camera /></el-icon>
            <span>更换</span>
          </div>
        </div>
      </template>

      <template #title>
        <div class="profile-name" @dblclick="copyActorName" title="双击复制演员名">{{ actor.name }}</div>
        <span v-if="actor.name_jp" class="profile-subtitle">{{ actor.name_jp }}</span>
      </template>

      <template #identity-extra>
        <!-- 合并来源：alias 去掉主名本身，让用户知道哪些演员被合并进来了 -->
        <div v-if="mergedFrom.length" class="profile-alias">
          <span class="alias-label">已合并 {{ mergedFrom.length }} 个别名：</span>
          <el-tag
            v-for="a in mergedFrom"
            :key="a"
            size="small"
            type="warning"
            effect="plain"
            class="alias-tag"
          >{{ a }}</el-tag>
          <el-tooltip content="这些旧名下的作品已与主名合并统计" placement="top">
            <el-icon class="alias-hint"><InfoFilled /></el-icon>
          </el-tooltip>
        </div>

        <div class="profile-actions">
          <el-button
            :type="subscribed ? 'warning' : 'primary'"
            :loading="subscribing"
            @click="toggleSubscribe"
          >
            <el-icon><StarFilled v-if="subscribed" /><Star v-else /></el-icon>
            {{ subscribed ? '已订阅' : '订阅' }}
          </el-button>
          <el-button v-if="subscribed" text @click="checkNewMovies" :loading="checking">
            <el-icon><Bell /></el-icon> 检测新片
          </el-button>
          <el-button text type="danger" size="small" @click="deleteAvatar" :loading="avatarDeleting">
            <el-icon><Delete /></el-icon> 删除头像
          </el-button>
          <el-button text type="primary" size="small" @click="scrapeProfile" :loading="scrapingProfile">
            <el-icon><MagicStick /></el-icon> 补充资料
          </el-button>
          <el-button text type="warning" size="small" @click="openFixNameDialog">
            <el-icon><Edit /></el-icon> 修正名称
          </el-button>
          <el-tag v-if="newMovieCount > 0" type="danger" effect="dark" size="small">
            {{ newMovieCount }} 部新片
          </el-tag>
        </div>

        <!-- 演员标签（v3.4 新增） -->
        <div class="profile-tags">
          <div class="tags-header">
            <span class="tags-title">演员标签</span>
            <el-button text size="small" @click="openTagDialog">
              <el-icon><Plus /></el-icon> 添加
            </el-button>
          </div>
          <div class="tags-list">
            <el-tag
              v-for="tag in actorTags"
              :key="tag.id"
              :color="tag.color"
              closable
              :effect="tag.color ? 'dark' : 'light'"
              @close="removeTag(tag)"
              class="actor-tag"
            >
              {{ tag.name }}
            </el-tag>
            <span v-if="!actorTags.length" class="tags-empty">暂无标签，点击"添加"创建（如"业界第一"/"传奇"）</span>
          </div>
        </div>
      </template>
    </EntityHero>
    <input
      ref="avatarInputRef"
      type="file"
      accept="image/jpeg,image/png,image/webp"
      style="display:none"
      @change="onAvatarFileChange"
    />

    <el-card class="movies-card">
      <template #header>
        <div class="card-header">
          <el-tabs v-model="activeTab" class="view-tabs" @tab-change="handleTabChange">
            <el-tab-pane label="作品列表" name="list" />
            <el-tab-pane label="时间线" name="timeline" />
          </el-tabs>
          <!-- 2026-12-11：全部 / 仅 LTX —— 只留这位演员名下的 LTX 番号 -->
          <el-radio-group
            v-if="supportsLtx && activeTab === 'list'"
            v-model="movieScope"
            size="small"
            class="scope-switch"
            @change="onScopeChange"
          >
            <el-radio-button label="all">全部</el-radio-button>
            <el-radio-button label="ltx">仅 LTX（{{ ltxTotal }}）</el-radio-button>
          </el-radio-group>
        </div>
      </template>

      <!-- 作品列表视图 -->
      <div v-if="activeTab === 'list'">
        <div class="movies-grid" v-loading="moviesLoading">
          <div v-for="movie in movies" :key="movie.id" class="movie-card" @click="goDetail(movie.id)">
            <div class="movie-cover">
              <img :src="getMovieCover(movie)" :alt="movie.code" @error="(e) => handleCoverError(e, movie)">
              <div class="movie-badges">
                <span v-if="movie.is_starring" class="movie-badge starring">主演</span>
                <span v-else class="movie-badge co-star">共演</span>
                <span v-for="b in movieBadges(movie)" :key="b.text" class="movie-badge" :class="b.cls">{{ b.text }}</span>
              </div>
              <div class="movie-play">
                <el-icon size="36"><VideoPlay /></el-icon>
              </div>
            </div>
            <div class="movie-info">
              <div class="movie-code">{{ movie.code }}</div>
              <div class="movie-title">{{ movie.title || '未命名' }}</div>
              <div v-if="movie.release_date" class="movie-date">{{ movie.release_date }}</div>
            </div>
          </div>
          <el-empty v-if="!moviesLoading && !movies.length" description="暂无作品" />
        </div>

        <div v-if="listTotal > 0" class="pagination">
          <el-pagination
            v-model:current-page="page"
            :page-size="pageSize"
            :total="listTotal"
            layout="total, prev, pager, next"
            @current-change="loadMovies"
          />
        </div>
      </div>

      <!-- 时间线视图（v3.4 新增） -->
      <div v-else class="timeline-view" v-loading="timelineLoading">
        <div v-if="timeline && timeline.total > 0" class="timeline-content">
          <!-- 统计概览 -->
          <div class="timeline-summary">
            <el-tag type="primary">共 {{ timeline.total }} 部作品</el-tag>
            <el-tag v-if="timeline.year_range[0]" type="success">
              {{ timeline.year_range[0] }} - {{ timeline.year_range[1] }}
            </el-tag>
            <el-tag v-if="timeline.debut_year" type="warning">出道: {{ timeline.debut_year }}</el-tag>
            <el-tag v-if="timeline.years.length" type="info">活跃 {{ timeline.years.length }} 年</el-tag>
          </div>

          <!-- 年份柱状图（纯 CSS 实现） -->
          <div class="timeline-chart">
            <div
              v-for="y in timeline.years"
              :key="y.year"
              class="chart-bar-wrapper"
              :class="{ active: selectedYear === y.year }"
              @click="selectYear(y.year)"
            >
              <div class="chart-bar-count">{{ y.count }}</div>
              <div
                class="chart-bar"
                :style="{ height: barHeight(y.count) + '%' }"
                :title="`${y.year}年: ${y.count}部`"
              ></div>
              <div class="chart-bar-label">{{ y.year }}</div>
            </div>
          </div>
          <div class="chart-hint">点击柱子查看该年作品</div>

          <!-- 选中年份的作品列表 -->
          <div v-if="selectedYearDetails" class="year-movies">
            <div class="year-header">
              <span class="year-title">{{ selectedYearDetails.year }} 年</span>
              <el-tag>{{ selectedYearDetails.count }} 部</el-tag>
            </div>
            <div class="year-movies-grid">
              <div
                v-for="movie in selectedYearDetails.movies"
                :key="movie.id"
                class="movie-card-mini"
                @click="goDetail(movie.id)"
              >
                <div class="mini-cover">
                  <img :src="getMovieCover(movie)" :alt="movie.code" @error="(e) => handleCoverError(e, movie)">
                  <div class="movie-badges mini-badges">
                    <span v-for="b in movieBadges(movie)" :key="b.text" class="movie-badge" :class="b.cls">{{ b.text }}</span>
                  </div>
                </div>
                <div class="mini-info">
                  <div class="mini-code">{{ movie.code }}</div>
                  <div class="mini-title">{{ movie.title || '未命名' }}</div>
                  <div v-if="movie.release_date" class="mini-date">{{ movie.release_date }}</div>
                </div>
              </div>
            </div>
          </div>

          <!-- 未知年份作品 -->
          <div v-if="timeline.unknown" class="year-movies unknown-year">
            <div class="year-header">
              <span class="year-title">未知年份</span>
              <el-tag type="info">{{ timeline.unknown.count }} 部</el-tag>
            </div>
            <div class="year-movies-grid">
              <div
                v-for="movie in timeline.unknown.movies"
                :key="movie.id"
                class="movie-card-mini"
                @click="goDetail(movie.id)"
              >
                <div class="mini-cover">
                  <img :src="getMovieCover(movie)" :alt="movie.code" @error="(e) => handleCoverError(e, movie)">
                  <div class="movie-badges mini-badges">
                    <span v-for="b in movieBadges(movie)" :key="b.text" class="movie-badge" :class="b.cls">{{ b.text }}</span>
                  </div>
                </div>
                <div class="mini-info">
                  <div class="mini-code">{{ movie.code }}</div>
                  <div class="mini-title">{{ movie.title || '未命名' }}</div>
                </div>
              </div>
            </div>
          </div>
        </div>
        <el-empty v-else description="暂无作品时间线数据" />
      </div>
    </el-card>

    <!-- 修正名称对话框 -->
    <el-dialog v-model="showFixNameDialog" title="修正演员名称" width="460px" :close-on-click-modal="false">
      <el-form @submit.prevent="fixName">
        <el-form-item label="当前名称">
          <span class="current-name">{{ actor?.name }}</span>
        </el-form-item>
        <el-form-item label="修正名称">
          <el-input
            v-model="fixNameForm.new_name"
            placeholder="请输入正确的演员名"
            maxlength="50"
            show-word-limit
            autofocus
          />
        </el-form-item>
        <el-form-item label="其他名称">
          <el-input
            v-model="fixNameForm.alias"
            placeholder="艺名/别名（可选，留空则自动填旧名）"
            maxlength="200"
            show-word-limit
          />
        </el-form-item>
        <el-alert type="info" :closable="false" show-icon>
          <template #title>说明</template>
          <div class="fix-name-help">
            <p>• 输入正确名称后保存，系统会自动修正演员名</p>
            <p>• 如果该名称已存在，会自动合并到已有演员</p>
            <p>• 保存后可点击"补充资料"重新刮削头像和资料</p>
          </div>
        </el-alert>
      </el-form>
      <template #footer>
        <el-button @click="showFixNameDialog = false">取消</el-button>
        <el-button type="primary" :loading="fixingName" @click="fixName">保存修正</el-button>
      </template>
    </el-dialog>

    <!-- 添加标签对话框 -->
    <el-dialog v-model="showTagDialog" title="添加演员标签" width="420px">
      <el-form @submit.prevent="addTag">
        <el-form-item label="标签名">
          <el-input
            v-model="newTagName"
            placeholder='如"业界第一"/"传奇"/"国民老婆"'
            maxlength="50"
            show-word-limit
          />
        </el-form-item>
        <el-form-item label="颜色">
          <el-color-picker v-model="newTagColor" />
          <el-button text @click="newTagColor = ''">清除</el-button>
        </el-form-item>
        <el-form-item v-if="popularTags.length" label="热门">
          <div class="popular-tags">
            <el-tag
              v-for="pt in popularTags"
              :key="pt.name"
              class="popular-tag"
              @click="newTagName = pt.name"
            >
              {{ pt.name }} ({{ pt.usage_count }})
            </el-tag>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showTagDialog = false">取消</el-button>
        <el-button type="primary" :loading="tagAdding" @click="addTag">添加</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowLeft, VideoPlay, Star, StarFilled, Bell, Link, Plus, Camera, Delete, MagicStick, InfoFilled, Edit } from '@element-plus/icons-vue'
import { defaultAvatar, defaultCover, getActorAvatarUrl, getMovieCoverUrl, getMoviePosterUrl, getMovieThumbUrl, getFileProxyUrl, getMovieVersionBadges } from '@/utils/media'
import EntityHero from '@/components/base/EntityHero.vue'

const route = useRoute()
const router = useRouter()

// ---------- 模块检测 ----------
const MODULE_MAP = {
  'jav': 'jav', 'fc2': 'fc2', 'uncensored': 'uncensored',
  'western': 'western', 'pornhub': 'pornhub', 'chinese': 'chinese'
}
const moduleType = computed(() => {
  const seg = route.path.split('/')
  return MODULE_MAP[seg[1]] || 'jav'
})
const actorId = computed(() => route.params.id)

// ---------- 动态加载 API ----------
import * as commonApi from '@/api'
const apiRef = shallowRef(null)
async function getApi () {
  if (apiRef.value) return apiRef.value
  const name = moduleType.value
  const m = await import(`@/api/${name}.js`)
  let getActor, getActorMovies, getActorTimeline, getActorTags, addActorTag, deleteActorTag
  let checkActorNewMovies, uploadActorAvatar, deleteActorAvatar, scrapeActorProfile
  // 适配各模块 API 函数名差异，未定义时fallback到通用API
  const prefix = name.charAt(0).toUpperCase() + name.slice(1)
  // 单演员详情统一走通用端点 /actors/{id}?module={module}（actors.py 已支持全模块，避免各模块专属单 actor 端点缺失/不一致）
  getActor = commonApi.getActor
  // 🔴 2026-10-13：作品列表也必须走通用端点 /actors/{id}/movies?module={module}。
  //    模块专属端点（pornhub/chinese/fc2/western）返回的是 `{actor_id, movies:[...]}`，
  //    而本页 loadMovies 读的是 `res.items` / `res.total` ⇒ `res.items` 恒为 undefined
  //    ⇒ 作品列表永远显示"暂无作品"（时间线走通用端点所以一直正常）。
  //    通用端点返回 `{items,total,...}` 且每项带 module_type，封面才能经
  //    `/api/v1/<module>/movies/<id>/cover/file` 后端代理出图。
  getActorMovies = commonApi.getActorMovies
  getActorTimeline = m[`get${prefix}ActorTimeline`] || commonApi.getActorTimeline
  getActorTags = m[`get${prefix}ActorTags`] || commonApi.getActorTags
  addActorTag = m[`add${prefix}ActorTag`] || commonApi.addActorTag
  deleteActorTag = m[`delete${prefix}ActorTag`] || commonApi.deleteActorTag
  checkActorNewMovies = m[`check${prefix}ActorNewMovies`] || commonApi.checkActorNewMovies
  uploadActorAvatar = m[`upload${prefix}ActorAvatar`] || commonApi.uploadActorAvatar
  deleteActorAvatar = m[`delete${prefix}ActorAvatar`] || commonApi.deleteActorAvatar
  // 模块级演员资料补充刮削端点（/modules/{module}/actors/{id}/scrape-profile）；通用端点兜底
  scrapeActorProfile = m[`scrape${prefix}ActorProfile`] || commonApi.scrapeActorProfile || (async (id) => commonApi.api.post(`/modules/${name}/actors/${id}/scrape-profile`))
  apiRef.value = { getActor, getActorMovies, getActorTimeline, getActorTags, addActorTag, deleteActorTag, checkActorNewMovies, uploadActorAvatar, deleteActorAvatar, scrapeActorProfile }
  return apiRef.value
}
const loading = ref(false)
const moviesLoading = ref(false)
const actor = ref(null)
const movies = ref([])
const movieTotal = ref(0)
// 作品列表当前口径下的条数（用于分页）；全部/仅 LTX 切换时各算各的
const listTotal = ref(0)
// LTX 口径：名下 LTX 影片数（详情接口返回），>0 才显示「仅 LTX」切换
const ltxTotal = ref(0)
const movieScope = ref('all')
const supportsLtx = computed(() => moduleType.value === 'jav'
  && (ltxTotal.value > 0 || movieScope.value === 'ltx'))
const starringTotal = ref(0)
const coStarTotal = ref(0)
const page = ref(1)
const pageSize = ref(24)

// 合并来源：优先用后端返回的 merged_from；旧版后端只有 alias 时本地兜底解析
// （alias 里含主名自身，必须剔除，否则会出现「合并了自己」的假提示）
const mergedFrom = computed(() => {
  const a = actor.value
  if (!a) return []
  if (Array.isArray(a.merged_from)) return a.merged_from
  if (!a.alias) return []
  const self = String(a.name || '').trim().toLowerCase()
  return String(a.alias)
    .split(/[,，、;；|/／]+/)
    .map(s => s.trim())
    .filter(s => s && s.toLowerCase() !== self)
})

// ---------- 资料卡（EntityHero）的数据 ----------
// 模块显示名：同一块卡服务 5 个模块，得说清这位是哪个库的
const MODULE_LABEL = {
  jav: 'JAV 有码', fc2: 'FC2', uncensored: '无码',
  chinese: '中文', western: '欧美', pornhub: 'PORNHUB',
}
const moduleLabel = computed(() => MODULE_LABEL[moduleType.value] || moduleType.value)

// 同台演员：关联表为空的模块/演员返回空，整条带不渲染
const costars = ref([])
const loadCostars = async () => {
  costars.value = []
  try {
    const res = await commonApi.getActorCostars(
      actorId.value, { limit: 24, min_movies: 2 }, moduleType.value,
    )
    costars.value = (res.items || []).map(p => ({
      ...p,
      avatar: p.id ? getActorAvatarUrl({ id: p.id, module_type: moduleType.value }, moduleType.value) : '',
    }))
  } catch { costars.value = [] }
}
function goCostar (p) {
  if (p?.id) router.push(`/${moduleType.value}/actors/${p.id}`)
}

/** 元信息一行：读数性质的内容（作品数/主演/共演/身材），逐项判空 */
const heroMeta = computed(() => {
  const a = actor.value
  if (!a) return []
  const rows = [{ icon: 'film', value: movieTotal.value ?? 0, text: '部作品', strong: true }]
  if (starringTotal.value > 0) rows.push({ icon: 'star', value: starringTotal.value, text: '主演' })
  if (coStarTotal.value > 0) rows.push({ icon: 'user', value: coStarTotal.value, text: '共演' })
  if (mergedFrom.value.length) {
    rows.push({ icon: 'id-card', value: '含合并', text: `${mergedFrom.value.length} 个旧名` })
  }
  if (a.cup) rows.push({ icon: 'user', value: `${a.cup} Cup` })
  if (a.height) rows.push({ icon: 'ruler', value: `${a.height} cm` })
  if (a.age) rows.push({ icon: 'calendar', value: `${a.age} 岁` })
  // 2026-12-11：LTX 读数——这位名下有多少部高清无码，一眼可见
  if (ltxTotal.value > 0) rows.push({ icon: 'film', value: ltxTotal.value, text: '部 LTX' })
  return rows
})

/** 资料表（右栏）：档案字段，有值才有这一行 */
const heroFacts = computed(() => {
  const a = actor.value
  if (!a) return []
  const rows = []
  const push = (label, icon, value) => { if (value) rows.push({ label, icon, value: String(value) }) }

  push('生日', 'calendar', a.birth_date)
  push('星座', 'star', a.zodiac)
  push('出道年份', 'clock', a.debut_year)
  push('出生地', 'location', a.birthplace)
  const sizes = [a.bust, a.waist, a.hip].filter(v => v)
  if (sizes.length === 3) push('三围', 'ruler', `B${a.bust} · W${a.waist} · H${a.hip}`)
  else {
    push('胸围', 'ruler', a.bust)
    push('腰围', 'ruler', a.waist)
    push('臀围', 'ruler', a.hip)
  }
  // 时间线已加载时补一条活跃年份（该数据只在时间线端点里返回）
  const yr = timeline.value?.year_range
  if (yr && yr[0] && yr[1]) push('活跃年份', 'calendar-range', `${yr[0]} - ${yr[1]}`)
  if (a.hobby) rows.push({ label: '爱好', icon: 'heart', value: a.hobby, clip: true, title: a.hobby })
  if (a.intro) rows.push({ label: '简介', icon: 'id-card', value: a.intro, clip: true, title: a.intro })
  return rows
})

/** 外链：只取库里存下来的社交账号，不拼猜测的站点地址 */
const heroLinks = computed(() => {
  const sl = actor.value?.social_links
  if (!sl || typeof sl !== 'object') return []
  return Object.entries(sl)
    .filter(([, url]) => typeof url === 'string' && /^https?:\/\//i.test(url))
    .map(([platform, url]) => ({ label: socialLabel(platform), url, title: `${socialLabel(platform)} · ${url}` }))
})

// 视图切换
const activeTab = ref('list')

// 时间线（v3.4 新增）
const timeline = ref(null)
const timelineLoading = ref(false)
const selectedYear = ref(null)
const selectedYearDetails = computed(() => {
  if (!timeline.value || !selectedYear.value) return null
  return timeline.value.details.find(d => d.year === selectedYear.value) || null
})

// 演员标签（v3.4 新增）
const actorTags = ref([])
const showTagDialog = ref(false)
const newTagName = ref('')
const newTagColor = ref('')
const tagAdding = ref(false)
const popularTags = ref([])

// 订阅
const subscribed = ref(false)
const subscribing = ref(false)
const checking = ref(false)
const newMovieCount = ref(0)

// 补充资料（演员专属资料刮削）
const scrapingProfile = ref(false)
const scrapeProfile = async () => {
  if (!actor.value) return
  scrapingProfile.value = true
  try {
    const api = await getApi()
    const res = await api.scrapeActorProfile(actorId.value)
    const data = res.data || res
    if (data && data.status === 'not_found') {
      ElMessage.warning(`未找到 ${actor.value.name} 的资料`)
    } else if (data && data.status === 'no_update') {
      ElMessage.info(data.message || '资料已完整，无需补充')
    } else {
      ElMessage.success(`已补充 ${actor.value.name} 的资料`)
      await loadActor()
    }
  } catch (e) {
    ElMessage.error('补充资料失败：' + (e.response?.data?.detail || e.message))
  } finally {
    scrapingProfile.value = false
  }
}

// 修正名称
const showFixNameDialog = ref(false)
const fixingName = ref(false)
const fixNameForm = ref({ new_name: '', alias: '' })
function openFixNameDialog() {
  if (!actor.value) return
  fixNameForm.value = { new_name: '', alias: actor.value.alias || '' }
  showFixNameDialog.value = true
}
const fixName = async () => {
  const new_name = (fixNameForm.value.new_name || '').trim()
  if (!new_name) {
    ElMessage.warning('请输入修正后的名称')
    return
  }
  if (new_name === (actor.value?.name || '')) {
    ElMessage.warning('新名称与当前名称相同')
    return
  }
  fixingName.value = true
  try {
    const res = await commonApi.fixActorName(actorId.value, {
      new_name,
      alias: fixNameForm.value.alias,
      module: moduleType.value,
    })
    const data = res.data || res
    if (data.status === 'merged') {
      ElMessage.success(`已修正并合并到 "${data.merged_into_name}"（更新 ${data.movies_updated} 部影片）`)
      router.push(`/actor/${data.merged_into}`)
    } else {
      ElMessage.success(`已修正名称：${data.old_name} → ${data.new_name}`)
      showFixNameDialog.value = false
      await loadActor()
    }
  } catch (e) {
    ElMessage.error('修正失败：' + (e.response?.data?.detail || e.message))
  } finally {
    fixingName.value = false
  }
}

// 演员头像：有 avatar_url 直接加载/代理，无则走模块隔离端点(与后端 avatars/{module}/ 严格对齐)
function getActorAvatar(actor) {
  if (actor?.avatar_url) {
    if (/^https?:\/\//i.test(actor.avatar_url)) return actor.avatar_url
    return getFileProxyUrl(actor.avatar_url)
  }
  return getActorAvatarUrl(actor, moduleType.value)
}

// 影片封面：有 cover_url 直接加载/代理，无则走后端 API
function getMovieCover(actor) {
  if (actor?.cover_url) {
    if (/^https?:\/\//i.test(actor.cover_url)) return actor.cover_url
    return getFileProxyUrl(actor.cover_url)
  }
  return getMovieCoverUrl(actor)
}

// 版本标记：直接复用全局 getMovieVersionBadges（与 JAV 影片库完全同一套规则），
// 保证演员页看到的角标和影片库一致：
//   高清无码(LTX) / 中文高清无码 / 无码中文(UC) / 中文(-C) / 无码 / 破解 / 4K / 字幕(外挂SRT)
// 后端 /actors/{id}/movies 已返回 is_hd_uncensored、has_subtitle 等字段；
// 旧版只返回 id/code/title/封面 ⇒ 角标永远是空的。
const movieBadges = (movie) =>
  getMovieVersionBadges(movie).map(b => ({ text: b.text, cls: `v-${b.type}` }))

const handleAvatarError = (event) => {
  event.target.src = defaultAvatar(event.target.alt)
}

const handleCoverError = (event, movie) => {
  const img = event.target
  // 四级回退:cover_url代理 → API cover → poster → thumb → 占位图
  const stage = parseInt(img.dataset.cs || '0', 10)
  if (stage === 0) {
    img.dataset.cs = '1'
    img.src = getMovieCoverUrl(movie)
  } else if (stage === 1) {
    img.dataset.cs = '2'
    img.src = getMoviePosterUrl(movie)
  } else if (stage === 2) {
    img.dataset.cs = '3'
    img.src = getMovieThumbUrl(movie)
  } else {
    img.dataset.cs = '4'
    img.src = defaultCover(movie?.code)
  }
}

// 社交账号平台显示名（v3.4 新增）
const socialLabel = (platform) => {
  const map = {
    twitter: 'Twitter', instagram: 'Instagram', facebook: 'Facebook',
    youtube: 'YouTube', linkedin: 'LinkedIn', official: '官方网站',
  }
  return map[platform] || platform
}

// 柱状图高度百分比（v3.4 新增）
const barHeight = (count) => {
  if (!timeline.value || !timeline.value.years.length) return 0
  const max = Math.max(...timeline.value.years.map(y => y.count))
  return Math.max(8, (count / max) * 100)
}

const selectYear = (year) => {
  selectedYear.value = selectedYear.value === year ? null : year
}

const loadActor = async () => {
  loading.value = true
  try {
    const api = await getApi()
    const res = await api.getActor(actorId.value, moduleType.value)
    actor.value = res.actor || res
    movieTotal.value = res.movie_count || 0
    ltxTotal.value = res.ltx_movie_count || 0
  } catch (e) {
    console.error(e)
  } finally {
    loading.value = false
  }
}

const loadMovies = async () => {
  moviesLoading.value = true
  try {
    const api = await getApi()
    const res = await api.getActorMovies(actorId.value, {
      page: page.value,
      page_size: pageSize.value,
      ltx_only: movieScope.value === 'ltx' ? true : undefined
    }, moduleType.value)
    movies.value = res.items || []
    listTotal.value = res.total || 0
    if (typeof res.ltx_total === 'number') ltxTotal.value = res.ltx_total
    if (typeof res.starring_total === 'number') starringTotal.value = res.starring_total
    if (typeof res.co_star_total === 'number') coStarTotal.value = res.co_star_total
  } catch (e) {
    console.error(e)
  } finally {
    moviesLoading.value = false
  }
}

// 全部 / 仅 LTX：回到第一页重取（后端按 ltx_only 过滤）
function onScopeChange() {
  page.value = 1
  loadMovies()
}

// 加载时间线（v3.4 新增）
const loadTimeline = async () => {
  timelineLoading.value = true
  try {
    const api = await getApi()
    const res = await api.getActorTimeline(actorId.value, moduleType.value)
    timeline.value = res
    // 默认选中作品最多的年份
    if (res.years && res.years.length) {
      const top = [...res.years].sort((a, b) => b.count - a.count)[0]
      selectedYear.value = top.year
    }
  } catch (e) {
    console.error(e)
  } finally {
    timelineLoading.value = false
  }
}

// 标签管理（v3.4 新增）
const loadTags = async () => {
  try {
    const api = await getApi()
    const res = await api.getActorTags(actorId.value)
    actorTags.value = res || []
  } catch (e) {
    console.error(e)
  }
}

const loadPopularTags = async () => {
  try {
    const res = await (commonApi.getPopularActorTags?.({ limit: 20 }) || Promise.resolve({ items: [] }))
    popularTags.value = res?.items || []
  } catch (e) {
  }
}

const openTagDialog = () => {
  newTagName.value = ''
  newTagColor.value = ''
  showTagDialog.value = true
  if (!popularTags.value.length) {
    loadPopularTags()
  }
}

const addTag = async () => {
  if (!newTagName.value.trim()) {
    ElMessage.warning('请输入标签名')
    return
  }
  tagAdding.value = true
  try {
    const api = await getApi()
    const tag = await api.addActorTag(actorId.value, {
      name: newTagName.value.trim(),
      color: newTagColor.value || null,
    })
    actorTags.value.push(tag)
    newTagName.value = ''
    newTagColor.value = ''
    showTagDialog.value = false
    ElMessage.success('标签已添加')
  } catch (e) {
    ElMessage.error(e.response?.data?.detail || '添加失败')
  } finally {
    tagAdding.value = false
  }
}

const removeTag = async (tag) => {
  try {
    await ElMessageBox.confirm(`删除标签"${tag.name}"?`, '确认', { type: 'warning' })
    const api = await getApi()
    await api.deleteActorTag(actorId.value, tag.id)
    actorTags.value = actorTags.value.filter(t => t.id !== tag.id)
    ElMessage.success('标签已删除')
  } catch (e) {
    if (e !== 'cancel') ElMessage.error('删除失败')
  }
}

// 检查订阅状态
const checkSubscribed = async () => {
  try {
    const res = await (commonApi.listSubscriptions?.() || Promise.resolve({ items: [] }))
    const aid = Number(actorId.value)
    const found = (res.items || []).find(s => s.actor_id === aid)
    subscribed.value = !!found
    if (found) newMovieCount.value = found.new_movie_count || 0
  } catch (e) {
  }
}

const toggleSubscribe = async () => {
  subscribing.value = true
  try {
    const aid = Number(actorId.value)
    if (subscribed.value) {
      await commonApi.unsubscribeActor?.(aid)
      subscribed.value = false
      newMovieCount.value = 0
      ElMessage.success('已取消订阅')
    } else {
      await (commonApi.subscribeActor?.({ actor_id: aid, notify_new_movie: true }) || Promise.resolve())
      subscribed.value = true
      ElMessage.success('已订阅，有新片时将通知')
    }
  } catch (e) {
    ElMessage.error('操作失败')
  } finally {
    subscribing.value = false
  }
}

const checkNewMovies = async () => {
  checking.value = true
  try {
    const api = await getApi()
    const res = await api.checkActorNewMovies(actorId.value)
    newMovieCount.value = res.new_count || 0
    if (res.new_count > 0) {
      const cnCount = (res.new_movies || []).filter(m => m.upgrade_candidate).length
      const cnOnly = (res.new_movies || []).filter(m => m.is_chinese && !m.upgrade_candidate).length
      let msg = `检测到 ${res.new_count} 部新片`
      if (cnCount > 0) msg += `，其中 ${cnCount} 部中字版可替换本地旧版（到订阅页下载）`
      else if (cnOnly > 0) msg += `，其中 ${cnOnly} 部是中字版`
      ElMessage.success(msg)
    } else {
      ElMessage.info('暂无新片')
    }
  } catch (e) {
    ElMessage.error('检测失败')
  } finally {
    checking.value = false
  }
}

const goDetail = (id) => {
  router.push(`/${moduleType.value}/movies/${id}`)
}

// v4.1 C6: 双击复制演员名
const copyActorName = async () => {
  const name = actor.value?.name
  if (!name) return
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(name)
    } else {
      const ta = document.createElement('textarea')
      ta.value = name
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    ElMessage.success(`已复制演员名:${name}`)
  } catch (e) {
    ElMessage.error('复制失败，请手动选择文本')
  }
}

// 头像编辑
const avatarInputRef = ref(null)
const avatarUploading = ref(false)
const avatarDeleting = ref(false)

const triggerAvatarUpload = () => {
  avatarInputRef.value?.click()
}

const onAvatarFileChange = async (event) => {
  const file = event.target.files?.[0]
  if (!file) return
  const validTypes = ['image/jpeg', 'image/png', 'image/webp']
  if (!validTypes.includes(file.type)) {
    ElMessage.warning('仅支持 JPG/PNG/WebP 格式')
    event.target.value = ''
    return
  }
  if (file.size > 10 * 1024 * 1024) {
    ElMessage.warning('图片大小不能超过 10MB')
    event.target.value = ''
    return
  }
  avatarUploading.value = true
  try {
    const api = await getApi()
    await api.uploadActorAvatar(actorId.value, file)
    ElMessage.success('头像已更新')
    // 刷新头像缓存
    if (actor.value) {
      actor.value._avatar_ts = Date.now()
    }
    // 重新加载演员信息
    await loadActor()
  } catch (e) {
    ElMessage.error(e.response?.data?.detail || '上传失败')
  } finally {
    avatarUploading.value = false
    event.target.value = ''
  }
}

const deleteAvatar = async () => {
  try {
    await ElMessageBox.confirm('确定要删除当前头像吗？删除后将显示默认头像。', '确认', { type: 'warning' })
  } catch (e) {
    return
  }
  avatarDeleting.value = true
  try {
    const api = await getApi()
    await api.deleteActorAvatar(actorId.value)
    ElMessage.success('头像已删除')
    if (actor.value) {
      actor.value.avatar_url = null
      actor.value._avatar_ts = Date.now()
    }
  } catch (e) {
    ElMessage.error(e.response?.data?.detail || '删除失败')
  } finally {
    avatarDeleting.value = false
  }
}

// 切换 Tab 时懒加载（v3.4 新增）
const handleTabChange = (name) => {
  if (name === 'timeline' && !timeline.value) {
    loadTimeline()
  }
}

// ===== 组件复用修复 =====
// Vue Router 在同一路由层级切换参数（/jav/actors/322 → /jav/actors/123）时会复用组件实例，
// onMounted 只触发一次，若不 watch 路由参数变化，点开新演员仍显示上一个演员的信息。
const loadAll = () => {
  // 先清空全部状态，避免残留上一个演员的数据（特别是 timeline 懒加载缓存）
  actor.value = null
  movies.value = []
  movieTotal.value = 0
  listTotal.value = 0
  // 从 LTX 演员页进来（?ltx=1）→ 默认只看 LTX 番号；普通演员库进来 → 全部
  movieScope.value = String(route.query.ltx || '') === '1' ? 'ltx' : 'all'
  ltxTotal.value = 0
  page.value = 1
  timeline.value = null
  selectedYear.value = null
  actorTags.value = []
  subscribed.value = false
  newMovieCount.value = 0
  activeTab.value = 'list'
  loading.value = true
  loadActor()
  loadMovies()
  loadTags()
  checkSubscribed()
  loadCostars()
}

// 演员 ID 变化 → 整体重新加载
// keep-alive 缓存下组件切走后仍存活，route.params.id 会随新路由（影片详情也用 :id）变化，
// 误触发演员请求 → 404"演员不存在"弹窗。仅当前路由确为演员详情页时才重载。
watch(actorId, () => {
  if (!String(route.name || '').endsWith('ActorDetail')) return
  loadAll()
})

// 跨模块跳转（jav → fc2 等）→ 清空 API 缓存，避免用错模块的接口
watch(moduleType, () => {
  apiRef.value = null
})

onMounted(() => {
  loadAll()
})
</script>

<style scoped>
.actor-detail {
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.back-button {
  width: fit-content;
}

.profile-card,
.movies-card {
  border-radius: var(--radius-card, 10px);
  border: 1px solid var(--hairline, var(--border-color));
  box-shadow: var(--shadow-card);
}

.profile {
  display: flex;
  gap: 24px;
  align-items: center;
}

.profile-avatar {
  width: 140px;
  height: 140px;
  /* 刻意保留正圆，不套 14px：EntityHero 的默认 portrait 形状是 round，
     jav/fc2/chinese/pornhub/western 等演员页共用同一形状；只把本页改成圆角方块
     会让演员详情与其它 7 个演员页不一致。容器处理（hairline + shadow-card +
     bg-hover）已与 MovieDetail 的 .cover-wrap 对齐，仅圆角保留形状语义。 */
  border-radius: 50%;
  overflow: hidden;
  background: var(--bg-hover);
  border: 1px solid var(--hairline, var(--border-color));
  box-shadow: var(--shadow-card);
  flex-shrink: 0;
  position: relative;
  cursor: pointer;
}

.profile-avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.profile-avatar:hover .avatar-overlay {
  opacity: 1;
}

.avatar-overlay {
  position: absolute;
  inset: 0;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  opacity: 0;
  transition: opacity 0.2s;
  color: #fff;
  font-size: 13px;
}

.avatar-overlay .el-icon {
  font-size: 24px;
}

.profile-info {
  flex: 1;
  min-width: 0;
}

.profile-name {
  font-size: 27px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.25;
  color: var(--text-primary);
}

.profile-subtitle {
  margin-top: 6px;
  color: var(--text-secondary);
}

/* 合并来源别名 */
.profile-alias {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}

.profile-alias .alias-label {
  font-size: 14px;
  color: var(--warning-color);
  font-weight: 600;
}

.profile-alias .alias-tag {
  font-size: 13px;
}

.profile-alias .alias-hint {
  color: var(--text-placeholder);
  cursor: help;
}

.profile-meta {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 14px;
}

.profile-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 14px;
  flex-wrap: wrap;
}

.profile-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
  gap: 10px;
  margin-top: 18px;
  color: var(--text-primary);
}

.profile-grid span {
  display: block;
  color: var(--text-secondary);
  font-size: 12px;
  letter-spacing: 0.02em;
  margin-bottom: 2px;
}

.card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.card-header .scope-switch { flex-shrink: 0; margin-left: 12px; }

.count {
  color: var(--text-secondary);
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}

.movies-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
  gap: 20px;
  min-height: 260px;
}

.movie-card {
  cursor: pointer;
  border-radius: 12px;
  overflow: hidden;
  background: var(--bg-card);
  border: 1px solid var(--hairline, var(--border-color));
  box-shadow: var(--shadow-kpi);
  transition:
    transform 0.18s ease,
    box-shadow 0.18s ease,
    border-color 0.18s ease;
}

.movie-card:hover {
  transform: translateY(-3px);
  box-shadow: var(--shadow-pop);
  border-color: var(--card-border-hover);
}

.movie-cover {
  position: relative;
  height: 240px;
  background: var(--bg-hover);
}

.movie-cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

/* 版本标记：中文字幕/破解流出/无码（叠加封面右上角，醒目） */
.movie-badges {
  position: absolute;
  top: 6px;
  right: 6px;
  z-index: 2;
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px;
  pointer-events: none;
}

.movie-badge {
  font-size: 11px;
  font-weight: 700;
  line-height: 1;
  padding: 4px 6px;
  border-radius: 4px;
  color: #fff;
  letter-spacing: 1px;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.45);
}

.movie-badge.starring {
  background: #2ecc71;
}

.movie-badge.co-star {
  background: #7f8c8d;
}

.movie-badge.v-chinese {
  background: #e64545;
}

.movie-badge.v-leak {
  background: #9c27b0;
}

.movie-badge.v-uncensored {
  background: var(--accent);
}

.movie-badge.v-uc {
  background: #e67e22;
}

/* 高清无码（LTX）：与普通无码区分开，用蓝色 */
.movie-badge.v-hd {
  background: #3b82f6;
}

/* 外挂字幕（同目录 SRT）：青绿色，和「中文」硬字幕区分 */
.movie-badge.v-sub {
  background: #14b8a6;
}

.movie-badge.v-4k {
  background: #2ecc71;
}

.mini-badges {
  top: 3px;
  right: 3px;
  gap: 2px;
}

.mini-badges .movie-badge {
  font-size: 9px;
  padding: 2px 4px;
  border-radius: 3px;
}

.movie-play {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  background: rgba(0, 0, 0, 0.45);
  opacity: 0;
  transition: opacity 0.2s;
}

.movie-card:hover .movie-play {
  opacity: 1;
}

.movie-info {
  padding: 10px;
}

.movie-code {
  font-weight: 700;
  color: var(--accent);
  font-family: SFMono-Regular, Menlo, Consolas, monospace;
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.02em;
}

.movie-title {
  margin-top: 4px;
  color: var(--text-primary);
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.movie-date {
  margin-top: 4px;
  color: var(--text-secondary);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.pagination {
  display: flex;
  justify-content: center;
  margin-top: 20px;
}

/* v3.4 新增：社交账号 */
.profile-social {
  display: flex;
  gap: 12px;
  margin-top: 14px;
  flex-wrap: wrap;
}
.social-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--accent);
  font-size: 13px;
  text-decoration: none;
  padding: 4px 10px;
  border: 1px solid var(--hairline, var(--border-color));
  border-radius: var(--radius-ctl, 8px);
  background: var(--bg-hover);
  transition:
    background-color 0.18s ease,
    color 0.18s ease,
    border-color 0.18s ease;
}
.social-link:hover {
  background: var(--accent);
  color: #fff;
  border-color: var(--accent);
}

/* v3.4 新增：演员标签 */
.profile-tags {
  margin-top: 18px;
  padding-top: 14px;
  border-top: 1px dashed var(--hairline, var(--border-color));
}
.tags-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}
.tags-title {
  font-size: 12px;
  color: var(--text-secondary);
  font-weight: 600;
  letter-spacing: 0.02em;
}
.tags-list {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  align-items: center;
}
.actor-tag {
  margin: 0;
}
.tags-empty {
  color: var(--text-placeholder);
  font-size: 12px;
}
.popular-tags {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.popular-tag {
  cursor: pointer;
}

/* v3.4 新增：视图切换 Tab */
.view-tabs {
  flex: 1;
}
.view-tabs :deep(.el-tabs__header) {
  margin: 0;
}

/* v3.4 新增：时间线视图 */
.timeline-view {
  min-height: 300px;
}
.timeline-content {
  display: flex;
  flex-direction: column;
  gap: 20px;
}
.timeline-summary {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.timeline-chart {
  display: flex;
  align-items: flex-end;
  gap: 6px;
  height: 200px;
  padding: 12px 8px;
  background: var(--bg-hover);
  border-radius: var(--radius-card, 10px);
  border: 1px solid var(--hairline, var(--border-color));
  overflow-x: auto;
}
.chart-bar-wrapper {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: flex-end;
  min-width: 40px;
  height: 100%;
  cursor: pointer;
  padding: 0 2px;
  border-radius: 4px;
  transition: background-color 0.18s ease;
}
.chart-bar-wrapper:hover {
  background: var(--hover-layer);
}
.chart-bar-wrapper.active {
  background: color-mix(in srgb, var(--accent) 15%, transparent);
}
.chart-bar-count {
  font-size: 12px;
  color: var(--text-regular);
  margin-bottom: 4px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.chart-bar {
  width: 24px;
  background: linear-gradient(
    180deg,
    var(--accent) 0%,
    color-mix(in srgb, var(--accent) 55%, #fff) 100%
  );
  border-radius: 3px 3px 0 0;
  min-height: 8px;
  transition: height 0.3s;
}
.chart-bar-wrapper.active .chart-bar {
  background: linear-gradient(
    180deg,
    var(--warning-color) 0%,
    color-mix(in srgb, var(--warning-color) 55%, #fff) 100%
  );
}
.chart-bar-label {
  font-size: 11px;
  color: var(--text-placeholder);
  margin-top: 4px;
  font-variant-numeric: tabular-nums;
}
.chart-hint {
  text-align: center;
  color: var(--text-placeholder);
  font-size: 12px;
  margin-top: -8px;
}

/* 时间线年份作品列表 */
.year-movies {
  border-top: 1px solid var(--hairline, var(--border-color));
  padding-top: 16px;
}
.year-header {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
}
.year-title {
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
}
.unknown-year .year-title {
  color: var(--text-placeholder);
}
.year-movies-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
  gap: 12px;
}
.movie-card-mini {
  display: flex;
  gap: 8px;
  padding: 8px;
  border: 1px solid var(--hairline, var(--border-color));
  border-radius: 12px;
  background: var(--bg-card);
  box-shadow: var(--shadow-kpi);
  cursor: pointer;
  transition:
    transform 0.18s ease,
    box-shadow 0.18s ease,
    border-color 0.18s ease;
}
.movie-card-mini:hover {
  transform: translateY(-3px);
  box-shadow: var(--shadow-pop);
  border-color: var(--card-border-hover);
}
.mini-cover {
  position: relative;
  width: 60px;
  height: 80px;
  flex-shrink: 0;
  border-radius: 4px;
  overflow: hidden;
  background: var(--bg-hover);
}
.mini-cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.mini-info {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  justify-content: center;
}
.mini-code {
  font-weight: 700;
  color: var(--accent);
  font-family: SFMono-Regular, Menlo, Consolas, monospace;
  font-variant-numeric: tabular-nums;
  font-size: 13px;
}
.mini-title {
  margin-top: 2px;
  color: var(--text-secondary);
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
.mini-date {
  margin-top: 2px;
  color: var(--text-placeholder);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}
.current-name {
  font-size: 16px;
  color: var(--warning-color);
  font-weight: 500;
}
.fix-name-help {
  font-size: 12px;
  line-height: 1.8;
  color: var(--text-secondary);
  margin-top: 4px;
}
.fix-name-help p {
  margin: 2px 0;
}
</style>
