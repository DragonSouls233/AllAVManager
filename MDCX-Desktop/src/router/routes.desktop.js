// ============================================================
// 桌面端（消费型播放器）路由表
// 只有 5 个消费入口 + 详情 / 播放 / 设置 / 登录
// 所有管理运维页面（扫描 / 刮削 / 合并 / 日志 / 用户 …）一概不注册，
// 因此也不会被打进 exe。
// ============================================================
import CinemaLayout from '@/layouts/CinemaLayout.vue'

export const routes = [
  {
    path: '/login',
    name: 'Login',
    meta: { public: true },
    component: () => import('@/views/Login.vue')
  },
  {
    path: '/',
    component: CinemaLayout,
    redirect: '/library',
    children: [
      {
        path: 'library',
        name: 'Library',
        component: () => import('@/views/desktop/Library.vue'),
        meta: { title: '影片库', icon: 'Film' }
      },
      {
        path: 'categories',
        name: 'Categories',
        component: () => import('@/views/desktop/Categories.vue'),
        meta: { title: '类别', icon: 'PriceTag' }
      },
      {
        path: 'series',
        name: 'Series',
        component: () => import('@/views/desktop/Series.vue'),
        meta: { title: '系列', icon: 'Collection' }
      },
      {
        path: 'actors',
        name: 'Actors',
        component: () => import('@/views/desktop/Actors.vue'),
        meta: { title: '演员', icon: 'User' }
      },
      {
        path: 'actors/:id',
        name: 'ActorWorks',
        component: () => import('@/views/desktop/ActorWorks.vue'),
        meta: { title: '演员作品' }
      },
      {
        path: 'favorites',
        name: 'Favorites',
        component: () => import('@/views/desktop/Favorites.vue'),
        meta: { title: '喜好', icon: 'Star' }
      },
      {
        path: 'movie/:module/:id',
        name: 'MovieDetail',
        component: () => import('@/views/desktop/MovieDetail.vue'),
        meta: { title: '详情' }
      },

      // ===== 扩展入口（P3，2026-12-17）：全部为只读浏览/消费向，复用 Web 现有页面 =====
      {
        // LTX 影片库：复用影片库，props 锁定 jav + 高清无码（不改 store 筛选）
        path: 'jav/ltx',
        name: 'LtxLibrary',
        component: () => import('@/views/desktop/Library.vue'),
        props: { ltxOnly: true },
        meta: { title: 'LTX 影片库' }
      },
      {
        path: 'jav/ltx-actors',
        name: 'LtxActors',
        component: () => import('@/views/jav/LtxActors.vue'),
        meta: { title: 'LTX 演员' }
      },
      {
        // 复用桌面演员作品页；meta.module 固定 jav（LtxActors 跳转只带 ltx=1）
        path: 'jav/ltx-actors/:id',
        name: 'LtxActorWorks',
        component: () => import('@/views/desktop/ActorWorks.vue'),
        meta: { title: 'LTX 演员作品', module: 'jav' }
      },
      {
        path: 'jav/ltx-gap',
        name: 'LtxGap',
        component: () => import('@/views/jav/LtxGap.vue'),
        meta: { title: 'LTX 补全' }
      },
      {
        path: 'jav/ltx-playlists',
        name: 'LtxPlaylists',
        component: () => import('@/views/jav/LtxPlaylists.vue'),
        meta: { title: 'LTX 片单' }
      },
      {
        // 复用页（LTX 补全 / 观影队列）内部按 web 形态跳 /jav/movies/:id，这里映射到桌面详情页
        path: 'jav/movies/:id',
        name: 'JavMovieDetail',
        component: () => import('@/views/desktop/MovieDetail.vue'),
        meta: { title: '详情', module: 'jav' }
      },
      {
        path: 'playlists',
        name: 'Playlists',
        component: () => import('@/views/Playlists.vue'),
        meta: { title: '播放列表' }
      },
      {
        path: 'queues',
        name: 'Queues',
        component: () => import('@/views/Queue.vue'),
        meta: { title: '观影队列' }
      },
      {
        path: 'cover-wall',
        name: 'CoverWall',
        component: () => import('@/views/CoverWall.vue'),
        meta: { title: '封面墙' }
      },
      {
        path: 'jav/leaderboard',
        name: 'Leaderboard',
        component: () => import('@/views/jav/Leaderboard.vue'),
        meta: { title: '排行榜' }
      },
      {
        path: 'jav/top250',
        name: 'Top250',
        component: () => import('@/views/jav/Top250.vue'),
        meta: { title: 'Top250' }
      },
      {
        path: 'settings',
        name: 'Settings',
        component: () => import('@/views/desktop/Settings.vue'),
        meta: { title: '设置' }
      }
    ]
  },
  {
    // 播放器独占全屏，不套 CinemaLayout
    path: '/play/:id',
    name: 'Play',
    component: () => import('@/views/Play.vue')
  },
  {
    // 桌面端原生 mpv 播放器启动页：只负责拉起独立 mpv 原生窗口（无 --wid 嵌入/无 OSD 浮层）
    path: '/mpv/:module/:id',
    name: 'MpvPlay',
    component: () => import('@/views/desktop/MpvStage.vue'),
    meta: { public: true }
  },
  {
    // 桌面端未注册的路径一律回落到影片库
    // （兼容 mdcx:// 协议跳转、旧版收藏的 hash 路由）
    path: '/:pathMatch(.*)*',
    redirect: '/library'
  }
]
