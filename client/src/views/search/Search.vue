<!-- 原文检索页：登录用户直接查看向量/关键词检索命中的真实片段，不经过大模型生成 -->
<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { knowledgeApi, searchApi } from '@/api'
import type { KnowledgeBase, SearchResultItem } from '@/api/types'
import UserMenu from '@/components/UserMenu.vue'

const kbList = ref<KnowledgeBase[]>([])
const kbId = ref<number | null>(null)
const query = ref('')
const docIdsText = ref('')
const limit = ref(4)
const loading = ref(false)
const searched = ref(false)
const results = ref<SearchResultItem[]>([])
const rerankEnabled = ref(true)

/** 解析可选的文档 ID 过滤，支持逗号、中文逗号或空格分隔 */
function parseDocIds(): number[] | null | undefined {
  const text = docIdsText.value.trim()
  if (!text) return undefined
  const ids: number[] = []
  for (const part of text.split(/[,，\s]+/).filter(Boolean)) {
    const id = Number(part)
    if (!Number.isInteger(id) || id <= 0) {
      ElMessage.warning('文档 ID 只能是正整数，多个用逗号分隔')
      return null
    }
    if (!ids.includes(id)) ids.push(id)
  }
  return ids
}

/** 执行检索 */
async function runSearch() {
  const q = query.value.trim()
  if (!q) {
    ElMessage.warning('请输入要检索的问题或关键词')
    return
  }
  const docIds = parseDocIds()
  if (docIds === null) return

  loading.value = true
  searched.value = true
  try {
    const res = await searchApi.search({
      query: q,
      kb_id: kbId.value,
      doc_ids: docIds,
      limit: limit.value,
    })
    results.value = res.results
    rerankEnabled.value = res.rerank_enabled
  } finally {
    loading.value = false
  }
}

/** 输入框 Enter 直接检索，Shift+Enter 换行 */
function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    runSearch()
  }
}

/** 分数标签；分数只表示检索排序方式，不是答案可信度 */
function scoreText(item: SearchResultItem): string {
  if (item.score_type === 'keyword') return '编号补召回'
  if (item.score_type === 'rerank') {
    return item.score === null ? '重排分数' : `重排分数 ${item.score.toFixed(3)}`
  }
  return item.score === null ? '向量相似度' : `向量相似度 ${item.score.toFixed(3)}`
}

/** 精确正文去重后保留的其他来源，展示文件名和稳定片段 ID 供核对 */
function duplicateText(item: SearchResultItem): string {
  return (item.duplicate_sources ?? [])
    .map((source) => `${source.file_name}（${source.chunk_id}）`)
    .join('、')
}

onMounted(async () => {
  kbList.value = await knowledgeApi.list()
})
</script>

<template>
  <div class="search-page">
    <header class="header">
      <div class="brand">
        <span class="brand-mark">
          <el-icon :size="17"><Search /></el-icon>
        </span>
        <div class="brand-copy">
          <strong>原文检索</strong>
          <span>知识库原文命中</span>
        </div>
      </div>
      <div class="header-right">
        <router-link to="/chat" class="header-action" aria-label="返回问答">
          <el-button text icon="ChatDotRound" class="header-button">
            <span class="action-label">返回问答</span>
          </el-button>
        </router-link>
        <span class="header-divider" aria-hidden="true" />
        <UserMenu />
      </div>
    </header>

    <main class="main">
      <div class="main-inner">
        <section class="query-panel">
          <el-input
            v-model="query"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 5 }"
            resize="none"
            maxlength="1000"
            class="query-input"
            placeholder="输入问题或关键词，例如：EQ-204 的负责人是谁？"
            aria-label="检索问题"
            @keydown="onKeydown"
          />
          <div class="filters">
            <div class="filter-item">
              <span class="filter-label">知识库</span>
              <el-select v-model="kbId" placeholder="全部知识库" clearable class="filter-select">
                <el-option v-for="kb in kbList" :key="kb.id" :label="kb.name" :value="kb.id" />
              </el-select>
            </div>
            <div class="filter-item">
              <span class="filter-label">文档 ID</span>
              <el-input
                v-model="docIdsText"
                placeholder="可选，多个用逗号分隔"
                clearable
                class="filter-input"
              />
            </div>
            <div class="filter-item">
              <span class="filter-label">返回数量</span>
              <el-select v-model="limit" class="filter-count">
                <el-option v-for="n in [2, 3, 4, 5, 10, 20]" :key="n" :label="String(n)" :value="n" />
              </el-select>
            </div>
            <el-button type="primary" icon="Search" :loading="loading" class="search-btn" @click="runSearch">
              检索
            </el-button>
          </div>
          <p class="hint">
            分数表示检索排序方式（向量相似度 / 重排分数 / 编号补召回），不代表答案可信度；页码只在解析器提供时显示。
          </p>
        </section>

        <section v-loading="loading" class="results">
          <div v-if="results.length" class="result-summary">
            <strong>{{ results.length }}</strong> 条原文 · 当前为{{ rerankEnabled ? ' rerank 重排' : '向量召回 + 编号补召回' }}结果。
          </div>
          <div v-for="item in results" :key="item.chunk_id" class="result-card">
            <div class="result-head">
              <div class="file">
                <el-icon><Document /></el-icon>
                <span class="file-name" :title="item.file_name">{{ item.file_name }}</span>
              </div>
              <div class="tags">
                <el-tag size="small" type="info">{{ scoreText(item) }}</el-tag>
                <el-tag v-if="item.version !== null" size="small" effect="plain">
                  v{{ item.version }}
                </el-tag>
                <el-tag v-if="item.page !== undefined" size="small" effect="plain">
                  第 {{ item.page }} 页
                </el-tag>
              </div>
            </div>
            <div v-if="item.section" class="section">{{ item.section }}</div>
            <div class="content">{{ item.content }}</div>
            <div v-if="item.duplicate_sources?.length" class="duplicates">
              另有 {{ item.duplicate_sources.length }} 个完全相同片段：{{ duplicateText(item) }}
            </div>
            <div class="chunk-id">chunk_id：{{ item.chunk_id }}</div>
          </div>
          <el-empty
            v-if="!loading && !results.length"
            :description="searched ? '没有检索到有效原文' : '输入问题后查看真实检索原文'"
          />
        </section>
      </div>
    </main>
  </div>
</template>

<style scoped>
.search-page {
  display: flex;
  flex-direction: column;
  height: 100dvh;
  background: var(--app-bg);
}

.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-shrink: 0;
  height: 64px;
  padding: 0 24px;
  background: var(--app-surface);
  border-bottom: 1px solid var(--app-border);
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.brand-mark {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  width: 30px;
  height: 30px;
  border-radius: 8px;
  background: var(--app-accent);
  color: #fff;
}

.brand-copy {
  display: flex;
  flex-direction: column;
  line-height: 1.3;
  min-width: 0;
}

.brand-copy strong {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: 0.01em;
}

.brand-copy span {
  font-size: 11px;
  color: var(--app-text-muted);
  letter-spacing: 0.08em;
}

.header-right {
  display: flex;
  align-items: center;
  gap: 12px;
}

.header-action {
  display: inline-flex;
}

.header-button {
  height: 34px;
  padding: 0 10px;
  color: var(--app-text-secondary);
  font-size: 13px;
}

.header-button:hover {
  color: var(--app-accent);
  background: var(--app-accent-soft);
}

.header-divider {
  width: 1px;
  height: 20px;
  background: var(--app-border);
}

.main {
  flex: 1;
  overflow-y: auto;
  padding: clamp(28px, 1.8vw, 44px) clamp(24px, 1.5vw, 48px) clamp(40px, 2.4vw, 64px);
}

.main-inner {
  width: 100%;
  max-width: clamp(960px, 62vw, 1180px);
  margin: 0 auto;
}

.query-panel {
  padding: 20px;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-lg);
  background: var(--app-surface);
  box-shadow: var(--app-shadow-sm);
}

.query-input :deep(.el-textarea__inner) {
  padding: 10px 12px;
  font-size: 14px;
  line-height: 1.7;
}

.filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 14px;
  margin-top: 14px;
}

.filter-item {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  color: var(--app-text-muted);
  font-size: 12.5px;
}

.filter-label {
  white-space: nowrap;
}

.filter-select {
  width: 180px;
}

.filter-input {
  width: 200px;
}

.filter-count {
  width: 90px;
}

.search-btn {
  margin-left: auto;
  height: 34px;
  padding: 0 18px;
}

.hint {
  margin: 14px 0 0;
  padding-top: 12px;
  border-top: 1px solid var(--app-border);
  font-size: 12px;
  line-height: 1.65;
  color: var(--app-text-muted);
}

.results {
  min-height: 220px;
  margin-top: 20px;
}

.result-summary {
  margin: 0 0 12px;
  color: var(--app-text-muted);
  font-size: 12.5px;
}

.result-summary strong {
  color: var(--app-text);
  font-weight: 600;
}

.result-card {
  margin-bottom: 12px;
  padding: 16px 18px;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-lg);
  background: var(--app-surface);
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.result-card:hover {
  border-color: var(--app-border-strong);
  box-shadow: var(--app-shadow-sm);
}

.result-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.file {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
  color: var(--app-text);
  font-size: 13.5px;
  font-weight: 600;
}

.file > .el-icon {
  flex-shrink: 0;
  color: var(--app-text-muted);
}

.file-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tags {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 6px;
  flex-shrink: 0;
}

.section {
  margin-top: 6px;
  color: var(--app-accent);
  font-size: 12.5px;
}

.content {
  margin-top: 8px;
  color: var(--app-text-secondary);
  font-size: 13.5px;
  line-height: 1.8;
  white-space: pre-wrap;
  word-break: break-word;
}

.duplicates {
  margin-top: 8px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--app-text-muted);
  word-break: break-word;
}

.chunk-id {
  margin-top: 10px;
  font-family: var(--app-font-mono);
  font-size: 11.5px;
  color: var(--app-text-faint);
}

@media (max-width: 760px) {
  .header {
    height: 60px;
    padding: 0 16px;
  }

  .main {
    padding: 16px 12px 32px;
  }

  .query-panel {
    padding: 16px;
  }

  .filters {
    flex-direction: column;
    align-items: stretch;
    gap: 10px;
  }

  .filter-item {
    justify-content: space-between;
  }

  .filter-select,
  .filter-input,
  .filter-count {
    flex: 1;
    width: auto;
    min-width: 0;
  }

  .search-btn {
    width: 100%;
    margin-left: 0;
  }

  .result-head {
    flex-direction: column;
    align-items: stretch;
    gap: 8px;
  }

  .tags {
    justify-content: flex-start;
  }
}

@media (max-width: 520px) {
  .brand-copy span {
    display: none;
  }

  .header {
    gap: 8px;
    padding: 0 12px;
  }

  .header-right {
    gap: 6px;
  }

  .header-button {
    padding: 0 7px;
  }

  .action-label {
    display: none;
  }

  .header-divider {
    display: none;
  }

  .main {
    padding: 12px 10px 28px;
  }

  .result-card {
    padding: 14px;
  }
}
</style>
