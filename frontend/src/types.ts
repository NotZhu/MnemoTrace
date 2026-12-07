// 类型与 MnemoTrace 记忆服务器（mnemotrace/server/app.py）保持镜像。需与 API 同步更新。
import type { Category, ProfileSection } from './generated/memory-contract'
export type { Category, ProfileSection } from './generated/memory-contract'

export interface FactMetadata {
  categories: Category[]
}

export interface GraphNode {
  id: string
  name: string
  type: string | null
}

export interface GraphEdge {
  source: string
  target: string
  predicate: string
  live: boolean
  fact_id?: string
  fact_text?: string
  valid_at_h?: string
  invalid_at_h?: string | null
  provenance?: string[]
}

export interface GraphData {
  nodes: GraphNode[]
  edges: GraphEdge[]
}

export interface GraphResponse extends GraphData {
  has_more: boolean
}

export interface ExtractionFailure {
  code: 'llm_not_configured' | 'processing_incomplete' | 'extraction_failed' | 'extraction_invalid_response' | 'extraction_truncated'
  message: string
  stored_raw: boolean
  episode_ids: string[]
}

export interface DialogueMessage {
  message_id: string
  role: 'user' | 'assistant'
  content: string
  event_time?: number | null
}

export interface RememberResult {
  ok: boolean
  status: 'accepted' | 'completed' | 'failed' | 'timed_out'
  stored_raw: boolean
  operation_id: string
  task: OperationResult | null
  source_ids: string[]
  messages: { message_id: string; episode_id: string; sequence: number }[]
  fact_ids?: string[]
}

export interface RecallResult {
  context: string
  context_sections: { kind: string; text: string; space_id: string }[]
  status: "answered" | "evidence_only" | "no_evidence"
  answer_status?: "answered" | "model_not_configured" | "model_failed" | "no_evidence" | "empty"
  tokens_est: number // 精简检索上下文
  full_tokens?: number // 完整历史（full-context 基线）
  answer?: string // agent 基于这份记忆给出的答案（LLM 读取精简上下文）
}

// --- L2 结构化画像（feature ③）---

export interface ProfileEntry {
  text: string
  fact_ids: string[]
  fact_count: number
}

export interface ProfileResult {
  profile: Record<ProfileSection, ProfileEntry[]>
  cache_version: number
  updated_at: number | null
  pending_fact_count: number
  needs_refresh: boolean
  operation_id: string | null
  refresh_state: string | null
  refresh_error: string | null
}

export interface OperationResult {
  operation_id: string
  kind: 'extract' | 'profile'
  state: 'pending' | 'running' | 'retry_wait' | 'failed' | 'completed' | 'cancelled'
  phase: 'queued' | 'generate' | 'embed' | 'commit' | 'done'
  extraction_saved: boolean
  core_committed: boolean
  attempts: number
  next_attempt_at: number | null
  error_code: string | null
}
