/**
 * 前后端共用的数据类型定义
 */

/** 用户角色 */
export type Role = 'admin' | 'user'

/** 用户信息 */
export interface User {
  id: number
  username: string
  nickname: string
  role: Role
  status: number
  created_at: string
}

/** 知识库 */
export interface KnowledgeBase {
  id: number
  name: string
  description: string
  /** 是否允许线上模型处理；false 时切到 OpenAI 兼容服务会禁止外发原文与历史 */
  allow_online?: boolean
  doc_count: number
  created_at: string
}

/** 持久化索引任务状态 */
export type IndexTaskStatus = 'queued' | 'running' | 'succeeded' | 'failed'

/** MySQL 持久化索引任务（T05），Web 用来查看代次、尝试次数和失败原因 */
export interface IndexTaskItem {
  id: number
  doc_id: number
  kb_id: number
  status: IndexTaskStatus
  is_active: boolean
  attempts: number
  max_attempts: number
  remaining_attempts: number
  generation: number
  worker_id: string
  progress: string
  error_msg: string
  queued_at: string | null
  started_at: string | null
  finished_at: string | null
  lease_expires_at: string | null
  heartbeat_at: string | null
}

/** 文档，status：0 排队中，1 已向量化，2 失败，3 处理中 */
export interface DocumentItem {
  id: number
  kb_id: number
  kb_name: string
  file_name: string
  file_type: string
  file_size: number
  chunk_count: number
  status: number
  /** 处理阶段，如“识别图片 3/5”，处理完成后为空 */
  progress: string
  error_msg: string
  active_version_id?: number | null
  index_generation?: number
  /** 最近一条持久化任务；旧数据可能为 null */
  task?: IndexTaskItem | null
  task_id?: number | null
  created_at: string
}

/** 会话 */
export interface ChatSession {
  id: number
  title: string
  created_at: string
  updated_at: string
}

/** 检索分数类型：向量相似度、rerank 重排分数、编号补召回、BM25+RRF 融合分数 */
export type ScoreType = 'vector' | 'rerank' | 'keyword' | 'hybrid'

/** 被精确正文去重合并的另一个来源的归属信息 */
export interface SourceProvenance {
  chunk_id: string
  doc_id: number | null
  file_name: string
  section: string
  version: number | null
  page?: number | string
}

/** 回答引用的知识片段；chunk_id 等字段为 T06 新增，旧聊天记录可以没有 */
export interface Source {
  file_name: string
  content: string
  score?: number | null
  chunk_id?: string
  doc_id?: number | null
  section?: string
  version?: number | null
  score_type?: ScoreType
  /** 页码只在解析器确实提供时存在 */
  page?: number | string
  /** 精确正文去重后被合并的其他稳定片段 ID */
  duplicate_chunk_ids?: string[]
  /** 被合并片段各自的归属信息，用于保留来源追溯 */
  duplicate_sources?: SourceProvenance[]
  /** T07a：该片段确实进入了本轮模型上下文；旧记录没有此字段 */
  in_context?: boolean
  /** T07a：模型在答案中用稳定片段 ID 明确引用了该片段；旧记录没有此字段 */
  cited?: boolean
  /** T07a：答案中的引用序号，从 1 开始；只有 cited=true 时存在 */
  citation_index?: number
}

/** 统一检索接口返回的一条原文 */
export interface SearchResultItem {
  chunk_id: string
  doc_id: number | null
  file_name: string
  section: string
  content: string
  version: number | null
  score: number | null
  score_type: ScoreType
  page?: number | string
  /** 精确正文去重后被合并的其他稳定片段 ID */
  duplicate_chunk_ids?: string[]
  /** 被合并片段各自的归属信息，用于保留来源追溯 */
  duplicate_sources?: SourceProvenance[]
}

/** 统一检索接口响应 */
export interface SearchResponse {
  query: string
  kb_id: number | null
  doc_ids: number[]
  limit: number
  max_limit: number
  rerank_enabled: boolean
  results: SearchResultItem[]
}

/** 消息生成状态（T07c）；旧记录没有该字段，视为 completed */
export type MessageStatus = 'generating' | 'completed' | 'failed' | 'cancelled'

/** 语音消息元数据（T21）；仅语音轮次的消息带有 audio，纯文本消息为 null */
export interface VoiceAudio {
  /** 相对后端 /api 的语音地址；<audio> 不能带 Authorization 头，播放时用登录态拉取 blob */
  url: string
  mime: string
  duration_ms: number
}

/** 聊天消息 */
export interface ChatMessage {
  id?: number
  role: 'user' | 'assistant'
  content: string
  sources: Source[]
  created_at?: string
  /** 前端状态：是否正在生成中 */
  loading?: boolean
  /** T07c：生成状态；旧记录没有该字段 */
  status?: MessageStatus
  /** T07c：失败或取消原因 */
  error_msg?: string
  /** T21：语音消息元数据；无语音时为 null/undefined */
  audio?: VoiceAudio | null
  /** T21：该用户消息由语音录制产生（持久化消息用 audio 判断，临时消息用此标记） */
  voice?: boolean
  /** T21：临时语音消息正在等待后端 ASR 转写 */
  voiceTranscribing?: boolean
  /** T21：临时语音消息转写失败（不提供假重试） */
  voiceFailed?: boolean
}