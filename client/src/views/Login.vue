<!-- 登录页：管理员登录后进入后台首页，普通用户进入问答页 -->
<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import type { FormInstance, FormRules } from 'element-plus'
import { useUserStore } from '@/stores/user'

const router = useRouter()
const store = useUserStore()

const formRef = ref<FormInstance>()
const loading = ref(false)
const form = reactive({
  username: '',
  password: ''
})

const rules: FormRules = {
  username: [{ required: true, message: '请输入账号', trigger: 'blur' }],
  password: [{ required: true, message: '请输入密码', trigger: 'blur' }]
}

// 提交登录
async function handleLogin() {
  if (!(await formRef.value?.validate().catch(() => false))) return
  loading.value = true
  try {
    await store.login(form.username, form.password)
    router.push(store.isAdmin ? "/admin/home" : "/chat")
  } finally {
    loading.value = false
  }
}
</script>
<template>
  <div class="login-page">
    <div class="login-shell">
      <section class="intro">
        <div class="intro-brand">
          <span class="brand-mark">
            <el-icon :size="18"><ChatDotRound /></el-icon>
          </span>
          <span>个人知识库问答系统</span>
        </div>

        <div class="intro-copy">
          <h1>让知识库里的内容<br />可以直接被问出来</h1>
          <p>基于 LangChain + Ollama 的 RAG 智能助手，检索个人知识库，并给出可核对的原文引用。</p>
        </div>

        <ul class="capabilities">
          <li>
            <span class="cap-index">01</span>
            <div>
              <strong>知识库与文档</strong>
              <small>分类、上传、索引状态集中管理</small>
            </div>
          </li>
          <li>
            <span class="cap-index">02</span>
            <div>
              <strong>带引用的问答</strong>
              <small>流式回答，标注答案实际引用的片段</small>
            </div>
          </li>
          <li>
            <span class="cap-index">03</span>
            <div>
              <strong>原文检索</strong>
              <small>按知识库或文档定位真实原文</small>
            </div>
          </li>
        </ul>

        <p class="intro-foot">内部知识资产 · 仅限授权账号访问</p>
      </section>

      <section class="form-panel">
        <div class="form-head">
          <div class="form-brand">
            <span class="brand-mark">
              <el-icon :size="18"><ChatDotRound /></el-icon>
            </span>
            <span>个人知识库</span>
          </div>
          <h2>登录</h2>
          <p>使用你的账号进入知识空间</p>
        </div>

        <el-form
          ref="formRef"
          :model="form"
          :rules="rules"
          label-position="top"
          size="large"
          @keyup.enter="handleLogin"
        >
          <el-form-item label="账号" prop="username">
            <el-input
              v-model="form.username"
              placeholder="请输入账号"
              prefix-icon="User"
              autocomplete="username"
              autofocus
            />
          </el-form-item>
          <el-form-item label="密码" prop="password">
            <el-input
              v-model="form.password"
              type="password"
              placeholder="请输入密码"
              prefix-icon="Lock"
              autocomplete="current-password"
              show-password
            />
          </el-form-item>
          <el-button type="primary" class="login-btn" :loading="loading" @click="handleLogin">
            登录
          </el-button>
        </el-form>

        <div class="account-tip">
          <span>测试账号</span>
          <p>admin（管理员）/ zhangsan（普通用户）<br />密码 123456</p>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 100%;
  padding: 32px 24px;
  background-color: var(--app-bg);
  background-image: radial-gradient(circle at 1px 1px, rgba(28, 36, 48, 0.055) 1px, transparent 0);
  background-size: 22px 22px;
}

.login-shell {
  display: grid;
  grid-template-columns: 1.08fr 1fr;
  width: min(clamp(960px, 58vw, 1120px), 100%);
  background: var(--app-surface);
  border: 1px solid var(--app-border);
  border-radius: 16px;
  overflow: hidden;
  box-shadow: 0 24px 64px rgba(16, 24, 40, 0.08);
}

.intro {
  display: flex;
  flex-direction: column;
  gap: 36px;
  padding: 44px 44px 32px;
  border-right: 1px solid var(--app-border);
  background:
    radial-gradient(circle at 18% 8%, rgba(36, 91, 214, 0.08), transparent 42%),
    linear-gradient(180deg, #f9fafc 0%, #f0f3f8 100%);
}

.intro-brand {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 14px;
  font-weight: 600;
  letter-spacing: 0.01em;
  color: var(--app-text);
}

.brand-mark {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  width: 32px;
  height: 32px;
  border-radius: 8px;
  background: var(--app-accent);
  color: #fff;
}

.intro-copy h1 {
  margin: 0 0 14px;
  font-size: 27px;
  line-height: 1.45;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--app-text);
}

.intro-copy p {
  max-width: 360px;
  margin: 0;
  font-size: 13.5px;
  line-height: 1.8;
  color: var(--app-text-muted);
}

.capabilities {
  display: flex;
  flex-direction: column;
  gap: 16px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.capabilities li {
  display: flex;
  gap: 12px;
  align-items: flex-start;
}

.cap-index {
  flex-shrink: 0;
  padding-top: 1px;
  font-family: var(--app-font-mono);
  font-size: 11px;
  color: var(--app-accent);
  letter-spacing: 0.04em;
}

.capabilities strong {
  display: block;
  font-size: 13px;
  font-weight: 600;
  color: var(--app-text);
}

.capabilities small {
  display: block;
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--app-text-muted);
}

.intro-foot {
  margin: auto 0 0;
  padding-top: 20px;
  border-top: 1px solid var(--app-border);
  font-size: 11.5px;
  letter-spacing: 0.02em;
  color: var(--app-text-faint);
}

.form-panel {
  display: flex;
  flex-direction: column;
  justify-content: center;
  padding: 52px 48px;
  background: var(--app-surface);
}

.form-brand {
  display: none;
  align-items: center;
  gap: 10px;
  margin-bottom: 28px;
  font-size: 14px;
  font-weight: 600;
}

.form-head h2 {
  margin: 0 0 6px;
  font-size: 22px;
  line-height: 1.4;
  font-weight: 600;
  letter-spacing: -0.01em;
}

.form-head p {
  margin: 0 0 28px;
  font-size: 13px;
  color: var(--app-text-muted);
}

.form-panel :deep(.el-form-item) {
  margin-bottom: 20px;
}

.form-panel :deep(.el-form-item__label) {
  padding-bottom: 6px;
  font-size: 12.5px;
  color: var(--app-text-secondary);
}

.login-btn {
  width: 100%;
  height: 42px;
  margin-top: 4px;
  font-size: 14px;
}

.account-tip {
  margin-top: 26px;
  padding: 12px 14px;
  border: 1px solid var(--app-border);
  border-radius: 8px;
  background: var(--app-surface-muted);
  font-size: 12px;
  line-height: 1.7;
  color: var(--app-text-secondary);
}

.account-tip span {
  display: block;
  margin-bottom: 2px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--app-text-muted);
}

.account-tip p {
  margin: 0;
}

@media (max-width: 860px) {
  .login-shell {
    grid-template-columns: 1fr;
    width: min(440px, 100%);
  }

  .intro {
    display: none;
  }

  .form-panel {
    padding: 36px 32px;
  }

  .form-brand {
    display: flex;
  }
}

@media (max-width: 520px) {
  .login-page {
    padding: 16px;
  }

  .login-shell {
    border-radius: 12px;
  }

  .form-panel {
    padding: 28px 22px;
  }

  .form-head h2 {
    font-size: 20px;
  }
}
</style>
