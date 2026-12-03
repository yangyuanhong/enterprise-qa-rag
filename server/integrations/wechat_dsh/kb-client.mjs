/**
 * Narrow, loopback-only client for EnterpriseQABase's integration search API.
 *
 * This is the piece an ordinary WeChatAgent API v2 ZIP plugin cannot implement:
 * its ``ctx.fetch`` deliberately refuses loopback targets and custom headers.
 * The DSH plugin runs as trusted local host code and therefore may call the
 * project-owned Flask service directly, with a Bearer credential read from the
 * process environment.  The token is never logged, returned or persisted here.
 */

const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);
const MIN_TOKEN_LENGTH = 20;
const DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024;
const OFFICIAL_IMAGE_HOST = 'api.aicodewith.ai';
const IMAGE_STATUSES = new Set([
  'queued', 'processing', 'completed', 'failed', 'uncertain',
]);
const IMAGE_DELIVERY_STATES = new Set([
  'pending', 'checking', 'sending', 'confirmed', 'accepted', 'unconfirmed',
  'rejected', 'skipped',
]);
const IMAGE_IMAGE_STATES = new Set([
  'pending', 'preparing', 'sending', 'confirmed', 'unconfirmed',
  'failed', 'disabled', 'skipped',
]);
const IMAGE_IDEMPOTENCY_RE = /^[A-Za-z0-9._:-]{16,128}$/;
const IMAGE_CHAT_SCOPE_RE = /^[0-9a-f]{64}$/;
const IMAGE_RECIPIENT_RE = /^wechat:private:[1-9][0-9]{0,15}$/;
const MAX_IMAGE_PROMPT_CHARS = 1000;
const MAX_IMAGE_URL_CHARS = 2000;

/** Stable, non-secret error surface for the plugin. */
export class KbError extends Error {
  constructor(code, message = '', status = 0) {
    super(message || code);
    this.name = 'KbError';
    this.code = code;
    this.status = status;
  }
}

/**
 * Validate the configured API base URL.  Only a loopback HTTP(S) origin with no
 * credentials, path, query or fragment is accepted.
 * @param {string} baseUrl
 * @returns {URL}
 */
export function validateLoopbackBaseUrl(baseUrl) {
  let parsed;
  try {
    parsed = new URL(String(baseUrl || '').trim());
  } catch {
    throw new KbError('invalid_base_url');
  }
  if (!['http:', 'https:'].includes(parsed.protocol)) throw new KbError('invalid_base_url');
  if (!LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase())) throw new KbError('non_loopback_base_url');
  if (parsed.username || parsed.password) throw new KbError('invalid_base_url');
  if (!['', '/'].includes(parsed.pathname)) throw new KbError('invalid_base_url');
  if (parsed.search || parsed.hash) throw new KbError('invalid_base_url');
  return parsed;
}

function timeoutSignal(ms) {
  if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
    return AbortSignal.timeout(ms);
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Error('timeout')), ms);
  if (typeof timer.unref === 'function') timer.unref();
  return controller.signal;
}

function responseError(status) {
  if (status === 401) return new KbError('unauthorized', '', status);
  if (status === 403) return new KbError('forbidden', '', status);
  if (status === 404) return new KbError('not_found', '', status);
  if (status === 409) return new KbError('conflict', '', status);
  if (status === 429) return new KbError('rate_limited', '', status);
  if (status === 503) return new KbError('unavailable', '', status);
  if (status === 504) return new KbError('timeout', '', status);
  if (status === 400) return new KbError('invalid_request', '', status);
  return new KbError(`http_${status}`, '', status);
}

/**
 * The service already rewrites the official .com result host to .ai.  The
 * plugin still validates the exact HTTPS origin before putting it in a WeChat
 * text, so a compromised/misconfigured loopback response cannot inject a
 * different host.  No URL is fetched here, so no credential reaches it.
 */
function validateOfficialImageUrl(raw) {
  const text = String(raw || '').trim();
  if (!text || text.length > MAX_IMAGE_URL_CHARS) {
    throw new KbError('invalid_response');
  }
  let parsed;
  try {
    parsed = new URL(text);
  } catch {
    throw new KbError('invalid_response');
  }
  if (parsed.protocol !== 'https:') throw new KbError('invalid_response');
  if (parsed.username || parsed.password) throw new KbError('invalid_response');
  if (parsed.port && parsed.port !== '443') throw new KbError('invalid_response');
  if (parsed.hostname.toLowerCase() !== OFFICIAL_IMAGE_HOST) {
    throw new KbError('invalid_response');
  }
  if (!parsed.pathname || parsed.pathname === '/') throw new KbError('invalid_response');
  return text;
}

function imageTaskView(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new KbError('invalid_response');
  }
  const taskId = data.task_id;
  if (!Number.isSafeInteger(taskId) || taskId < 1 || taskId > 2147483647) {
    throw new KbError('invalid_response');
  }
  const status = String(data.status || '');
  if (!IMAGE_STATUSES.has(status)) throw new KbError('invalid_response');

  let resultUrl = null;
  if (status === 'completed') {
    resultUrl = validateOfficialImageUrl(data.result_url);
  } else if (data.result_url !== undefined && data.result_url !== null
      && data.result_url !== '') {
    throw new KbError('invalid_response');
  }

  let errorCode = null;
  if (status === 'failed' || status === 'uncertain') {
    if (typeof data.error_code !== 'string' || !data.error_code) {
      throw new KbError('invalid_response');
    }
    errorCode = data.error_code;
  }

  let retryAfterMs = null;
  if (status === 'queued' || status === 'processing') {
    if (data.retry_after_ms !== undefined && data.retry_after_ms !== null) {
      const retry = data.retry_after_ms;
      if (!Number.isSafeInteger(retry) || retry < 0 || retry > 3600000) {
        throw new KbError('invalid_response');
      }
      retryAfterMs = retry;
    }
  }
  if (data.auto_delivery !== undefined && typeof data.auto_delivery !== 'boolean') {
    throw new KbError('invalid_response');
  }
  let deliveryState = null;
  if (data.delivery_state !== undefined && data.delivery_state !== null) {
    if (typeof data.delivery_state !== 'string'
        || !IMAGE_DELIVERY_STATES.has(data.delivery_state)) {
      throw new KbError('invalid_response');
    }
    deliveryState = data.delivery_state;
  }
  let deliveryError = null;
  if (data.delivery_error !== undefined && data.delivery_error !== null) {
    if (typeof data.delivery_error !== 'string' || !data.delivery_error
        || data.delivery_error.length > 64) {
      throw new KbError('invalid_response');
    }
    deliveryError = data.delivery_error;
  }
  let imageState = null;
  if (data.image_state !== undefined && data.image_state !== null) {
    if (typeof data.image_state !== 'string'
        || !IMAGE_IMAGE_STATES.has(data.image_state)) {
      throw new KbError('invalid_response');
    }
    imageState = data.image_state;
  }
  let imageError = null;
  if (data.image_error !== undefined && data.image_error !== null) {
    if (typeof data.image_error !== 'string' || !data.image_error
        || data.image_error.length > 64) {
      throw new KbError('invalid_response');
    }
    imageError = data.image_error;
  }
  return {
    taskId, status, resultUrl, errorCode, retryAfterMs,
    autoDelivery: data.auto_delivery === true,
    deliveryState, deliveryError, imageState, imageError,
  };
}

/**
 * Create a client.  ``tokenProvider`` is called per request so a host can load
 * the secret after the plugin is mounted; an empty/short token fails closed.
 */
export function createKbClient({
  baseUrl,
  tokenProvider,
  timeoutMs = 6000,
  maxResponseBytes = DEFAULT_MAX_RESPONSE_BYTES,
  fetchImpl = globalThis.fetch,
} = {}) {
  const base = validateLoopbackBaseUrl(baseUrl);
  const timeout = Math.min(15000, Math.max(1000, Number(timeoutMs) || 6000));
  const limit = Math.max(1024, Number(maxResponseBytes) || DEFAULT_MAX_RESPONSE_BYTES);
  if (typeof fetchImpl !== 'function') throw new KbError('fetch_unavailable');

  async function requestJson(pathname, {method, body, requestTimeout = timeout} = {}) {
    const token = String(typeof tokenProvider === 'function' ? tokenProvider() : '').trim();
    if (token.length < MIN_TOKEN_LENGTH) throw new KbError('not_configured');
    const url = new URL(pathname, base);
    const options = {
      method,
      redirect: 'error',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json',
        authorization: `Bearer ${token}`,
      },
      signal: timeoutSignal(requestTimeout),
    };
    if (body !== undefined) options.body = JSON.stringify(body);
    let response;
    try {
      response = await fetchImpl(url, options);
    } catch (error) {
      const name = error && typeof error === 'object' ? String(error.name || '') : '';
      if (name === 'TimeoutError' || name === 'AbortError') throw new KbError('timeout');
      throw new KbError('unreachable');
    }
    if (!response || typeof response.ok !== 'boolean') throw new KbError('invalid_response');
    if (!response.ok) throw responseError(Number(response.status) || 0);
    const lengthHeader = response.headers?.get?.('content-length');
    if (lengthHeader && Number(lengthHeader) > limit) throw new KbError('response_too_large');
    let raw;
    try {
      raw = await response.text();
    } catch {
      throw new KbError('invalid_response');
    }
    if (raw.length > limit) throw new KbError('response_too_large');
    let payload;
    try {
      payload = JSON.parse(raw);
    } catch {
      throw new KbError('invalid_response');
    }
    if (!payload || payload.code !== 0 || !payload.data || typeof payload.data !== 'object') {
      throw new KbError('invalid_response');
    }
    return payload.data;
  }

  async function postJson(pathname, body, requestTimeout = timeout) {
    return requestJson(pathname, {method: 'POST', body, requestTimeout});
  }

  async function getJson(pathname, requestTimeout = timeout) {
    return requestJson(pathname, {method: 'GET', requestTimeout});
  }

  async function search({query, kbId, limit: resultLimit = 6} = {}) {
    const value = String(query || '').trim();
    if (!value) throw new KbError('invalid_query');
    if (!Number.isSafeInteger(kbId) || kbId < 1) throw new KbError('invalid_kb_id');
    const requested = Math.min(8, Math.max(1, Number(resultLimit) || 6));
    const data = await postJson('/api/integration/search', {
      query: value,
      kb_id: kbId,
      limit: requested,
    });
    if (!Array.isArray(data.results)) throw new KbError('invalid_response');
    return {
      results: data.results.slice(0, requested),
      kbId: data.kb_id,
      limit: data.limit,
      rerank: data.rerank_enabled === true,
    };
  }

  async function memoryRequest(pathname, body, timeoutMs = 3000) {
    const requestTimeout = Math.min(4000, Math.max(1000, Number(timeoutMs) || 3000));
    if (!body || typeof body.identity !== 'object' || body.identity === null) {
      throw new KbError('invalid_identity');
    }
    return postJson(pathname, body, requestTimeout);
  }

  async function listMemory({identity, timeoutMs = 3000} = {}) {
    const data = await memoryRequest('/api/integration/memory/list', {identity}, timeoutMs);
    if (!Array.isArray(data.preferences)) throw new KbError('invalid_response');
    const preferences = data.preferences.filter(item =>
      item && typeof item === 'object'
      && ['name', 'reply_language', 'reply_format'].includes(item.key)
      && typeof item.value === 'string');
    return {preferences};
  }

  async function rememberMemory({identity, key, value, timeoutMs = 3000} = {}) {
    const data = await memoryRequest('/api/integration/memory/remember', {
      identity,
      preference: {key, value},
    }, timeoutMs);
    if (!data.preference || typeof data.preference !== 'object'
        || typeof data.preference.key !== 'string'
        || typeof data.preference.value !== 'string'
        || typeof data.created !== 'boolean') {
      throw new KbError('invalid_response');
    }
    return {
      preference: {key: data.preference.key, value: data.preference.value},
      created: data.created,
    };
  }

  async function forgetMemory({identity, key = null, timeoutMs = 3000} = {}) {
    const data = await memoryRequest('/api/integration/memory/forget', {
      identity,
      ...(key ? {key} : {}),
    }, timeoutMs);
    if (!Number.isSafeInteger(data.deleted) || data.deleted < 0) {
      throw new KbError('invalid_response');
    }
    return {deleted: data.deleted, key: data.key ?? null};
  }

  async function classifyKbIntent({text, timeoutMs: intentTimeout = 2500} = {}) {
    const value = String(text || '').trim();
    if (!value) throw new KbError('invalid_query');
    if (value.length > 500) throw new KbError('invalid_query');
    const requestTimeout = Math.min(4000, Math.max(500, Number(intentTimeout) || 2500));
    const data = await postJson('/api/integration/kb-intent', {text: value}, requestTimeout);
    const status = String(data.status || '');
    if (!['ok', 'timeout', 'invalid', 'unavailable'].includes(status)) {
      throw new KbError('invalid_response');
    }
    let kind = null;
    if (data.intent !== null && data.intent !== undefined) {
      if (typeof data.intent !== 'object') throw new KbError('invalid_response');
      if (['chat', 'kb', 'preference'].includes(data.intent.kind)
          && Object.keys(data.intent).length === 1) {
        kind = data.intent.kind;
      } else if (typeof data.intent.kb === 'boolean'
          && Object.keys(data.intent).length === 1) {
        // Temporary compatibility with a pre-upgrade service.
        kind = data.intent.kb ? 'kb' : 'chat';
      } else {
        throw new KbError('invalid_response');
      }
    }
    if (status === 'ok' && !kind) throw new KbError('invalid_response');
    return {status, source: String(data.source || ''), kind};
  }

  async function generateImage({
    prompt, idempotencyKey, chatScope, recipientKey, accountId,
    referenceTaskId, messageId, timeoutMs = timeout,
  } = {}) {
    const value = String(prompt || '').trim();
    if (!value || value.length > MAX_IMAGE_PROMPT_CHARS) {
      throw new KbError('invalid_query');
    }
    const key = String(idempotencyKey || '').trim();
    if (!IMAGE_IDEMPOTENCY_RE.test(key)) throw new KbError('invalid_idempotency_key');
    const scope = String(chatScope || '').trim().toLowerCase();
    if (!IMAGE_CHAT_SCOPE_RE.test(scope)) throw new KbError('invalid_chat_scope');
    const recipient = String(recipientKey || '').trim();
    const account = String(accountId || '').trim();
    if (Boolean(recipient) !== Boolean(account)) {
      throw new KbError('invalid_delivery_target');
    }
    if (recipient && !IMAGE_RECIPIENT_RE.test(recipient)) {
      throw new KbError('invalid_delivery_target');
    }
    if (account && !/^[a-f0-9]{64}$/.test(account)) {
      throw new KbError('invalid_delivery_target');
    }
    let reference = null;
    if (referenceTaskId !== undefined && referenceTaskId !== null) {
      if (!Number.isSafeInteger(referenceTaskId)
          || referenceTaskId < 1 || referenceTaskId > 2147483647) {
        throw new KbError('invalid_reference');
      }
      reference = referenceTaskId;
    }
    const body = {
      prompt: value, idempotency_key: key, chat_scope: scope,
    };
    if (recipient) {
      body.recipient_key = recipient;
      body.account_id = account;
    }
    if (reference) body.reference_task_id = reference;
    const rawMessageId = String(messageId ?? '').trim();
    if (rawMessageId) body.message_id = rawMessageId.slice(0, 128);
    const requestTimeout = Math.min(20000, Math.max(1000, Number(timeoutMs) || timeout));
    const data = await postJson(
      '/api/integration/image/generate', body, requestTimeout);
    return imageTaskView(data);
  }

  async function getImageTask({taskId, chatScope, timeoutMs = timeout} = {}) {
    if (!Number.isSafeInteger(taskId) || taskId < 1 || taskId > 2147483647) {
      throw new KbError('invalid_task_id');
    }
    const scope = String(chatScope || '').trim().toLowerCase();
    if (!IMAGE_CHAT_SCOPE_RE.test(scope)) throw new KbError('invalid_chat_scope');
    const requestTimeout = Math.min(20000, Math.max(1000, Number(timeoutMs) || timeout));
    const data = await getJson(
      `/api/integration/image/tasks/${taskId}?chat_scope=${scope}`,
      requestTimeout);
    return imageTaskView(data);
  }

  return {
    search, classifyKbIntent, listMemory, rememberMemory, forgetMemory,
    generateImage, getImageTask,
    baseUrl: base.toString(),
  };
}
