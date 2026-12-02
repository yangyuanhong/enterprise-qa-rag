<!-- 文档管理：按知识库筛选、上传（后台自动向量化，列表显示进度）、重建索引、删除 -->
<script setup lang="ts">
import { onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox, type UploadRawFile } from 'element-plus'
import { documentApi, indexTaskApi, knowledgeApi } from '@/api'
import type { DocumentItem, IndexTaskItem, KnowledgeBase } from '@/api/types'

const route = useRoute()
const UPDATE_TYPE = ['txt', 'md', 'pdf', 'docx', 'csv', 'png', 'jpg', 'jpeg']
const ACCEPT = UPDATE_TYPE.map(item=>("."+item)).join(",")


/** 状态展示配置 */
const STATUS_MAP: Record<number, { text: string; type: 'info' | 'success' | 'danger' | 'warning' }> = {
  0: { text: '排队中', type: 'info' },
  1: { text: '已向量化', type: 'success' },
  2: { text: '失败', type: 'danger' },
  3: { text: '处理中', type: 'warning' },
}
/** T05 持久任务状态展示；任务状态是是否轮询/禁用的唯一依据 */
const TASK_STATUS_MAP: Record<string, { text: string; type: 'info' | 'success' | 'danger' | 'warning' }> = {
  queued: { text: '排队中', type: 'info' },
  running: { text: '执行中', type: 'warning' },
  succeeded: { text: '成功', type: 'success' },
  failed: { text: '失败', type: 'danger' },
}
const TASK_UNFINISHED = ['queued', 'running']
const POLL_INTERVAL = 3000

const kbList = ref<KnowledgeBase[]>([])
const loading = ref(false)
const list = ref<DocumentItem[]>([])
const total = ref(0)
const query = reactive({
  page: 1,
  size: 10,
  keyword: '',
  // 从知识库管理页跳转过来时带有 kb_id
  kb_id: route.query.kb_id ? Number(route.query.kb_id) : undefined,
})

let pollTimer: ReturnType<typeof setTimeout> | undefined

/**
 * 加载文档列表。当前页有未处理完的文档时，3 秒后自动再刷新一次，全部完成后停止
 * @param silent 为 true 时不显示表格 loading，轮询刷新时使用，避免表格每 3 秒闪一次
 */
async function loadList(silent = false) {
  clearTimeout(pollTimer)
  if (!silent) loading.value = true
  try {
    const data = await documentApi.list(query)
    list.value = data.list
    total.value = data.total
  } finally {
    loading.value = false
    // 请求失败时也继续轮询，网络恢复后进度能自动更新。
    // 以持久任务为准：init.sql 里 pending 但没有任务的示例文档不应无限轮询。
    if (list.value.some((d) => d.task && TASK_UNFINISHED.includes(d.task.status))) {
      pollTimer = setTimeout(() => loadList(true), POLL_INTERVAL)
    }
  }
}

onBeforeUnmount(() => clearTimeout(pollTimer))

/** 只有存在未完成的持久任务时才禁止重建/删除；无任务的 pending 旧数据可手工重建 */
function isBusy(row: DocumentItem) {
  return Boolean(row.task && TASK_UNFINISHED.includes(row.task.status))
}

/** 搜索时回到第一页 */
function handleSearch() {
  query.page = 1
  loadList()
}

/**
 * 字节数转为易读格式
 * @param size 字节数
 */
function formatSize(size: number) {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

// ---------- 上传弹窗 ----------
const uploadVisible = ref(false)
const uploading = ref(false)
const uploadKbId = ref<number>()
const uploadFile = ref<UploadRawFile>()

/** 打开上传弹窗，默认选中当前筛选的知识库 */
function openUpload() {
  uploadKbId.value = query.kb_id ?? kbList.value[0]?.id
  uploadFile.value = undefined
  uploadVisible.value = true
}

/**
 * 选择文件时校验类型和大小，返回 false 阻止 el-upload 自动上传
 * @param file 选中的文件
 */
function beforeUpload(file: UploadRawFile) {
  const ext = file.name.split('.').pop()?.toLowerCase() ?? ''
  if (!UPDATE_TYPE.includes(ext)) {
    ElMessage.warning(`仅支持 ${UPDATE_TYPE.join('、')} 格式`)
    return false
  }
  if (file.size > 20 * 1024 * 1024) {
    ElMessage.warning('文件不能超过 20MB')
    return false
  }
  uploadFile.value = file
  return false
}

/** 提交上传：后端保存文件后立即返回，解析和向量化在后台执行，进度在列表中查看 */
async function submitUpload() {
  if (!uploadKbId.value) return ElMessage.warning('请选择知识库')
  if (!uploadFile.value) return ElMessage.warning('请选择文件')

  const form = new FormData()
  form.append('file', uploadFile.value)
  form.append('kb_id', String(uploadKbId.value))
  uploading.value = true
  try {
    const res = await documentApi.upload(form)
    ElMessage.success(res.msg)
    uploadVisible.value = false
    loadList()
  } finally {
    uploading.value = false
  }
}

/**
 * 重建索引：加入后台队列后立即返回，列表会自动轮询显示进度
 * @param row 文档
 */
async function reindex(row: DocumentItem) {
  const res = await documentApi.reindex(row.id)
  ElMessage.success(res.msg)
  loadList()
}

/**
 * 删除文档
 * @param row 文档
 */
async function removeDoc(row: DocumentItem) {
  await ElMessageBox.confirm(`确定删除文档「${row.file_name}」吗？对应的向量数据也会删除。`, '提示', {
    type: 'warning',
  })
  await documentApi.remove(row.id)
  ElMessage.success('删除成功')
  loadList()
}

// ---------- 任务详情 / 人工重试（T05） ----------
const taskDialogVisible = ref(false)
const taskLoading = ref(false)
const taskDoc = ref<DocumentItem>()
const taskList = ref<IndexTaskItem[]>([])

/** 打开任务记录弹窗，展示代次、尝试次数、租约和失败原因 */
async function openTaskDialog(row: DocumentItem) {
  taskDoc.value = row
  taskDialogVisible.value = true
  await loadTaskHistory()
}

/** 查询当前文档的任务历史；失败任务可在这里手工重试 */
async function loadTaskHistory() {
  if (!taskDoc.value) return
  taskLoading.value = true
  try {
    const data = await indexTaskApi.list({ page: 1, size: 20, doc_id: taskDoc.value.id })
    taskList.value = data.list
  } finally {
    taskLoading.value = false
  }
}

/** 人工重试任务：后端创建新任务，旧任务记录保留 */
async function retryTask(task: IndexTaskItem) {
  const res = await indexTaskApi.retry(task.id)
  ElMessage.success(res.msg)
  taskDialogVisible.value = false
  loadList()
}

onMounted(async () => {
  kbList.value = await knowledgeApi.list()
  loadList()
})
</script>

<template>
  <div class="page-card">
    <div class="toolbar">
      <div class="toolbar-left">
        <el-select v-model="query.kb_id" placeholder="全部知识库" clearable style="width: 180px" @change="handleSearch">
          <el-option v-for="kb in kbList" :key="kb.id" :label="kb.name" :value="kb.id" />
        </el-select>
        <el-input
          v-model="query.keyword"
          placeholder="搜索文件名"
          prefix-icon="Search"
          clearable
          style="width: 220px"
          @keyup.enter="handleSearch"
          @clear="handleSearch"
        />
        <el-button icon="Search" @click="handleSearch">搜索</el-button>
      </div>
      <el-button type="primary" icon="Upload" @click="openUpload">上传文档</el-button>
    </div>

    <el-table v-loading="loading" :data="list" stripe>
      <el-table-column prop="id" label="ID" width="60" />
      <el-table-column label="文件" min-width="200">
        <template #default="{ row }">
          <div class="file-cell">
            <span class="file-name" :title="row.file_name">{{ row.file_name }}</span>
            <span class="file-meta">
              {{ row.file_type.toUpperCase() }} · {{ formatSize(row.file_size) }} · {{ row.chunk_count }} 片段
            </span>
          </div>
        </template>
      </el-table-column>
      <el-table-column prop="kb_name" label="知识库" width="104" />
      <el-table-column label="任务" width="200">
        <template #default="{ row }">
          <!-- T05：同一文档最多一个未完成任务，这里显示最近任务的代次和尝试次数 -->
          <div v-if="row.task" class="task-cell">
            <el-tag size="small" :type="TASK_STATUS_MAP[row.task.status]?.type">
              {{ TASK_STATUS_MAP[row.task.status]?.text ?? row.task.status }}
            </el-tag>
            <span class="task-meta" :title="row.task.error_msg">
              #{{ row.task.id }} · 尝试 {{ row.task.attempts }}/{{ row.task.max_attempts }}
              · 代次 {{ row.task.generation }}
            </span>
          </div>
          <span v-else class="task-meta">无任务</span>
        </template>
      </el-table-column>
      <el-table-column label="状态" width="210">
        <template #default="{ row }">
          <!-- 标签和进度放在同一行，进度过长时省略显示，鼠标悬停看全文 -->
          <div class="status-cell">
            <el-tooltip :disabled="!row.error_msg" :content="row.error_msg">
              <el-tag :type="STATUS_MAP[row.status]?.type" class="status-tag">
                <el-icon v-if="isBusy(row)" class="is-loading"><Loading /></el-icon>
                {{ STATUS_MAP[row.status]?.text }}
              </el-tag>
            </el-tooltip>
            <span
              v-if="(row.status === 3 || row.task?.status === 'running') && (row.progress || row.task?.progress)"
              class="progress-text"
              :title="row.task?.progress || row.progress"
            >
              {{ row.task?.progress || row.progress }}
            </span>
          </div>
        </template>
      </el-table-column>
      <el-table-column prop="created_at" label="上传时间" width="150" />
      <el-table-column label="操作" width="180">
        <template #default="{ row }">
          <!-- 处理中不能重建或删除：后台任务会和这些操作冲突 -->
          <el-button link type="primary" @click="openTaskDialog(row)">任务</el-button>
          <el-button link type="primary" :disabled="isBusy(row)" @click="reindex(row)">
            重建索引
          </el-button>
          <el-button link type="danger" :disabled="isBusy(row)" @click="removeDoc(row)">
            删除
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <div class="pagination">
      <el-pagination
        v-model:current-page="query.page"
        v-model:page-size="query.size"
        :total="total"
        layout="total, prev, pager, next"
        @current-change="loadList()"
      />
    </div>

    <el-dialog v-model="uploadVisible" title="上传文档" width="500px" :close-on-click-modal="!uploading">
      <el-form label-width="70px">
        <el-form-item label="知识库">
          <el-select v-model="uploadKbId" placeholder="请选择" style="width: 100%">
            <el-option v-for="kb in kbList" :key="kb.id" :label="kb.name" :value="kb.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="文件">
          <el-upload drag :show-file-list="false" :before-upload="beforeUpload" :accept="ACCEPT" style="width: 100%">
            <el-icon :size="40" color="var(--app-text-faint)"><UploadFilled /></el-icon>
            <div v-if="uploadFile" class="upload-name">{{ uploadFile.name }}</div>
            <div v-else>将文件拖到此处，或 <em>点击选择</em></div>
            <template #tip>
              <div class="upload-tip">
                支持 {{ UPDATE_TYPE.join(' / ') }}，单个文件不超过 20MB。上传后在后台解析和向量化，可在列表中查看进度
              </div>
            </template>
          </el-upload>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="uploading" @click="uploadVisible = false">取消</el-button>
        <el-button type="primary" :loading="uploading" @click="submitUpload">
          {{ uploading ? '正在上传…' : '上传' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- T05 任务记录：查看代次/尝试次数/租约/失败原因，并可人工重试 -->
    <el-dialog
      v-model="taskDialogVisible"
      :title="`任务记录 · ${taskDoc?.file_name ?? ''}`"
      width="820px"
    >
      <el-table v-loading="taskLoading" :data="taskList" size="small">
        <el-table-column prop="id" label="任务" width="70" />
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag size="small" :type="TASK_STATUS_MAP[row.status]?.type">
              {{ TASK_STATUS_MAP[row.status]?.text ?? row.status }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="尝试" width="80">
          <template #default="{ row }">{{ row.attempts }}/{{ row.max_attempts }}</template>
        </el-table-column>
        <el-table-column prop="generation" label="代次" width="70" />
        <el-table-column label="进度 / 错误" min-width="230">
          <template #default="{ row }">
            <div>{{ row.progress || '-' }}</div>
            <div v-if="row.error_msg" class="task-error">{{ row.error_msg }}</div>
          </template>
        </el-table-column>
        <el-table-column label="租约 / 心跳" width="190">
          <template #default="{ row }">
            <div>到期 {{ row.lease_expires_at || '-' }}</div>
            <div>心跳 {{ row.heartbeat_at || '-' }}</div>
          </template>
        </el-table-column>
        <el-table-column label="时间" width="190">
          <template #default="{ row }">
            <div>入队 {{ row.queued_at || '-' }}</div>
            <div>结束 {{ row.finished_at || '-' }}</div>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="80">
          <template #default="{ row }">
            <el-button
              v-if="row.status === 'failed'"
              link
              type="primary"
              @click="retryTask(row)"
            >
              重试
            </el-button>
          </template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button @click="taskDialogVisible = false">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.file-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.file-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--app-text);
  font-weight: 500;
}

.file-meta {
  color: var(--app-text-muted);
  font-size: 12px;
  line-height: 1.5;
}

.upload-name {
  color: var(--app-accent);
  word-break: break-all;
}

.upload-tip {
  font-size: 12px;
  line-height: 1.6;
  color: var(--app-text-muted);
}

.status-cell {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.status-tag {
  flex-shrink: 0;
}

/* 标签内的转圈图标和文字之间留点间距 */
.status-tag :deep(.el-icon) {
  margin-right: 4px;
}

.progress-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  font-size: 12px;
  color: var(--app-text-muted);
}

.task-cell {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  min-width: 0;
}

.task-meta {
  font-size: 12px;
  color: var(--app-text-muted);
}

.task-error {
  margin-top: 2px;
  font-size: 12px;
  color: var(--app-danger);
  word-break: break-all;
}
</style>
