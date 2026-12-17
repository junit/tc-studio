export interface LearnedGuideline {
  id: string
  instruction: string
  reason?: string
  created_at: string
}

export interface ScriptSkillItem {
  name: string
  description: string
  code: string
  input_schema?: Record<string, any>
  schema_format: 'description-map' | 'json-schema-2020-12'
  revision: number
  integrity_status?: string
  validation_status?: string
  created_at: string
}

export interface MemoryItem {
  key: string
  content: string
  created_at: string
  updated_at: string
}

export interface BotFileItem {
  name: string
  original_name: string
  size: number
  size_formatted: string
  category: string
  type: string
  url: string
  created_at: string
  is_referenced: boolean
}

export interface KnowledgeDoc {
  id: string
  name: string
  stored_name: string
  file_type: string
  size: number
  size_formatted: string
  chunks_count: number
  enabled: boolean
  index_status?: 'indexing' | 'ready' | 'failed'
  error_message?: string
  tags: string[]
  created_at: string
  preview?: string
}

export interface LLMConfigData {
  provider: string
  model_name: string
  base_url: string
  api_key_masked?: string
  has_api_key?: boolean
  temperature: number
  max_steps?: number
  context_budget?: number
  max_context_turns?: number
  summary_model_name?: string
  topic_idle_timeout_minutes?: number
}

export interface RuntimeVisibleService {
  id: string
  name: string
  short_name?: string
  protocol?: string
  api_count: number
}

export interface RuntimeProfileData {
  mode: 'lightweight' | 'scoped' | 'full'
  service_scope: string
  uses_sandbox: boolean
  cloud_enabled: boolean
  delegation_enabled: boolean
  script_skills_enabled: boolean
  visible_services: RuntimeVisibleService[]
  visible_apis_count: number
}

export interface BotSummary {
  id: string
  name: string
  avatar: string
  description: string
  base_prompt: string
  is_builtin?: boolean
  is_default?: boolean
  readonly_definition?: boolean
  can_create_bots?: boolean
  service_scope?: string
  permissions?: {
    can_edit_definition?: boolean
  }
  runtime_profile?: RuntimeProfileData
  learned_guidelines: LearnedGuideline[]
  script_skills_count: number
  memories_count: number
  guidelines_count: number
  files_count?: number
  suggested_prompts?: string[]
  model_override?: any
  stats?: {
    total_runs: number
    total_tokens: number
    total_code_executions: number
    total_duration_seconds: number
  }
  created_at?: string
  updated_at?: string
  last_message?: {
    role: 'user' | 'assistant'
    content: string
    timestamp?: string
  }
  script_skills?: ScriptSkillItem[]
  memories?: MemoryItem[]
  assembled_prompt?: string
  hierarchical_memory?: HierarchicalMemoryData
}

export interface HierarchicalMemoryData {
  working_memory_turns: number
  working_memory_chars?: number
  context_budget: number
  max_context_turns: number
  compacted_history_count: number
  running_summary: string
  entities_catalog: {
    groups?: string[]
    apis?: string[]
    accounts?: string[]
  }
  runtime_variables: Record<string, string>
  total_history_count: number
  assembled_task_prompt: string
  active_topic_id?: string | null
  compaction_mode?: string
  static_system_prompt_chars?: number
}
