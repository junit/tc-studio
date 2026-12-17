import type { ResolvedCommand } from '@/lib/slash-commands'
import type { AgentQuestionData } from '@/lib/agent-questions'
import type { OrchestrationEvent } from '@/components/agent/AgentTopologyViewer'
import type { ApprovalData } from './ConsentGateCard'

export interface AttachmentData {
  id: string
  name: string
  saved_name?: string
  size: number
  size_formatted?: string
  type: string
  category?: string
  path: string
  url?: string
  data_url?: string
  summary?: string
  preview?: string
  meta?: Record<string, unknown>
}

export interface MessageMetrics {
  elapsed_seconds?: number
  input_tokens?: number
  output_tokens?: number
  total_tokens?: number
  code_executions?: number
  model?: string
  context_usage?: {
    prompt_tokens?: number
    context_window?: number
    ratio?: number
  }
}

export interface ChatMetadata {
  command?: ResolvedCommand
  persisted_message_id?: string
  orchestrations?: OrchestrationEvent[]
  metrics?: MessageMetrics
  [key: string]: unknown
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant' | 'system'
  content: string
  attachments?: AttachmentData[]
  thought?: string
  codeBlocks?: Array<{
    step: number
    code: string
    status?: 'running' | 'success' | 'error'
  }>
  executionLogs?: Array<{
    step: number
    output: string
    status?: 'running' | 'success' | 'error'
    kind?: string
  }>
  pendingApproval?: ApprovalData
  questionCards?: AgentQuestionData[]
  toolCalls?: Array<{ step: number; output: string }>
  orchestrations?: any[]
  metadata?: ChatMetadata
  isStreaming?: boolean
  streamStatus?:
    | 'thinking'
    | 'coding'
    | 'executing'
    | 'answering'
    | 'done'
    | 'error'
    | 'waiting_approval'
    | 'waiting_input'
  currentStep?: number
  startTime?: number
  elapsedSeconds?: number
  timestamp?: string
}

export interface ActiveRunSummary {
  run_id: string
  bot_id: string
  status: 'running' | 'done' | 'error' | 'stopped'
  stream_status?: ChatMessage['streamStatus']
  start_time?: number
  elapsed_seconds?: number
  current_step?: number
  user_message?: string
  pending_approval?: ApprovalData
  pending_question?: AgentQuestionData
}
