<!-- 用户语音消息气泡：默认只显示播放器（图标+时长），ASR 转写默认隐藏；
     省略号点击/触摸/键盘与气泡右键打开同一菜单，切换“转文字/收起文字”。 -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type { ChatMessage, VoiceAudio } from '@/api/types'
import { isVoiceMessage } from '@/utils/audio'
import VoicePlayer from '@/components/VoicePlayer.vue'

const props = defineProps<{ message: ChatMessage }>()

/** 转写文本默认收起，只有用户主动切换才展示。 */
const transcriptVisible = ref(false)
const menuVisible = ref(false)
const triggerRef = ref<HTMLButtonElement>()
const menuItemRef = ref<HTMLButtonElement>()
const menuWrapRef = ref<HTMLDivElement>()

const transcript = computed(() => {
  const text = (props.message.content || '').trim()
  // 临时消息的占位文本不是真正的 ASR 转写，不能展示成转写内容。
  return text === '（语音转写中…）' ? '' : text
})
const pending = computed(() => props.message.voiceTranscribing === true)
const failed = computed(() => props.message.voiceFailed === true)

/** 只有已持久化、带 message id 与 audio 元数据的消息才可播放。 */
const voice = computed<{ id: number; audio: VoiceAudio } | null>(() => {
  const id = props.message.id
  if (isVoiceMessage(props.message.audio) && typeof id === 'number') {
    return { id, audio: props.message.audio! }
  }
  return null
})

const canToggle = computed(
  () => !pending.value && !failed.value && Boolean(transcript.value),
)

/** 转写已完成、但消息历史尚未刷新出播放器时的真实中间态：不伪造播放。 */
const transcribedTemp = computed(
  () => !pending.value && !failed.value && !voice.value && Boolean(transcript.value),
)

watch(menuVisible, async (visible) => {
  if (!visible) return
  await nextTick()
  menuItemRef.value?.focus()
})

function onDocumentPointerDown(event: PointerEvent) {
  if (!menuVisible.value) return
  const target = event.target as Node | null
  if (target && menuWrapRef.value?.contains(target)) return
  closeMenu()
}

watch(menuVisible, (visible) => {
  if (visible) {
    document.addEventListener('pointerdown', onDocumentPointerDown, true)
  } else {
    document.removeEventListener('pointerdown', onDocumentPointerDown, true)
  }
})

onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onDocumentPointerDown, true)
})

function openMenu() {
  if (!canToggle.value) return
  menuVisible.value = true
}

function closeMenu(returnFocus = false) {
  if (!menuVisible.value) return
  menuVisible.value = false
  if (returnFocus) nextTick(() => triggerRef.value?.focus())
}

function toggleMenu() {
  if (menuVisible.value) closeMenu(true)
  else openMenu()
}

function toggleTranscript() {
  transcriptVisible.value = !transcriptVisible.value
  closeMenu(true)
}

function onContextMenu(event: MouseEvent) {
  if (!canToggle.value) return
  event.preventDefault()
  event.stopPropagation()
  openMenu()
}
</script>

<template>
  <div class="voice-message-bubble" @contextmenu="onContextMenu">
    <div v-if="pending" class="voice-state" role="status" aria-live="polite">
      <el-icon class="is-loading"><Loading /></el-icon>
      <span>语音转写中…</span>
    </div>
    <div v-else-if="failed" class="voice-state voice-state-failed" role="alert">
      <el-icon><WarningFilled /></el-icon>
      <span>语音转写失败，请重新录制</span>
    </div>
    <template v-else>
      <div class="voice-row">
        <VoicePlayer
          v-if="voice"
          :message-id="voice.id"
          :audio="voice.audio"
          tone="light"
          compact
        />
        <span v-else-if="transcribedTemp" class="voice-transcribed">
          <el-icon><Microphone /></el-icon> 语音已转写
        </span>
        <span v-else class="voice-transcribed">
          <el-icon><Microphone /></el-icon> 语音
        </span>
        <div
          v-if="canToggle"
          ref="menuWrapRef"
          class="voice-menu-wrap"
          @keydown.esc.stop="closeMenu(true)"
        >
          <button
            ref="triggerRef"
            type="button"
            class="voice-menu-trigger"
            aria-label="语音消息菜单"
            aria-haspopup="menu"
            :aria-expanded="menuVisible"
            title="更多"
            @click.stop="toggleMenu"
          >
            <el-icon><MoreFilled /></el-icon>
          </button>
          <div
            v-if="menuVisible"
            class="voice-menu"
            role="menu"
            @keydown.esc.stop="closeMenu(true)"
          >
            <button
              ref="menuItemRef"
              type="button"
              class="voice-menu-item"
              role="menuitem"
              @click="toggleTranscript"
            >
              {{ transcriptVisible ? '收起文字' : '转文字' }}
            </button>
          </div>
        </div>
      </div>
      <p v-if="transcriptVisible && transcript" class="voice-transcript">{{ transcript }}</p>
    </template>
  </div>
</template>

<style scoped>
.voice-message-bubble {
  min-width: 0;
  max-width: 100%;
}

.voice-row {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.voice-row > :deep(.voice-player) {
  min-width: 0;
}

.voice-transcribed {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--app-text-secondary);
  font-size: 14px;
}

.voice-menu-trigger {
  width: 32px;
  height: 32px;
  padding: 0;
  border: none;
  border-radius: 50%;
  background: transparent;
  color: var(--app-text-muted);
  display: inline-flex;
  flex-shrink: 0;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}

.voice-menu-trigger .el-icon {
  font-size: 18px;
}

.voice-menu-trigger:hover,
.voice-menu-trigger:focus-visible,
.voice-menu-trigger[aria-expanded='true'] {
  background: var(--app-surface-hover);
  color: var(--app-text);
  outline: none;
}

.voice-menu-trigger:focus-visible {
  box-shadow: 0 0 0 2px var(--app-accent);
}

.voice-menu-wrap {
  position: relative;
  flex-shrink: 0;
}

.voice-menu {
  position: absolute;
  right: 0;
  top: calc(100% + 6px);
  z-index: 3000;
  min-width: 120px;
  padding: 4px;
  background: var(--app-surface);
  border: 1px solid var(--app-border);
  border-radius: 8px;
  box-shadow: 0 8px 24px rgba(16, 24, 40, 0.14);
}

.voice-menu-item {
  width: 100%;
  padding: 7px 12px;
  border: none;
  border-radius: var(--app-radius-sm);
  background: transparent;
  color: var(--app-text);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.voice-menu-item:hover,
.voice-menu-item:focus-visible {
  background: var(--app-accent-soft);
  color: var(--app-accent);
  outline: none;
}

/* 展开的转写是次级信息：用浅色面板与正文区分主行，并保证对比度 */
.voice-transcript {
  margin: 6px 0 0;
  padding: 8px 10px;
  border: 1px solid var(--app-border);
  border-radius: 8px;
  background: var(--app-surface-muted);
  color: var(--app-text-secondary);
  font-size: 14px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
  line-height: 1.6;
}

.voice-state {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 4px;
  color: var(--app-text-secondary);
  font-size: 14px;
}

.voice-state-failed {
  color: var(--app-danger);
}

/* 窄屏仍保持图标/时长/省略号同一行，并放大两个触控目标 */
@media (max-width: 480px) {
  .voice-menu-trigger {
    width: 36px;
    height: 36px;
  }
}
</style>
