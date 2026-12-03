import assert from 'node:assert/strict';
import test from 'node:test';

import {KbError, createKbClient, validateLoopbackBaseUrl} from '../kb-client.mjs';
import {BODY, hit, jsonResponse, mockFetch, successResponse} from './helpers.mjs';

const TOKEN = 'test-token-0123456789-abcdefghijklmnop';
const SCOPE = 'f'.repeat(64);
const ACCOUNT = 'a'.repeat(64);
const RECIPIENT = 'wechat:private:123456789';

test('only loopback origins are accepted', () => {
  assert.equal(validateLoopbackBaseUrl('http://127.0.0.1:5000').origin, 'http://127.0.0.1:5000');
  assert.equal(validateLoopbackBaseUrl('http://localhost:5000/').origin, 'http://localhost:5000');
  assert.equal(validateLoopbackBaseUrl('http://[::1]:5000').origin, 'http://[::1]:5000');
  for (const url of [
    'http://192.168.1.5:5000',
    'https://example.com',
    'http://user:pass@127.0.0.1:5000',
    'http://127.0.0.1:5000/api',
    'http://127.0.0.1:5000/?x=1',
    'ftp://127.0.0.1:5000',
  ]) {
    assert.throws(() => validateLoopbackBaseUrl(url), KbError, url);
  }
});

test('search posts the integration contract with a bearer token', async () => {
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl,
  });
  const result = await client.search({query: '年假', kbId: 1, limit: 3});
  assert.equal(result.results.length, 1);
  assert.equal(fetchImpl.calls.length, 1);
  const call = fetchImpl.calls[0];
  assert.equal(call.url, 'http://127.0.0.1:5000/api/integration/search');
  assert.equal(call.options.method, 'POST');
  assert.equal(call.options.headers.authorization, `Bearer ${TOKEN}`);
  assert.equal(call.options.headers['content-type'], 'application/json');
  const body = JSON.parse(call.options.body);
  assert.deepEqual(body, {query: '年假', kb_id: 1, limit: 3});
});

test('memory methods send only identity/preference and validate bounded responses', async () => {
  const identity = {
    sender_id: 'wxid_alice', chat_id: 'wechat:private:1',
    chat_type: 'dm', account_id: 'scope-1',
  };
  const calls = [];
  const fetchImpl = mockFetch((url, options) => {
    calls.push({url: String(url), body: JSON.parse(options.body)});
    const pathname = new URL(String(url)).pathname;
    if (pathname.endsWith('/memory/list')) {
      return jsonResponse({code: 0, data: {preferences: [
        {key: 'name', value: '张三'},
      ]}});
    }
    if (pathname.endsWith('/memory/remember')) {
      return jsonResponse({code: 0, data: {
        preference: {key: 'name', value: '张三'}, created: true,
      }});
    }
    return jsonResponse({code: 0, data: {deleted: 1, key: 'name'}});
  });
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000', tokenProvider: () => TOKEN, fetchImpl,
  });
  assert.deepEqual(await client.listMemory({identity}), {
    preferences: [{key: 'name', value: '张三'}],
  });
  assert.deepEqual(await client.rememberMemory({
    identity, key: 'name', value: '张三',
  }), {
    preference: {key: 'name', value: '张三'}, created: true,
  });
  assert.deepEqual(await client.forgetMemory({identity, key: 'name'}), {
    deleted: 1, key: 'name',
  });
  assert.deepEqual(calls[0].body, {identity});
  assert.deepEqual(calls[1].body, {
    identity, preference: {key: 'name', value: '张三'},
  });
  assert.deepEqual(calls[2].body, {identity, key: 'name'});
  assert.doesNotMatch(JSON.stringify(calls), /记住我的名字|聊天原文/);
});

test('memory permission denial stays a stable forbidden error', async () => {
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl: mockFetch(() => jsonResponse({code: 403, data: {}}, 403)),
  });
  await assert.rejects(
    () => client.listMemory({identity: {sender_id: 'x', chat_id: 'y',
      chat_type: 'dm', account_id: 'z'}}),
    error => error instanceof KbError && error.code === 'forbidden',
  );
});

test('image client posts only the prompt and stable message key', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({
    code: 0, data: {
      task_id: 7, status: 'queued', retry_after_ms: 3000,
      auto_delivery: true, delivery_state: 'pending',
    },
  }));
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000', tokenProvider: () => TOKEN, fetchImpl,
  });
  const result = await client.generateImage({
    prompt: '一只橘猫坐在窗台上',
    idempotencyKey: 'a'.repeat(64),
    chatScope: SCOPE,
    recipientKey: RECIPIENT,
    accountId: ACCOUNT,
    messageId: 'wechat-message-1',
    timeoutMs: 9000,
  });
  assert.deepEqual(result, {
    taskId: 7, status: 'queued', resultUrl: null, errorCode: null,
    retryAfterMs: 3000, autoDelivery: true, deliveryState: 'pending',
    deliveryError: null, imageState: null, imageError: null,
  });
  assert.equal(fetchImpl.calls.length, 1);
  const call = fetchImpl.calls[0];
  assert.equal(call.url, 'http://127.0.0.1:5000/api/integration/image/generate');
  assert.equal(call.options.method, 'POST');
  assert.equal(call.options.redirect, 'error');
  assert.equal(call.options.headers.authorization, `Bearer ${TOKEN}`);
  assert.deepEqual(JSON.parse(call.options.body), {
    prompt: '一只橘猫坐在窗台上',
    idempotency_key: 'a'.repeat(64),
    chat_scope: SCOPE,
    recipient_key: RECIPIENT,
    account_id: ACCOUNT,
    message_id: 'wechat-message-1',
  });
});

test('image-to-image client sends a bounded reference id and no image_urls', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({
    code: 0, data: {
      task_id: 8, status: 'queued', retry_after_ms: 3000,
      auto_delivery: true, delivery_state: 'pending',
    },
  }));
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000', tokenProvider: () => TOKEN, fetchImpl,
  });
  await client.generateImage({
    prompt: '把背景换成雪地',
    idempotencyKey: 'b'.repeat(64),
    chatScope: SCOPE,
    recipientKey: RECIPIENT,
    accountId: ACCOUNT,
    referenceTaskId: 3,
    timeoutMs: 9000,
  });
  assert.deepEqual(JSON.parse(fetchImpl.calls[0].options.body), {
    prompt: '把背景换成雪地',
    idempotency_key: 'b'.repeat(64),
    chat_scope: SCOPE,
    recipient_key: RECIPIENT,
    account_id: ACCOUNT,
    reference_task_id: 3,
  });
  assert.equal(fetchImpl.calls.length, 1);
  for (const value of [0, -1, 1.5, '3', 2147483648]) {
    await assert.rejects(
      () => client.generateImage({
        prompt: '把背景换成雪地',
        idempotencyKey: 'c'.repeat(64),
        chatScope: SCOPE,
        recipientKey: RECIPIENT,
        accountId: ACCOUNT,
        referenceTaskId: value,
      }),
      error => error.code === 'invalid_reference',
      String(value),
    );
  }
  assert.equal(fetchImpl.calls.length, 1);
});

test('image status uses GET and validates completed official URLs', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({
    code: 0, data: {
      task_id: 7, status: 'completed',
      result_url: 'https://api.aicodewith.ai/v1/files/cat.png?sig=1',
      auto_delivery: true, delivery_state: 'skipped',
      image_state: 'confirmed', image_error: null,
    },
  }));
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000', tokenProvider: () => TOKEN, fetchImpl,
  });
  const result = await client.getImageTask({
    taskId: 7, chatScope: SCOPE, timeoutMs: 5000,
  });
  assert.deepEqual(result, {
    taskId: 7, status: 'completed',
    resultUrl: 'https://api.aicodewith.ai/v1/files/cat.png?sig=1',
    errorCode: null, retryAfterMs: null, autoDelivery: true,
    deliveryState: 'skipped', deliveryError: null,
    imageState: 'confirmed', imageError: null,
  });
  const call = fetchImpl.calls[0];
  assert.equal(call.url,
    `http://127.0.0.1:5000/api/integration/image/tasks/7?chat_scope=${SCOPE}`);
  assert.equal(call.options.method, 'GET');
  assert.equal(call.options.redirect, 'error');
  assert.equal(call.options.body, undefined);
  assert.equal(call.options.headers.authorization, `Bearer ${TOKEN}`);
});

test('image client rejects unsafe result hosts and invalid task shapes', async () => {
  for (const data of [
    {task_id: 7, status: 'completed', result_url: 'http://api.aicodewith.ai/cat.png'},
    {task_id: 7, status: 'completed', result_url: 'https://evil.example/cat.png'},
    {task_id: 7, status: 'completed', result_url: 'https://api.aicodewith.com/cat.png'},
    {task_id: 7, status: 'completed', result_url: 'https://api.aicodewith.ai:444/cat.png'},
    {task_id: 7, status: 'completed', result_url: 'https://api.aicodewith.ai'},
    {task_id: 7, status: 'completed'},
    {task_id: 0, status: 'queued'},
    {task_id: 7, status: 'unknown'},
  ]) {
    const client = createKbClient({
      baseUrl: 'http://127.0.0.1:5000',
      tokenProvider: () => TOKEN,
      fetchImpl: mockFetch(() => jsonResponse({code: 0, data})),
    });
    await assert.rejects(
      () => client.getImageTask({taskId: 7, chatScope: SCOPE}),
      error => error instanceof KbError && error.code === 'invalid_response',
      JSON.stringify(data),
    );
  }
});

test('image client maps permission denial to a stable forbidden error', async () => {
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl: mockFetch(() => jsonResponse({code: 403, data: {}}, 403)),
  });
  await assert.rejects(
    () => client.generateImage({
      prompt: '一只猫', idempotencyKey: 'b'.repeat(64), chatScope: SCOPE,
    }),
    error => error instanceof KbError && error.code === 'forbidden',
  );
});

test('image client requires an opaque 64-hex chat scope', async () => {
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl: mockFetch(() => {
      throw new Error('must not call');
    }),
  });
  await assert.rejects(
    () => client.generateImage({
      prompt: '一只猫', idempotencyKey: 'b'.repeat(64),
    }),
    error => error instanceof KbError && error.code === 'invalid_chat_scope',
  );
  await assert.rejects(
    () => client.getImageTask({taskId: 7, chatScope: 'not-a-scope'}),
    error => error instanceof KbError && error.code === 'invalid_chat_scope',
  );
});

test('classifyKbIntent posts only the current utterance and parses bounded status', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({
    code: 0, data: {status: 'ok', source: 'local', intent: {kind: 'kb'}},
  }));
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl,
  });
  const result = await client.classifyKbIntent({text: '年假怎么规定？', timeoutMs: 1200});
  assert.deepEqual(result, {status: 'ok', source: 'local', kind: 'kb'});
  assert.equal(fetchImpl.calls.length, 1);
  const call = fetchImpl.calls[0];
  assert.equal(call.url, 'http://127.0.0.1:5000/api/integration/kb-intent');
  assert.equal(call.options.headers.authorization, `Bearer ${TOKEN}`);
  assert.deepEqual(JSON.parse(call.options.body), {text: '年假怎么规定？'});
});

test('classifyKbIntent accepts preference and legacy boolean shapes', async () => {
  const preference = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl: mockFetch(() => jsonResponse({
      code: 0, data: {status: 'ok', source: 'local', intent: {kind: 'preference'}},
    })),
  });
  assert.equal((await preference.classifyKbIntent({text: '能记住我的喜好吗'})).kind,
    'preference');
  const legacy = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl: mockFetch(() => jsonResponse({
      code: 0, data: {status: 'ok', source: 'local', intent: {kb: false}},
    })),
  });
  assert.equal((await legacy.classifyKbIntent({text: '今天怎么样'})).kind, 'chat');
});

test('classifyKbIntent rejects invalid status or intent shapes', async () => {
  for (const data of [
    {status: 'weird', source: 'local', intent: {kind: 'kb'}},
    {status: 'ok', source: 'local', intent: null},
    {status: 'ok', source: 'local', intent: {kind: 'other'}},
    {status: 'ok', source: 'local', intent: {kind: 'kb', extra: 1}},
    {status: 'ok', source: 'local', intent: {kb: 'yes'}},
    {status: 'ok', source: 'local', intent: {kb: true, extra: 1}},
  ]) {
    const client = createKbClient({
      baseUrl: 'http://127.0.0.1:5000',
      tokenProvider: () => TOKEN,
      fetchImpl: mockFetch(() => jsonResponse({code: 0, data})),
    });
    await assert.rejects(
      () => client.classifyKbIntent({text: '年假怎么规定？'}),
      error => error instanceof KbError && error.code === 'invalid_response',
      JSON.stringify(data),
    );
  }
});

test('classifyKbIntent timeout and missing token fail closed', async () => {
  const timeout = new Error('timed out');
  timeout.name = 'TimeoutError';
  const timeoutClient = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl: mockFetch(() => { throw timeout; }),
  });
  await assert.rejects(
    () => timeoutClient.classifyKbIntent({text: '年假怎么规定？'}),
    error => error instanceof KbError && error.code === 'timeout',
  );
  const noToken = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => '',
    fetchImpl: mockFetch(() => jsonResponse({code: 0, data: {}})),
  });
  await assert.rejects(
    () => noToken.classifyKbIntent({text: '年假怎么规定？'}),
    error => error instanceof KbError && error.code === 'not_configured',
  );
});

test('missing or short token fails closed without a request', async () => {
  const fetchImpl = mockFetch(() => successResponse([hit()]));
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => 'short',
    fetchImpl,
  });
  await assert.rejects(
    () => client.search({query: '年假', kbId: 1}),
    error => error instanceof KbError && error.code === 'not_configured',
  );
  assert.equal(fetchImpl.calls.length, 0);
});

test('HTTP failures map to stable, non-secret error codes', async () => {
  for (const [status, code] of [[401, 'unauthorized'], [403, 'forbidden'], [503, 'unavailable'], [400, 'invalid_request'], [418, 'http_418']]) {
    const client = createKbClient({
      baseUrl: 'http://127.0.0.1:5000',
      tokenProvider: () => TOKEN,
      fetchImpl: mockFetch(() => jsonResponse({msg: 'no'}, status)),
    });
    await assert.rejects(
      () => client.search({query: '年假', kbId: 1}),
      error => error instanceof KbError && error.code === code && !String(error.message).includes(TOKEN),
      String(status),
    );
  }
});

test('malformed responses are rejected', async () => {
  for (const response of [
    new Response('not json', {status: 200}),
    jsonResponse({code: 1, data: {results: []}}),
    jsonResponse({code: 0, data: {results: 'nope'}}),
    jsonResponse({code: 0, data: null}),
  ]) {
    const client = createKbClient({
      baseUrl: 'http://127.0.0.1:5000',
      tokenProvider: () => TOKEN,
      fetchImpl: mockFetch(() => response),
    });
    await assert.rejects(
      () => client.search({query: '年假', kbId: 1}),
      error => error instanceof KbError && error.code === 'invalid_response',
    );
  }
});

test('network and timeout failures are distinct', async () => {
  const timeout = new Error('timed out');
  timeout.name = 'TimeoutError';
  const timeoutClient = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl: mockFetch(() => { throw timeout; }),
  });
  await assert.rejects(
    () => timeoutClient.search({query: '年假', kbId: 1}),
    error => error instanceof KbError && error.code === 'timeout',
  );

  const unreachableClient = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl: mockFetch(() => { throw new TypeError('fetch failed'); }),
  });
  await assert.rejects(
    () => unreachableClient.search({query: '年假', kbId: 1}),
    error => error instanceof KbError && error.code === 'unreachable',
  );
});

test('oversized responses are rejected before parsing', async () => {
  const client = createKbClient({
    baseUrl: 'http://127.0.0.1:5000',
    tokenProvider: () => TOKEN,
    fetchImpl: mockFetch(() => new Response(BODY, {
      status: 200,
      headers: {'content-length': String(10 * 1024 * 1024)},
    })),
  });
  await assert.rejects(
    () => client.search({query: '年假', kbId: 1}),
    error => error instanceof KbError && error.code === 'response_too_large',
  );
});
