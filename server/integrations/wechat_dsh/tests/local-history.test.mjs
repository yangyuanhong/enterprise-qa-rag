import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {LocalChatMarker} from '../local-history.mjs';
import {PRIVATE_KEY, cleanup} from './helpers.mjs';

test('the local-chat marker persists across plugin instances without storing excerpts', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'wechat-kb-marker-'));
  const file = path.join(root, 'local-chats.json');
  try {
    const first = new LocalChatMarker({file});
    assert.equal(first.has(PRIVATE_KEY), false);
    first.mark(PRIVATE_KEY);
    assert.equal(first.has(PRIVATE_KEY), true);

    const second = new LocalChatMarker({file});
    assert.equal(second.has(PRIVATE_KEY), true);
    assert.equal(second.has('wechat:private:999'), false);

    const raw = fs.readFileSync(file, 'utf8');
    assert.doesNotMatch(raw, /123456789|项目经历|员工手册|年假/);
    assert.match(raw, /"version":1/);
  } finally {
    cleanup(root);
  }
});

test('a corrupt marker fails closed and can be repaired by marking again', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'wechat-kb-marker-'));
  const file = path.join(root, 'local-chats.json');
  try {
    fs.writeFileSync(file, '{not json', 'utf8');
    const marker = new LocalChatMarker({file});
    assert.equal(marker.has(PRIVATE_KEY), true);
    marker.mark(PRIVATE_KEY);
    assert.equal(new LocalChatMarker({file}).has(PRIVATE_KEY), true);
  } finally {
    cleanup(root);
  }
});
