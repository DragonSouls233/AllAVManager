<template>
  <PageShell padding="compact">
    <template #toolbar>
      <el-input v-model="keyword" placeholder="搜索标题/viewkey..." clearable style="width: 280px">
        <template #prefix><el-icon><Search /></el-icon></template>
      </el-input>
      <el-button type="primary" @click="search">搜索</el-button>
      <el-button @click="resetFilters">重置</el-button>
      <el-button type="success" @click="startScan" :loading="scanning">
        <el-icon><FolderOpened /></el-icon> 扫描目录(断点续扫)
      </el-button>
      <el-tooltip content="忽略已处理目录记录，从零全量重扫" placement="top">
        <el-button @click="startRescan" :loading="scanning">
          <el-icon><RefreshRight /></el-icon> 全量重扫
        </el-button>
      </el-tooltip>
      <el-tooltip content="将影片 actor 文本字段与演员表匹配，建立关联" placement="top">
        <el-button type="warning" @click="syncActors" :loading="syncing">
          <el-icon><Link /></el-icon> 同步演员关联
        </el-button>
      </el-tooltip>
      <el-tooltip content="对全部待刮削影片执行补丁刮削（后台串行执行，PORNHUB 限流较严，耗时较长）" placement="top">
        <el-button type="warning" @click="startScrapeAll" :loading="scrapingAll" :disabled="!store.pendingCount">
          <el-icon><MagicStick /></el-icon> 批量刮削
          <el-tag v-if="store.pendingCount" size="small" type="danger" style="margin-left:4px">
            {{ store.pendingCount > 999 ? '999+' : store.pendingCount }}
          </el-tag>
        </el-button>
      </el-tooltip>
      <!--
        🔴 2026-10-14 补：影片库此前**没有补封面入口**，而库里 76% 影片三字段全空
        （扫描器 pornhub_resumable 只建记录、从不下图）⇒ 首页（最新入库那批）
        整片都是占位图。后端 `POST /movies/batch/refetch-covers` 早已实现且质量不错
        （按本地文件判缺 + 带代理 + 魔数校验 + 详情页长效图址回退），
        只是 api/store 封装齐了而 views 零调用。这里补一个独立按钮，
        不动原有入口。放在 PORNHUB 模块自己的影片库页面里。
      -->
      <el-tooltip content="为缺封面的影片下载封面到本地（后台执行，走代理；进度看服务日志「PORNHub 批量补封 进度」）" placement="top">
        <el-button type="primary" plain @click="refetchCovers" :loading="refetching">
          <el-icon><Picture /></el-icon> 批量补封面
        </el-button>
      </el-tooltip>
      <el-tooltip content="SHA1 内容指纹去重，识别重复文件并可选择删除" placement="top">
        <el-button type="danger" @click="openDedup">
          <el-icon><Delete /></el-icon> 内容去重
        </el-button>
      </el-tooltip>
      <el-select v-model="store.sortBy" @change="onSortChange" size="default" style="width:130px">
        <el-option label="已刮削优先" value="scraped_at" />
        <el-option label="最新入库" value="created_at" />
        <el-option label="播放量" value="play_count" />
        <el-option label="时长" value="duration" />
        <el-option label="发行日期" value="release_date" />
      </el-select>
      <el-tag v-if="store.total">共 {{ store.total }} 部</el-tag>
      <!-- 批量刮削后台运行期间，角标数字会自动刷新；这里给个轻提示，避免用户以为数字卡住了 -->
      <el-tag v-if="statsPolling" size="small" type="info" effect="plain">待刮削数自动刷新中</el-tag>
      <el-tag v-if="route.query.series" type="success" closable @close="clearRouteFilter('series')">系列：{{ route.query.series }}</el-tag>
      <el-tag v-if="route.query.maker" type="warning" closable @close="clearRouteFilter('maker')">片商：{{ route.query.maker }}</el-tag>
      <el-tag v-if="route.query.genre" type="danger" closable @close="clearRouteFilter('genre')">类别：{{ route.query.genre }}</el-tag>
      <el-tag v-if="route.query.code_prefix" type="info" closable @close="clearRouteFilter('code_prefix')">番号：{{ route.query.code_prefix }}</el-tag>

      <!-- 卡片密度切换：独立按钮，不替换任何原有入口；选择存在 localStorage，下次进来自动恢复 -->
      <el-tooltip :content="`卡片密度：${densityLabel}（点击切换）`" placement="top">
        <el-button @click="onCycleDensity">
          <el-icon><Grid /></el-icon>
        </el-button>
      </el-tooltip>

      <!-- 多选 + 批量改字段（2026-12-01，对齐 mdcz v0.23.0）：8 万部片子逐部改不现实 -->
      <el-tooltip content="多选后批量修改同一字段（系列/片商/发行日期…）" placement="top">
        <el-button :type="selectMode ? 'primary' : ''" @click="toggleSelectMode">
          <el-icon><Select /></el-icon> {{ selectMode ? '退出多选' : '多选' }}
        </el-button>
      </el-tooltip>
      <template v-if="selectMode">
        <el-tag type="success">已选 {{ selectedCount }}</el-tag>
        <el-button size="small" @click="selectPage">全选本页</el-button>
        <el-button size="small" @click="clearSelection">清空</el-button>
        <el-button type="warning" :disabled="!selectedCount" @click="batchDialog = true">
          批量改字段
        </el-button>
      </template>
    </template>

    <!--
      首次加载铺骨架（MediaGrid 内部判断：一条数据都没有时才铺）；
      已有内容时刷新只在网格上压一层透明遮罩，不铺骨架 —— 否则批量刮削的 15 秒轮询会让整页反复闪。
    -->
    <div v-loading="store.loading && store.movies.length" element-loading-background="transparent">
      <MediaGrid
        :items="store.movies"
        :loading="store.loading"
        :skeleton-count="24"
        empty-description="暂无 PORNHub 影片，请先扫描目录"
      >
        <template #default="{ item: m }">
          <div
            class="movie-card"
            :class="{ selecting: selectMode, picked: selectedIds.has(m.id) }"
            @click="onCardClick(m)"
          >
            <!-- 多选态：点卡片=选中，不跳详情 -->
            <div v-if="selectMode" class="pick-box" @click.stop="toggleSelect(m.id)">
              <el-checkbox :model-value="selectedIds.has(m.id)" />
            </div>
            <div class="cover">
              <img :src="getCoverSrc(m)" :alt="m.title" @error="onCoverError">
              <div class="cover-badge">{{ m.uploader || 'PH' }}</div>
              <div v-if="m.duration" class="duration-badge">{{ formatDuration(m.duration) }}</div>
            </div>
            <div class="info">
              <div class="title">{{ m.title || m.code }}</div>
              <div class="meta">
                <span class="code">{{ m.code }}</span>
                <span v-if="m.source_views" class="views">{{ formatNumber(m.source_views) }} 次播放</span>
                <span v-if="m.rating" class="rating">★ {{ m.rating }}</span>
              </div>
              <div class="categories" v-if="m.categories">
                <el-tag size="mini" v-for="c in parseCategories(m.categories)" :key="c" type="info">{{ c }}</el-tag>
              </div>
            </div>
          </div>
        </template>
      </MediaGrid>
    </div>

    <template #footer v-if="store.total > 0">
      <el-pagination
        v-model:current-page="store.page"
        v-model:page-size="store.pageSize"
        :page-sizes="[12, 24, 48, 96, 192, 240, 288]"
        :total="store.total"
        layout="total, sizes, prev, pager, next"
        @current-change="loadMovies"
        @size-change="onPageSizeChange"
      />
    </template>

    <el-dialog v-model="showDedupDialog" title="内容去重 (SHA1 指纹)" width="720px" :close-on-click-modal="false">
      <div v-if="dedupScanning" class="dedup-status">
        <el-progress type="circle" :percentage="dedupProgress" :status="dedupProgress >= 100 ? 'success' : ''" />
        <p>正在扫描 {{ dedupFilesScanned }} 个文件...</p>
      </div>

      <div v-else-if="dedupResult" class="dedup-result">
        <el-row :gutter="16">
          <el-col :span="6">
            <el-statistic title="扫描文件" :value="dedupResult.scanned_files" />
          </el-col>
          <el-col :span="6">
            <el-statistic title="重复组数" :value="dedupResult.duplicate_groups" />
          </el-col>
          <el-col :span="6">
            <el-statistic title="可删除文件" :value="dedupResult.removable_files" />
          </el-col>
          <el-col :span="6">
            <el-statistic title="可节省空间" :value="formatBytes(dedupResult.total_bytes_saved)" />
          </el-col>
        </el-row>

        <div class="dedup-groups" v-if="dedupResult.groups && dedupResult.groups.length">
          <h4>重复组详情（展示前 20 组）</h4>
          <el-collapse>
            <el-collapse-item v-for="(group, idx) in dedupResult.groups.slice(0, 20)" :key="idx" :name="idx">
              <template #title>
                <span>组 {{ idx + 1 }} — {{ group.files.length }} 个文件</span>
              </template>
              <el-table :data="group.files" size="mini" stripe>
                <el-table-column prop="path" label="文件路径" />
                <el-table-column prop="size_str" label="大小" width="100" />
                <el-table-column prop="mtime" label="修改时间" width="150" />
                <el-table-column label="保留" width="60" align="center">
                  <template #default="row">
                    <el-tag :type="row.file.is_kept ? 'success' : 'danger'" size="small">
                      {{ row.file.is_kept ? '保留' : '可删' }}
                    </el-tag>
                  </template>
                </el-table-column>
              </el-table>
            </el-collapse-item>
          </el-collapse>
        </div>

        <el-empty v-else description="未发现重复文件" />

        <div class="dedup-actions">
          <el-alert type="warning" :closable="false" style="margin-bottom: 12px">
            删除操作不可恢复，将物理删除标记为「可删」的文件
          </el-alert>
          <el-button type="danger" @click="applyDedup" :loading="dedupApplying">
            删除 {{ dedupResult.removable_files }} 个重复文件
          </el-button>
          <el-button @click="closeDedup">关闭</el-button>
        </div>
      </div>
    </el-dialog>

    <!-- 批量改字段（2026-12-01）：选中影片 → 同一字段统一改成一个值 -->
    <el-dialog v-model="batchDialog" title="批量改字段" width="460px" :close-on-click-modal="false">
      <el-form label-width="90px">
        <el-form-item label="字段">
          <el-select v-model="batchField" style="width: 100%">
            <el-option
              v-for="(label, key) in BATCH_FIELDS" :key="key"
              :label="label" :value="key"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="新值">
          <el-input v-model="batchValue" placeholder="留空 = 清空该字段" clearable />
        </el-form-item>
      </el-form>
      <p class="batch-tip">
        将把选中的 <strong>{{ selectedCount }}</strong> 部影片的「{{ BATCH_FIELDS[batchField] }}」
        统一改成上面的值。只改这一个字段，其它字段与封面/NFO 不变；改错了可以再改一次覆盖。
      </p>
      <template #footer>
        <el-button @click="batchDialog = false">取消</el-button>
        <el-button type="primary" :loading="batchSaving" @click="applyBatchEdit">应用</el-button>
      </template>
    </el-dialog>
  </PageShell>
</template>

<script setup>

import { ref, computed, onMounted, watch } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { usePornhubStore } from '@/stores/pornhub'
import { ElMessage, ElMessageBox } from 'element-plus'
import defaultCover from '@/assets/default-cover.png'
import { getCoverSrc } from '@/utils/media'
import PageShell from '@/components/base/PageShell.vue'
import MediaGrid from '@/components/base/MediaGrid.vue'
import { currentDensity, cycleDensity, DENSITY_LABELS } from '@/utils/density'
import {
  syncPornhubMovieActors,
  pornhubDedupScan,
  pornhubDedupApply,
  pornhubDedupStatus,
  batchUpdatePornhubMovies,
} from '@/api/pornhub'
import { Link, Delete, MagicStick, Grid, Select } from '@element-plus/icons-vue'
import { Picture } from '@element-plus/icons-vue'
import { usePendingPoll } from '@/query'

// 🔴 2026-10-13：补每页条数选择器（对齐 JAV 有码）。
// 换每页条数时必须回到第 1 页，否则可能停在一个不存在的页码上。
// 🔴 2026-10-13：补「批量刮削」入口。
// 后端 /pornhub/movies/scrape-all-pending 一直存在，但前端从未绑定，
// 导致 86350 部 pending 只能一部部手点——这是"补丁刮削没效果"的直接原因。
// ===== 批量改字段（2026-12-01，对齐 mdcz v0.23.0）=====
// 8 万部片子逐部进详情页改不现实：这里「选一批 → 同一字段统一改」。
// 后端只接受白名单字段（app/api/routes/pornhub_routes.py::_BATCH_EDITABLE），
// 不会动 code / cover / file_path 这类关键列。
const BATCH_FIELDS = {
  series: '系列',
  studio: '片商',
  maker: '制作商',
  director: '导演',
  release_date: '发行日期',
  genre: '类别',
  uploader: '上传者',
}
const selectMode = ref(false)
const selectedIds = ref(new Set())
const selectedCount = computed(() => selectedIds.value.size)
const batchDialog = ref(false)
const batchField = ref('series')
const batchValue = ref('')
const batchSaving = ref(false)

function toggleSelectMode() {
  selectMode.value = !selectMode.value
  if (!selectMode.value) selectedIds.value = new Set()
}
function onCardClick(m) {
  if (selectMode.value) toggleSelect(m.id)
  else goDetail(m.id)
}
function toggleSelect(id) {
  // Set 原地改不触发响应式，整体换新对象
  const next = new Set(selectedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedIds.value = next
}
function selectPage() {
  const next = new Set(selectedIds.value)
  for (const m of store.movies) next.add(m.id)
  selectedIds.value = next
}
function clearSelection() {
  selectedIds.value = new Set()
}
async function applyBatchEdit() {
  if (!selectedCount.value) return
  batchSaving.value = true
  try {
    const res = await batchUpdatePornhubMovies({
      ids: [...selectedIds.value],
      field: batchField.value,
      value: batchValue.value,
    })
    ElMessage.success(
      `已更新 ${res.updated} 部（命中 ${res.matched}）` +
      (res.updated ? '' : '：与原来的值相同，没有改动')
    )
    batchDialog.value = false
    selectedIds.value = new Set()
    await loadMovies()
  } catch (e) {
    ElMessage.error('批量修改失败：' + (e?.response?.data?.detail || e.message || '未知错误'))
  } finally {
    batchSaving.value = false
  }
}

async function startScrapeAll() {
  const n = store.pendingCount
  let go = true
  try {
    await ElMessageBox.confirm(
      `将对 ${n} 部待刮削影片启动批量刮削。\n\n` +
      `PORNHUB 详情页约 1.5MB/次且限流较严，后台是串行处理的，` +
      `全部跑完需要相当长的时间（可在日志查看进度）。\n是否现在开始？`,
      '批量刮削',
      { confirmButtonText: '开始刮削', cancelButtonText: '取消', type: 'warning' }
    )
  } catch {
    go = false
  }
  if (!go) return
  scrapingAll.value = true
  try {
    const res = await store.triggerScrapeAll()
    // 任务已在后台跑起来：让缓存里的旧统计失效，并开启角标轮询
    store.invalidateMovies()
    startStatsPoll()
    ElMessage.success(res.message || '批量刮削已启动，待刮削数量会自动刷新')
  } catch (e) {
    ElMessage.error('启动失败：' + (e?.response?.data?.detail || e.message || '未知错误'))
  } finally {
    scrapingAll.value = false
  }
}

function onPageSizeChange() {
  store.page = 1
  loadMovies()
}

// 切换排序：回到第 1 页重新加载（默认「已刮削优先」让有封面影片占首页）
function onSortChange() {
  store.page = 1
  loadMovies()
}

// 批量补封面（2026-10-14 新增 UI 入口，调用早已存在的后端接口）
// 后端是 BackgroundTasks 异步跑，接口立即返回 started ⇒ 只能提示"已启动"，
// 进度看服务日志：搜「PORNHub 批量补封 进度」/「PORNHub 批量补封 完成」。
async function refetchCovers() {
  let go = true
  try {
    await ElMessageBox.confirm(
      '将为**缺少本地封面图**的影片下载封面（优先用库里已存的图址，' +
      '失败则从详情页取长效图址重试；走服务端代理 + 魔数校验）。\n\n' +
      '任务在后台分批执行，全部跑完需要较长时间，可在服务日志查看进度。\n是否现在开始？',
      '批量补封面',
      { confirmButtonText: '开始补封面', cancelButtonText: '取消', type: 'info' }
    )
  } catch {
    go = false
  }
  if (!go) return

  refetching.value = true
  try {
    // limit 给大值：后端会分批循环推进直到没有更多候选
    const res = await store.batchRefetchCovers({ only_missing: true, limit: 100000 })
    ElMessage.success(res?.message || '批量补封面已启动（后台进行）')
    // 后台任务要跑很久，延迟后刷一次列表让已下好的封面尽快显示
    setTimeout(() => loadMovies(), 8000)
  } catch (e) {
    ElMessage.error('启动失败：' + (e?.response?.data?.detail || e.message || '未知错误'))
  } finally {
    refetching.value = false
  }
}
const router = useRouter()
const route = useRoute()
const store = usePornhubStore()

// 待刮削角标的自动刷新。
//
// 🔴 起因：批量刮削是「接口立刻返回 started、任务在后台串行跑」的语义。此前角标只在
// loadMovies() 里更新，任务跑起来后前端再没有任何东西去取新数字 ⇒ 角标一直停在进页面
// 那一刻的值（用户看到「刮了几千次怎么还剩 9000」，其实服务端早已不是这个数）。
// 现在任务启动后打开轮询：只请求 limit=1 的最小数据取 pending_count，归零自动停，
// 页面卸载也会停（usePendingPoll 内部处理），不会把定时器带出组件生命周期。
const { polling: statsPolling, start: startStatsPoll } = usePendingPoll(
  () => store.refreshStats(),
  { intervalMs: 15000, maxDurationMs: 6 * 60 * 60 * 1000 },
)

// 卡片密度：小/中/大 三档，存 localStorage。写的是全局 --tile，所以切换后所有用 MediaGrid 的
// 页面一起变（详见 src/utils/density.js）。默认中图，与改造前各页面的 200px 一致，不切就零变化。
const density = ref(currentDensity())
const densityLabel = computed(() => DENSITY_LABELS[density.value])
function onCycleDensity() {
  density.value = cycleDensity()
}
const keyword = ref('')
const scanning = ref(false)
const scrapingAll = ref(false)
const syncing = ref(false)
const refetching = ref(false)
const showDedupDialog = ref(false)
const dedupScanning = ref(false)
const dedupProgress = ref(0)
const dedupFilesScanned = ref(0)
const dedupResult = ref(null)
const dedupApplying = ref(false)

function routeFilterParams() {
  const q = route.query
  const p = {}
  if (q.series) p.series = String(q.series)
  if (q.maker) p.maker = String(q.maker)
  if (q.genre) p.genre = String(q.genre)
  if (q.code_prefix) p.code_prefix = String(q.code_prefix)
  return p
}

function clearRouteFilter(key) {
  const q = { ...route.query }
  delete q[key]
  router.replace({ path: route.path, query: q })
}

function parseCategories(val) {
  if (!val) return []
  try { return JSON.parse(val) } catch { return [val] }
}

function formatNumber(n) {
  if (!n) return '0'
  if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M'
  if (n >= 1000) return (n / 1000).toFixed(1) + 'K'
  return String(n)
}

function formatBytes(n) {
  if (!n) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++ }
  return n.toFixed(1) + ' ' + units[i]
}

function formatDuration(minutes) {
  if (!minutes) return ''
  const h = Math.floor(minutes / 60)
  const m = minutes % 60
  return h > 0 ? `${h}h${m}m` : `${m}m`
}

function search() {
  store.page = 1
  loadMovies()
}

function resetFilters() {
  keyword.value = ''
  store.page = 1
  router.replace({ path: route.path, query: {} })
  loadMovies()
}

async function loadMovies() {
  await store.loadMovies({ keyword: keyword.value || undefined, ...routeFilterParams() })
}

function goDetail(id) {
  router.push(`/pornhub/movies/${id}`)
}

async function startScan() {
  scanning.value = true
  try {
    const res = await store.triggerResumableScan(false)
    ElMessage.success(res?.message || 'PORNHub 断点续扫已后台启动')
  } catch (e) {
    ElMessage.error('扫描启动失败: ' + (e.message || '未知错误'))
  } finally { scanning.value = false }
}

async function startRescan() {
  scanning.value = true
  try {
    const res = await store.triggerResumableScan(true)
    ElMessage.success(res?.message || 'PORNHub 全量重扫已后台启动')
  } catch (e) {
    ElMessage.error('重扫启动失败: ' + (e.message || '未知错误'))
  } finally { scanning.value = false }
}

async function syncActors() {
  syncing.value = true
  try {
    const res = await syncPornhubMovieActors()
    ElMessage.success(`同步完成: 扫描 ${res?.scanned || 0} 部, 更新 ${res?.updated || 0} 部, 关联 ${res?.linked || 0} 位演员`)
  } catch (e) {
    ElMessage.error('同步失败: ' + (e.message || '未知错误'))
  } finally { syncing.value = false }
}

async function openDedup() {
  showDedupDialog.value = true
  dedupResult.value = null
  dedupProgress.value = 0
  dedupFilesScanned.value = 0

  try {
    const st = await pornhubDedupStatus()
    if (st?.scan_in_progress) {
      ElMessage.info('已有扫描任务在运行')
      dedupScanning.value = true
      return
    }
  } catch {}

  dedupScanning.value = true
  const timer = setInterval(() => {
    dedupProgress.value = Math.min(99, dedupProgress.value + 2)
  }, 300)

  try {
    const res = await pornhubDedupScan()
    clearInterval(timer)
    dedupProgress.value = 100
    dedupFilesScanned.value = res?.scanned_files || 0

    setTimeout(() => {
      dedupScanning.value = false
      dedupResult.value = res
      ElMessage.success(`扫描完成: ${res?.duplicate_groups || 0} 组重复, 可删除 ${res?.removable_files || 0} 个文件`)
    }, 500)
  } catch (e) {
    clearInterval(timer)
    dedupScanning.value = false
    ElMessage.error('去重扫描失败: ' + (e.message || '未知错误'))
  }
}

async function applyDedup() {
  dedupApplying.value = true
  try {
    const res = await pornhubDedupApply()
    ElMessage.success(`删除完成: ${res?.deleted || 0} 个文件, 节省 ${formatBytes(res?.bytes_freed || 0)}`)
    dedupResult.value = null
  } catch (e) {
    ElMessage.error('删除失败: ' + (e.message || '未知错误'))
  } finally { dedupApplying.value = false }
}

function closeDedup() {
  showDedupDialog.value = false
  dedupResult.value = null
  dedupScanning.value = false
}

function onCoverError(e) {
  e.target.src = defaultCover
}

onMounted(loadMovies)
watch(() => route.query, () => { store.page = 1; loadMovies() }, { deep: true })
</script>

<style scoped>
/* 页面外层、工具条、网格、分页的样式已收到 PageShell / MediaGrid 里，这里只留卡片本身的样式 */
.movie-card { cursor: pointer; border: 1px solid var(--hairline, var(--border-color)); border-radius: 14px; overflow: hidden; background: var(--bg-card); box-shadow: var(--shadow-kpi); transition: transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease; }
.movie-card:hover { transform: translateY(-3px); border-color: var(--card-border-hover); box-shadow: var(--shadow-hover, var(--shadow-card)); }
.cover { position: relative; aspect-ratio: 3/4; overflow: hidden; background: var(--bg-hover); }
.cover img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform 0.3s ease; }
.movie-card:hover .cover img { transform: scale(1.04); }
.cover-badge { position: absolute; top: 8px; left: 8px; background: rgba(15,18,26,0.5); -webkit-backdrop-filter: blur(8px) saturate(140%); backdrop-filter: blur(8px) saturate(140%); color: #fff; padding: 2px 8px; border-radius: 8px; font-size: 11px; font-weight: 600; border: 1px solid rgba(255,255,255,0.3); }
.duration-badge { position: absolute; bottom: 8px; right: 8px; background: rgba(15,18,26,0.55); -webkit-backdrop-filter: blur(8px) saturate(140%); backdrop-filter: blur(8px) saturate(140%); color: #fff; padding: 2px 6px; border-radius: 7px; font-size: 11px; border: 1px solid rgba(255,255,255,0.28); }
.info { padding: 10px 12px 12px; }
.title { font-size: 13px; font-weight: 600; color: var(--text-primary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.meta { display: flex; gap: 4px; align-items: center; margin-top: 4px; }
.code { font-size: 11px; color: #999; }
.views { font-size: 10px; color: var(--accent); }
.rating { font-size: 10px; color: #e6a23c; margin-left: auto; }
.categories { margin-top: 4px; display: flex; gap: 2px; flex-wrap: wrap; }
.dedup-status { text-align: center; padding: 30px 0; }
.dedup-status p { margin-top: 16px; color: #666; }
.dedup-result h4 { margin: 16px 0 8px; font-size: 14px; }
.dedup-groups { max-height: 400px; overflow-y: auto; margin: 12px 0; }
.dedup-actions { margin-top: 16px; display: flex; gap: 12px; }

/* 多选态 */
.movie-card.selecting { cursor: default; }
.movie-card.picked { border-color: var(--accent, #409eff); box-shadow: 0 0 0 2px rgba(64,158,255,.35); }
.pick-box { position: absolute; top: 8px; right: 8px; z-index: 5; background: rgba(255,255,255,.92); border-radius: 6px; padding: 1px 4px; }
.movie-card { position: relative; }
.batch-tip { margin: 4px 0 0; font-size: 12px; line-height: 1.7; color: var(--text-secondary, #606266); }
</style>
