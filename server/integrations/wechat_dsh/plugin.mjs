/**
 * Private-only WeChatAgent DSH plugin for EnterpriseQABase.
 *
 * The plugin runs as trusted local DSH host code, not as a WeChatAgent API v2
 * ZIP plugin.  That distinction is intentional: an API v2 plugin's ``ctx.fetch``
 * refuses loopback targets and custom headers, while this plugin must call the
 * project-owned Flask service on 127.0.0.1:5000 with a Bearer token.
 *
 * Local text is returned through a synthetic ``llm/stream`` only for the
 * approved-private explicit prefixes (KB lookup, save/view/forget personal
 * preferences).  Ordinary text without a prefix never invokes the KB API,
 * memory API, classifier or an automatic personal lookup; it proceeds normally
 * through the existing safe-history/upstream chat path.
 */

import {createHash, randomUUID} from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

import {createKbClient} from './kb-client.mjs';
import {LocalChatMarker} from './local-history.mjs';
import {
  containsLocalReplyMarker,
  extractDirectUserText,
  filterEvidence,
  fixedReply,
  hasReliableEvidence,
  hasTrustedVoiceOffer,
  IMAGE_LOCAL_MARKER,
  normalizeChatKey,
  renderLocalReply,
  toRespond,
  toRespondVoice,
  FINAL_OUTPUT_HINT,
  SOCIAL_VOICE_NOTICE,
} from './policy.mjs';
import {
  PREFERENCE_IDENTITY_REPLY,
  PREFERENCE_INVALID_REPLY,
  PREFERENCE_PERMISSION_REPLY,
  PREFERENCE_UNAVAILABLE_REPLY,
  renderPreferenceForget,
  renderPreferenceList,
  renderPreferenceRemember,
} from './preferences.mjs';
import {PREFIX_USAGE_REPLY, parsePrivatePrefixCommand} from './prefix-commands.mjs';
import {WeChatAgentState} from './state.mjs';

export const name = 'wechat-kb-local-bridge';
export const inject = [];

const DEFAULT_BASE_URL = 'http://127.0.0.1:5000';
const DEFAULT_TOKEN_ENV = 'KB_INTEGRATION_TOKEN';
const DEFAULT_TIMEOUT_MS = 6000;
const DEFAULT_IMAGE_TIMEOUT_MS = 20000;
const DEFAULT_IMAGE_STATUS_TIMEOUT_MS = 20000;
const DEFAULT_SEARCH_LIMIT = 6;
// The social bridge's final-output parser keeps at most 1200 characters by
// default; 1100 leaves room for the `RESPOND: ` envelope without truncation.
const DEFAULT_MAX_REPLY_CHARS = 1100;
const DEFAULT_MARKER_FILE = fileURLToPath(
  new URL('../../../runtime/wechat-kb/local-chats.json', import.meta.url),
);
const SAFE_HISTORY_REPLY =
  '本机会话中还保留着上一次本地知识库查询，已阻止它进入在线模型。为避免泄露原文，' +
  '本次没有交给线上模型处理；继续发送普通消息即可，无需清空会话。';
const SAFE_AUXILIARY_REPLY =
  '（本机安全策略已省略可能包含本地知识库原文的历史内容。）';
const SAFE_RECONSTRUCT_FAILED_REPLY =
  '本机安全模式暂时无法完成本次回复，请稍后再试。';
const SAFE_RECONSTRUCT = Symbol('wechatKbSafeReconstruct');
const SAFE_WINDOW_TEXT =
  'WeChatAgent 本轮聊天资料已按本机隐私策略清理；仅使用系统人格与当前消息。';
const SAFE_IMAGE_PROMPT =
  '请直接处理当前图片。若图片没有可识别的文字或无法处理，请用一句简短中文说明，' +
  '不要输出内部推理或历史内容。';
const SAFE_IMAGE_REPAIR_PROMPT =
  '本机格式校正：只输出 RESPOND: 正文 或 SILENT。请直接处理当前图片；' +
  '若图片没有可识别的文字或无法处理，请用一句简短中文说明。';
const SAFE_IMAGE_UNAVAILABLE_REPLY =
  '已收到图片。本机暂时无法读取图片内容；请补充文字说明后再试。';
const CONTAMINATED_TEXT_RE =
  /根据本地知识库检索到的原文|本地知识库检索到的原文|仅在本机处理，未发送到线上模型|本机会话中还保留着上一次本地知识库查询|本机安全策略已省略|本机生图任务|wechatKbScrub/i;

function isContaminatedText(value) {
  const text = String(value || '');
  return Boolean(text && (containsLocalReplyMarker(text) || CONTAMINATED_TEXT_RE.test(text)));
}

/** Take only the bridge-authored fixed persona/rules prefix, never its history. */
function safeWindowPrefix(message) {
  const meta = message?.source?.socialInputWindow;
  const text = messageText(message);
  const chars = Number(meta?.prefixChars);
  if (meta?.prefixPlacement === 'native-system') return '';
  if (!Number.isSafeInteger(chars) || chars <= 0 || chars > text.length) return '';
  const prefix = text.slice(0, chars).trim();
  return prefix.startsWith('WeChatAgent 当前人格与规则：') && !isContaminatedText(prefix)
    ? prefix : '';
}

/** Find the verified current direct user message, not a window/seed/repair/aux. */
function currentImageRequest(message, {includeText = true, repair = false} = {}) {
  if (!message || message.role !== 'user') return {eligible: false};
  const source = message.source || {};
  if (source.kind !== 'wechat-social-bridge') return {eligible: false};
  const blocks = Array.isArray(message.content) ? message.content : [];
  const images = blocks.filter(block =>
    block && (block.type === 'image' || block.type === 'image_url'));
  if (!images.length) return {eligible: false};
  if (blocks.some(block => block && (block.type === 'file' || block.type === 'audio'))) {
    return {eligible: false};
  }
  let text = '';
  if (includeText) {
    const textOnly = { ...message, content: blocks.filter(block =>
      block && block.type === 'text') };
    const extracted = extractDirectUserText(textOnly);
    text = extracted.eligible ? extracted.text : '';
    if (isContaminatedText(text)) text = '';
  }
  const safeSource = {};
  for (const key of [
    'kind', 'form', 'socialBatchId', 'socialImageIds', 'socialArchiveRowIds',
    'socialPromptPolicy', 'socialWindowReplyDedup',
  ]) {
    if (source[key] !== undefined) safeSource[key] = source[key];
  }
  return {
    eligible: true,
    text,
    voice: false,
    hasImage: true,
    repair,
    blocks: images.map(block => ({...block})),
    source: safeSource,
  };
}

function findCurrentRepairImage(messages) {
  for (let index = (messages?.length ?? 0) - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message?.role !== 'user') continue;
    if (message.source?.kind !== 'wechat-social-bridge') continue;
    if (!message.source?.socialFormatRepair) return null;
    return currentImageRequest(message, {includeText: false, repair: true});
  }
  return null;
}

function findCurrentDirect(messages) {
  const repair = findCurrentRepairImage(messages);
  if (repair) {
    return repair.eligible
      ? repair
      : {text: '', voice: false, hasImage: false, blocks: null, source: null};
  }
  for (let index = (messages?.length ?? 0) - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message?.role !== 'user') continue;
    const source = message.source || {};
    // Runtime snapshots can trail the user message; ignore them, but never
    // scan past the latest bridge user message into older turns.
    if (source.kind !== 'wechat-social-bridge') continue;
    if (source.socialBootstrap || source.socialDisplayOnly || source.socialMemorySeed
        || source.socialSearch || source.socialInputWindow || source.socialWindowTail
        || source.socialInstructionSlot || source.socialFormatRepair
        || source.wechatKbScrub || source.wechatKbLocal) {
      return {text: '', voice: false, hasImage: false, blocks: null, source: null};
    }
    const image = currentImageRequest(message);
    if (image.eligible) return image;
    const extracted = extractDirectUserText(message);
    return {
      text: extracted.eligible ? extracted.text : '',
      voice: extracted.eligible && hasTrustedVoiceOffer(message),
      hasImage: false,
      blocks: null,
      source: null,
    };
  }
  return {text: '', voice: false, hasImage: false, blocks: null, source: null};
}

function safeWindowMessage(windowMessage) {
  const source = windowMessage?.source || {};
  const meta = source.socialInputWindow && typeof source.socialInputWindow === 'object'
    ? source.socialInputWindow : {};
  const prefix = safeWindowPrefix(windowMessage);
  return {
    role: 'user',
    content: [{type: 'text', text: prefix || SAFE_WINDOW_TEXT}],
    source: {
      kind: source.kind || 'wechat-social-bridge',
      form: source.form || 'relay',
      socialInputWindow: {
        ...meta,
        mode: meta.mode || 'request-window',
        layout: meta.layout || 'combined-v1',
        // The sanitized shell deliberately validates as a user-window prefix;
        // the trusted native persona remains in the preserved system messages.
        prefixPlacement: 'window-user',
        prefixChars: (prefix || SAFE_WINDOW_TEXT).length,
      },
    },
  };
}

function buildSafeRequest(options, current, windowMessage, voiceCapable = false) {
  const messages = Array.isArray(options.messages) ? options.messages : [];
  const systems = messages.filter(message => message?.role === 'system'
    && !message.source?.socialDisplayOnly && !message.source?.socialMemorySeed
    && !isContaminatedText(messageText(message)));
  const outputHint = voiceCapable
    ? `${SOCIAL_VOICE_NOTICE}\n本机发送要求：需要沉默时仅输出 SILENT。`
    : FINAL_OUTPUT_HINT;
  const currentText = String(current?.text || '');
  const currentBlocks = Array.isArray(current?.blocks) ? current.blocks : [];
  const prompt = currentText
    || (current?.repair ? SAFE_IMAGE_REPAIR_PROMPT
      : (current?.hasImage ? SAFE_IMAGE_PROMPT : ''));
  const content = [{
    type: 'text',
    text: prompt ? `${prompt}\n${outputHint}` : outputHint,
  }, ...currentBlocks];
  const safeSource = {
    kind: 'wechat-social-bridge',
    form: 'relay',
    ...(current?.source && typeof current.source === 'object' ? current.source : {}),
  };
  const safeOptions = {
    ...options,
    messages: [...systems, safeWindowMessage(windowMessage), {
      role: 'user',
      content,
      source: safeSource,
    }],
    tools: [],
    toolHistory: undefined,
    [SAFE_RECONSTRUCT]: true,
  };
  if (typeof options.system === 'string' && isContaminatedText(options.system)) {
    safeOptions.system = undefined;
  }
  return safeOptions;
}

function safeReconstructedStream(llm, safeOptions, logFn) {
  return (async function* safeStream() {
    let started = false;
    try {
      for await (const chunk of llm.stream(safeOptions)) {
        started = true;
        yield chunk;
      }
    } catch (error) {
      logFn('warn', 'safe history reconstruction failed', {
        reason: error && typeof error === 'object'
          ? String(error.code || error.name || 'error') : 'error',
      });
      if (started) throw error;
      yield* syntheticStream(toRespond(SAFE_RECONSTRUCT_FAILED_REPLY));
    }
  })();
}

function safeImageReconstructedStream(llm, safeOptions, logFn) {
  return (async function* safeImageStream() {
    const chunks = [];
    let text = '';
    let started = false;
    try {
      for await (const chunk of llm.stream(safeOptions)) {
        started = true;
        chunks.push(chunk);
        if (chunk?.type === 'text-delta' && typeof chunk.text === 'string') {
          text += chunk.text;
        }
      }
    } catch (error) {
      logFn('warn', 'safe image reconstruction failed', {
        reason: error && typeof error === 'object'
          ? String(error.code || error.name || 'error') : 'error',
      });
      if (!started) {
        yield* syntheticStream(toRespond(SAFE_IMAGE_UNAVAILABLE_REPLY));
        return;
      }
    }
    const trimmed = text.trim();
    if (/^(?:RESPOND|回复)\s*[:：]/i.test(trimmed) || /^SILENT$/i.test(trimmed)) {
      yield* chunks;
      return;
    }
    const answer = toRespond(trimmed || SAFE_IMAGE_UNAVAILABLE_REPLY)
      || toRespond('已收到图片。')
      || 'RESPOND: 已收到图片。';
    logFn('info', 'safe image output normalized', {
      reason: trimmed ? 'missing_respond_prefix' : 'empty',
    });
    yield* syntheticStream(answer);
  })();
}

function asPositiveInt(value, fallback, min, max) {
  const number = Number(value);
  if (!Number.isSafeInteger(number) || number < min) return fallback;
  return Math.min(max, number);
}

/**
 * Validate the user-owned plugin config.  A disabled or incomplete config
 * registers no hooks at all; the caller keeps normal WeChatAgent behavior.
 */
export function normalizeConfig(config = {}) {
  if (config && config.enabled === false) {
    return {ok: false, disabled: true, reason: 'disabled'};
  }
  const projectRoot = String(config?.projectRoot || '').trim();
  if (!projectRoot || !path.isAbsolute(projectRoot)) {
    return {ok: false, reason: 'invalid_project_root'};
  }
  const allowedPrivateChats = Array.isArray(config?.allowedPrivateChats)
    ? config.allowedPrivateChats.map(normalizeChatKey).filter(Boolean)
    : [];
  if (!allowedPrivateChats.length) {
    return {ok: false, reason: 'empty_chat_allowlist'};
  }
  const tokenEnv = String(config?.tokenEnv || DEFAULT_TOKEN_ENV).trim();
  if (!/^[A-Z][A-Z0-9_]{2,80}$/.test(tokenEnv)) {
    return {ok: false, reason: 'invalid_token_env'};
  }
  const tokenFile = String(config?.tokenFile || '').trim();
  if (tokenFile && !path.isAbsolute(tokenFile)) {
    return {ok: false, reason: 'invalid_token_file'};
  }
  const markerFile = String(config?.markerFile || DEFAULT_MARKER_FILE).trim();
  if (!markerFile || !path.isAbsolute(markerFile)) {
    return {ok: false, reason: 'invalid_marker_file'};
  }
  const rawKbId = Number(config?.kbId);
  const kbId = Number.isSafeInteger(rawKbId) && rawKbId > 0 ? rawKbId : null;
  return {
    ok: true,
    settings: {
      projectRoot: path.resolve(projectRoot),
      baseUrl: String(config?.baseUrl || DEFAULT_BASE_URL).trim(),
      kbId,
      allowedPrivateChats,
      tokenEnv,
      tokenFile,
      markerFile,
      requestTimeoutMs: asPositiveInt(config?.requestTimeoutMs, DEFAULT_TIMEOUT_MS, 1000, 15000),
      imageTimeoutMs: asPositiveInt(
        config?.imageTimeoutMs, DEFAULT_IMAGE_TIMEOUT_MS, 1000, 20000),
      imageStatusTimeoutMs: asPositiveInt(
        config?.imageStatusTimeoutMs, DEFAULT_IMAGE_STATUS_TIMEOUT_MS, 1000, 20000),
      searchLimit: asPositiveInt(config?.searchLimit, DEFAULT_SEARCH_LIMIT, 1, 8),
      maxReplyChars: asPositiveInt(config?.maxReplyChars, DEFAULT_MAX_REPLY_CHARS, 300, 4000),
      autoLookup: config?.autoLookup !== false,
      kbIntentRouting: config?.kbIntentRouting !== false,
      kbIntentTimeoutMs: asPositiveInt(config?.kbIntentTimeoutMs, 2500, 500, 4000),
      scrubLocalHistory: config?.scrubLocalHistory !== false,
    },
  };
}

function log(ctx, level, message, fields = {}) {
  const logger = ctx && typeof ctx === 'object' ? ctx.logger : null;
  const fn = logger && typeof logger[level] === 'function' ? logger[level] : null;
  if (!fn) return;
  try {
    fn.call(logger, `wechat-kb: ${message}`, fields);
  } catch {
    // Logging must never change a turn's outcome.
  }
}

function findDirectMessage(messages) {
  if (!Array.isArray(messages)) return null;
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (!message || message.role !== 'user') continue;
    if (message.source?.kind !== 'wechat-social-bridge') continue;
    if (message.source.socialBootstrap || message.source.socialDisplayOnly
        || message.source.socialMemorySeed || message.source.socialSearch
        || message.source.socialInputWindow || message.source.socialFormatRepair
        || message.source.wechatKbScrub) {
      continue;
    }
    return message;
  }
  return null;
}

function findGuardMessage(messages, query) {
  const needle = String(query || '').trim();
  const list = Array.isArray(messages) ? messages : [];
  for (let index = list.length - 1; index >= 0; index -= 1) {
    const message = list[index];
    if (!message || message.role !== 'user') continue;
    if (message.source?.kind !== 'wechat-social-bridge') continue;
    if (message.source.socialBootstrap || message.source.socialDisplayOnly
        || message.source.wechatKbScrub) {
      continue;
    }
    const text = messageText(message).trim();
    if (!text) continue;
    if (!needle || text === needle || text.includes(needle) || needle.includes(text)) {
      return message;
    }
  }
  return null;
}

function tagDecision(decision, direct, mode, turn) {
  if (!decision || decision.kind !== 'enter' || !Array.isArray(decision.messages)) return decision;
  let tagged = false;
  const messages = decision.messages.map(message => {
    if (!tagged && message && message.id === direct.id) {
      tagged = true;
      return {...message, source: {...message.source, wechatKbLocal: {mode, turn}}};
    }
    return message;
  });
  if (!tagged) {
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index];
      if (message && message.role === 'user'
          && message.source?.kind === 'wechat-social-bridge'
          && !message.source.socialBootstrap) {
        messages[index] = {...message, source: {...message.source, wechatKbLocal: {mode, turn}}};
        break;
      }
    }
  }
  return {...decision, messages};
}

function messagesContainQuery(messages, query) {
  const needle = String(query || '').trim();
  if (!needle || !Array.isArray(messages)) return false;
  for (const message of messages) {
    if (!message || message.role !== 'user' || !Array.isArray(message.content)) continue;
    for (const block of message.content) {
      if (block && block.type === 'text' && typeof block.text === 'string'
          && block.text.includes(needle)) {
        return true;
      }
    }
  }
  return false;
}

/**
 * Opaque, stable per-inbound-message key.  Prefer the bridge's durable batch id
 * (stable across retries/reconstruction); fall back to the DSH message id.  Use
 * the approved chat key rather than the DSH session id so a rotated session does
 * not create a second paid task.  The prompt is included so two different image
 * requests in one inbound batch do not collide.  The server stores only this
 * hash, never the chat id or prompt.
 */
function imageIdempotencyKey({direct, resolved, prompt, referenceTaskId}) {
  const messageId = String(
    direct?.source?.socialBatchId || direct?.id || '').trim();
  const value = String(prompt || '').trim();
  const reference = Number.isSafeInteger(referenceTaskId)
    && referenceTaskId > 0 ? String(referenceTaskId) : '';
  if (!messageId || !value) return '';
  const suffix = reference ? `\u0000i2i\u0000${reference}` : '';
  return createHash('sha256')
    .update(`${resolved?.key || ''}\u0000${messageId}\u0000${value}${suffix}`)
    .digest('hex');
}

function imageChatScope(resolved) {
  const key = String(resolved?.key || '').trim();
  if (!key) return '';
  return createHash('sha256').update(key).digest('hex');
}

// Append the fixed privacy/history marker exactly once.  The renderers already
// tag their copy and ``boundedImageText`` tags it again at the delivery
// boundary, so this must stay idempotent: history scrubbing and the outbound
// tripwire only need the phrase to be present, never repeated.
function imageLocalText(text) {
  const value = String(text).replace(/\s+$/u, '');
  if (value.endsWith(IMAGE_LOCAL_MARKER)) return value;
  return `${value}\n${IMAGE_LOCAL_MARKER}`;
}

function boundedImageText(text, settings) {
  const limit = Math.min(settings.maxReplyChars, 1100);
  const value = imageLocalText(text);
  if (value.length <= limit) return value;
  return imageLocalText('生图状态过长，未发送；请稍后重试。');
}

function renderImageAck(task) {
  const id = task.taskId;
  if (task.status === 'completed' && task.resultUrl) {
    if (task.autoDelivery) {
      if (task.imageState === 'confirmed') {
        return imageLocalText(
          `生图任务 ${id} 已完成并自动发送图片；` +
          `发送 生图结果：${id} 可再次查看链接。`);
      }
      if (task.imageState === 'unconfirmed') {
        return imageLocalText(
          `生图任务 ${id} 已完成；图片自动发送结果未确认；` +
          `发送 生图结果：${id} 查看链接。`);
      }
      if (task.imageState === 'failed') {
        if (task.deliveryState === 'confirmed') {
          return imageLocalText(
            `生图任务 ${id} 已完成；图片发送失败，已自动发送官方链接；` +
            `发送 生图结果：${id} 可再次查看。`);
        }
        if (task.deliveryState === 'unconfirmed') {
          return imageLocalText(
            `生图任务 ${id} 已完成；图片发送失败，链接发送结果未确认；` +
            `发送 生图结果：${id} 查看链接。`);
        }
        if (['pending', 'checking', 'sending'].includes(task.deliveryState)) {
          return imageLocalText(
            `生图任务 ${id} 已完成；图片发送失败，正在回退发送官方链接；` +
            `也可发送 生图结果：${id} 查看。`);
        }
      }
      if (['pending', 'preparing', 'sending'].includes(task.imageState)) {
        return imageLocalText(
          `生图任务 ${id} 已完成，正在自动发送图片；` +
          `只有图片确定发送失败时才会回退官方链接；` +
          `也可发送 生图结果：${id} 查看。`);
      }
      if (task.imageState === 'skipped') {
        return imageLocalText(
          `生图任务 ${id} 已完成；自动发送未执行；` +
          `发送 生图结果：${id} 查看链接。`);
      }
      if (task.imageState === 'disabled') {
        // Delivery config explicitly says the native picture path is off (or a
        // legacy link task already settled), so the link is the real channel.
        if (task.deliveryState === 'confirmed') {
          return imageLocalText(
            `生图任务 ${id} 已完成并自动发送官方链接；` +
            `发送 生图结果：${id} 可再次查看链接。`);
        }
        if (task.deliveryState === 'accepted') {
          return imageLocalText(
            `生图任务 ${id} 已完成并自动提交官方链接；` +
            `发送 生图结果：${id} 可再次查看链接。`);
        }
        if (task.deliveryState === 'unconfirmed') {
          return imageLocalText(
            `生图任务 ${id} 已完成；链接发送结果未确认；` +
            `发送 生图结果：${id} 查看链接。`);
        }
        if (['pending', 'checking', 'sending'].includes(task.deliveryState)) {
          return imageLocalText(
            `生图任务 ${id} 已完成；本次未启用图片自动发送，` +
            `正在自动发送官方链接；也可发送 生图结果：${id} 查看。`);
        }
        return imageLocalText(
          `生图任务 ${id} 已完成；本次未启用图片自动发送；` +
          `发送 生图结果：${id} 查看链接。`);
      }
      // Older rows may omit image_state.  Do not claim the link is already on
      // its way: state the T29 policy instead, so the copy cannot contradict a
      // native picture that is still preferred by the delivery worker.
      if (['pending', 'checking', 'sending'].includes(task.deliveryState)) {
        return imageLocalText(
          `生图任务 ${id} 已完成，正在自动发送；` +
          `默认优先发送图片，只有图片确定发送失败时才回退官方链接；` +
          `也可发送 生图结果：${id} 查看。`);
      }
      if (task.deliveryState === 'confirmed') {
        return imageLocalText(
          `生图任务 ${id} 已完成并自动发送官方链接；` +
          `发送 生图结果：${id} 可再次查看链接。`);
      }
      if (task.deliveryState === 'accepted') {
        return imageLocalText(
          `生图任务 ${id} 已完成并自动提交官方链接；` +
          `发送 生图结果：${id} 可再次查看链接。`);
      }
      if (task.deliveryState === 'unconfirmed') {
        return imageLocalText(
          `生图任务 ${id} 已完成；链接发送结果未确认；` +
          `发送 生图结果：${id} 查看链接。`);
      }
    }
    return imageLocalText(`生图完成：${task.resultUrl}`);
  }
  if (task.status === 'failed' || task.status === 'uncertain') {
    return imageLocalText(
      `生图任务 ${id} 未完成（错误码 ${task.errorCode || task.status}），` +
      '本次没有生成可用图片。');
  }
  if (task.autoDelivery) {
    return imageLocalText(
      `已提交生图任务（编号 ${id}），完成后会自动发送；` +
      `也可发送 生图结果：${id} 查看。`);
  }
  return imageLocalText(
    `已提交生图任务（编号 ${id}），正在生成。发送 生图结果：${id} 查看链接。`);
}

function renderImageStatus(task) {
  const id = task.taskId;
  if (task.status === 'completed' && task.resultUrl) {
    if (task.imageState === 'confirmed') {
      return imageLocalText(`生图完成（已自动发送图片）：${task.resultUrl}`);
    }
    if (task.imageState === 'unconfirmed') {
      return imageLocalText(`生图完成（图片发送结果未确认）：${task.resultUrl}`);
    }
    if (task.imageState === 'failed' && task.deliveryState === 'confirmed') {
      return imageLocalText(`生图完成（已回退发送链接）：${task.resultUrl}`);
    }
    return imageLocalText(`生图完成：${task.resultUrl}`);
  }
  if (task.status === 'failed' || task.status === 'uncertain') {
    return imageLocalText(
      `生图任务 ${id} 未完成（错误码 ${task.errorCode || task.status}），` +
      '本次没有生成可用图片。');
  }
  return imageLocalText(
    `生图任务 ${id} 仍在生成，请稍后再发送 生图结果：${id}。`);
}

async function* syntheticStream(text) {
  yield {type: 'block-start', index: 0, blockType: 'text'};
  yield {type: 'text-delta', index: 0, text};
  yield {type: 'block-end', index: 0, block: {type: 'text', text}};
  yield {type: 'finish', reason: {kind: 'stop'}};
}

function messageText(message) {
  if (!message || !Array.isArray(message.content)) return '';
  return message.content
    .filter(block => block && block.type === 'text' && typeof block.text === 'string')
    .map(block => block.text)
    .join('\n');
}

function findInjectedHistory(messages) {
  for (const message of messages || []) {
    const source = message?.source;
    if (source?.socialMemorySeed) return 'memory_seed';
    if (source?.socialInputWindow) return 'input_window';
    if (source?.socialFormatRepair) return 'format_repair';
    if (message?.role === 'user' && messageText(message).startsWith('本机发送格式校正：')) {
      return 'format_repair_text';
    }
  }
  return '';
}

function containsLocalMarkerMessages(messages) {
  for (const message of messages || []) {
    if (containsLocalReplyMarker(messageText(message))) return true;
  }
  return false;
}

function sessionHasLocalHistory(session) {
  try {
    return session.snapshotEvents().some(event =>
      event?.type === 'user/message' && event.data?.source?.wechatKbLocal);
  } catch {
    return false;
  }
}

function surfaceHasLocalTag(session) {
  try {
    const nodes = new Set(session.surface?.nodes || []);
    return session.snapshotEvents().some(event =>
      event?.type === 'user/message' && nodes.has(event.seq)
      && event.data?.source?.wechatKbLocal);
  } catch {
    return false;
  }
}

function firstUserText(messages) {
  for (const message of messages || []) {
    if (message?.role !== 'user') continue;
    const text = messageText(message).trim();
    if (text) return text;
  }
  return '';
}

function placeholderMessage() {
  return Object.freeze({
    id: randomUUID(),
    role: 'user',
    content: Object.freeze([Object.freeze({
      type: 'text',
      text: '（上一轮为本机处理内容，原文仅保留在本机，未进入在线模型上下文。）',
    })]),
    source: Object.freeze({
      kind: 'wechat-social-bridge',
      form: 'relay',
      wechatKbScrub: true,
    }),
  });
}

function appendScrub(session, startSeq, endSeq) {
  const nodes = Array.isArray(session.surface?.nodes) ? session.surface.nodes : [];
  const startIdx = nodes.indexOf(startSeq);
  const endIdx = nodes.indexOf(endSeq);
  if (startIdx < 0 || endIdx < startIdx) throw new Error('surface range unavailable');
  // DSH requires sourceEventSeqs to contain *every* shadowed surface node, not
  // just the range endpoints.  Missing intermediate nodes is the live contract
  // failure that made the first scrub attempt a no-op.
  const sourceEventSeqs = nodes.slice(startIdx, endIdx + 1);
  if (!sourceEventSeqs.length) throw new Error('surface range empty');
  session.append('user/message', placeholderMessage(), {
    surfaceOp: {op: 'replace', startSeq, endSeq},
    sourceEventSeqs,
  });
}

function scrubRecord(session, record) {
  if (!session || typeof session.append !== 'function' || !session.surface) return false;
  if (!record.userSeq) return false;
  const nodes = new Set(session.surface.nodes || []);
  if (!nodes.has(record.userSeq)) return false;
  const endSeq = record.assistantSeq || record.userSeq;
  if (!nodes.has(endSeq)) return false;
  appendScrub(session, record.userSeq, endSeq);
  return true;
}

function scrubPriorLocalTurns(session, currentTurn) {
  if (!session || typeof session.snapshotEvents !== 'function'
      || typeof session.append !== 'function' || !session.surface) {
    return;
  }
  const events = session.snapshotEvents();
  const nodes = new Set(session.surface.nodes || []);
  if (!Array.isArray(events) || !events.length || !nodes.size) return;
  for (let index = 0; index < events.length; index += 1) {
    const event = events[index];
    if (!event || event.type !== 'user/message' || !nodes.has(event.seq)) continue;
    if (!event.data?.source?.wechatKbLocal) continue;
    if (Number(event.data.turn) >= Number(currentTurn)) continue;
    let assistant = null;
    for (let cursor = index + 1; cursor < events.length; cursor += 1) {
      const candidate = events[cursor];
      if (candidate?.type === 'assistant/message'
          && Number(candidate.data?.turn) === Number(event.data.turn)
          && nodes.has(candidate.seq)) {
        assistant = candidate;
        break;
      }
    }
    try {
      // A turn that failed before its assistant message has no excerpt, but its
      // tagged user event still has to be removed so the outbound guard does not
      // deadlock every later turn.
      appendScrub(session, event.seq, assistant?.seq ?? event.seq);
    } catch {
      // A host without surface replacement support keeps the local-only turn
      // behavior; the outbound guard below still refuses any later model call
      // that would carry the tagged local turn.
    }
  }
}

/**
 * Mount the plugin.  DSH calls this with a Cordis context and the row's config.
 * @param {object} ctx
 * @param {object} config
 */
export function apply(ctx, config = {}) {
  const normalized = normalizeConfig(config);
  if (!normalized.ok) {
    log(ctx, 'warn', 'plugin disabled', {reason: normalized.reason});
    return;
  }
  const settings = normalized.settings;
  let state;
  try {
    state = new WeChatAgentState({
      projectRoot: settings.projectRoot,
      allowedPrivateChats: settings.allowedPrivateChats,
    });
  } catch (error) {
    log(ctx, 'warn', 'plugin disabled', {reason: 'invalid_project_root'});
    return;
  }

  let client = null;
  let clientError = '';
  if (!settings.kbId) {
    clientError = 'invalid_kb_id';
  } else {
    try {
      client = createKbClient({
        baseUrl: settings.baseUrl,
        tokenProvider: () => {
          if (settings.tokenFile) {
            try {
              return fs.readFileSync(settings.tokenFile, 'utf8').trim();
            } catch {
              return '';
            }
          }
          return process.env[settings.tokenEnv];
        },
        timeoutMs: settings.requestTimeoutMs,
        // Tests inject a synthetic fetch; YAML config cannot carry a function.
        ...(typeof config?.fetchImpl === 'function' ? {fetchImpl: config.fetchImpl} : {}),
      });
    } catch (error) {
      clientError = error && typeof error === 'object' ? String(error.code || 'client_unavailable') : 'client_unavailable';
      log(ctx, 'warn', 'local client unavailable', {code: clientError});
    }
  }

  const pending = new Map();
  const activeLocal = new Map();
  const localHistorySessions = new Set();
  const marker = new LocalChatMarker({file: settings.markerFile});
  const pendingTtlMs = Math.max(15000, settings.requestTimeoutMs + 10000);

  function memoryIdentity(resolved) {
    if (!resolved?.approved || resolved.chatType !== 'private') return null;
    const match = /^wechat:private:([^:]{1,128})$/.exec(String(resolved.key || ''));
    const account = String(resolved.account || '').trim();
    if (!match || !match[1] || !account) return null;
    // A private chat has exactly one peer, so the trusted session mapping's
    // private id is the sender identity; the account directory is the bot scope.
    return {
      sender_id: match[1],
      chat_id: resolved.key,
      chat_type: 'dm',
      account_id: account,
    };
  }

  function localReply({
    decision, direct, sessionId, payload, query, resolved, text,
    mode = 'explicit', evidence = 0,
  }) {
    const protect = Boolean(resolved?.chatType === 'private' && resolved?.key);
    const voice = protect && mode === 'preference' && hasTrustedVoiceOffer(direct)
      && text.length <= 400 && !/(?:`{3,}|https?:\/\/)/i.test(text);
    const answer = voice ? toRespondVoice(text) : toRespond(text);
    if (!answer) return decision;
    pending.set(sessionId, {
      answer,
      query,
      turn: payload.turn,
      mode,
      evidence,
      at: Date.now(),
    });
    if (protect) {
      localHistorySessions.add(sessionId);
      activeLocal.set(sessionId, {
        messageId: direct?.id,
        turn: payload.turn,
        userSeq: null,
        assistantSeq: null,
      });
      try {
        marker.mark(resolved.key);
      } catch {
        log(ctx, 'warn', 'explicit command marker write failed', {reason: 'state_error'});
      }
      log(ctx, 'info', 'explicit local reply selected', {mode, chars: answer.length});
      return tagDecision(decision, direct, mode, payload.turn);
    }
    log(ctx, 'info', 'explicit local refusal selected', {mode, chars: answer.length});
    return decision;
  }

  async function handlePrefixCommand({
    command, decision, direct, sessionId, payload, resolved, query,
  }) {
    const reply = (text, mode = 'preference', evidence = 0) => localReply({
      decision, direct, sessionId, payload, query, resolved, text, mode, evidence,
    });
    if (command.kind === 'usage') {
      return reply(PREFIX_USAGE_REPLY, 'explicit');
    }
    if (command.kind === 'image' || command.kind === 'image-to-image'
        || command.kind === 'image-status') {
      if (!client || clientError) {
        log(ctx, 'warn', 'image client unavailable', {
          code: clientError || 'not_configured',
        });
        return reply(
          imageLocalText('生图服务未配置，本次没有生成图片。'), 'image');
      }
      if (command.kind === 'image' || command.kind === 'image-to-image') {
        const chatScope = imageChatScope(resolved);
        if (!chatScope) {
          return reply(
            imageLocalText('无法确认当前私聊，本次没有提交生图任务。'), 'image');
        }
        // Mark before the network call: the backend worker may complete and
        // auto-send the link later; later ordinary turns must already be in
        // safe-reconstruction mode even if this turn fails after task creation.
        try {
          marker.mark(resolved.key);
        } catch {
          log(ctx, 'warn', 'image marker write failed', {reason: 'state_error'});
        }
        const idempotencyKey = imageIdempotencyKey({
          direct, resolved, prompt: command.prompt,
          referenceTaskId: command.kind === 'image-to-image'
            ? command.referenceTaskId : undefined,
        });
        if (!idempotencyKey) {
          return reply(
            imageLocalText('无法确认这条消息的稳定编号，本次没有提交生图任务。'),
            'image');
        }
        try {
          const deliveryTarget = /^[a-f0-9]{64}$/.test(
            String(resolved?.account || '')) ? {
              recipientKey: resolved.key,
              accountId: resolved.account,
            } : {};
          const task = await client.generateImage({
            prompt: command.prompt,
            idempotencyKey,
            chatScope,
            ...deliveryTarget,
            ...(command.kind === 'image-to-image'
              ? {referenceTaskId: command.referenceTaskId} : {}),
            messageId: direct?.id,
            timeoutMs: settings.imageTimeoutMs,
          });
          return reply(boundedImageText(renderImageAck(task), settings), 'image');
        } catch (error) {
          const code = error && typeof error === 'object'
            ? String(error.code || 'error') : 'error';
          log(ctx, 'warn', 'image generate failed', {code});
          if (code === 'forbidden') {
            return reply(
              imageLocalText('生图服务未授权，本次没有生成图片。'), 'image');
          }
          if (code === 'not_configured') {
            return reply(
              imageLocalText('生图服务未配置，本次没有生成图片。'), 'image');
          }
          if (['invalid_request', 'invalid_query',
            'invalid_idempotency_key', 'invalid_reference',
            'reference_unavailable', 'reference_target_required'].includes(code)) {
            return reply(PREFIX_USAGE_REPLY, 'explicit');
          }
          return reply(
            imageLocalText('生图服务暂时不可用，本次没有生成图片。'), 'image');
        }
      }
      try {
        const chatScope = imageChatScope(resolved);
        if (!chatScope) {
          return reply(
            imageLocalText('无法确认当前私聊，本次没有查询生图任务。'),
            'image-status');
        }
        const task = await client.getImageTask({
          taskId: command.taskId,
          chatScope,
          timeoutMs: settings.imageStatusTimeoutMs,
        });
        return reply(
          boundedImageText(renderImageStatus(task), settings), 'image-status');
      } catch (error) {
        const code = error && typeof error === 'object'
          ? String(error.code || 'error') : 'error';
        log(ctx, 'warn', 'image status failed', {code});
        if (code === 'forbidden') {
          return reply(
            imageLocalText('生图服务未授权，本次没有生成图片。'), 'image-status');
        }
        if (code === 'not_configured') {
          return reply(
            imageLocalText('生图服务未配置，本次没有生成图片。'), 'image-status');
        }
        if (code === 'not_found') {
          return reply(
            imageLocalText('生图任务不存在或已过期，本次没有生成图片。'),
            'image-status');
        }
        return reply(
          imageLocalText('生图服务暂时不可用，本次没有生成图片。'),
          'image-status');
      }
    }
    if (command.kind === 'kb') {
      let outcome = null;
      try {
        outcome = await lookup(command.query, 'explicit');
      } catch {
        outcome = {
          text: fixedReply('unavailable', 'explicit'),
          status: 'error',
          evidenceCount: 0,
        };
      }
      return reply(
        outcome.text, 'explicit', outcome.evidenceCount || 0,
      );
    }

    const identity = memoryIdentity(resolved);
    if (!identity) {
      return reply(PREFERENCE_IDENTITY_REPLY);
    }
    if (!client || clientError) {
      log(ctx, 'warn', 'preference client unavailable', {
        code: clientError || 'not_configured',
      });
      return reply(PREFERENCE_UNAVAILABLE_REPLY);
    }
    const memoryTimeout = Math.min(4000, Math.max(1000, settings.requestTimeoutMs));
    try {
      if (command.kind === 'preference-view') {
        const data = await client.listMemory({identity, timeoutMs: memoryTimeout});
        return reply(renderPreferenceList(data.preferences));
      }
      if (command.kind === 'preference-save') {
        const data = await client.rememberMemory({
          identity,
          key: command.preference.key,
          value: command.preference.value,
          timeoutMs: memoryTimeout,
        });
        return reply(renderPreferenceRemember(
          data.preference.key, data.preference.value, data.created,
        ));
      }
      if (command.kind === 'preference-forget') {
        const data = await client.forgetMemory({
          identity, key: command.key, timeoutMs: memoryTimeout,
        });
        return reply(renderPreferenceForget(data.key, data.deleted));
      }
      return reply(PREFIX_USAGE_REPLY, 'explicit');
    } catch (error) {
      const code = error && typeof error === 'object' ? String(error.code || 'error') : 'error';
      log(ctx, 'warn', 'preference request failed', {
        code: code === 'timeout' ? 'timeout' : code,
      });
      if (code === 'forbidden') return reply(PREFERENCE_PERMISSION_REPLY);
      if (code === 'invalid_request') return reply(PREFERENCE_INVALID_REPLY);
      return reply(PREFERENCE_UNAVAILABLE_REPLY);
    }
  }

  async function lookup(text, mode) {
    const opportunistic = mode === 'auto' || mode === 'model';
    if (!client || clientError) {
      if (opportunistic) return null;
      return {text: fixedReply('not_configured', mode), status: 'not_configured', evidenceCount: 0};
    }
    try {
      const result = await client.search({
        query: text,
        kbId: settings.kbId,
        limit: settings.searchLimit,
      });
      const evidence = filterEvidence(result.results, {kbId: settings.kbId});
      if (!hasReliableEvidence(evidence)) {
        log(ctx, 'info', 'local lookup result', {mode, status: 'no_evidence', evidence: 0});
        if (opportunistic) return null;
        return {text: fixedReply('no_match', mode), status: 'no_match', evidenceCount: 0};
      }
      const rendered = renderLocalReply(evidence, {
        mode,
        maxChars: settings.maxReplyChars,
      });
      if (!rendered) {
        if (opportunistic) return null;
        return {text: fixedReply('no_match', mode), status: 'no_match', evidenceCount: 0};
      }
      log(ctx, 'info', 'local lookup result', {
        mode,
        status: 'ok',
        evidence: rendered.evidenceCount,
        chars: rendered.text.length,
      });
      return {text: rendered.text, status: 'ok', evidenceCount: rendered.evidenceCount};
    } catch (error) {
      const code = error && typeof error === 'object' ? String(error.code || 'error') : 'error';
      log(ctx, 'warn', 'local lookup failed', {mode, code});
      if (opportunistic) return null;
      return {
        text: fixedReply(code === 'not_configured' ? 'not_configured' : 'unavailable', mode),
        status: code,
        evidenceCount: 0,
      };
    }
  }

  async function preStep(payload, next) {
    const session = payload && payload.agent ? payload.agent.session : null;
    const sessionId = String(session?.id || '');
    if (!sessionId) return next();
    if (settings.scrubLocalHistory) {
      try {
        scrubPriorLocalTurns(session, payload.turn);
      } catch {
        // Scrubbing is best effort; the outbound guard below still refuses any
        // later model request that would carry the tagged local turn.
      }
    }
    const decision = await next();
    if (!decision || decision.kind !== 'enter') return decision;

    const rawLocal = sessionHasLocalHistory(session);
    if (rawLocal) localHistorySessions.add(sessionId);
    let resolved;
    try {
      resolved = state.resolve(sessionId);
    } catch {
      log(ctx, 'warn', 'authorization unavailable', {reason: 'state_error'});
      resolved = null;
    }

    const repairImage = findCurrentRepairImage(decision.messages);
    const repairPresent = repairImage !== null;
    const direct = repairPresent ? null : findDirectMessage(decision.messages);
    const extracted = direct
      ? extractDirectUserText(direct)
      : {text: '', eligible: false, reason: 'none'};
    const currentImage = repairPresent
      ? (repairImage.eligible ? repairImage : {eligible: false, text: ''})
      : (direct ? currentImageRequest(direct) : {eligible: false, text: ''});
    const commandText = extracted.eligible ? extracted.text
      : (currentImage.eligible ? currentImage.text : '');
    const directMarker = extracted.eligible && containsLocalReplyMarker(extracted.text);
    // Explicit-prefix commands are private-only.  Group, assistant-mode and
    // unapproved conversations must proceed exactly as before: no parser, no
    // memory call, no synthetic refusal, and no history marker.  A text command
    // attached to a current image is still a text command; the image is not
    // forwarded because the command targets an existing task.
    const prefixCommand = resolved?.approved
      && resolved?.chatType === 'private'
      && !directMarker && commandText
      ? parsePrivatePrefixCommand(commandText) : null;

    // Recognized commands are local-only and run before any contaminated-history
    // guard.  Ordinary text without one of these prefixes never reaches the KB
    // API, memory API or classifier.
    if (prefixCommand) {
      return handlePrefixCommand({
        command: prefixCommand,
        decision,
        direct,
        sessionId,
        payload,
        resolved,
        query: commandText,
      });
    }

    const injected = findInjectedHistory(decision.messages);
    const contentMarker = directMarker || containsLocalMarkerMessages(decision.messages);
    let marked = rawLocal;
    if (!marked && resolved?.approved) {
      try {
        marked = marker.has(resolved.key);
      } catch {
        // Unknown marker state is treated as marked.
        marked = true;
      }
    }
    if (contentMarker || (injected && marked) || surfaceHasLocalTag(session)) {
      // A normal, eligible current direct message can continue in safe mode:
      // llm/stream rebuilds the provider request from trusted system/persona and
      // this verified utterance only.  Repair prompts, seeds, aux prompts,
      // group/unapproved chats and user messages carrying a local phrase still
      // get the fixed no-excerpt notice.
      const canReconstruct = Boolean(resolved?.approved && !directMarker
        && (extracted.eligible || currentImage.eligible));
      if (canReconstruct) {
        log(ctx, 'info', 'safe history reconstruction selected', {
          reason: contentMarker ? 'local_reply_marker'
            : (injected ? 'input_window' : 'surface_tag'),
          image: Boolean(currentImage.eligible),
        });
      } else {
        const query = extracted.text || currentImage.text || firstUserText(decision.messages);
        if (query) {
          // A safe local reply replaces the unsafe cloud fallback.  It contains no
          // source excerpt and is not tagged, so it cannot poison history.
          const guardMessage = direct || findGuardMessage(decision.messages, query);
          if (guardMessage) {
            // Also replace the guard prompt (which may be a bridge repair prompt
            // carrying the old excerpt) on turn/end, not just the safe reply.
            activeLocal.set(sessionId, {
              messageId: guardMessage.id,
              turn: payload.turn,
              userSeq: null,
              assistantSeq: null,
            });
          }
          pending.set(sessionId, {
            answer: toRespond(SAFE_HISTORY_REPLY),
            query,
            turn: payload.turn,
            mode: 'guard',
            evidence: 0,
            at: Date.now(),
          });
          log(ctx, 'warn', 'local history guarded', {
            reason: contentMarker ? 'local_reply_marker' : (injected || 'surface_tag'),
          });
          return decision;
        }
      }
    }
    if (!resolved || !resolved.approved) {
      log(ctx, 'info', 'local route skipped', {reason: resolved?.reason || 'state_error'});
    }
    return decision;
  }

  function stream(options, next) {
    // This is our own sanitized request re-entering the llm/stream waterfall.
    if (options?.[SAFE_RECONSTRUCT] === true) return next();

    const sessionId = String(options?.sessionId || '');
    const item = pending.get(sessionId);
    if (item) {
      if (Date.now() - item.at > pendingTtlMs) {
        pending.delete(sessionId);
      } else if (options.purpose) {
        // An auxiliary call (compaction/summary/repair helper) must never see
        // the local answer or a partial excerpt.  Keep the pending user reply
        // for the main request and give the auxiliary call a safe notice.
        log(ctx, 'warn', 'auxiliary call guarded', {
          mode: item.mode,
          purpose: 'auxiliary',
        });
        return syntheticStream(SAFE_AUXILIARY_REPLY);
      } else if (messagesContainQuery(options.messages, item.query)) {
        pending.delete(sessionId);
        log(ctx, 'info', 'local reply synthesized', {
          mode: item.mode,
          chars: item.answer.length,
          evidence: item.evidence,
        });
        return syntheticStream(item.answer);
      }
    }

    const messages = Array.isArray(options.messages) ? options.messages : [];
    const tagged = messages.some(message =>
      message?.role === 'user' && message.source?.wechatKbLocal);
    const contentMarker = containsLocalMarkerMessages(messages);
    let resolved = null;
    try {
      resolved = state.resolve(sessionId);
    } catch {
      resolved = null;
    }
    let marked = localHistorySessions.has(sessionId);
    if (!marked && resolved?.approved) {
      try {
        marked = marker.has(resolved.key);
      } catch {
        // Unknown authorization/history state is treated as marked.
        marked = true;
      }
    }
    const approvedPrivate = Boolean(resolved?.approved);
    if (options.purpose && (marked || tagged || contentMarker)) {
      // Auxiliary calls may summarize a surface or a bridge history projection
      // that no longer carries our exact tag/phrase.  For a marked/contaminated
      // private chat, never risk it: return a fixed no-excerpt message.
      log(ctx, 'warn', 'auxiliary history guarded', {purpose: 'auxiliary'});
      return syntheticStream(SAFE_AUXILIARY_REPLY);
    }
    const injected = findInjectedHistory(messages);
    if (!options.purpose && approvedPrivate && injected !== 'format_repair_text'
        && (marked || tagged || contentMarker)) {
      const current = findCurrentDirect(messages);
      const currentText = current.text;
      const currentImage = Boolean(current.hasImage);
      if ((currentText || currentImage) && !containsLocalReplyMarker(currentText)) {
        let llm = null;
        try {
          llm = typeof ctx.get === 'function' ? ctx.get('llm') : ctx.llm;
        } catch {
          llm = null;
        }
        if (llm && typeof llm.stream === 'function') {
          const windowMessage = messages.find(message => message.source?.socialInputWindow);
          const safeOptions = buildSafeRequest(
            options, current, windowMessage, current.voice,
          );
          log(ctx, 'info', 'safe history request reconstructed', {
            reason: tagged ? 'unscrubbed_local_turn'
              : contentMarker ? 'local_reply_marker' : 'marked_chat',
            chars: currentText.length,
            image: currentImage,
            voice: current.voice,
          });
          return currentImage
            ? safeImageReconstructedStream(
              llm, safeOptions, (level, message, fields) => log(ctx, level, message, fields))
            : safeReconstructedStream(
              llm, safeOptions, (level, message, fields) => log(ctx, level, message, fields));
        }
        if (currentImage) {
          log(ctx, 'warn', 'current image without local llm');
          return syntheticStream(toRespond(SAFE_IMAGE_UNAVAILABLE_REPLY));
        }
      }
    }
    if (tagged || contentMarker || (marked && injected)
        || (approvedPrivate && (marked || tagged || contentMarker))) {
      log(ctx, 'warn', 'outbound guarded', {
        reason: tagged ? 'unscrubbed_local_turn' : contentMarker ? 'local_reply_marker'
          : (injected || 'marked_chat_without_current_text'),
        purpose: options.purpose ? 'auxiliary' : 'chat',
      });
      return syntheticStream(options.purpose
        ? SAFE_AUXILIARY_REPLY
        : toRespond(SAFE_HISTORY_REPLY));
    }
    return next();
  }

  function onSessionEvent(session, event) {
    const sessionId = String(session?.id || '');
    const record = activeLocal.get(sessionId);
    if (event?.type === 'user/message' && record) {
      if (event.data?.id === record.messageId || event.data?.source?.wechatKbLocal) {
        record.userSeq = event.seq;
      }
      return;
    }
    if (event?.type === 'assistant/message' && record) {
      if (Number(event.data?.turn) === Number(record.turn)) {
        record.assistantSeq = event.seq;
      }
      return;
    }
    if (event?.type !== 'turn/end') return;
    // A pending local answer is only valid for the turn that produced it.  A
    // closed turn must never let a later, unrelated request reuse it.
    pending.delete(sessionId);
    if (!record) return;
    activeLocal.delete(sessionId);
    if (!record.userSeq) return;
    queueMicrotask(() => {
      try {
        const changed = scrubRecord(session, record);
        log(ctx, 'info', 'local history scrub', {
          status: changed ? 'applied' : 'skipped',
        });
      } catch (error) {
        log(ctx, 'warn', 'local history scrub failed', {
          reason: 'surface_replace_failed',
          code: String(error?.message || 'unsupported').slice(0, 120),
        });
      }
    });
  }

  ctx.on('agent/pre-step', preStep, {global: true, prepend: true});
  ctx.on('llm/stream', stream, {global: true, prepend: true});
  ctx.on('session/event', onSessionEvent, {global: true});

  if (typeof ctx.effect === 'function') {
    ctx.effect(() => () => {
      pending.clear();
      activeLocal.clear();
      localHistorySessions.clear();
    });
  }
  log(ctx, 'info', 'plugin ready', {
    chats: settings.allowedPrivateChats.length,
    routing: 'explicit-prefix',
    client: client ? 'ready' : clientError || 'unavailable',
  });
}
