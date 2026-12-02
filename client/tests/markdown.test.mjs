import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  escapeHtml,
  normalizeFencedCode,
  renderMarkdown,
  sanitizeLinkHref,
} from '../src/utils/markdown.ts'

// 以下都是防御性验证：只检查清洗器能拒绝危险协议 / 转义原始 HTML，
// 不构造可执行攻击载荷，也不复现攻击。

test('internal citation anchors stay usable', () => {
  assert.equal(sanitizeLinkHref('#cite-1:v1:c0'), '#cite-1:v1:c0')
  const html = renderMarkdown('番茄钟 [1](#cite-1:v1:c0)。')
  assert.match(html, /<a href="#cite-1:v1:c0">1<\/a>/)
})

test('safe protocols are allowed and external links get noopener', () => {
  for (const href of ['https://example.com', 'http://example.com', 'mailto:a@b.c']) {
    assert.equal(sanitizeLinkHref(href), href)
  }
  const html = renderMarkdown('[官网](https://example.com)')
  assert.match(html, /<a href="https:\/\/example.com" rel="noopener noreferrer">官网<\/a>/)
})

test('dangerous link protocols are neutralized, text is kept', () => {
  // 协议白名单之外的 scheme 一律剥掉 href，只保留可见文字。
  for (const href of ['javascript:alert(1)', 'data:text/html,x', 'vbscript:x', 'file:///etc/passwd']) {
    assert.equal(sanitizeLinkHref(href), null, href)
  }
  const html = renderMarkdown('[点我](javascript:alert(1))')
  assert.doesNotMatch(html, /<a /)
  assert.match(html, /点我/)
})

test('protocol obfuscation with control characters is rejected', () => {
  // 换行/制表符不能把危险协议伪装成安全链接。
  assert.equal(sanitizeLinkHref('java\tscript:alert(1)'), null)
  assert.equal(sanitizeLinkHref('java\nscript:alert(1)'), null)
})

test('raw HTML is escaped as plain text, not executed', () => {
  const html = renderMarkdown('<img src=x onerror=alert(1)>')
  assert.doesNotMatch(html, /<img /)
  assert.match(html, /&lt;img /)
  // 正常 Markdown 结构仍可渲染。
  const bold = renderMarkdown('**加粗**')
  assert.match(bold, /<strong>加粗<\/strong>/)
})

test('escapeHtml escapes ampersand, angle brackets and double quotes', () => {
  assert.equal(escapeHtml('<a href="x">&'), '&lt;a href=&quot;x&quot;&gt;&amp;')
})

test('fenced code blocks keep newlines and indentation', () => {
  const html = renderMarkdown('代码块：\n```python\nprint(1)\nif True:\n    print(2)\n```')
  assert.match(html, /<pre><code>/)
  assert.match(html, /print\(1\)\nif True:\n {4}print\(2\)/)
  assert.doesNotMatch(html, /<p><code>/)
})

test('tables are wrapped so narrow screens can scroll them', () => {
  const html = renderMarkdown('| 阶段 | 目标 |\n| --- | --- |\n| 召回 | 扩大候选 |')
  assert.match(html, /<div class="table-scroll"><table>/)
  assert.match(html, /<\/table><\/div>/)
})

test('normalizeFencedCode is a no-op without fences', () => {
  assert.equal(normalizeFencedCode('普通文本'), '普通文本')
  assert.equal(normalizeFencedCode('a\n\nb'), 'a\n\nb')
})
