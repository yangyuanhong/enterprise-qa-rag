/**
 * Explicit, bounded WeChat preference commands.
 *
 * This parser is intentionally narrow: only name, reply language and reply
 * format may be read, remembered or forgotten.  It never treats free-form chat
 * as a preference write, and unsupported personal fields are refused locally
 * rather than forwarded to the online model.
 */

const FIELD_KEYS = Object.freeze({
  名字: 'name',
  姓名: 'name',
  回复语言: 'reply_language',
  语言: 'reply_language',
  回复格式: 'reply_format',
  格式: 'reply_format',
});

const PREF_LABELS = Object.freeze({
  name: '名字',
  reply_language: '回复语言',
  reply_format: '回复格式',
});

const LANGUAGE_LABELS = Object.freeze({
  zh: '中文', en: '英文', ja: '日文', ko: '韩文',
  fr: '法文', de: '德文', es: '西班牙文',
});

const FORMAT_LABELS = Object.freeze({
  plain: '纯文本', markdown: 'Markdown', concise: '简洁',
  detailed: '详细', bullet: '列表',
});

const SUPPORTED = new Set(['name', 'reply_language', 'reply_format']);

function cleanValue(value) {
  let text = String(value || '').trim();
  text = text.replace(/^["'“”‘’]+|["'“”‘’]+$/g, '').trim();
  text = text.replace(/^(?:叫|是|为|改成|设为|记成|设置成|：|:)\s*/u, '').trim();
  text = text.replace(/[。！!？?]+$/u, '').trim();
  return text;
}

function cleanField(value) {
  return String(value || '').replace(/[\s，,。:：]/g, '').trim();
}

function confirmationNeeded(value) {
  return /(?:吗|呢|吧|好吗|可以吗|行吗|好不好|行不行|可以么|行么)[。！!？?]*$/u
    .test(cleanValue(value));
}

function unsupported(field) {
  return {action: 'unsupported', field: cleanField(field).slice(0, 24)};
}

/** Parse one explicit local preference command; null means ordinary chat. */
export function parsePreferenceCommand(text) {
  const raw = String(text || '').trim();
  if (!raw) return null;
  const value = raw.replace(/\s+/g, ' ').trim();

  // Forget-all must precede forget-one.
  if (/^(?:请|麻烦|帮我)?\s*(?:忘记|忘掉|删除|清除|清空)\s*(?:我的)?\s*(?:所有|全部|本机)?\s*(?:微信)?偏好[。！!]*$/u.test(value)) {
    return {action: 'forget', key: null};
  }

  const forget = /^(?:请|麻烦|帮我)?\s*(?:忘记|忘掉|删除|清除)\s*(?:我的|我)?\s*(名字|姓名|回复语言|语言|回复格式|格式)[。！!]*$/u.exec(value);
  if (forget) {
    return {action: 'forget', key: FIELD_KEYS[forget[1]]};
  }

  if (/^(?:我(?:叫|的?名字(?:是|叫)?)\s*什么(?:名字)?|我的名字(?:是|叫)?\s*什么|你还记得我叫什么(?:名字)?吗|你记得我的名字吗)[？?。！!]*$/u.test(value)) {
    return {action: 'read', key: 'name'};
  }
  if (/^(?:我的回复语言(?:是|设置成|设为)?\s*什么|你(?:平时|一般)?用什么语言(?:回复|回答)我)[？?。！!]*$/u.test(value)) {
    return {action: 'read', key: 'reply_language'};
  }
  if (/^(?:我的回复格式(?:是|设置成|设为)?\s*什么|你(?:平时|一般)?用什么格式(?:回复|回答)我)[？?。！!]*$/u.test(value)) {
    return {action: 'read', key: 'reply_format'};
  }
  if (/^(?:查看|看看|列出|显示)?\s*(?:我的)?(?:本机)?(?:微信)?偏好(?:是什么|有哪些|列表)?[？?。！!]*$/u.test(value)) {
    return {action: 'list'};
  }

  let match = /^(?:请|麻烦|帮我)?\s*记住(?:一下)?\s*(?:我的|我)?名字\s*(?:叫|是|为|改成|设为|记成|：|:)?\s*(.*)$/u.exec(value);
  if (match) {
    const name = cleanValue(match[1]);
    if (!name) return unsupported('名字');
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'name'};
    return {action: 'remember', key: 'name', value: name};
  }
  match = /^(?:请|麻烦|帮我)?\s*记住\s*我叫\s*(.+)$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'name'};
    return {action: 'remember', key: 'name', value: cleanValue(match[1])};
  }
  match = /^我叫\s*(.+?)\s*[，,]\s*(?:请)?记住(?:一下)?[。！!]?$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'name'};
    return {action: 'remember', key: 'name', value: cleanValue(match[1])};
  }
  match = /^我的名字\s*(?:叫|是|为)\s*(.+?)\s*[，,]\s*(?:请)?记住[。！!]?$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'name'};
    return {action: 'remember', key: 'name', value: cleanValue(match[1])};
  }
  match = /^(?:以后|今后|以后就)\s*叫我\s*(.+)$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'name'};
    return {action: 'remember', key: 'name', value: cleanValue(match[1])};
  }
  match = /^叫我\s*(.+?)\s*[，,]\s*(?:请)?记住[。！!]?$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'name'};
    return {action: 'remember', key: 'name', value: cleanValue(match[1])};
  }

  match = /^(?:请|麻烦|帮我)?\s*记住(?:一下)?\s*(?:我的|我)?回复语言\s*(?:是|为|改成|设为|：|:)?\s*(.*)$/u.exec(value);
  if (match) {
    const language = cleanValue(match[1]);
    if (!language) return unsupported('回复语言');
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'reply_language'};
    return {action: 'remember', key: 'reply_language', value: language};
  }
  match = /^(?:以后|今后|默认)(?:请)?\s*(?:用|以)\s*(.+?)\s*(?:回复|回答)(?:我)?\s*(?:吧|吗|呢|好吗|可以吗|行吗|好不好|行不行|可以么|行么)[。！!？?]*$/u.exec(value);
  if (match) return {action: 'confirm', key: 'reply_language'};
  match = /^(?:以后|今后|默认)(?:请)?\s*(?:用|以)\s*(.+?)\s*(?:回复|回答)(?:我)?[。！!]?$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'reply_language'};
    return {action: 'remember', key: 'reply_language', value: cleanValue(match[1])};
  }
  match = /^(?:我的)?回复语言\s*(?:是|为|改成|设为|：|:)\s*(.+)$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'reply_language'};
    return {action: 'remember', key: 'reply_language', value: cleanValue(match[1])};
  }

  match = /^(?:请|麻烦|帮我)?\s*记住(?:一下)?\s*(?:我的|我)?回复格式\s*(?:是|为|改成|设为|：|:)?\s*(.*)$/u.exec(value);
  if (match) {
    const format = cleanValue(match[1]);
    if (!format) return unsupported('回复格式');
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'reply_format'};
    return {action: 'remember', key: 'reply_format', value: format};
  }
  match = /^(?:以后|今后|默认)(?:请)?\s*(?:用|以)\s*(.+?)\s*(?:格式|排版)\s*(?:回复|回答)(?:我)?\s*(?:吧|吗|呢|好吗|可以吗|行吗|好不好|行不行|可以么|行么)[。！!？?]*$/u.exec(value);
  if (match) return {action: 'confirm', key: 'reply_format'};
  match = /^(?:以后|今后|默认)(?:请)?\s*(?:用|以)\s*(.+?)\s*(?:格式|排版)\s*(?:回复|回答)(?:我)?[。！!]?$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'reply_format'};
    return {action: 'remember', key: 'reply_format', value: cleanValue(match[1])};
  }
  match = /^(?:我的)?回复格式\s*(?:是|为|改成|设为|：|:)\s*(.+)$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'reply_format'};
    return {action: 'remember', key: 'reply_format', value: cleanValue(match[1])};
  }
  match = /^(?:(?:回复|回答)(?:格式)?|格式)(?:用|改成|设为)\s*(.+?)[。！!]?$/u.exec(value);
  if (match) {
    if (confirmationNeeded(match[1])) return {action: 'confirm', key: 'reply_format'};
    return {action: 'remember', key: 'reply_format', value: cleanValue(match[1])};
  }

  // Explicit "remember my <unsupported field> is ..." must be refused locally,
  // never forwarded to the online model.
  match = /^(?:请|麻烦|帮我)?\s*记住(?:一下)?\s*(?:我的)?\s*([^\s，,。:：]{1,20})\s*(?:是|为|叫|：|:)\s*(.+)$/u.exec(value);
  if (match) return unsupported(match[1]);
  match = /^(?:请|麻烦|帮我)?\s*记住(?:一下)?\s*(?:我的)?\s*(地址|住址|电话|手机号|手机|邮箱|生日|年龄|公司|职位|工作|爱好|习惯|身份证|银行卡|密码|账号)[。！!]*$/u.exec(value);
  if (match) return unsupported(match[1]);
  if (/^(?:请|麻烦|帮我)?\s*(?:记住|记一下)\s*\S+/u.test(value)) {
    return unsupported('其他信息');
  }
  if (/^(?:请|麻烦|帮我)?\s*(?:忘记|忘掉|删除|清除)\s*(?:我的)?\S+/u.test(value)) {
    return unsupported('其他信息');
  }

  return null;
}

export function preferenceLabel(key) {
  return PREF_LABELS[key] || String(key || '');
}

export function preferenceValueLabel(key, value) {
  const text = String(value || '');
  if (key === 'reply_language') return LANGUAGE_LABELS[text] || text;
  if (key === 'reply_format') return FORMAT_LABELS[text] || text;
  return text;
}

export function renderPreferenceList(preferences = []) {
  const rows = Array.isArray(preferences) ? preferences.filter(item =>
    item && SUPPORTED.has(item.key) && typeof item.value === 'string') : [];
  if (!rows.length) {
    return '本机还没有记住你的名字、回复语言或回复格式。';
  }
  return [
    '本机已记住（仅保存在本机，不会发送到线上模型）：',
    ...rows.map(item => `${preferenceLabel(item.key)}：${preferenceValueLabel(item.key, item.value)}`),
  ].join('\n');
}

export function renderPreferenceRead(key, preferences = []) {
  const row = (Array.isArray(preferences) ? preferences : [])
    .find(item => item && item.key === key);
  if (!row) return `本机还没有记住你的${preferenceLabel(key)}。`;
  return `你的${preferenceLabel(key)}：${preferenceValueLabel(key, row.value)}。`;
}

export function renderPreferenceRemember(key, value, created) {
  return `${created ? '已记住' : '已更新'}你的${preferenceLabel(key)}：${preferenceValueLabel(key, value)}。`;
}

export function renderPreferenceForget(key, deleted) {
  if (key) {
    return deleted > 0
      ? `已忘记你的${preferenceLabel(key)}。`
      : `本机没有记住你的${preferenceLabel(key)}。`;
  }
  return deleted > 0
    ? `已清除本机记住的 ${deleted} 项偏好。`
    : '本机没有记住任何偏好。';
}

export const PREFERENCE_IDENTITY_REPLY =
  '无法确认当前微信账号或发送者，本次没有保存偏好，也没有发送到线上模型。';
export const PREFERENCE_PERMISSION_REPLY =
  '本机偏好功能未授权（需要 memory 权限），本次没有保存，也没有发送到线上模型。';
export const PREFERENCE_UNAVAILABLE_REPLY =
  '本机偏好存储暂时不可用，本次没有保存，也没有发送到线上模型。';
export const PREFERENCE_INVALID_REPLY =
  '偏好值格式不支持；名字、回复语言或回复格式没有被保存，也没有发送到线上模型。';
