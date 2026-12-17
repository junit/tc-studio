import React, { useEffect, useState } from 'react'
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileUp,
  Globe,
  KeyRound,
  Link2,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  Trash2,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { extractApiError } from '@/lib/http'
import { useApiStore } from '@/stores/apiStore'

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
  base_url: string
  spec_url: string
  auth_type: AuthType
  has_credentials: boolean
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

  // Management list state
  const [services, setServices] = useState<ImportedService[]>([])
  const [isLoadingList, setIsLoadingList] = useState(false)
  const [busyServiceId, setBusyServiceId] = useState<string | null>(null)
  const [expandedServiceId, setExpandedServiceId] = useState<string | null>(null)
  const [expandedDetail, setExpandedDetail] = useState<ImportedService | null>(null)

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

  const handleTestService = async (sid: string) => {
    setBusyServiceId(sid)
    setBanner(null)
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(sid)}/test`, {
        method: 'POST',
      })
      const json = await res.json()
      if (!res.ok || !json.is_ok) {
        setBanner({
          type: 'error',
          message: `服务 ${sid} 连通性检查未通过：${json.message || json.detail || '请检查地址或鉴权凭据'}`,
        })
      } else {
        setBanner({
          type: 'success',
          message: `服务 ${sid} 连通成功（HTTP ${json.http_status || 200}，耗时 ${json.cost_ms || 0}ms）。`,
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

  const handleToggleExpand = async (sid: string) => {
    if (expandedServiceId === sid) {
      setExpandedServiceId(null)
      setExpandedDetail(null)
      return
    }
    setExpandedServiceId(sid)
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(sid)}`)
      if (res.ok) {
        const json = await res.json()
        setExpandedDetail(json.data || null)
      }
    } catch {
      setExpandedDetail(null)
    }
  }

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

              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 items-start">
                <div className="space-y-1">
                  <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400 flex items-center gap-1">
                    <KeyRound className="h-3 w-3" /> 鉴权方式（AES-GCM 隔离加密）
                  </label>
                  <select
                    value={authType}
                    onChange={(e) => setAuthType(e.target.value as AuthType)}
                    className="w-full h-9 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 text-xs"
                  >
                    <option value="none">无鉴权</option>
                    <option value="bearer">Bearer Token</option>
                    <option value="api_key">API Key (Header / Query)</option>
                    <option value="basic">Basic Auth</option>
                    <option value="headers">自定义请求头</option>
                  </select>
                </div>

                {authType === 'bearer' && (
                  <div className="sm:col-span-2 space-y-1">
                    <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                      Bearer Token
                    </label>
                    <Input
                      type="password"
                      value={bearerToken}
                      onChange={(e) => setBearerToken(e.target.value)}
                      placeholder="输入静态 Service Token（保存后仅服务端加密存储，前端不回显明文）"
                      className="text-xs font-mono bg-white dark:bg-slate-900"
                    />
                  </div>
                )}

                {authType === 'api_key' && (
                  <div className="sm:col-span-2 grid grid-cols-1 sm:grid-cols-3 gap-2">
                    <select
                      value={apiKeyIn}
                      onChange={(e) => setApiKeyIn(e.target.value as 'header' | 'query')}
                      className="h-9 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
                    >
                      <option value="header">Header 传递</option>
                      <option value="query">Query 传递</option>
                    </select>
                    <Input
                      value={apiKeyName}
                      onChange={(e) => setApiKeyName(e.target.value)}
                      placeholder="X-API-Key"
                      className="text-xs font-mono bg-white dark:bg-slate-900"
                    />
                    <Input
                      type="password"
                      value={apiKeyValue}
                      onChange={(e) => setApiKeyValue(e.target.value)}
                      placeholder="API Key 值"
                      className="text-xs font-mono bg-white dark:bg-slate-900"
                    />
                  </div>
                )}

                {authType === 'basic' && (
                  <div className="sm:col-span-2 grid grid-cols-2 gap-2">
                    <Input
                      value={basicUser}
                      onChange={(e) => setBasicUser(e.target.value)}
                      placeholder="用户名"
                      className="text-xs bg-white dark:bg-slate-900"
                    />
                    <Input
                      type="password"
                      value={basicPassword}
                      onChange={(e) => setBasicPassword(e.target.value)}
                      placeholder="密码"
                      className="text-xs bg-white dark:bg-slate-900"
                    />
                  </div>
                )}

                {authType === 'headers' && (
                  <div className="sm:col-span-2 space-y-1">
                    <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                      每行一组 `Header-Name: Value` 或 JSON 对象
                    </label>
                    <textarea
                      rows={3}
                      value={customHeadersText}
                      onChange={(e) => setCustomHeadersText(e.target.value)}
                      placeholder={'X-Internal-App: billing\nX-App-Secret: your-secret'}
                      className="w-full rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2 text-xs font-mono"
                    />
                  </div>
                )}
              </div>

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
        <CardContent>
          {services.length === 0 ? (
            <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-8 text-center text-xs text-slate-400">
              暂未导入任何内部 OpenAPI 服务。可在上方粘贴 OpenAPI 3.0 URL 或上传规范文件快速接入。
            </div>
          ) : (
            <div className="space-y-2.5">
              {services.map((svc) => {
                const isBusy = busyServiceId === svc.service_id
                const isExpanded = expandedServiceId === svc.service_id
                return (
                  <div
                    key={svc.service_id}
                    className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/40 dark:bg-slate-950/30 overflow-hidden"
                  >
                    <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 px-4 py-3">
                      <div className="min-w-0 space-y-1">
                        <div className="flex items-center gap-2 flex-wrap">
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

                    {isExpanded && expandedDetail?.catalog && (
                      <div className="border-t border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 max-h-64 overflow-y-auto divide-y divide-slate-100 dark:divide-slate-800">
                        {expandedDetail.catalog.map((ep) => (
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
                )
              })}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
