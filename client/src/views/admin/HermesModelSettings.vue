<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { request } from '@/api/request'

interface GatewayStatus {
  state: 'running' | 'stopped' | 'unknown'
  runtime_state: string
  running: boolean | null
  connected: boolean | null
  weixin_state: string
  profile_served: boolean
  served_profiles: string[]
  updated_at: string
  reason: string
}

interface HermesStatus {
  profile: string
  provider: string
  models: string[]
  preferred_model: string
  saved_model: string
  saved_model_supported: boolean
  has_api_key: boolean
  endpoint: string
  endpoint_trusted: boolean
  endpoint_error: string
  gateway: GatewayStatus
  current_model: string | null
  current_model_verified: boolean
  current_model_status: 'verified' | 'unknown'
  config_saved_at: string
  changed?: boolean
}

interface ReloadResult {
  ok: boolean
  returncode: number | null
  timed_out: boolean
  restarted: boolean
  waited_seconds: number
  notifications_suppressed: boolean
  notifications_changed: boolean
  message: string
  gateway: GatewayStatus
}

interface ReloadResponse extends HermesStatus {
  reload: ReloadResult
}

const path = '/model-settings/hermes'
const status = ref<HermesStatus | null>(null)
const selected = ref('')
const loaded = ref(false)
const busy = ref<'' | 'load' | 'save' | 'test' | 'reload'>('')
const testMessage = ref('')
const reloadResult = ref<ReloadResult | null>(null)

// A connection result is tied to the model that was tested; switching the
// selection makes the old result stale.
watch(selected, () => {
  testMessage.value = ''
})

const dirty = computed(() => Boolean(status.value) && selected.value !== status.value?.saved_model)
const gatewayText = computed(() => {
  const gateway = status.value?.gateway
  if (!gateway || gateway.state === 'unknown') return '网关状态未知'
  if (gateway.state === 'stopped') return '网关未运行'
  if (!gateway.profile_served) return '网关运行中，微信在线 profile 未加载'
  return gateway.connected ? '网关运行中，微信已连接' : '网关运行中，微信未连接'
})
const gatewayTagType = computed(() => {
  const gateway = status.value?.gateway
  if (!gateway || gateway.state === 'unknown') return 'info'
  if (gateway.state === 'stopped') return 'danger'
  return gateway.connected ? 'success' : 'warning'
})

function modelLabel(model: string) {
  if (model === 'deepseek-v4-pro') return 'deepseek-v4-pro（优先推荐）'
  if (model === 'deepseek-flash') return 'deepseek-flash（较快）'
  return model
}

function formatTime(value: string) {
  if (!value) return '未知'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString()
}

function apply(data: HermesStatus) {
  status.value = data
  if (!data.models.includes(selected.value)) {
    selected.value = data.saved_model_supported ? data.saved_model : data.preferred_model
  }
  loaded.value = true
}

async function load() {
  busy.value = 'load'
  // A refresh replaces the displayed status; do not keep a previous model test
  // or gateway-reload result that may contradict the fresh status.
  testMessage.value = ''
  reloadResult.value = null
  try {
    apply(await request<HermesStatus>({ url: path }))
  } catch {
    // The shared request handler displays the error.
  } finally {
    busy.value = ''
  }
}

async function save() {
  busy.value = 'save'
  testMessage.value = ''
  reloadResult.value = null
  try {
    const data = await request<HermesStatus>({
      url: path,
      method: 'PUT',
      data: { model: selected.value },
    })
    apply(data)
    ElMessage.success(data.changed === false
      ? '模型未变化，无需保存'
      : '已保存到微信在线 profile；网关尚未重载')
  } catch {
    // The shared request handler displays the error.
  } finally {
    busy.value = ''
  }
}

async function testConnection() {
  busy.value = 'test'
  testMessage.value = ''
  try {
    const data = await request<{ model: string; endpoint: string; latency_ms: number }>({
      url: path + '/test',
      method: 'POST',
      data: { model: selected.value },
    })
    testMessage.value = `${data.model} 连接正常（${data.latency_ms} ms，合成测试，未发送知识库内容）`
  } catch {
    // The shared request handler displays the error.
  } finally {
    busy.value = ''
  }
}

async function reloadGateway() {
  try {
    await ElMessageBox.confirm(
      '重载会重启 Hermes 网关，微信可能短暂中断，并应用已保存的模型。未保存的修改不会被重载。',
      '重载网关',
      { type: 'warning', confirmButtonText: '重载', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  busy.value = 'reload'
  reloadResult.value = null
  testMessage.value = ''
  try {
    const data = await request<ReloadResponse>({
      url: path + '/reload',
      method: 'POST',
      data: {},
      timeout: 180000,
    })
    apply(data)
    // Reload applies the saved value only; drop any unsaved selection so the
    // form matches what the gateway actually loaded.
    selected.value = data.saved_model_supported ? data.saved_model : data.preferred_model
    const reload = data.reload
    reloadResult.value = reload
    // ``ok`` only means the gateway reports a connection; a new gateway start
    // is what proves this reload actually loaded the saved model.
    if (reload.ok && reload.restarted) {
      ElMessage.success(reload.message)
    } else {
      ElMessage.warning(reload.message)
    }
  } catch {
    // The shared request handler displays the error.
  } finally {
    busy.value = ''
  }
}

onMounted(load)
</script>

<template>
  <div class="hermes-settings">
    <p class="panel-lead">
      只修改隔离的 wechat-online profile，不改变 Web 模型、知识库 MCP 或本地检索；保存不会重启网关，重载需要单独操作。
    </p>

    <div v-if="!loaded" class="load-state">
      <el-button :loading="busy === 'load'" @click="load">加载 Hermes 配置</el-button>
    </div>

    <template v-else-if="status">
      <el-form class="hermes-form" label-position="top" @submit.prevent="save">
        <el-form-item label="在线模型">
          <el-select v-model="selected" :disabled="!!busy" placeholder="选择 DeepSeek 模型">
            <el-option
              v-for="model in status.models"
              :key="model"
              :label="modelLabel(model)"
              :value="model"
            />
          </el-select>
          <p class="hint">
            允许 deepseek-flash / deepseek-v4-pro；新配置优先推荐 deepseek-v4-pro，页面不会自动切换。
          </p>
        </el-form-item>

        <section class="status-panel" aria-labelledby="hermes-status-title">
          <div class="section-head">
            <h3 id="hermes-status-title">当前状态</h3>
            <span class="section-meta">Profile: {{ status.profile ?? 'wechat-online' }}</span>
          </div>

          <dl class="status-grid">
            <div class="status-row">
              <dt class="status-label">已保存（profile 配置）</dt>
              <dd class="status-value">
                <el-tag effect="plain" :type="status.saved_model_supported ? 'success' : 'danger'">
                  {{ status.saved_model || '未配置' }}
                </el-tag>
                <span v-if="!status.saved_model_supported" class="hint danger">
                  当前保存值不在允许列表内，请选择受支持的模型后保存。
                </span>
              </dd>
            </div>

            <div class="status-row">
              <dt class="status-label">当前运行模型</dt>
              <dd class="status-value">
                <el-tag v-if="status.current_model_verified" effect="plain" type="success">
                  {{ status.current_model }}
                </el-tag>
                <el-tag v-else effect="plain" type="info">未知</el-tag>
                <span class="hint">
                  {{ status.current_model_verified
                    ? '已按网关启动时间核对；最近一次保存之后未再重载时不会这样显示。'
                    : '保存后需重载网关；无法确认运行中的模型时显示未知，不把保存值当作当前值。' }}
                </span>
              </dd>
            </div>

            <div class="status-row">
              <dt class="status-label">网关</dt>
              <dd class="status-value">
                <el-tag effect="plain" :type="gatewayTagType">{{ gatewayText }}</el-tag>
                <span class="hint">
                  微信：{{ status.gateway.weixin_state || '未知' }}；
                  profile 路由：{{ status.gateway.profile_served ? '已加载' : '未确认' }}；
                  状态时间：{{ formatTime(status.gateway.updated_at) }}
                </span>
              </dd>
            </div>

            <div class="status-row">
              <dt class="status-label">Provider</dt>
              <dd class="status-value">
                <el-tag effect="plain" :type="status.provider === 'deepseek' ? 'success' : 'danger'">
                  {{ status.provider || '未知' }}
                </el-tag>
                <span v-if="status.provider !== 'deepseek'" class="hint danger">
                  在线 profile 未使用 DeepSeek provider；连接测试会被拒绝。
                </span>
              </dd>
            </div>

            <div class="status-row">
              <dt class="status-label">DeepSeek 端点</dt>
              <dd class="status-value">
                <el-tag effect="plain" :type="status.endpoint_trusted ? 'success' : 'danger'">
                  {{ status.endpoint || '未配置' }}
                </el-tag>
                <span v-if="!status.endpoint_trusted" class="hint danger">
                  {{ status.endpoint_error }}
                </span>
              </dd>
            </div>

            <div class="status-row">
              <dt class="status-label">API Key</dt>
              <dd class="status-value">
                <el-tag effect="plain" :type="status.has_api_key ? 'success' : 'warning'">
                  {{ status.has_api_key ? '已配置（页面不读取）' : '未配置' }}
                </el-tag>
                <span class="hint">Key 只保存在 Hermes profile 的 .env，API 和日志都不会返回 Key。</span>
              </dd>
            </div>

            <div class="status-row">
              <dt class="status-label">配置保存时间</dt>
              <dd class="status-value">
                <span class="status-text">{{ formatTime(status.config_saved_at) }}</span>
              </dd>
            </div>
          </dl>
        </section>

        <div class="actions">
          <el-button text type="primary" :loading="busy === 'load'" :disabled="!!busy" @click="load">
            刷新状态
          </el-button>
          <div class="actions-main">
            <el-button :loading="busy === 'test'"
              :disabled="!!busy || status.provider !== 'deepseek'" @click="testConnection">
              测试连接
            </el-button>
            <el-button type="primary" :loading="busy === 'save'" :disabled="!dirty || !!busy" @click="save">
              保存模型
            </el-button>
          </div>
        </div>

        <p v-if="testMessage" class="result" role="status">{{ testMessage }}</p>
        <el-alert
          v-if="reloadResult"
          class="notice"
          :type="reloadResult.ok && reloadResult.restarted ? 'success' : 'warning'"
          :title="reloadResult.message"
          :description="`重载耗时 ${reloadResult.waited_seconds} 秒；重启通知已抑制；实际微信连接以网关状态为准。`"
          :closable="false"
        />

        <section class="gateway-panel">
          <div class="gateway-copy">
            <h4>网关重载</h4>
            <p class="hint">重载会短暂中断微信连接，并应用已保存的模型；未保存的修改不会被应用。</p>
          </div>
          <el-button type="warning" plain :loading="busy === 'reload'"
            :disabled="!!busy || !status.saved_model_supported" @click="reloadGateway">
            重载网关
          </el-button>
        </section>
      </el-form>
    </template>
  </div>
</template>

<style scoped>
.panel-lead {
  margin: 0 0 22px;
  color: #606266;
  font-size: 13px;
  line-height: 1.6;
}

/* 与 Web 表单共用后台栅格：模型选择在左，状态与操作分组在右。 */
.hermes-form {
  display: grid;
  grid-template-columns: minmax(0, 0.9fr) minmax(0, 1.5fr);
  column-gap: clamp(24px, 2vw, 40px);
  align-items: start;
}

.hermes-form > :deep(.el-form-item) {
  grid-column: 1;
  grid-row: 1;
  min-width: 0;
  margin-bottom: 18px;
}

.hermes-form > .status-panel {
  grid-column: 2;
  grid-row: 1 / span 3;
  margin-top: 0;
}

.hermes-form > .actions {
  grid-column: 1;
  grid-row: 2;
}

.hermes-form > .result {
  grid-column: 1;
  grid-row: 3;
}

.hermes-form > .notice {
  grid-column: 1 / -1;
  grid-row: 4;
}

.hermes-form > .gateway-panel {
  grid-column: 1 / -1;
  grid-row: 5;
}

.hermes-form :deep(.el-select) {
  width: 100%;
}

.hint {
  margin: 6px 0 0;
  color: #909399;
  font-size: 12px;
  line-height: 1.5;
}

.hint.danger {
  color: var(--el-color-danger);
}

.status-panel {
  margin: 4px 0 24px;
  padding: 18px 20px;
  background: #fafafa;
  border: 1px solid #ebeef5;
  border-radius: 8px;
}

.section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.section-head h3 {
  margin: 0;
  color: #303133;
  font-size: 14px;
  font-weight: 600;
}

.section-meta {
  color: #909399;
  font-size: 12px;
  white-space: nowrap;
}

.status-grid {
  margin: 0;
}

.status-row {
  display: grid;
  grid-template-columns: minmax(140px, 180px) minmax(0, 1fr);
  gap: 4px 20px;
  padding: 10px 0;
  border-top: 1px solid #ebeef5;
}

.status-row:first-child {
  padding-top: 0;
  border-top: 0;
}

.status-row:last-child {
  padding-bottom: 0;
}

.status-label {
  margin: 0;
  color: #606266;
  font-size: 13px;
  line-height: 1.6;
}

.status-value {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  gap: 8px;
  min-width: 0;
  margin: 0;
}

.status-value .hint {
  flex-basis: 100%;
  margin: 0;
}

.status-value :deep(.el-tag) {
  max-width: 100%;
  height: auto;
  padding: 2px 8px;
  line-height: 1.4;
  white-space: normal;
}

.status-text {
  color: #303133;
  font-size: 13px;
  line-height: 1.6;
}

.actions {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.actions-main {
  display: flex;
  gap: 10px;
  margin-left: auto;
}

.actions :deep(.el-button + .el-button) {
  margin-left: 0;
}

.result {
  margin: 14px 0 0;
  color: #67c23a;
  font-size: 13px;
  line-height: 1.5;
}

.notice {
  margin-top: 16px;
}

.gateway-panel {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-top: 24px;
  padding: 14px 16px;
  background: var(--el-color-warning-light-9);
  border: 1px solid var(--el-color-warning-light-5);
  border-radius: 8px;
}

.gateway-copy h4 {
  margin: 0 0 4px;
  color: #303133;
  font-size: 13px;
  font-weight: 600;
}

.gateway-copy .hint {
  margin: 0;
  color: var(--el-color-warning-dark-2);
}

.load-state {
  padding: 20px 0;
}

@media (max-width: 1080px) {
  .hermes-form {
    grid-template-columns: minmax(0, 1fr);
  }

  .hermes-form > .status-panel,
  .hermes-form > .actions,
  .hermes-form > .result,
  .hermes-form > .notice,
  .hermes-form > .gateway-panel {
    grid-column: 1;
    grid-row: auto;
  }

  .hermes-form > .status-panel {
    margin-top: 4px;
  }
}

@media (max-width: 720px) {
  .panel-lead {
    margin-bottom: 16px;
  }

  .section-head {
    flex-direction: column;
    align-items: flex-start;
    gap: 4px;
  }

  .section-meta {
    white-space: normal;
  }

  .status-panel {
    padding: 14px;
  }

  .status-row {
    grid-template-columns: 1fr;
    gap: 4px;
  }

  .status-label {
    font-size: 12px;
  }

  .actions {
    flex-direction: column-reverse;
    align-items: stretch;
  }

  .actions-main {
    flex-direction: column-reverse;
    margin-left: 0;
  }

  .actions :deep(.el-button),
  .gateway-panel :deep(.el-button) {
    width: 100%;
  }

  .gateway-panel {
    flex-direction: column;
    align-items: stretch;
  }
}
</style>
