import assert from 'node:assert/strict'
import { test } from 'node:test'
import { Marked } from 'marked'

import {
  findCitedSource,
  isCitedSource,
  orderedSources,
  sourceChunkIds,
  sourceLabel,
  sourceTagType,
} from '../src/utils/citations.ts'

function source(overrides = {}) {
  return {
    file_name: 'notes.txt',
    content: '原文',
    chunk_id: '1:v1:c0',
    in_context: true,
    cited: false,
    ...overrides,
  }
}

test('only a backend-confirmed citation counts as cited', () => {
  assert.equal(isCitedSource(source({ cited: true, citation_index: 1 })), true)
  // cited=true 但没有序号、片段ID 或 in_context，仍然不能冒充引用。
  assert.equal(isCitedSource(source({ cited: true })), false)
  assert.equal(isCitedSource(source({ cited: true, citation_index: 0 })), false)
  assert.equal(isCitedSource(source({ cited: true, citation_index: 1, chunk_id: '' })), false)
  assert.equal(isCitedSource(source({ cited: true, citation_index: 1, in_context: false })), false)
  assert.equal(isCitedSource(undefined), false)
})

test('legacy and reference-only sources are never treated as cited', () => {
  const legacy = { file_name: 'old.txt', content: '旧记录', score: 0.61 }
  assert.equal(isCitedSource(legacy), false)
  assert.equal(sourceLabel(legacy), '旧记录 · 检索参考')
  assert.equal(sourceTagType(legacy), 'info')

  assert.equal(sourceLabel(source()), '检索参考')
  assert.equal(sourceTagType(source()), 'info')
})

test('cited sources are ordered by citation index before references', () => {
  const reference = source({ chunk_id: '4:v1:c0' })
  const second = source({ chunk_id: '2:v1:c0', cited: true, citation_index: 2 })
  const first = source({ chunk_id: '1:v1:c0', cited: true, citation_index: 1 })
  const ordered = orderedSources([reference, second, first])
  assert.deepEqual(
    ordered.map((item) => item.chunk_id),
    ['1:v1:c0', '2:v1:c0', '4:v1:c0'],
  )
  assert.equal(sourceLabel(first), '答案引用 1')
  assert.equal(sourceTagType(first), 'success')
})

function escapeHtml(text) {
  return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')
}

test('backend citation links are rendered as anchors, not plain brackets', () => {
  // Keep this close to MessageItem.vue: raw HTML is escaped, links still render.
  const marked = new Marked({
    breaks: true,
    renderer: { html: ({ text }) => escapeHtml(text) },
  })
  const html = marked.parse('番茄钟 [1](#cite-1:v1:c0)。', { async: false })
  assert.match(html, /<a href="#cite-1:v1:c0">1<\/a>/)
  // 模型伪造的原始标记不会被前端自行升级成链接。
  const raw = marked.parse('伪造 [[cite:9:v9:c9]]', { async: false })
  assert.doesNotMatch(raw, /<a /)
})

test('click lookup only matches a currently cited chunk id', () => {
  const sources = [
    source({ chunk_id: '1:v1:c0', cited: true, citation_index: 1 }),
    source({ chunk_id: '2:v1:c0', cited: false }),
    { file_name: 'old.txt', content: '旧记录' },
  ]
  assert.equal(findCitedSource(sources, '1:v1:c0')?.chunk_id, '1:v1:c0')
  // 伪造、越界、检索参考和旧记录都不能打开成有效引用。
  assert.equal(findCitedSource(sources, '2:v1:c0'), undefined)
  assert.equal(findCitedSource(sources, '9:v9:c9'), undefined)
  assert.equal(findCitedSource(sources, ''), undefined)
  assert.equal(findCitedSource(undefined, '1:v1:c0'), undefined)
})

test('exact-body duplicate aliases resolve to the representative citation', () => {
  const representative = source({
    chunk_id: '1:v1:c0',
    duplicate_chunk_ids: ['2:v1:c0'],
    duplicate_sources: [{ chunk_id: '3:v1:c0', doc_id: 3, file_name: 'copy.txt', section: '副本', version: 1 }],
    cited: true,
    citation_index: 1,
  })
  assert.deepEqual(sourceChunkIds(representative), ['1:v1:c0', '2:v1:c0', '3:v1:c0'])
  // 后端正常会把别名改写为代表 ID；旧消息直接带别名链接时也能找到同一条引用。
  assert.equal(findCitedSource([representative], '2:v1:c0')?.chunk_id, '1:v1:c0')
  assert.equal(findCitedSource([representative], '3:v1:c0')?.chunk_id, '1:v1:c0')
  assert.equal(findCitedSource([representative], '9:v9:c9'), undefined)
})
