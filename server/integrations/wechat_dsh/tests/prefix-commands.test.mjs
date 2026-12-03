import assert from 'node:assert/strict';
import test from 'node:test';

import {
  PREFIX_USAGE_REPLY,
  parsePrivatePrefixCommand,
} from '../prefix-commands.mjs';

test('explicit KB prefixes accept Chinese/ASCII colon, spoken comma and ASR whitespace', () => {
  for (const text of [
    '查知识库：年假怎么规定？',
    '查知识库: 年假怎么规定？',
    '查知识库，年假怎么规定？',
    '查知识库, 年假怎么规定？',
    '查知识库 年假怎么规定？',
    '  查知识库：年假怎么规定？  ',
  ]) {
    assert.deepEqual(parsePrivatePrefixCommand(text), {
      kind: 'kb', query: '年假怎么规定？',
    }, text);
  }
});

test('preference prefixes save only supported explicit values', () => {
  for (const [text, key, value] of [
    ['保存个人信息：我的名字叫张三', 'name', '张三'],
    ['保存个人信息，名字叫李四', 'name', '李四'],
    ['保存个人信息 回复语言改成英语', 'reply_language', '英语'],
    ['保存个人信息:回复格式是列表', 'reply_format', '列表'],
    ['保存个人信息：记住我的名字叫王五', 'name', '王五'],
  ]) {
    assert.deepEqual(parsePrivatePrefixCommand(text), {
      kind: 'preference-save', preference: {key, value},
    }, text);
  }
  assert.deepEqual(parsePrivatePrefixCommand('查看个人信息'), {kind: 'preference-view'});
  assert.deepEqual(parsePrivatePrefixCommand('查看个人信息。'), {kind: 'preference-view'});
  assert.deepEqual(parsePrivatePrefixCommand('忘记个人信息：名字'), {
    kind: 'preference-forget', key: 'name',
  });
  assert.deepEqual(parsePrivatePrefixCommand('忘记个人信息 回复语言'), {
    kind: 'preference-forget', key: 'reply_language',
  });
});

test('recognized but empty/invalid prefixes get local usage', () => {
  for (const text of [
    '查知识库',
    '查知识库：',
    '查知识库，   ',
    '保存个人信息',
    '保存个人信息：',
    '保存个人信息：地址是上海市',
    '保存个人信息：名字叫张三好吗',
    '查看个人信息：名字',
    '查看个人信息abc',
    '忘记个人信息',
    '忘记个人信息：',
    '忘记个人信息：生日',
  ]) {
    assert.equal(parsePrivatePrefixCommand(text).kind, 'usage', text);
  }
  assert.match(PREFIX_USAGE_REPLY, /查知识库/);
  assert.match(PREFIX_USAGE_REPLY, /保存个人信息/);
  assert.match(PREFIX_USAGE_REPLY, /查看个人信息/);
  assert.match(PREFIX_USAGE_REPLY, /忘记个人信息/);
});

test('explicit image prefixes require colon or comma and keep a bounded prompt', () => {
  for (const [text, prompt] of [
    ['生图：一只橘猫坐在窗台上', '一只橘猫坐在窗台上'],
    ['生图: 一只橘猫坐在窗台上', '一只橘猫坐在窗台上'],
    ['生图，一只橘猫坐在窗台上', '一只橘猫坐在窗台上'],
    ['生图,一只橘猫坐在窗台上', '一只橘猫坐在窗台上'],
    ['  生图： 一只橘猫坐在窗台上  ', '一只橘猫坐在窗台上'],
  ]) {
    assert.deepEqual(parsePrivatePrefixCommand(text), {
      kind: 'image', prompt,
    }, text);
  }
  for (const text of [
    '生图 一只橘猫',
    '生图一只橘猫',
    '帮我生图：一只橘猫',
    '生图真好玩',
  ]) {
    assert.equal(parsePrivatePrefixCommand(text), null, text);
  }
  for (const text of ['生图', '生图：', '生图，   ']) {
    assert.equal(parsePrivatePrefixCommand(text).kind, 'usage', text);
  }
});

test('image-to-image prefix binds a positive reference and keeps a bounded prompt', () => {
  for (const [text, referenceTaskId, prompt] of [
    ['图生图：任务 3，把背景换成雪地', 3, '把背景换成雪地'],
    ['图生图：3，描述', 3, '描述'],
    ['图生图:任务 12, 加一顶帽子', 12, '加一顶帽子'],
    ['图生图，任务 7，换成水彩', 7, '换成水彩'],
    ['图生图 9，保持人物不变', 9, '保持人物不变'],
    ['  图生图：任务 3， 把背景换成雪地  ', 3, '把背景换成雪地'],
  ]) {
    assert.deepEqual(parsePrivatePrefixCommand(text), {
      kind: 'image-to-image', referenceTaskId, prompt,
    }, text);
  }
  for (const text of [
    '图生图',
    '图生图：',
    '图生图：任务',
    '图生图：任务 3',
    '图生图：任务 3，',
    '图生图：0，描述',
    '图生图：-1，描述',
    '图生图：abc，描述',
    '图生图：任务 3 描述',
    '图生图：任务 3，' + '雪'.repeat(1001),
  ]) {
    assert.equal(parsePrivatePrefixCommand(text).kind, 'usage', text);
  }
  assert.equal(parsePrivatePrefixCommand('图生图真好玩'), null);
  assert.match(PREFIX_USAGE_REPLY, /图生图/);
});

test('image result prefix only accepts one positive task id', () => {
  assert.deepEqual(parsePrivatePrefixCommand('生图结果：12'), {
    kind: 'image-status', taskId: 12,
  });
  assert.deepEqual(parsePrivatePrefixCommand('生图结果, 7'), {
    kind: 'image-status', taskId: 7,
  });
  for (const text of [
    '生图结果',
    '生图结果：',
    '生图结果：abc',
    '生图结果：0',
    '生图结果：-1',
    '生图结果：12 额外',
    '生图结果：１２',
  ]) {
    assert.equal(parsePrivatePrefixCommand(text).kind, 'usage', text);
  }
  for (const text of ['生图结果很好', '生图结果 12']) {
    assert.equal(parsePrivatePrefixCommand(text), null, text);
  }
});

test('ordinary text without a prefix is never a command', () => {
  for (const text of [
    '总结我的项目经验',
    '我的项目经历',
    '记住我的名字叫张三',
    '以后用英语回复',
    '年假怎么规定？',
    '帮我查一下知识库里的年假规定',
    '帮我画一只猫',
  ]) {
    assert.equal(parsePrivatePrefixCommand(text), null, text);
  }
});
