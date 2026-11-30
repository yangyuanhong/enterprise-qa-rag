import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  formatDuration,
  isVoiceMessage,
  mimeToExtension,
  pickRecorderMimeType,
} from '../src/utils/voiceFormat.ts'

test('formatDuration renders m:ss with zero-padded seconds', () => {
  assert.equal(formatDuration(0), '0:00')
  assert.equal(formatDuration(999), '0:01')
  assert.equal(formatDuration(65000), '1:05')
  assert.equal(formatDuration(120000), '2:00')
  assert.equal(formatDuration(600000), '10:00')
})

test('formatDuration guards invalid inputs', () => {
  assert.equal(formatDuration(NaN), '0:00')
  assert.equal(formatDuration(-1), '0:00')
  assert.equal(formatDuration(Infinity), '0:00')
})

test('isVoiceMessage only accepts a non-empty url', () => {
  assert.equal(isVoiceMessage({ url: '/api/voice/audio/1', mime: 'audio/wav', duration_ms: 0 }), true)
  assert.equal(isVoiceMessage({ url: '', mime: 'audio/wav', duration_ms: 0 }), false)
  assert.equal(isVoiceMessage(null), false)
  assert.equal(isVoiceMessage(undefined), false)
})

test('mimeToExtension maps browser formats to backend extensions', () => {
  assert.equal(mimeToExtension('audio/webm;codecs=opus'), 'webm')
  assert.equal(mimeToExtension('audio/webm'), 'webm')
  assert.equal(mimeToExtension('audio/ogg;codecs=opus'), 'ogg')
  assert.equal(mimeToExtension('audio/mp4'), 'mp4')
  assert.equal(mimeToExtension('audio/mpeg'), 'mp4')
  assert.equal(mimeToExtension(''), 'webm')
})

test('pickRecorderMimeType is safe when MediaRecorder is unavailable', () => {
  // Node 无 MediaRecorder 全局对象，应安全返回空串而不是抛错。
  assert.equal(pickRecorderMimeType(), '')
})
