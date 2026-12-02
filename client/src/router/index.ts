/**
 * 路由配置与权限守卫
 * - /login           登录页（无需登录）
 * - /chat            智能问答（所有登录用户）
 * - /search          原文检索（所有登录用户）
 * - /admin/*         管理后台（仅管理员）
 */
import { createRouter, createWebHistory } from 'vue-router'
import { useUserStore } from '@/stores/user'

// 动态 import 失败（部署后旧 chunk 404、Vite 依赖重优化返回 504 等）时，
// Vue Router 会中止本次导航，用户会停在登录页/旧页面。整页重载目标路由一次，
// 用最新模块图重试；同一目标只重试一次，避免模块真实损坏时无限刷新。
const DYNAMIC_IMPORT_ERROR_RE =
  /Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module/i
const ROUTE_RELOAD_KEY = 'eqa_route_reload'
const ROUTE_RETRY_KEY = 'eqa_route_retry'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/chat' },
    {
      path: '/login',
      component: () => import('@/views/Login.vue'),
      meta: { public: true, title: '登录' },
    },
    {
      path: '/chat',
      component: () => import('@/views/chat/Chat.vue'),
      meta: { title: '智能问答' },
    },
    {
      path: '/search',
      component: () => import('@/views/search/Search.vue'),
      meta: { title: '原文检索' },
    },
    {
      path: '/admin',
      component: () => import('@/layouts/AdminLayout.vue'),
      redirect: '/admin/home',
      meta: { admin: true },
      children: [
        { path: 'home', component: () => import('@/views/admin/Home.vue'), meta: { title: '数据概览' } },
        { path: 'users', component: () => import('@/views/admin/UserManage.vue'), meta: { title: '用户管理' } },
        { path: 'model-settings', component: () => import('@/views/admin/ModelSettings.vue'), meta: { title: '模型服务' } },
        {
          path: 'knowledge',
          component: () => import('@/views/admin/KnowledgeManage.vue'),
          meta: { title: '知识库管理' },
        },
        {
          path: 'documents',
          component: () => import('@/views/admin/DocumentManage.vue'),
          meta: { title: '文档管理' },
        },
      ],
    },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ]
})


// 动态导入失败时整页重载目标路由，用最新模块图重试（保留角色路由）。
router.onError((error, to) => {
  const message = error instanceof Error ? error.message : String(error ?? '')
  if (!DYNAMIC_IMPORT_ERROR_RE.test(message)) return
  const target = to?.fullPath || '/'
  // 同一目标只重试一次；模块真实损坏时不无限刷新。
  if (sessionStorage.getItem(ROUTE_RETRY_KEY) === target) return
  sessionStorage.setItem(ROUTE_RELOAD_KEY, target)
  sessionStorage.removeItem(ROUTE_RETRY_KEY)
  window.location.assign(target)
})

// 全局前置守卫：未登录跳登录页，普通用户禁止进入管理后台
router.beforeEach(async (to) => {
  // 静态服务器或外部链接可能给路径补上尾部斜杠。侧栏菜单以无斜杠路径作为
  // index，保留 “/admin/model-settings/” 会匹配不到 active，点击同一项也会被
  // 当成重复导航而不跳转；先做一次 replace 规范化。
  if (to.path.length > 1 && to.path.endsWith('/')) {
    return {
      path: to.path.replace(/\/+$/, '') || '/',
      query: to.query,
      hash: to.hash,
      replace: true,
    }
  }

  // Vite 检测到依赖重新优化时会自行整页刷新，可能覆盖上面的目标跳转并落回
  // 登录页。只要还留着待重试目标，就先把它送回目标路由（只重试一次）。
  const pendingReload = sessionStorage.getItem(ROUTE_RELOAD_KEY)
  if (pendingReload) {
    sessionStorage.removeItem(ROUTE_RELOAD_KEY)
    sessionStorage.setItem(ROUTE_RETRY_KEY, pendingReload)
    if (to.fullPath !== pendingReload) {
      return pendingReload
    }
  }

  const store = useUserStore()
  if (to.meta.public) {
    return true
  }
  if (!store.token) {
    return '/login'
  }
  // 刷新页面后 store 中没有用户信息，需要重新获取
  if (!store.user) {
    try {
      await store.fetchProfile()
    } catch {
      store.logout()
      return '/login'
    }
  }
  if (to.matched.some((r) => r.meta.admin) && !store.isAdmin) {
    return '/chat'
  }
  return true
})

// 设置浏览器标题；成功导航后清除动态导入重试标记，允许后续再自愈。
router.afterEach((to) => {
  sessionStorage.removeItem(ROUTE_RELOAD_KEY)
  sessionStorage.removeItem(ROUTE_RETRY_KEY)
  document.title = `${(to.meta.title as string) ?? ''} - 个人知识库问答系统`
})
export default router
