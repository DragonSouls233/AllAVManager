<template>
  <div class="ltx-page">
    <header class="hdr">
      <div class="hdr-l">
        <h2>JAV · LTX 库</h2>
        <div class="sub">
          线上 <b>{{ onlineTotal }}</b> 部 / <b>{{ actorTotal }}</b> 演员 ·
          本地 LTX <b>{{ localTotal }}</b> ·
          <b class="warn">新演员 {{ newActorTotal }}</b>
          <span v-if="savedAt"> · 数据 {{ savedAt }}</span>
          <span v-if="syncHint" class="sync" :class="syncBad ? 'bad' : 'ok'"> · {{ syncHint }}</span>
          <span v-if="progressHint" class="progress-hint"> · {{ progressHint }}</span>
          <span v-if="claimQuotaHint" class="claim-hint"> · {{ claimQuotaHint }}</span>
          <!-- 2026-12-29：源站降级响应仍可能 200 成功，但链接字段全空；
               单看同步状态会误判正常，这里按「带链接占比」直接告警。 -->
          <el-tag
            v-if="linksBad"
            type="danger" size="small" effect="dark" class="cred-tag"
            @click="openCredential"
          >下载资源异常（{{ withResources }}/{{ onlineTotal }}）· 点此更新凭证并同步</el-tag>
        </div>
      </div>
      <div class="hdr-r">
        <el-input v-model="actorKw" class="search" placeholder="搜索演员" clearable>
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-checkbox v-model="onlyNew">只看本地没有</el-checkbox>
        <!-- 独立的凭证自助入口：不替换「更新快照」，凭证到期/临期时额外给醒目提示 -->
        <el-tag
          v-if="credNeedsRenew"
          type="danger" size="small" effect="dark" class="cred-tag"
          @click="openCredential"
        >{{ credExpired ? '凭证已过期' : '凭证即将过期' }} · 点此更新</el-tag>
        <el-button plain @click="router.push('/jav/ltx-playlists')">片单</el-button>
        <el-button :type="credNeedsRenew ? 'warning' : 'default'" plain @click="openCredential">
          凭证设置
        </el-button>
        <!-- 2026-12-29 源站改版：真实下载链接须按需领取（每日限额） -->
        <el-button
          :type="claimRemain > 0 ? 'success' : 'default'" plain
          :loading="claiming" :disabled="!claimRemain"
          @click="claimLinks()"
        >领取链接（{{ claimRemain }}/{{ claimLimit }}）</el-button>
        <el-button type="primary" :loading="loading" @click="updateSnapshot">更新快照</el-button>
      </div>
    </header>

    <!-- 自动化常驻状态栏：分批进度 / 签到与贡献值 / 账号身份 / 今日额度 / 自动任务计划 -->
    <div class="auto-bar">
      <div class="ab-row">
        <div v-if="progressHint" class="ab-progress">
          <span class="ab-label">快照进度</span>
          <el-progress :percentage="progressPct" :stroke-width="10" style="width: 220px" />
          <span class="ab-text">{{ progressHint }}</span>
        </div>
        <el-tag size="small" :type="checkinTagType" effect="light">{{ checkinTagText }}</el-tag>
        <el-button size="small" plain :loading="checkingIn" @click="doCheckinNow">立即签到</el-button>
        <el-tag
          size="small" effect="light"
          :type="accountStateInfo && accountStateInfo.authenticated ? 'success' : 'warning'"
          class="ab-click"
          title="当前凭证在源站的身份（游客身份表示缺 ltx_u，每日额度只有 60 且账号签到不累积）"
          @click="openCredential"
        >{{ accountTagText }}</el-tag>
        <el-tag size="small" type="info" effect="plain">{{ quotaTagText }}</el-tag>
        <el-tag
          size="small" effect="light"
          :type="javdbFillTagType"
          :title="'JAVDB 里带 LTX 标记的破解磁力写进 LTX 库。为保护账号已改为手动慢速（2.5s/部），遇封禁/限流自动熔断，不占 LTX 源站领取额度'"
        >{{ javdbFillTagText }}</el-tag>
        <el-button size="small" type="success" plain :loading="javdbFilling" :disabled="javdbFillRunning || javdbBanActive" @click="doJavdbFillNow">
          {{ javdbFillRunning ? 'JAVDB 补链中…' : (javdbBanActive ? 'JAVDB 冷却中' : 'JAVDB 慢速补链') }}
        </el-button>
        <el-button size="small" text type="primary" :loading="statusLoading" @click="refreshAutoStatus">刷新状态</el-button>
      </div>
      <div class="ab-jobs">自动任务：{{ autoJobsText }}</div>
      <div class="ab-jobs ab-prio">{{ claimPriorityHint }}；LTX 源站领取与 JAVDB 补链共用这一优先级</div>
    </div>

    <el-alert v-if="err" :title="err" type="error" :closable="false" show-icon class="err" />

    <div class="layout">
      <!-- 演员列表 -->
      <aside class="side" v-loading="loading">
        <div
          v-for="a in filteredActors"
          :key="a.name"
          class="actor"
          :class="{ active: a.name === current, 'is-new': a.is_new }"
          @click="selectActor(a.name)"
        >
          <span class="ava">
            <span class="ava-l">{{ (a.name || '?').slice(0, 1) }}</span>
            <img
              v-if="a.avatar"
              :src="a.avatar"
              loading="lazy"
              referrerpolicy="no-referrer"
              @error="$event.target.style.display = 'none'"
            />
          </span>
          <span class="meta">
            <span class="aname" :title="a.name">{{ a.name }}</span>
            <span class="abar">
              本地 <b :class="{ good: a.have > 0 }">{{ a.have }}</b> / {{ a.count }}
              <span class="dot" v-if="a.is_new">新</span>
            </span>
          </span>
        </div>
        <el-empty v-if="!loading && !filteredActors.length" description="无匹配演员" :image-size="56" />
      </aside>

      <!-- 作品网格 -->
      <section class="main">
        <div class="bar">
          <span class="cur">{{ current || '—' }}</span>
          <el-tag v-if="currentInfo && currentInfo.is_new" type="danger" size="small" effect="dark">本地没有</el-tag>
          <span class="muted">本地 {{ currentInfo ? currentInfo.have : 0 }} / 线上 {{ currentInfo ? currentInfo.count : 0 }}</span>
          <span class="grow" />
          <el-checkbox v-model="onlyMissingItems">只看缺失</el-checkbox>
          <el-select v-model="sortBy" size="small" style="width: 108px">
            <el-option label="日期 ↓" value="date" />
            <el-option label="评分 ↓" value="score" />
            <el-option label="番号 ↑" value="code" />
          </el-select>
          <el-button size="small" type="primary" plain :disabled="!missingLinksCount" @click="copyActorMissing">
            复制缺失链接（{{ missingLinksCount }}）
          </el-button>
        </div>

        <div class="scroll" v-loading="loadingActor">
          <div v-if="sortedItems.length" class="grid">
            <div v-for="it in sortedItems" :key="it.code" class="card">
              <div class="cover cover-click" title="点击查看预览 / 字幕 / 下载资源" @click="openDetail(it)">
                <img
                  v-if="it.cover || it.jav_id"
                  :src="it.cover || `${apiBase}/jav/movies/${it.jav_id}/cover/file`"
                  loading="lazy"
                  referrerpolicy="no-referrer"
                  @error="$event.target.style.display = 'none'"
                />
                <span class="ph" v-else>{{ it.code.slice(0, 3) }}</span>
                <span class="badge-code" title="点击复制番号" @click="copyText(it.code)">{{ it.code }}</span>
                <span v-if="it.score" class="badge-score">★ {{ Number(it.score).toFixed(1) }}</span>
                <span class="badge-state" :class="it.owned ? 'own' : 'miss'">{{ it.owned ? '已拥有' : '缺失' }}</span>
                <!-- 2026-12-02 站点改版：每部有 2~5 个资源版本，点徽标展开逐个复制。
                     这是新增的可选入口，原「复制链接」（主链接）按钮保持不变。 -->
                <el-popover
                  v-if="(it.resources || []).length > 1"
                  placement="top" :width="380" trigger="click"
                  popper-class="ltx-res-popper"
                >
                  <template #reference>
                    <span class="badge-res" :title="'共 ' + it.resources.length + ' 个资源，点击查看'">
                      {{ it.resources.length }} 资源
                    </span>
                  </template>
                  <div class="res-title">{{ it.code }} · 共 {{ it.resources.length }} 个资源</div>
                  <div v-for="(r, idx) in it.resources" :key="idx" class="res-row">
                    <span class="res-type" :class="r.type">{{ r.type || 'link' }}</span>
                    <span class="res-size">{{ fmtSize(r.size) }}</span>
                    <span class="res-link" :title="r.link">{{ shortLink(r.link) }}</span>
                    <el-button text size="small" type="primary" @click="copyText(r.link)">复制</el-button>
                  </div>
                </el-popover>
              </div>
              <div class="body">
                <div class="title" :title="it.title_ja ? it.title + '\n' + it.title_ja : it.title">
                  {{ it.title || it.code }}
                </div>
                <div class="meta2">
                  <span v-if="it.date">{{ it.date }}</span>
                  <span v-if="it.maker" class="maker">{{ it.maker }}</span>
                </div>
                <div v-if="(it.genres || []).length" class="genre-line" :title="it.genres.join(' / ')">
                  <span v-for="g in it.genres.slice(0, 3)" :key="g" class="genre-tag">{{ g }}</span>
                  <span v-if="it.genres.length > 3" class="genre-more">+{{ it.genres.length - 3 }}</span>
                </div>
                <div class="acts">
                  <span class="kind" :class="kind(it)">{{ kindLabel(it) }}</span>
                  <span class="grow" />
                  <el-button v-if="(it.links || []).length" text size="small" type="primary" @click="copyText(it.links.join('\n'))">复制链接</el-button>
                  <el-button
                    v-else-if="(it.resources || []).length && !it.owned"
                    text size="small" type="success" :loading="claiming"
                    :disabled="!claimRemain" :title="claimQuotaHint || '领取该作品真实下载链接'"
                    @click="claimLinks([{ code: it.code, resourceId: it.resources[0].id }])"
                  >{{ claimRemain ? '领取链接' : '额度已用完' }}</el-button>
                  <el-button v-if="it.jav_id" text size="small" @click="openLocal(it.jav_id)">打开本地</el-button>
                </div>
              </div>
            </div>
          </div>
          <el-empty v-else-if="!loadingActor" description="该演员暂无作品" />
        </div>
      </section>
    </div>

    <!-- LTX 同步凭证自助更新：站点 ltx_pass 约 7 天到期且不会自动续签，
         到期后用户可直接在 LTX 库页自己粘贴更新，无需找运维 / 重启服务。 -->
    <el-dialog v-model="credDialog" title="LTX 同步凭证设置" width="640px" :close-on-click-modal="false">
      <el-alert
        v-if="credInfo"
        :type="credExpired ? 'error' : (credNeedsRenew ? 'warning' : 'success')"
        :closable="false" show-icon class="cred-alert"
      >
        <template #title>{{ credSummary }}</template>
      </el-alert>
      <el-alert
        v-if="credInfo && credInfo.env_override"
        type="warning" :closable="false" show-icon class="cred-alert"
        title="当前由环境变量 MDCX_LTX_COOKIE 生效，此处保存的文件不会生效；如需用页面更新请先移除该环境变量"
      />
      <div class="cred-help">
        <p>
          源站有人机验证，同步需带 <code>ltx_pass</code> 凭证（约 7 天有效，站点不会自动续期）。
          取凭证时连同 <code>ltx_u</code> 一起带上即可。
          到期后按下面步骤重新取一次，粘贴保存即可，<b>无需重启服务</b>：
        </p>
        <ol>
          <li>在浏览器打开 <b>https://ltxlib.dpdns.org/</b> 并通过验证，能看到影片列表；</li>
          <li>按 <b>F12</b> → <b>Network</b> → 刷新 → 点 <code>POST /api/items/query</code> 请求（2026-12-29 源站改版后，下载链接只在这个接口里返回）；</li>
          <li>在 <b>Request Headers</b> 的 <code>Cookie:</code> 行里取 <code>ltx_pass</code>、<code>ltx_u</code> 两项。既可以把 <b>整行 Cookie 直接粘进第一个框</b>（自动识别，其余项自动忽略），也可以把值分别填到对应框里。</li>
        </ol>
        <p class="cred-warn">
          ⚠️ <b>不要填 <code>ltx_crypto</code> 和 <code>cf_clearance</code></b>：
          前者由服务端握手自动下发、绑定单次会话，填进来会与会话内的同名 cookie 冲突，
          表现为「握手成功但拉数据 428」；后者经实测并非必需。
        </p>
      </div>
      <div class="cred-fields">
        <div class="cred-field">
          <label class="cred-field-label">ltx_pass <span class="cred-req">必填</span></label>
          <el-input
            v-model="credPassValue" clearable
            placeholder="整行 Cookie 或只粘 ltx_pass 的值，例如 3be34e...（约 7 天有效）"
          >
            <template #prepend>ltx_pass=</template>
          </el-input>
        </div>
        <div class="cred-field">
          <label class="cred-field-label">ltx_u <span class="cred-opt">选填</span></label>
          <el-input
            v-model="credUValue" clearable
            placeholder="只粘贴 = 后面的值，例如 755ea0...（站点用户标记）"
          >
            <template #prepend>ltx_u=</template>
          </el-input>
        </div>
      </div>
      <el-checkbox v-model="credRefreshAfterSave" class="cred-check">保存后立即同步一次快照</el-checkbox>
      <div v-if="credResult" class="cred-result" :class="credResultOk ? 'ok' : 'bad'">
        {{ credResultText }}
      </div>

      <!-- 账号密码自动登录（重点项目自动化） -->
      <el-divider class="acct-divider">账号自动登录（自动续期）</el-divider>
      <div class="acct-box">
        <div class="acct-desc">
          <p>
            保存 LTX 账号邮箱和密码后，服务端每天 <b>00:03</b> 及 <b>6 / 12 / 18 / 23 点 50 分</b>自动体检凭证；
            临期或过期时先尝试<b>自动登录换新凭证</b>，再执行签到、快照和领取。
          </p>
          <p class="acct-limit">
            限制说明：若 ltx_pass 被源站<b>提前作废</b>，登录接口同样被站点验证拦截，此时仍需按上方步骤粘贴一次新 Cookie。
            <template v-if="acctInfo && acctInfo.configured">
              当前已配置：<b>{{ acctInfo.email }}</b>。
            </template>
            <template v-else>当前尚未配置账号密码。</template>
          </p>
          <p v-if="acctInfo && acctInfo.last_login_at" class="acct-last">
            上次登录：{{ acctInfo.last_login_at }} · {{ acctInfo.last_login_ok ? '成功' : ('失败：' + (acctInfo.last_error || '')) }}
          </p>
        </div>
        <div class="acct-fields">
          <el-input v-model="acctEmail" clearable placeholder="LTX 账号邮箱，例如 name@example.com" />
          <el-input
            v-model="acctPassword" type="password" show-password
            :placeholder="acctInfo && acctInfo.has_password ? '密码（留空表示不修改已保存密码）' : '密码（至少 8 位）'"
          />
        </div>
        <div class="acct-btns">
          <el-button size="small" :loading="acctSaving" @click="saveAccount(false)">保存账号</el-button>
          <el-button size="small" type="primary" plain :loading="acctSaving" @click="saveAccount(true)">保存并登录测试</el-button>
          <el-button
            v-if="acctInfo && acctInfo.configured"
            size="small" text type="danger" :loading="acctSaving" @click="removeAccount"
          >清除账号</el-button>
        </div>
        <div v-if="acctResult" class="cred-result" :class="acctResultOk ? 'ok' : 'bad'">{{ acctResult }}</div>
      </div>

      <template #footer>
        <el-button @click="credDialog = false">关闭</el-button>
        <el-button type="primary" :loading="credSaving" @click="saveCredential">保存并验证</el-button>
      </template>
    </el-dialog>

    <!-- 2026-12-02 详情弹窗：封面点进去，看预览精灵图 / 字幕 / 多资源下载 -->
    <el-dialog
      v-model="detailVisible" width="900px" top="3vh"
      :title="detailItem ? detailItem.code + ' · ' + detailItem.title : '作品详情'"
      class="ltx-detail"
    >
      <div v-if="detailItem" class="dt-head">
        <img v-if="detailItem.cover" :src="detailItem.cover" class="dt-cover" referrerpolicy="no-referrer" />
        <div class="dt-info">
          <div class="dt-title">{{ detailItem.title }}</div>
          <div v-if="detailItem.title_ja" class="dt-ja">原题：{{ detailItem.title_ja }}</div>
          <div class="dt-meta">
            <span v-if="detailItem.maker">{{ detailItem.maker }}</span>
            <span v-if="detailItem.director">导演 {{ detailItem.director }}</span>
            <span v-if="detailItem.date">{{ detailItem.date }}</span>
            <span v-if="detailItem.score">★ {{ Number(detailItem.score).toFixed(1) }}</span>
            <span v-if="detailItem.size">{{ fmtSize(detailItem.size) }}</span>
          </div>
          <div v-if="(detailItem.genres || []).length" class="dt-genres">
            <span v-for="g in detailItem.genres" :key="g" class="genre-tag">{{ g }}</span>
          </div>
          <div class="dt-actions">
            <el-button
              v-if="detailItem.subtitle_url" type="success" plain size="small"
              @click="downloadSubtitle(detailItem)"
            >下载中文字幕</el-button>
            <el-button v-if="detailItem.javdb_url" size="small" @click="openUrl(detailItem.javdb_url)">JavDB</el-button>
            <el-button size="small" @click="addToPlaylist(detailItem.code)">加入片单</el-button>
          </div>
        </div>
      </div>

      <div v-if="detailItem && detailItem.shot" class="dt-section">
        <div class="dt-sec-title">
          预览截图 <span v-if="shotInfo" class="muted">（{{ shotInfo.tiles.length }} 帧，点击放大）</span>
          <span v-else-if="!shotInfo" class="muted">（加载中/单图）</span>
        </div>
        <div v-if="shotInfo" class="shot-grid">
          <div
            v-for="t in shotInfo.tiles" :key="t.index" class="shot-frame"
            :style="{ aspectRatio: t.ar }" @click="openLightbox(detailItem.shot)"
          >
            <img :src="detailItem.shot" :style="tileImageStyle(t)" referrerpolicy="no-referrer" loading="lazy" />
            <span class="shot-idx">{{ t.index + 1 }}</span>
          </div>
        </div>
        <div v-else class="shot-single">
          <img :src="detailItem.shot" referrerpolicy="no-referrer" @click="lightboxUrl = detailItem.shot" />
        </div>
      </div>

      <div v-if="detailItem" class="dt-section">
        <div class="dt-sec-title">
          下载资源<span v-if="(detailItem.resources || []).length">（{{ detailItem.resources.length }}）</span>
          <span v-else class="muted">（源站暂未提供，可更新凭证后重新同步）</span>
        </div>
        <div v-for="(r, idx) in detailItem.resources || []" :key="idx" class="dt-res">
          <span class="res-type" :class="r.type">{{ r.type === 'magnet' ? '磁力' : (r.type || 'link') }}</span>
          <span v-if="r.name" class="res-name" :title="r.name">{{ r.name }}</span>
          <span class="res-size">{{ fmtSize(r.size) }}</span>
          <span v-if="r.added_at" class="res-date">{{ fmtAdded(r.added_at) }}</span>
          <span class="res-file" :title="r.link">{{ shortLink(r.link) }}</span>
          <el-button
            v-if="!r.link" text size="small" type="success" :loading="claiming"
            :disabled="!claimRemain" :title="claimQuotaHint || '领取该资源真实下载链接'"
            @click="claimLinks([{ code: detailItem.code, resourceId: r.id }])"
          >{{ claimRemain ? '领取' : '额度已用完' }}</el-button>
          <template v-else>
            <el-button text size="small" @click="copyText(r.link)">复制</el-button>
            <el-button text size="small" type="primary" :loading="busyLink === r.link" @click="submit115(r, detailItem)">115 离线</el-button>
            <el-button
              v-if="r.type === 'magnet'" text size="small" :loading="busyLink === r.link"
              @click="submitDownloader(r, detailItem)"
            >下载器</el-button>
          </template>
        </div>
        <!-- 旧快照只有主 links、无 resources 时，详情弹窗仍可复制主链接 -->
        <div v-if="!(detailItem.resources || []).length && (detailItem.links || []).length" class="dt-res">
          <span class="res-type">主链接</span>
          <span class="res-file" :title="detailItem.links[0]">{{ shortLink(detailItem.links[0]) }}</span>
          <el-button text size="small" type="primary" @click="copyText(detailItem.links[0])">复制</el-button>
        </div>
      </div>
      <template #footer><el-button @click="detailVisible = false">关闭</el-button></template>
    </el-dialog>

    <!-- 精灵图点击放大 -->
    <el-dialog v-model="lightboxVisible" width="90%" top="2vh" :show-close="true">
      <img v-if="lightboxUrl" :src="lightboxUrl" class="lightbox-img" referrerpolicy="no-referrer" />
    </el-dialog>

    <!-- 片单抽屉：入口在页头「片单」按钮，独立于现有操作 -->
    <el-drawer v-model="playlistVisible" title="LTX 片单" size="540px">
      <div class="pl-new">
        <el-input v-model="newPlaylistName" placeholder="新片单名称" @keyup.enter="createPlaylist" />
        <el-button type="primary" @click="createPlaylist">新建</el-button>
      </div>
      <div class="pl-list">
        <div
          v-for="p in playlists" :key="p.id" class="pl-item"
          :class="{ active: currentPlaylist && currentPlaylist.id === p.id }"
          @click="openPlaylist(p.id)"
        >
          <span class="pl-name">{{ p.name }}</span>
          <span class="pl-count">{{ p.item_count }}</span>
          <el-button text size="small" type="danger" @click.stop="removePlaylist(p.id)">删除</el-button>
        </div>
        <el-empty v-if="!playlists.length" description="还没有片单，先新建一个" :image-size="60" />
      </div>
      <div v-if="currentPlaylist" class="pl-items">
        <div class="pl-sec">{{ currentPlaylist.name }} · {{ currentPlaylist.items.length }} 部</div>
        <div v-for="it in currentPlaylist.items" :key="it.code" class="pl-row">
          <img v-if="it.cover" :src="it.cover" class="pl-thumb" referrerpolicy="no-referrer" />
          <span class="pl-code">{{ it.code }}</span>
          <span class="pl-title" :title="it.title">{{ it.title }}</span>
          <el-button text size="small" type="danger" @click="removeFromPlaylist(it.code)">移除</el-button>
        </div>
        <el-empty v-if="!currentPlaylist.items.length" description="片单为空，点影片详情可加入" :image-size="60" />
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Search } from '@element-plus/icons-vue'
import {
  getLtxLibrary, getLtxActor, refreshLtxSnapshot,
  getLtxCredential, saveLtxCredential,
  getLtxAccount, saveLtxAccount, deleteLtxAccount,
  getLtxClaimStatus, claimLtxLinks, getLtxSnapshotStatus, checkinLtxNow, triggerLtxJavdbFill,
  getLtxPlaylists, createLtxPlaylist, deleteLtxPlaylist, getLtxPlaylistItems,
  addLtxPlaylistItem, removeLtxPlaylistItem,
} from '@/api/jav'
import { addPan115OfflineTask, addDownloaderTask } from '@/api'
import { loadShotTiles, tileImageStyle } from '@/utils/ltxShots'

// 同源静态图片地址前缀（LTX 条目无自身封面时，回退到本地 JAV 库同番号封面）
const apiBase = `${window.location.origin}/api/v1`

const router = useRouter()

const loading = ref(false)
const loadingActor = ref(false)
const err = ref('')
const actorKw = ref('')
const onlyNew = ref(false)
const onlyMissingItems = ref(false)
const sortBy = ref('date')

const onlineTotal = ref(0)
const actorTotal = ref(0)
const localTotal = ref(0)
const newActorTotal = ref(0)
const savedAt = ref('')
const syncStatus = ref(null)
const actors = ref([])
const current = ref('')
const currentItems = ref([])

// 2026-12-02 详情弹窗：封面点进去看预览精灵图 / 字幕 / 多资源下载
const detailVisible = ref(false)
const detailItem = ref(null)
const shotInfo = ref(null)     // { tiles, cols, rows }
const lightboxUrl = ref('')
const lightboxVisible = ref(false)
const busyLink = ref('')

// 片单（本地）
const playlistVisible = ref(false)
const playlists = ref([])
const currentPlaylist = ref(null)
const newPlaylistName = ref('')

// LTX 同步凭证（ltx_pass）自助管理
const credInfo = ref(null)
const credDialog = ref(false)
const credPassValue = ref('')    // ltx_pass（必填）
const credUValue = ref('')       // ltx_u（选填）
// 刻意不提供 ltx_crypto / cf_clearance 输入框：前者由握手下发（填了必 428），后者非必需
const credSaving = ref(false)
const credResult = ref(null)
const credRefreshAfterSave = ref(true)

// LTX 账号密码自动登录
const acctInfo = ref(null)
const acctEmail = ref('')
const acctPassword = ref('')
const acctSaving = ref(false)
const acctResult = ref('')
const acctResultOk = ref(true)

// 2026-12-29 源站按需领取下载链接（每日限额）
const claimStatus = ref({})
const claiming = ref(false)
const claimQuota = computed(() => claimStatus.value?.quota || {})
const claimRemain = computed(() => Number(claimQuota.value.remaining ?? 0))
const claimLimit = computed(() => Number(claimQuota.value.limit ?? 0))
const claimQuotaHint = computed(() => {
  const q = claimQuota.value
  if (!q || !q.limit || Number(q.remaining) > 0) return ''
  return `今日领取额度已用完（${q.used}/${q.limit}），次日 00:10 自动领取`
})

// 2026-12-29 分批快照：后台按每批 10 页推进，页头显示当前进度
const progressHint = computed(() => {
  const p = syncStatus.value && syncStatus.value.progress
  if (!p || p.done) return ''
  const total = Number(p.total) || 0
  const next = Number(p.next_offset) || 0
  const pct = total ? Math.min(100, Math.round((next / total) * 100)) : 0
  const label = p.mode === 'full' ? '分批快照' : '增量快照（只抓新增）'
  const nc = p.new_codes != null ? `，本轮新增 ${p.new_codes} 部` : ''
  return `${label} 已抓 ${next}/${total}（${pct}%）${nc}，已自动推进`
})

// 自动化常驻状态栏计算属性
const checkingIn = ref(false)
const statusLoading = ref(false)
const progressPct = computed(() => {
  const p = syncStatus.value && syncStatus.value.progress
  if (!p) return 0
  const total = Number(p.total) || 0
  const next = Number(p.next_offset) || 0
  return total ? Math.min(100, Math.round((next / total) * 100)) : 0
})
const checkinInfo = computed(() => (syncStatus.value && syncStatus.value.checkin) || null)
const accountStateInfo = computed(() => (syncStatus.value && syncStatus.value.account_state) || null)
const claimQuotaInfo = computed(() =>
  (syncStatus.value && syncStatus.value.claim_quota && syncStatus.value.claim_quota.limit != null)
    ? syncStatus.value.claim_quota
    : (claimQuota.value || {})
)
const autoJobsText = computed(() => {
  const list = (syncStatus.value && syncStatus.value.auto_jobs) || []
  if (list.length) return list.join('；')
  return '每天 00:03 自动签到；00:06 目录检查；00:10 自动领取；每 30s 分批续跑；6/12/18/23 点 50 分凭证体检'
})
const claimPriorityHint = computed(() => {
  return (syncStatus.value && syncStatus.value.claim_priority_hint) ||
    '优先级：本地拥有率高、缺口小的演员优先（如 105/109 > 99/109 > 69/96）'
})
const javdbFilling = ref(false)
const javdbFillInfo = computed(() => (syncStatus.value && syncStatus.value.javdb_fill) || null)
const javdbFillRunning = computed(() => !!(javdbFillInfo.value && javdbFillInfo.value.running))
const javdbBanInfo = computed(() => (javdbFillInfo.value && javdbFillInfo.value.javdb_ban) || null)
const javdbBanActive = computed(() => !!(javdbBanInfo.value && javdbBanInfo.value.active))
const javdbFillTagType = computed(() => {
  const f = javdbFillInfo.value
  if (!f) return 'info'
  if (javdbBanActive.value) return 'danger'
  if (f.running) return 'primary'
  if (f.last_error) return 'danger'
  if (Number(f.last_added) > 0) return 'success'
  return 'info'
})
const javdbFillTagText = computed(() => {
  const f = javdbFillInfo.value
  if (!f) return 'JAVDB 补链：状态读取中'
  if (javdbBanActive.value) {
    const mins = Math.max(1, Math.ceil(Number(javdbBanInfo.value.remaining_seconds || 0) / 60))
    const h = Math.floor(mins / 60)
    const m = mins % 60
    return `JAVDB 账号风控冷却中（剩 ${h ? h + ' 小时 ' : ''}${m} 分，防封号保护）`
  }
  if (f.running) {
    const cur = f.current_code ? `（正在查 ${f.current_code}）` : ''
    return `JAVDB 慢速补链中：${f.checked || 0}/${f.total || 0}，已补 ${f.added || 0} 部${cur}`
  }
  if (f.last_finished_at) {
    if (f.last_error && !Number(f.last_checked)) return `JAVDB 补链暂停：${String(f.last_error).slice(0, 26)}`
    return `JAVDB 补链：上次补入 ${f.last_added || 0} 部（累计 ${f.total_added_all || 0} 部）`
  }
  return 'JAVDB 补链：手动慢速模式（已暂停每日自动跑）'
})
const checkinTagType = computed(() => {
  const c = checkinInfo.value
  const a = accountStateInfo.value
  if (c && c.ok) return 'success'
  if (a && a.checkedInToday) return 'success'
  if (c && c.ok === false) return 'danger'
  return 'info'
})
const checkinTagText = computed(() => {
  const a = accountStateInfo.value
  const c = checkinInfo.value
  const score = a?.score ?? c?.score
  const cnt = a?.checkins ?? c?.checkins
  const tail = [score != null ? `贡献值 ${score}` : '', cnt != null ? `累计 ${cnt} 天` : ''].filter(Boolean).join(' · ')
  if ((c && c.ok) || (a && a.checkedInToday)) return `今日已签到${tail ? '（' + tail + '）' : ''}`
  if (c && c.ok === false) return '签到失败：' + String(c.error || '').slice(0, 30)
  return '今日待签到（00:03 自动执行）'
})
const accountTagText = computed(() => {
  const a = accountStateInfo.value
  if (!a) return '读取账号状态中…'
  if (a.authenticated) return `账号 ${a.email || ''} · Lv.${a.tier ?? '?'}`
  return '游客身份（未登录账号）'
})
const quotaTagText = computed(() => {
  const q = claimQuotaInfo.value || {}
  if (q.limit == null) return '今日额度：未知'
  return `今日领取额度：${q.used ?? 0}/${q.limit}（剩 ${q.remaining ?? 0}）`
})

async function refreshAutoStatus() {
  statusLoading.value = true
  try {
    const st = await getLtxSnapshotStatus()
    if (st) syncStatus.value = st
    claimStatus.value = (await getLtxClaimStatus().catch(() => ({}))) || {}
  } catch (e) {
    ElMessage.warning('刷新状态失败：' + ((e && e.message) || e))
  } finally {
    statusLoading.value = false
  }
}

async function doCheckinNow() {
  checkingIn.value = true
  try {
    const res = await checkinLtxNow()
    if (res && res.ok) {
      ElMessage.success(res.result && res.result.already ? '今天已经签到过了' : '签到成功，贡献值已到账')
    } else {
      ElMessage.warning('签到未完成：' + ((res && res.result && res.result.error) || '未知原因'))
    }
    await refreshAutoStatus()
  } catch (e) {
    const detail = (e && e.response && e.response.data && e.response.data.detail) || e.message || e
    ElMessage.error('签到失败：' + detail)
  } finally {
    checkingIn.value = false
  }
}

/**
 * 同步状态文案。
 *
 * 老页头只显示 `savedAt`（= MAX(fetched_at)，数据入库时间），一旦同步失败它就
 * 停在旧日期，看着像「从来没自动同步过」——2026-11-09/10 的 429 限流正是如此。
 * 这里改成直说「上次同步 成功/失败 + 距今多久」，且超过 30 小时未成功就标红。
 */
const syncBad = computed(() => {
  const s = syncStatus.value
  if (!s) return false
  if (s.last_try_ok === false) return true
  return typeof s.stale_hours === 'number' && s.stale_hours > 30
})

const syncHint = computed(() => {
  const s = syncStatus.value
  if (!s || !s.last_try_at) return ''
  const ago = typeof s.stale_hours === 'number' ? `，已 ${s.stale_hours}h 未成功` : ''
  if (s.last_try_ok) return `上次同步 ${fmtTime(s.last_try_at)}`
  const why = s.last_http === 429 ? '远程限流 429' : s.last_error || '抓取失败'
  return `上次同步失败 ${fmtTime(s.last_try_at)}（${why}${ago}）`
})

// 2026-12-29：源站目录接口不再返回 link，只给 resources（真实链接按需 claim）。
// 实测全库约 5% 的作品有资源（长尾影片源站本身无资源），故 <2% 才判定同步降级。
const withResources = computed(() => {
  const s = syncStatus.value
  const n = s && s.with_resources
  return typeof n === 'number' ? n : null
})
const linksBad = computed(() => {
  const n = withResources.value
  return n !== null && onlineTotal.value > 0 && n / onlineTotal.value < 0.02
})

function fmtTime(v) {
  // "2026-11-10T14:52:18" → "11-10 14:52"
  const m = String(v || '').match(/^\d{4}-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/)
  return m ? `${m[1]}-${m[2]} ${m[3]}:${m[4]}` : String(v || '')
}

// 2026-12-02 多资源展示：站点 resources 带 size(字节) 与长链接，摘要显示即可
function fmtSize(b) {
  const n = Number(b) || 0
  if (!n) return ''
  if (n >= 1073741824) return (n / 1073741824).toFixed(1) + 'G'
  if (n >= 1048576) return Math.round(n / 1048576) + 'M'
  return String(n)
}

function shortLink(link) {
  const s = String(link || '')
  return s.length > 42 ? s.slice(0, 22) + '…' + s.slice(-16) : s
}

// 源站 resources[].added_at 可能是毫秒时间戳字符串或 ISO 日期
function fmtAdded(v) {
  const n = Number(v)
  if (Number.isFinite(n) && n > 1e12) return new Date(n).toISOString().slice(0, 10)
  return String(v || '').slice(0, 10)
}

// ---------------- 详情弹窗 / 字幕 / 下载 ----------------
async function openDetail(it) {
  detailItem.value = it
  shotInfo.value = null
  lightboxUrl.value = ''
  detailVisible.value = true
  if (it.shot) shotInfo.value = await loadShotTiles(it.shot)
}

function openUrl(url) {
  if (url) window.open(url, '_blank', 'noopener,noreferrer')
}

function openLightbox(url) {
  lightboxUrl.value = url
  lightboxVisible.value = true
}

function downloadSubtitle(it) {
  if (!it.subtitle_url) return
  // 站点字幕是 subtitlecat 直链，多为机翻；新窗口打开由浏览器下载
  window.open(it.subtitle_url, '_blank', 'noopener,noreferrer')
}

async function submit115(res, it) {
  busyLink.value = res.link
  try {
    await addPan115OfflineTask(res.link)
    ElMessage.success(`已提交 115 离线下载：${it.code}`)
  } catch (e) {
    ElMessage.error('提交失败：' + ((e && e.response && e.response.data && e.response.data.detail) || e.message || e))
  } finally {
    busyLink.value = ''
  }
}

async function submitDownloader(res, it) {
  busyLink.value = res.link
  try {
    await addDownloaderTask({ url: res.link, name: `${it.code} ${res.type || ''}` })
    ElMessage.success(`已添加到下载器：${it.code}`)
  } catch (e) {
    ElMessage.error('添加失败：' + ((e && e.response && e.response.data && e.response.data.detail) || e.message || e))
  } finally {
    busyLink.value = ''
  }
}

// ---------------- 片单 ----------------
async function loadPlaylists() {
  try {
    playlists.value = (await getLtxPlaylists()).lists || []
  } catch (e) {
    ElMessage.error('片单加载失败：' + (e.message || e))
  }
}

async function openPlaylists() {
  playlistVisible.value = true
  await loadPlaylists()
  if (playlists.value.length && !currentPlaylist.value) {
    await openPlaylist(playlists.value[0].id)
  }
}

async function openPlaylist(id) {
  try {
    currentPlaylist.value = await getLtxPlaylistItems(id)
  } catch (e) {
    ElMessage.error('片单详情加载失败：' + (e.message || e))
  }
}

async function createPlaylist() {
  const name = newPlaylistName.value.trim()
  if (!name) return ElMessage.warning('请填写片单名称')
  try {
    const p = await createLtxPlaylist({ name })
    newPlaylistName.value = ''
    await loadPlaylists()
    await openPlaylist(p.id)
    ElMessage.success('片单已创建')
  } catch (e) {
    ElMessage.error('创建失败：' + (e.message || e))
  }
}

async function removePlaylist(id) {
  try {
    await ElMessageBox.confirm('删除片单不会删除影片，确定继续？', '删除片单', { type: 'warning' })
  } catch (_) { return }
  try {
    await deleteLtxPlaylist(id)
    if (currentPlaylist.value && currentPlaylist.value.id === id) currentPlaylist.value = null
    await loadPlaylists()
    ElMessage.success('片单已删除')
  } catch (e) {
    ElMessage.error('删除失败：' + (e.message || e))
  }
}

async function addToPlaylist(code) {
  if (!currentPlaylist.value) return ElMessage.warning('请先选择左侧片单')
  try {
    await addLtxPlaylistItem(currentPlaylist.value.id, code)
    await openPlaylist(currentPlaylist.value.id)
    await loadPlaylists()
    ElMessage.success(`已加入「${currentPlaylist.value.name}」`)
  } catch (e) {
    ElMessage.error('加入失败：' + (e.message || e))
  }
}

async function removeFromPlaylist(code) {
  if (!currentPlaylist.value) return
  try {
    await removeLtxPlaylistItem(currentPlaylist.value.id, code)
    await openPlaylist(currentPlaylist.value.id)
    await loadPlaylists()
  } catch (e) {
    ElMessage.error('移除失败：' + (e.message || e))
  }
}

const credExpired = computed(() => !!(credInfo.value && credInfo.value.expired))
const credNeedsRenew = computed(() => !!(credInfo.value && credInfo.value.needs_renew))

const credSummary = computed(() => {
  const c = credInfo.value
  if (!c) return '正在读取凭证状态…'
  if (!c.configured) return '尚未配置凭证，LTX 同步会被源站拦截'
  const names = (c.cookie_names || []).join(' / ')
  const exp = c.expires_at ? `，到期 ${c.expires_at}` : ''
  const left = c.expired
    ? '，已过期'
    : (typeof c.expires_in_days === 'number' ? `，剩余 ${c.expires_in_days} 天` : '')
  return `凭证已配置（${names}）${exp}${left}`
})

const credResultOk = computed(() => {
  const r = credResult.value
  if (!r) return false
  return !!(r.verify && r.verify.ok) || !!(r.refresh && r.refresh.ok)
})

const credResultText = computed(() => {
  const r = credResult.value
  if (!r) return ''
  if (r.refresh) {
    return r.refresh.ok
      ? `凭证有效，已完成同步：${r.refresh.count} 部（带链接 ${r.refresh.with_links ?? '?'}，${r.refresh.saved_at || ''}）`
      : `凭证已保存，但同步失败：${r.refresh.detail || '未知原因'}`
  }
  if (r.verify) {
    return r.verify.ok
      ? `凭证有效，成功读取 ${r.verify.items} 部片单（带链接 ${r.verify.with_links ?? '?'}）；已保存，后续同步自动生效`
      : `凭证已保存，但验证失败：${r.verify.detail || '未知原因'}`
  }
  return '凭证已保存，后续同步自动生效'
})

const currentInfo = computed(() => actors.value.find((a) => a.name === current.value) || null)

const filteredActors = computed(() => {
  const q = actorKw.value.trim().toUpperCase()
  return actors.value.filter((a) => {
    if (onlyNew.value && !a.is_new) return false
    if (q && !a.name.toUpperCase().includes(q)) return false
    return true
  })
})

const sortedItems = computed(() => {
  let list = currentItems.value
  if (onlyMissingItems.value) list = list.filter((it) => !it.owned)
  const arr = [...list]
  if (sortBy.value === 'score') {
    arr.sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0))
  } else if (sortBy.value === 'code') {
    arr.sort((a, b) => String(a.code).localeCompare(String(b.code)))
  } else {
    arr.sort((a, b) => String(b.date || '').localeCompare(String(a.date || '')))
  }
  return arr
})

const missingLinksCount = computed(
  () => currentItems.value.filter((it) => !it.owned && it.links && it.links.length).length,
)

function applyLibrary(lib) {
  onlineTotal.value = lib.online_total || 0
  actorTotal.value = lib.actor_total || 0
  localTotal.value = lib.local_total || 0
  newActorTotal.value = lib.new_actor_total || 0
  savedAt.value = (lib.snapshot && lib.snapshot.saved_at) || ''
  syncStatus.value = lib.snapshot || null
  // 凭证状态随 snapshot_meta 一起下发，页头徽标据此预警（无需额外请求）
  if (lib.snapshot && lib.snapshot.credential) credInfo.value = lib.snapshot.credential
  actors.value = lib.actors || []
}

async function ensureLibrary() {
  try {
    return await getLtxLibrary()
  } catch (e) {
    if (e && e.response && e.response.status === 404) {
      await refreshLtxSnapshot()
      return await getLtxLibrary()
    }
    throw e
  }
}

async function loadActor(name) {
  if (!name) return
  loadingActor.value = true
  try {
    const res = await getLtxActor(name)
    currentItems.value = res.items || []
  } catch (e) {
    currentItems.value = []
  } finally {
    loadingActor.value = false
  }
}

async function loadLibrary() {
  loading.value = true
  err.value = ''
  try {
    applyLibrary(await ensureLibrary())
    if (!current.value || !actors.value.some((a) => a.name === current.value)) {
      current.value = actors.value.length ? actors.value[0].name : ''
    }
    await loadActor(current.value)
  } catch (e) {
    err.value = '加载失败：' + (e.message || e)
  } finally {
    loading.value = false
  }
}

function selectActor(name) {
  if (name === current.value) return
  current.value = name
  loadActor(name)
}

async function updateSnapshot() {
  loading.value = true
  err.value = ''
  try {
    const res = await refreshLtxSnapshot()
    if (res && res.ok === false) {
      ElMessage.warning(res.message || '已有刷新任务在执行，请稍后再试')
      return
    }
    claimStatus.value = (await getLtxClaimStatus().catch(() => ({}))) || {}
    applyLibrary(await getLtxLibrary())
    await loadActor(current.value)
    if (res.unchanged) {
      const claimed = res.claimed && res.claimed.count
        ? `，自动领取 ${res.claimed.count} 条链接`
        : (claimQuotaHint.value ? '，' + claimQuotaHint.value : '')
      ElMessage.success('目录无变化（snapshot 一致），已跳过全量抓取' + claimed)
      stopProgressPolling()
      return
    }
    if (res.partial) {
      const total = Number(res.total) || 0
      const next = Number(res.next_offset) || 0
      const pct = total ? Math.round((next / total) * 100) : 0
      ElMessage.info(
        `快照进行中：已抓 ${next}/${total}（${pct}%）${res.new_codes != null ? '，本轮新增 ' + res.new_codes + ' 部' : ''}，后台会自动续跑，无需重复点击`
      )
      startProgressPolling()
      return
    }
    stopProgressPolling()
    const claimed = res.claimed && res.claimed.count
      ? `，自动领取 ${res.claimed.count} 条链接`
      : (claimQuotaHint.value ? '，' + claimQuotaHint.value : '')
    ElMessage.success('已更新快照：' + (res.count != null ? res.count + ' 部' : 'OK') + claimed + '，封面/头像后台更新中')
  } catch (e) {
    // 429 源站限流 / 502 的 detail 里带真实原因，直接透出来比笼统超时有用
    const detail = (e && e.response && e.response.data && e.response.data.detail) || e.message || e
    err.value = (e && e.response && e.response.status === 429 ? '源站限流：' : '更新失败：') + detail
    // 失败也要刷新状态条，别让页头继续显示旧的成功时间
    try {
      applyLibrary(await getLtxLibrary())
    } catch (_) {
      /* 拉不到就保留原状态 */
    }
  } finally {
    loading.value = false
  }
}

async function openCredential() {
  credDialog.value = true
  credPassValue.value = ''
  credUValue.value = ''
  credResult.value = null
  acctResult.value = ''
  acctPassword.value = ''
  try {
    credInfo.value = await getLtxCredential()
  } catch (e) {
    ElMessage.warning('读取凭证状态失败：' + (e.message || e))
  }
  try {
    const a = (credInfo.value && credInfo.value.account) || await getLtxAccount()
    acctInfo.value = a
    acctEmail.value = a?.email || ''
  } catch (e) {
    /* 账号状态非必需，失败不影响凭证设置 */
  }
}

/**
 * 从输入框内容里取指定 cookie 的「纯值」，三种粘贴形态都认：
 * 1) 纯值 `3be34e...`（常规用法）
 * 2) 带前缀 `ltx_pass=3be34e...`
 * 3) 整行 Cookie `ltx_crypto=...; ltx_pass=...; ltx_u=...`（按名字精确取）
 * 另容错 `Cookie:` 前缀与包裹引号——历史上贴错格式导致的假失败太多了。
 */
function pickCookie(input, name) {
  const raw = String(input || '').trim()
  if (!raw) return ''
  const s = raw.replace(/^cookie\s*:\s*/i, '').replace(/^["']+|["']+$/g, '')
  if (!/[;=\s]/.test(s)) return s   // 纯值：没有任何分隔符
  const m = s.match(new RegExp('(?:^|[;\\s])' + name + '=([^;\\s]+)'))
  return m ? m[1].trim() : ''
}

async function saveCredential() {
  const pass = pickCookie(credPassValue.value, 'ltx_pass')
  if (!pass) {
    ElMessage.warning('请填写 ltx_pass 的值（或把整行 Cookie 粘进来）')
    return
  }
  // 整行粘贴到第一个框时，ltx_u 也在那一行里 → 回退去第一个框里找
  const u = pickCookie(credUValue.value, 'ltx_u')
    || pickCookie(credPassValue.value, 'ltx_u')
  // ltx_crypto / cf_clearance 一律不提交：前者由握手下发（带上会 428），后者非必需
  const parts = ['ltx_pass=' + pass]
  if (u) parts.push('ltx_u=' + u)
  const v = parts.join('; ')
  credSaving.value = true
  credResult.value = null
  try {
    const res = await saveLtxCredential({
      cookie: v,
      verify: true,
      refresh: credRefreshAfterSave.value,
    })
    credResult.value = res
    if (res.credential) credInfo.value = res.credential
    if (credResultOk.value) {
      ElMessage.success('凭证已更新并生效')
    } else {
      ElMessage.error('凭证已保存，但验证未通过，请检查是否复制完整')
    }
    // 无论验证成败都刷新页头状态（同步过的话顺便拿到最新数据）
    await loadLibrary()
  } catch (e) {
    const detail = (e && e.response && e.response.data && e.response.data.detail) || e.message || e
    ElMessage.error('保存失败：' + detail)
  } finally {
    credSaving.value = false
  }
}

async function saveAccount(loginNow) {
  const email = String(acctEmail.value || '').trim()
  if (!email) {
    ElMessage.warning('请填写账号邮箱')
    return
  }
  acctSaving.value = true
  acctResult.value = ''
  try {
    const res = await saveLtxAccount({ email, password: acctPassword.value || null, login_now: loginNow })
    acctInfo.value = res.account || acctInfo.value
    if (res.account && res.account.email) acctEmail.value = res.account.email
    acctPassword.value = ''
    if (res.login) {
      acctResultOk.value = !!res.login.ok
      acctResult.value = res.login.ok
        ? '登录成功（已自动更新可用凭证）'
        : ('登录未通过：' + (res.login.detail || res.login.error || '未知原因'))
      if (res.credential) credInfo.value = res.credential
      if (res.login.ok) loadLibrary()
    } else {
      acctResultOk.value = true
      acctResult.value = '账号已保存，后续自动体检时可用于自动登录'
    }
  } catch (e) {
    acctResultOk.value = false
    acctResult.value = '保存失败：' + ((e && e.response && e.response.data && e.response.data.detail) || e.message || e)
  } finally {
    acctSaving.value = false
  }
}

async function removeAccount() {
  acctSaving.value = true
  try {
    acctInfo.value = await deleteLtxAccount()
    acctEmail.value = ''
    acctPassword.value = ''
    acctResultOk.value = true
    acctResult.value = '已清除账号密码'
  } catch (e) {
    acctResultOk.value = false
    acctResult.value = '清除失败：' + ((e && e.message) || e)
  } finally {
    acctSaving.value = false
  }
}

function kind(it) {
  const l = (it.links && it.links[0]) || ''
  if (l.startsWith('ed2k://')) return 'ed2k'
  if (l.startsWith('magnet:')) return 'magnet'
  return 'other'
}function kindLabel(it) {
  const k = kind(it)
  return k === 'ed2k' ? 'ED2K' : k === 'magnet' ? '磁力' : '链接'
}

async function copyText(text) {
  const t = String(text || '')
  if (!t) return
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(t)
    } else {
      const ta = document.createElement('textarea')
      ta.value = t
      ta.setAttribute('readonly', '')
      ta.style.position = 'fixed'
      ta.style.top = '-9999px'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.focus()
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    ElMessage.success('已复制')
  } catch (e) {
    ElMessage.error('复制失败：' + (e.message || e))
  }
}

function copyActorMissing() {
  const links = currentItems.value.filter((it) => !it.owned).flatMap((it) => it.links || [])
  if (!links.length) return
  copyText(links.join('\n'))
}

function openLocal(id) {
  if (id) router.push(`/jav/movies/${id}`)
}

async function claimLinks(items = []) {
  claiming.value = true
  try {
    const body = items.length
      ? { items }
      : { limit: claimRemain.value || 120 }
    const res = await claimLtxLinks(body)
    claimStatus.value = (await getLtxClaimStatus()) || {}
    if (res.count) {
      ElMessage.success(
        `已领取 ${res.count} 条下载链接（今日剩余 ${claimRemain.value}/${claimLimit.value}）`
      )
      await loadActor(current.value)
      applyLibrary(await getLtxLibrary())
      if (detailVisible.value && detailItem.value) {
        const fresh = currentItems.value.find((x) => x.code === detailItem.value.code)
        if (fresh) detailItem.value = fresh
      }
    } else {
      ElMessage.info('没有可领取的新链接，或今日额度已用完')
    }
  } catch (e) {
    const detail = (e && e.response && e.response.data && e.response.data.detail) || e.message || e
    ElMessage.error(
      '领取失败：' + (typeof detail === 'object' ? (detail.message || JSON.stringify(detail)) : detail)
    )
    try { claimStatus.value = (await getLtxClaimStatus()) || {} } catch (_) { /* ignore */ }
  } finally {
    claiming.value = false
  }
}

let progressTimer = null

function startProgressPolling() {
  if (progressTimer) return
  progressTimer = setInterval(async () => {
    try {
      const st = await getLtxSnapshotStatus()
      if (st) syncStatus.value = st
      const p = st && st.progress
      if (!p || p.done) {
        stopProgressPolling()
        try {
          claimStatus.value = (await getLtxClaimStatus().catch(() => ({}))) || {}
          applyLibrary(await getLtxLibrary())
          await loadActor(current.value)
        } catch (_) { /* ignore */ }
        ElMessage.success('快照已完成（增量追平）：本轮新增 ' + ((p && p.new_codes != null) ? p.new_codes : '?') + ' 部，已有下载链接均已保留')
      }
    } catch (_) { /* ignore */ }
  }, 6000)
}

function stopProgressPolling() {
  if (progressTimer) {
    clearInterval(progressTimer)
    progressTimer = null
  }
}

let javdbFillTimer = null

function startJavdbFillPolling() {
  if (javdbFillTimer) return
  javdbFillTimer = setInterval(async () => {
    try {
      const st = await getLtxSnapshotStatus()
      if (st) syncStatus.value = st
      const f = st && st.javdb_fill
      if (!f || !f.running) {
        if (javdbFillTimer) { clearInterval(javdbFillTimer); javdbFillTimer = null }
        try {
          applyLibrary(await getLtxLibrary())
          await loadActor(current.value)
        } catch (_) { /* ignore */ }
        if (f && Number(f.last_added) > 0) {
          ElMessage.success(`JAVDB 补链完成：本轮为 ${f.last_added} 部 LTX 作品补入下载链接（已有链接均保留）`)
        }
      }
    } catch (_) { /* ignore */ }
  }, 5000)
}

async function doJavdbFillNow() {
  javdbFilling.value = true
  try {
    const res = await triggerLtxJavdbFill(40)
    if (res && res.blocked) {
      ElMessage.warning(res.error || 'JAVDB 账号风控冷却中，为保护账号暂不能补链')
      await refreshAutoStatus()
      return
    }
    if (res && res.started === false) {
      ElMessage.info('JAVDB 补链已经在后台运行中')
    } else {
      ElMessage.success('已启动 JAVDB LTX 补链：按缺口演员优先级后台查询，不消耗 LTX 领取额度')
    }
    await refreshAutoStatus()
    startJavdbFillPolling()
  } catch (e) {
    const detail = (e && e.response && e.response.data && e.response.data.detail) || e.message || e
    ElMessage.error('启动 JAVDB 补链失败：' + detail)
  } finally {
    javdbFilling.value = false
  }
}

onMounted(async () => {
  loadLibrary()
  getLtxClaimStatus().then((s) => { claimStatus.value = s || {} }).catch(() => {})
  try {
    const st = await getLtxSnapshotStatus()
    if (st) syncStatus.value = st
    if (st && st.progress && !st.progress.done) startProgressPolling()
    if (st && st.javdb_fill && st.javdb_fill.running) startJavdbFillPolling()
  } catch (_) { /* ignore */ }
})

onUnmounted(() => {
  stopProgressPolling()
  if (javdbFillTimer) { clearInterval(javdbFillTimer); javdbFillTimer = null }
})
</script>

<style scoped>
.ltx-page {
  display: flex;
  flex-direction: column;
  height: 100%;
  /* 覆盖全局 .main-content > * 的 24px padding 与 1440px 居中：贴左、满宽 */
  max-width: none !important;
  margin: 0 !important;
  padding: 8px 12px 10px 0 !important;
  box-sizing: border-box;
}
.hdr {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 12px;
  flex-shrink: 0;}
.hdr h2 {
  margin: 0 0 5px;
  font-size: 22px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--text-primary);
}
.hdr .sub {
  font-size: 13px;
  color: var(--text-secondary);
}
.hdr .sub b {
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
}
.hdr .sub .warn {
  color: var(--el-color-warning);
}
.hdr .sub .sync.ok {
  color: var(--text-secondary);
}
.hdr .sub .sync.bad {
  color: var(--el-color-danger);
  font-weight: 500;
}
.hdr .sub .claim-hint {
  color: var(--el-color-warning);
}
.hdr .sub .progress-hint {
  color: var(--el-color-primary);
}
.hdr-r {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-shrink: 0;
}
.hdr-r .search {
  width: 200px;
}
.err {
  margin-bottom: 10px;
}
.layout {
  flex: 1;
  min-height: 0;
  display: flex;
  gap: 16px;
}

/* ---------- 演员列表 ---------- */
.side {
  width: 288px;
  flex-shrink: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  border: 1px solid var(--hairline, var(--border-color));
  border-radius: 12px;
  background: var(--bg-card, #fff);
  padding: 8px;
}
.actor {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 7px 8px;
  border-radius: 10px;
  cursor: pointer;
  transition: background-color 0.12s;
}
.actor:hover {
  background: var(--hover-layer, #f5f7fa);
}
.actor.active {
  background: color-mix(in srgb, var(--accent) 12%, transparent);
}
.actor.is-new .aname {
  color: var(--el-color-danger);
}
.ava {
  position: relative;
  width: 44px;
  height: 44px;
  border-radius: 50%;
  flex-shrink: 0;
  overflow: hidden;
  background: linear-gradient(135deg, #dfe4ee, #c9d1e0);
  display: flex;
  align-items: center;
  justify-content: center;
}
.ava-l {
  color: #fff;
  font-size: 16px;
  font-weight: 600;
  text-shadow: 0 1px 2px rgba(0, 0, 0, 0.25);
}
.ava img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.actor .meta {
  display: flex;
  flex-direction: column;
  min-width: 0;
  flex: 1;
}
.aname {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.abar {
  font-size: 11.5px;
  color: var(--text-secondary);
  margin-top: 1px;
}
.abar b {
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
}
.abar b.good {
  color: var(--el-color-success);
}
.dot {
  margin-left: 6px;
  color: #fff;
  background: var(--el-color-danger);
  border-radius: 3px;
  padding: 0 4px;
  font-size: 10px;
}

/* ---------- 作品区 ---------- */
.main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.bar {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
  flex-shrink: 0;
}
.bar .cur {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.bar .muted {
  font-size: 12px;
  color: var(--text-secondary);
}
.grow {
  flex: 1;
}
.scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: 2px 4px 8px 2px;
}
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(236px, 1fr));
  gap: 18px;
  align-content: start;
}
.card {
  border: 1px solid var(--hairline, var(--border-color));
  border-radius: 12px;
  overflow: hidden;
  background: var(--bg-card, #fff);
  transition: transform 0.16s ease, box-shadow 0.16s ease, border-color 0.16s ease;
}
.card:hover {
  transform: translateY(-3px);
  box-shadow: 0 10px 24px -10px rgba(0, 0, 0, 0.22);
  border-color: var(--card-border-hover, var(--border-color));
}
.cover {
  position: relative;
  aspect-ratio: 2 / 3;
  background: linear-gradient(135deg, #eef1f6, #dde3ee);
}
.cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  /* DVD 展开图正面在右 ⇒ 右对齐，露出正面 */
  object-position: right center;
  display: block;
}
.ph {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #b6becd;
  font-size: 20px;
  font-weight: 700;
  letter-spacing: 1px;
}
.badge-code {
  position: absolute;
  left: 8px;
  top: 8px;
  font-size: 11.5px;
  font-family: var(--font-mono, monospace);
  background: rgba(0, 0, 0, 0.62);
  color: #fff;
  padding: 2px 7px;
  border-radius: 6px;
  cursor: pointer;
}
.badge-score {
  position: absolute;
  right: 8px;
  top: 8px;
  font-size: 11px;
  background: rgba(245, 158, 11, 0.92);
  color: #fff;
  padding: 2px 6px;
  border-radius: 6px;
  font-variant-numeric: tabular-nums;
}
.badge-state {
  position: absolute;
  left: 8px;
  bottom: 8px;
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 6px;
  color: #fff;
}
.badge-state.own {
  background: rgba(16, 185, 129, 0.94);
}
.badge-state.miss {
  background: rgba(239, 68, 68, 0.94);
}
.badge-res {
  position: absolute;
  right: 8px;
  bottom: 8px;
  font-size: 10.5px;
  background: rgba(79, 70, 229, 0.94);
  color: #fff;
  padding: 2px 7px;
  border-radius: 6px;
  cursor: pointer;
}
.body {
  padding: 8px 10px 9px;
}
.title {
  font-size: 12.5px;
  line-height: 1.4;
  color: var(--text-regular);
  height: 2.8em;
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
.meta2 {
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-placeholder);
  display: flex;
  gap: 8px;
  overflow: hidden;
  white-space: nowrap;
}
.meta2 .maker {
  overflow: hidden;
  text-overflow: ellipsis;
}
.genre-line {
  margin-top: 4px;
  display: flex;
  gap: 4px;
  overflow: hidden;
  white-space: nowrap;
}
.genre-tag {
  flex: none;
  font-size: 10px;
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--el-fill-color-light);
  color: var(--text-secondary, var(--el-text-color-regular));
}
.genre-more {
  flex: none;
  font-size: 10px;
  color: var(--text-placeholder);
}
.acts {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
}
.kind {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 4px;
  color: #fff;
}
.kind.ed2k {
  background: var(--el-color-success);
}
.kind.magnet {
  background: var(--el-color-primary);
}
.kind.other {
  background: var(--text-placeholder);
}
/* LTX 同步凭证自助设置 */
.cred-tag {
  cursor: pointer;
}
.cred-alert {
  margin-bottom: 12px;
}
.cred-help {
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--text-regular);
  margin-bottom: 12px;
}
.cred-help p {
  margin: 0 0 6px;
}
.cred-help ol {
  margin: 0;
  padding-left: 20px;
}
.cred-help code {
  background: var(--el-fill-color-light);
  padding: 1px 4px;
  border-radius: 3px;
}
.cred-warn {
  margin: 8px 0 0;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--el-color-warning-light-9);
  color: var(--el-color-warning-dark-2);
  line-height: 1.6;
}
.cred-warn code {
  background: rgba(0, 0, 0, 0.06);
}
.cred-fields {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.cred-field-label {
  display: block;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-regular);
  margin-bottom: 5px;
}
.cred-req, .cred-opt {
  font-weight: 400;
  font-size: 11.5px;
  margin-left: 6px;
  padding: 1px 5px;
  border-radius: 3px;
}
.cred-req {
  color: var(--el-color-danger);
  background: var(--el-color-danger-light-9);
}
.cred-opt {
  color: var(--text-secondary);
  background: var(--el-fill-color-light);
}
.cred-check {
  margin-top: 10px;
}
.acct-divider {
  margin: 18px 0 12px;
  font-size: 13px;
}
.auto-bar {
  margin: 0 0 10px;
  padding: 8px 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  background: var(--el-fill-color-lighter);
  flex-shrink: 0;
}
.ab-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}
.ab-progress {
  display: flex;
  align-items: center;
  gap: 8px;
}
.ab-label {
  font-size: 12px;
  color: var(--el-color-primary);
  font-weight: 600;
}
.ab-text {
  font-size: 12px;
  color: var(--el-text-color-regular);
}
.ab-click {
  cursor: pointer;
}
.ab-jobs {
  margin-top: 5px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.ab-prio {
  color: var(--el-color-primary);
}
.acct-desc {
  font-size: 12.5px;
  color: var(--el-text-color-secondary);
  line-height: 1.7;
}
.acct-desc p {
  margin: 0 0 6px;
}
.acct-desc .acct-limit {
  color: var(--el-text-color-regular);
}
.acct-desc .acct-last {
  color: var(--el-color-info);
}
.acct-fields {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-top: 8px;
}
.acct-btns {
  margin-top: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
}
.cred-result {
  margin-top: 12px;
  font-size: 12.5px;
  padding: 8px 10px;
  border-radius: 4px;
  line-height: 1.6;
}
.cred-result.ok {
  color: var(--el-color-success);
  background: var(--el-color-success-light-9);
}
.cred-result.bad {
  color: var(--el-color-danger);
  background: var(--el-color-danger-light-9);
}
</style>

<!-- 多资源弹层由 el-popover Teleport 到 body，scoped 样式不生效，单独放全局块。 -->
<style>
.ltx-res-popper .res-title {
  font-weight: 600;
  font-size: 12px;
  margin-bottom: 6px;
}
.ltx-res-popper .res-row {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 3px 0;
  border-top: 1px solid var(--el-border-color-lighter);
  font-size: 11px;
}
.ltx-res-popper .res-type {
  flex: none;
  min-width: 46px;
  color: var(--el-color-primary);
}
.ltx-res-popper .res-size {
  flex: none;
  min-width: 42px;
  color: var(--el-text-color-secondary);
}
.ltx-res-popper .res-link {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono, monospace);
  color: var(--el-text-color-regular);
}

/* 2026-12-02 详情 / 片单：el-dialog、el-drawer 均 Teleport 到 body，放全局块 */
.cover-click { cursor: pointer; }
.ltx-detail .dt-head { display: flex; gap: 16px; }
.ltx-detail .dt-cover {
  width: 150px; height: 210px; object-fit: cover; border-radius: 8px; flex: none;
}
.ltx-detail .dt-info { flex: 1; min-width: 0; }
.ltx-detail .dt-title { font-size: 15px; font-weight: 600; line-height: 1.5; }
.ltx-detail .dt-ja { font-size: 12px; color: var(--el-text-color-secondary); margin-top: 4px; }
.ltx-detail .dt-meta {
  display: flex; flex-wrap: wrap; gap: 12px; margin-top: 10px;
  font-size: 12px; color: var(--el-text-color-regular);
}
.ltx-detail .dt-genres { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 10px; }
.ltx-detail .dt-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
.ltx-detail .dt-section { margin-top: 18px; }
.ltx-detail .dt-sec-title {
  font-size: 13px; font-weight: 600; padding-bottom: 8px;
  border-bottom: 1px solid var(--el-border-color-lighter); margin-bottom: 10px;
}
.ltx-detail .shot-grid {
  display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px;
  max-height: 46vh; overflow-y: auto; padding: 2px;
}
.ltx-detail .shot-frame {
  position: relative; overflow: hidden; background: #000;
  border-radius: 4px; cursor: zoom-in;
}
.ltx-detail .shot-frame img {
  position: absolute; left: 0; top: 0; max-width: none; display: block;
}
.ltx-detail .shot-idx {
  position: absolute; right: 3px; bottom: 3px; font-size: 10px;
  background: rgba(0, 0, 0, 0.65); color: #fff; padding: 0 4px; border-radius: 3px;
}
.ltx-detail .shot-single img {
  max-width: 100%; max-height: 46vh; cursor: zoom-in; border-radius: 6px;
}
.ltx-detail .dt-res {
  display: flex; align-items: center; gap: 8px; padding: 7px 0;
  border-bottom: 1px solid var(--el-border-color-lighter); font-size: 12px;
}
.ltx-detail .dt-res .res-type { flex: none; min-width: 40px; color: var(--el-color-primary); }
.ltx-detail .dt-res .res-name {
  flex: none; max-width: 150px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  color: var(--el-text-color-primary); font-weight: 500;
}
.ltx-detail .dt-res .res-date { flex: none; color: var(--el-text-color-secondary); }
.ltx-detail .dt-res .res-size { flex: none; min-width: 54px; color: var(--el-text-color-secondary); }
.ltx-detail .dt-res .res-file {
  flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-family: var(--font-mono, monospace); color: var(--el-text-color-regular);
}
.lightbox-img { display: block; max-width: 100%; max-height: 88vh; margin: 0 auto; }
.pl-new { display: flex; gap: 8px; margin-bottom: 14px; }
.pl-list { max-height: 200px; overflow-y: auto; }
.pl-item {
  display: flex; align-items: center; gap: 8px; padding: 8px 10px;
  border-radius: 6px; cursor: pointer; border: 1px solid transparent;
}
.pl-item:hover { background: var(--el-fill-color-light); }
.pl-item.active {
  background: var(--el-color-primary-light-9); border-color: var(--el-color-primary-light-5);
}
.pl-name { flex: 1; font-size: 13px; }
.pl-count { font-size: 11px; color: var(--el-text-color-secondary); }
.pl-items { margin-top: 18px; border-top: 1px solid var(--el-border-color-lighter); padding-top: 12px; }
.pl-sec { font-size: 13px; font-weight: 600; margin-bottom: 8px; }
.pl-row {
  display: flex; align-items: center; gap: 8px; padding: 5px 0;
  border-bottom: 1px solid var(--el-border-color-lighter); font-size: 12px;
}
.pl-thumb { width: 30px; height: 42px; object-fit: cover; border-radius: 3px; flex: none; }
.pl-code { flex: none; font-family: var(--font-mono, monospace); min-width: 74px; }
.pl-title {
  flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
</style>
