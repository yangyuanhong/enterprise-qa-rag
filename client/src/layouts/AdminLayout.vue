<!-- 管理后台布局：左侧导航 + 顶栏 + 内容区；窄屏改为抽屉导航 -->
<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import UserMenu from "@/components/UserMenu.vue";

const route = useRoute();
const router = useRouter();

/** 窄屏抽屉导航开关 */
const navOpen = ref(false);

/** 左侧菜单配置 */
const menus = [
  { path: "/admin/home", title: "数据概览", icon: "DataAnalysis" },
  { path: "/admin/users", title: "用户管理", icon: "User" },
  { path: "/admin/knowledge", title: "知识库管理", icon: "Collection" },
  { path: "/admin/documents", title: "文档管理", icon: "Document" },
  { path: "/admin/model-settings", title: "模型服务", icon: "Setting" },
];

/** 当前页面标题，显示在顶栏 */
const pageTitle = computed(() => (route.meta.title as string) ?? "");

// 路由变化后收起抽屉，避免导航后遮罩残留
watch(
  () => route.path,
  () => {
    navOpen.value = false;
  },
);

function openChat() {
  router.push("/chat");
}
</script>
<template>
  <el-container class="layout">
    <el-aside class="aside">
      <router-link to="/admin/home" class="brand" aria-label="知识库管理后台首页">
        <span class="brand-mark">
          <el-icon :size="17"><ChatDotRound /></el-icon>
        </span>
        <span class="brand-text">
          <strong>个人知识库</strong>
          <small>管理后台</small>
        </span>
      </router-link>

      <nav class="nav" aria-label="管理后台导航">
        <el-menu :default-active="route.path" router class="menu">
          <el-menu-item v-for="m in menus" :key="m.path" :index="m.path">
            <el-icon><component :is="m.icon" /></el-icon>
            <span>{{ m.title }}</span>
          </el-menu-item>
        </el-menu>
      </nav>
    </el-aside>

    <el-container class="content">
      <el-header class="header" height="64px">
        <div class="header-inner">
          <div class="header-left">
            <button
              type="button"
              class="icon-button nav-trigger"
              aria-label="打开导航"
              @click="navOpen = true"
            >
              <svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true">
                <path
                  d="M3 5.5h14M3 10h14M3 14.5h14"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.6"
                  stroke-linecap="round"
                />
              </svg>
            </button>
            <div class="title-group">
              <span class="kicker">管理后台</span>
              <span class="page-title">{{ pageTitle }}</span>
            </div>
          </div>

          <div class="header-right">
            <el-button text class="header-link" icon="ChatLineRound" aria-label="进入问答" @click="openChat">
              <span class="header-link-label">进入问答</span>
            </el-button>
            <span class="header-divider" aria-hidden="true" />
            <UserMenu />
          </div>
        </div>
      </el-header>

      <el-main class="main">
        <div class="page-shell">
          <router-view />
        </div>
      </el-main>
    </el-container>
  </el-container>

  <el-drawer
    v-model="navOpen"
    direction="ltr"
    size="280px"
    :with-header="false"
    class="nav-drawer"
    title="管理后台导航"
  >
    <div class="drawer-head">
      <router-link to="/admin/home" class="brand" aria-label="知识库管理后台首页">
        <span class="brand-mark">
          <el-icon :size="17"><ChatDotRound /></el-icon>
        </span>
        <span class="brand-text">
          <strong>个人知识库</strong>
          <small>管理后台</small>
        </span>
      </router-link>
      <button type="button" class="icon-button" aria-label="关闭导航" @click="navOpen = false">
        <svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true">
          <path
            d="M5 5l10 10M15 5L5 15"
            fill="none"
            stroke="currentColor"
            stroke-width="1.6"
            stroke-linecap="round"
          />
        </svg>
      </button>
    </div>

    <el-menu
      :default-active="route.path"
      router
      class="menu drawer-menu"
      @select="navOpen = false"
    >
      <el-menu-item v-for="m in menus" :key="m.path" :index="m.path">
        <el-icon><component :is="m.icon" /></el-icon>
        <span>{{ m.title }}</span>
      </el-menu-item>
    </el-menu>
  </el-drawer>
</template>
<style scoped>
.layout {
  /* 顶栏、内容区共用同一栅格边距与限宽，超宽屏下标题和页面左缘对齐。 */
  --admin-gutter: clamp(24px, 1.2vw, 40px);
  height: 100dvh;
  background: var(--app-bg);
}

.aside {
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  /* 超宽屏适度加宽侧栏，避免主区占比失衡；1440 及以下仍为 240px。 */
  width: clamp(240px, 12vw, 320px);
  background: var(--app-surface);
  border-right: 1px solid var(--app-border);
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  height: 64px;
  padding: 0 20px;
  border-bottom: 1px solid var(--app-border);
  color: var(--app-text);
  text-decoration: none;
}

.brand:hover {
  color: var(--app-text);
}

.brand-mark {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  width: 30px;
  height: 30px;
  border-radius: 8px;
  background: var(--app-accent);
  color: #fff;
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.3;
  min-width: 0;
}

.brand-text strong {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: 0.01em;
}

.brand-text small {
  font-size: 11px;
  color: var(--app-text-muted);
  letter-spacing: 0.08em;
}

.nav {
  flex: 1;
  overflow-y: auto;
  padding: 12px 0;
}

.menu {
  padding: 0 10px;
  border-right: none;
  background: transparent;
}

.menu :deep(.el-menu-item) {
  position: relative;
  height: 40px;
  line-height: 40px;
  margin: 2px 0;
  padding: 0 12px !important;
  border-radius: var(--app-radius);
  color: var(--app-text-secondary);
  font-size: 13.5px;
  gap: 10px;
}

.menu :deep(.el-menu-item:hover) {
  background: var(--app-surface-hover);
  color: var(--app-text);
}

.menu :deep(.el-menu-item.is-active) {
  background: var(--app-accent-soft);
  color: var(--app-accent);
  font-weight: 600;
}

.menu :deep(.el-menu-item.is-active::before) {
  content: "";
  position: absolute;
  left: 0;
  top: 50%;
  width: 3px;
  height: 16px;
  border-radius: 2px;
  background: var(--app-accent);
  transform: translateY(-50%);
}

.menu :deep(.el-icon) {
  font-size: 16px;
  margin-right: 0;
}

.content {
  min-width: 0;
}

.header {
  flex-shrink: 0;
  padding: 0;
  background: var(--app-surface);
  border-bottom: 1px solid var(--app-border);
}

.header-inner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  width: 100%;
  height: 100%;
  max-width: calc(var(--app-content-max) + 2 * var(--admin-gutter));
  margin: 0 auto;
  padding: 0 var(--admin-gutter);
}

.header-left {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.title-group {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.kicker {
  font-size: 11px;
  line-height: 1.4;
  color: var(--app-text-muted);
  letter-spacing: 0.08em;
}

.page-title {
  font-size: 16px;
  font-weight: 600;
  line-height: 1.4;
  letter-spacing: 0.01em;
  color: var(--app-text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.header-right {
  display: flex;
  align-items: center;
  gap: 14px;
}

.header-link {
  color: var(--app-accent);
  font-size: 13px;
  font-weight: 500;
  padding: 0 10px;
  height: 34px;
}

.header-link:hover {
  color: var(--app-accent-hover);
  background: var(--app-accent-soft);
}

.header-divider {
  width: 1px;
  height: 20px;
  background: var(--app-border);
}

.icon-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: var(--app-radius);
  background: transparent;
  color: var(--app-text-secondary);
  cursor: pointer;
}

.icon-button:hover {
  background: var(--app-surface-hover);
  color: var(--app-text);
}

.nav-trigger {
  display: none;
}

.main {
  padding: var(--admin-gutter);
  overflow-y: auto;
  background: var(--app-bg);
}

/* 超宽屏下内容与顶栏共用限宽栅格，表格仍占满内容区。 */
.page-shell {
  width: 100%;
  max-width: var(--app-content-max);
  margin: 0 auto;
}

.drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-right: 12px;
  border-bottom: 1px solid var(--app-border);
}

.drawer-head .brand {
  flex: 1;
  border-bottom: none;
}

.drawer-menu {
  padding: 12px 10px;
}

.nav-drawer :deep(.el-drawer__body) {
  display: flex;
  flex-direction: column;
  padding: 0;
}

@media (max-width: 900px) {
  .layout {
    --admin-gutter: 16px;
  }

  .aside {
    display: none;
  }

  .nav-trigger {
    display: inline-flex;
  }

  .header {
    height: 60px !important;
  }

  .kicker {
    display: none;
  }

  .page-title {
    font-size: 15px;
  }

  .header-right {
    gap: 10px;
  }
}

@media (max-width: 560px) {
  .layout {
    --admin-gutter: 12px;
  }

  .header-link {
    padding: 0 6px;
  }

  .header-link-label {
    display: none;
  }

  .header-divider {
    display: none;
  }
}
</style>
