import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

import {WeChatAgentState} from '../state.mjs';
import {ACCOUNT_ID, cleanup, GROUP_KEY, makeWorkspace, PRIVATE_KEY} from './helpers.mjs';

test('a mapped, whitelisted private chat is approved', () => {
  const root = makeWorkspace();
  try {
    const state = new WeChatAgentState({
      projectRoot: root,
      allowedPrivateChats: [PRIVATE_KEY],
    });
    const resolved = state.resolve('social-private-1');
    assert.equal(resolved.approved, true);
    assert.equal(resolved.key, PRIVATE_KEY);
    assert.equal(resolved.chatType, 'private');
    assert.equal(resolved.account, ACCOUNT_ID);
    assert.equal(resolved.workMode, 'social');
    assert.equal(state.resolve('social-group-1').approved, false);
    assert.equal(state.resolve('social-group-1').reason, 'not_private');
    assert.equal(state.resolve('missing').reason, 'session_unmapped');
  } finally {
    cleanup(root);
  }
});

test('the plugin allowlist also accepts a bare numeric id', () => {
  const root = makeWorkspace();
  try {
    const state = new WeChatAgentState({
      projectRoot: root,
      allowedPrivateChats: ['123456789'],
    });
    assert.equal(state.resolve('social-private-1').approved, true);
  } finally {
    cleanup(root);
  }
});

test('a private chat missing from the installed whitelist is denied', () => {
  const root = makeWorkspace({privateWhitelist: ['999']});
  try {
    const state = new WeChatAgentState({
      projectRoot: root,
      allowedPrivateChats: [PRIVATE_KEY],
    });
    assert.equal(state.resolve('social-private-1').reason, 'not_app_whitelisted');
  } finally {
    cleanup(root);
  }
});

test('assistant work mode is outside this text-only phase', () => {
  const root = makeWorkspace({workModes: {[PRIVATE_KEY]: 'assistant'}});
  try {
    const state = new WeChatAgentState({
      projectRoot: root,
      allowedPrivateChats: [PRIVATE_KEY],
    });
    assert.equal(state.resolve('social-private-1').reason, 'not_social');
  } finally {
    cleanup(root);
  }
});

test('missing or corrupt host config fails closed', () => {
  const missing = fs.mkdtempSync(path.join(process.env.TEMP || '.', 'wechat-kb-missing-'));
  try {
    const state = new WeChatAgentState({
      projectRoot: missing,
      allowedPrivateChats: [PRIVATE_KEY],
    });
    assert.equal(state.resolve('social-private-1').reason, 'config_missing');
  } finally {
    cleanup(missing);
  }

  const corrupt = makeWorkspace();
  try {
    fs.writeFileSync(path.join(corrupt, 'config', 'wechatagent.json'), '{not json', 'utf8');
    const state = new WeChatAgentState({
      projectRoot: corrupt,
      allowedPrivateChats: [PRIVATE_KEY],
    });
    assert.equal(state.resolve('social-private-1').reason, 'config_invalid');
  } finally {
    cleanup(corrupt);
  }
});

test('a session id mapped to two conversations is ambiguous and denied', () => {
  const root = makeWorkspace();
  try {
    const other = path.join(root, 'state', 'accounts', 'scope-2');
    fs.mkdirSync(other, {recursive: true});
    fs.writeFileSync(
      path.join(other, 'dsh-sessions.json'),
      JSON.stringify({version: 2, conversations: {[GROUP_KEY]: 'social-private-1'}}),
      'utf8',
    );
    const state = new WeChatAgentState({
      projectRoot: root,
      allowedPrivateChats: [PRIVATE_KEY],
    });
    assert.equal(state.resolve('social-private-1').reason, 'session_ambiguous');
  } finally {
    cleanup(root);
  }
});

test('the same session mapped under two account directories is ambiguous and denied', () => {
  const root = makeWorkspace();
  try {
    const other = path.join(root, 'state', 'accounts', 'scope-2');
    fs.mkdirSync(other, {recursive: true});
    fs.writeFileSync(
      path.join(other, 'dsh-sessions.json'),
      JSON.stringify({version: 2, conversations: {[PRIVATE_KEY]: 'social-private-1'}}),
      'utf8',
    );
    const state = new WeChatAgentState({
      projectRoot: root,
      allowedPrivateChats: [PRIVATE_KEY],
    });
    assert.equal(state.resolve('social-private-1').reason, 'session_ambiguous');
  } finally {
    cleanup(root);
  }
});

test('describe is a read-only summary and reports approval per session', () => {
  const root = makeWorkspace();
  try {
    const state = new WeChatAgentState({
      projectRoot: root,
      allowedPrivateChats: [PRIVATE_KEY],
    });
    const described = state.describe();
    assert.equal(described.configOk, true);
    assert.deepEqual(described.privateWhitelist, ['123456789']);
    assert.equal(described.sessionCount, 2);
    const privateRow = described.sessions.find(row => row.key === PRIVATE_KEY);
    assert.equal(privateRow.approved, true);
    const groupRow = described.sessions.find(row => row.key === GROUP_KEY);
    assert.equal(groupRow.approved, false);
    assert.equal(groupRow.reason, 'not_private');
  } finally {
    cleanup(root);
  }
});
