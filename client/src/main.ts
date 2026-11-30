import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { ElLoading } from 'element-plus'
import {
  ArrowDown,
  ChatDotRound,
  ChatLineRound,
  ChatLineSquare,
  Collection,
  DataAnalysis,
  Delete,
  Document,
  Key,
  Loading,
  Lock,
  Microphone,
  MoreFilled,
  Plus,
  Promotion,
  Search,
  Service,
  Setting,
  SwitchButton,
  Upload,
  UploadFilled,
  User,
  UserFilled,
  VideoPause,
  VideoPlay,
  WarningFilled,
} from '@element-plus/icons-vue'
// 弹窗/提示等按需 API 组件的样式：组件由 unplugin-vue-components 按需注入，
// 这些命令式 API 不会出现在模板里，需要手动引入样式。
import 'element-plus/es/components/message/style/css'
import 'element-plus/es/components/message-box/style/css'
import 'element-plus/es/components/loading/style/css'
import './style.css'
import App from './App.vue'
import router from './router'

const app = createApp(App)

// 只全局注册页面实际用到的图标，供模板里的 <X /> 和字符串 icon 属性使用；
// 不再全量注册 @element-plus/icons-vue，避免图标全量打进主包。
const icons = {
  ArrowDown,
  ChatDotRound,
  ChatLineRound,
  ChatLineSquare,
  Collection,
  DataAnalysis,
  Delete,
  Document,
  Key,
  Loading,
  Lock,
  Microphone,
  MoreFilled,
  Plus,
  Promotion,
  Search,
  Service,
  Setting,
  SwitchButton,
  Upload,
  UploadFilled,
  User,
  UserFilled,
  VideoPause,
  VideoPlay,
  WarningFilled,
}
for (const [name, component] of Object.entries(icons)) {
  app.component(name, component)
}

// v-loading 指令：按需注册 loading 模块，避免全量 Element Plus。
app.use(ElLoading)

const pinia = createPinia()
app.use(pinia)
app.use(router)
app.mount('#app')
