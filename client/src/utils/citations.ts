/**
 * T07a 引用展示规则。
 *
 * 后端已经把模型输出里的稳定片段 ID 与当次上下文校验过：
 * - cited=true + citation_index>0：模型在答案中明确引用，且 ID 属于本轮上下文；
 * - 其他来源（包括没有 cited/in_context 字段的旧聊天记录）：只是检索参考。
 *
 * 这里所有函数都不能自行把某个片段“升级”为引用，避免旧记录或伪造标记冒充已引用。
 */
import type { Source } from '@/api/types'

/** 是否为后端校验通过的答案引用 */
export function isCitedSource(source: Source | null | undefined): boolean {
  return Boolean(
    source
      && source.cited === true
      && source.in_context === true
      && typeof source.chunk_id === 'string'
      && source.chunk_id.length > 0
      && typeof source.citation_index === 'number'
      && Number.isInteger(source.citation_index)
      && source.citation_index > 0,
  )
}

/** 引用序号；非有效引用返回 null */
export function citationIndex(source: Source): number | null {
  return isCitedSource(source) ? source.citation_index! : null
}

/**
 * 展示顺序：有效引用按模型引用顺序排在前面，其余检索参考保持原顺序。
 * 不修改传入数组。
 */
export function orderedSources(sources: Source[] | null | undefined): Source[] {
  return [...(sources ?? [])].sort((a, b) => {
    const ai = citationIndex(a)
    const bi = citationIndex(b)
    if (ai !== null && bi !== null) return ai - bi
    if (ai !== null) return -1
    if (bi !== null) return 1
    return 0
  })
}

/**
 * 一条来源可以匹配的稳定片段 ID：代表 ID + 精确正文去重时合并的别名 ID。
 * 后端通常把别名引用改写成代表 ID；这里兼容旧消息或自定义调用方。
 */
export function sourceChunkIds(source: Source | null | undefined): string[] {
  if (!source) return []
  const ids: string[] = []
  const add = (id: unknown) => {
    if (typeof id === 'string' && id && !ids.includes(id)) ids.push(id)
  }
  add(source.chunk_id)
  if (Array.isArray(source.duplicate_chunk_ids)) {
    for (const id of source.duplicate_chunk_ids) add(id)
  }
  if (Array.isArray(source.duplicate_sources)) {
    for (const duplicate of source.duplicate_sources) add(duplicate.chunk_id)
  }
  return ids
}

/** 根据答案里 #cite-片段ID 链接查找有效引用；伪造/越界/旧记录不会匹配 */
export function findCitedSource(
  sources: Source[] | null | undefined,
  chunkId: string,
): Source | undefined {
  return (sources ?? []).find(
    (source) => isCitedSource(source) && sourceChunkIds(source).includes(chunkId),
  )
}

/** 来源状态标签 */
export function sourceLabel(source: Source): string {
  const index = citationIndex(source)
  if (index !== null) return `答案引用 ${index}`
  // 旧聊天记录没有 in_context 字段；只展示为参考，不冒充引用。
  if (source.in_context === undefined && source.cited === undefined) {
    return '旧记录 · 检索参考'
  }
  return '检索参考'
}

/** 来源状态标签颜色：只有后端确认的答案引用用 success */
export function sourceTagType(source: Source): 'success' | 'info' {
  return isCitedSource(source) ? 'success' : 'info'
}
