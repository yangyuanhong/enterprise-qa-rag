<!-- 可播放语音气泡：登录态拉取 Blob 后播放，带进度与时长；风格沿用 Element Plus 蓝色系，独立于微信语音样式 -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import { ElMessage } from 'element-plus'
import type { VoiceAudio } from '@/api/types'
import { fetchAudioBlobUrl, formatDuration } from '@/utils/audio'

const props = defineProps<{
  messageId: number
  audio: VoiceAudio
  /** primary：浅色气泡内用蓝色系；light：用户蓝色气泡内用白色系 */
  tone?: 'primary' | 'light'
  /** 助手语音可选开启拖动进度；默认关闭，用户气泡保持紧凑样式 */
  seekable?: boolean
  /** 用户语音气泡的紧凑形态：只保留播放图标与时长，不显示轨道和“语音”提示 */
  compact?: boolean
}>()

const audioEl = ref<HTMLAudioElement>()
const blobUrl = ref('')
const playing = ref(false)
const loading = ref(false)
const error = ref('')
const current = ref(0)
const duration = ref(props.audio.duration_ms || 0)
/** 音频元数据尚未就绪时的目标秒数，在 loadedmetadata 后补一次 seek */
const pendingSeek = ref<number | null>(null)

const progress = computed(() =>
  duration.value > 0 ? Math.min(100, (current.value / duration.value) * 100) : 0,
)
const durationLabel = computed(() => formatDuration(duration.value))
const currentLabel = computed(() => formatDuration(Math.round(current.value * 1000)))
const durationSeconds = computed(() => (duration.value > 0 ? duration.value / 1000 : 0))
const seekEnabled = computed(() => props.seekable === true && duration.value > 0)

let loadTask: Promise<void> | null = null

function load(): Promise<void> {
  if (blobUrl.value) return Promise.resolve()
  if (loadTask) return loadTask
  loadTask = (async () => {
    loading.value = true
    error.value = ''
    try {
      blobUrl.value = await fetchAudioBlobUrl(props.messageId)
      await nextTick()
    } catch (err) {
      error.value = (err as Error).message
    } finally {
      loading.value = false
      loadTask = null
    }
  })()
  return loadTask
}

async function toggle() {
  if (error.value) {
    ElMessage.error(error.value)
    return
  }
  if (!blobUrl.value) {
    await load()
    if (!blobUrl.value) return
  }
  const el = audioEl.value
  if (!el) return
  if (el.paused) {
    try {
      await el.play()
    } catch {
      ElMessage.warning('播放失败，请重试')
    }
  } else {
    el.pause()
  }
}

function clampSeconds(value: number): number {
  const max = duration.value > 0 ? duration.value / 1000 : value
  return Math.min(Math.max(value, 0), max)
}

/** 把 range 目标秒数同步到 audio.currentTime；元数据未就绪时留给 loadedmetadata。 */
function seekTo(seconds: number): void {
  const target = clampSeconds(seconds)
  current.value = target
  const el = audioEl.value
  if (!el || el.readyState < 1) {
    pendingSeek.value = target
    return
  }
  try {
    el.currentTime = Math.min(target, el.duration > 0 ? el.duration : target)
    current.value = el.currentTime
  } catch {
    pendingSeek.value = target
  }
}

async function onSeek(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  if (!input) return
  const value = Number(input.value)
  if (!Number.isFinite(value)) return
  const target = clampSeconds(value)
  current.value = target
  if (!blobUrl.value) {
    pendingSeek.value = target
    await load()
    if (!blobUrl.value) return
  }
  if (!audioEl.value) await nextTick()
  // 暂停时只移动位置，不自动播放；播放中修改 currentTime 会继续播放。
  seekTo(target)
}

function onTimeUpdate() {
  current.value = audioEl.value?.currentTime ?? 0
}

function onLoadedMetadata() {
  const el = audioEl.value
  if (el && Number.isFinite(el.duration) && el.duration > 0) {
    duration.value = Math.round(el.duration * 1000)
  }
  if (!el) return
  if (pendingSeek.value !== null) {
    const target = pendingSeek.value
    pendingSeek.value = null
    try {
      el.currentTime = Math.min(target, el.duration > 0 ? el.duration : target)
      current.value = el.currentTime
    } catch {
      current.value = target
    }
  } else {
    current.value = el.currentTime
  }
}

function onEnded() {
  playing.value = false
  current.value = 0
  const el = audioEl.value
  if (el) {
    try {
      el.currentTime = 0
    } catch {
      /* ignore */
    }
  }
}

onBeforeUnmount(() => {
  if (blobUrl.value) URL.revokeObjectURL(blobUrl.value)
  audioEl.value?.pause()
})
</script>

<template>
  <div
    class="voice-player"
    :class="[`tone-${props.tone ?? 'primary'}`, { compact: props.compact }]"
  >
    <el-button
      circle
      size="small"
      class="play-btn"
      :loading="loading"
      :aria-label="playing ? '暂停' : '播放语音'"
      @click="toggle"
    >
      <el-icon v-if="!loading"><VideoPlay v-if="!playing" /><VideoPause v-else /></el-icon>
    </el-button>
    <div class="voice-body">
      <div v-if="props.seekable" class="voice-seek-wrap">
        <div class="voice-track" aria-hidden="true">
          <div class="voice-bar" :class="{ playing }" :style="{ width: `${progress}%` }" />
        </div>
        <input
          class="voice-seek"
          type="range"
          min="0"
          :max="durationSeconds"
          step="0.1"
          :value="current"
          :disabled="!seekEnabled"
          aria-label="语音播放进度"
          :aria-valuetext="`${currentLabel} / ${durationLabel}`"
          @input="onSeek"
        />
      </div>
      <div v-else class="voice-track">
        <div class="voice-bar" :class="{ playing }" :style="{ width: `${progress}%` }" />
      </div>
      <div class="voice-meta">
        <span class="voice-duration">
          <template v-if="props.seekable">{{ currentLabel }} / {{ durationLabel }}</template>
          <template v-else>{{ playing ? currentLabel : durationLabel }}</template>
        </span>
        <span v-if="error" class="voice-error">{{ error }}</span>
        <span v-else class="voice-hint">语音</span>
      </div>
    </div>
    <audio
      v-if="blobUrl"
      ref="audioEl"
      :src="blobUrl"
      preload="metadata"
      @play="playing = true"
      @pause="playing = false"
      @ended="onEnded"
      @timeupdate="onTimeUpdate"
      @loadedmetadata="onLoadedMetadata"
    />
  </div>
</template>

<style scoped>
.voice-player {
  display: flex;
  align-items: center;
  gap: 10px;
}

.play-btn {
  flex-shrink: 0;
  background: var(--app-accent);
  border-color: var(--app-accent);
  color: #fff;
}

.play-btn:hover,
.play-btn:focus {
  background: var(--app-accent-hover);
  border-color: var(--app-accent-hover);
  color: #fff;
}

.voice-body {
  flex: 1;
  min-width: 120px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.voice-track {
  height: 4px;
  border-radius: 2px;
  background: var(--app-border);
  overflow: hidden;
}

.voice-bar {
  height: 100%;
  border-radius: 2px;
  background: var(--app-accent);
  transition: width 0.15s linear;
}

.voice-bar.playing {
  background: var(--app-accent-hover);
}

/* 助手语音拖动进度：底层保留原进度条，上层是原生 range，复用键盘/读屏语义 */
.voice-seek-wrap {
  position: relative;
  display: flex;
  align-items: center;
  min-height: 18px;
}

.voice-seek-wrap .voice-track {
  position: absolute;
  left: 0;
  right: 0;
  top: 50%;
  width: 100%;
  transform: translateY(-50%);
  pointer-events: none;
}

.voice-seek {
  position: relative;
  z-index: 1;
  width: 100%;
  height: 18px;
  margin: 0;
  padding: 0;
  background: transparent;
  appearance: none;
  -webkit-appearance: none;
  cursor: pointer;
}

.voice-seek:disabled {
  cursor: default;
}

.voice-seek:focus {
  outline: none;
}

.voice-seek:focus-visible {
  border-radius: 4px;
  outline: 2px solid rgba(36, 91, 214, 0.55);
  outline-offset: 2px;
}

.voice-seek::-webkit-slider-runnable-track {
  height: 4px;
  background: transparent;
}

.voice-seek::-webkit-slider-thumb {
  -webkit-appearance: none;
  width: 12px;
  height: 12px;
  margin-top: -4px;
  border: 2px solid #fff;
  border-radius: 50%;
  background: var(--app-accent);
  box-shadow: 0 0 0 1px var(--app-accent);
}

.voice-seek::-moz-range-track {
  height: 4px;
  background: transparent;
}

.voice-seek::-moz-range-thumb {
  width: 12px;
  height: 12px;
  border: 2px solid #fff;
  border-radius: 50%;
  background: var(--app-accent);
  box-shadow: 0 0 0 1px var(--app-accent);
}

.voice-seek:disabled::-webkit-slider-thumb {
  background: var(--app-text-faint);
  box-shadow: none;
}

.voice-seek:disabled::-moz-range-thumb {
  background: var(--app-text-faint);
  box-shadow: none;
}

/* 用户语音气泡是浅色底：播放器保持蓝色强调 + 中性文字 */
.tone-light .play-btn {
  background: var(--app-accent);
  border-color: var(--app-accent);
  color: #fff;
}

.tone-light .play-btn:hover,
.tone-light .play-btn:focus {
  background: var(--app-accent-hover);
  border-color: var(--app-accent-hover);
  color: #fff;
}

.tone-light .voice-track {
  background: var(--app-accent-soft-strong);
}

.tone-light .voice-bar {
  background: var(--app-accent);
}

.tone-light .voice-bar.playing {
  background: var(--app-accent-hover);
}

.tone-light .voice-meta {
  color: var(--app-text-muted);
}

.tone-light .voice-error {
  color: var(--app-danger);
}

.voice-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--app-text-muted);
}

.voice-duration {
  font-variant-numeric: tabular-nums;
}

.voice-hint {
  display: inline-flex;
  align-items: center;
  gap: 3px;
}

.voice-error {
  color: var(--app-danger);
}

/* 用户语音气泡的紧凑形态：只保留播放图标与时长，不显示轨道和“语音”提示 */
.voice-player.compact {
  gap: 6px;
}

.voice-player.compact .play-btn {
  width: 32px;
  height: 32px;
  padding: 0;
  border: none;
  background: transparent;
  color: var(--app-accent);
}

.voice-player.compact .play-btn:hover,
.voice-player.compact .play-btn:focus {
  background: var(--app-accent-soft);
  border-color: transparent;
  color: var(--app-accent-hover);
}

.voice-player.compact .play-btn:focus-visible {
  outline: 2px solid var(--app-accent);
  outline-offset: 2px;
}

.voice-player.compact .play-btn .el-icon {
  font-size: 18px;
}

.voice-player.compact .voice-body {
  flex: 0 0 auto;
  min-width: 0;
  gap: 0;
}

.voice-player.compact .voice-track {
  display: none;
}

.voice-player.compact .voice-meta {
  gap: 0;
  color: var(--app-text-secondary);
  font-size: 14px;
  line-height: 1.4;
}

.voice-player.compact .voice-hint {
  display: none;
}

@media (max-width: 480px) {
  .voice-player.compact .play-btn {
    width: 36px;
    height: 36px;
  }
}
</style>
