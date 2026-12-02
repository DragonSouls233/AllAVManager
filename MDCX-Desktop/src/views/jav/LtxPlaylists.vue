<template>
  <div class="pl-page">
    <header class="hdr">
      <div class="hdr-l">
        <h2>JAV · LTX 片单</h2>
        <div class="sub">
          站点快照 <b>{{ remoteCount }}</b> 个 · 本地自建 <b>{{ localCount }}</b> 个
          <span v-if="savedAt"> · 最近同步 {{ fmtTime(savedAt) }}</span>
        </div>
      </div>
      <div class="hdr-r">
        <el-button plain @click="router.push('/jav/ltx-gap')">返回 LTX 补全</el-button>
        <el-button type="primary" :loading="loading" @click="load">刷新</el-button>
      </div>
    </header>

    <el-alert v-if="err" :title="err" type="error" :closable="false" show-icon class="err" />

    <div class="layout">
      <aside class="side">
        <el-input v-model="kw" placeholder="搜索片单" clearable size="small">
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-radio-group v-model="source" size="small" class="src">
          <el-radio-button value="all">全部</el-radio-button>
          <el-radio-button value="remote">站点快照</el-radio-button>
          <el-radio-button value="local">本地自建</el-radio-button>
        </el-radio-group>
        <div class="list">
          <div
            v-for="p in filteredLists" :key="p.id" class="pl-item"
            :class="{ active: current && current.id === p.id }" @click="select(p)"
          >
            <div class="pl-line">
              <span class="pl-name" :title="p.name">{{ p.name }}</span>
              <span class="pl-count">{{ p.item_count }}</span>
            </div>
            <div class="pl-sub">
              <el-tag size="small" :type="p.source === 'remote' ? 'success' : 'info'" effect="plain">
                {{ p.source === 'remote' ? '站点' : '本地' }}
              </el-tag>
              <span v-if="p.description" class="pl-desc" :title="p.description">{{ p.description }}</span>
            </div>
          </div>
          <el-empty v-if="!loading && !filteredLists.length" description="无匹配片单" :image-size="56" />
        </div>
        <div class="new">
          <el-input v-model="newName" placeholder="新片单名称" size="small" @keyup.enter="create" />
          <el-button size="small" type="primary" @click="create">新建</el-button>
        </div>
      </aside>

      <section class="main" v-loading="loadingItems">
        <template v-if="current">
          <div class="bar">
            <span class="cur">{{ current.name }}</span>
            <el-tag size="small">{{ items.length }} 部</el-tag>
            <el-tag v-if="current.source === 'remote'" size="small" type="success" effect="plain">
              站点快照（{{ current.remote_id }}）
            </el-tag>
            <span class="grow" />
            <el-button
              v-if="current.source === 'local'" size="small" type="danger" plain
              @click="removePlaylist"
            >删除片单</el-button>
          </div>
          <div class="grid">
            <div v-for="it in items" :key="it.code" class="card">
              <div class="cover">
                <img
                  v-if="it.cover" :src="it.cover" loading="lazy"
                  referrerpolicy="no-referrer"
                  @error="$event.target.style.display='none'"
                />
                <span v-else class="ph">{{ it.code.slice(0, 3) }}</span>
                <span class="badge-code">{{ it.code }}</span>
                <span v-if="it.owned" class="badge-own">本地已拥有</span>
              </div>
              <div class="body">
                <div class="title" :title="it.title_ja || it.title">{{ it.title || it.code }}</div>
                <div class="meta">
                  <span v-if="it.maker">{{ it.maker }}</span>
                  <span v-if="it.score">★ {{ Number(it.score).toFixed(1) }}</span>
                </div>
                <div class="acts">
                  <el-button
                    v-if="it.subtitle_url" text size="small" type="success"
                    @click="downloadSubtitle(it)"
                  >下载字幕</el-button>
                  <el-button
                    v-if="(it.resources || []).length" text size="small" type="primary"
                    @click="copyLinks(it)"
                  >复制链接</el-button>
                  <el-button
                    v-if="(it.resources || []).some(r => r.link)" text size="small"
                    :loading="busy === it.code" @click="add115(it)"
                  >115 下载</el-button>
                  <el-button
                    v-if="current.source === 'local'" text size="small" type="danger"
                    @click="removeItem(it.code)"
                  >移除</el-button>
                </div>
              </div>
            </div>
          </div>
          <el-empty v-if="!items.length" description="片单为空" :image-size="70" />
        </template>
        <el-empty v-else description="请从左侧选择片单" :image-size="80" />
      </section>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Search } from '@element-plus/icons-vue'
import {
  getLtxPlaylists, getLtxPlaylistItems, createLtxPlaylist, deleteLtxPlaylist,
  removeLtxPlaylistItem, getLtxSnapshotStatus,
} from '@/api/jav'
import { addPan115OfflineTask } from '@/api'

const router = useRouter()
const loading = ref(false)
const loadingItems = ref(false)
const err = ref('')
const kw = ref('')
const source = ref('all')
const lists = ref([])
const current = ref(null)
const items = ref([])
const newName = ref('')
const busy = ref('')
const savedAt = ref('')

const remoteCount = computed(() => lists.value.filter(p => p.source === 'remote').length)
const localCount = computed(() => lists.value.filter(p => p.source === 'local').length)
const filteredLists = computed(() => {
  const q = kw.value.trim().toUpperCase()
  return lists.value.filter(p => {
    if (source.value !== 'all' && p.source !== source.value) return false
    if (q && !String(p.name).toUpperCase().includes(q)) return false
    return true
  })
})

function fmtTime(v) {
  const m = String(v || '').match(/^\d{4}-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/)
  return m ? `${m[1]}-${m[2]} ${m[3]}:${m[4]}` : String(v || '')
}

async function load() {
  loading.value = true
  err.value = ''
  try {
    lists.value = (await getLtxPlaylists()).lists || []
    try {
      savedAt.value = (await getLtxSnapshotStatus()).saved_at || ''
    } catch (_) { /* 状态接口失败不影响片单展示 */ }
    const target = current.value && lists.value.some(p => p.id === current.value.id)
      ? current.value : lists.value[0]
    if (target) await select(target)
    else { current.value = null; items.value = [] }
  } catch (e) {
    err.value = '加载失败：' + (e.message || e)
  } finally {
    loading.value = false
  }
}

async function select(p) {
  current.value = p
  loadingItems.value = true
  try {
    const r = await getLtxPlaylistItems(p.id)
    items.value = r.items || []
  } catch (e) {
    items.value = []
    ElMessage.error('片单详情加载失败：' + (e.message || e))
  } finally {
    loadingItems.value = false
  }
}

async function create() {
  const name = newName.value.trim()
  if (!name) return ElMessage.warning('请填写片单名称')
  try {
    const p = await createLtxPlaylist({ name })
    newName.value = ''
    source.value = 'local'
    await load()
    await select(p)
    ElMessage.success('片单已创建')
  } catch (e) {
    ElMessage.error('创建失败：' + (e.message || e))
  }
}

async function removePlaylist() {
  if (!current.value || current.value.source !== 'local') return
  try {
    await ElMessageBox.confirm('删除片单不会删除影片，确定继续？', '删除片单', { type: 'warning' })
  } catch (_) { return }
  try {
    await deleteLtxPlaylist(current.value.id)
    current.value = null
    await load()
    ElMessage.success('片单已删除')
  } catch (e) {
    ElMessage.error('删除失败：' + (e.message || e))
  }
}

async function removeItem(code) {
  if (!current.value) return
  try {
    await removeLtxPlaylistItem(current.value.id, code)
    await select(current.value)
    await load()
  } catch (e) {
    ElMessage.error('移除失败：' + (e.message || e))
  }
}

function downloadSubtitle(it) {
  window.open(it.subtitle_url, '_blank', 'noopener,noreferrer')
}

function copyLinks(it) {
  const links = (it.resources || []).map(r => r.link).filter(Boolean)
  if (links.length) navigator.clipboard.writeText(links.join('\n'))
}

async function add115(it) {
  const res = (it.resources || []).find(r => r.link)
  if (!res) return
  busy.value = it.code
  try {
    await addPan115OfflineTask(res.link)
    ElMessage.success(`已提交 115 离线下载：${it.code}`)
  } catch (e) {
    ElMessage.error('提交失败：' + ((e && e.response && e.response.data && e.response.data.detail) || e.message || e))
  } finally {
    busy.value = ''
  }
}

onMounted(load)
</script>

<style scoped>
.pl-page { padding: 16px 20px; height: 100%; box-sizing: border-box; display: flex; flex-direction: column; }
.hdr { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
.hdr h2 { margin: 0; font-size: 18px; }
.sub { margin-top: 4px; font-size: 12px; color: var(--text-placeholder); }
.hdr-r { display: flex; gap: 8px; }
.err { margin-bottom: 10px; }
.layout { flex: 1; min-height: 0; display: flex; gap: 12px; }
.side {
  width: 288px; flex: none; display: flex; flex-direction: column; gap: 8px;
  border-right: 1px solid var(--el-border-color-lighter); padding-right: 10px;
}
.src { display: flex; }
.list { flex: 1; min-height: 0; overflow-y: auto; }
.pl-item {
  padding: 8px 10px; border-radius: 6px; cursor: pointer; margin-bottom: 4px;
  border: 1px solid transparent;
}
.pl-item:hover { background: var(--el-fill-color-light); }
.pl-item.active {
  background: var(--el-color-primary-light-9); border-color: var(--el-color-primary-light-5);
}
.pl-line { display: flex; align-items: center; gap: 8px; }
.pl-name {
  flex: 1; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.pl-count { font-size: 11px; color: var(--el-text-color-secondary); }
.pl-sub { display: flex; align-items: center; gap: 6px; margin-top: 4px; }
.pl-desc {
  font-size: 11px; color: var(--el-text-color-placeholder);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.new { display: flex; gap: 6px; padding-top: 8px; border-top: 1px solid var(--el-border-color-lighter); }
.main { flex: 1; min-width: 0; min-height: 0; overflow-y: auto; }
.bar { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
.cur { font-size: 15px; font-weight: 600; }
.grow { flex: 1; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 10px; }
.card { border: 1px solid var(--el-border-color-lighter); border-radius: 8px; overflow: hidden; }
.cover { position: relative; aspect-ratio: 2 / 3; background: var(--el-fill-color); }
.cover img { width: 100%; height: 100%; object-fit: cover; display: block; }
.ph {
  position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
  color: var(--el-text-color-placeholder); font-weight: 700; font-size: 20px;
}
.badge-code {
  position: absolute; left: 6px; top: 6px; font-size: 10px; padding: 1px 5px;
  background: rgba(0,0,0,.62); color: #fff; border-radius: 4px;
}
.badge-own {
  position: absolute; left: 6px; bottom: 6px; font-size: 10px; padding: 1px 5px;
  background: rgba(16,185,129,.94); color: #fff; border-radius: 4px;
}
.body { padding: 7px 8px 8px; }
.title {
  font-size: 12px; line-height: 1.4; height: 2.8em; overflow: hidden;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
}
.meta { display: flex; gap: 8px; font-size: 10px; color: var(--el-text-color-secondary); margin-top: 4px; }
.acts { display: flex; flex-wrap: wrap; gap: 2px; margin-top: 4px; }
</style>
