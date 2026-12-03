import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  MARKER_END,
  MARKER_START,
  buildConfig,
  findBlock,
  formatBlock,
  inspect,
  install,
  parseBlock,
  removeBlock,
  uninstall,
  upsertBlock,
  verify,
} from '../install.mjs';
import {PRIVATE_KEY, cleanup, makeWorkspace} from './helpers.mjs';

function makeProfile(patch = '') {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-profile-'));
  fs.writeFileSync(path.join(root, 'cordis.yml'), '[]\n', 'utf8');
  fs.writeFileSync(path.join(root, 'package.json'), JSON.stringify({name: 'dsh-profile-test', private: true}), 'utf8');
  fs.writeFileSync(
    path.join(root, 'cordis.patch.yml'),
    patch || '- id: ui-chat\n  name: "@deepseek-ai/dsh-client-ui-chat"\n  config: {}\n',
    'utf8',
  );
  return root;
}

test('managed block round-trips and appends without dropping existing rows', () => {
  const original = '- id: ui-chat\n  name: "@deepseek-ai/dsh-client-ui-chat"\n  config: {}\n';
  const config = {
    projectRoot: 'D:\\\\weChatAgent\\\\data\\\\workspace',
    baseUrl: 'http://127.0.0.1:5000',
    kbId: 1,
    allowedPrivateChats: [PRIVATE_KEY],
    tokenEnv: 'KB_INTEGRATION_TOKEN',
    autoLookup: true,
  };
  const block = formatBlock(config);
  const once = upsertBlock(original, block);
  const twice = upsertBlock(once, block);
  assert.equal(once, twice);
  assert.match(once, /ui-chat/);
  assert.equal(once.split(MARKER_START).length - 1, 1);
  const found = findBlock(once);
  assert.ok(found);
  assert.deepEqual(parseBlock(found).config, config);
  const removed = removeBlock(once);
  assert.equal(removed.changed, true);
  assert.match(removed.content, /ui-chat/);
  assert.equal(removed.content.includes(MARKER_START), false);
});

test('an empty profile patch is replaced rather than producing invalid YAML', () => {
  const block = formatBlock({kbId: 1, allowedPrivateChats: [PRIVATE_KEY]});
  assert.equal(upsertBlock('[]\n', block), block);
  assert.equal(upsertBlock('', block), block);
  assert.equal(removeBlock(block).content, '[]\n');
});

test('install is a dry run without --apply and idempotent with --apply', async () => {
  const profile = makeProfile();
  const workspace = makeWorkspace();
  const patch = path.join(profile, 'cordis.patch.yml');
  try {
    const original = fs.readFileSync(patch, 'utf8');
    const dry = await install({
      profile,
      projectRoot: workspace,
      kbId: 1,
      chat: [PRIVATE_KEY],
      autoLookup: true,
      json: true,
    });
    assert.equal(dry.applied, false);
    assert.equal(fs.readFileSync(patch, 'utf8'), original);

    const first = await install({
      profile,
      projectRoot: workspace,
      kbId: 1,
      chat: [PRIVATE_KEY],
      autoLookup: true,
      apply: true,
      json: true,
    });
    assert.equal(first.applied, true);
    assert.equal(first.changed, true);
    assert.ok(fs.existsSync(first.backup));
    const installedPatch = fs.readFileSync(patch, 'utf8');
    assert.match(installedPatch, /wechat-kb-local-bridge/);

    const second = await install({
      profile,
      projectRoot: workspace,
      kbId: 1,
      chat: [PRIVATE_KEY],
      autoLookup: true,
      apply: true,
      json: true,
    });
    assert.equal(second.changed, false);
    assert.equal(fs.readFileSync(patch, 'utf8'), installedPatch);

    const report = await inspect({profile, projectRoot: workspace, json: true});
    assert.equal(report.installed, true);
    assert.equal(report.config.kbId, 1);
    assert.equal(report.wechat.configOk, true);
    assert.equal(report.wechat.sessions.find(row => row.key === PRIVATE_KEY).approved, true);

    const verified = await verify({profile, json: true});
    assert.equal(verified.installed, true);
    assert.equal(verified.configValid, true);
    assert.equal(verified.pluginPath.endsWith('index.mjs'), true);

    const removed = await uninstall({profile, apply: true, json: true});
    assert.equal(removed.changed, true);
    assert.equal(fs.readFileSync(patch, 'utf8').includes(MARKER_START), false);
  } finally {
    cleanup(profile);
    cleanup(workspace);
  }
});

test('a non-profile directory and the installed program are refused', async () => {
  const withCordis = fs.mkdtempSync(path.join(os.tmpdir(), 'not-profile-'));
  const workspace = makeWorkspace();
  try {
    fs.writeFileSync(path.join(withCordis, 'cordis.yml'), '[]\n', 'utf8');
    await assert.rejects(
      () => inspect({profile: withCordis, json: true}),
      /not_a_dsh_profile/,
    );
    await assert.rejects(
      () => inspect({profile: 'D:/weChatAgent/app/fake-profile', json: true}),
      /refuse_installed_app_profile/,
    );
  } finally {
    cleanup(withCordis);
    cleanup(workspace);
  }
});

test('buildConfig defaults the allowlist to the installed private whitelist', () => {
  const workspace = makeWorkspace();
  try {
    const config = buildConfig({projectRoot: workspace, kbId: 1});
    assert.deepEqual(config.allowedPrivateChats, [PRIVATE_KEY]);
    assert.equal(config.enabled, true);
    assert.equal(config.baseUrl, 'http://127.0.0.1:5000');
  } finally {
    cleanup(workspace);
  }
  assert.throws(
    () => buildConfig({projectRoot: os.tmpdir(), kbId: 1}),
    /not_a_wechatagent_workspace/,
  );
  const workspace2 = makeWorkspace();
  try {
    assert.throws(
      () => buildConfig({projectRoot: workspace2, kbId: 1, chat: ['wechat:group:1489822319']}),
      /private_chats_only/,
    );
  } finally {
    cleanup(workspace2);
  }
});

test('verify rejects a missing managed block and an invalid saved config', async () => {
  const profile = makeProfile();
  const workspace = makeWorkspace();
  try {
    await assert.rejects(() => verify({profile, json: true}), /not_installed/);
    await install({
      profile,
      projectRoot: workspace,
      kbId: 1,
      chat: [PRIVATE_KEY],
      apply: true,
      json: true,
    });
    const patch = path.join(profile, 'cordis.patch.yml');
    fs.writeFileSync(patch, fs.readFileSync(patch, 'utf8').replace('"kbId":1', '"kbId":0'), 'utf8');
    await assert.rejects(() => verify({profile, json: true}), /invalid_config/);
  } finally {
    cleanup(profile);
    cleanup(workspace);
  }
});
