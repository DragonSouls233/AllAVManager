<template>
  <div class="hotmap">
    <!-- ── 头部：标题 + 数据状态 ── -->
    <header class="hm-head">
      <div class="hm-title">
        <h2>PORNHub 榜单</h2>
        <p class="hm-sub">
          按<strong>播放量增速</strong>排名，不是按总量 —— 大前辈涨 1% 和小演员涨 30%
          放在一起才看得出谁在往上走。
          <span v-if="board?.meta?.latest_date" class="hm-date">
            数据日 {{ board.meta.latest_date }}
            <template v-if="board.meta.baseline_date">
              · 基线 {{ board.meta.baseline_date }}
              <template v-if="board.meta.effective_days">
                （实际 {{ board.meta.effective_days }} 天）
              </template>
            </template>
          </span>
          <!-- 窗口回退：抓取不是每天都跑，1 天/7 天/30 天经常找不到严格对齐的基线。
               这时退到已有快照里最接近的一天，并在这里说清楚，而不是给个空榜。 -->
          <span v-if="baselineNotice" class="hm-note">· {{ baselineNotice }}</span>
        </p>
      </div>
      <div class="hm-actions">
        <el-select v-model="fetchLimit" size="small" style="width: 168px">
          <el-option :value="50" label="抓 50 位（头部）" />
          <el-option :value="100" label="抓 100 位（头部）" />
          <el-option :value="200" label="抓 200 位（含上升）" />
          <el-option :value="250" label="抓 250 位（填满上升）" />
          <el-option :value="500" label="抓 500 位（三档全开）" />
        </el-select>
        <!-- 默认「续抓」：今天已有快照的人跳过。上次被中断/没抓完时，再点一次只补剩下的。 -->
        <el-checkbox
          v-model="forceRefresh" size="small"
          title="勾选后不跳过今天已抓过的人，全部重新抓一遍（会刷新播放量，耗时同样长）"
        >强制重抓</el-checkbox>
        <el-button
          type="primary" size="small"
          :loading="refreshing || isRunning"
          :disabled="isRunning"
          @click="startRefresh"
        >{{ isRunning ? '抓取中…' : '抓取今日榜单' }}</el-button>
        <!-- 一次 200 位要跑几分钟：必须能停，否则只能干等或重启服务 -->
        <el-button
          v-if="isRunning" size="small" type="danger" plain
          :loading="cancelling" @click="stopRefresh"
        >停止抓取</el-button>
        <el-button size="small" :loading="loading" @click="loadBoard">刷新视图</el-button>
      </div>
    </header>

    <!-- ── 控制条：分档 / 性别 / 窗口 ── -->
    <div class="hm-controls">
      <div class="hm-seg">
        <button
          v-for="m in MODES" :key="m.key"
          class="seg-btn" :class="{ active: mode === m.key }"
          @click="setMode(m.key)"
        >
          {{ m.label }}<span class="seg-hint">{{ m.hint }}</span>
        </button>
      </div>
      <div class="hm-seg hm-seg-sm">
        <button
          v-for="g in GENDERS" :key="g.key"
          class="seg-btn" :class="{ active: gender === g.key }"
          @click="setGender(g.key)"
        >{{ g.label }}</button>
      </div>
      <div class="hm-seg hm-seg-sm">
        <button
          v-for="t in PERFORMER_TYPES" :key="t.key"
          class="seg-btn" :class="{ active: performerType === t.key }"
          :title="t.desc"
          @click="setPerformerType(t.key)"
        >{{ t.label }}</button>
      </div>
      <div class="hm-seg hm-seg-sm">
        <button
          v-for="w in WINDOWS" :key="w.key"
          class="seg-btn" :class="{ active: window === w.key }"
          @click="setWindow(w.key)"
        >{{ w.label }}</button>
      </div>
      <div class="hm-legend">
        <span class="lg-label">跑输</span>
        <i class="lg-bar" />
        <span class="lg-label">跑赢</span>
      </div>

      <!-- 与本地库挂钩（对齐 LTX「已拥有 / 缺失」）：哪些人我们已经有片 -->
      <div class="hm-local">
        <el-checkbox v-model="onlyMissing" size="small">只看未入库</el-checkbox>
        <el-tag v-if="localSummary" size="small" type="success" effect="plain">
          已入库 {{ localSummary.owned }}
        </el-tag>
        <el-tag v-if="localSummary && localSummary.known" size="small" type="warning" effect="plain">
          仅收录 {{ localSummary.known }}
        </el-tag>
        <el-tag v-if="localSummary" size="small" type="info" effect="plain">
          未入库 {{ localSummary.missing }}
        </el-tag>
        <el-button
          v-if="missingCount" text size="mini"
          @click="copyMissing"
        >复制未入库名单</el-button>
      </div>
    </div>

    <!-- ── 抓取进度（后端每 3 秒心跳一次；这里显示已抓、在抓、用时、预计剩余）── -->
    <div v-if="isRunning" class="hm-running">
      <span class="run-label">
        正在抓取 {{ runTotal }} 位：
        <strong>{{ doneCount }}</strong> / {{ runTotal }}
        <span v-if="progress.by_type && (progress.by_type.pornstar || progress.by_type.model)">
          （职业 {{ progress.by_type.pornstar || 0 }} · 模特 {{ progress.by_type.model || 0 }}）
        </span>
        <span v-if="progress.skipped" class="run-eta">
          跳过今天已抓 {{ progress.skipped }} 位
        </span>
        <span v-if="progress.failed" class="run-fail">失败 {{ progress.failed }}</span>
        <span v-if="progress.in_flight" class="run-eta">同时在抓 {{ progress.in_flight }} 个</span>
        <span v-if="elapsedText" class="run-eta">{{ elapsedText }}</span>
        <span v-if="lastSavedText" class="run-eta">{{ lastSavedText }}</span>
      </span>
      <el-progress
        :percentage="runPercent" :stroke-width="8" :show-text="false"
        style="flex: 1; min-width: 160px"
      />
      <span v-if="etaText" class="run-eta">{{ etaText }}</span>
    </div>

    <!-- ── 今日之星 ── -->
    <div v-if="board?.top_mover" class="hm-mover">
      <img
        v-if="board.top_mover.photo_url" class="mv-avatar"
        :src="board.top_mover.photo_url" alt="" referrerpolicy="no-referrer"
        @error="onAvatarError"
      >
      <div v-else class="mv-avatar mv-avatar-ph">{{ initials(board.top_mover.name) }}</div>
      <div class="mv-body">
        <div class="mv-kicker">今日之星 · {{ modeLabel }}</div>
        <div class="mv-name">{{ board.top_mover.name }}</div>
        <div class="mv-stats">
          <span class="mv-pct">+{{ board.top_mover.growth_pct.toFixed(2) }}%</span>
          <span class="mv-abs">{{ fmtViews(board.top_mover.growth_abs) }} 播放</span>
          <span class="mv-rank">名次 {{ board.top_mover.rank }}</span>
          <span class="mv-total">累计 {{ fmtViews(board.top_mover.total_views) }}</span>
        </div>
      </div>
      <el-button text size="small" @click="openPerformer(board.top_mover)">查看走势 →</el-button>
    </div>

    <!-- ── 树图 ── -->
    <section
      ref="mapWrap" class="hm-map"
      :class="{ 'is-empty': !tiles.length && !loading }"
      v-loading="loading"
    >
      <div class="hm-map-inner" v-show="tiles.length" :style="{ height: mapHeight + 'px' }">
        <div
          v-for="(t, i) in tiles" :key="t.item.slug"
          class="hm-tile"
          :class="{ owned: t.item.local?.status === 'owned' }"
          :style="tileStyle(t, i)"
          @mouseenter="onTileEnter($event, t.item)"
          @mousemove="onTileMove($event)"
          @mouseleave="hover = null"
          @click="openPerformer(t.item)"
        >
          <!-- 已入库的方片右上角打一个点，扫一眼就知道哪些是我们的 -->
          <span v-if="t.item.local?.status === 'owned'" class="tile-owned">已有</span>
          <template v-if="t.w > 78 && t.h > 36">
            <div class="tile-name">{{ t.item.name }}</div>
            <div v-if="t.h > 58" class="tile-pct" :class="{ neg: t.item.growth_pct < 0 }">
              {{ t.item.growth_pct >= 0 ? '+' : '' }}{{ t.item.growth_pct.toFixed(2) }}%
            </div>
          </template>
          <!-- 太小的方块不放文字：两三个字母只会变成噪点 -->
          <span v-else-if="t.w > 46 && t.h > 28" class="tile-dot">
            {{ t.item.name.slice(0, 2) }}
          </span>
        </div>
      </div>

      <div v-if="!loading && !tiles.length" class="hm-empty">
        <el-empty :description="emptyText" :image-size="90">
          <div class="hm-empty-actions">
            <!-- 抓取进行中就别让点：点了只会再吃一次 409，白白刷一堆红条 -->
            <el-button
              type="primary" size="small"
              :disabled="isRunning" :loading="isRunning"
              @click="startRefresh"
            >{{ isRunning ? '抓取中…' : '抓取今日榜单' }}</el-button>
            <!-- 这一档没数据、但别的档有 ⇒ 给一个明确的「去看哪一档」按钮，
                 而不是让用户自己一格一格试（模特榜只有几十位时上升/遗珠必然为空） -->
            <el-button
              v-if="altMode" size="small" type="warning" plain
              @click="setMode(altMode.key)"
            >看「{{ altMode.label }}」（{{ altMode.count }} 位）</el-button>
            <el-button
              v-if="suggestLimit > fetchLimit" size="small" type="success" plain
              :disabled="isRunning" @click="quickFetch(suggestLimit)"
            >抓 {{ suggestLimit }} 位补齐「{{ modeLabel }}」</el-button>
            <el-button size="small" @click="pickFile">导入 hotmap.cam data.json</el-button>
          </div>
          <p class="hm-empty-tip">
            榜单需要<strong>至少两天</strong>的快照才能算增速：第一次抓取只建基线，
            隔天再抓一次才会出现涨幅。每天抓一次即可长期可用。<br>
            「上升新星」= 榜单第 <strong>51-250</strong> 位，「遗珠」= 第 <strong>251-500</strong> 位：
            只抓 100 位时这两档一定是空的，要抓 <strong>250 / 500</strong> 位才会出现。
            <template v-if="rankHint"><br>{{ rankHint }}</template>
            <template v-if="lastRun?.requested">
              <br>最近一次只抓了前 <strong>{{ lastRun.requested }}</strong> 位，
              名次之外的演员库里根本没有，切档位也变不出来。
            </template>
          </p>
        </el-empty>
      </div>
    </section>

    <!-- ── 悬浮提示 ── -->
    <div
      v-if="hover" class="hm-tip"
      :style="{ left: hover.x + 14 + 'px', top: hover.y + 14 + 'px' }"
    >
      <div class="tip-name">{{ hover.item.name }}</div>
      <div class="tip-row">
        <span :class="hover.item.growth_pct >= 0 ? 'up' : 'down'">
          {{ hover.item.growth_pct >= 0 ? '+' : '' }}{{ hover.item.growth_pct.toFixed(2) }}%
        </span>
        <span class="tip-dim">{{ fmtViews(hover.item.growth_abs) }}</span>
      </div>
      <div class="tip-row tip-dim">
        名次 {{ hover.item.rank }} · 累计 {{ fmtViews(hover.item.total_views) }}
      </div>
      <div v-if="hover.item.country" class="tip-row tip-dim">{{ hover.item.country }}</div>
      <div class="tip-row">
        <span v-if="hover.item.local?.status === 'owned'" class="owned-tag">
          已有 {{ hover.item.local.movie_count }} 部
        </span>
        <span v-else-if="hover.item.local?.status === 'known'" class="known-tag">已收录 · 0 部</span>
        <span v-else class="miss-tag">未入库</span>
      </div>
    </div>

    <!-- ── 排行榜表 ── -->
    <section v-if="board?.items?.length" class="hm-table-card">
      <div class="hm-table-head">
        <h3>排行明细 <span class="dim">（前 {{ Math.min(displayItems.length, 50) }} 位 / 共 {{ displayItems.length }} 位）</span></h3>
        <span class="dim small">
          已过滤基准播放量 &lt; {{ fmtViews(board.meta?.min_baseline_views || 1000000) }} 的演员
          <template v-if="board.meta?.filtered_low_baseline">
            · {{ board.meta.filtered_low_baseline }} 位
          </template>
        </span>
      </div>
      <el-table :data="displayItems.slice(0, 50)" size="small" :show-overflow-tooltip="true">
        <el-table-column label="#" width="56">
          <template #default="{ $index }">{{ $index + 1 }}</template>
        </el-table-column>
        <el-table-column label="演员" min-width="180">
          <template #default="{ row }">
            <a class="row-name" @click="openPerformer(row)">{{ row.name }}</a>
            <el-tag v-if="row.country" size="mini" type="info" class="row-tag">{{ row.country }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="本地" width="110">
          <template #default="{ row }">
            <el-tag v-if="row.local?.status === 'owned'" size="mini" type="success">
              已有 {{ row.local.movie_count }} 部
            </el-tag>
            <el-tag v-else-if="row.local?.status === 'known'" size="mini" type="warning">
              仅收录
            </el-tag>
            <span v-else class="miss-tag">未入库</span>
          </template>
        </el-table-column>
        <el-table-column label="涨幅" width="110" align="right">
          <template #default="{ row }">
            <span :class="row.growth_pct >= 0 ? 'up strong' : 'down strong'">
              {{ row.growth_pct >= 0 ? '+' : '' }}{{ row.growth_pct.toFixed(2) }}%
            </span>
          </template>
        </el-table-column>
        <el-table-column label="新增播放" width="120" align="right">
          <template #default="{ row }">{{ fmtViews(row.growth_abs) }}</template>
        </el-table-column>
        <el-table-column label="累计播放" width="120" align="right">
          <template #default="{ row }">{{ fmtViews(row.total_views) }}</template>
        </el-table-column>
        <el-table-column label="榜单名次" width="96" align="right" prop="rank" />
        <el-table-column label="" width="88">
          <template #default="{ row }">
            <el-button text size="mini" @click="openPerformer(row)">走势</el-button>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <!-- ── 数据状态 ── -->
    <footer class="hm-foot">
      <span>
        快照 {{ status?.total_rows ?? 0 }} 条 / {{ status?.day_count ?? 0 }} 天
        <template v-if="status?.latest_date"> · 最新 {{ status.latest_date }}</template>
      </span>
      <span v-if="lastRun && lastRun.saved !== undefined">
        最近一次抓取：{{ lastRun.gender === 'male' ? '男' : '女' }}榜 · 存 {{ lastRun.saved }} 位
        <template v-if="lastRun.failed"> · 失败 {{ lastRun.failed }}</template>
        <template v-if="lastRun.elapsed_sec"> · {{ lastRun.elapsed_sec }}s</template>
        <template v-if="lastRun.cancelled"> · 已手动停止</template>
      </span>
      <!-- 上一轮的进度残留：说清楚是"中断"而不是"还在跑" -->
      <span v-if="status?.progress?.stale" class="hm-warn">
        ⚠ 上一轮抓取没有正常结束（{{ status.progress.stale_age_sec
          ? `已 ${_fmtSec(status.progress.stale_age_sec)} 无进度`
          : '服务重启或任务被中断' }}），已解除「抓取中」状态
      </span>
      <span v-if="lastRun?.errors?.length" class="hm-warn" :title="lastRun.errors.join('\n')">
        ⚠ {{ lastRun.errors[0] }}
      </span>
    </footer>

    <!-- ── 演员走势抽屉 ── -->
    <el-drawer v-model="drawer" title="演员走势" size="420px">
      <div v-if="detail" class="person">
        <div class="person-head">
          <img
            v-if="detail.photo_url" :src="detail.photo_url" class="person-avatar"
            alt="" referrerpolicy="no-referrer" @error="onAvatarError"
          >
          <div v-else class="person-avatar person-avatar-ph">{{ initials(detail.name) }}</div>
          <div>
            <div class="person-name">{{ detail.name }}</div>
            <div class="person-meta dim">
              <template v-if="detail.country">{{ detail.country }} · </template>
              {{ detail.points.length }} 天记录
            </div>
            <div class="person-local">
              <el-tag v-if="detail.local?.status === 'owned'" size="mini" type="success">
                本地已有 {{ detail.local.movie_count }} 部
              </el-tag>
              <el-tag v-else-if="detail.local?.status === 'known'" size="mini" type="warning">
                本地已收录 · 暂无作品
              </el-tag>
              <span v-else class="miss-tag">本地未入库</span>
              <el-tag
                v-if="detail.local?.performer_type && detail.local.performer_type !== 'unknown'"
                size="mini" type="info" style="margin-left:4px"
              >{{ detail.local.performer_type === 'pornstar' ? '职业' : '素人' }}</el-tag>
            </div>
          </div>
        </div>

        <!-- 已入库 → 直接跳本地演员详情；未入库 → 提示怎么补 -->
        <div v-if="detail.local?.actor_id" class="person-actions">
          <el-button type="primary" size="small" @click="openLocalActor(detail.local.actor_id)">
            打开本地演员页
          </el-button>
        </div>
        <p v-else class="person-hint dim">
          这个人本地还没有作品。可以先到「PORNHub · 演员库」按名字收录，
          或点上面的主页链接去补片。
        </p>

        <svg v-if="spark" class="spark" viewBox="0 0 340 90" preserveAspectRatio="none">
          <polyline :points="spark.line" fill="none" stroke="#22c55e" stroke-width="2" />
          <polygon :points="spark.area" fill="rgba(34,197,94,.15)" />
        </svg>
        <div v-if="spark" class="spark-axis dim">
          <span>{{ detail.points[0].date }}</span>
          <span>{{ detail.points[detail.points.length - 1].date }}</span>
        </div>

        <el-table :data="[...detail.points].reverse()" size="mini" max-height="320">
          <el-table-column prop="date" label="日期" width="112" />
          <el-table-column label="累计播放" align="right">
            <template #default="{ row }">{{ fmtViews(row.total_views) }}</template>
          </el-table-column>
          <el-table-column prop="rank" label="名次" width="70" align="right" />
        </el-table>

        <a class="person-link" :href="detail.profile_url" target="_blank" rel="noopener noreferrer">
          打开 PornHub 主页 ↗
        </a>
      </div>
    </el-drawer>

    <input ref="fileInput" type="file" accept=".json,application/json" class="hm-file" @change="importFile">
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  getHotmapBoard, getHotmapStatus, refreshHotmap, importHotmapRows,
  getPornhubHotmapPerformer, cancelHotmap,
} from '@/api/pornhub'
import { squarify, growthColor } from '@/utils/treemap'

const MODES = [
  { key: 'rising', label: '上升新星', hint: '51-250' },
  { key: 'gems', label: '遗珠', hint: '251-500' },
  { key: 'celebs', label: '头部', hint: '1-50' },
]
const GENDERS = [
  { key: 'female', label: '女演员' },
  { key: 'male', label: '男演员' },
]
// 两个独立榜单目录：/pornstars 是职业演员，/models 是认证模特（素人向）
const PERFORMER_TYPES = [
  { key: 'pornstar', label: '职业演员', desc: 'PornHub /pornstars 榜（片商发行、官方档案）' },
  { key: 'model', label: '认证模特', desc: 'PornHub /models 榜（自上传、素人向）' },
]
const WINDOWS = [
  { key: '1d', label: '1 天' },
  { key: '7d', label: '7 天' },
  { key: '30d', label: '30 天' },
]
// 名次口径（必须与后端 MODES 一致）：用来解释「这一档为什么是空的」
const MODE_RANGE = { rising: [51, 250], gems: [251, 500], celebs: [1, 50] }
const loOf = (key) => (MODE_RANGE[key] || [0, 0])[0]

const mode = ref('rising')
const gender = ref('female')
const window = ref('1d')
const performerType = ref('pornstar')

const router = useRouter()
const route = useRoute()

// 与本地演员库挂钩：只看还没入库的人
const onlyMissing = ref(false)

const board = ref(null)
const status = ref(null)
const loading = ref(false)
const refreshing = ref(false)
const cancelling = ref(false)
// 默认「续抓」（跳过今天已抓过的）；勾上 this = 全部重抓，刷新播放量
const forceRefresh = ref(false)
// 默认抓 200 位：这是「上升新星(51-250)」能用起来的最低档，
// 100 位时默认档位必然空一半 —— 用户会以为抓取坏了。
const fetchLimit = ref(200)

const mapWrap = ref(null)
const mapWidth = ref(960)
const mapHeight = computed(() => Math.round(Math.min(560, Math.max(360, mapWidth.value * 0.52))))

const hover = ref(null)
const drawer = ref(false)
const detail = ref(null)
const fileInput = ref(null)

let ro = null
let pollTimer = null

const modeLabel = computed(() => MODES.find(m => m.key === mode.value)?.label || '')
const lastRun = computed(() => status.value?.last_run || board.value?.meta?.last_run || null)

// 抓取进度（后端每 3 秒心跳一次写入 hotmap_meta["progress"]）
const progress = computed(() => status.value?.progress || {})
const isRunning = computed(() => !!progress.value?.running)
const doneCount = computed(() => (progress.value.saved || 0) + (progress.value.failed || 0))
// todo = 本轮真正要抓的人数（同日续抓会小于 found）；老后端没有 todo 就退回 found
const runTotal = computed(() =>
  progress.value.todo ?? progress.value.found ?? progress.value.requested ?? 0,
)
const runPercent = computed(() => {
  const total = runTotal.value
  if (!total) return 0
  return Math.min(100, Math.round((doneCount.value / total) * 100))
})

/** "已用 3 分 12 秒" —— 进度久不动时，至少能看出任务还活着 */
const _fmtSec = (s) => {
  const n = Math.max(0, Math.round(Number(s) || 0))
  if (n < 60) return `${n} 秒`
  const m = Math.floor(n / 60)
  const r = n % 60
  return r ? `${m} 分 ${r} 秒` : `${m} 分`
}
const elapsedText = computed(() =>
  progress.value.elapsed_sec ? `已用 ${_fmtSec(progress.value.elapsed_sec)}` : '',
)
const etaText = computed(() =>
  progress.value.eta_sec > 0 ? `预计还剩 ${_fmtSec(progress.value.eta_sec)}` : '',
)
/** 刚抓到谁 —— 让人一眼看出「还在往前跑」，而不是数字卡着不动 */
const lastSavedText = computed(() => {
  const name = progress.value.last_saved
  if (!name || !isRunning.value) return ''
  return `刚抓到 ${name}`
})

// 窗口回退提示：抓取不是每天都跑，1d/7d/30d 经常没有严格对齐的基线
const baselineNotice = computed(() => {
  const m = board.value?.meta
  if (!m?.baseline_fallback || !m.effective_days) return ''
  const win = WINDOWS.find(w => w.key === window.value)
  return `库里只有 ${m.available_days || '?'} 天快照，没有 ${win?.key?.replace('d', '') || ''} 天前的基线，已按 ${m.effective_days} 天计算`
})


// 本地库对照：已入库 / 仅收录 / 未入库
const localSummary = computed(() => board.value?.meta?.local_summary || null)
const missingCount = computed(() =>
  (board.value?.items || []).filter(it => it.local?.status === 'missing').length
)

// 过滤后的展示集（树图与表格共用）
const displayItems = computed(() => {
  const items = board.value?.items || []
  if (!onlyMissing.value) return items
  return items.filter(it => it.local?.status !== 'owned')
})

const tiles = computed(() => {
  const items = displayItems.value
  if (!items.length) return []
  // 树图面积必须为正：负增长统一压到 0.1，只为“还在图上”，不计入面积语义
  const values = items.map(it => ({ ...it, value: Math.max(it.growth_pct, 0.1) }))
  return squarify(values, mapWidth.value, mapHeight.value)
})

const emptyText = computed(() => {
  if (!status.value) return '加载中…'
  const meta = board.value?.meta
  const typeLabel = PERFORMER_TYPES.find(t => t.key === performerType.value)?.label || '该'
  if (meta && meta.snapshots === 0) return `「${typeLabel}」榜还没有快照，点右上角「抓取今日榜单」`
  if (!status.value.total_rows) return '还没有榜单快照'
  if (status.value.day_count < 2) return '快照只有 1 天，还不能算增速'
  if (meta?.reason === 'no_cohort') {
    const c = meta.mode_counts || {}
    const total = (c.celebs || 0) + (c.rising || 0) + (c.gems || 0)
    if (!total) return '今天抓到的演员都还没有基准数据（昨天没抓到同一批人）'
    // 名次口径差异：遗珠要 251-500 位，但这一轮只覆盖到第 N 位 —— 说清楚是"抓得不够"，
    // 而不是"没有数据"。模特榜尤其明显：200 位里可能只有 40 来个是模特。
    const rankMax = Number(meta.rank_max) || 0
    const [lo, hi] = MODE_RANGE[mode.value] || [0, 0]
    if (rankMax && rankMax < lo) {
      return `「${modeLabel.value}」要第 ${lo}-${hi} 位，这一轮只覆盖到第 ${rankMax} 位`
    }
    return `当前档位暂无数据（头部 ${c.celebs || 0} / 上升 ${c.rising || 0} / 遗珠 ${c.gems || 0}）`
  }
  return '暂无数据'
})

/** 这一档为什么空 —— 空状态里补一句可执行的说明 */
const rankHint = computed(() => {
  const meta = board.value?.meta
  const rankMax = Number(meta?.rank_max) || 0
  if (!rankMax) return ''
  const lo = loOf(mode.value)
  if (rankMax >= lo) return ''
  const typeLabel = PERFORMER_TYPES.find(t => t.key === performerType.value)?.label || '该'
  return `这一轮「${typeLabel}」只覆盖到第 ${rankMax} 位（榜单元数据里模特和职业演员混排，`
    + `抓 ${lastRun.value?.requested || fetchLimit.value} 位不等于某一类有这么多位）；`
    + `要看第 ${lo} 位以后就得把抓取量调大再抓一次。`
})

/** 其它档位里数据最多的那个：给空状态一个「一键切过去」的出口 */
const altMode = computed(() => {
  const c = board.value?.meta?.mode_counts || {}
  const cands = MODES
    .filter(m => m.key !== mode.value)
    .map(m => ({ ...m, count: Number(c[m.key]) || 0 }))
    .filter(m => m.count > 0)
    .sort((a, b) => b.count - a.count)
  return cands[0] || null
})

// 当前档位要抓多少位才能有数据：上升(51-250)→250，遗珠(251-500)→500，头部→50
const suggestLimit = computed(() => {
  if (mode.value === 'gems') return 500
  if (mode.value === 'rising') return 250
  return 50
})

async function quickFetch(n) {
  if (isRunning.value) return
  fetchLimit.value = n
  await startRefresh()
}

const spark = computed(() => {
  const pts = detail.value?.points || []
  if (pts.length < 2) return null
  const vals = pts.map(p => p.total_views || 0)
  const min = Math.min(...vals)
  const max = Math.max(...vals)
  const span = max - min || 1
  const coords = vals.map((v, i) => {
    const x = (i / (vals.length - 1)) * 340
    const y = 84 - ((v - min) / span) * 76
    return [x, y]
  })
  const line = coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ')
  const area = `0,90 ${line} 340,90`
  return { line, area }
})

function tileStyle(t, i) {
  // +1px 冗余盖住浮点缝隙；z-index 让大块在下、小块在上（小块文字更易读）
  return {
    left: `${t.x}px`,
    top: `${t.y}px`,
    width: `${Math.max(0, t.w - 1)}px`,
    height: `${Math.max(0, t.h - 1)}px`,
    background: growthColor(t.item.percentile),
    zIndex: 10 + (i > 40 ? 1 : 0),
  }
}

async function loadBoard() {
  loading.value = true
  try {
    const res = await getHotmapBoard({
      mode: mode.value, gender: gender.value, window: window.value,
      performer_type: performerType.value,
    })
    board.value = res
    // 🔴 2026-12-11：不再「当前档没数据就自动切到头部」。
    //    用户点「上升新星 / 遗珠」是想看这一档、并据此决定抓多少位；
    //    自动跳走等于把他选中的档位抢掉，还看不到「去抓取」的入口。
    //    现在留在所选档位，由空状态给出「抓 N 位补齐」按钮。
  } catch (e) {
    board.value = null
  } finally {
    loading.value = false
  }
}

async function loadStatus() {
  try {
    status.value = await getHotmapStatus()
  } catch (e) {
    status.value = { total_rows: 0, day_count: 0, dates: [] }
  }
}

function setMode(v) {
  if (mode.value === v) return
  mode.value = v
  loadBoard()
}
function setGender(v) {
  if (gender.value === v) return
  gender.value = v
  loadBoard()
}
function setWindow(v) {
  if (window.value === v) return
  window.value = v
  loadBoard()
}

function setPerformerType(v) {
  if (performerType.value === v) return
  performerType.value = v
  loadBoard()
}

async function startRefresh() {
  const force = !!forceRefresh.value
  try {
    await ElMessageBox.confirm(
      `将从 PornHub 官方榜单抓取前 ${fetchLimit.value} 位（${gender.value === 'male' ? '男' : '女'}，` +
      '职业演员与认证模特混排在同一页，会一起抓下来并按类型分开统计）。\n' +
      (force
        ? '已勾选「强制重抓」：今天抓过的人会重新抓一遍（刷新播放量）。\n'
        : '今天已经抓过的人会自动跳过（上次没抓完就再点一次，只补剩下的）；要全部重抓请勾「强制重抓」。\n') +
      '限速抓取（6 路并发，整轮复用连接），约需 ' + Math.max(1, Math.round(fetchLimit.value * 2 / 60)) + ' 分钟，可在后台运行，也可以随时点「停止抓取」。',
      '抓取今日榜单',
      { confirmButtonText: '开始抓取', cancelButtonText: '取消', type: 'info' },
    )
  } catch { return }

  refreshing.value = true
  try {
    const res = await refreshHotmap({
      gender: gender.value, limit: fetchLimit.value, list_type: 'both', force,
    })
    ElMessage.success(res?.message || '已开始抓取（后台进行）')
    startPolling()
  } catch (e) {
    // 409 = 已有任务在跑（或上一轮正在收尾），把后端的具体说明透出来；
    // 这里只弹一次 —— 请求已标 silent，全局拦截器不会再补一条。
    const status = e?.response?.status
    const detail = e?.response?.data?.detail
    if (status === 409) {
      ElMessage.warning(detail || '已有一轮抓取在进行，请等它跑完再点')
      startPolling()
    } else {
      ElMessage.error(detail || e?.message || '启动抓取失败')
    }
  } finally {
    refreshing.value = false
  }
}

/** 停止当前这一轮（协作式取消：已抓到的部分会入库） */
async function stopRefresh() {
  cancelling.value = true
  try {
    const res = await cancelHotmap()
    ElMessage.info(res?.message || '已请求停止，正在收尾')
  } catch (e) {
    ElMessage.error(e?.response?.data?.detail || '停止失败（可稍后重试）')
  } finally {
    cancelling.value = false
  }
}

function startPolling() {
  clearPolling()
  const finishedAt = lastRun.value?.finished_at || null
  const begun = Date.now()
  let sawRunning = false
  let staleTicks = 0
  pollTimer = setInterval(async () => {
    // 正常几分钟就结束；窗口放到 90 分钟，避免慢网络/大 limit 半路不再轮询
    if (Date.now() - begun > 90 * 60 * 1000) {
      clearPolling()
      ElMessage.warning('已轮询 90 分钟，停止自动刷新进度；可点「刷新视图」查看结果')
      return
    }
    await loadStatus()
    if (isRunning.value) sawRunning = true

    // 后端看门狗也会判 stale；这里再兜一层：连续两次拿不到 running 就当结束
    if (status.value?.progress?.stale) {
      staleTicks += 1
      if (staleTicks >= 2) {
        clearPolling()
        ElMessage.warning('上一轮抓取已停止更新（可能被中断），已解除「抓取中」状态')
        await loadBoard()
        return
      }
    }

    const run = status.value?.last_run
    const done = sawRunning ? !isRunning.value : false
    const newRun = run && run.finished_at && run.started_at !== finishedAt
    if (done || newRun) {
      clearPolling()
      if (run?.saved !== undefined) {
        if (run.cancelled) {
          ElMessage.warning(`已停止：存 ${run.saved} 位，失败 ${run.failed || 0}`)
        } else if (!run.saved && run.skipped) {
          ElMessage.info(`今天这 ${run.found} 位都已经抓过了（跳过 ${run.skipped} 位）；要刷新播放量请勾「强制重抓」`)
        } else {
          const skipped = run.skipped ? `，跳过已抓 ${run.skipped} 位` : ''
          ElMessage.success(`抓取完成：存 ${run.saved} 位，失败 ${run.failed || 0}${skipped}`)
        }
      }
      await loadBoard()
    }
  }, 5000)
}
function clearPolling() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null }
}

function onTileEnter(e, item) {
  hover.value = { item, x: e.clientX, y: e.clientY }
}
function onTileMove(e) {
  if (hover.value) { hover.value.x = e.clientX; hover.value.y = e.clientY }
}

async function openPerformer(item) {
  if (!item?.slug) return
  drawer.value = true
  detail.value = {
    name: item.name, points: [], photo_url: item.photo_url,
    profile_url: item.profile_url, country: item.country, local: item.local,
  }
  try {
    const res = await getPornhubHotmapPerformer(item.slug)
    if (res) detail.value = { ...res, local: item.local }
  } catch (e) {
    // 历史拿不到不影响抽屉先展示榜单元数据
  }
}

/** 已入库的演员 → 直接跳本地演员详情页 */
function openLocalActor(actorId) {
  if (!actorId) return
  drawer.value = false
  router.push(`/pornhub/actors/${actorId}`)
}

function pickFile() {
  fileInput.value?.click()
}

async function importFile(ev) {
  const file = ev.target.files?.[0]
  if (!file) return
  try {
    const text = await file.text()
    const parsed = JSON.parse(text)
    const rows = Array.isArray(parsed) ? parsed : (parsed.rows || parsed.data || [])
    if (!Array.isArray(rows) || !rows.length) {
      ElMessage.error('文件里没有识别到 rows 数组')
      return
    }
    const res = await importHotmapRows({ rows, source: file.name })
    ElMessage.success(`导入完成：${res.saved} 行${res.skipped ? `，跳过 ${res.skipped} 行` : ''}`)
    await Promise.all([loadStatus(), loadBoard()])
  } catch (e) {
    ElMessage.error('导入失败：文件不是合法 JSON 或格式不匹配')
  } finally {
    ev.target.value = ''
  }
}

function fmtViews(n) {
  const v = Number(n) || 0
  const abs = Math.abs(v)
  if (abs >= 1e9) return (v / 1e9).toFixed(2) + 'B'
  if (abs >= 1e6) return (v / 1e6).toFixed(2) + 'M'
  if (abs >= 1e3) return (v / 1e3).toFixed(1) + 'K'
  return String(Math.round(v))
}

/** 复制未入库演员名单（每行 `名字 | 主页`，方便贴到别处去补） */
async function copyMissing() {
  const miss = (board.value?.items || []).filter(it => it.local?.status === 'missing')
  if (!miss.length) return
  const text = miss.map(it => `${it.name} | ${it.profile_url}`).join('\n')
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success(`已复制 ${miss.length} 位未入库演员`)
  } catch (e) {
    ElMessage.warning('浏览器不允许写剪贴板，可在表格里手动选中复制')
  }
}
function initials(name) {
  return (name || '?').trim().slice(0, 2).toUpperCase()
}
function onAvatarError(e) {
  e.target.style.visibility = 'hidden'
}

onMounted(async () => {
  await nextTick()
  await loadStatus()
  await loadBoard()
  // 进页面时如果上一轮还在跑，直接接上进度轮询（否则用户以为没反应）
  if (isRunning.value) startPolling()
  // 反向视角入口：从演员库点过来时带 ?slug=xxx，直接打开这个人的走势抽屉
  const targetSlug = String(route.query.slug || '').trim()
  if (targetSlug) {
    const hit = (board.value?.items || []).find(it => it.slug === targetSlug)
    if (hit) await openPerformer(hit)
  }
  const el = mapWrap.value
  if (el && typeof ResizeObserver !== 'undefined') {
    ro = new ResizeObserver(entries => {
      const w = entries[0]?.contentRect?.width || 0
      if (w > 200) mapWidth.value = Math.round(w)
    })
    ro.observe(el)
    mapWidth.value = Math.round(el.clientWidth || 960)
  }
})

onBeforeUnmount(() => {
  clearPolling()
  ro?.disconnect()
  ro = null
})
</script>

<style scoped>
.hotmap { display: flex; flex-direction: column; gap: 16px; min-width: 0; }

/* 头部 */
.hm-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }
.hm-title h2 { margin: 0; font-size: 20px; color: var(--text-primary); }
.hm-sub { margin: 4px 0 0; font-size: 12px; color: var(--text-secondary); max-width: 720px; line-height: 1.6; }
.hm-date { margin-left: 6px; color: var(--text-placeholder); }
/* 窗口回退说明：琥珀色，和"数据日/基线"这行区分开，别被当成普通说明文字滑过去 */
.hm-note { margin-left: 6px; color: #e6a23c; }
.hm-actions { display: flex; gap: 8px; align-items: center; }

/* 控制条 */
.hm-controls { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
.hm-seg { display: inline-flex; border: 1px solid var(--hairline, #dcdfe6); border-radius: 10px; overflow: hidden; background: var(--bg-card, #fff); }
.seg-btn {
  border: 0; background: transparent; cursor: pointer; padding: 7px 14px;
  font-size: 13px; color: var(--text-regular, #606266); display: inline-flex;
  align-items: center; gap: 6px; transition: background .15s, color .15s;
}
.seg-btn + .seg-btn { border-left: 1px solid var(--hairline, #dcdfe6); }
.seg-btn:hover { color: var(--accent, #409eff); }
.seg-btn.active { background: var(--accent, #409eff); color: #fff; }
.seg-hint { font-size: 11px; opacity: .65; }
.hm-legend { margin-left: auto; display: flex; align-items: center; gap: 6px; font-size: 11px; color: var(--text-secondary); }
.lg-bar { width: 96px; height: 8px; border-radius: 4px; background: linear-gradient(90deg, hsl(4 58% 33%), hsl(70 64% 38%), hsl(132 68% 40%)); }
.lg-label { white-space: nowrap; }

/* 本地库对照 */
.hm-local { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-left: 8px; }

/* 抓取进度条 */
.hm-running {
  display: flex; align-items: center; gap: 12px; padding: 8px 12px;
  border: 1px solid rgba(64,158,255,.35); border-radius: 10px;
  background: rgba(64,158,255,.08); font-size: 12px; color: var(--text-secondary);
}
.run-label strong { color: var(--accent, #409eff); font-size: 13px; }
.run-fail { color: #e6a23c; margin-left: 6px; }

/* 已入库方片：白描边 + 右下角小标（右上角会和名字打架） */
.hm-tile.owned { box-shadow: inset 0 0 0 2px rgba(255,255,255,.55); }
.tile-owned {
  position: absolute; bottom: 3px; right: 4px; font-size: 9px; line-height: 1;
  color: #0b0f14; background: rgba(255,255,255,.9); border-radius: 3px; padding: 2px 3px;
}
.owned-tag { color: #22c55e; font-weight: 700; }
.known-tag { color: #e6a23c; font-weight: 700; }
.miss-tag { color: var(--text-placeholder, #a8abb2); }

/* 今日之星 */
.hm-mover {
  display: flex; align-items: center; gap: 14px; padding: 12px 16px;
  border: 1px solid var(--hairline, #e4e7ed); border-radius: 12px;
  background: linear-gradient(90deg, rgba(34,197,94,.10), rgba(34,197,94,0) 62%), var(--bg-card, #fff);
}
.mv-avatar { width: 52px; height: 52px; border-radius: 50%; object-fit: cover; background: var(--bg-hover, #f5f7fa); flex: 0 0 auto; }
.mv-avatar-ph { display: flex; align-items: center; justify-content: center; font-weight: 700; color: #16a34a; }
.mv-body { min-width: 0; }
.mv-kicker { font-size: 11px; letter-spacing: .08em; color: #16a34a; text-transform: uppercase; }
.mv-name { font-size: 16px; font-weight: 700; color: var(--text-primary); }
.mv-stats { display: flex; gap: 12px; flex-wrap: wrap; font-size: 12px; color: var(--text-secondary); margin-top: 2px; }
.mv-pct { color: #16a34a; font-weight: 700; }
.hm-mover > :last-child { margin-left: auto; }

/* 树图 */
.hm-map {
  position: relative; border-radius: 12px; overflow: hidden;
  background: #0b0f14; border: 1px solid var(--hairline, #e4e7ed);
  min-height: 360px; padding: 8px;
}
/* 没有数据时不摆一块大黑框：换成和卡片一致的浅底，空状态居中 */
.hm-map.is-empty {
  background: var(--bg-card, #fff); min-height: 300px;
  display: flex; align-items: center; justify-content: center; padding: 24px;
}
.hm-map.is-empty .hm-empty { padding: 0; }
.hm-map-inner { position: relative; width: 100%; }
.hm-tile {
  position: absolute; overflow: hidden; cursor: pointer;
  border-radius: 4px; padding: 6px 7px; box-sizing: border-box;
  transition: filter .12s ease, transform .12s ease;
  box-shadow: inset 0 0 0 1px rgba(0,0,0,.28);
}
.hm-tile:hover { filter: brightness(1.18); transform: scale(1.004); z-index: 99 !important; }
.tile-name {
  font-size: 12px; font-weight: 600; color: #fff; line-height: 1.25;
  text-shadow: 0 1px 2px rgba(0,0,0,.45);
  overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  word-break: break-word;
}
.tile-pct { font-size: 11px; color: rgba(255,255,255,.92); margin-top: 2px; font-variant-numeric: tabular-nums; text-shadow: 0 1px 2px rgba(0,0,0,.4); }
/* 方块里的涨幅一律白字：绿底上再写绿字会糊成一片（.up 是给表格/提示用的） */
.tile-pct.neg { color: #fecaca; }
.tile-dot { font-size: 10px; color: rgba(255,255,255,.8); }
.hm-empty { padding: 24px 0; }

/* 提示 */
.hm-tip {
  position: fixed; z-index: 3000; pointer-events: none;
  background: rgba(17,24,39,.94); color: #fff; border-radius: 8px;
  padding: 8px 10px; font-size: 12px; line-height: 1.5; min-width: 160px;
  box-shadow: 0 8px 24px rgba(0,0,0,.35);
}
.tip-name { font-weight: 700; margin-bottom: 2px; }
.tip-row { display: flex; gap: 8px; align-items: baseline; }
.tip-dim { color: rgba(255,255,255,.62); }
.up { color: #22c55e; }
.down { color: #ef4444; }
.tip-row .up, .tip-row .down { font-weight: 700; }
.strong { font-weight: 700; }

/* 表格 */
.hm-table-card { border: 1px solid var(--hairline, #e4e7ed); border-radius: 12px; background: var(--bg-card, #fff); padding: 12px 14px; }
.hm-table-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; flex-wrap: wrap; margin-bottom: 6px; }
.hm-table-head h3 { margin: 0; font-size: 14px; color: var(--text-primary); }
.dim { color: var(--text-secondary); font-weight: 400; }
.small { font-size: 11px; }
.row-name { color: var(--accent, #409eff); cursor: pointer; }
.row-name:hover { text-decoration: underline; }
.row-tag { margin-left: 6px; }

/* 底部 */
.hm-foot { display: flex; gap: 16px; flex-wrap: wrap; font-size: 12px; color: var(--text-placeholder); }
.hm-warn { color: #e6a23c; cursor: help; }
.hm-empty-actions { display: flex; gap: 8px; justify-content: center; margin-bottom: 8px; }
.hm-empty-tip { font-size: 12px; color: var(--text-secondary); max-width: 460px; margin: 0 auto; line-height: 1.7; }
.hm-file { display: none; }

/* 抽屉 */
.person { display: flex; flex-direction: column; gap: 14px; }
.person-head { display: flex; align-items: center; gap: 12px; }
.person-avatar { width: 56px; height: 56px; border-radius: 50%; object-fit: cover; background: var(--bg-hover, #f5f7fa); }
.person-avatar-ph { display: flex; align-items: center; justify-content: center; font-weight: 700; color: #16a34a; }
.person-name { font-size: 16px; font-weight: 700; color: var(--text-primary); }
.person-meta { font-size: 12px; }
.person-local { margin-top: 4px; }
.person-actions { display: flex; gap: 8px; }
.person-hint { font-size: 12px; line-height: 1.7; margin: 0; }
.spark { width: 100%; height: 90px; background: var(--bg-hover, #f8fafc); border-radius: 8px; }
.spark-axis { display: flex; justify-content: space-between; font-size: 11px; margin-top: -4px; }
.person-link { font-size: 13px; color: var(--accent, #409eff); }
</style>
