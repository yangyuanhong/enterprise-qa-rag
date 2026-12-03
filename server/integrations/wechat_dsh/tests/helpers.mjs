import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const PRIVATE_KEY = 'wechat:private:123456789';
export const GROUP_KEY = 'wechat:group:1489822319';
export const ACCOUNT_ID = 'a'.repeat(64);

export const BODY = '员工每年享有 5 天年假，入职满一年后生效。';
export const TOC = '目录\n一、总则 ...... 3\n二、年假 ...... 5';
export const SECRET = '另一份同名文档的机密内容不应出现。';

export function makeWorkspace({
  root = fs.mkdtempSync(path.join(os.tmpdir(), 'wechat-kb-')),
  privateWhitelist = ['123456789'],
  workModes = {[PRIVATE_KEY]: 'social'},
  conversations = {[PRIVATE_KEY]: 'social-private-1', [GROUP_KEY]: 'social-group-1'},
  configExtra = {},
  account = ACCOUNT_ID,
} = {}) {
  fs.mkdirSync(path.join(root, 'config'), {recursive: true});
  const config = {
    version: 1,
    wechat: {
      whitelist: {private: privateWhitelist, groups: ['1489822319']},
      workModes,
      ...configExtra,
    },
  };
  fs.writeFileSync(path.join(root, 'config', 'wechatagent.json'), JSON.stringify(config), 'utf8');
  const accountDir = path.join(root, 'state', 'accounts', account);
  fs.mkdirSync(accountDir, {recursive: true});
  fs.writeFileSync(
    path.join(accountDir, 'dsh-sessions.json'),
    JSON.stringify({version: 2, conversations, profiles: {}}),
    'utf8',
  );
  return root;
}

export function cleanup(root) {
  fs.rmSync(root, {recursive: true, force: true});
}

export function hit(overrides = {}) {
  return {
    chunk_id: '1:v1:c0',
    doc_id: 1,
    file_name: '员工手册.pdf',
    section: '员工手册.pdf > 年假',
    content: BODY,
    version: 1,
    score: 0.9,
    score_type: 'rerank',
    ...overrides,
  };
}

export function jsonResponse(payload, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {'content-type': 'application/json'},
  });
}

export function successResponse(results, extra = {}) {
  return jsonResponse({code: 0, msg: 'success', data: {results, kb_id: 1, ...extra}});
}

export function mockFetch(handler) {
  const calls = [];
  const fetchImpl = async (url, options = {}) => {
    calls.push({url: String(url), options});
    return handler(url, options, calls.length - 1);
  };
  fetchImpl.calls = calls;
  return fetchImpl;
}

export async function collect(iterable) {
  const chunks = [];
  for await (const chunk of iterable) chunks.push(chunk);
  return chunks;
}

export function userMessage(text, {
  id = 'message-1',
  source = {kind: 'wechat-social-bridge', form: 'relay'},
  content = [{type: 'text', text}],
} = {}) {
  return {id, role: 'user', content, source};
}

export function fakeCtx() {
  const handlers = new Map();
  const logs = [];
  const cleanups = [];
  const logger = {
    info: (...args) => logs.push(['info', ...args]),
    warn: (...args) => logs.push(['warn', ...args]),
    error: (...args) => logs.push(['error', ...args]),
  };
  return {
    handlers,
    logs,
    ctx: {
      logger,
      on(name, handler, options) {
        handlers.set(name, {handler, options});
      },
      effect(factory) {
        cleanups.push(factory);
      },
    },
    run(name, ...args) {
      const entry = handlers.get(name);
      if (!entry) throw new Error(`handler not registered: ${name}`);
      return entry.handler(...args);
    },
  };
}

export function fakeSession({id = 'social-private-1', events = [], nodes = null} = {}) {
  const appended = [];
  const surfaceNodes = nodes ?? events.map(event => event.seq);
  return {
    id,
    surface: {nodes: surfaceNodes},
    snapshotEvents: () => events,
    append(type, data, intent) {
      appended.push({type, data, intent});
      return {seq: (events.at(-1)?.seq ?? 0) + appended.length};
    },
    appended,
  };
}

export function turnEvents({turn = 1, userSeq = 1, assistantSeq = 2, text = '本地回答'} = {}) {
  return [
    {
      seq: userSeq,
      type: 'user/message',
      data: {turn, source: {kind: 'wechat-social-bridge', form: 'relay'}, content: [{type: 'text', text: '我的项目经历'}]},
    },
    {
      seq: assistantSeq,
      type: 'assistant/message',
      data: {turn, message: {role: 'assistant', content: [{type: 'text', text}]}},
    },
  ];
}
