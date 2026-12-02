<!-- 语音录制输入：清晰的三段交互——录制 / 停止 / 发送（含试听与重录）。错误转为可读提示。 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { ElMessage } from 'element-plus'
import {
  createRecorder,
  formatDuration,
  type VoiceRecorder,
} from '@/utils/audio'

const props = defineProps<{ disabled?: boolean }>()
const emit = defineEmits<{ send: [blob: Blob, mimeType: string] }>()

/** 与后端 VOICE_MAX_DURATION_SECONDS 保持一致，超时自动停止。 */
const MAX_DURATION_MS = 60_000

const recorder = ref<VoiceRecorder | null>(null)
const state = ref<'idle' | 'recording' | 'preview'>('idle')
const elapsed = ref(0)
const previewUrl = ref('')
const pendingBlob = ref<Blob | null>(null)
let timer: number | undefined

const elapsedLabel = computed(() => formatDuration(elapsed.value))

function clearTimer() {
  if (timer !== undefined) {
    window.clearInterval(timer)
    timer = undefined
  }
}

function revokePreview() {
  if (previewUrl.value) {
    URL.revokeObjectURL(previewUrl.value)
    previewUrl.value = ''
  }
}

async function start() {
  if (props.disabled) return
  if (recorder.value) return
  try {
    recorder.value = await createRecorder()
  } catch (err) {
    ElMessage.error((err as Error).message)
    return
  }
  elapsed.value = 0
  state.value = 'recording'
  timer = window.setInterval(() => {
    elapsed.value += 1000
    if (elapsed.value >= MAX_DURATION_MS) stop()
  }, 1000)
}

async function stop() {
  clearTimer()
  const rec = recorder.value
  recorder.value = null
  if (!rec) return
  try {
    const blob = await rec.stop()
    pendingBlob.value = blob
    previewUrl.value = URL.createObjectURL(blob)
    state.value = 'preview'
  } catch (err) {
    state.value = 'idle'
    ElMessage.warning((err as Error).message)
  }
}

function cancel() {
  clearTimer()
  recorder.value?.cancel()
  recorder.value = null
  revokePreview()
  pendingBlob.value = null
  state.value = 'idle'
}

function send() {
  if (!pendingBlob.value) return
  const blob = pendingBlob.value
  const mimeType = blob.type || 'audio/webm'
  // 先交给父组件上传，再清理本地预览；上传使用的是 blob 本身，不受 URL 撤销影响。
  revokePreview()
  pendingBlob.value = null
  state.value = 'idle'
  emit('send', blob, mimeType)
}

onBeforeUnmount(() => {
  clearTimer()
  recorder.value?.cancel()
  recorder.value = null
  revokePreview()
})
</script>

<template>
  <div class="voice-recorder">
    <template v-if="state === 'idle'">
      <el-tooltip content="录制语音提问" placement="top">
        <el-button
          circle
          class="mic-btn"
          :disabled="disabled"
          aria-label="录制语音"
          @click="start"
        >
          <el-icon><Microphone /></el-icon>
        </el-button>
      </el-tooltip>
    </template>

    <template v-else-if="state === 'recording'">
      <el-button circle type="danger" class="mic-btn recording" aria-label="停止录音" @click="stop">
        <el-icon><VideoPause /></el-icon>
      </el-button>
      <span class="rec-timer">{{ elapsedLabel }}</span>
      <el-button link size="small" @click="cancel">取消</el-button>
    </template>

    <template v-else>
      <div class="preview">
        <audio :src="previewUrl" controls preload="metadata" class="preview-audio" />
        <el-button size="small" @click="start" :disabled="disabled">重新录制</el-button>
        <el-button type="primary" size="small" @click="send">发送</el-button>
        <el-button link size="small" @click="cancel">取消</el-button>
      </div>
    </template>
  </div>
</template>

<style scoped>
.voice-recorder {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.mic-btn {
  flex-shrink: 0;
  width: 36px;
  height: 36px;
  background: var(--app-surface);
  border: 1px solid var(--app-border);
  color: var(--app-text-secondary);
}

.mic-btn:hover,
.mic-btn:focus {
  color: var(--app-accent);
  border-color: var(--app-accent-soft-strong);
  background: var(--app-accent-soft);
}

.mic-btn.recording {
  animation: pulse 1.2s ease-in-out infinite;
}

@keyframes pulse {
  0%,
  100% {
    box-shadow: 0 0 0 0 rgba(196, 61, 61, 0.4);
  }
  50% {
    box-shadow: 0 0 0 6px rgba(196, 61, 61, 0);
  }
}

.rec-timer {
  font-variant-numeric: tabular-nums;
  color: var(--app-danger);
  font-size: 13px;
}

.preview {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.preview-audio {
  height: 32px;
}
</style>
