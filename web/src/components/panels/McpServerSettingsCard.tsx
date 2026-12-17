import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  Check,
  Copy,
  Eye,
  Lock,
  Plus,
  RefreshCw,
  Save,
  Search,
  Server,
  Shield,
  ShieldAlert,
  Terminal,
  Unlock,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Input } from '@/components/ui/input'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { CLOUD_SERVICES, useApiStore } from '@/stores/apiStore'
import { useConfigStore } from '@/stores/configStore'
import { copyText } from '@/lib/clipboard'
import { extractApiError } from '@/lib/http'
import { inferApiAccessLevel } from '@/lib/mcp-policy'

type PolicyMode = 'readonly' | 'standard' | 'full'

interface CloudMcpPolicy {
  enabled: boolean
  mode: PolicyMode
  allowed_services: string[]
  allow_apis: string[]
  deny_apis: string[]
  dry_run_only: boolean
  require_high_risk_confirmation: boolean
  expose_direct_tools: boolean
  env_id: string | null
  allowed_env_ids: string[]
}

interface PolicyCoverage {
  total_apis: number
  allowed_apis: number
  blocked_apis: number
  by_access_level: Record<string, { total: number; allowed: number }>
  by_service: Record<string, { total: number; allowed: number }>
  direct_tools_eligible: boolean
  direct_tools_count: number
  direct_tool_names: string[]
  max_direct_tools: number
}

interface SampleApiEntry {
  api_id: string
  name: string
  service: string
  command: string
  access_level: 'read' | 'write' | 'high_risk'
  matched_rule: string
}

interface ClientConfigs {
  stdio: Record<string, unknown>
  streamable_http: Record<string, unknown>
}

const DEFAULT_POLICY: CloudMcpPolicy = {
  enabled: true,
  mode: 'readonly',
  allowed_services: [],
  allow_apis: [],
  deny_apis: [],
  dry_run_only: false,
  require_high_risk_confirmation: true,
  expose_direct_tools: false,
  env_id: null,
  allowed_env_ids: [],
}

function normalizePolicy(raw: Partial<CloudMcpPolicy> | null | undefined): CloudMcpPolicy {
  return {
    ...DEFAULT_POLICY,
    ...(raw || {}),
    allowed_services: Array.isArray(raw?.allowed_services) ? raw.allowed_services : [],
    allow_apis: Array.isArray(raw?.allow_apis) ? raw.allow_apis : [],
    deny_apis: Array.isArray(raw?.deny_apis) ? raw.deny_apis : [],
    allowed_env_ids: Array.isArray(raw?.allowed_env_ids) ? raw.allowed_env_ids : [],
  }
}

const MODE_OPTIONS: Array<{
  id: PolicyMode
  title: string
  desc: string
  icon: React.ReactNode
}> = [
  {
    id: 'readonly',
    title: '只读模式 (readonly)',
    desc: '仅开放 Describe/Get/List/Search 等只读查询与预览，严禁一切写操作。',
    icon: <Lock className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />,
  },
  {
    id: 'standard',
    title: '标准写模式 (standard)',
    desc: '开放只读 + 常规写操作（配置/发送/创建），继续拦截高危删改封禁接口。',
    icon: <Shield className="h-4 w-4 text-blue-600 dark:text-blue-400" />,
  },
  {
    id: 'full',
    title: '完全模式 (full)',
    desc: '允许全部已配置服务接口，高危操作默认仍需调用方传入 confirm_high_risk=true。',
    icon: <Unlock className="h-4 w-4 text-amber-600 dark:text-amber-400" />,
  },
]

const ACCESS_BADGE: Record<string, { label: string; className: string }> = {
  read: {
    label: '只读',
    className:
      'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800',
  },
  write: {
    label: '写操作',
    className:
      'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/60 dark:text-blue-300 dark:border-blue-800',
  },
  high_risk: {
    label: '高危',
    className:
      'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/60 dark:text-rose-300 dark:border-rose-800',
  },
}

export const McpServerSettingsCard: React.FC = () => {
  const { showToast, apis, cloudServices, ensureAllApisLoaded } = useApiStore()
  const { environments } = useConfigStore()
  const services = cloudServices.length > 0 ? cloudServices : CLOUD_SERVICES

  const [policy, setPolicy] = useState<CloudMcpPolicy>(DEFAULT_POLICY)
  const [savedPolicyJson, setSavedPolicyJson] = useState<string>(JSON.stringify(DEFAULT_POLICY))
  const [coverage, setCoverage] = useState<PolicyCoverage | null>(null)
  const [clientConfigs, setClientConfigs] = useState<ClientConfigs | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [previewing, setPreviewing] = useState(false)

  const [allowInput, setAllowInput] = useState('')
  const [denyInput, setDenyInput] = useState('')
  const [apiSearch, setApiSearch] = useState('')
  const [apiServiceFilter, setApiServiceFilter] = useState<string>('all')
  const [apiAccessFilter, setApiAccessFilter] = useState<string>('all')
  const [configTab, setConfigTab] = useState<'stdio' | 'streamable_http'>('stdio')
  const [copiedConfig, setCopiedConfig] = useState(false)
  const [previewSamples, setPreviewSamples] = useState<Record<string, SampleApiEntry>>({})

  const dirty = JSON.stringify(policy) !== savedPolicyJson
  const lastSyncedPolicyJsonRef = useRef<string>('')
  const previewTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const previewAbortRef = useRef<AbortController | null>(null)
  const loadAbortRef = useRef<AbortController | null>(null)

  const loadPolicy = async () => {
    loadAbortRef.current?.abort()
    const controller = new AbortController()
    loadAbortRef.current = controller
    setLoading(true)
    try {
      const res = await fetch('/api/mcp-server/policy', { signal: controller.signal })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '读取 MCP Server 配置失败'))
      }
      const data = await res.json()
      if (controller.signal.aborted) return
      const normalized = normalizePolicy(data.policy)
      const normalizedJson = JSON.stringify(normalized)
      lastSyncedPolicyJsonRef.current = normalizedJson
      setPolicy(normalized)
      setSavedPolicyJson(normalizedJson)
      setCoverage(data.coverage)
      setClientConfigs(data.client_configs)
    } catch (e: any) {
      if (e?.name === 'AbortError' || controller.signal.aborted) return
      showToast({ type: 'error', message: e?.message || '读取 MCP Server 配置失败' })
    } finally {
      if (loadAbortRef.current === controller) {
        loadAbortRef.current = null
      }
      if (!controller.signal.aborted) {
        setLoading(false)
      }
    }
  }

  useEffect(() => {
    void loadPolicy()
    void ensureAllApisLoaded()
    return () => {
      loadAbortRef.current?.abort()
      previewAbortRef.current?.abort()
    }
  }, [])

  useEffect(() => {
    if (loading) return
    if (JSON.stringify(policy) === lastSyncedPolicyJsonRef.current) return
    if (previewTimerRef.current) clearTimeout(previewTimerRef.current)
    previewAbortRef.current?.abort()
    previewTimerRef.current = setTimeout(async () => {
      previewAbortRef.current?.abort()
      const controller = new AbortController()
      previewAbortRef.current = controller
      setPreviewing(true)
      try {
        const res = await fetch('/api/mcp-server/policy/preview', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(policy),
          signal: controller.signal,
        })
        if (!res.ok || controller.signal.aborted) return
        const data = await res.json()
        if (controller.signal.aborted) return
        setCoverage(data.coverage)
        setClientConfigs(data.client_configs)
        const nextMap: Record<string, SampleApiEntry> = {}
        for (const item of [...(data.allowed_sample || []), ...(data.blocked_sample || [])]) {
          nextMap[item.api_id] = item
        }
        setPreviewSamples(nextMap)
      } catch (e: any) {
        if (e?.name === 'AbortError') return
        // Ignore transient preview errors while typing
      } finally {
        if (previewAbortRef.current === controller) {
          previewAbortRef.current = null
          setPreviewing(false)
        }
      }
    }, 180)
    return () => {
      if (previewTimerRef.current) clearTimeout(previewTimerRef.current)
      previewAbortRef.current?.abort()
    }
  }, [policy, loading])

  const handleSave = async () => {
    setSaving(true)
    try {
      const res = await fetch('/api/mcp-server/policy', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(policy),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '保存 MCP Server 配置失败'))
      }
      const data = await res.json()
      const normalized = normalizePolicy(data.policy)
      const normalizedJson = JSON.stringify(normalized)
      lastSyncedPolicyJsonRef.current = normalizedJson
      setPolicy(normalized)
      setSavedPolicyJson(normalizedJson)
      setCoverage(data.coverage)
      setClientConfigs(data.client_configs)
      showToast({
        type: 'success',
        message: `MCP 网关配置已生效（当前开放 ${data.coverage?.allowed_apis ?? 0} 项接口）`,
      })
    } catch (e: any) {
      showToast({ type: 'error', message: e?.message || '保存失败' })
    } finally {
      setSaving(false)
    }
  }

  const toggleService = (serviceId: string) => {
    setPolicy((prev) => {
      const exists = prev.allowed_services.includes(serviceId)
      return {
        ...prev,
        allowed_services: exists
          ? prev.allowed_services.filter((s) => s !== serviceId)
          : [...prev.allowed_services, serviceId],
      }
    })
  }

  const toggleAllowedEnv = (envId: string) => {
    setPolicy((prev) => {
      const exists = prev.allowed_env_ids.includes(envId)
      return {
        ...prev,
        allowed_env_ids: exists
          ? prev.allowed_env_ids.filter((id) => id !== envId)
          : [...prev.allowed_env_ids, envId],
      }
    })
  }

  const addPattern = (field: 'allow_apis' | 'deny_apis', raw: string) => {
    const clean = raw.trim()
    if (!clean) return
    setPolicy((prev) => {
      if (prev[field].some((p) => p.toLowerCase() === clean.toLowerCase())) return prev
      return { ...prev, [field]: [...prev[field], clean] }
    })
    if (field === 'allow_apis') setAllowInput('')
    else setDenyInput('')
  }

  const removePattern = (field: 'allow_apis' | 'deny_apis', pattern: string) => {
    setPolicy((prev) => ({
      ...prev,
      [field]: prev[field].filter((p) => p !== pattern),
    }))
  }

  const filteredCatalogApis = useMemo(() => {
    const q = apiSearch.trim().toLowerCase()
    return apis
      .filter((api) => {
        const st = (api.service_type || 'im').toLowerCase()
        if (apiServiceFilter !== 'all' && st !== apiServiceFilter) return false
        const inferredLevel = inferApiAccessLevel(api, previewSamples[api.api_id]?.access_level)
        if (apiAccessFilter !== 'all' && inferredLevel !== apiAccessFilter) return false
        if (!q) return true
        return (
          api.api_id.toLowerCase().includes(q) ||
          (api.command || '').toLowerCase().includes(q) ||
          (api.name || '').toLowerCase().includes(q)
        )
      })
      .slice(0, 60)
  }, [apis, apiSearch, apiServiceFilter, apiAccessFilter, previewSamples])

  const snippetText = useMemo(() => {
    if (!clientConfigs) return '{}'
    const payload =
      configTab === 'stdio' ? clientConfigs.stdio : clientConfigs.streamable_http
    return JSON.stringify(payload, null, 2)
  }, [clientConfigs, configTab])

  const handleCopySnippet = async () => {
    const ok = await copyText(snippetText)
    if (!ok) {
      showToast({ type: 'error', message: '复制失败，请手动选中复制' })
      return
    }
    setCopiedConfig(true)
    setTimeout(() => setCopiedConfig(false), 1800)
    showToast({ type: 'success', message: '已复制客户端 MCP 配置' })
  }

  if (loading) {
    return (
      <div className="flex-1 flex items-center justify-center p-12 text-xs text-slate-500">
        <RefreshCw className="h-4 w-4 animate-spin mr-2 text-blue-500" />
        正在加载 MCP Server 权限策略...
      </div>
    )
  }

  return (
    <div className="flex-1 overflow-y-auto p-4 sm:p-6 space-y-5 bg-slate-50/40 dark:bg-slate-950/60">
      {/* Header Summary + Save */}
      <div className="flex flex-wrap items-center justify-between gap-3 bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-4 shadow-2xs">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <Server className="h-4 w-4 text-blue-600 dark:text-blue-400" />
            <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
              腾讯云调用 MCP Server（独立进程 + /mcp 挂载网关）
            </h3>
            <Badge
              variant="outline"
              className={
                policy.enabled
                  ? 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800'
                  : 'bg-slate-100 text-slate-500 border-slate-200 dark:bg-slate-800 dark:text-slate-400'
              }
            >
              {policy.enabled ? '已启用' : '已停用'}
            </Badge>
          </div>
          <p className="text-xs text-slate-500 dark:text-slate-400">
            脱离内置 smolagents 运行时，直接向 Claude Code / Cursor / Codex 等任意本地智能体开放受控腾讯云调用能力。
          </p>
        </div>

        <div className="flex items-center gap-2">
          <label className="flex items-center gap-2 text-xs font-medium text-slate-700 dark:text-slate-300 mr-2 cursor-pointer">
            <input
              type="checkbox"
              checked={policy.enabled}
              onChange={(e) => setPolicy((p) => ({ ...p, enabled: e.target.checked }))}
              className="rounded border-slate-300 text-blue-600 focus:ring-blue-500"
            />
            <span>开启网关</span>
          </label>
          <Button
            variant="outline"
            size="sm"
            onClick={() => void loadPolicy()}
            disabled={saving}
            className="h-8 text-xs gap-1 cursor-pointer"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>重置</span>
          </Button>
          <Button
            size="sm"
            onClick={() => void handleSave()}
            disabled={saving || !dirty}
            className="h-8 text-xs gap-1.5 bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
          >
            <Save className="h-3.5 w-3.5" />
            <span>{saving ? '保存中...' : '保存并热更新'}</span>
          </Button>
        </div>
      </div>

      {/* Live Coverage Bar */}
      {coverage && (
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          <Card className="dark:bg-slate-900 border-slate-200 dark:border-slate-800 shadow-2xs">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-slate-500">当前策略开放接口</div>
              <div className="text-lg font-bold text-slate-900 dark:text-slate-100 font-mono mt-0.5">
                {coverage.allowed_apis} <span className="text-xs font-normal text-slate-400">/ {coverage.total_apis}</span>
              </div>
              {previewing && <div className="text-[10px] text-blue-500 mt-0.5">实时计算中...</div>}
            </CardContent>
          </Card>
          <Card className="dark:bg-slate-900 border-slate-200 dark:border-slate-800 shadow-2xs">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-slate-500">只读查询接口</div>
              <div className="text-lg font-bold text-emerald-600 dark:text-emerald-400 font-mono mt-0.5">
                {coverage.by_access_level?.read?.allowed ?? 0}
                <span className="text-xs font-normal text-slate-400"> / {coverage.by_access_level?.read?.total ?? 0}</span>
              </div>
            </CardContent>
          </Card>
          <Card className="dark:bg-slate-900 border-slate-200 dark:border-slate-800 shadow-2xs">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-slate-500">常规写接口</div>
              <div className="text-lg font-bold text-blue-600 dark:text-blue-400 font-mono mt-0.5">
                {coverage.by_access_level?.write?.allowed ?? 0}
                <span className="text-xs font-normal text-slate-400"> / {coverage.by_access_level?.write?.total ?? 0}</span>
              </div>
            </CardContent>
          </Card>
          <Card className="dark:bg-slate-900 border-slate-200 dark:border-slate-800 shadow-2xs">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-slate-500">高危破坏性接口</div>
              <div className="text-lg font-bold text-rose-600 dark:text-rose-400 font-mono mt-0.5">
                {coverage.by_access_level?.high_risk?.allowed ?? 0}
                <span className="text-xs font-normal text-slate-400"> / {coverage.by_access_level?.high_risk?.total ?? 0}</span>
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* Mode Selection & Guardrails */}
      <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
        {MODE_OPTIONS.map((opt) => {
          const active = policy.mode === opt.id
          return (
            <button
              key={opt.id}
              type="button"
              onClick={() => setPolicy((p) => ({ ...p, mode: opt.id }))}
              className={`text-left rounded-2xl border p-4 transition-all cursor-pointer ${
                active
                  ? 'border-blue-500 bg-blue-50/70 dark:bg-blue-950/30 ring-2 ring-blue-500/20'
                  : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-slate-300'
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 font-bold text-xs text-slate-900 dark:text-slate-100">
                  {opt.icon}
                  <span>{opt.title}</span>
                </div>
                {active && <Check className="h-4 w-4 text-blue-600 dark:text-blue-400" />}
              </div>
              <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-2 leading-relaxed">
                {opt.desc}
              </p>
            </button>
          )
        })}
      </div>

      {/* Execution Guardrails + Service Scope + Environment */}
      <Card className="dark:bg-slate-900 border-slate-200 dark:border-slate-800 shadow-2xs">
        <CardHeader className="pb-3 pt-4 px-5">
          <CardTitle className="text-sm font-bold">安全护栏、服务范围与凭据环境</CardTitle>
          <CardDescription className="text-xs">
            可限制仅暴露特定云服务或强制 Preview-Only，并支持 ≤ {coverage?.max_direct_tools ?? 20} 个白名单接口展开为独立 MCP 工具。
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4 px-5 pb-5">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            <label className="flex items-start gap-2.5 p-3 rounded-xl border border-slate-200 dark:border-slate-800 cursor-pointer">
              <input
                type="checkbox"
                checked={policy.dry_run_only}
                onChange={(e) => setPolicy((p) => ({ ...p, dry_run_only: e.target.checked }))}
                className="mt-0.5 rounded border-slate-300 text-blue-600"
              />
              <div>
                <div className="text-xs font-semibold flex items-center gap-1">
                  <Eye className="h-3.5 w-3.5 text-blue-500" />
                  <span>强制仅预览 (dry_run_only)</span>
                </div>
                <div className="text-[11px] text-slate-500 mt-0.5">
                  所有 invoke_cloud_api 请求只组装参数并返回脱敏预览，不真实发出。
                </div>
              </div>
            </label>

            <label className="flex items-start gap-2.5 p-3 rounded-xl border border-slate-200 dark:border-slate-800 cursor-pointer">
              <input
                type="checkbox"
                checked={policy.require_high_risk_confirmation}
                onChange={(e) =>
                  setPolicy((p) => ({ ...p, require_high_risk_confirmation: e.target.checked }))
                }
                className="mt-0.5 rounded border-slate-300 text-blue-600"
              />
              <div>
                <div className="text-xs font-semibold flex items-center gap-1">
                  <ShieldAlert className="h-3.5 w-3.5 text-rose-500" />
                  <span>高危操作显式确认</span>
                </div>
                <div className="text-[11px] text-slate-500 mt-0.5">
                  在 full 模式下，调用高危接口必须显式传入 confirm_high_risk=true。
                </div>
              </div>
            </label>

            <label className="flex items-start gap-2.5 p-3 rounded-xl border border-slate-200 dark:border-slate-800 cursor-pointer">
              <input
                type="checkbox"
                checked={policy.expose_direct_tools}
                onChange={(e) =>
                  setPolicy((p) => ({ ...p, expose_direct_tools: e.target.checked }))
                }
                className="mt-0.5 rounded border-slate-300 text-blue-600"
              />
              <div>
                <div className="text-xs font-semibold flex items-center gap-1">
                  <Terminal className="h-3.5 w-3.5 text-purple-500" />
                  <span>展开白名单为独立工具 (≤20)</span>
                </div>
                <div className="text-[11px] text-slate-500 mt-0.5">
                  当白名单精确命中 ≤ 20 项时，额外暴露 tc_&lt;api_id&gt; 独立工具。
                  {policy.expose_direct_tools && coverage && (
                    <span className="block font-mono text-blue-600 dark:text-blue-400 mt-0.5">
                      当前命中：{coverage.direct_tools_count} 项
                    </span>
                  )}
                </div>
              </div>
            </label>
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 pt-2 border-t border-slate-100 dark:border-slate-800">
            <div>
              <div className="text-xs font-semibold text-slate-700 dark:text-slate-300 mb-2">
                允许的云服务（全部不选 = 开放全部服务）
              </div>
              <div className="flex flex-wrap gap-2">
                {services.map((srv) => {
                  const selected = policy.allowed_services.includes(srv.id)
                  return (
                    <button
                      key={srv.id}
                      type="button"
                      onClick={() => toggleService(srv.id)}
                      className={`px-3 py-1.5 rounded-lg text-xs font-medium border transition-colors cursor-pointer ${
                        selected
                          ? 'bg-blue-600 text-white border-blue-600'
                          : 'bg-white dark:bg-slate-950 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700 hover:border-blue-400'
                      }`}
                    >
                      {srv.name} ({srv.tag})
                    </button>
                  )
                })}
                {policy.allowed_services.length > 0 && (
                  <button
                    type="button"
                    onClick={() => setPolicy((p) => ({ ...p, allowed_services: [] }))}
                    className="px-2.5 py-1.5 rounded-lg text-xs text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 cursor-pointer"
                  >
                    清空 (允许全部)
                  </button>
                )}
              </div>
            </div>

            <div>
              <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-2">
                绑定云凭据环境（可选）
              </label>
              <select
                value={policy.env_id || ''}
                onChange={(e) => setPolicy((p) => ({ ...p, env_id: e.target.value || null }))}
                className="w-full h-9 rounded-md border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 text-xs text-slate-800 dark:text-slate-200"
              >
                <option value="">跟随系统当前全局生效环境</option>
                {environments.map((env) => (
                  <option key={env.id} value={env.id}>
                    {env.name} [{env.tag || 'ENV'}] ({env.id})
                  </option>
                ))}
              </select>
              <div className="mt-3">
                <div className="text-[11px] font-medium text-slate-600 dark:text-slate-400 mb-1.5">
                  允许调用方按需切换的环境白名单（留空 = 仅限上述默认环境或全局环境）
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {environments.map((env) => {
                    const selected = policy.allowed_env_ids.includes(env.id)
                    return (
                      <button
                        key={env.id}
                        type="button"
                        onClick={() => toggleAllowedEnv(env.id)}
                        className={`px-2.5 py-1 rounded-md text-[11px] font-medium border transition-colors cursor-pointer ${
                          selected
                            ? 'bg-blue-600 text-white border-blue-600'
                            : 'bg-white dark:bg-slate-950 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700 hover:border-blue-400'
                        }`}
                      >
                        {env.name} ({env.id})
                      </button>
                    )
                  })}
                  {policy.allowed_env_ids.length > 0 && (
                    <button
                      type="button"
                      onClick={() => setPolicy((p) => ({ ...p, allowed_env_ids: [] }))}
                      className="px-2 py-1 rounded-md text-[11px] text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 cursor-pointer"
                    >
                      清空
                    </button>
                  )}
                </div>
              </div>
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Fine-grained Allow / Deny API Picker */}
      <Card className="dark:bg-slate-900 border-slate-200 dark:border-slate-800 shadow-2xs">
        <CardHeader className="pb-3 pt-4 px-5">
          <CardTitle className="text-sm font-bold">细粒度 API 白名单 / 黑名单控制</CardTitle>
          <CardDescription className="text-xs">
            支持通配符（例如 <code className="font-mono">live/Describe*</code>、<code className="font-mono">group_open_http_svc/get_*</code>）或从下方全量目录勾选；黑名单优先级始终高于白名单。
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4 px-5 pb-5">
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {/* Allowlist */}
            <div className="space-y-2">
              <div className="text-xs font-semibold text-emerald-700 dark:text-emerald-400">
                白名单 allow_apis（留空 = 按上方模式放行）
              </div>
              <div className="flex gap-2">
                <Input
                  value={allowInput}
                  onChange={(e) => setAllowInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      addPattern('allow_apis', allowInput)
                    }
                  }}
                  placeholder="输入接口 ID/命令/通配符，回车添加"
                  className="h-8 text-xs font-mono"
                />
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => addPattern('allow_apis', allowInput)}
                  className="h-8 px-2.5 text-xs cursor-pointer"
                >
                  <Plus className="h-3.5 w-3.5" />
                </Button>
              </div>
              <div className="flex flex-wrap gap-1.5 min-h-[28px]">
                {policy.allow_apis.length === 0 ? (
                  <span className="text-[11px] text-slate-400">未限制白名单，将由模式策略决定。</span>
                ) : (
                  policy.allow_apis.map((pat) => (
                    <span
                      key={pat}
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-emerald-50 dark:bg-emerald-950/60 border border-emerald-200 dark:border-emerald-800 text-[11px] font-mono text-emerald-800 dark:text-emerald-300"
                    >
                      {pat}
                      <button
                        type="button"
                        onClick={() => removePattern('allow_apis', pat)}
                        className="hover:text-rose-600 cursor-pointer"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </span>
                  ))
                )}
              </div>
            </div>

            {/* Denylist */}
            <div className="space-y-2">
              <div className="text-xs font-semibold text-rose-700 dark:text-rose-400">
                黑名单 deny_apis（始终拒绝）
              </div>
              <div className="flex gap-2">
                <Input
                  value={denyInput}
                  onChange={(e) => setDenyInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      addPattern('deny_apis', denyInput)
                    }
                  }}
                  placeholder="输入禁用接口 ID/通配符，回车添加"
                  className="h-8 text-xs font-mono"
                />
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => addPattern('deny_apis', denyInput)}
                  className="h-8 px-2.5 text-xs cursor-pointer"
                >
                  <Plus className="h-3.5 w-3.5" />
                </Button>
              </div>
              <div className="flex flex-wrap gap-1.5 min-h-[28px]">
                {policy.deny_apis.length === 0 ? (
                  <span className="text-[11px] text-slate-400">暂无黑名单规则。</span>
                ) : (
                  policy.deny_apis.map((pat) => (
                    <span
                      key={pat}
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-rose-50 dark:bg-rose-950/60 border border-rose-200 dark:border-rose-800 text-[11px] font-mono text-rose-800 dark:text-rose-300"
                    >
                      {pat}
                      <button
                        type="button"
                        onClick={() => removePattern('deny_apis', pat)}
                        className="hover:text-rose-600 cursor-pointer"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </span>
                  ))
                )}
              </div>
            </div>
          </div>

          {/* Searchable API Picker */}
          <div className="pt-3 border-t border-slate-100 dark:border-slate-800 space-y-2.5">
            <div className="flex flex-wrap items-center gap-2">
              <div className="relative flex-1 min-w-[200px]">
                <Search className="h-3.5 w-3.5 text-slate-400 absolute left-2.5 top-2.5" />
                <Input
                  value={apiSearch}
                  onChange={(e) => setApiSearch(e.target.value)}
                  placeholder="搜索任意云接口名称、Action 或路径快速添加..."
                  className="h-8 pl-8 text-xs"
                />
              </div>
              <select
                value={apiServiceFilter}
                onChange={(e) => setApiServiceFilter(e.target.value)}
                className="h-8 rounded-md border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 px-2.5 text-xs"
              >
                <option value="all">全部服务</option>
                {services.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
              </select>
              <select
                value={apiAccessFilter}
                onChange={(e) => setApiAccessFilter(e.target.value)}
                className="h-8 rounded-md border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 px-2.5 text-xs"
              >
                <option value="all">全部风险级别</option>
                <option value="read">只读</option>
                <option value="write">写操作</option>
                <option value="high_risk">高危</option>
              </select>
            </div>

            <div className="max-h-64 overflow-y-auto rounded-xl border border-slate-200 dark:border-slate-800 divide-y divide-slate-100 dark:divide-slate-800">
              {filteredCatalogApis.map((api) => {
                const sample = previewSamples[api.api_id]
                const lvl = inferApiAccessLevel(api, sample?.access_level)
                const badge = ACCESS_BADGE[lvl] || ACCESS_BADGE.write
                const inAllow = policy.allow_apis.includes(api.api_id)
                const inDeny = policy.deny_apis.includes(api.api_id)
                return (
                  <div
                    key={api.api_id}
                    className="flex items-center justify-between gap-3 px-3 py-2 bg-white dark:bg-slate-900 hover:bg-slate-50 dark:hover:bg-slate-800/60"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className="text-xs font-semibold text-slate-800 dark:text-slate-200 truncate">
                          {api.name}
                        </span>
                        <span className={`px-1.5 py-0.2 rounded text-[10px] font-medium border ${badge.className}`}>
                          {badge.label}
                        </span>
                        <span className="text-[10px] font-mono text-slate-400">
                          {(api.service_type || 'im').toUpperCase()}
                        </span>
                      </div>
                      <div className="text-[11px] font-mono text-slate-500 truncate mt-0.5">
                        {api.api_id} · {api.command}
                      </div>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      <Button
                        type="button"
                        size="sm"
                        variant={inAllow ? 'default' : 'outline'}
                        onClick={() =>
                          inAllow
                            ? removePattern('allow_apis', api.api_id)
                            : addPattern('allow_apis', api.api_id)
                        }
                        className="h-7 px-2 text-[11px] cursor-pointer"
                      >
                        {inAllow ? '已在白名单' : '+ 白名单'}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant={inDeny ? 'destructive' : 'outline'}
                        onClick={() =>
                          inDeny
                            ? removePattern('deny_apis', api.api_id)
                            : addPattern('deny_apis', api.api_id)
                        }
                        className="h-7 px-2 text-[11px] cursor-pointer"
                      >
                        {inDeny ? '已在黑名单' : '禁用'}
                      </Button>
                    </div>
                  </div>
                )
              })}
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Client Snippets */}
      {clientConfigs && (
        Object.keys(clientConfigs.stdio || {}).length > 0 ||
        Object.keys(clientConfigs.streamable_http || {}).length > 0
      ) && (
      <Card className="dark:bg-slate-900 border-slate-200 dark:border-slate-800 shadow-2xs">
        <CardHeader className="pb-3 pt-4 px-5 flex flex-row items-center justify-between gap-3">
          <div>
            <CardTitle className="text-sm font-bold">本地智能体接入配置示例</CardTitle>
            <CardDescription className="text-xs">
              可用于 Claude Code / Cursor / Codex / Antigravity，独立于平台内置 Agent 运行。
            </CardDescription>
          </div>
          <div className="flex items-center gap-2">
            <div className="flex rounded-lg border border-slate-200 dark:border-slate-700 p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setConfigTab('stdio')}
                className={`px-2.5 py-1 rounded-md cursor-pointer ${
                  configTab === 'stdio'
                    ? 'bg-blue-600 text-white font-semibold'
                    : 'text-slate-600 dark:text-slate-300'
                }`}
              >
                独立进程 (stdio)
              </button>
              <button
                type="button"
                onClick={() => setConfigTab('streamable_http')}
                className={`px-2.5 py-1 rounded-md cursor-pointer ${
                  configTab === 'streamable_http'
                    ? 'bg-blue-600 text-white font-semibold'
                    : 'text-slate-600 dark:text-slate-300'
                }`}
              >
                HTTP 挂载 (/mcp)
              </button>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void handleCopySnippet()}
              className="h-8 text-xs gap-1 cursor-pointer"
            >
              {copiedConfig ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
              <span>{copiedConfig ? '已复制' : '复制 JSON'}</span>
            </Button>
          </div>
        </CardHeader>
        <CardContent className="px-5 pb-5">
          <pre className="p-3.5 rounded-xl bg-slate-950 text-slate-100 text-xs font-mono overflow-x-auto leading-relaxed">
            {snippetText}
          </pre>
        </CardContent>
      </Card>
      )}
    </div>
  )
}
