<template>
  <div class="module-actors">
    <div class="toolbar">
      <el-input v-model="keyword" placeholder="搜索 PORNHub 演员..." clearable style="width: 300px">
        <template #prefix><el-icon><Search /></el-icon></template>
      </el-input>
      <el-button type="primary" @click="searchActors">搜索</el-button>
      <el-button :loading="batchScraping" @click="batchScrape">批量增强刮削</el-button>
      <!--
        🔴 2026-10-14 补：原先演员库**没有任何头像刮削入口**，
        用户只能进详情页逐个点。后端 `POST /pornhub/actors/batch/download-avatars`
        与 api/store 封装（batchDownloadAvatars）**早就齐了**，只是 views 里零处调用
        ⇒ 纯粹漏了 UI。这里加一个独立按钮，不改动原有「批量增强刮削」入口。
      -->
      <el-button
        type="success"
        plain
        :loading="avatarScraping"
        @click="batchDownloadAvatars"
      >批量下载头像</el-button>
      <!--
        🔴 2026-10-15 补：从 PornSimilarityPlatform(models.db) 同步演员主页 URL。
        后端 POST /pornhub/actors/backfill-urls 已就绪，只补 profile_url 为空的演员，
        幂等：PSP 以后新增模特，点一次即可增量补齐。同样是独立按钮，不动原有入口。
      -->
      <el-button
        type="warning"
        plain
        :loading="urlSyncing"
        @click="syncActorUrls"
      >同步主页URL</el-button>
      <!--
        🔴 2026-12-01 补：同步进来的主页 URL 里有大量「显示名直填」的假 slug
        （`/model/Abby Lovee7/videos` 含空格、`/model/798DS/videos` 含大写），
        直接请求必 404，表现就是「演员不存在」。这里做离线规范化：
        小写连字符化 + 去外部库防重名尾号 + 非 pornhub 域名清空。
        先 dry_run 出方案给用户确认，再落库。
      -->
      <el-button
        type="danger"
        plain
        :loading="urlFixing"
        @click="fixActorUrls"
      >修复主页URL</el-button>

      <!-- 身份过滤（2026-12-02）：PornHub 用 /pornstar/ 与 /model/ 区分职业与素人 -->
      <el-select
        v-model="performerType"
        size="small"
        style="width: 120px"
        @change="onPerformerTypeChange"
      >
        <el-option label="全部身份" value="" />
        <el-option label="职业演员" value="pornstar" />
        <el-option label="认证模特" value="model" />
        <el-option label="未知" value="unknown" />
      </el-select>

      <!-- 视图切换（2026-12-01，对齐 peach 0.64 的「索引页可切可排序表格」）：
           演员上千时卡片翻页效率很低，表格一屏能看 50 行且可按作品数/名字/入库时间排序。
           选择记在 localStorage，下次进来保持。 -->
      <div class="view-toggle">
        <button
          class="view-btn" :class="{ active: viewMode === 'card' }"
          title="卡片视图" @click="setViewMode('card')"
        >卡片</button>
        <button
          class="view-btn" :class="{ active: viewMode === 'table' }"
          title="表格视图（可排序）" @click="setViewMode('table')"
        >表格</button>
      </div>
    </div>

    <!-- 国籍选择 TAB：国籍 = 扫描时记录的媒体根下顶级文件夹名（如 N:\澳大利亚\xxx → 澳大利亚） -->
    <div class="nationality-tabs">
      <span class="nat-label">国籍</span>
      <button
        class="nat-tab"
        :class="{ active: !store.actorNationality }"
        @click="selectNationality('')"
      >全部<span v-if="allTotal" class="nat-count">{{ allTotal }}</span></button>
      <button
        v-for="n in sortedNationalities"
        :key="n.nationality"
        class="nat-tab"
        :class="{ active: store.actorNationality === n.nationality }"
        @click="selectNationality(n.nationality)"
      >{{ n.nationality }}<span class="nat-count">{{ n.count }}</span></button>
      <span v-if="!natLoading && !nationalities.length" class="nat-empty">
        暂无国籍数据，请先扫描影片
      </span>
    </div>

    <div v-if="viewMode === 'card'" class="actors-grid" v-loading="loading || natLoading">
      <div v-for="actor in actors" :key="actor.id" class="actor-card" @click="goActorDetail(actor.id)">
        <div class="actor-avatar">
          <img :src="getAvatarSrc(actor)" alt="" @error="handleAvatarError">
        </div>
        <div class="actor-info">
          <div class="actor-name">{{ actor.name }}</div>
          <div class="actor-movies">{{ actor.movie_count }} 部作品</div>
          <div v-if="actor.total_views" class="actor-views">▶ {{ formatViews(actor.total_views) }}</div>
          <div v-if="actor.nationality" class="actor-nationality">
            <el-tag size="mini" type="info">{{ actor.nationality }}</el-tag>
          </div>
          <div v-if="actor.performer_type && actor.performer_type !== 'unknown'" class="actor-type">
            <el-tag size="mini" :type="actor.performer_type === 'pornstar' ? 'success' : 'warning'">
              {{ actor.performer_type === 'pornstar' ? '职业' : '素人' }}
            </el-tag>
          </div>
          <div v-if="actor.hotmap" class="actor-board">
            <a @click.stop="goHotMap(actor)">榜单 #{{ actor.hotmap.rank }}</a>
          </div>
          <div v-if="actor.profile_status" class="actor-status">
            <el-tag size="mini" :type="profileStatusType(actor.profile_status)">{{ profileStatusText(actor.profile_status) }}</el-tag>
          </div>
          <div v-if="actor.completeness && Object.keys(actor.completeness).length" class="actor-completeness">
            <el-tag v-for="(val, key) in actor.completeness" :key="key" :size="'mini'" :type="val ? 'success' : 'info'" style="margin: 1px">
              {{ completenessLabel(key) }}
            </el-tag>
          </div>
        </div>
      </div>
      <el-empty v-if="!loading && !actors.length" description="暂无 PORNHub 演员，请先扫描影片" />
    </div>

    <!-- 表格视图：与卡片同一份数据（store.loadActors），只是排版和排序入口不同 -->
    <el-table
      v-else
      v-loading="loading || natLoading"
      :data="actors"
      size="small"
      class="actor-table"
      :default-sort="{ prop: store.actorSortBy, order: store.actorSortDir === 'asc' ? 'ascending' : 'descending' }"
      @sort-change="onSortChange"
      @row-dblclick="(row) => goActorDetail(row.id)"
    >
      <el-table-column label="演员" min-width="220">
        <template #default="{ row }">
          <div class="cell-actor">
            <img class="cell-avatar" :src="getAvatarSrc(row)" alt="" @error="handleAvatarError">
            <div class="cell-meta">
              <a class="cell-name" @click="goActorDetail(row.id)">{{ row.name }}</a>
              <span v-if="row.alias" class="cell-alias">{{ row.alias }}</span>
            </div>
          </div>
        </template>
      </el-table-column>
      <el-table-column label="国籍" width="110">
        <template #default="{ row }">
          <el-tag v-if="row.nationality" size="mini" type="info">{{ row.nationality }}</el-tag>
          <span v-else class="dim">—</span>
        </template>
      </el-table-column>
      <el-table-column label="身份" width="100">
        <template #default="{ row }">
          <el-tag
            v-if="row.performer_type && row.performer_type !== 'unknown'"
            size="mini"
            :type="row.performer_type === 'pornstar' ? 'success' : 'warning'"
          >{{ row.performer_type === 'pornstar' ? '职业' : '素人' }}</el-tag>
          <span v-else class="dim">未知</span>
        </template>
      </el-table-column>
      <el-table-column label="作品数" prop="movie_count" width="110" align="right" sortable="custom" />
      <el-table-column label="资料状态" width="110">
        <template #default="{ row }">
          <el-tag v-if="row.profile_status" size="mini" :type="profileStatusType(row.profile_status)">
            {{ profileStatusText(row.profile_status) }}
          </el-tag>
          <span v-else class="dim">—</span>
        </template>
      </el-table-column>
      <el-table-column label="来源" width="90">
        <template #default="{ row }">
          <el-tag size="mini" :type="row.source === 'scraper' ? 'success' : 'info'">
            {{ sourceText(row.source) }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column label="榜单" width="120">
        <template #default="{ row }">
          <a
            v-if="row.hotmap" class="board-rank" :title="`${row.hotmap.date} 第 ${row.hotmap.rank} 名`"
            @click="goHotMap(row)"
          >#{{ row.hotmap.rank }}</a>
          <span v-else class="dim">未在榜</span>
        </template>
      </el-table-column>
      <el-table-column label="入库时间" prop="created_at" width="170" sortable="custom">
        <template #default="{ row }">
          <span class="dim">{{ formatTime(row.created_at) }}</span>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="130" align="right">
        <template #default="{ row }">
          <el-button text size="mini" @click="goActorDetail(row.id)">详情</el-button>
          <a
            v-if="row.profile_url" class="cell-link" :href="row.profile_url"
            target="_blank" rel="noopener noreferrer"
          >主页</a>
        </template>
      </el-table-column>
    </el-table>

    <el-empty
      v-if="viewMode === 'table' && !loading && !actors.length"
      description="暂无 PORNHub 演员，请先扫描影片"
    />

    <!-- 🔴 2026-10-13：本页原先缺分页组件，832 位演员只能看到前 24 位、无法翻页 -->
    <div class="actors-pagination" v-if="store.actorTotal > 0">
      <el-pagination
        v-model:current-page="store.actorPage"
        v-model:page-size="store.actorPageSize"
        :page-sizes="[24, 48, 96, 192, 480]"
        :total="store.actorTotal"
        layout="total, sizes, prev, pager, next"
        @current-change="onActorPageChange"
        @size-change="onActorPageSizeChange"
      />
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { usePornhubStore } from '@/stores/pornhub'
import { ElMessage, ElMessageBox } from 'element-plus'
import { getAvatarSrc } from '@/utils/media'
import { scrapeAllPornhubActorProfilesEnhanced, pornhubBackfillUrls, verifyPornhubActorUrls } from '@/api/pornhub'

const router = useRouter()
const route = useRoute()
const store = usePornhubStore()
const keyword = ref('')
const loading = ref(false)
const batchScraping = ref(false)
const avatarScraping = ref(false)
const urlSyncing = ref(false)
const urlFixing = ref(false)
const actors = ref([])

// 视图模式：card | table（2026-12-01 新增，来自 peach 的索引页表格）
const VIEW_KEY = 'pornhub.actors.viewMode'
const viewMode = ref(localStorage.getItem(VIEW_KEY) === 'table' ? 'table' : 'card')

function setViewMode(mode) {
  if (viewMode.value === mode) return
  viewMode.value = mode
  localStorage.setItem(VIEW_KEY, mode)
}

// 身份过滤：pornstar(职业) / model(素人) / unknown
const performerType = ref(store.actorPerformerType || '')
function onPerformerTypeChange() {
  store.actorPerformerType = performerType.value
  store.actorPage = 1
  loadActors()
}

// el-table 自定义排序 → 后端 sort_by/sort_dir 白名单只有这三个字段
const SORTABLE = { movie_count: 'movie_count', name: 'name', created_at: 'created_at' }
function onSortChange({ prop, order }) {
  const col = SORTABLE[prop] || 'movie_count'
  store.actorSortBy = col
  store.actorSortDir = order === 'ascending' ? 'asc' : 'desc'
  store.actorPage = 1          // 换排序回到第一页
  return loadActors()
}

// 国籍 TAB
const nationalities = ref([])
const natLoading = ref(false)
// 「全部」的人数：只在无任何筛选（无国籍、无关键词）时记录，避免随搜索词漂移
const allTotal = ref(0)

// 后端已按人数倒序，这里再兜一层排序，保证 TAB 顺序稳定
const sortedNationalities = computed(() =>
  [...nationalities.value].sort((a, b) => (b.count || 0) - (a.count || 0) ||
    String(a.nationality).localeCompare(String(b.nationality), 'zh'))
)

async function loadNationalityTabs() {
  natLoading.value = true
  try {
    const list = await store.loadNationalities()
    nationalities.value = Array.isArray(list) ? list : []
  } catch (e) {
    nationalities.value = []
  } finally {
    natLoading.value = false
  }
}

function selectNationality(nat) {
  if (store.actorNationality === nat) return
  store.actorNationality = nat
  // 换国籍必须回第一页，否则会停在第 N 页而看不到该国籍的演员
  store.actorPage = 1
  loadActors()
}

async function loadActors() {
  loading.value = true
  try {
    store.actorSearch = keyword.value
    actors.value = await store.loadActors()
    if (!store.actorNationality && !keyword.value) {
      allTotal.value = store.actorTotal
    }
  } finally {
    loading.value = false
  }
}

// 🔴 2026-10-14 修复「点第二页没反应」：
//   `loadActors()` 原先无条件执行 `store.actorPage = 1`，而 `onActorPageChange`
//   正好也调 `loadActors()` ⇒ 点第 2 页 → 页码刚被设成 2 → 立刻被重置回 1
//   → 又渲染第 1 页 ⇒ **看起来点了没反应**（死循环）。
//   正确做法：页码归 1 只发生在「筛选条件变化」时（换搜索词 / 换国籍 / 换每页条数），
//   翻页本身绝不能归 1。
function searchActors() {
  // 换搜索词回到第一页，否则会停在第 N 页而看不到结果
  store.actorPage = 1
  return loadActors()
}

// 分页：换页 / 换每页条数（2026-10-13 补齐分页组件，2026-10-14 修好换页失效）
function onActorPageChange() {
  loadActors()
}
function onActorPageSizeChange() {
  store.actorPage = 1
  loadActors()
}

async function batchScrape() {
  batchScraping.value = true
  try {
    await scrapeAllPornhubActorProfilesEnhanced()
    ElMessage.success('已启动批量演员资料/头像刮削（后台进行）')
  } catch (e) {
    ElMessage.error('启动失败')
  } finally {
    batchScraping.value = false
  }
}

// 批量下载头像（2026-10-14 新增 UI 入口，调用早已存在的后端接口）
// 后端是 BackgroundTasks 异步跑，接口立即返回 started ⇒ 只能提示"已启动"，
// 进度要看服务日志（logger.info「PORNHub 批量头像下载 完成: success=… failed=…」）。
async function syncActorUrls() {
  try {
    await ElMessageBox.confirm(
      '将从 PornSimilarityPlatform 的资料库同步每位演员的 PornHub 主页 URL' +
      '（只补齐缺失的，不会覆盖已有地址）。同步后演员详情页的「主页」链接可直接点击，' +
      '资料刮削也会直接使用该地址。是否继续？',
      '同步演员主页URL',
      { confirmButtonText: '开始同步', cancelButtonText: '取消', type: 'info' },
    )
  } catch {
    return  // 用户点了取消
  }

  urlSyncing.value = true
  try {
    const res = await pornhubBackfillUrls()
    const matched = res?.matched ?? 0
    const notFound = res?.not_found ?? 0
    if (matched > 0) {
      ElMessage.success(`已同步 ${matched} 位演员的主页URL`)
      setTimeout(() => loadActors(), 1500)
    } else if (res?.status === 'error') {
      ElMessage.error(`同步失败：${res.message || '外部资料库不可读'}`)
    } else {
      ElMessage.info(`没有需要同步的演员（未匹配 ${notFound} 位）`)
    }
  } catch (e) {
    ElMessage.error(`同步失败：${e?.message || e}`)
  } finally {
    urlSyncing.value = false
  }
}

// 修复主页 URL（2026-12-01 新增）
// 只做「形态」修正：小写连字符化、去外部库防重名尾号（Abby Lovee7 → abby-lovee）、
// 非 pornhub.com 域名清空。不发网络请求、不改演员名/作品数/头像。
// 修复后仍可能是「PornHub 上真没这个人」——那属于源站下架，只能靠刮削标 failed。
const URL_FIX_REASONS = {
  space_in_slug: 'URL 里含空格',
  uppercase_slug: 'slug 含大写',
  slug_normalized: 'slug 不合规',
  empty_url_rebuilt: '原本没主页，按名字补建',
  not_a_profile_path: '不是演员主页路径',
  rebuilt: '重新拼接',
}

async function fixActorUrls() {
  if (urlFixing.value) return
  urlFixing.value = true
  let plan = null
  try {
    plan = await verifyPornhubActorUrls({ dry_run: true })
  } catch (e) {
    urlFixing.value = false
    ElMessage.error('分析失败，无法读取演员库')
    return
  }

  const stats = plan?.stats || {}
  if (!plan?.changes_total) {
    urlFixing.value = false
    ElMessage.success('所有演员的主页 URL 形态都已正常，无需修复')
    return
  }

  const lines = Object.entries(plan?.reasons || {})
    .filter(([k]) => k !== 'ok')
    .sort((a, b) => b[1] - a[1])
    .map(([k, v]) => {
      const label = k.startsWith('foreign_domain')
        ? `非 PornHub 域名（${k.split(':')[1] || '?'}）故清空`
        : (URL_FIX_REASONS[k] || k)
      return `· ${label}：${v} 位`
    })

  try {
    await ElMessageBox.confirm(
      `共 ${stats.total} 位演员：改写 ${stats.rewrite} 位、清空 ${stats.clear} 位、保持 ${stats.keep} 位。<br><br>` +
      `${lines.join('<br>')}<br><br>` +
      '只改主页 URL 并置为「待刮削」，不动演员名/作品数/头像。是否继续？',
      '修复主页URL',
      {
        confirmButtonText: '开始修复',
        cancelButtonText: '取消',
        type: 'warning',
        dangerouslyUseHTMLString: true,
      },
    )
  } catch {
    urlFixing.value = false
    return // 用户取消
  }

  try {
    const res = await verifyPornhubActorUrls({ dry_run: false })
    ElMessage.success(`已修复 ${res?.applied ?? 0} 位演员的主页 URL`)
    await loadActors()
  } catch (e) {
    ElMessage.error('修复失败')
  } finally {
    urlFixing.value = false
  }
}

async function batchDownloadAvatars() {
  try {
    await ElMessageBox.confirm(
      '将为**缺少头像**的演员批量下载头像（仅从 PornHub 资料页获取，不使用其他站点）。' +
      '任务在后台进行，数量较多时可能需要较长时间。是否继续？',
      '批量下载演员头像',
      { confirmButtonText: '开始下载', cancelButtonText: '取消', type: 'info' },
    )
  } catch {
    return  // 用户点了取消
  }

  avatarScraping.value = true
  try {
    // 传给后端的默认参数与 UI 文案对齐：只补缺失、限 2000 人
    const res = await store.batchDownloadAvatars({ only_missing: true, limit: 2000 })
    ElMessage.success(res?.message || '已启动批量头像下载（后台进行）')
    // 后台任务可能要跑很久，延迟后刷一次列表让新头像尽快显示
    setTimeout(() => loadActors(), 5000)
  } catch (e) {
    ElMessage.error(`启动头像下载失败：${e?.message || e}`)
  } finally {
    avatarScraping.value = false
  }
}

function profileStatusType(status) {
  const map = { scraped: 'success', pending: 'info', failed: 'danger', partial: 'warning' }
  return map[status] || 'info'
}

function profileStatusText(status) {
  const map = { scraped: '已刮削', pending: '待刮削', failed: '失败', partial: '部分' }
  return map[status] || status
}

function sourceText(source) {
  const map = { folder: '扫描', scraper: '刮削', pornhub: '名单', scan: '扫描' }
  return map[source] || source || '—'
}

/** 入库时间：后端给的是 str(datetime)，只取到分钟，避免表格里一长串微秒 */
function formatTime(value) {
  if (!value) return '—'
  return String(value).replace('T', ' ').slice(0, 16)
}

function formatViews(n) {
  if (!n) return '0'
  if (n >= 1000000000) return (n / 1000000000).toFixed(1) + 'B'
  if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M'
  if (n >= 1000) return (n / 1000).toFixed(1) + 'K'
  return String(n)
}

const COMPLETENESS_LABELS = {
  photo_url: '头像',
  bio: '简介',
  profile_url: '主页',
  aliases: '别名',
  birthplace: '出生地',
  background: '背景',
  country: '国家',
  nationality: '国籍',
}
function completenessLabel(key) {
  return COMPLETENESS_LABELS[key] || key
}

function goActorDetail(id) {
  router.push(`/pornhub/actors/${id}`)
}

/** 反向视角：跳到榜单页并直接打开这个人的走势抽屉 */
function goHotMap(row) {
  if (!row?.performer_slug) {
    router.push('/pornhub/hotmap')
    return
  }
  router.push({ path: '/pornhub/hotmap', query: { slug: row.performer_slug } })
}

function handleAvatarError(e) {
  e.target.src = 'data:image/svg+xml;charset=utf-8,%3Csvg xmlns="http://www.w3.org/2000/svg" width="120" height="120"%3E%3Crect width="120" height="120" fill="%23111827"/%3E%3Ctext x="60" y="66" text-anchor="middle" font-size="40" fill="%23666"%3E%3F%3C/text%3E%3C/svg%3E'
}

onMounted(async () => {
  // 从影片详情/榜单跳过来时可能带 ?search=名字（演员 id 解析不到时的兜底入口），
  // 先把关键词填进搜索框，再按它加载 —— 否则用户会落到未过滤的整库列表上。
  const q = String(route.query.search || '').trim()
  if (q) {
    keyword.value = q
    store.actorPage = 1
  }
  // 国籍 TAB 与演员列表并行加载，互不阻塞
  await Promise.all([loadNationalityTabs(), loadActors()])
})
</script>

<style scoped>
.module-actors { padding: 20px; }
.toolbar { display: flex; gap: 12px; margin-bottom: 20px; align-items: center; }
.actors-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: 18px; }
.nationality-tabs { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 16px; }
.nat-label { font-size: 13px; color: var(--text-secondary); margin-right: 2px; flex-shrink: 0; }
.nat-tab {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 5px 12px; font-size: 13px; line-height: 1;
  border: 1px solid #dcdfe6; border-radius: 14px;
  background: #fff; color: var(--text-regular); cursor: pointer;
  transition: all 0.2s; white-space: nowrap;
}
.nat-tab:hover { border-color: var(--accent); color: var(--accent); }
.nat-tab.active { background: var(--accent); border-color: var(--accent); color: #fff; }
.nat-tab.active .nat-count { background: rgba(255,255,255,0.25); color: #fff; }
.nat-count {
  font-size: 11px; padding: 1px 6px; border-radius: 8px;
  background: #f0f2f5; color: var(--text-secondary);
}
.nat-empty { font-size: 12px; color: var(--text-placeholder); }
.actors-pagination { margin-top: 20px; display: flex; justify-content: center; }
.actor-card { cursor: pointer; text-align: center; padding: 14px 12px 12px; border: 1px solid var(--hairline, var(--border-color)); border-radius: 14px; background: var(--bg-card); box-shadow: var(--shadow-kpi); transition: transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease; }
.actor-card:hover { transform: translateY(-3px); border-color: var(--card-border-hover); box-shadow: var(--shadow-card); }
.actor-avatar { width: 112px; height: 112px; margin: 0 auto 10px; border-radius: 50%; overflow: hidden; background: var(--bg-hover); box-shadow: 0 4px 14px -6px rgba(16,24,40,0.35); }
.actor-avatar img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform 0.3s ease; }
.actor-card:hover .actor-avatar img { transform: scale(1.05); }
.actor-name { font-size: 14px; font-weight: 600; color: var(--text-primary); margin-bottom: 4px; }
.actor-movies { font-size: 12px; color: #999; margin-bottom: 2px; }
.actor-views { font-size: 11px; color: #e6a23c; margin-bottom: 4px; }
.actor-completeness { display: flex; flex-wrap: wrap; justify-content: center; gap: 2px; margin-top: 4px; }

/* 视图切换 */
.view-toggle {
  margin-left: auto; display: inline-flex; border: 1px solid var(--hairline, #dcdfe6);
  border-radius: 8px; overflow: hidden; background: var(--bg-card, #fff);
}
.view-btn {
  border: 0; background: transparent; cursor: pointer; padding: 6px 14px;
  font-size: 13px; color: var(--text-regular, #606266); transition: background .15s, color .15s;
}
.view-btn + .view-btn { border-left: 1px solid var(--hairline, #dcdfe6); }
.view-btn:hover { color: var(--accent, #409eff); }
.view-btn.active { background: var(--accent, #409eff); color: #fff; }

/* 表格视图 */
.actor-table { width: 100%; }
.cell-actor { display: flex; align-items: center; gap: 10px; min-width: 0; }
.cell-avatar {
  width: 32px; height: 32px; border-radius: 50%; object-fit: cover; flex: 0 0 auto;
  background: var(--bg-hover, #f5f7fa);
}
.cell-meta { display: flex; flex-direction: column; min-width: 0; line-height: 1.3; }
.cell-name { color: var(--text-primary); font-weight: 600; cursor: pointer; }
.cell-name:hover { color: var(--accent, #409eff); text-decoration: underline; }
.cell-alias { font-size: 11px; color: var(--text-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cell-link { margin-left: 6px; font-size: 12px; color: var(--accent, #409eff); cursor: pointer; }
.dim { color: var(--text-placeholder, #a8abb2); }
.actor-type { margin-top: 3px; }
.actor-board { margin-top: 3px; font-size: 11px; }
.actor-board a { color: #16a34a; cursor: pointer; }
.actor-board a:hover { text-decoration: underline; }
.board-rank { color: #16a34a; font-weight: 600; cursor: pointer; }
</style>
