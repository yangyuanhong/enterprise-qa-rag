<!-- 单条聊天消息：用户消息靠右显示纯文本，助手消息靠左渲染 Markdown 并可展开引用来源 -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import type { ChatMessage, Source, VoiceAudio } from '@/api/types'
import { renderMarkdown } from '@/utils/markdown'
import { isVoiceMessage } from '@/utils/audio'
import VoicePlayer from '@/components/VoicePlayer.vue'
import VoiceMessageBubble from '@/components/VoiceMessageBubble.vue'
import {
  findCitedSource,
  isCitedSource,
  orderedSources,
  sourceLabel,
  sourceTagType,
} from '@/utils/citations'

const props = defineProps<{ message: ChatMessage }>()

/** 按“答案引用在前、检索参考在后”展示来源，不改变持久化数据 */
const sourceList = computed(() => orderedSources(props.message.sources))
const citedCount = computed(() => sourceList.value.filter(isCitedSource).length)
/** 旧聊天记录没有 cited/in_context 字段，只能安全地标为检索参考 */
const hasLegacySources = computed(
  () => sourceList.value.some((s) => s.cited === undefined && s.in_context === undefined),
)

const citationVisible = ref(false)
const activeSource = ref<Source | null>(null)

/** 是否正在生成：前端临时 loading 或后端持久化的 generating */
const isGenerating = computed(
  () => props.message.loading === true || props.message.status === 'generating',
)
const isFailed = computed(() => props.message.status === 'failed')
const isCancelled = computed(() => props.message.status === 'cancelled')

/** 分数标签：不同检索路径的分数不可互相比较，也不能当作答案可信度。 */
function scoreLabel(source: Source) {
  if (source.score_type === 'rerank') return '重排分数'
  if (source.score_type === 'vector') return '向量相似度'
  if (source.score_type === 'keyword') return '编号补召回'
  if (source.score_type === 'hybrid') return '融合分数'
  return '检索分数'
}

/** 打开原文弹窗；检索参考也可以核对原文，但不会被标成答案引用 */
function openSource(source: Source) {
  activeSource.value = source
  citationVisible.value = true
}

/**
 * 点击答案里的引用编号：只接受后端改写过的 #cite-片段ID，并且该片段必须
 * 在当前消息的 cited 来源中。伪造链接、旧记录和越界 ID 不打开原文。
 */
function onMarkdownClick(event: MouseEvent) {
  const target = event.target as HTMLElement | null
  const anchor = target?.closest('a')
  if (!anchor) return
  const href = anchor.getAttribute('href') ?? ''
  if (!href.startsWith('#cite-')) return
  event.preventDefault()
  const chunkId = href.slice('#cite-'.length)
  const source = findCitedSource(props.message.sources, chunkId)
  if (!source) {
    ElMessage.warning('该引用未通过后端校验，不能作为有效引用')
    return
  }
  openSource(source)
}

/** 助手回答渲染后的 HTML（已做 HTML 清洗和链接协议白名单） */
const html = computed(() => renderMarkdown(props.message.content || ''))

/** 用户语音消息：持久化消息带 audio；临时消息带 voice 标记。 */
const isUserVoice = computed(
  () => props.message.role === 'user'
    && (props.message.voice === true || isVoiceMessage(props.message.audio)),
)

/** 助手语音回复的播放器；用户语音由 VoiceMessageBubble 内部渲染。 */
const assistantVoice = computed<{ id: number; audio: VoiceAudio } | null>(() => {
  if (props.message.role !== 'assistant') return null
  const id = props.message.id
  if (isVoiceMessage(props.message.audio) && typeof id === 'number') {
    return { id, audio: props.message.audio! }
  }
  return null
})
</script>

<template>
  <div class="message" :class="message.role">
    <el-avatar
      :size="32"
      :icon="message.role === 'user' ? 'UserFilled' : 'Service'"
      :class="message.role === 'user' ? 'avatar-user' : 'avatar-bot'"
    />
    <div class="bubble-wrap">
      <div class="bubble" :class="{ 'bubble-voice': isUserVoice }">
        <template v-if="message.role === 'user'">
          <VoiceMessageBubble v-if="isUserVoice" :message="message" />
          <template v-else>{{ message.content }}</template>
        </template>
        <template v-else>
          <div v-if="isGenerating && !message.content" class="thinking">
            <el-icon class="is-loading"><Loading /></el-icon> 正在检索知识库并思考…
          </div>
          <template v-else>
            <div class="markdown" v-html="html" @click="onMarkdownClick" />
            <div v-if="isCancelled || isFailed" class="status-note" :class="isCancelled ? 'cancelled' : 'failed'">
              <el-icon><VideoPause v-if="isCancelled" /><WarningFilled v-else /></el-icon>
              <span>{{ isCancelled ? '已取消生成' : '生成失败' }}</span>
              <span v-if="message.error_msg">：{{ message.error_msg }}</span>
            </div>
          </template>
        </template>
        <VoicePlayer
          v-if="assistantVoice"
          class="voice"
          :message-id="assistantVoice.id"
          :audio="assistantVoice.audio"
          tone="primary"
          seekable
        />
      </div>

      <el-collapse v-if="sourceList.length" class="sources">
        <el-collapse-item :title="`引用与检索参考（${sourceList.length}）`">
          <p class="source-note">
            只有标为“答案引用”的片段是模型在本条回答中明确标注、且经后端校验属于当次上下文的片段；其余仅为检索参考。
            引用编号有效不代表事实支持已自动验证。
          </p>
          <p v-if="citedCount === 0" class="source-note source-note-warn">
            本条回答没有有效的答案引用，下列片段都没有被标记为已引用。
          </p>
          <p v-if="hasLegacySources" class="source-note">
            这是旧聊天记录，没有引用校验信息；下列内容只作为检索参考展示，不冒充答案引用。
          </p>
          <div v-for="(s, i) in sourceList" :key="s.chunk_id || `source-${i}`" class="source-item">
            <div class="source-head">
              <el-icon><Document /></el-icon>
              <span>{{ s.file_name }}</span>
              <el-tag size="small" :type="sourceTagType(s)">{{ sourceLabel(s) }}</el-tag>
              <el-tag v-if="s.score !== undefined && s.score !== null" size="small" type="info">
                {{ scoreLabel(s) }} {{ s.score }}
              </el-tag>
              <el-tag v-else-if="s.score_type === 'keyword'" size="small" type="info">编号补召回</el-tag>
              <el-button link type="primary" size="small" @click="openSource(s)">查看原文</el-button>
            </div>
            <div class="source-content">{{ s.content }}</div>
            <div v-if="s.duplicate_sources?.length" class="source-duplicates">
              另有 {{ s.duplicate_sources.length }} 个完全相同片段：
              {{ s.duplicate_sources.map((d) => `${d.file_name}（${d.chunk_id}）`).join('、') }}
            </div>
          </div>
        </el-collapse-item>
      </el-collapse>

      <el-dialog
        v-model="citationVisible"
        title="核对原文片段"
        width="min(680px, 92vw)"
        append-to-body
      >
        <template v-if="activeSource">
          <div class="cite-meta">
            <div><span class="cite-label">文件</span>{{ activeSource.file_name }}</div>
            <div v-if="activeSource.section"><span class="cite-label">章节</span>{{ activeSource.section }}</div>
            <div v-if="activeSource.page !== undefined"><span class="cite-label">页码</span>{{ activeSource.page }}</div>
            <div>
              <span class="cite-label">片段ID</span>
              <code>{{ activeSource.chunk_id || '旧记录无片段ID' }}</code>
            </div>
            <div v-if="isCitedSource(activeSource)">
              <span class="cite-label">答案引用</span>[{{ activeSource.citation_index }}]
            </div>
            <div v-else><span class="cite-label">状态</span>仅检索参考，未被答案明确引用</div>
          </div>
          <pre class="cite-content">{{ activeSource.content }}</pre>
          <p class="cite-hint">
            引用编号有效表示模型明确使用了该片段并已通过后端上下文校验，不代表事实支持已自动验证。
          </p>
        </template>
      </el-dialog>
    </div>
  </div>
</template>

<style scoped>
.message {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 24px;
}

.message.user {
  flex-direction: row-reverse;
}

.avatar-user {
  flex-shrink: 0;
  background: var(--app-accent);
  color: #fff;
}

.avatar-bot {
  flex-shrink: 0;
  background: var(--app-surface-muted);
  border: 1px solid var(--app-border);
  color: var(--app-text-secondary);
}

.bubble-wrap {
  max-width: min(76%, 680px);
  min-width: 0;
}

.bubble {
  padding: 11px 15px;
  border: 1px solid var(--app-border);
  border-radius: 12px 12px 12px 4px;
  background: var(--app-surface);
  color: var(--app-text);
  font-size: 14px;
  line-height: 1.75;
  word-break: break-word;
  box-shadow: var(--app-shadow-sm);
}

.message.user .bubble {
  border-color: #dfe4ec;
  border-radius: 12px 12px 4px 12px;
  background: #eef2f8;
  color: var(--app-text);
  white-space: pre-wrap;
  box-shadow: none;
}

/* 用户语音气泡贴合“图标 + 时长 + 省略号”，不再额外套一层固定宽度的内层控件 */
.message.user .bubble.bubble-voice {
  padding: 4px 6px;
  border-radius: 12px;
  line-height: 1.5;
}

@media (max-width: 480px) {
  .message.user .bubble.bubble-voice {
    padding: 3px 4px;
  }
}

.voice {
  margin-top: 8px;
}

.thinking {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--app-text-muted);
}

.status-note {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.6;
}

.status-note.cancelled {
  color: var(--app-warning);
}

.status-note.failed {
  color: var(--app-danger);
}

.markdown :deep(p) {
  margin: 0 0 8px;
}

.markdown :deep(p:last-child) {
  margin-bottom: 0;
}

.markdown :deep(h1),
.markdown :deep(h2),
.markdown :deep(h3),
.markdown :deep(h4) {
  margin: 16px 0 8px;
  font-size: 15px;
  line-height: 1.5;
}

.markdown :deep(h1:first-child),
.markdown :deep(h2:first-child),
.markdown :deep(h3:first-child) {
  margin-top: 0;
}

.markdown :deep(ul),
.markdown :deep(ol) {
  margin: 4px 0 8px;
  padding-left: 20px;
}

.markdown :deep(li + li) {
  margin-top: 2px;
}

.markdown :deep(code) {
  padding: 1px 4px;
  border: 1px solid var(--app-border);
  border-radius: 4px;
  background: var(--app-surface-muted);
  font-family: var(--app-font-mono);
  font-size: 0.92em;
}

/* 代码块保留换行与缩进，横向过长时滚动而不是折行压成一团 */
.markdown :deep(pre) {
  margin: 10px 0;
  padding: 12px 14px;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  background: #f7f8fa;
  overflow-x: auto;
  white-space: pre;
}

.markdown :deep(pre code) {
  padding: 0;
  border: none;
  background: transparent;
  white-space: pre;
}

.markdown :deep(blockquote) {
  margin: 10px 0;
  padding: 4px 0 4px 12px;
  border-left: 3px solid var(--app-accent-soft-strong);
  color: var(--app-text-secondary);
}

.markdown :deep(.table-scroll) {
  max-width: 100%;
  margin: 10px 0;
  overflow-x: auto;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
}

.markdown :deep(.table-scroll table) {
  width: 100%;
  margin: 0;
  border-collapse: collapse;
  font-size: 13px;
}

.markdown :deep(th),
.markdown :deep(td) {
  padding: 7px 12px;
  border-bottom: 1px solid var(--app-border);
  text-align: left;
  white-space: nowrap;
}

.markdown :deep(th) {
  background: var(--app-surface-muted);
  font-weight: 600;
}

.markdown :deep(tr:last-child td) {
  border-bottom: none;
}

.markdown :deep(a) {
  color: var(--app-accent);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.markdown :deep(a[href^='#cite-']) {
  display: inline-block;
  min-width: 18px;
  padding: 0 4px;
  margin: 0 1px;
  border-radius: 4px;
  background: var(--app-accent-soft);
  color: var(--app-accent);
  font-size: 11px;
  font-weight: 600;
  line-height: 18px;
  text-decoration: none;
  vertical-align: super;
}

.sources {
  margin-top: 8px;
  border: none;
  --el-collapse-header-height: 34px;
  --el-collapse-header-bg-color: transparent;
  --el-collapse-content-bg-color: transparent;
  --el-collapse-header-text-color: var(--app-text-muted);
  --el-collapse-border-color: transparent;
}

.sources :deep(.el-collapse-item__header) {
  font-size: 12.5px;
  padding-left: 2px;
}

.sources :deep(.el-collapse-item__wrap) {
  border-bottom: none;
}

.source-note {
  margin: 0 0 8px;
  font-size: 12px;
  line-height: 1.65;
  color: var(--app-text-muted);
}

.source-note-warn {
  color: var(--app-warning);
}

.source-item {
  margin-bottom: 8px;
  padding: 10px 12px;
  border: 1px solid var(--app-border);
  border-radius: 8px;
  background: var(--app-surface-muted);
}

.source-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
  font-size: 13px;
  font-weight: 600;
}

.source-head > .el-icon {
  color: var(--app-text-muted);
}

.source-content {
  max-height: 180px;
  overflow-y: auto;
  color: var(--app-text-secondary);
  font-size: 13px;
  line-height: 1.7;
  white-space: pre-wrap;
}

.source-duplicates {
  margin-top: 6px;
  color: var(--app-text-muted);
  font-size: 12px;
  line-height: 1.6;
  word-break: break-word;
}

.cite-meta {
  display: grid;
  gap: 6px;
  margin-bottom: 12px;
  color: var(--app-text);
  font-size: 13px;
  word-break: break-all;
}

.cite-label {
  display: inline-block;
  min-width: 64px;
  color: var(--app-text-muted);
}

.cite-content {
  margin: 0;
  padding: 14px;
  max-height: 50vh;
  overflow: auto;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  background: var(--app-surface-muted);
  color: var(--app-text);
  font-family: inherit;
  font-size: 14px;
  line-height: 1.75;
  white-space: pre-wrap;
  word-break: break-word;
}

.cite-hint {
  margin: 12px 0 0;
  font-size: 12px;
  line-height: 1.65;
  color: var(--app-text-muted);
}

@media (max-width: 640px) {
  .message {
    gap: 8px;
    margin-bottom: 20px;
  }

  .bubble-wrap {
    max-width: 86%;
  }

  .bubble {
    padding: 10px 12px;
  }
}
</style>
