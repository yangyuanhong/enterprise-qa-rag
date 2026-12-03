import assert from 'node:assert/strict';
import test from 'node:test';

import {
  parsePreferenceCommand,
  renderPreferenceForget,
  renderPreferenceList,
  renderPreferenceRead,
  renderPreferenceRemember,
} from '../preferences.mjs';

test('explicit supported preference commands parse to bounded operations', () => {
  assert.deepEqual(parsePreferenceCommand('记住我的名字叫张三'), {
    action: 'remember', key: 'name', value: '张三',
  });
  assert.deepEqual(parsePreferenceCommand('记住我名字是张三'), {
    action: 'remember', key: 'name', value: '张三',
  });
  assert.deepEqual(parsePreferenceCommand('我叫李四，请记住'), {
    action: 'remember', key: 'name', value: '李四',
  });
  assert.deepEqual(parsePreferenceCommand('以后用英语回复'), {
    action: 'remember', key: 'reply_language', value: '英语',
  });
  assert.deepEqual(parsePreferenceCommand('记住我的回复格式是列表'), {
    action: 'remember', key: 'reply_format', value: '列表',
  });
  assert.deepEqual(parsePreferenceCommand('我的回复格式改成 Markdown'), {
    action: 'remember', key: 'reply_format', value: 'Markdown',
  });
  assert.deepEqual(parsePreferenceCommand('回复语言改成英语'), {
    action: 'remember', key: 'reply_language', value: '英语',
  });
  assert.deepEqual(parsePreferenceCommand('格式改成列表'), {
    action: 'remember', key: 'reply_format', value: '列表',
  });
  assert.deepEqual(parsePreferenceCommand('我叫什么名字？'), {
    action: 'read', key: 'name',
  });
  assert.deepEqual(parsePreferenceCommand('我的回复语言是什么'), {
    action: 'read', key: 'reply_language',
  });
  assert.deepEqual(parsePreferenceCommand('查看我的偏好'), {action: 'list'});
  assert.deepEqual(parsePreferenceCommand('忘记我的名字'), {
    action: 'forget', key: 'name',
  });
  assert.deepEqual(parsePreferenceCommand('清除我的所有偏好'), {
    action: 'forget', key: null,
  });
});

test('unsupported fields are refused locally and ordinary chat is not a command', () => {
  assert.deepEqual(parsePreferenceCommand('记住我的地址是上海市'), {
    action: 'unsupported', field: '地址',
  });
  assert.deepEqual(parsePreferenceCommand('记住我的生日'), {
    action: 'unsupported', field: '生日',
  });
  assert.deepEqual(parsePreferenceCommand('记住我喜欢蓝色'), {
    action: 'unsupported', field: '其他信息',
  });
  assert.deepEqual(parsePreferenceCommand('忘记我的地址'), {
    action: 'unsupported', field: '其他信息',
  });
  for (const text of [
    '我的项目经历',
    '今天天气怎么样',
    '用英语回复我',
    '我的名字叫张三',
    '帮我写一首诗',
  ]) {
    assert.equal(parsePreferenceCommand(text), null, text);
  }
});

test('preference renderers keep values local and human-readable', () => {
  const preferences = [
    {key: 'name', value: '张三'},
    {key: 'reply_language', value: 'en'},
    {key: 'reply_format', value: 'concise'},
  ];
  const list = renderPreferenceList(preferences);
  assert.match(list, /仅保存在本机/);
  assert.match(list, /名字：张三/);
  assert.match(list, /回复语言：英文/);
  assert.match(list, /回复格式：简洁/);
  assert.match(renderPreferenceRead('name', preferences), /张三/);
  assert.match(renderPreferenceRemember('name', '李四', false), /已更新/);
  assert.match(renderPreferenceForget('name', 1), /已忘记/);
  assert.match(renderPreferenceForget(null, 3), /3 项偏好/);
  assert.equal(renderPreferenceForget('name', 0), '本机没有记住你的名字。');
});
