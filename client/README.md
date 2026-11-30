# EnterpriseQABase 前端

Vue 3 + TypeScript + Vite 单页应用，提供登录、智能问答、原文检索和管理后台。后端启动、配置和接口说明见仓库根目录的 [README](../README.md)。

## 技术栈

- Vue 3、TypeScript、Vite
- Element Plus、ECharts
- Pinia、Vue Router
- marked（回答 Markdown 渲染）

## 环境要求

- Node.js 20+
- 后端默认运行在 `http://127.0.0.1:5000`

## 本地开发

```bash
cd client
npm install
npm run dev
```

开发服务器默认监听 `http://localhost:5173`。`vite.config.ts` 已把 `/api` 代理到 `http://127.0.0.1:5000`；后端端口不同时修改其中的 `server.proxy` 目标。

## 构建与预览

```bash
npm run build     # vue-tsc 类型检查 + Vite 构建，产物在 dist/
npm run preview   # 本地预览构建产物
```

部署 `dist/` 时建议由静态站点托管，并把同源的 `/api` 反向代理到 Flask。后端以 `APP_ENV=production` 运行时，需要把前端实际来源写入 `WEB_ORIGINS`，否则后端会拒绝启动。

## 测试

```bash
npm run test:citations   # 引用解析与展示
npm run test:markdown    # Markdown 清洗与链接协议白名单
```

## 目录结构

```text
src/
├── api/          # axios 实例、接口封装和类型
├── components/   # 消息、图表、用户菜单等组件
├── layouts/      # 管理后台布局
├── router/       # 路由与登录/管理员守卫
├── stores/       # Pinia 状态（用户 token、个人信息）
├── utils/        # SSE、Markdown 清洗、引用处理
└── views/        # 登录、问答、原文检索、后台页面
```

## 约定与安全

- 请求统一走 `src/api/request.ts`，由它附加 `Authorization: Bearer <token>`；登录失效时清理本地 token。
- token 保存在 `localStorage`，刷新页面后通过 `/auth/profile` 恢复用户信息。当前这是个人部署的取舍，开放给更多人使用时应评估 HttpOnly Cookie + CSRF 方案。
- 流式问答由 `src/utils/sse.ts` 解析，SSE 请求同样从 `localStorage` 读取 token。
- 回答内容必须经 `src/utils/markdown.ts` 的 `renderMarkdown()` 渲染：它把原始 HTML 转义为文本，并只放行 `http:`、`https:`、`mailto:` 和内部锚点链接。不要绕过它直接使用 `v-html`。
- 路由守卫只负责前端跳转，真正的权限校验仍在后端；普通用户即使手动输入 `/admin/*` 也无法获得管理员接口数据。

## 已知限制

- `main.ts` 全量注册 Element Plus 和图标，`ChartCard.vue` 全量引入 ECharts，构建产物存在超过 500KB 的包。
- 前端还不能显示知识库中的原图，需要后端提供带权限校验的图片访问接口。
- 代码块解析后可能被压成一行，格式会丢失。
