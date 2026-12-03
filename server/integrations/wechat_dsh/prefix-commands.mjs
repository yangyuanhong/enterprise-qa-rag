/**
 * Authorized-private explicit prefix commands.
 *
 * Ordinary text must not be interpreted as a KB, image or preference request.
 * These commands are intentionally prefix-only so the chat path never needs a
 * model classifier or a keyword candidate gate.  The image prefixes require an
 * explicit colon/comma; a whitespace-only form stays ordinary chat.
 */
import {parsePreferenceCommand} from './preferences.mjs';

export const MAX_IMAGE_PROMPT_CHARS = 1000;

export const PREFIX_USAGE_REPLY = [
  '本机命令格式：',
  '查知识库：<问题>',
  '保存个人信息：<名字… / 回复语言… / 回复格式…>',
  '查看个人信息',
  '忘记个人信息：<名字 / 回复语言 / 回复格式>',
  '生图：<描述>',
  '图生图：任务 <任务编号>，<描述>',
  '生图结果：<任务编号>',
].join('\n');

const FIELD_KEYS = Object.freeze({
  名字: 'name',
  姓名: 'name',
  回复语言: 'reply_language',
  语言: 'reply_language',
  回复格式: 'reply_format',
  格式: 'reply_format',
});

const IMAGE_PROMPT_RE = /^生图\s*[:：,，]\s*([\s\S]*)$/u;
const IMAGE_TO_IMAGE_RE = /^图生图\s*(?:[:：,，、]\s*)?(?:任务\s*)?([1-9][0-9]{0,9})\s*[,，、:：]\s*([\s\S]*)$/u;
const IMAGE_TO_IMAGE_PREFIX_RE = /^图生图(?:\s|[:：,，、]|$)/u;
const IMAGE_RESULT_RE = /^生图结果\s*[:：,，]\s*([0-9]{1,10})\s*$/u;
const IMAGE_RESULT_RECOGNIZED_RE = /^生图结果\s*[:：,，][\s\S]*$/u;

function separatorBody(value, prefix) {
  const match = new RegExp(`^${prefix}(?:\\s*[:：,，、]\\s*|\\s+)([\\s\\S]*)$`, 'u')
    .exec(value);
  return match ? match[1].trim() : null;
}

function savePreference(payload) {
  const candidates = [payload, `记住${payload}`];
  for (const candidate of candidates) {
    const command = parsePreferenceCommand(candidate);
    if (command?.action === 'remember'
        && ['name', 'reply_language', 'reply_format'].includes(command.key)
        && command.value) {
      return {key: command.key, value: command.value};
    }
  }
  return null;
}

function forgetKey(payload) {
  const value = String(payload || '')
    .trim()
    .replace(/^我的\s*/u, '')
    .replace(/[。！!？?]+$/u, '')
    .trim();
  return FIELD_KEYS[value] || null;
}

function imageStatusCommand(value) {
  if (value === '生图结果') {
    return {kind: 'usage', reason: 'image_result_empty'};
  }
  const match = IMAGE_RESULT_RE.exec(value);
  if (match) {
    const taskId = Number(match[1]);
    if (Number.isSafeInteger(taskId) && taskId >= 1 && taskId <= 2147483647) {
      return {kind: 'image-status', taskId};
    }
    return {kind: 'usage', reason: 'image_result_invalid'};
  }
  if (IMAGE_RESULT_RECOGNIZED_RE.test(value)) {
    return {kind: 'usage', reason: 'image_result_invalid'};
  }
  return null;
}

/**
 * @returns {null | {kind: 'kb', query: string}
 *   | {kind: 'image', prompt: string}
 *   | {kind: 'image-to-image', referenceTaskId: number, prompt: string}
 *   | {kind: 'image-status', taskId: number}
 *   | {kind: 'preference-save', preference: {key,value}}
 *   | {kind: 'preference-view'}
 *   | {kind: 'preference-forget', key: string}
 *   | {kind: 'usage', reason: string}}
 */
export function parsePrivatePrefixCommand(text) {
  const value = String(text || '').trim();
  if (!value) return null;

  if (/^查看个人信息\s*[。！!？?]*$/u.test(value)) {
    return {kind: 'preference-view'};
  }
  if (value.startsWith('查看个人信息')) {
    return {kind: 'usage', reason: 'view_extra'};
  }

  // Image result must be checked before the image prompt prefix: "生图结果：12"
  // does not match the "生图" prompt regex, but keeping this order is explicit.
  if (value.startsWith('生图结果')) {
    const result = imageStatusCommand(value);
    if (result) return result;
    // "生图结果很好" / "生图结果 12" are ordinary text, not a command.
    return null;
  }

  if (value === '生图') return {kind: 'usage', reason: 'image_empty'};
  const image = IMAGE_PROMPT_RE.exec(value);
  if (image) {
    const prompt = image[1].trim();
    if (!prompt) return {kind: 'usage', reason: 'image_empty'};
    if (prompt.length > MAX_IMAGE_PROMPT_CHARS) {
      return {kind: 'usage', reason: 'image_too_long'};
    }
    return {kind: 'image', prompt};
  }

  if (IMAGE_TO_IMAGE_PREFIX_RE.test(value)) {
    const match = IMAGE_TO_IMAGE_RE.exec(value);
    if (!match) {
      return {kind: 'usage', reason: 'image_to_image_invalid'};
    }
    const referenceTaskId = Number(match[1]);
    const prompt = match[2].trim();
    if (!Number.isSafeInteger(referenceTaskId)
        || referenceTaskId < 1 || referenceTaskId > 2147483647
        || !prompt) {
      return {kind: 'usage', reason: 'image_to_image_invalid'};
    }
    if (prompt.length > MAX_IMAGE_PROMPT_CHARS) {
      return {kind: 'usage', reason: 'image_to_image_too_long'};
    }
    return {kind: 'image-to-image', referenceTaskId, prompt};
  }

  if (value.startsWith('查知识库')) {
    const body = separatorBody(value, '查知识库');
    if (body === null || !body) return {kind: 'usage', reason: 'kb_empty'};
    return {kind: 'kb', query: body};
  }

  if (value.startsWith('保存个人信息')) {
    const body = separatorBody(value, '保存个人信息');
    if (body === null || !body) return {kind: 'usage', reason: 'save_empty'};
    const preference = savePreference(body);
    return preference
      ? {kind: 'preference-save', preference}
      : {kind: 'usage', reason: 'save_unsupported'};
  }

  if (value.startsWith('忘记个人信息')) {
    const body = separatorBody(value, '忘记个人信息');
    if (body === null || !body) return {kind: 'usage', reason: 'forget_empty'};
    const key = forgetKey(body);
    return key
      ? {kind: 'preference-forget', key}
      : {kind: 'usage', reason: 'forget_unsupported'};
  }

  return null;
}
