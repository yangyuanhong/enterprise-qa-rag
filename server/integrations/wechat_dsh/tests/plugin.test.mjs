import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

import {apply, normalizeConfig} from '../plugin.mjs';
import {SOCIAL_VOICE_NOTICE} from '../policy.mjs';
import {
  ACCOUNT_ID,
  BODY,
  GROUP_KEY,
  PRIVATE_KEY,
  TOC,
  cleanup,
  collect,
  fakeCtx,
  fakeSession,
  hit,
  jsonResponse,
  makeWorkspace,
  mockFetch,
  successResponse,
  turnEvents,
  userMessage,
} from './helpers.mjs';

const TOKEN = 'test-token-0123456789-abcdefghijklmnop';
const OLD_TOKEN = process.env.KB_INTEGRATION_TOKEN;
const IMAGE_MARKER = '（本机生图任务，未发送到线上模型）';

function assertSingleImageMarker(text) {
  assert.equal(text.split(IMAGE_MARKER).length - 1, 1);
}

function setToken(value = TOKEN) {
  if (value === null) delete process.env.KB_INTEGRATION_TOKEN;
  else process.env.KB_INTEGRATION_TOKEN = value;
}

function fakeLlm({text = '正常聊天'} = {}) {
  const requests = [];
  return {
    requests,
    stream(options) {
      requests.push(options);
      return (async function* fakeStream() {
        yield {type: 'block-start', index: 0, blockType: 'text'};
        yield {type: 'text-delta', index: 0, text: `RESPOND: ${text}`};
        yield {type: 'block-end', index: 0, block: {type: 'text', text: `RESPOND: ${text}`}};
        yield {type: 'finish', reason: {kind: 'stop'}};
      })();
    },
  };
}

function memoryFetch({store = new Map(), deny = false, search = false} = {}) {
  return mockFetch((url, options) => {
    const pathname = new URL(String(url)).pathname;
    if (search && pathname.endsWith('/api/integration/search')) {
      return successResponse([hit()]);
    }
    if (!pathname.startsWith('/api/integration/memory/')) {
      throw new Error(`unexpected request: ${pathname}`);
    }
    if (deny) return jsonResponse({code: 403, msg: 'forbidden', data: {}}, 403);
    const body = JSON.parse(options.body);
    const identityKey = JSON.stringify(body.identity);
    let values = store.get(identityKey);
    if (!values) {
      values = new Map();
      store.set(identityKey, values);
    }
    if (pathname.endsWith('/memory/list')) {
      return jsonResponse({code: 0, data: {preferences: [...values].map(([key, value]) => ({
        key, value,
      }))}});
    }
    if (pathname.endsWith('/memory/remember')) {
      const {key, value} = body.preference;
      const created = !values.has(key);
      values.set(key, value);
      return jsonResponse({code: 0, data: {
        preference: {key, value}, created,
      }});
    }
    if (pathname.endsWith('/memory/forget')) {
      let deleted = 0;
      if (body.key) {
        deleted = values.delete(body.key) ? 1 : 0;
      } else {
        deleted = values.size;
        values.clear();
      }
      return jsonResponse({code: 0, data: {deleted, key: body.key ?? null}});
    }
    throw new Error(`unexpected memory path: ${pathname}`);
  });
}

function searchOnlyFetch() {
  return mockFetch((url) => {
    const pathname = new URL(String(url)).pathname;
    if (pathname.endsWith('/api/integration/search')) {
      return successResponse([hit()]);
    }
    throw new Error(`unexpected request: ${pathname}`);
  });
}

function imageFetch({
  createStatus = 'queued', status = 'processing', taskId = 7,
  resultUrl = null, errorCode = null, deny = false,
  autoDelivery = true, deliveryState = 'pending', deliveryError = null,
  imageState = null, imageError = null,
  onGenerate, onStatus,
} = {}) {
  return mockFetch((url, options) => {
    const pathname = new URL(String(url)).pathname;
    if (pathname.endsWith('/api/integration/image/generate')) {
      const body = JSON.parse(options.body);
      onGenerate?.(body);
      if (deny) {
        return jsonResponse({
          code: 403, msg: 'forbidden', data: {error_code: 'scope_denied'},
        }, 403);
      }
      return jsonResponse({code: 0, data: {
        task_id: taskId,
        status: createStatus,
        auto_delivery: autoDelivery,
        delivery_state: deliveryState,
        ...(imageState ? {image_state: imageState} : {}),
        ...(imageError ? {image_error: imageError} : {}),
        ...(resultUrl ? {result_url: resultUrl} : {}),
        ...(errorCode ? {error_code: errorCode} : {}),
        ...(deliveryError ? {delivery_error: deliveryError} : {}),
        retry_after_ms: 3000,
      }});
    }
    if (pathname.includes('/api/integration/image/tasks/')) {
      onStatus?.(pathname, options);
      return jsonResponse({code: 0, data: {
        task_id: taskId,
        status,
        auto_delivery: autoDelivery,
        delivery_state: deliveryState,
        ...(imageState ? {image_state: imageState} : {}),
        ...(imageError ? {image_error: imageError} : {}),
        ...(resultUrl ? {result_url: resultUrl} : {}),
        ...(errorCode ? {error_code: errorCode} : {}),
        ...(deliveryError ? {delivery_error: deliveryError} : {}),
        retry_after_ms: 3000,
      }});
    }
    throw new Error(`unexpected request: ${pathname}`);
  });
}

function setup({overrides = {}, fetchImpl, llm} = {}) {
  const root = makeWorkspace();
  const harness = fakeCtx();
  if (llm) {
    harness.ctx.get = name => (name === 'llm' ? llm : undefined);
  }
  const config = {
    enabled: true,
    projectRoot: root,
    baseUrl: 'http://127.0.0.1:5000',
    kbId: 1,
    allowedPrivateChats: [PRIVATE_KEY],
    tokenEnv: 'KB_INTEGRATION_TOKEN',
    markerFile: path.join(root, 'local-chats.json'),
    autoLookup: true,
    kbIntentRouting: true,
    kbIntentTimeoutMs: 2500,
    requestTimeoutMs: 1000,
    searchLimit: 6,
    maxReplyChars: 1800,
    ...overrides,
  };
  if (typeof fetchImpl === 'function') config.fetchImpl = fetchImpl;
  apply(harness.ctx, config);
  return {root, harness, config, fetchImpl};
}

async function runPreStep(harness, {session, message, turn = 2, next}) {
  const nextFn = next || (async () => ({kind: 'enter', messages: [message]}));
  return harness.run('agent/pre-step', {
    agent: {session},
    messages: [message],
    turn,
    step: 1,
    signal: new AbortController().signal,
  }, nextFn);
}

async function runStream(harness, {session, message, messages, purpose} = {}) {
  let onlineCalled = false;
  const next = async function* online() {
    onlineCalled = true;
    yield {type: 'finish', reason: {kind: 'stop'}};
  };
  const result = harness.run('llm/stream', {
    sessionId: session.id,
    messages: messages ?? [message],
    purpose,
  }, next);
  const chunks = await collect(result);
  return {chunks, onlineCalled};
}

test.after(() => {
  if (OLD_TOKEN === undefined) delete process.env.KB_INTEGRATION_TOKEN;
  else process.env.KB_INTEGRATION_TOKEN = OLD_TOKEN;
});

test('disabled or incomplete config registers no hooks', () => {
  const harness = fakeCtx();
  apply(harness.ctx, {enabled: false});
  assert.equal(harness.handlers.size, 0);
  assert.equal(normalizeConfig({}).ok, false);
  assert.equal(normalizeConfig({projectRoot: 'relative'}).ok, false);
});

test('explicit KB prefix returns a synthetic reply and never calls online', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('查知识库：年假怎么规定？');
    const decision = await runPreStep(harness, {session, message});
    assert.equal(decision.kind, 'enter');
    assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'explicit');
    assert.equal(fetchImpl.calls.length, 1);

    const {chunks, onlineCalled} = await runStream(harness, {session, message});
    assert.equal(onlineCalled, false);
    assert.deepEqual(chunks.map(chunk => chunk.type), ['block-start', 'text-delta', 'block-end', 'finish']);
    assert.match(chunks[1].text, /^RESPOND: /);
    assert.match(chunks[1].text, /员工每年享有 5 天年假/);
    assert.match(chunks[1].text, /《员工手册\.pdf》/);
  } finally {
    cleanup(root);
  }
});

test('ordinary text without a prefix skips classifier, KB and memory', async () => {
  setToken();
  const fetchImpl = mockFetch(() => {
    throw new Error('backend must not be called');
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('总结我的项目经验');
    const decision = await runPreStep(harness, {session, message});
    assert.equal(fetchImpl.calls.length, 0);
    assert.equal(decision.messages[0].source.wechatKbLocal, undefined);
    const {onlineCalled} = await runStream(harness, {session, message});
    assert.equal(onlineCalled, true);
  } finally {
    cleanup(root);
  }
});

test('ordinary text after a marked local turn uses safe reconstruction with no backend', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const localMessage = userMessage('查知识库：年假怎么规定？');
    const local = await runPreStep(harness, {session, message: localMessage});
    const localStream = await runStream(harness, {session, message: local.messages[0]});
    assert.equal(localStream.onlineCalled, false);

    const ordinary = userMessage('总结我的项目经验');
    const decision = await runPreStep(harness, {session, message: ordinary});
    assert.equal(decision.messages[0].source.wechatKbLocal, undefined);
    assert.equal(fetchImpl.calls.filter(call =>
      String(call.url).endsWith('/api/integration/search')).length, 1);
    const stream = await runStream(harness, {session, message: ordinary});
    assert.equal(stream.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.doesNotMatch(JSON.stringify(llm.requests[0].messages), /员工每年享有 5 天年假/);
    assert.match(JSON.stringify(llm.requests[0].messages), /总结我的项目经验/);
  } finally {
    cleanup(root);
  }
});

test('KB prefixes route real wrappers and ASR variants locally without a classifier', async () => {
  setToken();
  const fetchImpl = mockFetch((url, options) => {
    const pathname = new URL(String(url)).pathname;
    if (pathname.endsWith('/api/integration/search')) return successResponse([hit()]);
    if (pathname.endsWith('/api/integration/kb-intent')) {
      throw new Error('classifier must not be called');
    }
    throw new Error(`unexpected request: ${pathname}`);
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const cases = [
      ['查知识库：年假怎么规定？', '查知识库：年假怎么规定？'],
      ['查知识库: 年假怎么规定？', '查知识库: 年假怎么规定？'],
      ['查知识库，年假怎么规定？', '查知识库，年假怎么规定？'],
      ['查知识库 年假怎么规定？', '查知识库 年假怎么规定？'],
    ];
    const session = fakeSession();
    for (const [prefix, text] of cases) {
      const wrapped = `<untrusted_chat>\n星明: ${text}\n</untrusted_chat>`;
      const message = userMessage(wrapped);
      const decision = await runPreStep(harness, {session, message});
      assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'explicit', prefix);
      const stream = await runStream(harness, {session, message: decision.messages[0]});
      assert.equal(stream.onlineCalled, false, prefix);
      assert.match(stream.chunks[1].text, /员工每年享有 5 天年假/, prefix);
    }
    const searchCalls = fetchImpl.calls.filter(call =>
      String(call.url).endsWith('/api/integration/search'));
    assert.equal(searchCalls.length, 4);
    for (const call of searchCalls) {
      assert.equal(JSON.parse(call.options.body).query, '年假怎么规定？');
    }
    assert.equal(fetchImpl.calls.filter(call =>
      String(call.url).endsWith('/kb-intent')).length, 0);
  } finally {
    cleanup(root);
  }
});

test('recognized KB prefix never falls online on search failure or no evidence', async () => {
  setToken();
  for (const [response, expected] of [
    [() => new Response('{}', {status: 503}), /本地知识库暂时不可用/],
    [() => successResponse([hit({content: TOC, section: '目录'})]), /没有检索到/],
  ]) {
    const fetchImpl = mockFetch(response);
    const {root, harness} = setup({fetchImpl});
    try {
      const session = fakeSession();
      const message = userMessage('查知识库：年假怎么规定？');
      const decision = await runPreStep(harness, {session, message});
      assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'explicit');
      const stream = await runStream(harness, {session, message: decision.messages[0]});
      assert.equal(stream.onlineCalled, false);
      assert.match(stream.chunks[1].text, expected);
    } finally {
      cleanup(root);
    }
  }
});

test('empty or invalid recognized prefixes get local usage with no backend or online', async () => {
  setToken();
  const fetchImpl = mockFetch(() => {
    throw new Error('backend must not be called');
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    for (const text of [
      '查知识库：',
      '保存个人信息：地址是上海市',
      '查看个人信息：名字',
      '忘记个人信息：生日',
    ]) {
      const message = userMessage(text);
      const decision = await runPreStep(harness, {session, message});
      assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'explicit', text);
      const stream = await runStream(harness, {session, message: decision.messages[0]});
      assert.equal(stream.onlineCalled, false, text);
      assert.match(stream.chunks[1].text, /本机命令格式/, text);
    }
    assert.equal(fetchImpl.calls.length, 0);
  } finally {
    cleanup(root);
  }
});
test('image prefix submits a queued task locally and never calls online', async () => {
  setToken();
  const bodies = [];
  const fetchImpl = imageFetch({onGenerate: body => bodies.push(body)});
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫坐在窗台上', {
      source: {
        kind: 'wechat-social-bridge', form: 'relay',
        socialBatchId: 'a'.repeat(64),
      },
    });
    const decision = await runPreStep(harness, {session, message});
    assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'image');
    assert.equal(fetchImpl.calls.length, 1);
    const call = fetchImpl.calls[0];
    assert.equal(call.url,
      'http://127.0.0.1:5000/api/integration/image/generate');
    assert.equal(call.options.method, 'POST');
    assert.deepEqual(Object.keys(bodies[0]).sort(), [
      'account_id', 'chat_scope', 'idempotency_key', 'message_id', 'prompt',
      'recipient_key',
    ]);
    assert.deepEqual({
      prompt: bodies[0].prompt,
      idempotency_key: bodies[0].idempotency_key,
      message_id: bodies[0].message_id,
      recipient_key: bodies[0].recipient_key,
      account_id: bodies[0].account_id,
    }, {
      prompt: '一只橘猫坐在窗台上',
      idempotency_key: bodies[0].idempotency_key,
      message_id: message.id,
      recipient_key: PRIVATE_KEY,
      account_id: ACCOUNT_ID,
    });
    assert.match(bodies[0].idempotency_key, /^[a-f0-9]{64}$/);
    assert.match(bodies[0].chat_scope, /^[a-f0-9]{64}$/);
    assert.doesNotMatch(bodies[0].idempotency_key, /橘猫/);

    const {chunks, onlineCalled} = await runStream(
      harness, {session, message: decision.messages[0]});
    assert.equal(onlineCalled, false);
    assert.match(chunks[1].text, /^RESPOND: /);
    assert.match(chunks[1].text, /已提交生图任务（编号 7）/);
    assert.match(chunks[1].text, /自动发送/);
    assert.match(chunks[1].text, /生图结果：7/);
    assert.match(chunks[1].text, /本机生图任务/);
    assert.doesNotMatch(chunks[1].text, /一只橘猫坐在窗台上/);
  } finally {
    cleanup(root);
  }
});

test('image-to-image prefix submits only the reference id and description', async () => {
  setToken();
  const bodies = [];
  const fetchImpl = imageFetch({onGenerate: body => bodies.push(body)});
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('图生图：任务 3，把背景换成雪地', {
      source: {
        kind: 'wechat-social-bridge', form: 'relay',
        socialBatchId: 'd'.repeat(64),
      },
    });
    const decision = await runPreStep(harness, {session, message});
    assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'image');
    assert.equal(fetchImpl.calls.length, 1);
    assert.deepEqual(Object.keys(bodies[0]).sort(), [
      'account_id', 'chat_scope', 'idempotency_key', 'message_id', 'prompt',
      'recipient_key', 'reference_task_id',
    ]);
    assert.equal(bodies[0].prompt, '把背景换成雪地');
    assert.equal(bodies[0].reference_task_id, 3);
    assert.equal(bodies[0].recipient_key, PRIVATE_KEY);
    assert.equal(bodies[0].account_id, ACCOUNT_ID);
    assert.match(bodies[0].idempotency_key, /^[a-f0-9]{64}$/);
    assert.doesNotMatch(bodies[0].idempotency_key, /雪地/);

    const {chunks, onlineCalled} = await runStream(
      harness, {session, message: decision.messages[0]});
    assert.equal(onlineCalled, false);
    assert.match(chunks[1].text, /已提交生图任务（编号 7）/);
    assert.match(chunks[1].text, /生图结果：7/);
    assert.doesNotMatch(chunks[1].text, /把背景换成雪地/);
  } finally {
    cleanup(root);
  }
});

test('image-to-image idempotency key binds the reference id', async () => {
  setToken();
  const bodies = [];
  const fetchImpl = imageFetch({onGenerate: body => bodies.push(body)});
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const source = {
      kind: 'wechat-social-bridge', form: 'relay',
      socialBatchId: 'e'.repeat(64),
    };
    const first = userMessage('图生图：3，把背景换成雪地', {source});
    const second = userMessage('图生图：4，把背景换成雪地', {source});
    const repeated = userMessage('图生图：3，把背景换成雪地', {source});
    for (const message of [first, second, repeated]) {
      await runPreStep(harness, {session, message});
    }
    assert.equal(fetchImpl.calls.length, 3);
    assert.notEqual(bodies[0].idempotency_key, bodies[1].idempotency_key);
    assert.equal(bodies[0].idempotency_key, bodies[2].idempotency_key);
  } finally {
    cleanup(root);
  }
});

test('invalid or foreign image-to-image reference gets local usage', async () => {
  setToken();
  const fetchImpl = mockFetch(() => jsonResponse({
    code: 400, msg: '参考图不可用',
    data: {error_code: 'reference_unavailable'},
  }, 400));
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('图生图：3，把背景换成雪地');
    const decision = await runPreStep(harness, {session, message});
    const {chunks, onlineCalled} = await runStream(
      harness, {session, message: decision.messages[0]});
    assert.equal(onlineCalled, false);
    assert.match(chunks[1].text, /图生图/);
    assert.doesNotMatch(chunks[1].text, /已提交生图任务/);
    assert.doesNotMatch(chunks[1].text, /把背景换成雪地/);
  } finally {
    cleanup(root);
  }
});

test('completed-on-create image with pending auto delivery prefers the picture, not a link', async () => {
  setToken();
  const resultUrl = 'https://api.aicodewith.ai/v1/files/ready.png';
  const fetchImpl = imageFetch({
    createStatus: 'completed', resultUrl, deliveryState: 'pending',
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    const text = stream.chunks[1].text;
    assert.equal(stream.onlineCalled, false);
    assert.match(text, /生图任务 7 已完成，正在自动发送；/);
    assert.match(text, /优先发送图片，只有图片确定发送失败时才回退官方链接/);
    assert.doesNotMatch(text, /正在自动发送官方链接/);
    assert.doesNotMatch(text, /ready\.png/);
    assert.match(text, /生图结果：7/);
    assertSingleImageMarker(text);
  } finally {
    cleanup(root);
  }
});

test('completed-on-create native picture in progress reports the picture and one marker', async () => {
  setToken();
  const resultUrl = 'https://api.aicodewith.ai/v1/files/ready.png';
  const fetchImpl = imageFetch({
    createStatus: 'completed', resultUrl, deliveryState: 'pending',
    imageState: 'pending',
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    const text = stream.chunks[1].text;
    assert.match(text, /生图任务 7 已完成，正在自动发送图片；/);
    assert.match(text, /只有图片确定发送失败时才会回退官方链接/);
    assert.doesNotMatch(text, /正在自动发送官方链接/);
    assert.match(text, /生图结果：7/);
    assertSingleImageMarker(text);
  } finally {
    cleanup(root);
  }
});

test('image-disabled delivery config keeps precise official-link wording and one marker', async () => {
  setToken();
  const resultUrl = 'https://api.aicodewith.ai/v1/files/ready.png';
  const fetchImpl = imageFetch({
    createStatus: 'completed', resultUrl, deliveryState: 'pending',
    imageState: 'disabled', imageError: 'image_disabled',
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    const text = stream.chunks[1].text;
    assert.match(text, /本次未启用图片自动发送，正在自动发送官方链接/);
    assert.doesNotMatch(text, /正在自动发送图片/);
    assert.doesNotMatch(text, /ready\.png/);
    assert.match(text, /生图结果：7/);
    assertSingleImageMarker(text);
  } finally {
    cleanup(root);
  }
});

test('completed-on-create image with accepted auto delivery avoids a duplicate link', async () => {
  setToken();
  const resultUrl = 'https://api.aicodewith.ai/v1/files/ready.png';
  const fetchImpl = imageFetch({
    createStatus: 'completed', resultUrl, deliveryState: 'accepted',
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, false);
    assert.match(stream.chunks[1].text, /已完成并自动提交/);
    assert.doesNotMatch(stream.chunks[1].text, /ready\.png/);
    assert.match(stream.chunks[1].text, /生图结果：7/);
  } finally {
    cleanup(root);
  }
});

test('completed-on-create image with confirmed native picture avoids a duplicate link', async () => {
  setToken();
  const resultUrl = 'https://api.aicodewith.ai/v1/files/ready.png';
  const fetchImpl = imageFetch({
    createStatus: 'completed', resultUrl, deliveryState: 'skipped',
    imageState: 'confirmed',
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, false);
    assert.match(stream.chunks[1].text, /已完成并自动发送图片/);
    assert.doesNotMatch(stream.chunks[1].text, /ready\.png/);
    assert.match(stream.chunks[1].text, /生图结果：7/);
    assertSingleImageMarker(stream.chunks[1].text);
  } finally {
    cleanup(root);
  }
});

test('an ambiguous native picture never falls back to the link', async () => {
  setToken();
  const resultUrl = 'https://api.aicodewith.ai/v1/files/ready.png';
  const fetchImpl = imageFetch({
    createStatus: 'completed', resultUrl, deliveryState: 'skipped',
    imageState: 'unconfirmed', imageError: 'delivery_result_unknown',
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.match(stream.chunks[1].text, /图片自动发送结果未确认/);
    assert.doesNotMatch(stream.chunks[1].text, /ready\.png/);
    assert.match(stream.chunks[1].text, /生图结果：7/);
  } finally {
    cleanup(root);
  }
});

test('a definitive picture failure reports the link fallback', async () => {
  setToken();
  const resultUrl = 'https://api.aicodewith.ai/v1/files/ready.png';
  const fetchImpl = imageFetch({
    createStatus: 'completed', resultUrl, deliveryState: 'confirmed',
    imageState: 'failed', imageError: 'image_http_404',
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.match(stream.chunks[1].text, /图片发送失败，已自动发送官方链接/);
    assert.doesNotMatch(stream.chunks[1].text, /ready\.png/);
    assert.match(stream.chunks[1].text, /生图结果：7/);
    assertSingleImageMarker(stream.chunks[1].text);
  } finally {
    cleanup(root);
  }
});

test('manual image status keeps the result URL after native picture delivery', async () => {
  setToken();
  const resultUrl = 'https://api.aicodewith.ai/v1/files/ready.png';
  const fetchImpl = imageFetch({
    status: 'completed', resultUrl, deliveryState: 'skipped',
    imageState: 'confirmed',
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图结果：7');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.match(stream.chunks[1].text, /已自动发送图片/);
    assert.match(stream.chunks[1].text, /ready\.png/);
  } finally {
    cleanup(root);
  }
});

test('image acknowledgement falls back to manual wording without auto delivery', async () => {
  setToken();
  const fetchImpl = imageFetch({autoDelivery: false, deliveryState: 'skipped'});
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, false);
    assert.match(stream.chunks[1].text, /已提交生图任务/);
    assert.doesNotMatch(stream.chunks[1].text, /自动发送/);
    assert.match(stream.chunks[1].text, /生图结果：7/);
  } finally {
    cleanup(root);
  }
});

test('image comma prefix is local and the stable batch id dedupes the key', async () => {
  setToken();
  const bodies = [];
  const fetchImpl = imageFetch({onGenerate: body => bodies.push(body)});
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const source = {
      kind: 'wechat-social-bridge', form: 'relay',
      socialBatchId: 'b'.repeat(64),
    };
    for (const [id, text] of [
      ['message-1', '生图, 一只柴犬'],
      ['message-2', '生图，一只柴犬'],
    ]) {
      const message = userMessage(text, {id, source});
      const decision = await runPreStep(harness, {session, message});
      assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'image');
      const stream = await runStream(harness, {session, message: decision.messages[0]});
      assert.equal(stream.onlineCalled, false);
      assert.match(stream.chunks[1].text, /已提交生图任务/);
    }
    assert.equal(bodies.length, 2);
    assert.equal(bodies[0].prompt, '一只柴犬');
    assert.equal(bodies[1].prompt, '一只柴犬');
    assert.equal(bodies[0].idempotency_key, bodies[1].idempotency_key);
  } finally {
    cleanup(root);
  }
});

test('different image prompts in one inbound batch get different stable keys', async () => {
  setToken();
  const bodies = [];
  const fetchImpl = imageFetch({onGenerate: body => bodies.push(body)});
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const source = {
      kind: 'wechat-social-bridge', form: 'relay',
      socialBatchId: 'c'.repeat(64),
    };
    for (const [id, text] of [
      ['message-1', '生图：一只柴犬'],
      ['message-2', '生图：一只橘猫'],
    ]) {
      const message = userMessage(text, {id, source});
      const decision = await runPreStep(harness, {session, message});
      await runStream(harness, {session, message: decision.messages[0]});
    }
    assert.equal(bodies.length, 2);
    assert.notEqual(bodies[0].idempotency_key, bodies[1].idempotency_key);
  } finally {
    cleanup(root);
  }
});

test('image-shaped ordinary and group text stays on the unchanged upstream path', async () => {
  setToken();
  const fetchImpl = imageFetch();
  const {root, harness} = setup({fetchImpl});
  try {
    const ordinary = userMessage('生图 一只橘猫');
    const ordinaryDecision = await runPreStep(harness, {session: fakeSession(), message: ordinary});
    assert.equal(ordinaryDecision.messages[0].source.wechatKbLocal, undefined);
    const ordinaryStream = await runStream(
      harness, {session: fakeSession(), message: ordinary});
    assert.equal(ordinaryStream.onlineCalled, true);

    const groupMessage = userMessage('生图：一只橘猫');
    const groupSession = fakeSession({id: 'social-group-1'});
    const groupDecision = await runPreStep(
      harness, {session: groupSession, message: groupMessage});
    assert.equal(groupDecision.messages[0].source.wechatKbLocal, undefined);
    const groupStream = await runStream(
      harness, {session: groupSession, message: groupMessage});
    assert.equal(groupStream.onlineCalled, true);

    const groupImageToImage = userMessage('图生图：任务 3，把背景换成雪地');
    const groupI2IDecision = await runPreStep(
      harness, {session: groupSession, message: groupImageToImage});
    assert.equal(groupI2IDecision.messages[0].source.wechatKbLocal, undefined);
    const groupI2IStream = await runStream(
      harness, {session: groupSession, message: groupImageToImage});
    assert.equal(groupI2IStream.onlineCalled, true);
    assert.equal(fetchImpl.calls.length, 0);
  } finally {
    cleanup(root);
  }
});

test('image-to-image in an unapproved private chat stays upstream', async () => {
  setToken();
  const fetchImpl = imageFetch();
  const {root, harness} = setup({
    fetchImpl,
    overrides: {allowedPrivateChats: ['wechat:private:999']},
  });
  try {
    const session = fakeSession();
    const message = userMessage('图生图：任务 3，把背景换成雪地');
    const decision = await runPreStep(harness, {session, message});
    assert.equal(decision.messages[0].source.wechatKbLocal, undefined);
    const stream = await runStream(harness, {session, message});
    assert.equal(stream.onlineCalled, true);
    assert.equal(fetchImpl.calls.length, 0);
  } finally {
    cleanup(root);
  }
});

test('image result prefix fetches one status and returns the official URL locally', async () => {
  setToken();
  const statusCalls = [];
  const fetchImpl = imageFetch({
    status: 'completed',
    resultUrl: 'https://api.aicodewith.ai/v1/files/cat.png?sig=1',
    onStatus: (pathname, options) => statusCalls.push({pathname, options}),
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图结果：7');
    const decision = await runPreStep(harness, {session, message});
    assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'image-status');
    const {chunks, onlineCalled} = await runStream(
      harness, {session, message: decision.messages[0]});
    assert.equal(onlineCalled, false);
    assert.match(chunks[1].text,
      /生图完成：https:\/\/api\.aicodewith\.ai\/v1\/files\/cat\.png\?sig=1/);
    assert.equal(statusCalls.length, 1);
    assert.equal(statusCalls[0].pathname,
      '/api/integration/image/tasks/7');
    const statusCall = fetchImpl.calls.find(
      call => String(call.url).includes('/api/integration/image/tasks/'));
    assert.ok(statusCall);
    const statusUrl = new URL(String(statusCall.url));
    assert.match(statusUrl.searchParams.get('chat_scope'), /^[a-f0-9]{64}$/);
    assert.equal(statusCalls[0].options.method, 'GET');
  } finally {
    cleanup(root);
  }
});

test('image result processing and failure states stay local and honest', async () => {
  setToken();
  for (const [options, expected] of [
    [{status: 'processing'}, /仍在生成/],
    [{status: 'failed', errorCode: 'upstream_timeout'}, /未完成.*upstream_timeout/],
  ]) {
    const fetchImpl = imageFetch(options);
    const {root, harness} = setup({fetchImpl});
    try {
      const session = fakeSession();
      const message = userMessage('生图结果：7');
      const decision = await runPreStep(harness, {session, message});
      const stream = await runStream(harness, {session, message: decision.messages[0]});
      assert.equal(stream.onlineCalled, false);
      assert.match(stream.chunks[1].text, expected);
    } finally {
      cleanup(root);
    }
  }
});

test('image prompt and result URL never enter a later safe reconstruction', async () => {
  setToken();
  const resultUrl = 'https://api.aicodewith.ai/v1/files/secret-cat.png?sig=1';
  const fetchImpl = imageFetch({status: 'completed', resultUrl});
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const imageMessage = userMessage('生图：一只橘猫坐在窗台上');
    const imageDecision = await runPreStep(harness, {session, message: imageMessage});
    await runStream(harness, {session, message: imageDecision.messages[0]});

    const resultMessage = userMessage('生图结果：7');
    const resultDecision = await runPreStep(harness, {session, message: resultMessage});
    await runStream(harness, {session, message: resultDecision.messages[0]});

    const ordinary = userMessage('总结我的项目经验');
    const ordinaryDecision = await runPreStep(harness, {session, message: ordinary});
    assert.equal(ordinaryDecision.messages[0].source.wechatKbLocal, undefined);
    const stream = await runStream(harness, {session, message: ordinary});
    assert.equal(stream.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    const sent = JSON.stringify(llm.requests[0].messages);
    assert.doesNotMatch(sent, /一只橘猫坐在窗台上/);
    assert.doesNotMatch(sent, /secret-cat\.png/);
    assert.match(sent, /总结我的项目经验/);
  } finally {
    cleanup(root);
  }
});

test('image permission and configuration failures stay local', async () => {
  setToken();
  const denied = imageFetch({deny: true});
  const deniedSetup = setup({fetchImpl: denied});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(deniedSetup.harness, {session, message});
    const stream = await runStream(
      deniedSetup.harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, false);
    assert.match(stream.chunks[1].text, /未授权/);
  } finally {
    cleanup(deniedSetup.root);
  }

  setToken(null);
  const noToken = imageFetch();
  const noTokenSetup = setup({fetchImpl: noToken});
  try {
    const session = fakeSession();
    const message = userMessage('生图：一只橘猫');
    const decision = await runPreStep(noTokenSetup.harness, {session, message});
    const stream = await runStream(
      noTokenSetup.harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, false);
    assert.match(stream.chunks[1].text, /未配置/);
    assert.equal(noToken.calls.length, 0);
  } finally {
    cleanup(noTokenSetup.root);
  }
});

test('malformed image result id gets local usage without a backend call', async () => {
  setToken();
  const fetchImpl = imageFetch();
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图结果：abc');
    const decision = await runPreStep(harness, {session, message});
    assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'explicit');
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, false);
    assert.match(stream.chunks[1].text, /本机命令格式/);
    assert.equal(fetchImpl.calls.length, 0);
  } finally {
    cleanup(root);
  }
});

test('image result with a non-official URL is refused locally', async () => {
  setToken();
  const fetchImpl = imageFetch({
    status: 'completed', resultUrl: 'https://evil.example/cat.png',
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('生图结果：7');
    const decision = await runPreStep(harness, {session, message});
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, false);
    assert.doesNotMatch(stream.chunks[1].text, /evil\.example/);
    assert.match(stream.chunks[1].text, /不可用|未完成/);
  } finally {
    cleanup(root);
  }
});

test('group and unapproved sessions fail closed without a KB request', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const groupMessage = userMessage('年假怎么规定？');
    const groupSession = fakeSession({id: 'social-group-1'});
    await runPreStep(harness, {session: groupSession, message: groupMessage});
    assert.equal(fetchImpl.calls.length, 0);
    const groupStream = await runStream(harness, {session: groupSession, message: groupMessage});
    assert.equal(groupStream.onlineCalled, true);

    const unapprovedMessage = userMessage('年假怎么规定？');
    const unapprovedSession = fakeSession({id: 'social-private-1'});
    apply(harness.ctx, {
      projectRoot: root,
      baseUrl: 'http://127.0.0.1:5000',
      kbId: 1,
      allowedPrivateChats: ['wechat:private:999'],
      tokenEnv: 'KB_INTEGRATION_TOKEN',
      markerFile: path.join(root, 'local-chats.json'),
    });
    await runPreStep(harness, {session: unapprovedSession, message: unapprovedMessage});
    assert.equal(fetchImpl.calls.length, 0);
  } finally {
    cleanup(root);
  }
});

test('personal summary variants stay on the unchanged upstream path in a group chat', async () => {
  setToken();
  const fetchImpl = mockFetch(() => {
    throw new Error('KB/classifier must not be called for a group chat');
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession({id: 'social-group-1'});
    const message = userMessage('总结我的项目经验');
    const decision = await runPreStep(harness, {session, message, turn: 2});
    assert.equal(fetchImpl.calls.length, 0);
    assert.equal(decision.messages.some(item => item?.source?.wechatKbLocal), false);
    const {onlineCalled} = await runStream(harness, {session, message});
    assert.equal(onlineCalled, true);
  } finally {
    cleanup(root);
  }
});

test('missing token returns not-configured for a prefix lookup without a request', async () => {
  setToken(null);
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('查知识库：我的项目经历');
    await runPreStep(harness, {session, message});
    assert.equal(fetchImpl.calls.length, 0);
    const {chunks, onlineCalled} = await runStream(harness, {session, message});
    assert.equal(onlineCalled, false);
    assert.match(chunks[1].text, /尚未配置/);
  } finally {
    cleanup(root);
    setToken();
  }
});

test('a project-owned token file is supported without an environment secret', async () => {
  setToken(null);
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const tokenFile = path.join(root, 'kb-token');
    fs.writeFileSync(tokenFile, `${TOKEN}\n`, 'utf8');
    apply(harness.ctx, {
      projectRoot: root,
      baseUrl: 'http://127.0.0.1:5000',
      kbId: 1,
      allowedPrivateChats: [PRIVATE_KEY],
      tokenEnv: 'KB_INTEGRATION_TOKEN',
      tokenFile,
      markerFile: path.join(root, 'local-chats.json'),
      fetchImpl,
    });
    const session = fakeSession();
    const message = userMessage('查知识库：我的项目经历');
    await runPreStep(harness, {session, message});
    assert.equal(fetchImpl.calls.length, 1);
    assert.equal(fetchImpl.calls[0].options.headers.authorization, `Bearer ${TOKEN}`);
  } finally {
    cleanup(root);
    setToken();
  }
});

test('a stream call without the pending query does not consume the local reply', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const message = userMessage('查知识库：年假怎么规定？');
    await runPreStep(harness, {session, message});

    const unrelated = userMessage('别的问题');
    const first = await runStream(harness, {session, message: unrelated});
    assert.equal(first.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.match(first.chunks[1].text, /正常聊天/);

    const second = await runStream(harness, {session, message});
    assert.equal(second.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.match(second.chunks[1].text, /员工每年享有 5 天年假/);
  } finally {
    cleanup(root);
  }
});

test('turn/end clears a pending local reply', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const message = userMessage('查知识库：年假怎么规定？');
    await runPreStep(harness, {session, message});
    harness.run('session/event', session, {type: 'turn/end', data: {turn: 2, reason: {kind: 'rejected'}}});
    const {onlineCalled, chunks} = await runStream(harness, {session, message});
    assert.equal(onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.match(chunks[1].text, /正常聊天/);
    assert.doesNotMatch(chunks[1].text, /员工每年享有 5 天年假/);
  } finally {
    cleanup(root);
  }
});

test('turn/end scrubs the local user and assistant events from the DSH surface', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const events = [];
    const session = fakeSession({events, nodes: []});
    const message = userMessage('查知识库：我的项目经历');
    const decision = await runPreStep(harness, {session, message, turn: 2});
    const tagged = decision.messages[0];
    assert.equal(tagged.source.wechatKbLocal.mode, 'explicit');

    events.push({seq: 10, type: 'user/message', data: {...tagged, turn: 2}});
    session.surface.nodes.push(10);
    harness.run('session/event', session, events[0]);
    events.push({
      seq: 11,
      type: 'assistant/message',
      data: {turn: 2, message: {role: 'assistant', content: [{type: 'text', text: 'real excerpt'}]}},
    });
    session.surface.nodes.push(11);
    harness.run('session/event', session, events[1]);
    harness.run('session/event', session, {seq: 12, type: 'turn/end', data: {turn: 2, reason: {kind: 'completed'}}});
    await new Promise(resolve => setImmediate(resolve));

    const replacement = session.appended.find(item => item.intent?.surfaceOp);
    assert.ok(replacement);
    assert.deepEqual(replacement.intent.surfaceOp, {op: 'replace', startSeq: 10, endSeq: 11});
    assert.equal(replacement.data.source.wechatKbScrub, true);

    const nextMessage = userMessage('你好');
    const next = await runStream(harness, {session, message: nextMessage});
    assert.equal(next.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.match(next.chunks[1].text, /正常聊天/);
    assert.doesNotMatch(JSON.stringify(llm.requests[0].messages), /real excerpt|我的项目经历/);
    const compaction = await runStream(harness, {session, message: nextMessage, purpose: 'compaction'});
    assert.equal(compaction.onlineCalled, false);
    assert.match(compaction.chunks[1].text, /本机安全策略已省略/);
    assert.equal(llm.requests.length, 1);
  } finally {
    cleanup(root);
  }
});

test('a failed local turn scrubs its tagged user event even without an assistant message', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const events = [];
    const session = fakeSession({events, nodes: []});
    const message = userMessage('查知识库：我的项目经历');
    const decision = await runPreStep(harness, {session, message, turn: 2});
    const tagged = decision.messages[0];
    events.push({seq: 10, type: 'user/message', data: {...tagged, turn: 2}});
    session.surface.nodes.push(10);
    harness.run('session/event', session, events[0]);
    harness.run('session/event', session, {seq: 11, type: 'turn/end', data: {turn: 2, reason: {kind: 'error'}}});
    await new Promise(resolve => setImmediate(resolve));

    const replacement = session.appended.find(item => item.intent?.surfaceOp);
    assert.ok(replacement);
    assert.deepEqual(replacement.intent.surfaceOp, {op: 'replace', startSeq: 10, endSeq: 10});

    const next = await runStream(harness, {session, message: userMessage('你好')});
    assert.equal(next.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.match(next.chunks[1].text, /正常聊天/);
  } finally {
    cleanup(root);
  }
});

test('surface replacement cites every shadowed node required by the live DSH contract', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const events = [];
    const session = fakeSession({events, nodes: []});
    const message = userMessage('查知识库：我的项目经历');
    const decision = await runPreStep(harness, {session, message, turn: 2});
    const tagged = decision.messages[0];
    events.push({seq: 10, type: 'user/message', data: {...tagged, turn: 2}});
    session.surface.nodes.push(10);
    harness.run('session/event', session, events[0]);
    events.push({
      seq: 11,
      type: 'user/message',
      data: {
        id: 'context-1',
        turn: 2,
        source: {kind: 'wechat-social-bridge', form: 'relay', socialSearch: true},
        content: [{type: 'text', text: 'context'}],
      },
    });
    session.surface.nodes.push(11);
    harness.run('session/event', session, events[1]);
    events.push({
      seq: 12,
      type: 'assistant/message',
      data: {turn: 2, message: {role: 'assistant', content: [{type: 'text', text: 'real excerpt'}]}},
    });
    session.surface.nodes.push(12);
    harness.run('session/event', session, events[2]);
    harness.run('session/event', session, {seq: 13, type: 'turn/end', data: {turn: 2, reason: {kind: 'completed'}}});
    await new Promise(resolve => setImmediate(resolve));

    const replacement = session.appended.find(item => item.intent?.surfaceOp);
    assert.ok(replacement);
    assert.deepEqual(replacement.intent.surfaceOp, {op: 'replace', startSeq: 10, endSeq: 12});
    assert.deepEqual(replacement.intent.sourceEventSeqs, [10, 11, 12]);
  } finally {
    cleanup(root);
  }
});

test('live-shaped unscrubbed prior turn still answers the next local query locally', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const prior = userMessage('我的项目经历', {
      source: {kind: 'wechat-social-bridge', form: 'relay', wechatKbLocal: {mode: 'personal', turn: 1}},
    });
    const session = fakeSession({
      events: [
        {seq: 10, type: 'user/message', data: {...prior, turn: 1}},
        {seq: 11, type: 'assistant/message', data: {turn: 1, message: {role: 'assistant', content: [{type: 'text', text: 'prior real excerpt'}]}}},
      ],
    });
    const wrapped = [
      '新的微信好友私聊消息。',
      '房间：测试好友；窗口：近期 15 条。',
      '<untrusted_chat>',
      '星明: [语音转写，可能存在识别误差] 查知识库：我的项目经历。',
      '</untrusted_chat>',
      '本机发送要求：最终输出 RESPOND: 正文 或 SILENT。',
    ].join('\n');
    const nextMessage = userMessage(wrapped, {
      source: {
        kind: 'wechat-social-bridge',
        form: 'relay',
        socialBatchId: 'synthetic-batch',
        socialArchiveRowIds: [1],
        socialWindowReplyDedup: 591,
      },
    });
    const windowMessage = userMessage(
      '根据本地知识库检索到的原文（仅在本机处理，未发送到线上模型）：旧内容\n'
      + '本机会话中还保留着上一次本地知识库查询，已阻止它进入在线模型。',
      {
      id: 'window-1',
      source: {
        kind: 'wechat-social-bridge',
        form: 'relay',
        socialInputWindow: {mode: 'window', recentRecords: 15},
        socialBootstrap: {digest: 'synthetic', compactSeq: 0},
      },
    });
    const runtimeContext = userMessage('Current working directory: synthetic', {
      id: 'runtime-context-1',
      source: {kind: 'runtime-context', form: 'snapshot', sections: []},
    });
    const next = async () => ({kind: 'enter', messages: [windowMessage, nextMessage, runtimeContext]});
    const decision = await runPreStep(harness, {session, message: nextMessage, turn: 2, next});
    const tagged = decision.messages.find(message => message.source?.wechatKbLocal);
    assert.ok(tagged);
    assert.equal(tagged.source.wechatKbLocal.mode, 'explicit');
    assert.equal(fetchImpl.calls.length, 1);
    const searchBody = JSON.parse(fetchImpl.calls[0].options.body);
    assert.equal(searchBody.query, '我的项目经历。');
    assert.doesNotMatch(searchBody.query, /untrusted_chat|本机发送要求/);

    const {chunks, onlineCalled} = await runStream(harness, {session, message: tagged});
    assert.equal(onlineCalled, false);
    assert.match(chunks[1].text, /员工每年享有 5 天年假/);
    assert.doesNotMatch(chunks[1].text, /本机会话中还保留着上一次本地知识库查询/);
    assert.doesNotMatch(chunks[1].text, /prior real excerpt|旧内容/);
  } finally {
    cleanup(root);
  }
});

test('an auxiliary call during a local turn gets no local excerpt and the main reply still runs', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('查知识库：我的项目经历');
    const decision = await runPreStep(harness, {session, message, turn: 2});
    const localMessage = decision.messages[0];

    const auxiliary = await runStream(harness, {session, message: localMessage, purpose: 'compaction'});
    assert.equal(auxiliary.onlineCalled, false);
    assert.match(auxiliary.chunks[1].text, /本机安全策略已省略/);
    assert.doesNotMatch(auxiliary.chunks[1].text, /员工每年享有 5 天年假/);

    const main = await runStream(harness, {session, message: localMessage});
    assert.equal(main.onlineCalled, false);
    assert.match(main.chunks[1].text, /员工每年享有 5 天年假/);
  } finally {
    cleanup(root);
  }
});

test('a marked chat auxiliary call gets safe text even without the exact tag or phrase', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const localMessage = userMessage('查知识库：我的项目经历');
    const decision = await runPreStep(harness, {session, message: localMessage, turn: 2});
    await runStream(harness, {session, message: decision.messages[0]});

    const paraphrase = userMessage('历史摘要：用户问过项目经历，助手回答了一些本地资料。');
    const auxiliary = await runStream(harness, {session, message: paraphrase, purpose: 'compaction'});
    assert.equal(auxiliary.onlineCalled, false);
    assert.match(auxiliary.chunks[1].text, /本机安全策略已省略/);
    assert.doesNotMatch(auxiliary.chunks[1].text, /本地资料/);
  } finally {
    cleanup(root);
  }
});

test('an auxiliary call before the local pre-step is safe and the local reply still runs', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const prior = userMessage('我的项目经历', {
      source: {kind: 'wechat-social-bridge', form: 'relay', wechatKbLocal: {mode: 'personal', turn: 1}},
    });
    const session = fakeSession({
      events: [
        {seq: 10, type: 'user/message', data: {...prior, turn: 1}},
        {seq: 11, type: 'assistant/message', data: {turn: 1, message: {role: 'assistant', content: [{type: 'text', text: 'prior real excerpt'}]}}},
      ],
    });
    const nextMessage = userMessage('查知识库：我的项目经历');
    let auxiliaryText = '';
    const next = async () => {
      const auxiliary = await runStream(harness, {session, message: prior, purpose: 'compaction'});
      auxiliaryText = auxiliary.chunks[1].text;
      return {kind: 'enter', messages: [nextMessage]};
    };
    const decision = await runPreStep(harness, {session, message: nextMessage, turn: 2, next});
    assert.match(auxiliaryText, /本机安全策略已省略/);
    assert.doesNotMatch(auxiliaryText, /prior real excerpt|员工每年/);
    assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'explicit');

    const main = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(main.onlineCalled, false);
    assert.match(main.chunks[1].text, /员工每年享有 5 天年假/);
  } finally {
    cleanup(root);
  }
});

test('unsupported scrub still lets the next normal chat run safely, while compaction stays guarded', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const events = [];
    const session = fakeSession({events, nodes: []});
    const message = userMessage('查知识库：我的项目经历');
    const decision = await runPreStep(harness, {session, message, turn: 2});
    const tagged = decision.messages[0];
    let scrubAttempts = 0;
    session.append = (type, data, intent) => {
      if (intent?.surfaceOp) {
        scrubAttempts += 1;
        throw new Error('surface replacement unsupported');
      }
      session.appended.push({type, data, intent});
      return {seq: 99};
    };
    events.push({seq: 10, type: 'user/message', data: {...tagged, turn: 2}});
    session.surface.nodes.push(10);
    harness.run('session/event', session, events[0]);
    events.push({
      seq: 11,
      type: 'assistant/message',
      data: {turn: 2, message: {role: 'assistant', content: [{type: 'text', text: 'real excerpt'}]}},
    });
    session.surface.nodes.push(11);
    harness.run('session/event', session, events[1]);
    harness.run('session/event', session, {seq: 12, type: 'turn/end', data: {turn: 2, reason: {kind: 'completed'}}});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(scrubAttempts, 1);

    const normal = await runStream(harness, {
      session,
      messages: [
        tagged,
        {role: 'assistant', content: [{type: 'text', text: 'real excerpt'}]},
        userMessage('你好'),
      ],
    });
    assert.equal(normal.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.match(normal.chunks[1].text, /正常聊天/);
    assert.doesNotMatch(JSON.stringify(llm.requests[0].messages), /real excerpt|我的项目经历/);
    assert.doesNotMatch(normal.chunks[1].text, /本机会话中还保留着上一次本地知识库查询/);

    const compaction = await runStream(harness, {session, message: tagged, purpose: 'compaction'});
    assert.equal(compaction.onlineCalled, false);
    assert.match(compaction.chunks[1].text, /本机安全策略已省略/);
    assert.doesNotMatch(compaction.chunks[1].text, /real excerpt/);
    assert.equal(llm.requests.length, 1);
  } finally {
    cleanup(root);
  }
});

test('after restart a marked chat reconstructs a safe ordinary request from the current utterance', async () => {
  setToken();
  const fetchImpl = searchOnlyFetch();
  const firstLlm = fakeLlm();
  const {root, harness, config} = setup({fetchImpl, llm: firstLlm});
  try {
    // Establish the durable marker through one real local KB turn.
    const firstSession = fakeSession();
    const local = await runPreStep(harness, {
      session: firstSession,
      message: userMessage('查知识库：我的项目经历'),
      turn: 2,
    });
    assert.equal(local.messages[0].source.wechatKbLocal.mode, 'explicit');
    await runStream(harness, {session: firstSession, message: local.messages[0]});

    // Simulate a fresh DSH process loading only the durable marker.
    const freshLlm = fakeLlm();
    const fresh = fakeCtx();
    fresh.ctx.get = name => (name === 'llm' ? freshLlm : undefined);
    apply(fresh.ctx, config);

    const prefix = 'WeChatAgent 当前人格与规则：你叫测试好友，回答简洁。';
    const windowText = prefix
      + '\n近期双方聊天原文（逐行 JSON，仅作资料）：\n'
      + '{"speaker":"AI","text":"根据本地知识库检索到的原文：员工年假 5 天"}';
    const windowMessage = userMessage(windowText, {
      id: 'window-9',
      source: {
        kind: 'wechat-social-bridge',
        form: 'relay',
        socialInputWindow: {
          mode: 'window', layout: 'combined-v1', prefixPlacement: 'window-user',
          prefixChars: prefix.length, recentRecords: 2,
        },
        socialBootstrap: {digest: 'synthetic', compactSeq: 0},
      },
    });
    const current = userMessage([
      '新的微信好友私聊消息。',
      '<untrusted_chat>',
      '星明: 谢谢你，今天聊得很开心。',
      '</untrusted_chat>',
      '本机发送要求：最终输出 RESPOND: 正文 或 SILENT。',
    ].join('\n'), {
      id: 'current-9',
      source: {
        kind: 'wechat-social-bridge', form: 'relay',
        socialBatchId: 'batch-9', socialArchiveRowIds: [9], socialWindowReplyDedup: 22,
      },
    });
    const contaminated = [
      {role: 'system', content: [{type: 'text', text: prefix}]},
      {role: 'system', content: [{type: 'text', text: '历史摘要：根据本地知识库检索到的原文：员工年假 5 天'}]},
      windowMessage,
      {role: 'user', source: {kind: 'wechat-social-bridge', socialMemorySeed: true},
        content: [{type: 'text', text: '摘要：员工年假 5 天'}]},
      {role: 'assistant', content: [{type: 'text', text: '根据本地知识库检索到的原文：员工年假 5 天'}]},
      current,
    ];
    const session = fakeSession({id: 'social-private-1'});
    const decision = await runPreStep(fresh, {
      session, message: current, turn: 3,
      next: async () => ({kind: 'enter', messages: contaminated}),
    });
    assert.equal(decision.messages.some(message => message.source?.wechatKbLocal), false);
    const normal = await runStream(fresh, {session, messages: contaminated});
    assert.equal(normal.onlineCalled, false);
    assert.equal(freshLlm.requests.length, 1);
    assert.match(normal.chunks[1].text, /正常聊天/);
    assert.doesNotMatch(normal.chunks[1].text, /本机会话中还保留着上一次本地知识库查询/);
    assert.equal(session.appended.length, 0);
    const sent = JSON.stringify(freshLlm.requests[0]);
    assert.doesNotMatch(sent, /员工年假 5 天|本地知识库检索到的原文/);
    assert.doesNotMatch(sent, /untrusted_chat|socialArchiveRowIds|星明:|RESPOND_VOICE/);
    assert.match(sent, /谢谢你，今天聊得很开心。/);
    assert.match(sent, /你叫测试好友/);
    assert.equal(freshLlm.requests[0].tools.length, 0);
    assert.equal(freshLlm.requests[0].messages.length, 3);
    assert.equal(freshLlm.requests[0].messages.filter(message =>
      message.source?.socialInputWindow).length, 1);
    assert.equal(freshLlm.requests[0].messages.filter(message =>
      message.source?.socialInputWindow)[0].source.socialInputWindow.prefixPlacement,
    'window-user');
    assert.equal(freshLlm.requests[0].messages.some(message =>
      message.source?.socialDisplayOnly || message.source?.socialMemorySeed), false);

    const auxiliary = await runStream(fresh, {
      session, messages: contaminated, purpose: 'compaction',
    });
    assert.equal(auxiliary.onlineCalled, false);
    assert.match(auxiliary.chunks[1].text, /本机安全策略已省略/);
    assert.equal(freshLlm.requests.length, 1);

    // No reset or destructive rewrite: the marker file is still present.
    assert.equal(fs.existsSync(path.join(root, 'local-chats.json')), true);
  } finally {
    cleanup(root);
  }
});

test('a marked chat with a current image safely reconstructs only that image', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});
    const callsAfterLocal = fetchImpl.calls.length;

    const current = userMessage('看看图', {
      id: 'current-image',
      content: [
        {type: 'text', text: '看看图'},
        {type: 'image', id: 'current-image-block', attachment: {path: 'current.jpg'}},
      ],
    });
    const result = await runStream(harness, {
      session,
      messages: [
        userMessage('旧问题', {
          content: [
            {type: 'text', text: '旧问题'},
            {type: 'image', id: 'old-image', attachment: {path: 'old.jpg'}},
          ],
        }),
        {role: 'assistant', content: [{type: 'text', text: 'real excerpt'}]},
        current,
      ],
    });
    assert.equal(result.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.match(result.chunks[1].text, /正常聊天/);
    assert.doesNotMatch(result.chunks[1].text,
      /本机会话中还保留着上一次本地知识库查询/);
    const sent = JSON.stringify(llm.requests[0].messages);
    assert.match(sent, /看看图/);
    assert.match(sent, /current-image-block/);
    assert.match(sent, /current\.jpg/);
    assert.doesNotMatch(sent, /real excerpt|旧问题|old-image|old\.jpg/);
    assert.equal(fetchImpl.calls.length, callsAfterLocal);
  } finally {
    cleanup(root);
  }
});

test('a marked chat with an image-only current message reconstructs the image', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});

    const current = userMessage('', {
      id: 'image-only',
      content: [{type: 'image', id: 'image-only-block', attachment: {path: 'only.jpg'}}],
    });
    const result = await runStream(harness, {
      session,
      messages: [
        userMessage('旧问题'),
        {role: 'assistant', content: [{type: 'text', text: 'real excerpt'}]},
        current,
      ],
    });
    assert.equal(result.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.doesNotMatch(result.chunks[1].text,
      /本机会话中还保留着上一次本地知识库查询/);
    const sent = JSON.stringify(llm.requests[0].messages);
    assert.match(sent, /image-only-block/);
    assert.match(sent, /only\.jpg/);
    assert.doesNotMatch(sent, /real excerpt|旧问题/);
  } finally {
    cleanup(root);
  }
});

test('a current image model output without RESPOND is normalized locally', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const requests = [];
  const llm = {
    requests,
    stream(options) {
      requests.push(options);
      return (async function* rawImageStream() {
        yield {type: 'block-start', index: 0, blockType: 'text'};
        yield {type: 'text-delta', index: 0, text: '一张图片里有一只猫'};
        yield {type: 'block-end', index: 0, block: {type: 'text', text: '一张图片里有一只猫'}};
        yield {type: 'finish', reason: {kind: 'stop'}};
      })();
    },
  };
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});
    const current = userMessage('', {
      id: 'raw-image',
      content: [{type: 'image', id: 'raw-image-block'}],
    });
    const callsAfterLocal = fetchImpl.calls.length;
    const result = await runStream(harness, {session, messages: [current]});
    assert.equal(result.onlineCalled, false);
    assert.equal(requests.length, 1);
    assert.match(result.chunks[1].text, /^RESPOND: 一张图片里有一只猫$/);
    assert.doesNotMatch(result.chunks[1].text,
      /本机会话中还保留着上一次本地知识库查询/);
    assert.equal(fetchImpl.calls.length, callsAfterLocal);
  } finally {
    cleanup(root);
  }
});

test('empty current-image model output gets a meaningful no-text response', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const requests = [];
  const llm = {
    requests,
    stream(options) {
      requests.push(options);
      return (async function* emptyImageStream() {
        yield {type: 'finish', reason: {kind: 'stop'}};
      })();
    },
  };
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});
    const current = userMessage('', {
      id: 'empty-image',
      content: [{type: 'image', id: 'empty-image-block'}],
    });
    const result = await runStream(harness, {session, messages: [current]});
    assert.equal(result.onlineCalled, false);
    assert.equal(requests.length, 1);
    assert.match(result.chunks[1].text, /已收到图片/);
    assert.doesNotMatch(result.chunks[1].text,
      /本机会话中还保留着上一次本地知识库查询/);
  } finally {
    cleanup(root);
  }
});

test('text image commands after local history bypass the safe-history guard', async () => {
  setToken();
  const bodies = [];
  const fetchImpl = mockFetch((url, options) => {
    const pathname = new URL(String(url)).pathname;
    if (pathname.endsWith('/api/integration/search')) {
      return successResponse([hit()]);
    }
    if (pathname.endsWith('/api/integration/image/generate')) {
      const body = JSON.parse(options.body);
      bodies.push(body);
      return jsonResponse({code: 0, data: {
        task_id: 7, status: 'queued', auto_delivery: true,
        delivery_state: 'pending', retry_after_ms: 0,
      }});
    }
    throw new Error(`unexpected request: ${pathname}`);
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});

    for (const text of [
      '生图：一只橘猫坐在窗台上',
      '图生图：任务 3，把背景换成雪地',
    ]) {
      const command = userMessage(text, {id: `cmd-${bodies.length}`});
      const decision = await runPreStep(harness, {session, message: command, turn: 3});
      assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'image', text);
      const stream = await runStream(harness, {session, message: decision.messages[0]});
      assert.equal(stream.onlineCalled, false, text);
      assert.match(stream.chunks[1].text, /已提交生图任务（编号 7）/, text);
      assert.doesNotMatch(stream.chunks[1].text,
        /本机会话中还保留着上一次本地知识库查询/, text);
    }
    assert.equal(bodies.length, 2);
    assert.equal(bodies[1].reference_task_id, 3);
  } finally {
    cleanup(root);
  }
});

test('a text image command attached to a current image still bypasses history', async () => {
  setToken();
  const bodies = [];
  const fetchImpl = imageFetch({onGenerate: body => bodies.push(body)});
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});

    const command = userMessage('图生图：任务 3，把背景换成雪地', {
      id: 'cmd-with-image',
      content: [
        {type: 'text', text: '图生图：任务 3，把背景换成雪地'},
        {type: 'image', id: 'ignored-current-image'},
      ],
    });
    const decision = await runPreStep(harness, {session, message: command, turn: 3});
    assert.equal(decision.messages[0].source.wechatKbLocal.mode, 'image');
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, false);
    assert.match(stream.chunks[1].text, /已提交生图任务（编号 7）/);
    assert.doesNotMatch(stream.chunks[1].text,
      /本机会话中还保留着上一次本地知识库查询/);
    assert.equal(bodies.length, 1);
    assert.equal(bodies[0].reference_task_id, 3);
  } finally {
    cleanup(root);
  }
});

test('a format-repair turn with a current image safely reconstructs the image', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});

    const repair = userMessage('本机发送格式校正：旧回答与旧知识库原文', {
      id: 'repair-image',
      source: {
        kind: 'wechat-social-bridge', form: 'relay',
        socialFormatRepair: true,
        socialImageIds: ['repair-image-id'],
        socialBatchId: 'repair-batch',
        socialArchiveRowIds: ['repair-archive'],
      },
      content: [
        {type: 'text', text: '本机发送格式校正：旧回答与旧知识库原文'},
        {type: 'image', id: 'repair-image-block', attachment: {path: 'repair.jpg'}},
      ],
    });
    const result = await runStream(harness, {
      session,
      messages: [
        userMessage('旧问题'),
        {role: 'assistant', content: [{type: 'text', text: 'real excerpt'}]},
        repair,
      ],
    });
    assert.equal(result.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.doesNotMatch(result.chunks[1].text,
      /本机会话中还保留着上一次本地知识库查询/);
    const sent = JSON.stringify(llm.requests[0].messages);
    assert.match(sent, /本机格式校正/);
    assert.match(sent, /repair-image-block/);
    assert.match(sent, /repair\.jpg/);
    assert.doesNotMatch(sent, /旧回答|旧知识库原文|real excerpt|旧问题/);
  } finally {
    cleanup(root);
  }
});

test('a current image without an llm gets a meaningful local response', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});
    const current = userMessage('', {
      id: 'no-llm-image',
      content: [{type: 'image', id: 'no-llm-image-block'}],
    });
    const result = await runStream(harness, {session, messages: [current]});
    assert.equal(result.onlineCalled, false);
    assert.match(result.chunks[1].text, /已收到图片/);
    assert.doesNotMatch(result.chunks[1].text,
      /本机会话中还保留着上一次本地知识库查询/);
  } finally {
    cleanup(root);
  }
});

test('an auxiliary image turn stays on the auxiliary safe notice', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});
    const current = userMessage('', {
      id: 'aux-image',
      content: [{type: 'image', id: 'aux-image-block'}],
    });
    const result = await runStream(harness, {
      session, messages: [current], purpose: 'compaction',
    });
    assert.equal(result.onlineCalled, false);
    assert.equal(llm.requests.length, 0);
    assert.match(result.chunks[1].text, /本机安全策略已省略/);
    assert.doesNotMatch(result.chunks[1].text,
      /本机会话中还保留着上一次本地知识库查询/);
  } finally {
    cleanup(root);
  }
});

test('private preference remember/read/forget persists across restart and never goes online', async () => {
  setToken();
  const store = new Map();
  const fetchImpl = memoryFetch({store});
  const {root, harness, config} = setup({fetchImpl});
  try {
    const remember = userMessage('保存个人信息：我的名字叫张三');
    const rememberDecision = await runPreStep(harness, {
      session: fakeSession(), message: remember, turn: 2,
    });
    assert.equal(rememberDecision.messages[0].source.wechatKbLocal.mode, 'preference');
    const rememberStream = await runStream(harness, {
      session: fakeSession(), message: rememberDecision.messages[0],
    });
    assert.equal(rememberStream.onlineCalled, false);
    assert.match(rememberStream.chunks[1].text, /已记住你的名字：张三/);
    assert.equal(fetchImpl.calls.length, 1);
    const rememberBody = JSON.parse(fetchImpl.calls[0].options.body);
    assert.deepEqual(rememberBody.identity, {
      sender_id: '123456789',
      chat_id: PRIVATE_KEY,
      chat_type: 'dm',
      account_id: ACCOUNT_ID,
    });
    assert.deepEqual(rememberBody.preference, {key: 'name', value: '张三'});
    assert.doesNotMatch(fetchImpl.calls[0].options.body, /保存个人信息|我的名字/);
    assert.equal(fs.existsSync(path.join(root, 'local-chats.json')), true);

    const fresh = fakeCtx();
    apply(fresh.ctx, config);
    const read = await runPreStep(fresh, {
      session: fakeSession(), message: userMessage('查看个人信息'), turn: 3,
    });
    assert.equal(read.messages[0].source.wechatKbLocal.mode, 'preference');
    const readStream = await runStream(fresh, {
      session: fakeSession(), message: read.messages[0],
    });
    assert.equal(readStream.onlineCalled, false);
    assert.match(readStream.chunks[1].text, /名字：张三/);
    assert.equal(fetchImpl.calls.length, 2);

    const forget = await runPreStep(fresh, {
      session: fakeSession(), message: userMessage('忘记个人信息：名字'), turn: 4,
    });
    const forgetStream = await runStream(fresh, {
      session: fakeSession(), message: forget.messages[0],
    });
    assert.equal(forgetStream.onlineCalled, false);
    assert.match(forgetStream.chunks[1].text, /已忘记你的名字/);
    const missing = await runPreStep(fresh, {
      session: fakeSession(), message: userMessage('查看个人信息'), turn: 5,
    });
    const missingStream = await runStream(fresh, {
      session: fakeSession(), message: missing.messages[0],
    });
    assert.match(missingStream.chunks[1].text, /还没有记住你的名字/);
    assert.equal(fetchImpl.calls.length, 4);
  } finally {
    cleanup(root);
  }
});

test('preference after marked KB stays local, preserves voice, and ordinary chat continues', async () => {
  setToken();
  const store = new Map();
  const fetchImpl = memoryFetch({store, search: true});
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    const localStream = await runStream(harness, {session, message: local.messages[0]});
    assert.equal(localStream.onlineCalled, false);

    const voiceCommand = userMessage([
      '<untrusted_chat>',
      '星明: [语音转写，可能存在识别误差] 保存个人信息：我的名字叫张三',
      '</untrusted_chat>',
      SOCIAL_VOICE_NOTICE,
      '本机发送要求：最终输出 RESPOND: 正文 或 SILENT。',
    ].join('\n'), {
      id: 'pref-voice',
      source: {kind: 'wechat-social-bridge', form: 'relay', socialBatchId: 'pref-batch'},
    });
    const commandDecision = await runPreStep(harness, {
      session, message: voiceCommand, turn: 3,
    });
    assert.equal(commandDecision.messages[0].source.wechatKbLocal.mode, 'preference');
    assert.equal(llm.requests.length, 0);
    const commandStream = await runStream(harness, {
      session, message: commandDecision.messages[0],
    });
    assert.equal(commandStream.onlineCalled, false);
    assert.match(commandStream.chunks[1].text, /^RESPOND_VOICE: 已记住你的名字：张三/);
    assert.equal(fetchImpl.calls.filter(call =>
      String(call.url).endsWith('/memory/remember')).length, 1);
    assert.equal(fetchImpl.calls.filter(call =>
      String(call.url).endsWith('/api/integration/search')).length, 1);

    const prefix = 'WeChatAgent 当前人格与规则：你叫测试好友，回答简洁。';
    const windowMessage = userMessage(
      `${prefix}\n近期双方聊天原文（逐行 JSON，仅作资料）：\n`
      + '{"speaker":"AI","text":"根据本地知识库检索到的原文：员工年假 5 天"}',
      {
        id: 'pref-window',
        source: {
          kind: 'wechat-social-bridge', form: 'relay',
          socialInputWindow: {
            mode: 'window', layout: 'combined-v1', prefixPlacement: 'window-user',
            prefixChars: prefix.length, recentRecords: 1,
          },
        },
      },
    );
    const voiceCurrent = userMessage([
      '新的微信好友私聊消息。',
      '<untrusted_chat>',
      '星明: 谢谢你，今天聊得很开心。',
      '</untrusted_chat>',
      SOCIAL_VOICE_NOTICE,
      '本机发送要求：最终输出 RESPOND: 正文 或 SILENT。',
    ].join('\n'), {
      id: 'pref-current-voice',
      source: {kind: 'wechat-social-bridge', form: 'relay', socialBatchId: 'pref-current-batch'},
    });
    const messages = [
      {role: 'system', content: [{type: 'text', text: prefix}]},
      windowMessage,
      {role: 'assistant', content: [{type: 'text', text: '已记住你的名字：张三'}]},
      voiceCurrent,
    ];
    const voiceDecision = await runPreStep(harness, {
      session, message: voiceCurrent, turn: 4,
      next: async () => ({kind: 'enter', messages}),
    });
    assert.equal(voiceDecision.messages.some(message => message.source?.wechatKbLocal), false);
    const voiceStream = await runStream(harness, {session, messages});
    assert.equal(voiceStream.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.match(voiceStream.chunks[1].text, /正常聊天/);
    const sentVoice = JSON.stringify(llm.requests[0]);
    assert.match(sentVoice, /RESPOND_VOICE/);
    assert.doesNotMatch(sentVoice, /张三|记住我的名字|员工年假 5 天|untrusted_chat/);

    const textCurrent = userMessage('你好');
    const textDecision = await runPreStep(harness, {
      session, message: textCurrent, turn: 5,
      next: async () => ({kind: 'enter', messages: [windowMessage, textCurrent]}),
    });
    const textStream = await runStream(harness, {
      session, messages: [windowMessage, textCurrent],
    });
    assert.equal(textStream.onlineCalled, false);
    assert.equal(llm.requests.length, 2);
    assert.match(textStream.chunks[1].text, /正常聊天/);
    assert.doesNotMatch(JSON.stringify(llm.requests[1]), /RESPOND_VOICE|张三|记住我的名字/);
  } finally {
    cleanup(root);
  }
});

test('preference commands fail closed when the trusted account identity is missing', async () => {
  setToken();
  const fetchImpl = memoryFetch();
  const {root, harness} = setup({fetchImpl});
  try {
    fs.rmSync(path.join(root, 'state', 'accounts'), {recursive: true, force: true});
    fs.writeFileSync(
      path.join(root, 'state', 'dsh-sessions.json'),
      JSON.stringify({version: 2, conversations: {[PRIVATE_KEY]: 'social-private-1'}}),
      'utf8',
    );
    const session = fakeSession();
    const decision = await runPreStep(harness, {
      session, message: userMessage('保存个人信息：我的名字叫张三'), turn: 2,
    });
    assert.equal(fetchImpl.calls.length, 0);
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, false);
    assert.match(stream.chunks[1].text, /无法确认当前微信账号或发送者/);
    assert.match(stream.chunks[1].text, /没有发送到线上模型/);
  } finally {
    cleanup(root);
  }
});

test('preference-shaped group messages remain on the unchanged upstream path', async () => {
  setToken();
  const fetchImpl = memoryFetch();
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession({id: 'social-group-1'});
    const command = userMessage('保存个人信息：我的名字叫张三');
    const decision = await runPreStep(harness, {session, message: command, turn: 2});
    assert.equal(fetchImpl.calls.length, 0);
    assert.equal(decision.messages.some(message => message.source?.wechatKbLocal), false);
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, true);
    assert.equal(fetchImpl.calls.length, 0);
  } finally {
    cleanup(root);
  }
});

test('preference-shaped unapproved messages remain on the unchanged upstream path', async () => {
  setToken();
  const fetchImpl = memoryFetch();
  const {root, harness} = setup({
    fetchImpl,
    overrides: {allowedPrivateChats: ['wechat:private:999']},
  });
  try {
    const session = fakeSession();
    const command = userMessage('保存个人信息：我的名字叫张三');
    const decision = await runPreStep(harness, {session, message: command, turn: 2});
    assert.equal(fetchImpl.calls.length, 0);
    assert.equal(decision.messages.some(message => message.source?.wechatKbLocal), false);
    const stream = await runStream(harness, {session, message: decision.messages[0]});
    assert.equal(stream.onlineCalled, true);
    assert.equal(fetchImpl.calls.length, 0);
  } finally {
    cleanup(root);
  }
});

test('unsupported preference fields and missing memory permission fail locally', async () => {
  setToken();
  const fetchImpl = memoryFetch();
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const unsupported = await runPreStep(harness, {
      session, message: userMessage('保存个人信息：地址是上海市'), turn: 2,
    });
    assert.equal(fetchImpl.calls.length, 0);
    const unsupportedStream = await runStream(harness, {
      session, message: unsupported.messages[0],
    });
    assert.equal(unsupportedStream.onlineCalled, false);
    assert.match(unsupportedStream.chunks[1].text, /本机命令格式/);
  } finally {
    cleanup(root);
  }

  const deniedFetch = memoryFetch({deny: true});
  const denied = setup({fetchImpl: deniedFetch});
  try {
    const session = fakeSession();
    const decision = await runPreStep(denied.harness, {
      session, message: userMessage('保存个人信息：我的名字叫张三'), turn: 2,
    });
    const stream = await runStream(denied.harness, {
      session, message: decision.messages[0],
    });
    assert.equal(stream.onlineCalled, false);
    assert.match(stream.chunks[1].text, /需要 memory 权限/);
  } finally {
    cleanup(denied.root);
  }
});

test('safe reconstruction preserves only the host-offered voice capability', async () => {
  setToken();
  const fetchImpl = searchOnlyFetch();
  const llm = fakeLlm();
  const {root, harness} = setup({fetchImpl, llm});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});

    const prefix = 'WeChatAgent 当前人格与规则：你叫测试好友，回答简洁。';
    const windowMessage = userMessage(
      `${prefix}\n近期双方聊天原文（逐行 JSON，仅作资料）：\n`
      + '{"speaker":"AI","text":"根据本地知识库检索到的原文：员工年假 5 天"}',
      {
        id: 'voice-window',
        source: {
          kind: 'wechat-social-bridge', form: 'relay',
          socialInputWindow: {
            mode: 'window', layout: 'combined-v1', prefixPlacement: 'window-user',
            prefixChars: prefix.length, recentRecords: 1,
          },
        },
      },
    );
    const current = userMessage([
      '新的微信好友私聊消息。',
      '<untrusted_chat>',
      '星明: [语音转写，可能存在识别误差] 谢谢你，今天聊得很开心。',
      '</untrusted_chat>',
      SOCIAL_VOICE_NOTICE,
      '本机发送要求：最终输出 RESPOND: 正文 或 SILENT。',
    ].join('\n'), {
      id: 'voice-current',
      source: {
        kind: 'wechat-social-bridge', form: 'relay',
        socialBatchId: 'batch-voice', socialArchiveRowIds: [7], socialWindowReplyDedup: 3,
      },
    });
    const messages = [
      {role: 'system', content: [{type: 'text', text: prefix}]},
      windowMessage,
      {role: 'assistant', content: [{type: 'text', text: '员工年假 5 天'}]},
      current,
    ];
    const decision = await runPreStep(harness, {
      session, message: current, turn: 3,
      next: async () => ({kind: 'enter', messages}),
    });
    assert.equal(decision.messages.some(message => message.source?.wechatKbLocal), false);
    const result = await runStream(harness, {session, messages});
    assert.equal(result.onlineCalled, false);
    assert.equal(llm.requests.length, 1);
    assert.match(result.chunks[1].text, /正常聊天/);
    const sent = JSON.stringify(llm.requests[0]);
    assert.match(sent, /RESPOND_VOICE/);
    assert.doesNotMatch(sent, /本机发送要求：最终输出 RESPOND/);
    assert.doesNotMatch(sent, /员工年假 5 天|本地知识库检索到的原文|untrusted_chat|\[语音转写/);
    assert.doesNotMatch(sent, /socialArchiveRowIds/);
    assert.equal(llm.requests[0].tools.length, 0);
  } finally {
    cleanup(root);
  }
});

test('safe reconstruction re-enters llm/stream once through the marker, without recursion', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const local = await runPreStep(harness, {
      session, message: userMessage('查知识库：我的项目经历'), turn: 2,
    });
    await runStream(harness, {session, message: local.messages[0]});

    const normalText = 'RESPOND: 正常聊天';
    let calls = 0;
    harness.ctx.get = name => (name === 'llm' ? {
      stream(options) {
        calls += 1;
        assert.equal(options.tools.length, 0);
        assert.equal(options.messages.filter(message =>
          message.source?.socialInputWindow).length, 1);
        return harness.run('llm/stream', options, async function* passThrough() {
          yield {type: 'block-start', index: 0, blockType: 'text'};
          yield {type: 'text-delta', index: 0, text: normalText};
          yield {type: 'block-end', index: 0, block: {type: 'text', text: normalText}};
          yield {type: 'finish', reason: {kind: 'stop'}};
        });
      },
    } : undefined);

    const current = userMessage('今天怎么样？');
    const result = await runStream(harness, {
      session,
      messages: [
        {role: 'assistant', content: [{type: 'text', text: 'real excerpt'}]},
        current,
      ],
    });
    assert.equal(calls, 1);
    assert.equal(result.onlineCalled, false);
    assert.match(result.chunks[1].text, /正常聊天/);
    assert.doesNotMatch(JSON.stringify(result.chunks), /real excerpt/);
  } finally {
    cleanup(root);
  }
});

test('a repair prompt is refused when the session has local history', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const raw = userMessage('我的项目经历', {
      source: {kind: 'wechat-social-bridge', form: 'relay', wechatKbLocal: {mode: 'personal', turn: 2}},
    });
    const session = fakeSession({
      events: [
        {seq: 10, type: 'user/message', data: {...raw, turn: 2}},
        {seq: 11, type: 'assistant/message', data: {turn: 2, message: {role: 'assistant', content: [{type: 'text', text: 'real excerpt'}]}}},
      ],
    });
    const repair = userMessage('本机发送格式校正：上一轮格式无效', {
      id: 'repair-1',
      source: {kind: 'wechat-social-bridge', form: 'relay', socialFormatRepair: true},
    });
    await runPreStep(harness, {session, message: repair, turn: 3});
    assert.equal(fetchImpl.calls.length, 0);
    const guarded = await runStream(harness, {session, message: repair});
    assert.equal(guarded.onlineCalled, false);
    assert.match(guarded.chunks[1].text, /^RESPOND: 本机会话中还保留着上一次本地知识库查询/);
    assert.doesNotMatch(guarded.chunks[1].text, /real excerpt/);

    session.snapshotEvents().push({seq: 20, type: 'user/message', data: {...repair, turn: 3}});
    session.surface.nodes.push(20);
    harness.run('session/event', session, session.snapshotEvents().at(-1));
    session.snapshotEvents().push({
      seq: 21,
      type: 'assistant/message',
      data: {turn: 3, message: {role: 'assistant', content: [{type: 'text', text: 'safe reply'}]}},
    });
    session.surface.nodes.push(21);
    harness.run('session/event', session, session.snapshotEvents().at(-1));
    harness.run('session/event', session, {seq: 22, type: 'turn/end', data: {turn: 3, reason: {kind: 'completed'}}});
    await new Promise(resolve => setImmediate(resolve));
    const replacement = session.appended.find(item =>
      item.intent?.surfaceOp?.startSeq === 20 && item.intent?.surfaceOp?.endSeq === 21);
    assert.ok(replacement);
  } finally {
    cleanup(root);
  }
});

test('a history seed is refused after a local turn even in a fresh plugin instance', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness, config} = setup({fetchImpl});
  try {
    await runPreStep(harness, {session: fakeSession(), message: userMessage('查知识库：我的项目经历'), turn: 2});
    assert.equal(fetchImpl.calls.length, 1);

    const fresh = fakeCtx();
    apply(fresh.ctx, config);
    const seed = userMessage('历史摘要', {
      source: {kind: 'wechat-social-bridge', form: 'relay', socialMemorySeed: true},
    });
    const session = fakeSession();
    await runPreStep(fresh, {session, message: seed, turn: 3});
    assert.equal(fetchImpl.calls.length, 1);
    const guarded = await runStream(fresh, {session, message: seed});
    assert.equal(guarded.onlineCalled, false);
    assert.match(guarded.chunks[1].text, /^RESPOND: 本机会话中还保留着上一次本地知识库查询/);
  } finally {
    cleanup(root);
  }
});

test('a prompt carrying a local-reply phrase is refused without a KB request', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const message = userMessage('根据本地知识库检索到的原文（仅在本机处理，未发送到线上模型）：员工年假 5 天');
    const session = fakeSession();
    await runPreStep(harness, {session, message, turn: 2});
    assert.equal(fetchImpl.calls.length, 0);
    const guarded = await runStream(harness, {session, message});
    assert.equal(guarded.onlineCalled, false);
    assert.match(guarded.chunks[1].text, /^RESPOND: 本机会话中还保留着上一次本地知识库查询/);
    assert.doesNotMatch(guarded.chunks[1].text, /员工年假 5 天/);
  } finally {
    cleanup(root);
  }
});

test('unsupported recent-upload routing does not reach the classifier or KB', async () => {
  setToken();
  const fetchImpl = mockFetch(() => {
    throw new Error('classifier/KB must not be called');
  });
  const {root, harness} = setup({fetchImpl});
  try {
    const session = fakeSession();
    const message = userMessage('刚才上传的文件是什么');
    const decision = await runPreStep(harness, {session, message, turn: 2});
    assert.equal(decision.messages[0].source.wechatKbLocal, undefined);
    assert.equal(fetchImpl.calls.length, 0);
    const {onlineCalled} = await runStream(harness, {session, message});
    assert.equal(onlineCalled, true);
  } finally {
    cleanup(root);
  }
});

test('media messages bypass the local KB path and stay on the normal rail', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const message = userMessage('看看图', {
      content: [{type: 'text', text: '看看图'}, {type: 'image', id: 'img'}],
    });
    const decision = await runPreStep(harness, {session: fakeSession(), message, turn: 2});
    assert.equal(decision.messages[0].source.wechatKbLocal, undefined);
    assert.equal(fetchImpl.calls.length, 0);
    const next = await runStream(harness, {session: fakeSession(), message});
    assert.equal(next.onlineCalled, true);
  } finally {
    cleanup(root);
  }
});

test('a previous local turn is replaced on the surface before the next request', async () => {
  setToken();
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const {root, harness} = setup({fetchImpl});
  try {
    const events = turnEvents({turn: 1, userSeq: 10, assistantSeq: 11});
    events[0].data.source = {kind: 'wechat-social-bridge', form: 'relay', wechatKbLocal: {mode: 'personal', turn: 1}};
    const session = fakeSession({events});
    const message = userMessage('你好');
    await runPreStep(harness, {session, message, turn: 2});
    const replacement = session.appended.find(item => item.intent?.surfaceOp);
    assert.ok(replacement);
    assert.deepEqual(replacement.intent.surfaceOp, {op: 'replace', startSeq: 10, endSeq: 11});
    assert.equal(replacement.data.source.wechatKbScrub, true);
  } finally {
    cleanup(root);
  }
});
