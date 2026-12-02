<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { request } from '@/api/request'
import HermesModelSettings from './HermesModelSettings.vue'

interface Settings {
  provider: 'ollama' | 'openai'
  base_url: string
  model: string
  has_api_key: boolean
  local_model: string
}

type Preset = 'deepseek' | 'custom'

const DEEPSEEK_URL = 'https://api.deepseek.com/v1'
const DEEPSEEK_MODELS = ['deepseek-flash', 'deepseek-v4-pro']

const path = '/model-settings'
const activeTab = ref('web')
const settings = ref<Settings>({
  provider: 'ollama', base_url: '', model: '', has_api_key: false, local_model: '',
})
const loaded = ref(false)
const savedUrl = ref('')
const apiKey = ref('')
const busy = ref(false)
const tested = ref(false)
const preset = ref<Preset>('custom')

/** 后端保存 URL 时会去掉末尾斜杠，前端比较时保持一致。 */
function normalizeUrl(value: string) {
  return value.trim().replace(/\/+$/, '')
}

const currentUrl = computed(() => normalizeUrl(settings.value.base_url))
/** 只有 API 地址与已保存地址一致时，后端才会复用已保存的 Key。 */
const isSavedEndpoint = computed(() => currentUrl.value !== '' && currentUrl.value === savedUrl.value)

function detectPreset(value: Settings) {
  const isDeepSeek = normalizeUrl(value.base_url) === DEEPSEEK_URL
    && DEEPSEEK_MODELS.some((model) => model === value.model)
  preset.value = isDeepSeek ? 'deepseek' : 'custom'
}

function apply(value: Settings) {
  settings.value = value
  savedUrl.value = normalizeUrl(value.base_url)
  apiKey.value = ''
  detectPreset(value)
  loaded.value = true
}

async function load() {
  try {
    apply(await request<Settings>({ url: path }))
  } catch {
    // The shared request handler displays the error.
  }
}

function choosePreset(value: string | number | boolean) {
  const next: Preset = value === 'deepseek' ? 'deepseek' : 'custom'
  if (next === preset.value) return
  preset.value = next
  if (next === 'deepseek') {
    // 只改表单默认值，不发请求、不保存，也不切换当前线上模型。
    settings.value.base_url = DEEPSEEK_URL
    settings.value.model = 'deepseek-flash'
  }
  tested.value = false
}

// 地址一旦变化，输入框中属于旧地址的 Key 立即清空，绝不随新地址提交。
watch(currentUrl, (value, previous) => {
  if (value !== previous) {
    apiKey.value = ''
    tested.value = false
  }
})

async function submit(test: boolean) {
  if (!settings.value) return
  busy.value = true
  tested.value = false
  const { provider, base_url, model } = settings.value
  // Ollama saves only need the provider; never send a hidden OpenAI key or
  // stale endpoint fields with a local-provider save.
  const data = provider === 'openai'
    ? { provider, base_url, model, api_key: apiKey.value }
    : { provider }
  try {
    if (test) {
      await request({ url: path + '/test', method: 'POST', data })
      tested.value = true
    } else {
      apply(await request<Settings>({ url: path, method: 'PUT', data }))
      ElMessage.success('已保存，新发起的问答将使用此设置')
    }
  } catch {
    // The shared request handler displays the error.
  } finally {
    busy.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="page-card model-page">
    <el-tabs v-model="activeTab" class="model-tabs">
      <el-tab-pane label="Web 问答模型" name="web">
        <div class="tab-panel">
          <p class="panel-lead">配置 Web 问答使用的模型；保存后对之后发起的问答请求生效。</p>

          <el-form v-if="loaded" class="model-form" label-position="top" :disabled="busy"
            @submit.prevent="submit(false)" @input="tested = false">
            <el-form-item label="问答服务">
              <el-radio-group v-model="settings.provider" @change="tested = false">
                <el-radio-button value="ollama">本地 Ollama</el-radio-button>
                <el-radio-button value="openai">OpenAI 兼容 API</el-radio-button>
              </el-radio-group>
            </el-form-item>

            <template v-if="settings.provider === 'openai'">
              <el-form-item label="服务商预设">
                <el-radio-group :model-value="preset" @change="choosePreset">
                  <el-radio-button value="custom">自定义</el-radio-button>
                  <el-radio-button value="deepseek">DeepSeek 官方</el-radio-button>
                </el-radio-group>
              </el-form-item>

              <el-alert class="inline-alert" type="info" :closable="false"
                title="线上问答会将当前问题和检索到的原文发送给此服务。" />

              <el-form-item label="API Base URL">
                <el-input v-model="settings.base_url" :readonly="preset === 'deepseek'"
                  placeholder="https://api.example.com/v1" maxlength="512" />
              </el-form-item>

              <el-form-item label="模型名称">
                <el-select v-if="preset === 'deepseek'" v-model="settings.model" placeholder="选择 DeepSeek 模型"
                  @change="tested = false">
                  <el-option label="deepseek-flash" value="deepseek-flash" />
                  <el-option label="deepseek-v4-pro" value="deepseek-v4-pro" />
                </el-select>
                <el-input v-else v-model="settings.model" placeholder="填写服务商提供的模型 ID" maxlength="256" />
              </el-form-item>

              <el-form-item label="API Key">
                <el-input v-model="apiKey" type="password" autocomplete="new-password" maxlength="4096"
                  :placeholder="settings.has_api_key && isSavedEndpoint ? '已设置，留空保留' : '输入服务商提供的 API Key'" />
                <p v-if="settings.has_api_key && !isSavedEndpoint && !apiKey" class="hint">
                  已更换 API 地址：旧地址的 Key 不会被发送，请重新输入。
                </p>
              </el-form-item>
            </template>

            <p v-else class="local-model">
              本地问答模型 <strong>{{ settings.local_model }}</strong>
            </p>

            <p class="hint form-note">测试连接只校验当前表单，不会保存或切换线上模型；保存后新请求才会使用新设置。</p>
            <div class="form-actions">
              <el-button v-if="settings.provider === 'openai'" @click="submit(true)">测试连接</el-button>
              <el-button type="primary" native-type="submit" :loading="busy">保存设置</el-button>
            </div>
            <p v-if="tested" class="form-result" role="status">连接及工具调用测试通过。</p>
          </el-form>

          <div v-else class="load-state">
            <el-button @click="load">加载设置</el-button>
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="Hermes（微信）" name="hermes" lazy>
        <div class="tab-panel">
          <HermesModelSettings />
        </div>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<style scoped>
/* 与表格页共用管理后台栅格，不再在 page-shell 内二次居中限宽。 */
.model-page {
  width: 100%;
  margin: 0;
}

.model-tabs :deep(.el-tabs__header) {
  margin-bottom: 22px;
}

.model-tabs :deep(.el-tabs__item) {
  height: 40px;
  font-weight: 500;
}

.model-tabs :deep(.el-tabs__content) {
  overflow: visible;
}

.panel-lead {
  margin: 0 0 22px;
  color: #606266;
  font-size: 13px;
  line-height: 1.6;
}

.model-form {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  column-gap: clamp(24px, 2vw, 40px);
  align-items: start;
}

.model-form > :deep(.el-form-item) {
  min-width: 0;
  margin-bottom: 18px;
}

.model-form :deep(.el-select) {
  width: 100%;
}

.inline-alert,
.local-model,
.form-actions,
.form-result {
  grid-column: 1 / -1;
}

.inline-alert {
  margin: 0 0 18px;
}

.hint {
  margin: 6px 0 0;
  color: #909399;
  font-size: 12px;
  line-height: 1.5;
}

.form-note {
  align-self: end;
  margin: 0 0 18px;
  padding-bottom: 1px;
}

.local-model + .form-note {
  grid-column: 1 / -1;
}

.local-model {
  margin: 4px 0 18px;
  padding: 12px 14px;
  color: #606266;
  font-size: 13px;
  line-height: 1.6;
  background: #f5f7fa;
  border-radius: 6px;
}

.local-model strong {
  color: #303133;
  font-weight: 600;
}

.form-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  padding-top: 2px;
}

.form-actions :deep(.el-button + .el-button) {
  margin-left: 0;
}

.form-result {
  margin: 14px 0 0;
  color: #67c23a;
  font-size: 13px;
  line-height: 1.5;
}

.load-state {
  padding: 20px 0;
}

@media (max-width: 720px) {
  .model-tabs :deep(.el-tabs__header) {
    margin-bottom: 16px;
  }

  .panel-lead {
    margin-bottom: 16px;
  }

  .model-form {
    grid-template-columns: minmax(0, 1fr);
  }

  .form-note {
    align-self: start;
  }

  .form-actions {
    flex-direction: column-reverse;
    align-items: stretch;
  }

  .form-actions :deep(.el-button) {
    width: 100%;
  }
}
</style>
