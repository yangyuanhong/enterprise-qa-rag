/**
 * Read-only view of the installed WeChatAgent state needed for authorization.
 *
 * The integration never imports the social bridge plugin and never writes into
 * the WeChatAgent data directory.  It reads two small, host-owned files:
 *
 *  - ``config/wechatagent.json``: the real private-chat whitelist and work mode;
 *  - ``state/accounts/<scope>/dsh-sessions.json``: the authoritative mapping from
 *    a DSH session id to a WeChat conversation key.
 *
 * A missing or ambiguous mapping is a closed gate, not an invitation to guess.
 */

import fs from 'node:fs';
import path from 'node:path';

import {authorizeChat} from './policy.mjs';

const SESSION_FILE = 'dsh-sessions.json';

function readJson(file) {
  const raw = fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, '');
  return JSON.parse(raw);
}

function asStringArray(value) {
  if (!Array.isArray(value)) return [];
  return value
    .map(item => (typeof item === 'string' ? item : item && typeof item === 'object' ? item.id : ''))
    .map(item => String(item || '').trim())
    .filter(Boolean);
}

function safeStat(file) {
  try {
    return fs.statSync(file);
  } catch {
    return null;
  }
}

function containsPath(root, candidate) {
  const relative = path.relative(root, candidate);
  return relative === '' || (!relative.startsWith('..') && !path.isAbsolute(relative));
}

/**
 * Manages a short, mtime-keyed cache of the authorization inputs.
 */
export class WeChatAgentState {
  /**
   * @param {object} options
   * @param {string} options.projectRoot Absolute WeChatAgent data/workspace path.
   * @param {string[]} [options.allowedPrivateChats] Plugin-level opt-in list.
   */
  constructor({projectRoot, allowedPrivateChats = []} = {}) {
    if (!projectRoot || !path.isAbsolute(projectRoot)) {
      throw new Error('projectRoot must be an absolute path');
    }
    this.root = path.resolve(projectRoot);
    this.allowedPrivateChats = [...allowedPrivateChats];
    this._config = null;
    this._sessionFiles = new Map();
    this._lastErrors = [];
  }

  get configPath() {
    return path.join(this.root, 'config', 'wechatagent.json');
  }

  get accountsDir() {
    return path.join(this.root, 'state', 'accounts');
  }

  _readConfig() {
    const stat = safeStat(this.configPath);
    if (!stat) {
      return {
        ok: false,
        reason: 'config_missing',
        privateWhitelist: [],
        workModes: new Map(),
        mtimeMs: 0,
      };
    }
    if (this._config && this._config.mtimeMs === stat.mtimeMs) return this._config;
    let parsed;
    try {
      parsed = readJson(this.configPath);
    } catch (error) {
      const result = {
        ok: false,
        reason: 'config_invalid',
        privateWhitelist: [],
        workModes: new Map(),
        mtimeMs: stat.mtimeMs,
        error: error instanceof Error ? error.message : String(error),
      };
      this._config = result;
      return result;
    }
    const wechat = parsed && typeof parsed === 'object' ? parsed.wechat : null;
    const whitelist = asStringArray(wechat?.whitelist?.private);
    const workModes = new Map();
    if (wechat?.workModes && typeof wechat.workModes === 'object') {
      for (const [key, value] of Object.entries(wechat.workModes)) {
        if (typeof value === 'string' && value.trim()) workModes.set(String(key), value.trim());
      }
    }
    const result = {
      ok: true,
      reason: whitelist.length ? 'ok' : 'empty_whitelist',
      privateWhitelist: whitelist,
      workModes,
      mtimeMs: stat.mtimeMs,
    };
    this._config = result;
    return result;
  }

  _sessionCandidates() {
    const files = new Map();
    let realRoot = this.root;
    try {
      realRoot = fs.realpathSync(this.root);
    } catch {
      // A missing root simply produces no candidates.
    }
    const insideRoot = file => {
      try {
        return containsPath(realRoot, fs.realpathSync(file));
      } catch {
        return false;
      }
    };
    try {
      const entries = fs.readdirSync(this.accountsDir, {withFileTypes: true});
      for (const entry of entries) {
        if (!entry.isDirectory()) continue;
        const file = path.join(this.accountsDir, entry.name, SESSION_FILE);
        const stat = safeStat(file);
        // The account directory is the trusted WeChat-account namespace.  The
        // filename itself is not user-supplied chat content.
        if (stat?.isFile() && insideRoot(file)) files.set(file, entry.name);
      }
    } catch {
      // The accounts directory appears after the first WeChat account is bound.
    }
    const legacy = [
      path.join(this.root, 'state', SESSION_FILE),
      process.env.DSH_HOME
        ? path.join(process.env.DSH_HOME, 'dsh-social-bridge', 'sessions.json')
        : '',
    ].filter(Boolean);
    for (const file of legacy) {
      const stat = safeStat(file);
      if (stat?.isFile() && !files.has(file)) files.set(file, '');
    }
    return [...files].map(([file, account]) => ({file, account}));
  }

  _readSessionFile(file) {
    const stat = safeStat(file);
    if (!stat) return {conversations: [], error: 'missing'};
    const cached = this._sessionFiles.get(file);
    if (cached && cached.mtimeMs === stat.mtimeMs) return cached;
    let parsed;
    try {
      parsed = readJson(file);
    } catch (error) {
      const result = {
        mtimeMs: stat.mtimeMs,
        conversations: [],
        error: error instanceof Error ? error.message : String(error),
      };
      this._sessionFiles.set(file, result);
      return result;
    }
    const conversations = [];
    const mapping = parsed && typeof parsed === 'object' ? parsed.conversations : null;
    if (mapping && typeof mapping === 'object' && !Array.isArray(mapping)) {
      for (const [key, sessionId] of Object.entries(mapping)) {
        if (typeof sessionId !== 'string' || !sessionId.trim()) continue;
        conversations.push([String(key), sessionId.trim()]);
      }
    }
    const result = {mtimeMs: stat.mtimeMs, conversations, error: ''};
    this._sessionFiles.set(file, result);
    return result;
  }

  _sessionMap() {
    const errors = [];
    const bySession = new Map();
    for (const {file, account} of this._sessionCandidates()) {
      const parsed = this._readSessionFile(file);
      if (parsed.error) {
        errors.push({file, error: parsed.error});
        continue;
      }
      for (const [key, sessionId] of parsed.conversations) {
        const current = bySession.get(sessionId);
        if (current && (current.key !== key || current.account !== account)) {
          current.ambiguous = true;
          current.keys.add(key);
        } else if (current) {
          current.keys.add(key);
        } else {
          bySession.set(sessionId, {
            key, keys: new Set([key]), ambiguous: false, file, account,
          });
        }
      }
    }
    this._lastErrors = errors;
    return bySession;
  }

  /**
   * Resolve one DSH session to a private chat and apply both authorization
   * gates.  Any uncertainty returns ``approved: false``.
   * @param {string} sessionId
   */
  resolve(sessionId) {
    const sid = String(sessionId || '');
    if (!sid) return {approved: false, reason: 'no_session'};
    const config = this._readConfig();
    if (!config.ok) {
      return {
        approved: false,
        reason: config.reason,
        privateWhitelist: config.privateWhitelist,
        workModes: config.workModes,
      };
    }
    const sessions = this._sessionMap();
    const entry = sessions.get(sid);
    if (!entry) {
      return {
        approved: false,
        reason: 'session_unmapped',
        config,
        sessionErrors: this._lastErrors,
      };
    }
    if (entry.ambiguous) {
      return {approved: false, reason: 'session_ambiguous', config};
    }
    const key = entry.key;
    const workMode = config.workModes.get(key) || 'social';
    const auth = authorizeChat({
      key,
      workMode,
      privateWhitelist: config.privateWhitelist,
      allowedPrivateChats: this.allowedPrivateChats,
    });
    return {
      ...auth,
      approved: auth.ok,
      sessionId: sid,
      key,
      chatType: key.startsWith('wechat:private:') ? 'private' : 'group',
      account: entry.account || '',
      workMode,
      config,
    };
  }

  /** Read-only summary used by the installer's ``inspect`` command. */
  describe() {
    const config = this._readConfig();
    const sessions = this._sessionMap();
    const privateSessions = [];
    for (const [sessionId, entry] of sessions) {
      const workMode = config.workModes.get(entry.key) || 'social';
      const auth = authorizeChat({
        key: entry.key,
        workMode,
        privateWhitelist: config.privateWhitelist,
        allowedPrivateChats: this.allowedPrivateChats,
      });
      privateSessions.push({
        sessionId,
        key: entry.key,
        workMode,
        approved: auth.ok,
        reason: auth.reason,
        ambiguous: entry.ambiguous,
      });
    }
    return {
      root: this.root,
      configPath: this.configPath,
      configOk: config.ok,
      configReason: config.reason,
      privateWhitelist: config.privateWhitelist,
      workModes: Object.fromEntries(config.workModes),
      allowedPrivateChats: this.allowedPrivateChats,
      sessionCount: sessions.size,
      sessions: privateSessions,
      sessionErrors: this._lastErrors,
    };
  }

  /** True when the root is inside the running EnterpriseQABase workspace (not used as auth). */
  isInside(root) {
    return containsPath(path.resolve(root), this.root);
  }
}
