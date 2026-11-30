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
        <el-icon :size="22"><Search /></el-icon>
        <span>原文检索</span>
      </div>
      <div class="header-right">
        <router-link to="/chat">
          <el-button plain icon="ChatDotRound">返回问答</el-button>
        </router-link>
        <UserMenu />
      </div>
    </header>

    <main class="main">
      <section class="query-panel">
        <el-input
          v-model="query"
          type="textarea"
          :autosize="{ minRows: 2, maxRows: 5 }"
          resize="none"
          maxlength="1000"
          placeholder="输入问题或关键词，例如：EQ-204 的负责人是谁？"
          aria-label="检索问题"
          @keydown="onKeydown"
        />
        <div class="filters">
          <div class="filter-item">
            <span>知识库</span>
            <el-select v-model="kbId" placeholder="全部知识库" clearable style="width: 180px">
              <el-option v-for="kb in kbList" :key="kb.id" :label="kb.name" :value="kb.id" />
            </el-select>
          </div>
          <div class="filter-item">
            <span>文档 ID</span>
            <el-input
              v-model="docIdsText"
              placeholder="可选，多个用逗号分隔"
              clearable
              style="width: 190px"
            />
          </div>
          <div class="filter-item">
            <span>返回数量</span>
            <el-select v-model="limit" style="width: 90px">
              <el-option v-for="n in [2, 3, 4, 5, 10, 20]" :key="n" :label="String(n)" :value="n" />
            </el-select>
          </div>
          <el-button type="primary" icon="Search" :loading="loading" @click="runSearch">检索</el-button>
        </div>
        <p class="hint">
          分数表示检索排序方式（向量相似度 / 重排分数 / 编号补召回），不代表答案可信度；页码只在解析器提供时显示。
        </p>
      </section>

      <section v-loading="loading" class="results">
        <div v-if="results.length" class="result-summary">
          共 {{ results.length }} 条原文，当前为{{ rerankEnabled ? ' rerank 重排' : '向量召回 + 编号补召回' }}结果。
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
    </main>
  </div>
</template>

<style scoped>
.search-page {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: #f5f7fa;
}

.header {
  height: 60px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 24px;
  background: #fff;
  border-bottom: 1px solid #ebeef5;
  flex-shrink: 0;
}

.brand {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 16px;
  font-weight: 600;
  color: #409eff;
}

.header-right {
  display: flex;
  align-items: center;
  gap: 20px;
}

.main {
  flex: 1;
  overflow-y: auto;
  padding: 20px 8%;
}

.query-panel {
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 8px;
  padding: 16px;
}

.filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 16px;
  margin-top: 12px;
}

.filter-item {
  display: flex;
  align-items: center;
  gap: 8px;
  color: #606266;
  font-size: 14px;
}

.hint {
  margin: 12px 0 0;
  font-size: 12px;
  color: #909399;
}

.results {
  min-height: 200px;
}

.result-summary {
  margin: 16px 0 8px;
  color: #909399;
  font-size: 13px;
}

.result-card {
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 8px;
  padding: 14px 16px;
  margin-bottom: 12px;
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
  gap: 6px;
  min-width: 0;
  font-weight: 600;
  color: #303133;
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
  color: #409eff;
  font-size: 13px;
}

.content {
  margin-top: 8px;
  line-height: 1.7;
  color: #303133;
  white-space: pre-wrap;
  word-break: break-word;
}

.duplicates {
  margin-top: 8px;
  font-size: 12px;
  color: #909399;
  word-break: break-word;
}

.chunk-id {
  margin-top: 8px;
  font-size: 12px;
  color: #c0c4cc;
  font-family: Consolas, monospace;
}
</style>
