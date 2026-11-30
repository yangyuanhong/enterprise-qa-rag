/**
 * T21 语音消息前端工具：录音、播放与纯函数。
 *
 * 录音使用 getUserMedia + MediaRecorder，错误映射为可读中文提示；
 * 播放不直接给 <audio> 挂后端地址（<audio> 无法带 Authorization 头），
 * 而是用登录态把语音拉成 Blob，再生成 object URL。
 */
import { voiceApi } from '@/api'
import { handleUnauthorized, TOKEN_KEY } from '@/api/request'
import { pickRecorderMimeType } from './voiceFormat'

export { formatDuration, isVoiceMessage, mimeToExtension, pickRecorderMimeType } from './voiceFormat'

function describeGetUserMediaError(err: unknown): Error {
  const name = err instanceof DOMException ? err.name : ''
  switch (name) {
    case 'NotAllowedError':
      return new Error('麦克风权限被拒绝，请在浏览器地址栏允许使用麦克风')
    case 'NotFoundError':
      return new Error('未检测到麦克风设备，请确认设备已连接')
    case 'NotReadableError':
      return new Error('麦克风被其他程序占用或不可用')
    case 'SecurityError':
      return new Error('当前页面不是安全上下文（需要 HTTPS 或 localhost）')
    case 'AbortError':
      return new Error('获取麦克风被中止，请重试')
    default:
      return new Error('无法访问麦克风，请检查权限和设备')
  }
}

/** 录音器：封装 getUserMedia + MediaRecorder 的生命周期，供组件调用。 */
export class VoiceRecorder {
  readonly mimeType: string

  private mediaRecorder: MediaRecorder | null = null
  private stream: MediaStream | null = null
  private chunks: Blob[] = []
  private stopResolve: ((blob: Blob) => void) | null = null
  private stopReject: ((err: Error) => void) | null = null

  constructor(mimeType: string) {
    this.mimeType = mimeType
  }

  /** 开始录音；任何失败都抛出可读错误并释放设备。 */
  async start(): Promise<void> {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error('当前浏览器不支持录音（缺少 getUserMedia）')
    }
    let stream: MediaStream
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true })
    } catch (err) {
      throw describeGetUserMediaError(err)
    }
    this.stream = stream
    if (typeof MediaRecorder === 'undefined') {
      this.release()
      throw new Error('当前浏览器不支持录音（缺少 MediaRecorder）')
    }
    const recorder = this.mimeType
      ? new MediaRecorder(stream, { mimeType: this.mimeType })
      : new MediaRecorder(stream)
    this.chunks = []
    recorder.ondataavailable = (event) => {
      if (event.data && event.data.size > 0) this.chunks.push(event.data)
    }
    recorder.onstop = () => {
      const blob = new Blob(this.chunks, {
        type: this.mimeType || recorder.mimeType || 'audio/webm',
      })
      this.release()
      this.mediaRecorder = null
      if (this.stopResolve) {
        this.stopResolve(blob)
        this.stopResolve = null
        this.stopReject = null
      }
    }
    recorder.onerror = () => {
      this.release()
      this.mediaRecorder = null
      if (this.stopReject) {
        this.stopReject(new Error('录音失败，请重试'))
        this.stopResolve = null
        this.stopReject = null
      }
    }
    recorder.start()
    this.mediaRecorder = recorder
  }

  /** 停止录音，返回 Blob；没有录到内容时 reject。 */
  stop(): Promise<Blob> {
    return new Promise((resolve, reject) => {
      const recorder = this.mediaRecorder
      if (!recorder || recorder.state === 'inactive') {
        this.release()
        this.mediaRecorder = null
        if (this.chunks.length === 0) {
          reject(new Error('没有录到内容'))
          return
        }
        resolve(new Blob(this.chunks, { type: this.mimeType || 'audio/webm' }))
        return
      }
      this.stopResolve = resolve
      this.stopReject = reject
      try {
        recorder.stop()
      } catch {
        this.stopResolve = null
        this.stopReject = null
        reject(new Error('停止录音失败，请重试'))
      }
    })
  }

  /** 取消录音，丢弃已录内容并释放设备。 */
  cancel(): void {
    const recorder = this.mediaRecorder
    this.mediaRecorder = null
    this.chunks = []
    this.stopResolve = null
    this.stopReject = null
    try {
      if (recorder && recorder.state !== 'inactive') recorder.stop()
    } catch {
      /* ignore */
    }
    this.release()
  }

  private release(): void {
    if (this.stream) {
      this.stream.getTracks().forEach((track) => track.stop())
      this.stream = null
    }
  }
}

/** 创建并启动一个录音器；失败抛可读错误。 */
export async function createRecorder(): Promise<VoiceRecorder> {
  const recorder = new VoiceRecorder(pickRecorderMimeType())
  await recorder.start()
  return recorder
}

/** 用登录态把语音拉成 Blob URL 供 <audio> 播放。 */
export async function fetchAudioBlobUrl(messageId: number): Promise<string> {
  const response = await fetch(`/api${voiceApi.audioUrl(messageId)}`, {
    headers: { Authorization: `Bearer ${localStorage.getItem(TOKEN_KEY) ?? ''}` },
  })
  if (response.status === 401) {
    handleUnauthorized()
    throw new Error('登录已过期')
  }
  if (!response.ok) {
    throw new Error('语音文件不存在或已删除')
  }
  const blob = await response.blob()
  return URL.createObjectURL(blob)
}
