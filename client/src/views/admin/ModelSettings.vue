<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { request } from '@/api/request'

interface Settings {
  provider: 'ollama' | 'openai'
  base_url: string
  model: string
  has_api_key: boolean
  local_model: string
}

const path = '/model-settings'
const settings = ref<Settings>({
  provider: 'ollama', base_url: '', model: '', has_api_key: false, local_model: '',
})
const loaded = ref(false)
const savedUrl = ref('')
const apiKey = ref('')
const busy = ref(false)
const tested = ref(false)

function apply(value: Settings) {
  settings.value = value
  savedUrl.value = value.base_url
  apiKey.value = ''
  loaded.value = true
}

async function load() {
  try {
    apply(await request<Settings>({ url: path }))
  } catch {
    // The shared request handler displays the error.
  }
}

async function submit(test: boolean) {
  if (!settings.value) return
  busy.value = true
  tested.value = false
  const { provider, base_url, model } = settings.value
  const data = { provider, base_url, model, api_key: apiKey.value }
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
  <el-card class="model-settings">
    <el-form v-if="loaded" label-position="top" :disabled="busy" @submit.prevent="submit(false)"
      @input="tested = false">
      <el-form-item label="问答服务">
        <el-radio-group v-model="settings.provider" @change="tested = false">
          <el-radio-button value="ollama">本地 Ollama</el-radio-button>
          <el-radio-button value="openai">OpenAI 兼容 API</el-radio-button>
        </el-radio-group>
      </el-form-item>
      <template v-if="settings.provider === 'openai'">
        <el-alert class="notice" type="info" :closable="false"
          title="线上问答会将当前问题和检索到的原文发送给此服务。" />
        <el-form-item label="API Base URL">
          <el-input v-model="settings.base_url" placeholder="https://api.example.com/v1" maxlength="512" />
        </el-form-item>
        <el-form-item label="模型名称">
          <el-input v-model="settings.model" placeholder="填写服务商提供的模型 ID" maxlength="256" />
        </el-form-item>
        <el-form-item label="API Key">
          <el-input v-model="apiKey" type="password" autocomplete="new-password" maxlength="4096"
            :placeholder="settings.has_api_key && settings.base_url === savedUrl ? '已设置，留空保留' : '输入服务商提供的 API Key'" />
        </el-form-item>
      </template>
      <p v-else>本地问答模型 {{ settings.local_model }}</p>
      <el-button v-if="settings.provider === 'openai'" @click="submit(true)">测试连接</el-button>
      <el-button type="primary" native-type="submit" :loading="busy">保存设置</el-button>
      <p v-if="tested" role="status">连接及工具调用测试通过。</p>
    </el-form>
    <el-button v-else @click="load">加载设置</el-button>
  </el-card>
</template>

<style scoped>
.model-settings { max-width: 640px; }
.notice { margin-bottom: 20px; }
</style>
