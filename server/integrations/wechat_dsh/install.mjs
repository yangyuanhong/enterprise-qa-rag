#!/usr/bin/env node
/**
 * Install, verify, inspect or remove the private-only DSH plugin row.
 *
 * The installer only edits the target DSH profile's ``cordis.patch.yml``; it
 * never writes into the installed WeChatAgent program or data directories and it
 * never reads or prints an integration token.  ``install`` and ``uninstall``
 * require ``--apply``; without it they are read-only dry runs.
 */

import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';

import {normalizeConfig} from './plugin.mjs';
import {normalizeChatKey} from './policy.mjs';
import {WeChatAgentState} from './state.mjs';

const MARKER_START = '# >>> wechat-kb-local-bridge (managed by EnterpriseQABase; do not edit)';
const MARKER_END = '# <<< wechat-kb-local-bridge';
const DEFAULT_BASE_URL = 'http://127.0.0.1:5000';
const DEFAULT_TOKEN_ENV = 'KB_INTEGRATION_TOKEN';
const PROFILE_HEADER = 'cordis.yml';

const PLUGIN_ENTRY = fileURLToPath(new URL('./index.mjs', import.meta.url));
const PLUGIN_URL = pathToFileURL(PLUGIN_ENTRY).href;
const MARKER_FILE = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  '../../../runtime/wechat-kb/local-chats.json',
);

const INSTALLED_PROGRAM_ROOTS = [
  path.resolve('D:/weChatAgent/app'),
  path.resolve('D:/weChatAgent/data/workspace/packages'),
];

function isInside(root, candidate) {
  const relative = path.relative(path.resolve(root), path.resolve(candidate));
  return relative === '' || (!relative.startsWith('..') && !path.isAbsolute(relative));
}

function assertProfile(profileDir) {
  if (!profileDir) throw new Error('missing_profile');
  const resolved = path.resolve(String(profileDir));
  for (const root of INSTALLED_PROGRAM_ROOTS) {
    if (isInside(root, resolved)) {
      throw new Error(`refuse_installed_app_profile: ${resolved}`);
    }
  }
  if (!fs.existsSync(path.join(resolved, PROFILE_HEADER))
      || !fs.existsSync(path.join(resolved, 'package.json'))) {
    throw new Error(`not_a_dsh_profile: ${resolved}`);
  }
  return resolved;
}

function patchPathFor(profileDir) {
  return path.join(profileDir, 'cordis.patch.yml');
}

function findBlock(content) {
  const start = content.indexOf(MARKER_START);
  if (start < 0) return null;
  const marker = content.indexOf(MARKER_END, start);
  if (marker < 0) throw new Error('corrupt_managed_block');
  let end = marker + MARKER_END.length;
  while (content[end] === '\r' || content[end] === '\n') end += 1;
  return {start, end, text: content.slice(start, end)};
}

function parseBlock(block) {
  if (!block) return null;
  const nameMatch = /^\s{2,}name:\s*("(?:[^"\\]|\\.)*")\s*$/m.exec(block.text);
  const configMatch = /^\s{2,}config:\s*(\{.*\})\s*$/m.exec(block.text);
  if (!nameMatch || !configMatch) throw new Error('corrupt_managed_block');
  let pluginUrl;
  let config;
  try {
    pluginUrl = JSON.parse(nameMatch[1]);
    config = JSON.parse(configMatch[1]);
  } catch {
    throw new Error('corrupt_managed_block');
  }
  return {pluginUrl, config};
}

function formatBlock(config) {
  const json = JSON.stringify(config);
  return [
    MARKER_START,
    '- insert:',
    '    - id: wechat-kb-local-bridge',
    `      name: ${JSON.stringify(PLUGIN_URL)}`,
    `      config: ${json}`,
    MARKER_END,
    '',
  ].join('\n');
}

function upsertBlock(content, block) {
  const found = findBlock(content);
  if (found) return content.slice(0, found.start) + block + content.slice(found.end);
  const meaningful = String(content || '')
    .split(/\r?\n/)
    .filter(line => !/^\s*#/.test(line))
    .join('\n')
    .trim();
  if (!meaningful || meaningful === '[]' || meaningful === '---') {
    const comments = String(content || '')
      .split(/\r?\n/)
      .filter(line => /^\s*#/.test(line))
      .join('\n')
      .trim();
    return comments ? `${comments}\n${block}` : block;
  }
  return content.replace(/\s*$/, '') + '\n\n' + block;
}

function removeBlock(content) {
  const found = findBlock(content);
  if (!found) return {content, changed: false};
  const next = (content.slice(0, found.start) + content.slice(found.end))
    .replace(/\n{3,}/g, '\n\n')
    .trim();
  return {content: next ? `${next}\n` : '[]\n', changed: true};
}

function timestamp() {
  return new Date().toISOString().replace(/[-:]/g, '').replace('T', '-').slice(0, 15);
}

function writePatch(profileDir, content) {
  const file = patchPathFor(profileDir);
  const existed = fs.existsSync(file);
  let backup = '';
  if (existed) {
    backup = `${file}.bak-wechat-kb-${timestamp()}`;
    fs.copyFileSync(file, backup);
  }
  fs.writeFileSync(file, content, 'utf8');
  return {file, backup};
}

function readPatch(profileDir) {
  const file = patchPathFor(profileDir);
  return {file, content: fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : ''};
}

function parseArgs(argv) {
  const options = {chat: [], apply: false, dryRun: false, json: false, autoLookup: true};
  const valueFlags = new Map([
    ['--profile', 'profile'],
    ['--project-root', 'projectRoot'],
    ['--kb-id', 'kbId'],
    ['--base-url', 'baseUrl'],
    ['--token-env', 'tokenEnv'],
    ['--token-file', 'tokenFile'],
    ['--marker-file', 'markerFile'],
    ['--timeout-ms', 'requestTimeoutMs'],
    ['--kb-intent-timeout-ms', 'kbIntentTimeoutMs'],
    ['--search-limit', 'searchLimit'],
    ['--max-reply-chars', 'maxReplyChars'],
  ]);
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === '--apply') {
      options.apply = true;
      continue;
    }
    if (arg === '--dry-run') {
      options.dryRun = true;
      continue;
    }
    if (arg === '--json') {
      options.json = true;
      continue;
    }
    if (arg === '--check-health') {
      options.checkHealth = true;
      continue;
    }
    if (arg === '--no-auto-lookup') {
      options.autoLookup = false;
      continue;
    }
    if (arg === '--no-kb-intent') {
      options.kbIntentRouting = false;
      continue;
    }
    if (arg === '--auto-lookup') {
      options.autoLookup = true;
      continue;
    }
    if (arg === '--help' || arg === '-h') {
      options.help = true;
      continue;
    }
    if (arg === '--chat' || arg.startsWith('--chat=')) {
      const value = arg.includes('=') ? arg.slice('--chat='.length) : argv[++index];
      if (!value) throw new Error('missing_value: --chat');
      options.chat.push(...String(value).split(',').map(item => item.trim()).filter(Boolean));
      continue;
    }
    if (arg.startsWith('--')) {
      const [flag, inline] = arg.split('=', 2);
      const key = valueFlags.get(flag);
      if (!key) throw new Error(`unknown_flag: ${flag}`);
      const value = inline ?? argv[++index];
      if (value === undefined || value === '') throw new Error(`missing_value: ${flag}`);
      options[key] = value;
      continue;
    }
    throw new Error(`unexpected_argument: ${arg}`);
  }
  return options;
}

function buildConfig(options) {
  const projectRoot = String(options.projectRoot || '').trim();
  if (!projectRoot) throw new Error('missing_project_root');
  const resolvedRoot = path.resolve(projectRoot);
  if (!fs.existsSync(resolvedRoot) || !fs.statSync(resolvedRoot).isDirectory()) {
    throw new Error(`project_root_not_found: ${resolvedRoot}`);
  }
  if (!fs.existsSync(path.join(resolvedRoot, 'config', 'wechatagent.json'))) {
    throw new Error(`not_a_wechatagent_workspace: ${resolvedRoot}`);
  }
  const kbId = Number(options.kbId);
  if (!Number.isSafeInteger(kbId) || kbId < 1) throw new Error('invalid_kb_id');
  let chats = Array.isArray(options.chat) ? options.chat : [];
  if (!chats.length) {
    const state = new WeChatAgentState({projectRoot: resolvedRoot, allowedPrivateChats: []});
    const described = state.describe();
    chats = described.privateWhitelist.map(id => `wechat:private:${id}`);
  }
  chats = chats.map(normalizeChatKey).filter(Boolean);
  if (!chats.length) throw new Error('empty_chat_allowlist');
  if (chats.some(chat => !/^wechat:private:[^:]{1,128}$/.test(chat))) {
    throw new Error('private_chats_only');
  }
  const tokenFile = String(options.tokenFile || '').trim();
  if (tokenFile && !fs.existsSync(tokenFile)) throw new Error('token_file_missing');
  const config = {
    enabled: true,
    projectRoot: resolvedRoot,
    baseUrl: String(options.baseUrl || DEFAULT_BASE_URL).trim(),
    kbId,
    allowedPrivateChats: [...new Set(chats)],
    tokenEnv: String(options.tokenEnv || DEFAULT_TOKEN_ENV).trim(),
    tokenFile,
    markerFile: String(options.markerFile || MARKER_FILE).trim(),
    autoLookup: options.autoLookup !== false,
    kbIntentRouting: options.kbIntentRouting !== false,
    kbIntentTimeoutMs: Number(options.kbIntentTimeoutMs || 2500),
    requestTimeoutMs: Number(options.requestTimeoutMs || 6000),
    imageTimeoutMs: Number(options.imageTimeoutMs || 20000),
    imageStatusTimeoutMs: Number(options.imageStatusTimeoutMs || 20000),
    searchLimit: Number(options.searchLimit || 6),
    maxReplyChars: Number(options.maxReplyChars || 1100),
    scrubLocalHistory: true,
  };
  const normalized = normalizeConfig(config);
  if (!normalized.ok) throw new Error(`invalid_config: ${normalized.reason}`);
  return {...normalized.settings, enabled: true};
}

async function checkHealth(baseUrl) {
  try {
    const url = new URL('/api/health', baseUrl);
    const response = await fetch(url, {signal: AbortSignal.timeout(1500)});
    return {ok: response.ok, status: response.status};
  } catch (error) {
    return {ok: false, status: 0, code: String(error?.name || error?.code || 'unreachable')};
  }
}

function print(report, options) {
  if (options.json) {
    process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
    return;
  }
  for (const [key, value] of Object.entries(report)) {
    if (key === 'sessions' && Array.isArray(value)) {
      process.stdout.write(`sessions: ${value.length}\n`);
      for (const session of value) {
        process.stdout.write(`  ${session.key} workMode=${session.workMode} approved=${session.approved}${session.approved ? '' : ` reason=${session.reason}`}\n`);
      }
      continue;
    }
    if (value && typeof value === 'object') {
      process.stdout.write(`${key}: ${JSON.stringify(value)}\n`);
      continue;
    }
    process.stdout.write(`${key}: ${value}\n`);
  }
}

async function inspect(options) {
  const profile = assertProfile(options.profile);
  const {file, content} = readPatch(profile);
  const block = findBlock(content);
  const parsed = parseBlock(block);
  const report = {
    command: 'inspect',
    profile,
    patchFile: file,
    installed: Boolean(block),
    pluginUrl: parsed?.pluginUrl || '',
    config: parsed?.config || null,
  };
  if (options.projectRoot) {
    const state = new WeChatAgentState({
      projectRoot: path.resolve(options.projectRoot),
      allowedPrivateChats: parsed?.config?.allowedPrivateChats || [],
    });
    report.wechat = state.describe();
  }
  if (options.checkHealth) {
    report.health = await checkHealth(parsed?.config?.baseUrl || DEFAULT_BASE_URL);
  }
  print(report, options);
  return report;
}

async function install(options) {
  const profile = assertProfile(options.profile);
  const config = buildConfig(options);
  const block = formatBlock(config);
  const {file, content} = readPatch(profile);
  const next = upsertBlock(content, block);
  const changed = next !== content;
  const report = {
    command: 'install',
    profile,
    patchFile: file,
    changed,
    applied: false,
    config,
  };
  if (options.apply && !options.dryRun) {
    if (changed) {
      const written = writePatch(profile, next);
      report.backup = written.backup;
    }
    report.applied = true;
  } else {
    report.block = block;
  }
  print(report, options);
  return report;
}

function uninstall(options) {
  const profile = assertProfile(options.profile);
  const {file, content} = readPatch(profile);
  const removed = removeBlock(content);
  const report = {
    command: 'uninstall',
    profile,
    patchFile: file,
    changed: removed.changed,
    applied: false,
  };
  if (options.apply && !options.dryRun) {
    if (removed.changed) {
      const written = writePatch(profile, removed.content);
      report.backup = written.backup;
    }
    report.applied = true;
  }
  print(report, options);
  return report;
}

async function verify(options) {
  const profile = assertProfile(options.profile);
  const {file, content} = readPatch(profile);
  const block = findBlock(content);
  if (!block) throw new Error('not_installed');
  const parsed = parseBlock(block);
  let pluginPath;
  try {
    pluginPath = fileURLToPath(parsed.pluginUrl);
  } catch {
    throw new Error('invalid_plugin_url');
  }
  if (!fs.existsSync(pluginPath)) throw new Error(`plugin_missing: ${pluginPath}`);
  const module = await import(`${pathToFileURL(pluginPath).href}?verify=${Date.now()}`);
  if (module.name !== 'wechat-kb-local-bridge' || typeof module.apply !== 'function') {
    throw new Error('plugin_export_invalid');
  }
  const normalized = normalizeConfig(parsed.config);
  if (!normalized.ok) throw new Error(`invalid_config: ${normalized.reason}`);
  if (!normalized.settings.kbId) throw new Error('invalid_config: invalid_kb_id');
  if (normalized.settings.tokenFile && !fs.existsSync(normalized.settings.tokenFile)) {
    throw new Error('token_file_missing');
  }
  const state = new WeChatAgentState({
    projectRoot: normalized.settings.projectRoot,
    allowedPrivateChats: normalized.settings.allowedPrivateChats,
  });
  const report = {
    command: 'verify',
    profile,
    patchFile: file,
    installed: true,
    pluginPath,
    configValid: true,
    wechat: state.describe(),
  };
  print(report, options);
  return report;
}

async function main(argv) {
  const command = argv[0];
  const options = parseArgs(argv.slice(1));
  if (options.help || !command) {
    process.stdout.write(
      'Usage:\n' +
      '  node install.mjs inspect   --profile <dsh-profile> [--project-root <wechatagent-workspace>] [--check-health] [--json]\n' +
      '  node install.mjs install   --profile <dsh-profile> --project-root <wechatagent-workspace> --kb-id <id> [--chat <wechat:private:id>] [--token-file <path>] [--marker-file <path>] [--no-kb-intent] [--kb-intent-timeout-ms <ms>] [--apply] [--json]\n' +
      '  node install.mjs verify    --profile <dsh-profile> [--json]\n' +
      '  node install.mjs uninstall --profile <dsh-profile> [--apply] [--json]\n' +
      '\n' +
      'install/uninstall are dry runs unless --apply is passed.  The installer never writes to the\n' +
      'installed WeChatAgent program, never reads a token, and requires the DSH profile to be stopped\n' +
      'or restarted before the new row takes effect.\n',
    );
    return;
  }
  if (command === 'inspect') return inspect(options);
  if (command === 'install') return install(options);
  if (command === 'verify') return verify(options);
  if (command === 'uninstall') return uninstall(options);
  throw new Error(`unknown_command: ${command}`);
}

const isMain = process.argv[1]
  && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));

if (isMain) {
  main(process.argv.slice(2)).catch(error => {
    process.stderr.write(`error: ${error?.message || String(error)}\n`);
    process.exitCode = 1;
  });
}

export {
  MARKER_END,
  MARKER_START,
  PLUGIN_URL,
  buildConfig,
  findBlock,
  formatBlock,
  inspect,
  install,
  parseArgs,
  parseBlock,
  removeBlock,
  uninstall,
  upsertBlock,
  verify,
};
