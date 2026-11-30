<!-- 根组件：渲染路由页面，并用中文 locale 包裹（Element Plus 按需引入后不再全局注册） -->
<script setup lang="ts">
import zhCn from 'element-plus/es/locale/lang/zh-cn'
</script>
<template>
  <el-config-provider :locale="zhCn">
    <router-view/>
  </el-config-provider>
</template>
