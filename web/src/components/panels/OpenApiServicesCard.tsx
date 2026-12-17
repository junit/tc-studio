import React, { useEffect, useMemo, useState } from 'react'
import {
  AlertCircle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileUp,
  Globe,
  KeyRound,
  Layers,
  Link2,
  Pencil,
  Plus,
  RefreshCw,
  Search,
  ShieldAlert,
  Sparkles,
  Tag,
  Trash2,
  X,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { extractApiError } from '@/lib/http'
import { OpenApiEnvSummary, useApiStore } from '@/stores/apiStore'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { isProductionEnvTag } from '@/components/common/Header'

type AuthType = 'none' | 'bearer' | 'api_key' | 'basic' | 'headers'
type AccessLevel = 'read' | 'write' | 'high_risk'

interface PreviewEndpoint {
  api_id: string
  name: string
  command: string
  http_method: string
  path_template: string
  category: string
  access_level: AccessLevel
  is_destructive: boolean
  field_count: number
}

interface PreviewStats {
  api_count: number
  read_count: number
  write_count: number
  high_risk_count: number
}

interface PreviewResult {
  service_id: string
  name: string
  short_name: string
  description: string
  base_url: string
  spec_hash: string
  stats: PreviewStats
  endpoints: PreviewEndpoint[]
  truncated: boolean
}

interface ImportedService {
  service_id: string
  name: string
  short_name: string
  description: string
  business_group?: string
  tags?: string[]
  base_url: string
  spec_url: string
  auth_type: AuthType
  has_credentials: boolean
  active_env_id?: string
  active_env_name?: string
  active_env_tag?: string
  environments?: OpenApiEnvSummary[]
  api_count: number
  high_risk_count: number
  catalog?: Array<{
    api_id: string
    name: string
    http_method: string
    path_template: string
    access_level: AccessLevel
  }>
}

const METHOD_BADGE: Record<string, string> = {
  GET: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/50 dark:text-emerald-300 dark:border-emerald-800',
  POST: 'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/50 dark:text-blue-300 dark:border-blue-800',
  PUT: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800',
  PATCH: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800',
  DELETE: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800',
}

const RISK_LABEL: Record<AccessLevel, { text: string; cls: string }> = {
  read: {
    text: '只读',
    cls: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800',
  },
  write: {
    text: '写操作',
    cls: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-800',
  },
  high_risk: {
    text: '高危审批',
    cls: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/40 dark:text-rose-300 dark:border-rose-800',
  },
}

const AUTH_LABELS: Record<AuthType, string> = {
  none: '无鉴权',
  bearer: 'Bearer Token',
  api_key: 'API Key',
  basic: 'Basic Auth',
  headers: '自定义请求头',
}

function parseCustomHeadersInput(raw: string): Record<string, string> {
  const trimmed = raw.trim()
  if (!trimmed) return {}
  if (trimmed.startsWith('{')) {
    const parsed = JSON.parse(trimmed)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new Error('自定义请求头 JSON 必须是键值对象')
    }
    const out: Record<string, string> = {}
    for (const [k, v] of Object.entries(parsed)) {
      if (String(k).trim()) out[String(k).trim()] = String(v ?? '')
    }
    return out
  }
  const result: Record<string, string> = {}
  for (const line of trimmed.split('\n')) {
    const idx = line.indexOf(':')
    if (idx <= 0) continue
    const k = line.slice(0, idx).trim()
    const v = line.slice(idx + 1).trim()
    if (k) result[k] = v
  }
  return result
}

function parseTagsInput(raw: string): string[] {
  const parts = raw
    .split(/[,，]+/)
    .map((s) => s.trim().slice(0, 24))
    .filter(Boolean)
  const seen = new Set<string>()
  const out: string[] = []
  for (const p of parts) {
    const k = p.toLowerCase()
    if (seen.has(k)) continue
    seen.add(k)
    out.push(p)
    if (out.length >= 10) break
  }
  return out
}

const ENV_TAG_STYLE: Record<string, string> = {
  PROD: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800',
  STAGING: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800',
  UAT: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800',
  TEST: 'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/50 dark:text-blue-300 dark:border-blue-800',
  DEV: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/50 dark:text-emerald-300 dark:border-emerald-800',
}

interface AuthDraft {
  authType: AuthType
  bearerToken: string
  apiKeyIn: 'header' | 'query'
  apiKeyName: string
  apiKeyValue: string
  basicUser: string
  basicPassword: string
  customHeadersText: string
}

const EMPTY_AUTH_DRAFT: AuthDraft = {
  authType: 'none',
  bearerToken: '',
  apiKeyIn: 'header',
  apiKeyName: 'X-API-Key',
  apiKeyValue: '',
  basicUser: '',
  basicPassword: '',
  customHeadersText: '',
}

function buildAuthPayloadFromDraft(draft: AuthDraft): {
  auth_type: AuthType
  auth_config: Record<string, any>
  auth_secrets: Record<string, any>
} {
  const authConfig: Record<string, any> = {}
  const authSecrets: Record<string, any> = {}
  if (draft.authType === 'bearer') {
    if (draft.bearerToken.trim()) authSecrets.token = draft.bearerToken.trim()
  } else if (draft.authType === 'api_key') {
    authConfig.in = draft.apiKeyIn
    authConfig.name = draft.apiKeyName.trim() || 'X-API-Key'
    if (draft.apiKeyValue.trim()) authSecrets.api_key = draft.apiKeyValue.trim()
  } else if (draft.authType === 'basic') {
    authConfig.username = draft.basicUser.trim()
    if (draft.basicPassword) authSecrets.password = draft.basicPassword
  } else if (draft.authType === 'headers') {
    const hdrs = parseCustomHeadersInput(draft.customHeadersText)
    if (Object.keys(hdrs).length > 0) authSecrets.headers = hdrs
  }
  return {
    auth_type: draft.authType,
    auth_config: authConfig,
    auth_secrets: authSecrets,
  }
}

const AuthCredentialInputs: React.FC<{
  draft: AuthDraft
  onChange: (patch: Partial<AuthDraft>) => void
  preserveHint?: boolean
}> = ({ draft, onChange, preserveHint }) => (
  <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 items-start">
    <div className="space-y-1">
      <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400 flex items-center gap-1">
        <KeyRound className="h-3 w-3" /> 鉴权方式（AES-GCM 隔离加密）
      </label>
      <select
        value={draft.authType}
        onChange={(e) => onChange({ authType: e.target.value as AuthType })}
        className="w-full h-9 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 text-xs"
      >
        <option value="none">无鉴权</option>
        <option value="bearer">Bearer Token</option>
        <option value="api_key">API Key (Header / Query)</option>
        <option value="basic">Basic Auth</option>
        <option value="headers">自定义请求头</option>
      </select>
    </div>

    {draft.authType === 'bearer' && (
      <div className="sm:col-span-2 space-y-1">
        <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
          Bearer Token
        </label>
        <Input
          type="password"
          value={draft.bearerToken}
          onChange={(e) => onChange({ bearerToken: e.target.value })}
          placeholder={
            preserveHint
              ? '留空则保留当前已加密 Token，输入新值则覆盖'
              : '输入静态 Service Token（保存后仅服务端加密存储，前端不回显明文）'
          }
          className="text-xs font-mono bg-white dark:bg-slate-900"
        />
      </div>
    )}

    {draft.authType === 'api_key' && (
      <div className="sm:col-span-2 grid grid-cols-1 sm:grid-cols-3 gap-2">
        <select
          value={draft.apiKeyIn}
          onChange={(e) => onChange({ apiKeyIn: e.target.value as 'header' | 'query' })}
          className="h-9 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
        >
          <option value="header">Header 传递</option>
          <option value="query">Query 传递</option>
        </select>
        <Input
          value={draft.apiKeyName}
          onChange={(e) => onChange({ apiKeyName: e.target.value })}
          placeholder="X-API-Key"
          className="text-xs font-mono bg-white dark:bg-slate-900"
        />
        <Input
          type="password"
          value={draft.apiKeyValue}
          onChange={(e) => onChange({ apiKeyValue: e.target.value })}
          placeholder={preserveHint ? '留空保留原 Key' : 'API Key 值'}
          className="text-xs font-mono bg-white dark:bg-slate-900"
        />
      </div>
    )}

    {draft.authType === 'basic' && (
      <div className="sm:col-span-2 grid grid-cols-2 gap-2">
        <Input
          value={draft.basicUser}
          onChange={(e) => onChange({ basicUser: e.target.value })}
          placeholder="用户名"
          className="text-xs bg-white dark:bg-slate-900"
        />
        <Input
          type="password"
          value={draft.basicPassword}
          onChange={(e) => onChange({ basicPassword: e.target.value })}
          placeholder={preserveHint ? '留空保留原密码' : '密码'}
          className="text-xs bg-white dark:bg-slate-900"
        />
      </div>
    )}

    {draft.authType === 'headers' && (
      <div className="sm:col-span-2 space-y-1">
        <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
          每行一组 `Header-Name: Value` 或 JSON 对象
        </label>
        <textarea
          rows={3}
          value={draft.customHeadersText}
          onChange={(e) => onChange({ customHeadersText: e.target.value })}
          placeholder={
            preserveHint
              ? '留空保留已加密自定义请求头；填写新内容将覆盖原请求头'
              : 'X-Internal-App: billing\nX-App-Secret: your-secret'
          }
          className="w-full rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2 text-xs font-mono"
        />
      </div>
    )}
  </div>
)

export const OpenApiServicesCard: React.FC = () => {
  const { fetchServices, fetchApis, showToast } = useApiStore()

  // Step 1 state
  const [sourceMode, setSourceMode] = useState<'url' | 'file'>('url')
  const [specUrl, setSpecUrl] = useState('')
  const [specContent, setSpecContent] = useState('')
  const [fileName, setFileName] = useState('')

  // Step 2 state
  const [serviceId, setServiceId] = useState('')
  const [serviceName, setServiceName] = useState('')
  const [baseUrl, setBaseUrl] = useState('')
  const [businessGroup, setBusinessGroup] = useState('')
  const [tagsInput, setTagsInput] = useState('')
  const [initialEnvTag, setInitialEnvTag] = useState('PROD')
  const [initialEnvName, setInitialEnvName] = useState('')
  const [authType, setAuthType] = useState<AuthType>('none')
  const [bearerToken, setBearerToken] = useState('')
  const [apiKeyIn, setApiKeyIn] = useState<'header' | 'query'>('header')
  const [apiKeyName, setApiKeyName] = useState('X-API-Key')
  const [apiKeyValue, setApiKeyValue] = useState('')
  const [basicUser, setBasicUser] = useState('')
  const [basicPassword, setBasicPassword] = useState('')
  const [customHeadersText, setCustomHeadersText] = useState('')

  // Step 3 state
  const [preview, setPreview] = useState<PreviewResult | null>(null)
  const [isParsing, setIsParsing] = useState(false)
  const [isImporting, setIsImporting] = useState(false)
  const [banner, setBanner] = useState<{ type: 'success' | 'error'; message: string } | null>(null)

  // Management list state & filter
  const [services, setServices] = useState<ImportedService[]>([])
  const [listSearch, setListSearch] = useState('')
  const [groupFilter, setGroupFilter] = useState<string>('__all__')
  const [isLoadingList, setIsLoadingList] = useState(true)
  const [busyServiceId, setBusyServiceId] = useState<string | null>(null)
  const [expandedServiceId, setExpandedServiceId] = useState<string | null>(null)
  const [expandedDetail, setExpandedDetail] = useState<ImportedService | null>(null)
  const [expandedTab, setExpandedTab] = useState<'envs' | 'risk'>('envs')

  // Expanded service metadata editor
  const [editMetaGroup, setEditMetaGroup] = useState('')
  const [editMetaTags, setEditMetaTags] = useState('')
  const [isSavingMeta, setIsSavingMeta] = useState(false)

  // Expanded service environment editor
  const [editingEnvId, setEditingEnvId] = useState<string | null>(null)
  const [envFormId, setEnvFormId] = useState('')
  const [envFormName, setEnvFormName] = useState('')
  const [envFormTag, setEnvFormTag] = useState('DEV')
  const [envFormBaseUrl, setEnvFormBaseUrl] = useState('')
  const [envFormActivate, setEnvFormActivate] = useState(true)
  const [envAuthDraft, setEnvAuthDraft] = useState<AuthDraft>({ ...EMPTY_AUTH_DRAFT })
  const [isSavingEnv, setIsSavingEnv] = useState(false)
  const [pendingProdConfirm, setPendingProdConfirm] = useState<
    | { mode: 'activate'; sid: string; env: OpenApiEnvSummary }
    | { mode: 'save_and_activate'; sid: string; tag: string; name: string; baseUrl: string }
    | null
  >(null)

  const loadImportedServices = async () => {
    setIsLoadingList(true)
    try {
      const res = await fetch('/api/openapi/services')
      if (!res.ok) return
      const json = await res.json()
      if (json.status === 'success' && Array.isArray(json.data)) {
        setServices(json.data)
      }
    } finally {
      setIsLoadingList(false)
    }
  }

  useEffect(() => {
    void loadImportedServices()
  }, [])

  const handleFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (!file) return
    setFileName(file.name)
    const text = await file.text()
    setSpecContent(text)
    setPreview(null)
    setBanner(null)
  }

  const handleParsePreview = async () => {
    setBanner(null)
    setIsParsing(true)
    try {
      const res = await fetch('/api/openapi/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          spec_url: sourceMode === 'url' ? specUrl.trim() : '',
          spec_content: sourceMode === 'file' ? specContent : '',
          service_id: serviceId.trim(),
          service_name: serviceName.trim(),
          base_url: baseUrl.trim(),
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, 'OpenAPI 文档解析失败'))
      }
      const json = await res.json()
      const data: PreviewResult = json.data
      setPreview(data)
      if (!serviceId.trim()) setServiceId(data.service_id)
      if (!serviceName.trim()) setServiceName(data.name)
      if (!baseUrl.trim()) setBaseUrl(data.base_url)
    } catch (err: any) {
      setPreview(null)
      setBanner({ type: 'error', message: err?.message || '解析 OpenAPI 失败' })
    } finally {
      setIsParsing(false)
    }
  }

  const handleImportService = async () => {
    if (!preview) return
    setBanner(null)
    setIsImporting(true)
    try {
      const authConfig: Record<string, any> = {}
      const authSecrets: Record<string, any> = {}
      if (authType === 'bearer') {
        authSecrets.token = bearerToken.trim()
      } else if (authType === 'api_key') {
        authConfig.in = apiKeyIn
        authConfig.name = apiKeyName.trim() || 'X-API-Key'
        authSecrets.api_key = apiKeyValue.trim()
      } else if (authType === 'basic') {
        authConfig.username = basicUser.trim()
        authSecrets.password = basicPassword
      } else if (authType === 'headers') {
        authSecrets.headers = parseCustomHeadersInput(customHeadersText)
      }

      const res = await fetch('/api/openapi/services', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          service_id: (serviceId || preview.service_id).trim(),
          name: (serviceName || preview.name).trim(),
          base_url: (baseUrl || preview.base_url).trim(),
          spec_url: sourceMode === 'url' ? specUrl.trim() : '',
          spec_content: sourceMode === 'file' ? specContent : '',
          auth_type: authType,
          auth_config: authConfig,
          auth_secrets: authSecrets,
          business_group: businessGroup.trim(),
          tags: parseTagsInput(tagsInput),
          env_tag: initialEnvTag.trim() || 'PROD',
          env_name: initialEnvName.trim(),
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '导入服务失败'))
      }
      const json = await res.json()
      const imported = json.data as ImportedService
      setBanner({
        type: 'success',
        message: `已导入内部服务「${imported.name}」（共 ${imported.api_count} 个接口，其中 ${imported.high_risk_count} 个自动标记为高危审批）。`,
      })
      showToast({
        type: 'success',
        message: `内部服务「${imported.name}」已加入工作台与智能体目录`,
      })
      setPreview(null)
      setSpecContent('')
      setSpecUrl('')
      setFileName('')
      setServiceId('')
      setServiceName('')
      setBaseUrl('')
      setBusinessGroup('')
      setTagsInput('')
      setInitialEnvTag('PROD')
      setInitialEnvName('')
      setBearerToken('')
      setApiKeyValue('')
      setBasicUser('')
      setBasicPassword('')
      setCustomHeadersText('')
      await Promise.all([loadImportedServices(), fetchServices(), fetchApis()])
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '导入失败' })
    } finally {
      setIsImporting(false)
    }
  }

  const handleTestService = async (sid: string, envId?: string) => {
    setBusyServiceId(sid)
    setBanner(null)
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(sid)}/test`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(envId ? { env_id: envId } : {}),
      })
      const json = await res.json()
      const envLabel = json.env_name ? ` [${json.env_name}]` : ''
      if (!res.ok || !json.is_ok) {
        setBanner({
          type: 'error',
          message: `服务 ${sid}${envLabel} 连通性检查未通过：${json.message || json.detail || '请检查地址或鉴权凭据'}`,
        })
      } else {
        setBanner({
          type: 'success',
          message: `服务 ${sid}${envLabel} 连通成功（HTTP ${json.http_status || 200}，耗时 ${json.cost_ms || 0}ms）。`,
        })
      }
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '连通性测试请求异常' })
    } finally {
      setBusyServiceId(null)
    }
  }

  const handleSyncService = async (svc: ImportedService) => {
    if (!svc.spec_url) {
      setBanner({
        type: 'error',
        message: `服务「${svc.name}」是通过本地文件导入的；如需更新，请在上方重新上传同 service_id (${svc.service_id}) 即可保留风控规则无缝更新。`,
      })
      return
    }
    setBusyServiceId(svc.service_id)
    setBanner(null)
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(svc.service_id)}/sync`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '同步失败'))
      }
      const json = await res.json()
      const diff = json.diff || {}
      setBanner({
        type: 'success',
        message: `同步「${svc.name}」完成：新增 ${diff.added || 0}、更新 ${diff.updated || 0}、移除 ${diff.removed || 0}、保留高危保护 ${diff.preserved_high_risk || 0} 项。`,
      })
      await Promise.all([loadImportedServices(), fetchServices(), fetchApis()])
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '同步失败' })
    } finally {
      setBusyServiceId(null)
    }
  }

  const handleDeleteService = async (svc: ImportedService) => {
    if (!window.confirm(`确认移除内部服务「${svc.name}」及其加密凭据吗？`)) return
    setBusyServiceId(svc.service_id)
    setBanner(null)
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(svc.service_id)}`, {
        method: 'DELETE',
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '删除失败'))
      }
      if (expandedServiceId === svc.service_id) {
        setExpandedServiceId(null)
        setExpandedDetail(null)
      }
      setBanner({ type: 'success', message: `已删除服务「${svc.name}」及加密凭据。` })
      await Promise.all([loadImportedServices(), fetchServices(), fetchApis()])
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '删除失败' })
    } finally {
      setBusyServiceId(null)
    }
  }

  const resetEnvForm = () => {
    setEditingEnvId(null)
    setEnvFormId('')
    setEnvFormName('')
    setEnvFormTag('DEV')
    setEnvFormBaseUrl('')
    setEnvFormActivate(true)
    setEnvAuthDraft({ ...EMPTY_AUTH_DRAFT })
  }

  const refreshExpandedDetail = async (sid: string) => {
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(sid)}`)
      if (res.ok) {
        const json = await res.json()
        const detail = json.data as ImportedService
        setExpandedDetail(detail || null)
        if (detail) {
          setEditMetaGroup(detail.business_group || '')
          setEditMetaTags((detail.tags || []).join(', '))
        }
      }
    } catch {
      setExpandedDetail(null)
    }
  }

  const handleToggleExpand = async (sid: string) => {
    if (expandedServiceId === sid) {
      setExpandedServiceId(null)
      setExpandedDetail(null)
      resetEnvForm()
      return
    }
    setExpandedServiceId(sid)
    setExpandedTab('envs')
    resetEnvForm()
    await refreshExpandedDetail(sid)
  }

  const handleSaveMetadata = async (sid: string) => {
    setIsSavingMeta(true)
    setBanner(null)
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(sid)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          business_group: editMetaGroup.trim(),
          tags: parseTagsInput(editMetaTags),
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '保存业务分组与标签失败'))
      }
      setBanner({ type: 'success', message: `已更新服务 ${sid} 的业务分组与标签。` })
      await Promise.all([loadImportedServices(), fetchServices(), refreshExpandedDetail(sid)])
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '保存分组与标签失败' })
    } finally {
      setIsSavingMeta(false)
    }
  }

  const handleStartEditEnv = (env: OpenApiEnvSummary) => {
    setEditingEnvId(env.id)
    setEnvFormId(env.id)
    setEnvFormName(env.name)
    setEnvFormTag(env.tag || 'PROD')
    setEnvFormBaseUrl(env.base_url)
    setEnvFormActivate(Boolean(env.is_active))
    setEnvAuthDraft({
      ...EMPTY_AUTH_DRAFT,
      authType: (env.auth_type || 'none') as AuthType,
      apiKeyIn: env.auth_config?.in === 'query' ? 'query' : 'header',
      apiKeyName: String(env.auth_config?.name || 'X-API-Key'),
      basicUser: String(env.auth_config?.username || ''),
    })
  }

  const performSaveEnvironment = async (sid: string) => {
    setIsSavingEnv(true)
    setBanner(null)
    try {
      const authPayload = buildAuthPayloadFromDraft(envAuthDraft)
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(sid)}/environments`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          env_id: (editingEnvId || envFormId).trim(),
          name: envFormName.trim() || envFormTag.trim() || '开发环境',
          tag: envFormTag.trim() || 'DEV',
          base_url: envFormBaseUrl.trim(),
          auth_type: authPayload.auth_type,
          auth_config: authPayload.auth_config,
          auth_secrets: Object.keys(authPayload.auth_secrets).length > 0 ? authPayload.auth_secrets : null,
          activate: envFormActivate,
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '保存环境配置失败'))
      }
      setBanner({
        type: 'success',
        message: `已保存服务 ${sid} 的环境「${envFormName.trim() || envFormTag}」${envFormActivate ? '并设为当前激活环境' : ''}。`,
      })
      resetEnvForm()
      await Promise.all([loadImportedServices(), fetchServices(), refreshExpandedDetail(sid)])
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '保存环境失败' })
    } finally {
      setIsSavingEnv(false)
    }
  }

  const handleSaveEnvironment = async (sid: string) => {
    const tag = envFormTag.trim() || 'DEV'
    const name = envFormName.trim() || tag
    const targetEid = (editingEnvId || envFormId).trim().toLowerCase()
    const currentSvc = services.find((s) => s.service_id === sid)
    const switchingToProd =
      envFormActivate &&
      isProductionEnvTag(tag, name) &&
      (!targetEid || currentSvc?.active_env_id !== targetEid)
    if (switchingToProd) {
      setPendingProdConfirm({
        mode: 'save_and_activate',
        sid,
        tag,
        name,
        baseUrl: envFormBaseUrl.trim(),
      })
      return
    }
    await performSaveEnvironment(sid)
  }

  const performActivateEnv = async (sid: string, envId: string) => {
    setBusyServiceId(sid)
    setBanner(null)
    try {
      const res = await fetch(
        `/api/openapi/services/${encodeURIComponent(sid)}/environments/${encodeURIComponent(envId)}/activate`,
        { method: 'POST' }
      )
      if (!res.ok) {
        throw new Error(await extractApiError(res, '切换激活环境失败'))
      }
      setBanner({ type: 'success', message: `已切换服务 ${sid} 当前运行环境为 ${envId}。` })
      await Promise.all([loadImportedServices(), fetchServices(), refreshExpandedDetail(sid)])
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '切换激活环境失败' })
    } finally {
      setBusyServiceId(null)
    }
  }

  const handleActivateEnv = async (sid: string, env: OpenApiEnvSummary) => {
    if (isProductionEnvTag(env.tag, env.name)) {
      setPendingProdConfirm({ mode: 'activate', sid, env })
      return
    }
    await performActivateEnv(sid, env.id)
  }

  const handleDeleteEnv = async (sid: string, env: OpenApiEnvSummary) => {
    if (!window.confirm(`确认删除环境「${env.name} (${env.id})」及其加密凭据吗？`)) return
    setBusyServiceId(sid)
    setBanner(null)
    try {
      const res = await fetch(
        `/api/openapi/services/${encodeURIComponent(sid)}/environments/${encodeURIComponent(env.id)}`,
        { method: 'DELETE' }
      )
      if (!res.ok) {
        throw new Error(await extractApiError(res, '删除环境失败'))
      }
      if (editingEnvId === env.id) resetEnvForm()
      setBanner({ type: 'success', message: `已移除环境「${env.name}」。` })
      await Promise.all([loadImportedServices(), fetchServices(), refreshExpandedDetail(sid)])
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '删除环境失败' })
    } finally {
      setBusyServiceId(null)
    }
  }

  const serviceGroups = useMemo(
    () =>
      Array.from(
        new Set(services.map((s) => (s.business_group || '').trim()).filter(Boolean))
      ),
    [services]
  )
  const hasUngroupedServices = useMemo(
    () => services.some((s) => !(s.business_group || '').trim()),
    [services]
  )
  const filteredServices = useMemo(() => {
    const q = listSearch.trim().toLowerCase()
    return services.filter((svc) => {
      const grp = (svc.business_group || '').trim()
      if (groupFilter === '__ungrouped__' && grp) return false
      if (groupFilter !== '__all__' && groupFilter !== '__ungrouped__' && grp !== groupFilter) {
        return false
      }
      if (!q) return true
      return [
        svc.name,
        svc.service_id,
        svc.base_url,
        svc.business_group,
        ...(svc.tags || []),
      ]
        .filter(Boolean)
        .some((v) => String(v).toLowerCase().includes(q))
    })
  }, [services, listSearch, groupFilter])

  const handleChangeEndpointRisk = async (sid: string, apiId: string, accessLevel: AccessLevel) => {
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(sid)}/risk`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ api_id: apiId, access_level: accessLevel }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '更新风控级别失败'))
      }
      const json = await res.json()
      setExpandedDetail(json.data || null)
      await Promise.all([loadImportedServices(), fetchApis()])
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '更新风控级别失败' })
    }
  }

  return (
    <div className="p-4 sm:p-6 max-w-5xl mx-auto space-y-6">
      {banner && (
        <div
          className={`flex items-center justify-between gap-2 rounded-xl border px-4 py-2.5 text-xs font-medium ${
            banner.type === 'success'
              ? 'bg-emerald-50 dark:bg-emerald-950/40 text-emerald-800 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800'
              : 'bg-rose-50 dark:bg-rose-950/40 text-rose-800 dark:text-rose-300 border-rose-200 dark:border-rose-800'
          }`}
        >
          <div className="flex items-center gap-2">
            {banner.type === 'success' ? (
              <CheckCircle2 className="h-4 w-4 shrink-0" />
            ) : (
              <AlertCircle className="h-4 w-4 shrink-0" />
            )}
            <span>{banner.message}</span>
          </div>
        </div>
      )}

      {/* 3-Step Import Card */}
      <Card className="border-slate-200/90 dark:border-slate-800 dark:bg-slate-900 shadow-2xs">
        <CardHeader className="pb-3">
          <CardTitle className="text-sm font-bold flex items-center gap-2 text-slate-900 dark:text-slate-100">
            <Sparkles className="h-4 w-4 text-purple-600 dark:text-purple-400" />
            <span>三步接入公司内部 HTTP 服务（OpenAPI 3.0 / 3.1）</span>
          </CardTitle>
          <CardDescription className="text-xs text-slate-500 dark:text-slate-400">
            导入后自动进入接口目录树、调试工作台、AI 智能体（cloud_call）与 MCP Server，只读/写操作/高危审批策略自动生效。
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5">
          {/* Step 1: Source */}
          <div className="space-y-2.5">
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <span className="text-xs font-bold text-slate-700 dark:text-slate-300">
                1. 提供 OpenAPI 规范来源
              </span>
              <div className="flex items-center gap-1 rounded-lg bg-slate-100 dark:bg-slate-800 p-0.5 text-[11px]">
                <button
                  type="button"
                  onClick={() => setSourceMode('url')}
                  className={`px-2.5 py-1 rounded-md font-medium transition-colors ${
                    sourceMode === 'url'
                      ? 'bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 shadow-2xs'
                      : 'text-slate-600 dark:text-slate-400'
                  }`}
                >
                  <span className="inline-flex items-center gap-1">
                    <Link2 className="h-3 w-3" /> OpenAPI URL
                  </span>
                </button>
                <button
                  type="button"
                  onClick={() => setSourceMode('file')}
                  className={`px-2.5 py-1 rounded-md font-medium transition-colors ${
                    sourceMode === 'file'
                      ? 'bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 shadow-2xs'
                      : 'text-slate-600 dark:text-slate-400'
                  }`}
                >
                  <span className="inline-flex items-center gap-1">
                    <FileUp className="h-3 w-3" /> 上传 JSON / YAML
                  </span>
                </button>
              </div>
            </div>

            <div className="flex flex-col sm:flex-row gap-2">
              {sourceMode === 'url' ? (
                <Input
                  value={specUrl}
                  onChange={(e) => setSpecUrl(e.target.value)}
                  placeholder="https://internal-api.example.com/openapi.json"
                  className="text-xs font-mono flex-1"
                />
              ) : (
                <label className="flex-1 flex items-center justify-between gap-2 rounded-lg border border-dashed border-slate-300 dark:border-slate-700 px-3 py-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer hover:border-purple-400">
                  <span className="truncate">
                    {fileName ? `已选择: ${fileName}` : '点击选择 .json / .yaml / .yml 文件（最大 5 MiB）'}
                  </span>
                  <input
                    type="file"
                    accept=".json,.yaml,.yml,application/json,text/yaml"
                    onChange={handleFileChange}
                    className="hidden"
                  />
                </label>
              )}
              <Button
                type="button"
                size="sm"
                onClick={handleParsePreview}
                disabled={isParsing || (sourceMode === 'url' ? !specUrl.trim() : !specContent.trim())}
                className="h-9 px-4 text-xs bg-purple-600 hover:bg-purple-700 text-white shrink-0"
              >
                {isParsing ? '解析中...' : '解析预览'}
              </Button>
            </div>
          </div>

          {/* Step 2 & 3 when preview ready */}
          {preview && (
            <div className="space-y-4 rounded-xl border border-purple-200/70 dark:border-purple-900/60 bg-purple-50/30 dark:bg-purple-950/15 p-4">
              <div className="text-xs font-bold text-slate-800 dark:text-slate-200">
                2. 确认服务标识与加密鉴权凭据
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                <div className="space-y-1">
                  <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                    服务名称
                  </label>
                  <Input
                    value={serviceName}
                    onChange={(e) => setServiceName(e.target.value)}
                    placeholder="如：用户中心服务"
                    className="text-xs bg-white dark:bg-slate-900"
                  />
                </div>
                <div className="space-y-1">
                  <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                    服务标识 (service_id)
                  </label>
                  <Input
                    value={serviceId}
                    onChange={(e) => setServiceId(e.target.value.toLowerCase())}
                    placeholder="如：user_center"
                    className="text-xs font-mono bg-white dark:bg-slate-900"
                  />
                </div>
                <div className="space-y-1">
                  <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                    Base URL
                  </label>
                  <Input
                    value={baseUrl}
                    onChange={(e) => setBaseUrl(e.target.value)}
                    placeholder="https://api.example.com/v1"
                    className="text-xs font-mono bg-white dark:bg-slate-900"
                  />
                </div>
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-4 gap-3">
                <div className="space-y-1">
                  <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                    业务分组（可选）
                  </label>
                  <Input
                    value={businessGroup}
                    onChange={(e) => setBusinessGroup(e.target.value)}
                    placeholder="如：交易 / 会员 / 财务"
                    className="text-xs bg-white dark:bg-slate-900"
                  />
                </div>
                <div className="space-y-1">
                  <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                    标签（逗号分隔，可选）
                  </label>
                  <Input
                    value={tagsInput}
                    onChange={(e) => setTagsInput(e.target.value)}
                    placeholder="如：核心, 结算"
                    className="text-xs bg-white dark:bg-slate-900"
                  />
                </div>
                <div className="space-y-1">
                  <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                    初始环境标识
                  </label>
                  <select
                    value={initialEnvTag}
                    onChange={(e) => setInitialEnvTag(e.target.value)}
                    className="w-full h-9 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 text-xs"
                  >
                    <option value="PROD">PROD (生产)</option>
                    <option value="STAGING">STAGING (预发)</option>
                    <option value="TEST">TEST (测试)</option>
                    <option value="DEV">DEV (开发)</option>
                  </select>
                </div>
                <div className="space-y-1">
                  <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                    初始环境名称（可选）
                  </label>
                  <Input
                    value={initialEnvName}
                    onChange={(e) => setInitialEnvName(e.target.value)}
                    placeholder={`默认：${initialEnvTag === 'DEV' ? '开发环境' : initialEnvTag === 'TEST' ? '测试环境' : initialEnvTag === 'STAGING' ? '预发环境' : '生产环境'}`}
                    className="text-xs bg-white dark:bg-slate-900"
                  />
                </div>
              </div>

              <AuthCredentialInputs
                draft={{
                  authType,
                  bearerToken,
                  apiKeyIn,
                  apiKeyName,
                  apiKeyValue,
                  basicUser,
                  basicPassword,
                  customHeadersText,
                }}
                onChange={(patch) => {
                  if (patch.authType !== undefined) setAuthType(patch.authType)
                  if (patch.bearerToken !== undefined) setBearerToken(patch.bearerToken)
                  if (patch.apiKeyIn !== undefined) setApiKeyIn(patch.apiKeyIn)
                  if (patch.apiKeyName !== undefined) setApiKeyName(patch.apiKeyName)
                  if (patch.apiKeyValue !== undefined) setApiKeyValue(patch.apiKeyValue)
                  if (patch.basicUser !== undefined) setBasicUser(patch.basicUser)
                  if (patch.basicPassword !== undefined) setBasicPassword(patch.basicPassword)
                  if (patch.customHeadersText !== undefined) setCustomHeadersText(patch.customHeadersText)
                }}
              />

              {/* Step 3: Risk Preview + Confirm */}
              <div className="pt-2 border-t border-purple-200/70 dark:border-purple-900/50 space-y-3">
                <div className="flex items-center justify-between gap-2 flex-wrap">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-xs font-bold text-slate-800 dark:text-slate-200">
                      3. 核对解析接口与自动风控分级
                    </span>
                    <Badge variant="outline" className="text-[10px]">
                      共 {preview.stats.api_count} 个接口
                    </Badge>
                    <Badge variant="outline" className={RISK_LABEL.read.cls}>
                      只读 {preview.stats.read_count}
                    </Badge>
                    <Badge variant="outline" className={RISK_LABEL.write.cls}>
                      写操作 {preview.stats.write_count}
                    </Badge>
                    <Badge variant="outline" className={RISK_LABEL.high_risk.cls}>
                      高危需审批 {preview.stats.high_risk_count}
                    </Badge>
                  </div>

                  <Button
                    type="button"
                    size="sm"
                    onClick={handleImportService}
                    disabled={isImporting}
                    className="h-8 px-4 text-xs bg-emerald-600 hover:bg-emerald-700 text-white"
                  >
                    {isImporting ? '导入中...' : '确认导入到工作台'}
                  </Button>
                </div>

                <div className="max-h-56 overflow-y-auto rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 divide-y divide-slate-100 dark:divide-slate-800">
                  {preview.endpoints.map((ep) => {
                    const risk = RISK_LABEL[ep.access_level] || RISK_LABEL.write
                    return (
                      <div key={ep.api_id} className="flex items-center justify-between gap-3 px-3 py-2 text-xs">
                        <div className="flex items-center gap-2 min-w-0">
                          <span className={`px-1.5 py-0.5 rounded border text-[10px] font-mono font-bold shrink-0 ${METHOD_BADGE[ep.http_method] || 'bg-slate-100 text-slate-700'}`}>
                            {ep.http_method}
                          </span>
                          <span className="font-mono text-slate-700 dark:text-slate-300 truncate">
                            {ep.path_template}
                          </span>
                          <span className="text-slate-400 truncate hidden sm:inline">
                            {ep.name}
                          </span>
                        </div>
                        <Badge variant="outline" className={`text-[10px] shrink-0 ${risk.cls}`}>
                          {risk.text}
                        </Badge>
                      </div>
                    )
                  })}
                </div>
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Imported Services List */}
      <Card className="border-slate-200/90 dark:border-slate-800 dark:bg-slate-900 shadow-2xs">
        <CardHeader className="pb-3 flex flex-row items-center justify-between">
          <div>
            <CardTitle className="text-sm font-bold flex items-center gap-2 text-slate-900 dark:text-slate-100">
              <Globe className="h-4 w-4 text-blue-600 dark:text-blue-400" />
              <span>已导入的内部 OpenAPI 服务（当前租户隔离）</span>
            </CardTitle>
            <CardDescription className="text-xs text-slate-500 dark:text-slate-400">
              支持按服务测试连通、从 OpenAPI URL 增量同步（保留已有高危策略），或展开微调单个接口的风控级别
            </CardDescription>
          </div>
          <Button
            variant="outline"
            size="sm"
            onClick={loadImportedServices}
            disabled={isLoadingList}
            className="h-7 px-2.5 text-xs gap-1"
          >
            <RefreshCw className={`h-3 w-3 ${isLoadingList ? 'animate-spin' : ''}`} />
            刷新
          </Button>
        </CardHeader>
        <CardContent className="space-y-3">
          {services.length > 0 && (
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-1">
              <div className="relative flex-1 max-w-sm">
                <Search className="absolute left-2.5 top-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
                <Input
                  value={listSearch}
                  onChange={(e) => setListSearch(e.target.value)}
                  placeholder="搜索服务名称、service_id、分组或标签..."
                  className="h-8 pl-8 pr-7 text-xs"
                />
                {listSearch && (
                  <button
                    type="button"
                    onClick={() => setListSearch('')}
                    className="absolute right-2 top-2 text-slate-400 hover:text-slate-600 cursor-pointer"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>

              {serviceGroups.length > 0 && (
                <div className="flex items-center gap-1 flex-wrap">
                  <button
                    type="button"
                    onClick={() => setGroupFilter('__all__')}
                    className={`px-2.5 py-1 rounded-lg text-[11px] font-medium transition-colors cursor-pointer ${
                      groupFilter === '__all__'
                        ? 'bg-purple-600 text-white'
                        : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                    }`}
                  >
                    全部 ({services.length})
                  </button>
                  {serviceGroups.map((grp) => (
                    <button
                      key={grp}
                      type="button"
                      onClick={() => setGroupFilter(grp)}
                      className={`px-2.5 py-1 rounded-lg text-[11px] font-medium transition-colors cursor-pointer ${
                        groupFilter === grp
                          ? 'bg-purple-600 text-white'
                          : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                      }`}
                    >
                      {grp}
                    </button>
                  ))}
                  {hasUngroupedServices && (
                    <button
                      type="button"
                      onClick={() => setGroupFilter('__ungrouped__')}
                      className={`px-2.5 py-1 rounded-lg text-[11px] font-medium transition-colors cursor-pointer ${
                        groupFilter === '__ungrouped__'
                          ? 'bg-purple-600 text-white'
                          : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                      }`}
                    >
                      未分组
                    </button>
                  )}
                </div>
              )}
            </div>
          )}

          {isLoadingList && services.length === 0 ? (
            <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-8 flex flex-col items-center justify-center gap-2 text-xs text-slate-400">
              <RefreshCw className="h-4 w-4 animate-spin text-purple-500" />
              <span>正在加载已导入的内部 OpenAPI 服务...</span>
            </div>
          ) : services.length === 0 ? (
            <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-8 text-center text-xs text-slate-400">
              暂未导入任何内部 OpenAPI 服务。可在上方粘贴 OpenAPI 3.0 URL 或上传规范文件快速接入。
            </div>
          ) : filteredServices.length === 0 ? (
            <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-6 text-center text-xs text-slate-400">
              未匹配到符合筛选条件的服务。
            </div>
          ) : (
            <div className="space-y-2.5">
              {filteredServices.map((svc) => {
                const isBusy = busyServiceId === svc.service_id
                const isExpanded = expandedServiceId === svc.service_id
                const envs = expandedDetail && expandedDetail.service_id === svc.service_id
                  ? expandedDetail.environments || svc.environments || []
                  : svc.environments || []
                return (
                  <div
                    key={svc.service_id}
                    className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/40 dark:bg-slate-950/30 overflow-hidden"
                  >
                    <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 px-4 py-3">
                      <div className="min-w-0 space-y-1">
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <button
                            type="button"
                            onClick={() => handleToggleExpand(svc.service_id)}
                            className="inline-flex items-center gap-1 text-xs font-bold text-slate-900 dark:text-slate-100 hover:text-blue-600 cursor-pointer"
                          >
                            {isExpanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                            <span>{svc.name}</span>
                          </button>
                          <Badge variant="secondary" className="font-mono text-[10px]">
                            {svc.service_id}
                          </Badge>
                          {svc.business_group && (
                            <Badge variant="outline" className="text-[10px] bg-indigo-50 text-indigo-700 border-indigo-200 dark:bg-indigo-950/50 dark:text-indigo-300 dark:border-indigo-800">
                              <Layers className="h-2.5 w-2.5 mr-1" />
                              {svc.business_group}
                            </Badge>
                          )}
                          {svc.active_env_tag && (
                            <Badge
                              variant="outline"
                              className={`text-[10px] font-mono ${ENV_TAG_STYLE[svc.active_env_tag] || ''}`}
                            >
                              {svc.active_env_tag} · {svc.active_env_name || svc.active_env_id || '默认'}
                              {(svc.environments?.length || 1) > 1 ? ` (${svc.environments?.length} 环境)` : ''}
                            </Badge>
                          )}
                          <Badge variant="outline" className="text-[10px]">
                            {AUTH_LABELS[svc.auth_type] || svc.auth_type}
                          </Badge>
                          <Badge variant="outline" className="text-[10px]">
                            {svc.api_count} 接口
                          </Badge>
                          {svc.high_risk_count > 0 && (
                            <Badge variant="outline" className={`text-[10px] ${RISK_LABEL.high_risk.cls}`}>
                              <ShieldAlert className="h-3 w-3 mr-1" />
                              高危 {svc.high_risk_count}
                            </Badge>
                          )}
                          {(svc.tags || []).map((t) => (
                            <Badge key={t} variant="outline" className="text-[10px] text-slate-500">
                              #{t}
                            </Badge>
                          ))}
                        </div>
                        <div className="text-[11px] font-mono text-slate-500 dark:text-slate-400 truncate">
                          {svc.base_url}
                        </div>
                      </div>

                      <div className="flex items-center gap-1.5 shrink-0">
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={isBusy}
                          onClick={() => handleTestService(svc.service_id)}
                          className="h-7 px-2.5 text-[11px]"
                        >
                          测试连通
                        </Button>
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={isBusy}
                          onClick={() => handleSyncService(svc)}
                          className="h-7 px-2.5 text-[11px] gap-1"
                        >
                          <RefreshCw className={`h-3 w-3 ${isBusy ? 'animate-spin' : ''}`} />
                          同步更新
                        </Button>
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={isBusy}
                          onClick={() => handleDeleteService(svc)}
                          className="h-7 px-2 text-[11px] text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/40"
                        >
                          <Trash2 className="h-3 w-3" />
                        </Button>
                      </div>
                    </div>

                    {isExpanded && expandedDetail && (
                      <div className="border-t border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900">
                        <div className="flex items-center gap-2 px-4 py-2 border-b border-slate-100 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/40">
                          <button
                            type="button"
                            onClick={() => setExpandedTab('envs')}
                            className={`px-2.5 py-1 rounded-md text-xs font-semibold transition-colors cursor-pointer ${
                              expandedTab === 'envs'
                                ? 'bg-purple-600 text-white'
                                : 'text-slate-600 dark:text-slate-300 hover:bg-slate-200/70 dark:hover:bg-slate-800'
                            }`}
                          >
                            多环境与业务分组 ({envs.length})
                          </button>
                          <button
                            type="button"
                            onClick={() => setExpandedTab('risk')}
                            className={`px-2.5 py-1 rounded-md text-xs font-semibold transition-colors cursor-pointer ${
                              expandedTab === 'risk'
                                ? 'bg-purple-600 text-white'
                                : 'text-slate-600 dark:text-slate-300 hover:bg-slate-200/70 dark:hover:bg-slate-800'
                            }`}
                          >
                            接口风控微调 ({expandedDetail.catalog?.length ?? svc.api_count})
                          </button>
                        </div>

                        {expandedTab === 'envs' ? (
                          <div className="p-4 space-y-4">
                            {/* Group & Tags inline editor */}
                            <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-950/40 p-3 space-y-2">
                              <div className="text-[11px] font-bold text-slate-700 dark:text-slate-300 flex items-center gap-1.5">
                                <Tag className="h-3.5 w-3.5 text-indigo-500" />
                                <span>业务归类与标签</span>
                              </div>
                              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 items-center">
                                <Input
                                  value={editMetaGroup}
                                  onChange={(e) => setEditMetaGroup(e.target.value)}
                                  placeholder="业务分组，如：交易 / 会员"
                                  className="h-8 text-xs bg-white dark:bg-slate-900"
                                />
                                <Input
                                  value={editMetaTags}
                                  onChange={(e) => setEditMetaTags(e.target.value)}
                                  placeholder="标签（逗号分隔），如：核心, 结算"
                                  className="h-8 text-xs bg-white dark:bg-slate-900"
                                />
                                <Button
                                  type="button"
                                  size="sm"
                                  disabled={isSavingMeta}
                                  onClick={() => void handleSaveMetadata(svc.service_id)}
                                  className="h-8 text-xs bg-indigo-600 hover:bg-indigo-700 text-white sm:justify-self-start"
                                >
                                  {isSavingMeta ? '保存中...' : '保存分组与标签'}
                                </Button>
                              </div>
                            </div>

                            {/* Environments table */}
                            <div className="space-y-2">
                              <div className="text-[11px] font-bold text-slate-700 dark:text-slate-300">
                                已配置运行环境（每套环境独立 URL 与加密凭据，可一键在顶栏切换）
                              </div>
                              <div className="divide-y divide-slate-100 dark:divide-slate-800 rounded-lg border border-slate-200 dark:border-slate-800">
                                {envs.map((env) => (
                                  <div
                                    key={env.id}
                                    className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 px-3 py-2 text-xs"
                                  >
                                    <div className="min-w-0 space-y-0.5">
                                      <div className="flex items-center gap-1.5 flex-wrap">
                                        <span className={`px-1.5 py-0.2 rounded border text-[10px] font-mono font-bold ${ENV_TAG_STYLE[env.tag] || ''}`}>
                                          {env.tag}
                                        </span>
                                        <span className="font-semibold text-slate-800 dark:text-slate-200">
                                          {env.name}
                                        </span>
                                        <span className="font-mono text-[10px] text-slate-400">
                                          ({env.id})
                                        </span>
                                        {env.is_active && (
                                          <Badge variant="outline" className="text-[10px] bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/50 dark:text-emerald-300">
                                            <Check className="h-2.5 w-2.5 mr-0.5" /> 当前激活
                                          </Badge>
                                        )}
                                        <Badge variant="outline" className="text-[10px]">
                                          {AUTH_LABELS[env.auth_type as AuthType] || env.auth_type}
                                          {env.has_credentials ? ' · 已加密' : ''}
                                        </Badge>
                                      </div>
                                      <div className="font-mono text-[11px] text-slate-500 truncate">
                                        {env.base_url}
                                      </div>
                                    </div>
                                    <div className="flex items-center gap-1 shrink-0">
                                      {!env.is_active && (
                                        <Button
                                          type="button"
                                          variant="outline"
                                          size="sm"
                                          disabled={isBusy}
                                          onClick={() => void handleActivateEnv(svc.service_id, env)}
                                          className="h-7 px-2 text-[11px] text-purple-700 dark:text-purple-300"
                                        >
                                          设为当前
                                        </Button>
                                      )}
                                      <Button
                                        type="button"
                                        variant="outline"
                                        size="sm"
                                        disabled={isBusy}
                                        onClick={() => void handleTestService(svc.service_id, env.id)}
                                        className="h-7 px-2 text-[11px]"
                                      >
                                        测连通
                                      </Button>
                                      <Button
                                        type="button"
                                        variant="outline"
                                        size="sm"
                                        onClick={() => handleStartEditEnv(env)}
                                        className="h-7 px-2 text-[11px]"
                                      >
                                        <Pencil className="h-3 w-3" />
                                      </Button>
                                      <Button
                                        type="button"
                                        variant="outline"
                                        size="sm"
                                        disabled={isBusy || envs.length <= 1}
                                        title={envs.length <= 1 ? '至少保留一个环境' : '删除此环境'}
                                        onClick={() => void handleDeleteEnv(svc.service_id, env)}
                                        className="h-7 px-2 text-[11px] text-rose-600 disabled:opacity-40"
                                      >
                                        <Trash2 className="h-3 w-3" />
                                      </Button>
                                    </div>
                                  </div>
                                ))}
                              </div>
                            </div>

                            {/* Add or edit environment form */}
                            <div className="rounded-lg border border-purple-200/70 dark:border-purple-900/60 bg-purple-50/30 dark:bg-purple-950/15 p-3 space-y-3">
                              <div className="flex items-center justify-between">
                                <span className="text-[11px] font-bold text-slate-800 dark:text-slate-200 flex items-center gap-1">
                                  <Plus className="h-3.5 w-3.5 text-purple-600" />
                                  {editingEnvId ? `编辑环境 (${editingEnvId})` : '新增运行环境（如 DEV / TEST / STAGING / PROD）'}
                                </span>
                                {editingEnvId && (
                                  <button
                                    type="button"
                                    onClick={resetEnvForm}
                                    className="text-[11px] text-slate-500 hover:text-slate-800 cursor-pointer"
                                  >
                                    取消编辑
                                  </button>
                                )}
                              </div>

                              <div className="grid grid-cols-1 sm:grid-cols-4 gap-2">
                                <Input
                                  value={envFormTag}
                                  onChange={(e) => setEnvFormTag(e.target.value.toUpperCase())}
                                  placeholder="标识 如 DEV / PROD"
                                  className="h-8 text-xs font-mono bg-white dark:bg-slate-900"
                                />
                                <Input
                                  value={envFormName}
                                  onChange={(e) => setEnvFormName(e.target.value)}
                                  placeholder="环境名称 如 开发环境"
                                  className="h-8 text-xs bg-white dark:bg-slate-900"
                                />
                                <Input
                                  value={envFormId}
                                  disabled={Boolean(editingEnvId)}
                                  onChange={(e) => setEnvFormId(e.target.value.toLowerCase())}
                                  placeholder="环境 ID（可留空自动生成）"
                                  className="h-8 text-xs font-mono bg-white dark:bg-slate-900 disabled:opacity-60"
                                />
                                <Input
                                  value={envFormBaseUrl}
                                  onChange={(e) => setEnvFormBaseUrl(e.target.value)}
                                  placeholder="https://dev-api.example.com"
                                  className="h-8 text-xs font-mono bg-white dark:bg-slate-900"
                                />
                              </div>

                              <AuthCredentialInputs
                                draft={envAuthDraft}
                                preserveHint={Boolean(editingEnvId)}
                                onChange={(patch) => setEnvAuthDraft((prev) => ({ ...prev, ...patch }))}
                              />

                              <div className="flex items-center justify-between gap-2 flex-wrap pt-1">
                                <label className="inline-flex items-center gap-1.5 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
                                  <input
                                    type="checkbox"
                                    checked={envFormActivate}
                                    onChange={(e) => setEnvFormActivate(e.target.checked)}
                                    className="rounded border-slate-300"
                                  />
                                  <span>保存后立即切换为当前环境</span>
                                </label>
                                <Button
                                  type="button"
                                  size="sm"
                                  disabled={isSavingEnv || !envFormBaseUrl.trim()}
                                  onClick={() => void handleSaveEnvironment(svc.service_id)}
                                  className="h-8 px-3 text-xs bg-purple-600 hover:bg-purple-700 text-white"
                                >
                                  {isSavingEnv ? '保存中...' : editingEnvId ? '更新环境' : '保存并添加环境'}
                                </Button>
                              </div>
                            </div>
                          </div>
                        ) : (
                          <div className="max-h-64 overflow-y-auto divide-y divide-slate-100 dark:divide-slate-800">
                            {(expandedDetail.catalog || []).map((ep) => (
                              <div key={ep.api_id} className="flex items-center justify-between gap-2 px-4 py-1.5 text-xs">
                                <div className="flex items-center gap-2 min-w-0">
                                  <span className={`px-1.5 py-0.5 rounded border text-[10px] font-mono font-bold shrink-0 ${METHOD_BADGE[ep.http_method] || 'bg-slate-100 text-slate-700'}`}>
                                    {ep.http_method}
                                  </span>
                                  <span className="font-mono text-slate-700 dark:text-slate-300 truncate">
                                    {ep.path_template}
                                  </span>
                                  <span className="text-slate-400 truncate hidden sm:inline">{ep.name}</span>
                                </div>
                                <select
                                  value={ep.access_level}
                                  onChange={(e) =>
                                    handleChangeEndpointRisk(svc.service_id, ep.api_id, e.target.value as AccessLevel)
                                  }
                                  className="h-7 rounded border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-1.5 text-[11px] shrink-0"
                                >
                                  <option value="read">只读</option>
                                  <option value="write">写操作</option>
                                  <option value="high_risk">高危审批</option>
                                </select>
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </CardContent>
      </Card>

      {pendingProdConfirm && (
        <ConfirmationDialog
          title="确认切换到生产环境"
          description={
            pendingProdConfirm.mode === 'activate'
              ? `即将把服务 ${pendingProdConfirm.sid} 的当前运行环境切换至 [${pendingProdConfirm.env.tag}] ${pendingProdConfirm.env.name}（${pendingProdConfirm.env.base_url}）。\n\n切换后，工作台调试、批量执行及智能体新会话都将请求该生产地址。`
              : `即将保存并立即把服务 ${pendingProdConfirm.sid} 的运行环境切换至 [${pendingProdConfirm.tag}] ${pendingProdConfirm.name}（${pendingProdConfirm.baseUrl}）。\n\n切换后，工作台调试、批量执行及智能体新会话都将请求该生产地址。`
          }
          confirmLabel="确认切至生产"
          destructive={true}
          busy={isSavingEnv || busyServiceId === pendingProdConfirm.sid}
          onCancel={() => setPendingProdConfirm(null)}
          onConfirm={() => {
            const pending = pendingProdConfirm
            setPendingProdConfirm(null)
            if (pending.mode === 'activate') {
              void performActivateEnv(pending.sid, pending.env.id)
            } else {
              void performSaveEnvironment(pending.sid)
            }
          }}
        />
      )}
    </div>
  )
}
