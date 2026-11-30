/**
 * T21 语音消息纯函数（无浏览器/网络依赖，可被 Node 单元测试直接导入）。
 * 时长格式化、语音判定、MIME→扩展名映射与 MediaRecorder 编码选择。
 */
import type { VoiceAudio } from '@/api/types'

/** 把毫秒时长格式化成 m:ss；非法值回退为 0:00 */
export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return '0:00'
  const total = Math.round(ms / 1000)
  const minutes = Math.floor(total / 60)
  const seconds = total % 60
  return `${minutes}:${String(seconds).padStart(2, '0')}`
}

/** 消息是否带有可播放语音 */
export function isVoiceMessage(audio?: VoiceAudio | null): boolean {
  return Boolean(audio && typeof audio.url === 'string' && audio.url.length > 0)
}

/** 根据 MediaRecorder MIME 推断后端接受的扩展名（按容器优先，避免把 webm 里的 opus 当成 ogg） */
export function mimeToExtension(mimeType: string): string {
  const mime = (mimeType || '').toLowerCase()
  if (mime.includes('ogg')) return 'ogg'
  if (mime.includes('webm')) return 'webm'
  if (mime.includes('mp4') || mime.includes('mpeg') || mime.includes('aac') || mime.includes('m4a')) {
    return 'mp4'
  }
  return 'webm'
}

/** 挑选浏览器支持的 MediaRecorder MIME；都不支持时返回空串（用浏览器默认） */
export function pickRecorderMimeType(): string {
  if (typeof MediaRecorder === 'undefined') return ''
  const candidates = [
    'audio/webm;codecs=opus',
    'audio/webm',
    'audio/ogg;codecs=opus',
    'audio/mp4',
  ]
  for (const candidate of candidates) {
    try {
      if (MediaRecorder.isTypeSupported(candidate)) return candidate
    } catch {
      /* 某些旧实现会抛异常，忽略继续尝试下一个 */
    }
  }
  return ''
}
