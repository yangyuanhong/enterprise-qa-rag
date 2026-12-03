/**
 * Durable, excerpt-free marker for chats that have used the local KB path.
 *
 * The marker stores only a SHA-256-derived key per conversation.  It lets a new
 * DSH process (or a rotated session for the same chat) know that bridge history
 * may contain earlier local answers, so history-seed/window/repair requests can
 * be refused instead of being sent to an online model.
 *
 * A corrupt or unreadable marker fails closed: ``has()`` returns true, which
 * blocks history injection rather than risking a leak.
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

export class LocalChatMarker {
  constructor({file, maxEntries = 512} = {}) {
    this.file = file ? path.resolve(file) : '';
    this.maxEntries = Math.max(8, Number(maxEntries) || 512);
    this.memory = new Set();
    this._state = null;
    this._mtimeMs = 0;
  }

  key(chatKey) {
    return crypto.createHash('sha256').update(String(chatKey || '')).digest('hex').slice(0, 32);
  }

  _read() {
    if (!this.file) return {version: 1, chats: {}};
    let stat;
    try {
      stat = fs.statSync(this.file);
    } catch {
      return {version: 1, chats: {}};
    }
    if (this._state && stat.mtimeMs === this._mtimeMs) return this._state;
    try {
      const parsed = JSON.parse(fs.readFileSync(this.file, 'utf8'));
      if (!parsed || parsed.version !== 1 || !parsed.chats
          || typeof parsed.chats !== 'object' || Array.isArray(parsed.chats)) {
        throw new Error('invalid marker');
      }
      this._state = parsed;
      this._mtimeMs = stat.mtimeMs;
      return parsed;
    } catch {
      return {version: 1, chats: {}, corrupt: true};
    }
  }

  /** True when this chat has ever used the local KB path (or the marker is corrupt). */
  has(chatKey) {
    const key = String(chatKey || '');
    if (!key) return false;
    if (this.memory.has(key)) return true;
    const state = this._read();
    if (state.corrupt) return true;
    return Boolean(state.chats[this.key(key)]);
  }

  /** Persist a marker.  The in-memory set is updated even if disk is read-only. */
  mark(chatKey) {
    const key = String(chatKey || '');
    if (!key) return;
    this.memory.add(key);
    if (!this.file) return;
    const state = this._read();
    if (state.corrupt) state.chats = {};
    state.chats[this.key(key)] = Date.now();
    const entries = Object.entries(state.chats)
      .sort((left, right) => Number(right[1]) - Number(left[1]))
      .slice(0, this.maxEntries);
    state.chats = Object.fromEntries(entries);
    fs.mkdirSync(path.dirname(this.file), {recursive: true});
    const temporary = `${this.file}.${process.pid}.${Date.now()}.tmp`;
    fs.writeFileSync(temporary, JSON.stringify(state), {encoding: 'utf8', mode: 0o600});
    fs.renameSync(temporary, this.file);
    this._state = state;
    try {
      this._mtimeMs = fs.statSync(this.file).mtimeMs;
    } catch {
      this._mtimeMs = 0;
    }
  }
}
