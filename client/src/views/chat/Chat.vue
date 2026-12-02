<!-- 智能问答页：左侧会话列表，右侧消息区和输入框，回答逐字流式显示 -->
<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { chatApi, knowledgeApi } from '@/api'
import type { ChatMessage, ChatSession, KnowledgeBase } from '@/api/types'
import { useUserStore } from '@/stores/user'
import { askStream, askVoiceStream } from '@/utils/sse'
import { mimeToExtension } from '@/utils/audio'
import MessageItem from '@/components/MessageItem.vue'
import UserMenu from '@/components/UserMenu.vue'
import VoiceRecorder from '@/components/VoiceRecorder.vue'

const store = useUserStore()

/** 窄屏会话列表抽屉开关 */
const sidebarOpen = ref(false)

/** 输入框为空时展示的示例问题 */
const EXAMPLES = ['读书笔记里有哪些重点？', '这份技术资料的关键结论是什么？', '我的旅行计划安排在什么时候？', '工作文档里规定的流程是什么？']

const sessions = ref<ChatSession[]>([])
const currentId = ref<number | null>(null)
const messages = ref<ChatMessage[]>([])
/** 消息分页：第 1 页是最新一页，按 id 正序展示 */
const MESSAGES_PAGE_SIZE = 50
const messagesPage = ref(1)
const messagesTotal = ref(0)
const hasMoreMessages = computed(() => messages.value.length < messagesTotal.value)
const kbList = ref<KnowledgeBase[]>([])
/** 检索范围，空表示全部知识库 */
const kbId = ref<number | null>(null)
const question = ref('')
const generating = ref(false)
const messageBox = ref<HTMLDivElement>()
let abortController: AbortController | null = null

/** 滚动到消息底部 */
async function scrollToBottom() {
  await nextTick()
  messageBox.value?.scrollTo({ top: messageBox.value.scrollHeight })
}

/** 加载会话列表（分页，最多取最新 100 条） */
async function loadSessions() {
  const data = await chatApi.sessions({ page: 1, size: 100 })
  sessions.value = data.list
}

/** 加载指定会话的第 1 页消息（最新一页） */
async function refreshMessages(id: number) {
  const data = await chatApi.messages(id, { page: 1, size: MESSAGES_PAGE_SIZE })
  messages.value = data.list
  messagesPage.value = 1
  messagesTotal.value = data.total
}

/** 加载更早的消息并前插 */
async function loadMoreMessages() {
  if (generating.value || !currentId.value || !hasMoreMessages.value) return
  const data = await chatApi.messages(currentId.value, {
    page: messagesPage.value + 1,
    size: MESSAGES_PAGE_SIZE,
  })
  messages.value = [...data.list, ...messages.value]
  messagesPage.value += 1
  messagesTotal.value = data.total
}

/**
 * 切换会话并加载消息
 * @param id 会话ID
 */
async function selectSession(id: number) {
  if (generating.value) return ElMessage.warning('请等待当前回答完成')
  currentId.value = id
  await refreshMessages(id)
  scrollToBottom()
  sidebarOpen.value = false
}

/** 新建会话 */
async function newSession() {
  if (generating.value) return
  const session = await chatApi.createSession()
  sessions.value.unshift(session)
  currentId.value = session.id
  messages.value = []
  messagesTotal.value = 0
  sidebarOpen.value = false
}

/**
 * 删除会话
 * @param s 会话
 */
async function removeSession(s: ChatSession) {
  if (generating.value && s.id === currentId.value) {
    return ElMessage.warning('当前会话正在生成回答，请先停止生成')
  }
  await ElMessageBox.confirm(`确定删除会话「${s.title}」吗？`, '提示', { type: 'warning' })
  await chatApi.removeSession(s.id)
  sessions.value = sessions.value.filter((x) => x.id !== s.id)
  if (currentId.value === s.id) {
    currentId.value = null
    messages.value = []
    messagesTotal.value = 0
  }
}

/**
 * 发送问题，流式接收回答
 * @param text 问题文本，不传则取输入框内容
 */
async function send(text?: string) {
  const q = (text ?? question.value).trim()
  if (!q || generating.value) return

  // 没有选中会话时自动新建
  if (!currentId.value) {
    await newSession()
  }
  question.value = ''
  messages.value.push({ role: 'user', content: q, sources: [] })
  messages.value.push({ role: 'assistant', content: '', sources: [], loading: true, status: 'generating' })
  // 必须通过数组取出响应式代理对象，直接修改原始对象不会触发视图更新
  const answer = messages.value[messages.value.length - 1]!
  scrollToBottom()

  generating.value = true
  abortController = new AbortController()
  try {
    await askStream(
      { session_id: currentId.value!, question: q, kb_id: kbId.value },
      (event) => {
        if (event.type === 'token') {
          answer.content += event.content
          scrollToBottom()
        } else if (event.type === 'sources') {
          answer.sources = event.sources
          // 后端已按当次上下文校验引用；用最终文本覆盖流式内容，保证显示与历史一致。
          if (typeof event.answer === 'string') answer.content = event.answer
          scrollToBottom()
        } else if (event.type === 'done') {
          // 后端按真实状态落库；这里同步临时消息，最终以刷新结果为准。
          if (event.status) answer.status = event.status
          if (event.message_id) answer.id = event.message_id
        } else if (event.type === 'error') {
          ElMessage.error(`回答出错：${event.msg}`)
        }
      },
      abortController.signal,
    )
  } catch (e) {
    if ((e as Error).name !== 'AbortError') {
      answer.content ||= `请求失败：${(e as Error).message}`
    }
  } finally {
    answer.loading = false
    generating.value = false
    abortController = null
    // 刷新会话列表（首次提问后标题会更新），并用数据库真实状态替换临时消息：
    // 取消/断流/错误后都不会把临时消息当成已完成。
    loadSessions()
    if (currentId.value != null) {
      await refreshMessages(currentId.value)
      scrollToBottom()
    }
  }
}

/** 发送语音提问：先由后端转写，再走既有文本问答 SSE，回答完成后刷新拿到两侧语音气泡 */
async function sendVoice(blob: Blob, mimeType: string) {
  if (generating.value) return
  if (!currentId.value) {
    await newSession()
  }
  const filename = `voice.${mimeToExtension(mimeType)}`
  // 转写文本在 voice 事件到达后回填；先给出真实 pending 状态，避免空气泡。
  messages.value.push({
    role: 'user', content: '（语音转写中…）', sources: [],
    voice: true, voiceTranscribing: true,
  })
  messages.value.push({ role: 'assistant', content: '', sources: [], loading: true, status: 'generating' })
  const userMessage = messages.value[messages.value.length - 2]!
  const answer = messages.value[messages.value.length - 1]!
  scrollToBottom()

  generating.value = true
  abortController = new AbortController()
  try {
    await askVoiceStream(
      { session_id: currentId.value!, kb_id: kbId.value, audio: blob, filename },
      (event) => {
        if (event.type === 'voice') {
          userMessage.content = event.text
          userMessage.voiceTranscribing = false
        } else if (event.type === 'token') {
          answer.content += event.content
          scrollToBottom()
        } else if (event.type === 'sources') {
          answer.sources = event.sources
          if (typeof event.answer === 'string') answer.content = event.answer
          scrollToBottom()
        } else if (event.type === 'done') {
          if (event.status) answer.status = event.status
          if (event.message_id) answer.id = event.message_id
        } else if (event.type === 'error') {
          ElMessage.error(`回答出错：${event.msg}`)
        }
      },
      abortController.signal,
    )
  } catch (e) {
    if ((e as Error).name !== 'AbortError') {
      answer.content ||= `请求失败：${(e as Error).message}`
      const transcriptMissing = userMessage.content === '（语音转写中…）'
      userMessage.voiceTranscribing = false
      if (transcriptMissing) {
        // 只有 ASR 确实没有返回转写时才标记转写失败；后续回答失败不冒充转写失败。
        userMessage.content = ''
        userMessage.voiceFailed = true
      }
    }
  } finally {
    answer.loading = false
    userMessage.voiceTranscribing = false
    generating.value = false
    abortController = null
    // 刷新会话列表与数据库真实状态；语音气泡（audio 元数据）也随消息历史一起返回。
    loadSessions()
    if (currentId.value != null) {
      await refreshMessages(currentId.value)
      scrollToBottom()
    }
  }
}

/** 停止生成：先通知后端取消并落库，再中断本地流；刷新后仍是 cancelled，不显示假完成 */
function stop() {
  if (currentId.value != null) {
    chatApi.cancelGeneration(currentId.value).catch(() => {})
  }
  abortController?.abort()
}
/**
 * 输入框按键：Enter 发送，Shift+Enter 换行
 * @param e 键盘事件
 */
function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    send()
  }
}

onMounted(async () => {
  kbList.value = await knowledgeApi.list()
  await loadSessions()
  if (sessions.value.length) {
    selectSession(sessions.value[0]!.id)
  }
})
</script>

<template>
  <div class="chat-page">
    <transition name="fade">
      <div v-if="sidebarOpen" class="sidebar-mask" @click="sidebarOpen = false" />
    </transition>

    <!-- 左侧会话列表；窄屏为可滑出的抽屉 -->
    <aside class="sidebar" :class="{ open: sidebarOpen }" aria-label="会话列表">
      <div class="brand">
        <span class="brand-mark">
          <el-icon :size="17"><ChatDotRound /></el-icon>
        </span>
        <div class="brand-copy">
          <strong>知识库问答</strong>
          <span>会话空间</span>
        </div>
        <button
          type="button"
          class="icon-button sidebar-close"
          aria-label="关闭会话列表"
          @click="sidebarOpen = false"
        >
          <svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true">
            <path d="M5 5l10 10M15 5L5 15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" />
          </svg>
        </button>
      </div>

      <div class="sidebar-top">
        <el-button type="primary" icon="Plus" class="new-btn" @click="newSession">新建对话</el-button>
      </div>

      <div class="session-group">
        <div class="section-label">最近对话</div>
        <div class="session-list">
          <button
            v-for="s in sessions"
            :key="s.id"
            type="button"
            class="session-item"
            :class="{ active: s.id === currentId }"
            :aria-current="s.id === currentId ? 'page' : undefined"
            @click="selectSession(s.id)"
          >
            <el-icon class="session-icon"><ChatLineSquare /></el-icon>
            <span class="session-title" :title="s.title">{{ s.title }}</span>
            <el-icon class="session-del" title="删除会话" @click.stop="removeSession(s)"><Delete /></el-icon>
          </button>
          <el-empty v-if="!sessions.length" description="暂无会话" :image-size="56" />
        </div>
      </div>
    </aside>

    <!-- 右侧对话区 -->
    <main class="main">
      <header class="header">
        <div class="header-left">
          <button
            type="button"
            class="icon-button sidebar-toggle"
            aria-label="打开会话列表"
            @click="sidebarOpen = true"
          >
            <svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true">
              <path d="M3 5.5h14M3 10h14M3 14.5h14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" />
            </svg>
          </button>
          <div class="scope">
            <span class="scope-label">检索范围</span>
            <el-select v-model="kbId" placeholder="全部知识库" clearable class="scope-select">
              <el-option v-for="kb in kbList" :key="kb.id" :label="kb.name" :value="kb.id" />
            </el-select>
          </div>
        </div>
        <div class="header-right">
          <router-link to="/search" class="header-action" aria-label="检索原文">
            <el-button text icon="Search" class="header-button">
              <span class="action-label">检索原文</span>
            </el-button>
          </router-link>
          <router-link v-if="store.isAdmin" to="/admin/home" class="header-action" aria-label="管理后台">
            <el-button text icon="Setting" class="header-button">
              <span class="action-label">管理后台</span>
            </el-button>
          </router-link>
          <span class="header-divider" aria-hidden="true" />
          <UserMenu />
        </div>
      </header>

      <div ref="messageBox" class="messages">
        <div class="messages-inner">
          <div v-if="hasMoreMessages" class="load-more">
            <el-button link type="primary" :loading="false" @click="loadMoreMessages">加载更早消息</el-button>
          </div>
          <div v-if="!messages.length" class="welcome">
            <h2>您好，{{ store.user?.nickname }}</h2>
            <p>我是你的个人知识库助手，会依据你上传的读书笔记、学习资料、工作文档和生活记录回答；资料里没有依据时会直接说明。试试这些：</p>
            <div class="examples">
              <button v-for="q in EXAMPLES" :key="q" type="button" class="example" @click="send(q)">
                <span>{{ q }}</span>
                <span class="example-arrow" aria-hidden="true">→</span>
              </button>
            </div>
          </div>
          <MessageItem v-for="(m, i) in messages" :key="m.id ?? `tmp-${i}`" :message="m" />
        </div>
      </div>

      <div class="composer-area">
        <div class="composer">
          <VoiceRecorder :disabled="generating" @send="sendVoice" />
          <el-input
            v-model="question"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 6 }"
            resize="none"
            maxlength="1000"
            class="composer-input"
            placeholder="请输入问题，Enter 发送，Shift + Enter 换行"
            aria-label="输入问题"
            @keydown="onKeydown"
          />
          <el-button v-if="generating" type="danger" plain icon="VideoPause" class="send-btn" @click="stop">
            停止
          </el-button>
          <el-button v-else type="primary" icon="Promotion" class="send-btn" :disabled="!question.trim()" @click="send()">
            发送
          </el-button>
        </div>
      </div>
    </main>
  </div>
</template>

<style scoped>
.chat-page {
  display: flex;
  height: 100dvh;
  background: var(--app-bg);
}

.sidebar {
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  width: clamp(272px, 12vw, 340px);
  background: var(--app-surface);
  border-right: 1px solid var(--app-border);
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
  height: 64px;
  padding: 0 16px;
  border-bottom: 1px solid var(--app-border);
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

.brand-copy {
  display: flex;
  flex-direction: column;
  line-height: 1.3;
  min-width: 0;
}

.brand-copy strong {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: 0.01em;
}

.brand-copy span {
  font-size: 11px;
  color: var(--app-text-muted);
  letter-spacing: 0.08em;
}

.sidebar-close {
  display: none;
  margin-left: auto;
}

.sidebar .sidebar-close {
  display: none;
}

.sidebar-top {
  padding: 16px 16px 8px;
}

.new-btn {
  width: 100%;
  height: 38px;
  font-size: 13.5px;
}

.session-group {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
}

.section-label {
  padding: 8px 18px 6px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.08em;
  color: var(--app-text-muted);
}

.session-list {
  flex: 1;
  overflow-y: auto;
  padding: 0 10px 16px;
}

.session-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  margin-bottom: 2px;
  padding: 9px 10px;
  border: 1px solid transparent;
  border-radius: var(--app-radius);
  background: transparent;
  color: var(--app-text-secondary);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.5;
  text-align: left;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.session-item:hover {
  background: var(--app-surface-hover);
  color: var(--app-text);
}

.session-item.active {
  background: var(--app-accent-soft);
  border-color: var(--app-accent-soft-strong);
  color: var(--app-accent);
  font-weight: 500;
}

.session-icon {
  flex-shrink: 0;
  font-size: 15px;
  color: var(--app-text-faint);
}

.session-item.active .session-icon {
  color: var(--app-accent);
}

.session-title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.session-del {
  flex-shrink: 0;
  visibility: hidden;
  color: var(--app-text-faint);
}

.session-item:hover .session-del,
.session-item:focus-visible .session-del {
  visibility: visible;
}

.session-del:hover {
  color: var(--app-danger);
}

.main {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
}

.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-shrink: 0;
  height: 64px;
  padding: 0 clamp(24px, 1.5vw, 40px);
  background: var(--app-surface);
  border-bottom: 1px solid var(--app-border);
}

.header-left {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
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

.sidebar-toggle {
  display: none;
}

.scope {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.scope-label {
  font-size: 12.5px;
  color: var(--app-text-muted);
  white-space: nowrap;
}

.scope-select {
  width: 180px;
}

.header-right {
  display: flex;
  align-items: center;
  gap: 12px;
}

.header-action {
  display: inline-flex;
}

.header-button {
  height: 34px;
  padding: 0 10px;
  color: var(--app-text-secondary);
  font-size: 13px;
}

.header-button:hover {
  color: var(--app-accent);
  background: var(--app-accent-soft);
}

.header-divider {
  width: 1px;
  height: 20px;
  background: var(--app-border);
}

.messages {
  flex: 1;
  overflow-y: auto;
  padding: clamp(28px, 1.8vw, 40px) clamp(24px, 1.5vw, 44px) 12px;
}

.messages-inner {
  width: 100%;
  max-width: clamp(860px, 55vw, 980px);
  margin: 0 auto;
}

.load-more {
  margin-bottom: 12px;
  text-align: center;
}

.load-more :deep(.el-button) {
  font-size: 12px;
}

.welcome {
  max-width: 660px;
  margin: 6vh auto 0;
  padding: 0 2px;
}

.welcome h2 {
  margin: 0 0 8px;
  font-size: 22px;
  font-weight: 600;
  line-height: 1.4;
  letter-spacing: -0.01em;
}

.welcome p {
  max-width: 600px;
  margin: 0;
  color: var(--app-text-muted);
  font-size: 13.5px;
  line-height: 1.8;
}

.examples {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-top: 24px;
}

.example {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  border: 1px solid var(--app-border);
  border-radius: 8px;
  background: var(--app-surface);
  color: var(--app-text-secondary);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.5;
  text-align: left;
  cursor: pointer;
  transition: border-color 0.15s ease, color 0.15s ease, background-color 0.15s ease;
}

.example:hover {
  border-color: var(--app-accent);
  background: var(--app-accent-soft);
  color: var(--app-accent);
}

.example-arrow {
  flex-shrink: 0;
  color: var(--app-text-faint);
  font-size: 14px;
  transition: color 0.15s ease, transform 0.15s ease;
}

.example:hover .example-arrow {
  color: var(--app-accent);
  transform: translateX(2px);
}

.composer-area {
  flex-shrink: 0;
  padding: 12px clamp(24px, 1.5vw, 44px) 20px;
  background: linear-gradient(180deg, rgba(245, 246, 248, 0) 0%, var(--app-bg) 34%);
}

.composer {
  display: flex;
  align-items: flex-end;
  gap: 8px;
  width: 100%;
  max-width: clamp(860px, 55vw, 980px);
  margin: 0 auto;
  padding: 8px 8px 8px 10px;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-lg);
  background: var(--app-surface);
  box-shadow: var(--app-shadow-sm);
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.composer:focus-within {
  border-color: var(--app-accent);
  box-shadow: 0 0 0 3px var(--app-accent-soft);
}

.composer-input {
  flex: 1;
  min-width: 0;
}

.composer-input :deep(.el-textarea__inner) {
  min-height: 44px !important;
  padding: 6px 2px;
  border: none;
  background: transparent;
  box-shadow: none;
  font-size: 14px;
  line-height: 1.7;
  resize: none;
}

.composer-input :deep(.el-textarea__inner:focus),
.composer-input :deep(.el-textarea__inner:hover) {
  box-shadow: none;
}

.send-btn {
  flex-shrink: 0;
  height: 36px;
  padding: 0 14px;
  font-size: 13px;
}

.sidebar-mask {
  display: none;
}

@media (max-width: 900px) {
  .sidebar {
    position: fixed;
    top: 0;
    left: 0;
    bottom: 0;
    z-index: 50;
    width: 284px;
    max-width: 86vw;
    transform: translateX(-100%);
    transition: transform 0.2s ease;
  }

  .sidebar.open {
    transform: translateX(0);
    box-shadow: 0 16px 48px rgba(16, 24, 40, 0.18);
  }

  .sidebar-close,
  .sidebar-toggle {
    display: inline-flex;
  }

  .sidebar .sidebar-close {
    display: inline-flex;
  }

  .sidebar-mask {
    display: block;
    position: fixed;
    inset: 0;
    z-index: 40;
    background: rgba(16, 24, 40, 0.36);
  }

  .header {
    height: 60px;
    padding: 0 16px;
  }

  .messages {
    padding: 20px 16px 8px;
  }

  .composer-area {
    padding: 10px 16px 14px;
  }

  .welcome {
    margin-top: 3vh;
  }

  .examples {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 680px) {
  .scope-label {
    display: none;
  }

  .scope-select {
    width: 150px;
  }

  .action-label {
    display: none;
  }

  .header-button {
    padding: 0 7px;
  }

  .header-right {
    gap: 6px;
  }

  .header-divider {
    display: none;
  }
}

@media (max-width: 520px) {
  .header {
    padding: 0 10px;
    gap: 8px;
  }

  .header-left {
    gap: 8px;
  }

  .scope-select {
    width: 132px;
  }

  .messages {
    padding: 16px 12px 8px;
  }

  .welcome h2 {
    font-size: 19px;
  }

  .composer-area {
    padding: 8px 10px 12px;
  }

  .composer {
    gap: 6px;
    padding: 6px 6px 6px 8px;
  }

  .send-btn {
    padding: 0 10px;
  }
}

.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.18s ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}
</style>
