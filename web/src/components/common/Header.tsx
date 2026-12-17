import React, { useEffect, useState, useRef } from 'react'
import {
  Terminal,
  Layers,
  History,
  Settings,
  ShieldCheck,
  Activity,
  RefreshCw,
  ExternalLink,
  CheckCircle2,
  AlertCircle,
  ChevronDown,
  Check,
  Server,
  Tag,
  Sliders,
  BookOpen,
  Sun,
  Moon,
  Bot,
  Sparkles,
  MessageSquare,
  Video,
  Globe,
  Search,
  X,
  Link2,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { useConfigStore, Environment } from '@/stores/configStore'
import { useApiStore, CLOUD_SERVICES, CloudService } from '@/stores/apiStore'
import { useThemeStore } from '@/stores/themeStore'
import { getServiceBadgeClasses } from '@/lib/defaults'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'

export function isProductionEnvTag(tag?: string, name?: string): boolean {
  const upperTag = (tag || '').trim().toUpperCase()
  if (upperTag === 'PROD' || upperTag === 'PRODUCTION') return true
  const rawName = (name || '').trim()
  return rawName.includes('生产') || rawName.includes('正式')
}

function getBaseUrlHost(rawUrl?: string): string {
  const trimmed = (rawUrl || '').trim()
  if (!trimmed) return '未配置地址'
  try {
    return new URL(trimmed).host || trimmed
  } catch {
    return trimmed
  }
}

interface HeaderProps {
  activeTab: 'sandbox' | 'docs' | 'batch' | 'agent' | 'settings'
  setActiveTab: (tab: 'sandbox' | 'docs' | 'batch' | 'agent' | 'settings') => void
  onPrefetchTab?: (tab: 'sandbox' | 'docs' | 'batch' | 'agent' | 'settings') => void
}

export const getTagBadgeStyle = (tag: string) => {
  const upper = (tag || '').toUpperCase()
  if (upper === 'PROD' || upper.includes('生产') || upper.includes('正式')) {
    return 'bg-rose-50 dark:bg-rose-950/60 text-rose-700 dark:text-rose-400 border-rose-200 dark:border-rose-800'
  }
  if (upper === 'DEV' || upper.includes('开发') || upper.includes('沙箱')) {
    return 'bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-400 border-emerald-200 dark:border-emerald-800'
  }
  if (upper === 'TEST' || upper.includes('测试')) {
    return 'bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-400 border-blue-200 dark:border-blue-800'
  }
  if (upper === 'STAGE' || upper === 'STAGING' || upper === 'PRE' || upper === 'UAT' || upper.includes('预发') || upper.includes('验收')) {
    return 'bg-amber-50 dark:bg-amber-950/60 text-amber-700 dark:text-amber-400 border-amber-200 dark:border-amber-800'
  }
  return 'bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-700'
}

export const Header: React.FC<HeaderProps> = ({ activeTab, setActiveTab, onPrefetchTab }) => {
  const {
    environments,
    activeEnvId,
    activeEnv,
    fetchEnvironments,
    switchEnvironment,
    isTesting,
    testResult,
    testConnection,
  } = useConfigStore()

  const { apis, activeServiceId, setActiveServiceId, showToast, cloudServices, fetchServices, fetchApis, loadedServices } = useApiStore()
  const availableServices = (cloudServices && cloudServices.length > 0) ? cloudServices : CLOUD_SERVICES
  const { isDark, toggleTheme } = useThemeStore()
  const [isEnvMenuOpen, setIsEnvMenuOpen] = useState(false)
  const [isOpenApiEnvMenuOpen, setIsOpenApiEnvMenuOpen] = useState(false)
  const [isSwitchingOpenApiEnv, setIsSwitchingOpenApiEnv] = useState(false)
  const [isServiceMenuOpen, setIsServiceMenuOpen] = useState(false)
  const [serviceSearch, setServiceSearch] = useState('')
  const [openApiGroupFilter, setOpenApiGroupFilter] = useState<string>('__all__')
  const [isTestingOpenApi, setIsTestingOpenApi] = useState(false)
  const [openApiTestResults, setOpenApiTestResults] = useState<Record<string, { is_ok: boolean; cost_ms?: number }>>({})
  const [isSyncingOpenApi, setIsSyncingOpenApi] = useState(false)
  const [pendingProdSwitch, setPendingProdSwitch] = useState<{
    kind: 'tencent' | 'openapi'
    service?: CloudService
    envId: string
    envName: string
    envTag?: string
    detail?: string
  } | null>(null)
  const envMenuRef = useRef<HTMLDivElement>(null)
  const openApiEnvMenuRef = useRef<HTMLDivElement>(null)
  const serviceMenuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    fetchEnvironments()
  }, [fetchEnvironments])

  // Close dropdowns on outside click
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (envMenuRef.current && !envMenuRef.current.contains(event.target as Node)) {
        setIsEnvMenuOpen(false)
      }
      if (openApiEnvMenuRef.current && !openApiEnvMenuRef.current.contains(event.target as Node)) {
        setIsOpenApiEnvMenuOpen(false)
      }
      if (serviceMenuRef.current && !serviceMenuRef.current.contains(event.target as Node)) {
        setIsServiceMenuOpen(false)
        setServiceSearch('')
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [])

  const getServiceApiCount = (s: CloudService) => {
    const loadedCount = apis.filter((a) => (a.service_type || 'im') === s.id).length
    if (loadedServices[s.id] && loadedCount > 0) return loadedCount
    return s.api_count ?? loadedCount
  }

  const activeService = availableServices.find((s) => s.id === activeServiceId) || availableServices[0]
  const isOpenApiActive = activeService.protocol === 'openapi'
  const serviceApisCount = getServiceApiCount(activeService)
  const openApiTestStatus = openApiTestResults[activeService.id]

  const allOpenApiServices = availableServices.filter((s) => s.protocol === 'openapi')
  const openApiGroups = Array.from(
    new Set(allOpenApiServices.map((s) => (s.businessGroup || '').trim()).filter(Boolean))
  )
  const hasUngroupedOpenApi = allOpenApiServices.some((s) => !(s.businessGroup || '').trim())

  const filteredServices = availableServices.filter((service) => {
    const q = serviceSearch.trim().toLowerCase()
    if (!q) return true
    return [
      service.id,
      service.name,
      service.shortName,
      service.tag,
      service.description,
      service.baseUrl,
      service.businessGroup,
      ...(service.tags || []),
    ]
      .filter(Boolean)
      .some((val) => String(val).toLowerCase().includes(q))
  })
  const tencentServices = filteredServices.filter((s) => s.protocol !== 'openapi')
  const openApiServicesMatched = filteredServices.filter((s) => s.protocol === 'openapi')
  const openApiServices = openApiServicesMatched.filter((s) => {
    if (openApiGroupFilter === '__all__') return true
    const grp = (s.businessGroup || '').trim()
    if (openApiGroupFilter === '__ungrouped__') return !grp
    return grp === openApiGroupFilter
  })
  const hasAnyOpenApi = allOpenApiServices.length > 0
  const showServiceSearch = availableServices.length >= 4 || hasAnyOpenApi

  const commitOpenApiEnvSwitch = async (service: CloudService, envId: string) => {
    if (isSwitchingOpenApiEnv) return
    setIsSwitchingOpenApiEnv(true)
    try {
      const res = await fetch(
        `/api/openapi/services/${encodeURIComponent(service.id)}/environments/${encodeURIComponent(envId)}/activate`,
        { method: 'POST' }
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        showToast({ type: 'error', message: data.detail || '切换内部服务环境失败' }, 4000)
        return
      }
      await fetchServices()
      setOpenApiTestResults((prev) => {
        const next = { ...prev }
        delete next[service.id]
        return next
      })
      const targetEnv = service.environments?.find((e) => e.id === envId)
      setIsOpenApiEnvMenuOpen(false)
      showToast({
        type: 'success',
        message: `已切换「${service.shortName || service.name}」环境至「${targetEnv?.name || envId}」`,
      }, 3500)
    } catch (e: any) {
      showToast({ type: 'error', message: e?.message || '切换环境请求失败' }, 4000)
    } finally {
      setIsSwitchingOpenApiEnv(false)
    }
  }

  const handleSelectOpenApiEnv = async (service: CloudService, envId: string) => {
    if (isSwitchingOpenApiEnv) return
    if (envId === (service.activeEnvId || 'default')) {
      setIsOpenApiEnvMenuOpen(false)
      return
    }
    const targetEnv = service.environments?.find((e) => e.id === envId)
    if (isProductionEnvTag(targetEnv?.tag, targetEnv?.name)) {
      setIsOpenApiEnvMenuOpen(false)
      setPendingProdSwitch({
        kind: 'openapi',
        service,
        envId,
        envName: targetEnv?.name || envId,
        envTag: targetEnv?.tag || 'PROD',
        detail: targetEnv?.base_url ? getBaseUrlHost(targetEnv.base_url) : undefined,
      })
      return
    }
    await commitOpenApiEnvSwitch(service, envId)
  }

  const handleSelectService = (serviceId: string) => {
    setIsServiceMenuOpen(false)
    setServiceSearch('')
    if (serviceId === activeServiceId) {
      return
    }
    const target = availableServices.find((s) => s.id === serviceId)
    setActiveServiceId(serviceId)
    showToast({
      type: 'success',
      message: `已切换全局业务至「${target?.name || serviceId}」`,
    }, 3000)
  }

  const handleTestOpenApiConnection = async (service: CloudService) => {
    if (isTestingOpenApi) return
    setIsTestingOpenApi(true)
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(service.id)}/test`, {
        method: 'POST',
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        setOpenApiTestResults((prev) => ({ ...prev, [service.id]: { is_ok: false } }))
        showToast({ type: 'error', message: data.detail || data.message || '连通性测试失败' }, 4000)
        return
      }
      const ok = Boolean(data.is_ok)
      const costMs = typeof data.cost_ms === 'number' ? data.cost_ms : undefined
      setOpenApiTestResults((prev) => ({ ...prev, [service.id]: { is_ok: ok, cost_ms: costMs } }))
      showToast({
        type: ok ? 'success' : 'error',
        message: ok
          ? `${service.name} 连通正常${costMs !== undefined ? ` (${costMs}ms)` : ''}`
          : `${service.name} 连通异常：${data.message || `HTTP ${data.http_status || '未知'}`}`,
      }, 4000)
    } catch (e: any) {
      setOpenApiTestResults((prev) => ({ ...prev, [service.id]: { is_ok: false } }))
      showToast({ type: 'error', message: e?.message || '网络异常，无法测试连通性' }, 4000)
    } finally {
      setIsTestingOpenApi(false)
    }
  }

  const handleSyncOpenApiSpec = async (service: CloudService) => {
    if (isSyncingOpenApi) return
    if (!service.docUrl) {
      showToast({
        type: 'info',
        message: '该服务通过本地文件导入，请前往「环境配置」上传新文档更新。',
        actionLabel: '前往配置',
        onAction: () => setActiveTab('settings'),
      }, 5000)
      return
    }
    setIsSyncingOpenApi(true)
    try {
      const res = await fetch(`/api/openapi/services/${encodeURIComponent(service.id)}/sync`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        showToast({ type: 'error', message: data.detail || 'OpenAPI 同步失败' }, 4000)
        return
      }
      await Promise.all([fetchServices(), fetchApis()])
      const diff = data.diff || {}
      showToast({
        type: 'success',
        message: `${service.name} Spec 同步完成：新增 ${diff.added ?? 0} / 更新 ${diff.updated ?? 0}，保留高危标记 ${diff.preserved_high_risk ?? 0} 条`,
      }, 4500)
    } catch (e: any) {
      showToast({ type: 'error', message: e?.message || 'OpenAPI 同步失败' }, 4000)
    } finally {
      setIsSyncingOpenApi(false)
    }
  }

  const commitTencentEnvSwitch = async (envId: string, envName: string) => {
    const ok = await switchEnvironment(envId)
    setIsEnvMenuOpen(false)
    if (ok) {
      showToast({
        type: 'success',
        message: `已切换全局运行环境至「${envName}」`,
      }, 3500)
    }
  }

  const handleSelectEnv = async (envId: string) => {
    if (envId === activeEnvId) {
      setIsEnvMenuOpen(false)
      return
    }
    const target = environments.find((e) => e.id === envId)
    const envName = target?.name || '指定环境'
    if (isProductionEnvTag(target?.tag, target?.name)) {
      setIsEnvMenuOpen(false)
      setPendingProdSwitch({
        kind: 'tencent',
        envId,
        envName,
        envTag: target?.tag || 'PROD',
        detail: target?.sdkappid ? `AppID: ${target.sdkappid}` : undefined,
      })
      return
    }
    await commitTencentEnvSwitch(envId, envName)
  }

  return (
    <header className="sticky top-0 z-40 flex h-14 w-full items-center justify-between border-b border-slate-200/80 dark:border-slate-800 bg-white/95 dark:bg-slate-900/95 px-3 sm:px-5 backdrop-blur-md transition-colors gap-2">
      {/* Brand logo & Workspace/Service Switcher Dropdown */}
      <div className="relative shrink-0" ref={serviceMenuRef}>
        <button
          type="button"
          onClick={() => {
            const next = !isServiceMenuOpen
            setIsServiceMenuOpen(next)
            if (!next) setServiceSearch('')
          }}
          className="group flex items-center gap-2 sm:gap-2.5 px-2 py-1 -ml-1 rounded-xl hover:bg-slate-100/90 dark:hover:bg-slate-800/80 transition-all cursor-pointer text-left border border-transparent hover:border-slate-200/80 dark:hover:border-slate-750"
          title="点击切换当前业务工作台（腾讯云原生服务 / OpenAPI 内部业务）"
        >
          {/* Logo App Icon with dynamic gradient */}
          <div
            className={`flex h-8 w-8 sm:h-9 sm:w-9 items-center justify-center rounded-xl text-white shadow-md shrink-0 transition-transform group-hover:scale-105 ${
              isOpenApiActive || activeService.badgeColor === 'purple'
                ? 'bg-gradient-to-tr from-purple-600 to-violet-600 shadow-purple-500/20'
                : activeService.badgeColor === 'emerald'
                ? 'bg-gradient-to-tr from-emerald-600 to-teal-600 shadow-emerald-500/20'
                : 'bg-gradient-to-tr from-blue-600 to-indigo-600 shadow-blue-500/20'
            }`}
          >
            {isOpenApiActive ? (
              <Globe className="h-4 w-4 sm:h-5 sm:w-5" />
            ) : activeService.iconName === 'video' ? (
              <Video className="h-4 w-4 sm:h-5 sm:w-5" />
            ) : (
              <Terminal className="h-4 w-4 sm:h-5 sm:w-5" />
            )}
          </div>

          {/* Title, Badge & Dropdown Chevron */}
          <div className="min-w-0">
            <div className="flex items-center gap-1.5 sm:gap-2">
              <span className="text-xs sm:text-sm font-bold tracking-tight text-slate-900 dark:text-slate-100 whitespace-nowrap">
                TC Studio
              </span>
              <span className="hidden md:inline text-xs font-semibold text-slate-500 dark:text-slate-400">
                · {activeService.shortName || activeService.name}
              </span>
              <Badge
                variant="secondary"
                className={`font-mono text-[9px] px-1.5 py-0 border ${getServiceBadgeClasses(activeService.badgeColor)}`}
              >
                {activeService.tag}
              </Badge>
              <ChevronDown
                className={`h-3.5 w-3.5 text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-200 transition-transform duration-200 ${
                  isServiceMenuOpen ? 'rotate-180' : ''
                }`}
              />
            </div>
            <p className="hidden xl:block text-[10px] text-slate-400 dark:text-slate-500 font-medium leading-none mt-0.5">
              {isOpenApiActive
                ? `OpenAPI 3.0 内部服务 · ${serviceApisCount} 项接口`
                : activeService.protocol === 'api3'
                ? `API 3.0 ${serviceApisCount} 项官方树型全量覆盖 · 调试与签名引擎`
                : `REST API ${serviceApisCount} 项官方树型全量覆盖 · 调试与批处理引擎`}
            </p>
          </div>
        </button>

        {/* Service Dropdown Menu Popup positioned directly under Logo */}
        {isServiceMenuOpen && (
          <div className="absolute left-0 top-full mt-2 w-80 sm:w-96 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-1.5 shadow-xl shadow-slate-900/10 dark:shadow-slate-950/60 z-50 animate-in fade-in zoom-in-95 duration-150">
            <div className="flex items-center justify-between px-3 py-2 border-b border-slate-100 dark:border-slate-800">
              <span className="text-xs font-bold text-slate-700 dark:text-slate-300">切换业务工作台 (Workspace)</span>
              <span className="text-[10px] font-mono text-slate-400 dark:text-slate-500">
                {availableServices.length} 个业务就绪
              </span>
            </div>

            {showServiceSearch && (
              <div className="px-2 pt-2 pb-1">
                <div className="relative flex items-center">
                  <Search className="absolute left-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
                  <input
                    type="text"
                    value={serviceSearch}
                    onChange={(e) => setServiceSearch(e.target.value)}
                    placeholder="按业务名称、service_id 或地址过滤..."
                    className="w-full h-8 pl-8 pr-7 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs text-slate-800 dark:text-slate-200 focus:outline-hidden focus:border-blue-500"
                  />
                  {serviceSearch && (
                    <button
                      type="button"
                      onClick={() => setServiceSearch('')}
                      className="absolute right-2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              </div>
            )}

            <div className="max-h-96 overflow-y-auto py-1 space-y-2">
              {filteredServices.length === 0 ? (
                <div className="py-6 text-center text-xs text-slate-400">
                  未匹配到与「{serviceSearch}」相关的业务工作台
                </div>
              ) : (
                <>
                  {tencentServices.length > 0 && (
                    <div className="space-y-0.5">
                      <div className="px-2.5 pt-1 pb-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400 dark:text-slate-500 flex items-center justify-between">
                        <span>☁️ 腾讯云服务</span>
                        <span className="font-mono">{tencentServices.length}</span>
                      </div>
                      {tencentServices.map((service) => {
                        const isActive = service.id === activeServiceId
                        const count = apis.filter((a) => (a.service_type || 'im') === service.id).length || service.api_count || 0
                        const isEmerald = service.badgeColor === 'emerald'

                        return (
                          <button
                            key={service.id}
                            type="button"
                            onClick={() => handleSelectService(service.id)}
                            className={`w-full flex items-center justify-between rounded-lg px-2.5 py-2 text-left transition-colors cursor-pointer ${
                              isActive
                                ? isEmerald
                                  ? 'bg-emerald-50/80 dark:bg-emerald-950/40 text-emerald-950 dark:text-emerald-200 border-l-2 border-l-emerald-500 font-medium'
                                  : 'bg-blue-50/80 dark:bg-blue-950/40 text-blue-950 dark:text-blue-200 border-l-2 border-l-blue-500 font-medium'
                                : 'hover:bg-slate-50 dark:hover:bg-slate-800/80 text-slate-700 dark:text-slate-300'
                            }`}
                          >
                            <div className="flex items-center gap-2.5 min-w-0 flex-1">
                              <div className="w-4 shrink-0 flex items-center justify-center">
                                {isActive && (
                                  <Check
                                    className={`h-4 w-4 ${
                                      isEmerald
                                        ? 'text-emerald-600 dark:text-emerald-400'
                                        : 'text-blue-600 dark:text-blue-400'
                                    }`}
                                  />
                                )}
                              </div>

                              <div
                                className={`h-7 w-7 rounded-lg flex items-center justify-center shrink-0 ${
                                  isEmerald
                                    ? 'bg-emerald-100 dark:bg-emerald-950/80 text-emerald-600 dark:text-emerald-400'
                                    : 'bg-blue-100 dark:bg-blue-950/80 text-blue-600 dark:text-blue-400'
                                }`}
                              >
                                {service.iconName === 'video' ? <Video className="h-3.5 w-3.5" /> : service.iconName === 'message' ? <MessageSquare className="h-3.5 w-3.5" /> : <Server className="h-3.5 w-3.5" />}
                              </div>

                              <div className="min-w-0 flex-1">
                                <div className="flex items-center gap-1.5">
                                  <span className="text-xs font-semibold truncate text-slate-800 dark:text-slate-200">
                                    {service.name}
                                  </span>
                                  <span
                                    className={`px-1 py-0.2 rounded text-[9px] font-mono font-bold border ${getServiceBadgeClasses(service.badgeColor)}`}
                                  >
                                    {service.tag}
                                  </span>
                                </div>
                                <p className="text-[11px] text-slate-400 dark:text-slate-500 line-clamp-1 mt-0.5">
                                  {service.description}
                                </p>
                              </div>

                              <Badge variant="outline" className="font-mono text-[10px] shrink-0 ml-1">
                                {count} APIs
                              </Badge>
                            </div>
                          </button>
                        )
                      })}
                    </div>
                  )}

                  {openApiServicesMatched.length > 0 && (
                    <div className="space-y-1 pt-1 border-t border-slate-100 dark:border-slate-800/80">
                      <div className="px-2.5 pt-1 pb-0.5 text-[10px] font-semibold uppercase tracking-wider text-purple-600 dark:text-purple-400 flex items-center justify-between">
                        <span>🔌 内部服务 (OpenAPI)</span>
                        <span className="font-mono">{openApiServices.length}</span>
                      </div>

                      {openApiGroups.length > 0 && (
                        <div className="px-2 pb-1 flex items-center gap-1 flex-wrap">
                          <button
                            type="button"
                            onClick={() => setOpenApiGroupFilter('__all__')}
                            className={`px-2 py-0.5 rounded-md text-[10px] font-medium transition-colors cursor-pointer ${
                              openApiGroupFilter === '__all__'
                                ? 'bg-purple-600 text-white'
                                : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                            }`}
                          >
                            全部
                          </button>
                          {openApiGroups.map((grp) => (
                            <button
                              key={grp}
                              type="button"
                              onClick={() => setOpenApiGroupFilter(grp)}
                              className={`px-2 py-0.5 rounded-md text-[10px] font-medium transition-colors cursor-pointer ${
                                openApiGroupFilter === grp
                                  ? 'bg-purple-600 text-white'
                                  : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                              }`}
                            >
                              {grp}
                            </button>
                          ))}
                          {hasUngroupedOpenApi && (
                            <button
                              type="button"
                              onClick={() => setOpenApiGroupFilter('__ungrouped__')}
                              className={`px-2 py-0.5 rounded-md text-[10px] font-medium transition-colors cursor-pointer ${
                                openApiGroupFilter === '__ungrouped__'
                                  ? 'bg-purple-600 text-white'
                                  : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                              }`}
                            >
                              未分组
                            </button>
                          )}
                        </div>
                      )}

                      {openApiServices.length === 0 ? (
                        <div className="px-3 py-2 text-[11px] text-slate-400">该分组下暂无匹配服务</div>
                      ) : (
                      openApiServices.map((service) => {
                        const isActive = service.id === activeServiceId
                        const count = getServiceApiCount(service)
                        return (
                          <button
                            key={service.id}
                            type="button"
                            onClick={() => handleSelectService(service.id)}
                            className={`w-full flex items-center justify-between rounded-lg px-2.5 py-2 text-left transition-colors cursor-pointer ${
                              isActive
                                ? 'bg-purple-50/90 dark:bg-purple-950/40 text-purple-950 dark:text-purple-200 border-l-2 border-l-purple-500 font-medium'
                                : 'hover:bg-slate-50 dark:hover:bg-slate-800/80 text-slate-700 dark:text-slate-300'
                            }`}
                          >
                            <div className="flex items-center gap-2.5 min-w-0 flex-1">
                              <div className="w-4 shrink-0 flex items-center justify-center">
                                {isActive && <Check className="h-4 w-4 text-purple-600 dark:text-purple-400" />}
                              </div>

                              <div className="h-7 w-7 rounded-lg flex items-center justify-center shrink-0 bg-purple-100 dark:bg-purple-950/80 text-purple-600 dark:text-purple-400">
                                <Globe className="h-3.5 w-3.5" />
                              </div>

                              <div className="min-w-0 flex-1">
                                <div className="flex items-center gap-1 flex-wrap">
                                  <span className="text-xs font-semibold truncate text-slate-800 dark:text-slate-200">
                                    {service.name}
                                  </span>
                                  {service.businessGroup && (
                                    <span className="px-1 py-0.2 rounded text-[9px] font-medium bg-indigo-50 dark:bg-indigo-950/60 text-indigo-700 dark:text-indigo-300 border border-indigo-200 dark:border-indigo-800">
                                      {service.businessGroup}
                                    </span>
                                  )}
                                  {service.activeEnvTag && (
                                    <span className={`px-1 py-0.2 rounded text-[9px] font-mono font-bold border ${getTagBadgeStyle(service.activeEnvTag)}`}>
                                      {service.activeEnvTag}
                                    </span>
                                  )}
                                </div>
                                <div className="flex items-center gap-1.5 mt-0.5 min-w-0">
                                  <p className="text-[11px] text-slate-400 dark:text-slate-500 truncate font-mono">
                                    {service.baseUrl ? getBaseUrlHost(service.baseUrl) : service.id}
                                  </p>
                                  {(service.tags || []).slice(0, 2).map((tag) => (
                                    <span
                                      key={tag}
                                      className="px-1 rounded text-[9px] bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 shrink-0"
                                    >
                                      #{tag}
                                    </span>
                                  ))}
                                </div>
                              </div>

                              <Badge variant="outline" className="font-mono text-[10px] shrink-0 ml-1 border-purple-200 dark:border-purple-800 text-purple-700 dark:text-purple-300">
                                {count} APIs
                              </Badge>
                            </div>
                          </button>
                        )
                      })
                      )}
                    </div>
                  )}
                </>
              )}
            </div>

            <div className="border-t border-slate-100 dark:border-slate-800 pt-1.5 mt-1">
              <button
                type="button"
                onClick={() => {
                  setIsServiceMenuOpen(false)
                  setServiceSearch('')
                  setActiveTab('settings')
                }}
                className="w-full flex items-center justify-between px-3 py-1.5 rounded-lg text-xs font-medium text-purple-600 dark:text-purple-400 hover:bg-purple-50 dark:hover:bg-purple-950/40 transition-colors cursor-pointer"
              >
                <span className="flex items-center gap-1.5">
                  <Link2 className="h-3.5 w-3.5" />
                  <span>管理 / 导入 OpenAPI 内部服务</span>
                </span>
                <span className="text-[10px] text-slate-400">设置页 →</span>
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Center Navigation Tabs (桌面端 Apifox / Postman 风格导航，屏幕小于 1024px 收纳到底部原生栏) */}
      <nav className="hidden lg:flex items-center gap-1 rounded-xl bg-slate-100/90 dark:bg-slate-950/70 p-1 border border-slate-200/60 dark:border-slate-800 shadow-inner shrink-0">
        <button
          onClick={() => setActiveTab('sandbox')}
          onMouseEnter={() => onPrefetchTab?.('sandbox')}
          onFocus={() => onPrefetchTab?.('sandbox')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'sandbox'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <Terminal className="h-3.5 w-3.5" />
          <span>接口调试</span>
        </button>

        <button
          onClick={() => setActiveTab('docs')}
          onMouseEnter={() => onPrefetchTab?.('docs')}
          onFocus={() => onPrefetchTab?.('docs')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'docs'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <BookOpen className="h-3.5 w-3.5" />
          <span>API 文档中心</span>
        </button>

        <button
          onClick={() => setActiveTab('batch')}
          onMouseEnter={() => onPrefetchTab?.('batch')}
          onFocus={() => onPrefetchTab?.('batch')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'batch'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <Layers className="h-3.5 w-3.5" />
          <span>批量调用</span>
        </button>

        <button
          onClick={() => setActiveTab('agent')}
          onMouseEnter={() => onPrefetchTab?.('agent')}
          onFocus={() => onPrefetchTab?.('agent')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'agent'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <Bot className="h-3.5 w-3.5 text-blue-500" />
          <span>AI 智能体</span>
          <span className="h-1.5 w-1.5 rounded-full bg-blue-500 animate-pulse" />
        </button>

        <button
          onClick={() => setActiveTab('settings')}
          onMouseEnter={() => onPrefetchTab?.('settings')}
          onFocus={() => onPrefetchTab?.('settings')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'settings'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <Settings className="h-3.5 w-3.5" />
          <span>环境配置</span>
        </button>
      </nav>

      {/* Right status & tools */}
      <div className="flex items-center gap-1.5 sm:gap-2.5 shrink-0">
        {isOpenApiActive ? (
          <div className="relative" ref={openApiEnvMenuRef}>
            <div className="flex items-center rounded-xl border border-purple-200/80 dark:border-purple-900/60 bg-purple-50/50 dark:bg-purple-950/20 p-0.5 shadow-2xs">
              <button
                type="button"
                onClick={() => setIsOpenApiEnvMenuOpen(!isOpenApiEnvMenuOpen)}
                title={`当前环境：${activeService.activeEnvName || '默认环境'} (${activeService.baseUrl || '未配置'})`}
                className="flex items-center gap-1.5 rounded-lg px-2 sm:px-2.5 py-1 text-xs text-slate-700 dark:text-slate-200 hover:bg-white dark:hover:bg-slate-800 transition-all cursor-pointer"
              >
                <span
                  className={`h-2 w-2 rounded-full shrink-0 ${
                    openApiTestStatus?.is_ok === false ? 'bg-rose-500' : 'bg-emerald-500'
                  }`}
                />
                <span
                  className={`px-1 sm:px-1.5 py-0.2 rounded text-[9px] sm:text-[10px] font-mono font-bold border ${getTagBadgeStyle(
                    activeService.activeEnvTag || 'PROD'
                  )}`}
                >
                  {activeService.activeEnvTag || 'PROD'}
                </span>
                <span className="font-semibold text-slate-800 dark:text-slate-200 max-w-[70px] sm:max-w-[95px] truncate">
                  {activeService.activeEnvName || '默认环境'}
                </span>
                <span className="hidden md:inline font-mono text-[11px] text-slate-500 dark:text-slate-400 max-w-[140px] truncate">
                  {getBaseUrlHost(activeService.baseUrl)}
                </span>
                <ChevronDown
                  className={`h-3.5 w-3.5 text-slate-400 transition-transform duration-200 ${
                    isOpenApiEnvMenuOpen ? 'rotate-180' : ''
                  }`}
                />
              </button>

              <div className="hidden sm:block h-4 w-px bg-purple-200/80 dark:bg-purple-800/60 mx-0.5" />

              <button
                type="button"
                onClick={() => void handleTestOpenApiConnection(activeService)}
                disabled={isTestingOpenApi}
                title={`探测 ${activeService.name} 当前环境连通性`}
                className="hidden sm:flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:text-purple-600 dark:hover:text-purple-400 hover:bg-white dark:hover:bg-slate-800 disabled:opacity-50 transition-all cursor-pointer"
              >
                <RefreshCw className={`h-3 w-3 ${isTestingOpenApi ? 'animate-spin text-purple-600 dark:text-purple-400' : ''}`} />
                <span>
                  {isTestingOpenApi
                    ? '探测中...'
                    : openApiTestStatus?.cost_ms !== undefined
                    ? `${openApiTestStatus.cost_ms}ms`
                    : '测连通'}
                </span>
              </button>

              <button
                type="button"
                onClick={() => void handleSyncOpenApiSpec(activeService)}
                disabled={isSyncingOpenApi}
                title={activeService.docUrl ? `从 ${activeService.docUrl} 增量同步最新 OpenAPI Spec` : '前往配置页上传最新 OpenAPI 文档'}
                className="hidden md:flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-purple-700 dark:text-purple-300 hover:bg-white dark:hover:bg-slate-800 disabled:opacity-50 transition-all cursor-pointer"
              >
                <Globe className={`h-3 w-3 ${isSyncingOpenApi ? 'animate-spin' : ''}`} />
                <span>{isSyncingOpenApi ? '同步中' : '同步'}</span>
              </button>
            </div>

            {isOpenApiEnvMenuOpen && (
              <div className="absolute right-0 top-full mt-2 w-80 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-1.5 shadow-xl shadow-slate-900/10 dark:shadow-slate-950/60 z-50 animate-in fade-in zoom-in-95 duration-150">
                <div className="flex items-center justify-between px-3 py-2 border-b border-slate-100 dark:border-slate-800">
                  <span className="text-xs font-bold text-slate-700 dark:text-slate-300 truncate">
                    切换环境 · {activeService.shortName || activeService.name}
                  </span>
                  <span className="text-[10px] font-mono text-slate-400 dark:text-slate-500 shrink-0">
                    {(activeService.environments?.length || 1)} 套环境
                  </span>
                </div>

                <div className="max-h-64 overflow-y-auto py-1 space-y-0.5">
                  {(activeService.environments && activeService.environments.length > 0
                    ? activeService.environments
                    : [
                        {
                          id: activeService.activeEnvId || 'default',
                          name: activeService.activeEnvName || '默认环境',
                          tag: activeService.activeEnvTag || 'PROD',
                          base_url: activeService.baseUrl || '',
                          auth_type: 'none',
                          is_active: true,
                        },
                      ]
                  ).map((env) => {
                    const isActive = env.id === (activeService.activeEnvId || 'default') || Boolean(env.is_active)
                    return (
                      <button
                        key={env.id}
                        type="button"
                        disabled={isSwitchingOpenApiEnv}
                        onClick={() => void handleSelectOpenApiEnv(activeService, env.id)}
                        className={`w-full flex items-center justify-between rounded-lg px-2.5 py-2 text-left transition-colors cursor-pointer ${
                          isActive
                            ? 'bg-purple-50/90 dark:bg-purple-950/40 text-purple-950 dark:text-purple-200 border-l-2 border-l-purple-500 font-medium'
                            : 'hover:bg-slate-50 dark:hover:bg-slate-800/80 text-slate-700 dark:text-slate-300'
                        }`}
                      >
                        <div className="flex items-center gap-2.5 min-w-0 flex-1">
                          <div className="w-4 shrink-0 flex items-center justify-center">
                            {isActive && <Check className="h-4 w-4 text-purple-600 dark:text-purple-400" />}
                          </div>
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center gap-1.5">
                              <span className="text-xs font-semibold truncate text-slate-800 dark:text-slate-200">
                                {env.name}
                              </span>
                              <span className={`px-1 py-0.2 rounded text-[9px] font-mono font-bold border ${getTagBadgeStyle(env.tag)}`}>
                                {env.tag}
                              </span>
                            </div>
                            <div className="text-[11px] font-mono text-slate-400 dark:text-slate-500 truncate mt-0.5">
                              {getBaseUrlHost(env.base_url)}
                            </div>
                          </div>
                        </div>
                      </button>
                    )
                  })}
                </div>

                <div className="border-t border-slate-100 dark:border-slate-800 pt-1 mt-1">
                  <button
                    type="button"
                    onClick={() => {
                      setIsOpenApiEnvMenuOpen(false)
                      setActiveTab('settings')
                    }}
                    className="w-full flex items-center justify-center gap-1.5 rounded-lg px-3 py-2 text-xs font-medium text-purple-600 dark:text-purple-400 hover:bg-purple-50/60 dark:hover:bg-purple-950/40 transition-colors cursor-pointer"
                  >
                    <Sliders className="h-3.5 w-3.5" />
                    <span>管理多环境、分组与加密凭据</span>
                  </button>
                </div>
              </div>
            )}
          </div>
        ) : (
        /* Postman / Apifox 风格环境快速切换器 */
        <div className="relative" ref={envMenuRef}>
          <div className="flex items-center rounded-xl border border-slate-200/90 dark:border-slate-700/80 bg-slate-50/80 dark:bg-slate-850 p-0.5 shadow-2xs hover:border-slate-300 dark:hover:border-slate-600 transition-colors">
            {/* Quick Environment Dropdown Trigger */}
            <button
              onClick={() => setIsEnvMenuOpen(!isEnvMenuOpen)}
              className="flex items-center gap-1.5 sm:gap-2 rounded-lg px-2 sm:px-2.5 py-1 text-xs text-slate-700 dark:text-slate-200 hover:bg-white dark:hover:bg-slate-750 transition-all cursor-pointer"
              title="切换当前工作环境"
            >
              <span
                className={`h-2 w-2 rounded-full shrink-0 ${
                  testResult?.is_ok === true
                    ? 'bg-emerald-500 shadow-xs shadow-emerald-500/50'
                    : testResult?.is_ok === false
                    ? 'bg-rose-500'
                    : 'bg-emerald-500'
                }`}
              />

              {activeEnv?.tag && (
                <span
                  className={`px-1 sm:px-1.5 py-0.2 rounded text-[9px] sm:text-[10px] font-mono font-bold border ${getTagBadgeStyle(
                    activeEnv.tag
                  )}`}
                >
                  {activeEnv.tag}
                </span>
              )}

              <span className="font-semibold text-slate-800 dark:text-slate-200 max-w-[70px] sm:max-w-[110px] truncate">
                {activeEnv?.name || '默认环境'}
              </span>

              <span className="hidden sm:inline font-mono text-[11px] text-slate-400 dark:text-slate-500">
                {activeEnv?.sdkappid ? `${activeEnv.sdkappid}` : '未配置'}
              </span>

              <ChevronDown
                className={`h-3.5 w-3.5 text-slate-400 dark:text-slate-500 transition-transform duration-200 ${
                  isEnvMenuOpen ? 'rotate-180' : ''
                }`}
              />
            </button>

            <div className="hidden sm:block h-4 w-px bg-slate-200 dark:bg-slate-700 mx-0.5" />

            {/* Test Connectivity Button */}
            <button
              onClick={() => testConnection(undefined, activeServiceId)}
              disabled={isTesting}
              title={`测试当前环境的${activeService.name}通信与鉴权连接`}
              className="hidden sm:flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:text-orange-600 dark:hover:text-orange-400 hover:bg-white dark:hover:bg-slate-750 disabled:opacity-50 transition-all cursor-pointer"
            >
              <RefreshCw className={`h-3 w-3 ${isTesting ? 'animate-spin text-orange-600 dark:text-orange-400' : ''}`} />
              <span>
                {isTesting
                  ? '测速中...'
                  : testResult?.cost_ms !== undefined
                  ? `${testResult.cost_ms}ms`
                  : '测速'}
              </span>
            </button>
          </div>

          {/* Dropdown Menu Popup */}
          {isEnvMenuOpen && (
            <div className="absolute right-0 top-full mt-2 w-72 sm:w-80 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-1.5 shadow-xl shadow-slate-900/10 dark:shadow-slate-950/60 z-50 animate-in fade-in zoom-in-95 duration-150">
              <div className="flex items-center justify-between px-3 py-2 border-b border-slate-100 dark:border-slate-800">
                <span className="text-xs font-bold text-slate-700 dark:text-slate-300">切换工作环境</span>
                <span className="text-[10px] font-mono text-slate-400 dark:text-slate-500">
                  {environments.length} 个可用环境
                </span>
              </div>

              <div className="max-h-64 overflow-y-auto py-1 space-y-0.5">
                {environments.map((env) => {
                  const isActive = env.id === activeEnvId
                  return (
                    <button
                      key={env.id}
                      onClick={() => handleSelectEnv(env.id)}
                      className={`w-full flex items-center justify-between rounded-lg px-2.5 py-2 text-left transition-colors cursor-pointer ${
                        isActive
                          ? 'bg-blue-50/80 dark:bg-blue-950/40 text-blue-950 dark:text-blue-200 border-l-2 border-l-blue-500 font-medium'
                          : 'hover:bg-slate-50 dark:hover:bg-slate-800/80 text-slate-700 dark:text-slate-300'
                      }`}
                    >
                      <div className="flex items-center gap-2.5 min-w-0 flex-1">
                        <div className="w-4 shrink-0 flex items-center justify-center">
                          {isActive && <Check className="h-4 w-4 text-blue-600 dark:text-blue-400" />}
                        </div>

                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-1.5">
                            <span className="text-xs font-semibold truncate text-slate-800 dark:text-slate-200">
                              {env.name}
                            </span>
                            {env.tag && (
                              <span
                                className={`px-1 py-0.2 rounded text-[9px] font-mono font-bold border ${getTagBadgeStyle(
                                  env.tag
                                )}`}
                              >
                                {env.tag}
                              </span>
                            )}
                          </div>

                          <div className="flex items-center gap-2 mt-0.5 text-[11px] text-slate-400 dark:text-slate-500 font-mono">
                            <span>AppID: {env.sdkappid || '未设'}</span>
                            {env.remark && (
                              <span className="text-slate-400 dark:text-slate-500 truncate max-w-[130px] font-sans">
                                · {env.remark}
                              </span>
                            )}
                          </div>
                        </div>
                      </div>
                    </button>
                  )
                })}
              </div>

              <div className="border-t border-slate-100 dark:border-slate-800 pt-1 mt-1">
                <button
                  onClick={() => {
                    setIsEnvMenuOpen(false)
                    setActiveTab('settings')
                  }}
                  className="w-full flex items-center justify-center gap-1.5 rounded-lg px-3 py-2 text-xs font-medium text-blue-600 dark:text-blue-400 hover:bg-blue-50/60 dark:hover:bg-blue-950/40 transition-colors cursor-pointer"
                >
                  <Sliders className="h-3.5 w-3.5" />
                  <span>管理多环境配置 & 标签</span>
                </button>
              </div>
            </div>
          )}
        </div>
        )}

        {/* Theme Mode Toggle Button */}
        <button
          type="button"
          onClick={toggleTheme}
          title={isDark ? '当前为深色模式，点击切换为明亮模式' : '当前为明亮模式，点击切换为深色模式'}
          className="flex h-8 w-8 items-center justify-center rounded-xl border border-slate-200/90 dark:border-slate-700/80 bg-slate-50/80 dark:bg-slate-850 text-slate-600 dark:text-slate-300 hover:text-orange-600 dark:hover:text-amber-400 hover:bg-white dark:hover:bg-slate-750 transition-all cursor-pointer shadow-2xs shrink-0"
        >
          {isDark ? (
            <Sun className="h-4 w-4 text-amber-400 transition-transform duration-300 rotate-0 hover:rotate-45" />
          ) : (
            <Moon className="h-4 w-4 text-slate-600 hover:text-indigo-600 transition-transform duration-300" />
          )}
        </button>

        {/* Official Doc Link (大屏可见) */}
        <a
          href={activeService.docUrl || 'https://cloud.tencent.com/document'}
          target="_blank"
          rel="noopener noreferrer"
          className="hidden lg:flex items-center gap-1 text-xs font-medium text-slate-500 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 transition-colors shrink-0"
        >
          <span>官方文档</span>
          <ExternalLink className="h-3 w-3" />
        </a>
      </div>

      {pendingProdSwitch && (
        <ConfirmationDialog
          title="确认切换到生产环境"
          description={
            pendingProdSwitch.kind === 'openapi' && pendingProdSwitch.service
              ? `即将把内部服务「${pendingProdSwitch.service.name}」的激活环境切换至 [${pendingProdSwitch.envTag || 'PROD'}] ${pendingProdSwitch.envName}${
                  pendingProdSwitch.detail ? `（${pendingProdSwitch.detail}）` : ''
                }。\n\n切换后，后续单步调试、批量任务与智能体新发起的会话都将请求该生产环境。已在运行中的智能体会话仍会保持其启动时锁定的环境。`
              : `即将把腾讯云全局运行环境切换至 [${pendingProdSwitch.envTag || 'PROD'}] ${pendingProdSwitch.envName}${
                  pendingProdSwitch.detail ? `（${pendingProdSwitch.detail}）` : ''
                }。\n\n切换后，后续单步调试、批量任务与智能体新发起的会话都将使用该生产环境凭据。`
          }
          confirmLabel="确认切至生产"
          destructive={true}
          busy={isSwitchingOpenApiEnv}
          onCancel={() => setPendingProdSwitch(null)}
          onConfirm={() => {
            const pending = pendingProdSwitch
            setPendingProdSwitch(null)
            if (pending.kind === 'openapi' && pending.service) {
              void commitOpenApiEnvSwitch(pending.service, pending.envId)
            } else {
              void commitTencentEnvSwitch(pending.envId, pending.envName)
            }
          }}
        />
      )}
    </header>
  )
}
