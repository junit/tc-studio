import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { X, Loader2, ChevronDown } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { dialogStyles } from '@/components/common/dialogStyles'
import { getAccessToken, downloadWithAuth } from '@/lib/auth'
import { MarkdownEditor } from '@/components/common/MarkdownEditor'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { SkillPackagePanel } from './SkillPackagePanel'
import { McpObservationPanel } from './McpObservationPanel'
import { McpCapacityPanel } from './McpCapacityPanel'
import { ExtensionMarketPanel } from './ExtensionMarketPanel'
import { ExtensionHistoryPanel } from './ExtensionHistoryPanel'
import { McpToolList, type McpTool } from './McpToolList'
import { McpPackageInstallPanel } from './McpPackageInstallPanel'
import { McpAgentToolsPanel } from './McpAgentToolsPanel'
import { McpRuntimeVersionsPanel } from './McpRuntimeVersionsPanel'
import { McpConfigImportPanel } from './McpConfigImportPanel'

type Config = Record<string, any>
type Asset = { id: string; kind: string; name: string; visibility: string; version: number; enabled: boolean; config: Config; owned: boolean; credentials: Record<string, { configured: boolean }>; runtime_environment?: string[]; runtime_package?: { registry_type: string; identifier: string; resolved_version: string }; install?: { version_id: string; generation: number; enabled: boolean } | null }
type Version = { id: string; digest: string; manifest: Config }
type Catalog = { stale: boolean; catalog: { tools: McpTool[]; resources: Config[]; resource_templates?: Config[]; prompts: Config[] } | null }
type ExtensionJob = { id: string; asset_id: string | null; asset_name: string | null; asset_status?: 'available' | 'deleted' | 'unavailable'; operation: string; state: string; created_at: number; updated_at: number; can_resume: boolean; can_cancel: boolean; error_code?: string | null; source_type?: string; file_count?: number; version_id?: string; digest?: string }
type JobPage = { jobs: ExtensionJob[]; next_cursor: string | null }
type Usage = { personal: Record<string, number>; limits: Record<string, number>; shared?: Record<string, number>; deployment?: Record<string, number>; deployment_limits?: Record<string, number> }
type OAuthStatus = { asset_version: number; authorized: boolean; expires_at: number | null; refresh_available?: boolean; remote_revocation: { state: string; retry_available: boolean; retry_after?: number } | null }
type RuntimeCatalog = { python: string; container_enabled: boolean; profiles: { id: string; label: string; suffixes: string[]; timeout: number }[] }
type Props = { botId: string; initialConnection?: string; initialPackage?: string; initialTab?: 'skill_package' | 'mcp'; initialDraft?: { markdown: string; files: Record<string, string> }; onClose: () => void }
const input = 'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500'
const budgetFields = [
  { key: 'max_concurrency', label: '此连接并发上限', value: 2, min: 1, max: 4, step: 1 },
  { key: 'queue_capacity', label: '等待队列上限', value: 8, min: 0, max: 16, step: 1 },
  { key: 'queue_timeout', label: '最长等待秒数', value: 10, min: 0, max: 30, step: 0.1 },
  { key: 'starts_per_minute', label: '每分钟连接启动上限', value: 60, min: 1, max: 600, step: 1 },
  { key: 'failure_threshold', label: '连续失败暂停阈值', value: 3, min: 1, max: 10, step: 1 },
  { key: 'recovery_timeout', label: '暂停后冷却秒数', value: 30, min: 1, max: 300, step: 0.1 },
  { key: 'backoff_base', label: '首次退避秒数', value: 1, min: 0.1, max: 30, step: 0.1 },
]
const budgetDefaults = Object.fromEntries(budgetFields.map(field => [field.key, field.value]))
const oauthTypes = ['oauth', 'client-credentials', 'private-key-jwt', 'enterprise']
const authDefaults: Config = { client_id: '', oauth_issuer: '', client_metadata_url: '', scopes: [], token_endpoint_auth_method: 'none', jwt_algorithm: 'RS256', jwt_key_id: '', idp_issuer: '', idp_client_id: '', idp_token_auth_method: 'client_secret_post', subject_token_type: 'urn:ietf:params:oauth:token-type:id_token' }
const authFields = Object.keys(authDefaults)
const resourceDefaults: Config = { roots_enabled: false, roots: [], sampling_enabled: false, sampling_max_tokens: 1024 }
const resourceFields = Object.keys(resourceDefaults)
const revocationLabels: Record<string, string> = { pending: '等待请求远端撤销', running: '正在请求服务商撤销', succeeded: '服务商已接受全部令牌撤销请求', partial: '部分令牌已撤销，其余可重试', failed: '服务商未接受撤销请求，可重试', unknown: '远端结果未知，可主动重试', unsupported: '服务商未声明撤销端点，请在其账户设置中撤销', unsupported_auth: '服务商撤销端点不支持当前认证方式', unsafe_endpoint: '服务商撤销端点未通过来源校验', no_tokens: '没有可撤销的已保存令牌', expired: '远端撤销重试已过期，请在服务商账户设置中核对', credentials_unavailable: '原凭据不可用于远端撤销，请在服务商账户设置中核对' }
const initialConfig: Config = { transport: 'streamable-http', url: '', auth_type: 'none', description: '', mode: 'auto', ...budgetDefaults, ...resourceDefaults }
function advancedConfig(config: Config) {
  return Object.fromEntries(Object.entries(config).filter(([key]) => !['transport', 'url', 'auth_type', 'description', 'mode', ...authFields, ...resourceFields, ...budgetFields.map(field => field.key)].includes(key)))
}
const newSkill = '---\nname: my-skill\ndescription: 说明适用任务与使用时机\nlicense: MIT\n---\n\n在这里编写技能指令。\n'
type Confirmation = { title: string; description: string; confirmLabel: string; destructive?: boolean; action: () => void }
function advancedObject(value: string): Config {
  let parsed: any
  try { parsed = JSON.parse(value) } catch { throw new Error('高级配置 JSON 不完整或格式无效，请先修正') }
  if (!parsed || Array.isArray(parsed) || typeof parsed !== 'object') throw new Error('高级配置必须是 JSON 对象')
  return parsed
}
function typedConfig(value: Config, label: string): Config {
  const defaults = { ...initialConfig, ...authDefaults }
  for (const [key, fallback] of Object.entries(defaults)) {
    if (!(key in value)) continue
    if (Array.isArray(fallback) ? !Array.isArray(value[key]) : typeof value[key] !== typeof fallback) throw new Error(`${label} ${key} 类型无效`)
  }
  if ((value.scopes || []).some((item: any) => typeof item !== 'string') || (value.roots || []).some((item: any) => !item || typeof item.name !== 'string' || typeof item.uri !== 'string')) throw new Error(`${label} scopes 或 roots 格式无效`)
  if (value.secret_header_names !== undefined && (!Array.isArray(value.secret_header_names) || value.secret_header_names.some((item: any) => typeof item !== 'string'))) throw new Error(`${label} secret_header_names 必须是字符串数组`)
  return Object.fromEntries(Object.entries(value).filter(([key]) => Object.prototype.hasOwnProperty.call(defaults, key)))
}

class ExtensionRequestError extends Error {
  readonly status: number
  readonly code: string
  readonly retryAfter: number
  readonly recoveryId: string

  constructor(status: number, detail: any) {
    const message = typeof detail === 'string' ? detail : typeof detail?.message === 'string' ? detail.message : `请求失败（HTTP ${status}）`
    const retry = typeof detail?.retry_after === 'number' && Number.isFinite(detail.retry_after) ? Math.max(0, Math.min(300, Math.ceil(detail.retry_after))) : 0
    super(retry ? `${message}。请等待约 ${retry} 秒后重试。` : message)
    this.status = status
    this.code = typeof detail?.code === 'string' ? detail.code : ''
    this.retryAfter = retry
    this.recoveryId = typeof detail?.recovery_id === 'string' ? detail.recovery_id : ''
  }
}

function StorageUsage({ value }: { value: Usage }) {
  const format = (amount: number, bytes: boolean) => {
    if (!bytes) return amount.toLocaleString()
    if (amount < 1024) return `${amount} B`
    const unit = amount < 1024 ** 2 ? 1 : amount < 1024 ** 3 ? 2 : 3
    return `${(amount / 1024 ** unit).toLocaleString(undefined, { maximumFractionDigits: 1 })} ${['B', 'KiB', 'MiB', 'GiB'][unit]}`
  }
  const groups = [
    { name: '我的扩展', usage: value.personal, limits: value.limits },
    ...(value.shared ? [{ name: '本空间共享模板', usage: value.shared, limits: value.limits }] : []),
    ...(value.deployment && value.deployment_limits ? [{ name: '整个部署', usage: value.deployment, limits: value.deployment_limits }] : []),
  ]
  return <section aria-label="容量与配额" className="space-y-4">
    <h3 className="text-base font-semibold">容量与配额</h3>
    <p className="mt-3 text-xs text-slate-500 dark:text-slate-400">额度包含保留的历史版本及未清理的导入预留，清理保留期结束后释放。此处用量与磁盘文件大小不同。</p>
    {groups.map(group => <section key={group.name} className="mt-4 space-y-2">
      <h4 className="text-sm font-medium">{group.name}</h4>
      <dl className="divide-y divide-slate-100 text-sm dark:divide-slate-800">{[['assets', '扩展数量'], ['records', '元数据记录'], ['metadata_bytes', '元数据容量'], ['package_bytes', '技能包容量'], ['audits', '操作审计条数']].map(([key, label]) => <div key={key} className="flex flex-wrap justify-between gap-2 py-3"><dt className="text-slate-500 dark:text-slate-400">{label}</dt><dd>{format(group.usage[key] || 0, key.endsWith('_bytes'))} / {group.limits[key] === undefined ? '未提供上限' : format(group.limits[key], key.endsWith('_bytes'))}</dd></div>)}</dl>
    </section>)}
  </section>
}

export function ExtensionManagerDialog({ botId, initialConnection, initialPackage, initialTab, initialDraft, onClose }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const title = useRef<HTMLHeadingElement>(null)
  const more = useRef<HTMLDetailsElement>(null)
  const alive = useRef(true)
  const identity = useRef(getAccessToken())
  const requests = useRef(new Set<AbortController>())
  const epoch = useRef(0)
  const performing = useRef<object | null>(null)
  const lifetime = useRef(0)
  const [assets, setAssets] = useState<Asset[]>([])
  const [selected, setSelected] = useState<Asset | null>(null)
  const startingTab = initialConnection ? 'mcp' : initialPackage || initialDraft ? 'skill_package' : initialTab || 'skill_package'
  const [tab, setTab] = useState<string>(startingTab)
  const [family, setFamily] = useState<string>(startingTab)
  const [name, setName] = useState('')
  const [config, setConfig] = useState<Config>({ ...initialConfig })
  const [advanced, setAdvanced] = useState('{}')
  const [secretValues, setSecretValues] = useState<Record<string, string>>({})
  const [shared, setShared] = useState(false)
  const [enabled, setEnabled] = useState(true)
  const [versions, setVersions] = useState<Version[]>([])
  const [catalog, setCatalog] = useState<Catalog | null>(null)
  const [mcpPage, setMcpPage] = useState('connection')
  const [diagnostics, setDiagnostics] = useState(false)
  const [bindings, setBindings] = useState<string[]>([])
  const [templates, setTemplates] = useState<string[]>([])
  const [jobs, setJobs] = useState<JobPage>({ jobs: [], next_cursor: null })
  const [usage, setUsage] = useState<Usage | null>(null)
  const [canAdmin, setCanAdmin] = useState(false)
  const [secretAvailable, setSecretAvailable] = useState(false)
  const [mcpAccess, setMcpAccess] = useState<{ allowed: boolean; reason: string } | null>(null)
  const [markdown, setMarkdown] = useState(initialDraft?.markdown || newSkill)
  const [draftFiles, setDraftFiles] = useState<Record<string, string>>(initialDraft?.files || {})
  const [packageEditing, setPackageEditing] = useState(false)
  const [sharedCopyName, setSharedCopyName] = useState('')
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [oauthLink, setOauthLink] = useState('')
  const [oauthStatus, setOauthStatus] = useState<OAuthStatus | null>(null)
  const [runtimeRecovery, setRuntimeRecovery] = useState<{ assetId: string; intentId: string; startedAt: number } | null>(null)
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  const [loaded, setLoaded] = useState(false)
  const [detailRetry, setDetailRetry] = useState(0)
  const [detailLoading, setDetailLoading] = useState(false)
  const [detailError, setDetailError] = useState('')
  const [sourceUpgrade, setSourceUpgrade] = useState('')
  const [runtimes, setRuntimes] = useState<RuntimeCatalog | null>(null)
  const [packageDraftDirty, setPackageDraftDirty] = useState(false), [packageFormKey, setPackageFormKey] = useState(0)
  const [agentDraftDirty, setAgentDraftDirty] = useState(false), [runtimeDraftDirty, setRuntimeDraftDirty] = useState(false)
  const [importDraftDirty, setImportDraftDirty] = useState(false), [importText, setImportText] = useState('')
  const formBaseline = useRef(startingTab === 'skill_package' ? JSON.stringify([newSkill, false, {}]) : JSON.stringify(['', { ...initialConfig }, '{}', false, true]))
  const policyBaseline = useRef(new Map<string, string>())
  const reloadEpoch = useRef(0)
  const catalogEpoch = useRef(0)
  const connecting = useRef(false)
  const connectionDetails = useRef<{ asset: Asset; retry: number } | null>(null)
  const current = () => alive.current && identity.current === getAccessToken()
  const formValue = () => JSON.stringify(['market_skill_package', 'market_mcp', 'storage', 'history', 'mcp_diagnostics'].includes(tab) ? [] : tab === 'mcp' ? [name, config, advanced, shared, enabled] : tab === 'skill_package' ? selected ? packageEditing ? [markdown] : [] : [markdown, shared, draftFiles] : [name, advanced, enabled])
  const policyDirty = () => (catalog?.catalog?.tools || []).some(tool => policyBaseline.current.get(tool.name) !== JSON.stringify(tool.policy || null))
  const dirty = () => packageDraftDirty || agentDraftDirty || runtimeDraftDirty || importDraftDirty || Object.values(secretValues).some(Boolean) || formBaseline.current !== formValue() || policyDirty()
  function interrupt(announce = true) {
    lifetime.current++; epoch.current++; catalogEpoch.current++; reloadEpoch.current++
    performing.current = null; connecting.current = false; connectionDetails.current = null
    requests.current.forEach(controller => controller.abort())
    setBusy(''); setDetailLoading(false); setRuntimeRecovery(null)
    if (announce) { setError('请求已中断。服务器已接收的保存可能仍会完成，重新打开此扩展可核对结果。'); setNotice('') }
  }
  function discardThen(action: () => void) {
    const proceed = () => { if (performing.current) interrupt(false); action() }
    if (dirty()) {
      setConfirmation({ title: '放弃未保存的更改？', description: '当前编辑内容尚未保存，继续操作会放弃这些修改。', confirmLabel: '放弃更改并继续', action: proceed })
      return false
    }
    proceed()
    return true
  }

  async function request<T = any>(url: string, options: RequestInit = {}): Promise<T> {
    if (!current()) throw new Error('登录身份已改变，请重新打开我的扩展')
    const controller = new AbortController()
    const started = lifetime.current
    requests.current.add(controller)
    const timer = setTimeout(() => controller.abort(), 150000)
    const clearDeadline = () => clearTimeout(timer)
    controller.signal.addEventListener('abort', clearDeadline, { once: true })
    try {
      const response = await fetch('/api/extensions' + url, { ...options, signal: controller.signal })
      const value = await response.json()
      if (controller.signal.aborted) throw new Error('请求已中断')
      if (!response.ok) {
        throw new ExtensionRequestError(response.status, value?.detail)
      }
      if (!current() || started !== lifetime.current) throw new Error('登录身份或界面已改变，请重新打开我的扩展')
      return value as T
    } catch (cause) {
      if (controller.signal.aborted) throw new Error('请求已中断。再次打开此扩展可核对服务器结果')
      throw cause
    } finally {
      clearTimeout(timer)
      controller.signal.removeEventListener('abort', clearDeadline)
      requests.current.delete(controller)
    }
  }
  const json = (value: any, method = 'POST'): RequestInit => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) })

  function choose(asset: Asset | null, kind = tab) {
    epoch.current++
    catalogEpoch.current++
    if (more.current) more.current.open = false
    const nextConfig = { ...initialConfig, ...asset?.config }
    const kindNow = kind === 'mcp_diagnostics' ? kind : asset?.kind || kind
    connectionDetails.current = connecting.current && asset?.kind === 'mcp' ? { asset, retry: detailRetry } : null
    setSelected(asset); setTab(kindNow); setName(asset?.name || ''); setConfig(nextConfig)
    setShared(asset?.visibility === 'shared'); setEnabled(asset?.enabled ?? true); setSecretValues({}); setVersions([]); setCatalog(null); setError(''); setNotice(''); setOauthLink(''); setOauthStatus(null)
    policyBaseline.current.clear()
    const extra = JSON.stringify(asset?.kind === 'mcp' ? advancedConfig(asset.config) : asset?.config || {}, null, 2)
    setAdvanced(extra); setMarkdown(newSkill); setPackageEditing(false); setDraftFiles({}); setSharedCopyName(asset ? `${asset.name}-shared` : '')
    setSourceUpgrade(''); setRuntimes(null); setDetailError(''); setDetailLoading(false)
    if (!asset || runtimeRecovery?.assetId !== asset.id) setRuntimeRecovery(null)
    setPackageDraftDirty(false); setPackageFormKey(value => value + 1)
    setAgentDraftDirty(false); setRuntimeDraftDirty(false); setImportDraftDirty(false); setImportText('')
    setMcpPage(asset?.kind === 'mcp' && asset.visibility !== 'shared' ? 'tools' : 'connection'); setDiagnostics(false)
    if (['skill_package', 'source', 'market_skill_package'].includes(kindNow)) setFamily('skill_package')
    if (['mcp', 'stdio_template', 'market_mcp', 'mcp_diagnostics'].includes(kindNow)) setFamily('mcp')
    formBaseline.current = JSON.stringify(['market_skill_package', 'market_mcp', 'storage', 'history', 'mcp_diagnostics'].includes(kindNow) ? [] : kindNow === 'mcp' ? [asset?.name || '', nextConfig, extra, asset?.visibility === 'shared', asset?.enabled ?? true] : kindNow === 'skill_package' ? asset ? [] : [newSkill, false, {}] : [asset?.name || '', extra, asset?.enabled ?? true])
  }
  function selectAsset(asset: Asset | null, kind = tab) {
    if (asset && asset.id === selected?.id && kind === tab) return true
    return discardThen(() => choose(asset, kind))
  }
  async function reload(selectId = selected?.id) {
    const at = ++reloadEpoch.current
    const data = await request<{ assets: Asset[]; secrets_available: boolean; can_manage_templates: boolean; mcp_access?: { allowed: boolean; reason: string } }>('')
    if (!current() || at !== reloadEpoch.current) return
    setAssets(data.assets); setSecretAvailable(data.secrets_available); setCanAdmin(data.can_manage_templates)
    setMcpAccess(data.mcp_access || null)
    if (selectId) choose(data.assets.find(asset => asset.id === selectId) || null)
    const [links, page, storage] = await Promise.all([
      request<{ personal: string[]; templates: string[] }>(`/bots/${encodeURIComponent(botId)}/bindings`),
      request<JobPage>('/jobs?active_only=true'), request<Usage>('/storage'),
    ])
    if (current() && at === reloadEpoch.current) { setBindings(links.personal); setTemplates(links.templates); setJobs(page); setUsage(storage); setLoaded(true) }
    return data.assets.find(asset => asset.id === selectId)
  }
  // One-asset writes: a full-list PUT from this dialog's snapshot would drop
  // links another tab or the agent added since it loaded.
  async function setLink(kind: 'bindings' | 'templates', assetId: string, linked: boolean) {
    const links = await request<{ personal: string[]; templates: string[] }>(`/bots/${encodeURIComponent(botId)}/${kind}/${encodeURIComponent(assetId)}`, { method: linked ? 'PUT' : 'DELETE' })
    if (current()) { setBindings(links.personal); setTemplates(links.templates) }
  }
  async function loadEarlierJobs() {
    if (!jobs.next_cursor) return
    const at = epoch.current
    const page = await request<JobPage>('/jobs?active_only=true&cursor=' + encodeURIComponent(jobs.next_cursor))
    if (current() && at === epoch.current) setJobs(previous => ({ jobs: [...previous.jobs, ...page.jobs.filter(job => !previous.jobs.some(value => value.id === job.id))], next_cursor: page.next_cursor }))
  }
  async function perform(label: string, operation: () => Promise<unknown>) {
    if (performing.current) return
    const action = {}
    performing.current = action
    setBusy(label); setError(''); setNotice('')
    try { await operation() } catch (cause) { if (current() && performing.current === action) setError(cause instanceof Error ? cause.message : '操作失败') }
    finally { if (performing.current === action) { performing.current = null; if (current()) setBusy('') } }
  }
  useEffect(() => {
    alive.current = true
    lifetime.current++
    const previous = document.activeElement as HTMLElement | null
    dialog.current?.showModal()
    title.current?.focus()
    void perform('加载中', async () => { await reload(initialConnection || initialPackage) })
    return () => {
      alive.current = false; epoch.current++; lifetime.current++; performing.current = null
      requests.current.forEach(controller => controller.abort())
      dialog.current?.close(); previous?.focus()
    }
  }, [])
  useEffect(() => {
    // Saving and connecting owns these reads until the new catalog is returned.
    if (selected && connectionDetails.current?.asset === selected && connectionDetails.current.retry === detailRetry) return
    const at = ++epoch.current
    if (!selected) return
    setDetailError('')
    if (selected.kind === 'skill_package') {
      setDetailLoading(true)
      void request<{ versions: Version[] }>(`/skill-packages/${selected.id}/versions`).then(value => { if (current() && at === epoch.current) setVersions(value.versions) }).catch(cause => { if (current() && at === epoch.current) setDetailError(String(cause.message)) }).finally(() => { if (current() && at === epoch.current) setDetailLoading(false) })
      void request<RuntimeCatalog>('/runtimes', { cache: 'no-store' }).then(value => { if (current() && at === epoch.current) setRuntimes(value) }).catch(() => { /* Unknown is displayed explicitly; the execution path always revalidates. */ })
    } else if (selected.kind === 'mcp') {
      setDetailLoading(true)
      const read = ++catalogEpoch.current
      void request<Catalog>(`/mcp/${selected.id}/catalog`).then(value => { if (current() && at === epoch.current && read === catalogEpoch.current) acceptCatalog(value) }).catch(cause => { if (current() && at === epoch.current && read === catalogEpoch.current) setDetailError(String(cause.message)) }).finally(() => { if (current() && at === epoch.current && read === catalogEpoch.current) setDetailLoading(false) })
      if (selected.owned && oauthTypes.includes(selected.config.auth_type)) {
        void request<OAuthStatus>(`/mcp/${selected.id}/oauth/status`, { cache: 'no-store' }).then(value => { if (current() && at === epoch.current && value.asset_version === selected.version) setOauthStatus(value) }).catch(() => { /* Explicit actions still report errors; never show a stale authorization fact. */ })
      }
    }
  }, [selected, detailRetry])
  useEffect(() => {
    if (tab !== 'skill_package' || busy) return
    const at = epoch.current
    let active = true
    let timer: ReturnType<typeof setTimeout> | undefined
    let pending = new Set(jobs.jobs.filter(job => ['queued', 'running'].includes(job.state)).map(job => job.id))
    let assetsChanged = false
    let lastError = ''
    const refresh = async () => {
      try {
        const page = await request<JobPage>('/jobs?active_only=true')
        if (!active || !current() || at !== epoch.current) return
        const next = new Set(page.jobs.filter(job => ['queued', 'running'].includes(job.state)).map(job => job.id))
        if ([...pending].some(id => !next.has(id))) assetsChanged = true
        pending = next
        setJobs(page)
        if (assetsChanged) {
          const data = await request<{ assets: Asset[] }>('', { cache: 'no-store' })
          if (!active || !current() || at !== epoch.current) return
          // Keep drafts intact, while refreshing the selected asset's version/install metadata.
          setAssets(data.assets)
          setSelected(prev => {
            if (!prev) return prev
            const updated = data.assets.find(item => item.id === prev.id)
            return updated && updated.version !== prev.version ? updated : prev
          })
          assetsChanged = false
        }
        if (lastError) { const previous = lastError; setError(value => value === previous ? '' : value); lastError = '' }
      } catch (cause) {
        if (active && current() && at === epoch.current) { lastError = cause instanceof Error ? cause.message : '无法读取导入任务'; setError(lastError) }
      } finally {
        if (active && current() && at === epoch.current && (pending.size || assetsChanged)) timer = setTimeout(() => void refresh(), 2500)
      }
    }
    void refresh()
    return () => { active = false; clearTimeout(timer) }
  }, [tab, selected, busy, detailRetry])
  useEffect(() => {
    if (tab !== 'storage') return
    let active = true
    const at = epoch.current
    void request<Usage>('/storage', { cache: 'no-store' }).then(value => {
      if (active && current() && at === epoch.current) setUsage(value)
    }).catch(cause => { if (active && current() && at === epoch.current) { setUsage(null); setError(String(cause.message)) } })
    return () => { active = false }
  }, [tab])

  async function refreshAuthorization(asset: Asset) {
    if (!asset.owned || !oauthTypes.includes(asset.config.auth_type)) return
    const at = epoch.current
    try {
      const value = await request<OAuthStatus>(`/mcp/${asset.id}/oauth/status`, { cache: 'no-store' })
      if (current() && at === epoch.current) setOauthStatus(value.asset_version === asset.version ? value : null)
    } catch { if (current() && at === epoch.current) setOauthStatus(null) }
  }

  function acceptCatalog(value: Catalog) {
    const checked = value.catalog ? { ...value, catalog: { ...value.catalog, tools: value.catalog.tools.map(tool =>
      tool.policy && tool.policy.schema_digest !== tool.schema_digest ? { ...tool, policy: null, needs_review: true } : tool) } } : value
    policyBaseline.current = new Map((checked.catalog?.tools || []).map(tool => [tool.name, JSON.stringify(tool.policy || null)]))
    setCatalog(checked)
  }
  async function connectMcp(asset: Asset) {
    const at = epoch.current
    const read = ++catalogEpoch.current
    setDetailLoading(false); setDetailError(''); setMcpPage('tools')
    try {
      let alreadyDiscovered = false
      if (asset.config.auth_type === 'oauth' && !oauthLink) {
        const result = await request(`/mcp/${asset.id}/oauth/authorize`, { method: 'POST' })
        if (!current() || at !== epoch.current || read !== catalogEpoch.current) return
        if (result.authorization_url) {
          const url = new URL(result.authorization_url)
          if (!['https:', 'http:'].includes(url.protocol)) throw new Error('授权地址无效')
          setOauthLink(url.href); setNotice('请打开授权页面，完成后点击“已完成授权，读取工具”。')
          return
        }
        alreadyDiscovered = !!result.authorized
      }
      const value = alreadyDiscovered
        ? await request<Catalog>(`/mcp/${asset.id}/catalog`, { cache: 'no-store' })
        : await request<Catalog>(`/mcp/${asset.id}/catalog/refresh`, { method: 'POST' })
      if (!current() || at !== epoch.current || read !== catalogEpoch.current) return
      acceptCatalog(value); setOauthLink('')
      await refreshAuthorization(asset)
      if (current() && at === epoch.current) setNotice('已连接。选择需要的工具，然后用于当前智能体。')
    } catch (cause) {
      if (current() && at === epoch.current && read === catalogEpoch.current) {
        if (asset.config.auth_type === 'oauth' && oauthLink) {
          // Clear stale authorization link so the next click can request a fresh OAuth URL.
          setOauthLink('')
        }
        if (cause instanceof ExtensionRequestError && cause.code === 'stdio_image_recovery_queued' && cause.recoveryId) {
          setRuntimeRecovery({ assetId: asset.id, intentId: cause.recoveryId, startedAt: Date.now() })
          setNotice('本机服务镜像不存在，系统正在按已审核的软件来源自动恢复；完成后会自动重新读取工具。')
          return
        }
        // Availability failures and admission refusals do not prove that the
        // definitions changed. Reconcile validity with the persisted revision.
        try {
          const snapshot = await request<Catalog>(`/mcp/${asset.id}/catalog`, { cache: 'no-store' })
          if (current() && at === epoch.current && read === catalogEpoch.current) acceptCatalog(snapshot)
        } catch { /* Keep the last known snapshot; writes revalidate on the server. */ }
        if (current() && at === epoch.current && read === catalogEpoch.current) throw cause
      }
    }
  }
  useEffect(() => {
    if (!runtimeRecovery) return
    let active = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const recovery = runtimeRecovery
    const poll = async () => {
      if (!active || !current()) return
      if (Date.now() - recovery.startedAt >= 10 * 60 * 1000) {
        setRuntimeRecovery(null)
        setError('本机服务环境仍在恢复，已停止本页等待；重新打开连接可继续核对恢复状态。')
        return
      }
      try {
        const value = await request<{ state: string; error?: string }>(`/mcp/installations/${recovery.intentId}`, { cache: 'no-store' })
        if (!active || !current()) return
        if (value.state === 'repaired') {
          setRuntimeRecovery(null)
          await perform('恢复后读取工具', async () => {
            connecting.current = true
            try {
              const latest = await reload(recovery.assetId)
              if (current() && latest) await connectMcp(latest)
            } finally { connecting.current = false }
          })
          return
        }
        if (['failed', 'cancelled', 'removed'].includes(value.state)) {
          setRuntimeRecovery(null)
          setError(value.error || '本机服务环境自动恢复失败，请检查诊断记录后重试。')
          return
        }
      } catch (cause) {
        if (active && current() && Date.now() - recovery.startedAt >= 10 * 60 * 1000) {
          setRuntimeRecovery(null)
          setError(cause instanceof Error ? cause.message : '读取本机服务恢复状态失败，请重新打开连接核对。')
          return
        }
      }
      if (active && current()) timer = setTimeout(() => void poll(), 2000)
    }
    timer = setTimeout(() => void poll(), 500)
    return () => { active = false; clearTimeout(timer) }
  }, [runtimeRecovery])
  async function saveToolSelection(useForBot: boolean) {
    if (!selected || !catalog?.catalog || catalog.stale) return
    const tools = Object.fromEntries(catalog.catalog.tools.map(tool => [tool.name, {
      schema_digest: tool.schema_digest, enabled: !!tool.policy?.enabled,
      risk: tool.policy?.risk || 'write', require_approval: tool.policy?.require_approval ?? true,
    }]))
    const result = await request<{ catalog: Catalog; bindings: string[] | null }>(`/mcp/${selected.id}/setup`, json({
      expected_version: selected.version, tools, ...(useForBot ? { bot_id: botId } : {}),
    }, 'PUT'))
    if (current()) {
      acceptCatalog(result.catalog)
      if (result.bindings) setBindings(result.bindings)
      setNotice(catalog.catalog.tools.length && catalog.catalog.tools.every(tool => !tool.policy?.enabled) ? '工具选择已保存；所有工具已关闭。' : useForBot ? '已关联当前智能体。关闭后直接在会话中提出任务；新启动的任务会使用这些工具。' : '工具选择已保存。')
    }
  }
  async function saveConnection(connect = false) {
    const started = lifetime.current
    if (policyDirty()) throw new Error('请先保存工具选择。更改连接会使工具目录过期，不能同时沿用尚未确认的权限草稿。')
    const draft = advancedObject(advanced)
    typedConfig(draft, '高级配置')
    const extra = advancedConfig(draft)
    if (Array.isArray(extra.secret_header_names)) {
      extra.secret_header_names = extra.secret_header_names.map((v: unknown) => typeof v === 'string' ? v.trim() : v).filter(Boolean)
    }
    const { transport, url, auth_type, description, mode } = config
    const normalizedAuth = Object.fromEntries(authFields.map(key => {
      const val = config[key] ?? authDefaults[key]
      if (key === 'scopes' && Array.isArray(val)) return [key, val.map((item: unknown) => typeof item === 'string' ? item.trim() : item).filter(Boolean)]
      return [key, val]
    }))
    const budgets = Object.fromEntries(budgetFields.map(field => {
      const value = config[field.key] ?? field.value
      if (typeof value !== 'number' || !Number.isFinite(value) || value < field.min || value > field.max || field.step === 1 && !Number.isInteger(value)) throw new Error(`${field.label}必须在 ${field.min}–${field.max} 范围内`)
      return [field.key, value]
    }))
    const ownsDetails = connect && !shared && enabled
    connecting.current = ownsDetails
    try {
      let saved = selected
      if (!saved || formBaseline.current !== formValue()) {
        saved = await request<Asset>(selected ? `/mcp/${selected.id}` : '/mcp', json({
          name, config: { ...extra, ...normalizedAuth, ...Object.fromEntries(resourceFields.map(key => [key, config[key] ?? resourceDefaults[key]])), ...budgets, transport, url: transport === 'stdio' ? '' : url, auth_type, description, mode: transport === 'sse' ? 'legacy' : mode },
          visibility: shared ? 'shared' : 'personal', enabled, expected_version: selected?.version,
        }, selected ? 'PUT' : 'POST'))
        if (current()) {
          formBaseline.current = formValue()
          if (ownsDetails) connectionDetails.current = { asset: saved, retry: detailRetry }
          setSelected(saved); setAssets(values => [...values.filter(value => value.id !== saved.id), saved])
        }
      }
      const values = Object.fromEntries(Object.entries(secretValues).filter(([, value]) => value !== ''))
      if (Object.keys(values).length) {
        try {
          await request(`/mcp/${saved.id}/credentials`, json({ values, expected_version: saved.version }, 'PUT'))
          if (current() && started === lifetime.current) setSecretValues({})
        }
        catch (cause) { throw new Error(`连接配置已保存；凭据保存失败：${cause instanceof Error ? cause.message : '请重试'}`) }
      }
      const latest = await reload(saved.id)
      if (current()) setNotice('连接已保存。')
      if (connect && latest?.owned && latest.enabled) await connectMcp(latest)
      else if (ownsDetails && current()) setDetailRetry(value => value + 1)
    } catch (cause) {
      if (ownsDetails && current() && started === lifetime.current) setDetailRetry(value => value + 1)
      throw cause
    } finally {
      if (started === lifetime.current) connecting.current = false
    }
  }
  async function saveManagedTemplate() {
    const route = tab === 'source' ? '/sources' : '/stdio-templates'
    const definition = advancedObject(advanced)
    if (tab === 'stdio_template' && Array.isArray(definition.secret_env_names)) definition.secret_env_names = definition.secret_env_names.filter(value => value !== '')
    if (tab === 'stdio_template' && Array.isArray(definition.command)) definition.command = definition.command.filter(value => value !== '')
    const saved = await request<Asset>(selected ? `${route}/${selected.id}` : route, json({
      name, config: definition, enabled, expected_version: selected?.version,
    }, selected ? 'PUT' : 'POST'))
    await reload(saved.id)
    if (current()) setNotice('已保存')
  }
  async function saveSourceToken() {
    if (!selected) return
    await request(`/sources/${selected.id}/credentials`, json({ values: { 'source.token': secretValues['source.token'] }, expected_version: selected.version }, 'PUT'))
    await reload(selected.id)
    if (current()) setNotice('个人来源令牌已保存')
  }
  async function saveSkill() {
    const result = packageEditing && selected
      ? await request(`/skill-packages/${selected.id}/markdown`, json({ markdown, expected_version: selected.version }, 'PUT'))
      : await request('/skill-packages', json({ markdown, files: draftFiles, visibility: shared ? 'shared' : 'personal' }))
    await reload(result.asset.id)
    if (current()) setNotice('技能已创建。查看内容后选择安装，再关联当前智能体。')
  }
  async function createPersonalSource(source: Asset) {
    const stem = Array.from(source.name).slice(0, 100).join('') + '（我的来源）'
    let copyName = stem
    for (let suffix = 2; assets.some(asset => asset.kind === 'source' && asset.owned && asset.name === copyName); suffix++) copyName = `${stem} ${suffix}`
    const saved = await request<Asset>(`/sources/${source.id}/clone`, json({ name: copyName, expected_version: source.version }))
    await reload(saved.id)
  }
  function sourceFields() {
    let source: Config
    try { source = JSON.parse(advanced) } catch { source = {} }
    const provider = source.provider || 'github'
    const change = (key: string, value: string) => setAdvanced(JSON.stringify({ ...source, provider, [key]: value }, null, 2))
    const fields = provider === 'archive' ? [['url', '固定版本 ZIP 地址'], ['sha256', 'ZIP SHA-256']] : [...(provider === 'gitlab' ? [['base_url', 'GitLab 服务地址']] : []), ['repository', '仓库路径'], ['commit', '固定 commit（40 位）'], ['subdirectory', '技能目录']]
    return <>
      <label className="block space-y-1 text-sm">来源类型<select aria-label="技能来源类型" className={input} value={provider} onChange={event => setAdvanced(JSON.stringify({ provider: event.target.value, license: source.license || '', description: source.description || '', ...(event.target.value === 'gitlab' ? { base_url: 'https://gitlab.com' } : {}) }, null, 2))}><option value="github">GitHub 固定提交</option><option value="gitlab">GitLab 固定提交</option><option value="archive">HTTPS 固定摘要技能包</option></select></label>
      {fields.map(([key, label]) => <label key={key} className="block space-y-1 text-sm">{label}<input aria-label={label} className={input} value={source[key] || ''} onChange={event => change(key, event.target.value)} /></label>)}
      <label className="block space-y-1 text-sm">许可证<input aria-label="来源许可证" className={input} value={source.license || ''} onChange={event => change('license', event.target.value)} /></label>
      <label className="block space-y-1 text-sm">来源说明<textarea aria-label="来源说明" className={input} rows={2} value={source.description || ''} onChange={event => change('description', event.target.value)} /></label>
      <label className="block space-y-1 text-sm">来源认证<select aria-label="来源认证" className={input} value={source.auth_type || 'none'} onChange={event => change('auth_type', event.target.value)}><option value="none">公开 · 无凭据</option><option value="token">私有 · 用户自己的访问令牌</option></select></label>
      {provider === 'archive' && <details><summary className="cursor-pointer text-sm">发布者签名（可选）</summary><p className="my-2 text-xs text-slate-500 dark:text-slate-400">使用管理员独立核对的 Ed25519 公钥。签名覆盖完整 ZIP 原始字节；签名通过仍需审核技能内容。</p>{[['public_key', 'Ed25519 公钥（Base64）'], ['signature', 'ZIP 签名（Base64）']].map(([key, label]) => <label key={key} className="mt-2 block space-y-1 text-sm">{label}<input aria-label={label} className={input} value={source[key] || ''} onChange={event => { const next = { ...source, provider }; if (event.target.value) next[key] = event.target.value; else delete next[key]; setAdvanced(JSON.stringify(next, null, 2)) }} /></label>)}</details>}
    </>
  }
  function stdioFields() {
    const change = (key: string, value: unknown) => {
      try { setAdvanced(JSON.stringify({ ...advancedObject(advanced), [key]: value }, null, 2)); setError('') }
      catch (cause) { setError((cause as Error).message) }
    }
    return <div className="space-y-4">
      {extra.market_package && <section className="space-y-2 text-sm" aria-label="目录包关联">
        <p className="font-medium">{extra.market_package.registry_type} · {extra.market_package.identifier}</p>
        <p className="break-all text-xs text-slate-500 dark:text-slate-400">版本 {extra.market_package.version} · {extra.market_package.server_name}</p>
        <p className="text-sm leading-6 text-slate-500 dark:text-slate-400">这是给此包准备的服务器运行环境。将审核过的软件和依赖预装进镜像，填写下面的镜像与启动程序并保存。完成后，用户在发现列表中点击“添加”即可创建个人连接，无需再选择模板或输入命令。</p>
        <details className="text-xs leading-6 text-slate-500 dark:text-slate-400"><summary className="w-fit cursor-pointer">服务器部署要求</summary><p>服务进程需要 Docker 客户端和受控容器权限，并设置 TC_STUDIO_EXTENSION_DOCKER_ENABLED=true。此手工模板的镜像需提前准备完整依赖；标准 npm / PyPI 包可以直接添加并由系统自动准备。需要联网的服务使用部署批准的隔离网络。</p></details>
      </section>}
      <label className="block space-y-1 text-sm">容器镜像（固定 SHA-256）<input aria-label="启动模板镜像" className={input} value={typeof extra.image === 'string' ? extra.image : ''} placeholder="registry.example/mcp@sha256:…" onChange={event => change('image', event.target.value)} /></label>
      <label className="block space-y-1 text-sm">启动命令与参数（每行一项）<textarea aria-label="启动模板命令" className={input + ' font-mono text-xs'} rows={4} value={Array.isArray(extra.command) ? extra.command.join('\n') : ''} placeholder={'/usr/local/bin/node\n/app/server.js'} onChange={event => change('command', event.target.value.split('\n'))} /></label>
      <p className="text-xs text-slate-500 dark:text-slate-400">第一项是镜像内可执行程序的绝对路径，后面每行是一个参数。不是 shell 命令，不需要引号拼接。</p>
      <div className="grid gap-4 sm:grid-cols-2"><label className="block space-y-1 text-sm">需要用户提供的密钥名称<input aria-label="启动模板密钥名称" className={input} value={Array.isArray(extra.secret_env_names) ? extra.secret_env_names.join(', ') : ''} placeholder="ACCESS_TOKEN, API_KEY" onChange={event => change('secret_env_names', event.target.value.split(',').map(value => value.trim()))} /></label>
        <label className="block space-y-1 text-sm">容器网络<input aria-label="启动模板网络" className={input} value={typeof extra.network === 'string' ? extra.network : 'none'} onChange={event => change('network', event.target.value)} /></label></div>
      <p className="text-xs text-slate-500 dark:text-slate-400">密钥名称使用大写英文与下划线，实际值由用户在个人连接里填写。网络默认 none（无网络），其他网络必须由部署管理员预先批准。</p>
      <label className="block space-y-1 text-sm">模板用途<textarea aria-label="启动模板用途" className={input} rows={2} value={typeof extra.description === 'string' ? extra.description : ''} onChange={event => change('description', event.target.value)} /></label>
      <details><summary className="cursor-pointer text-sm">配置 JSON</summary><textarea aria-label="模板配置 JSON" className={input + ' mt-3 font-mono text-xs'} rows={10} value={advanced} onChange={event => setAdvanced(event.target.value)} /></details>
    </div>
  }
  async function upload(file: File, upgrade = false) {
    if (file.size > 16 * 1024 * 1024) throw new Error('技能 ZIP 不能超过 16 MiB')
    const form = new FormData(); form.append('file', file)
    const query = upgrade && selected ? `?asset_id=${selected.id}&expected_version=${selected.version}` : `?visibility=${shared ? 'shared' : 'personal'}`
    const result = await request('/skill-packages/import' + query, { method: 'POST', body: form })
    await reload(result.asset.id)
    if (current()) setNotice('包已检查。请查看许可证和运行时要求，再安装所选版本。')
  }
  async function uploadFiles(files: File[], upgrade = false) {
    if (!files.length || files.length > 512) throw new Error('请选择 1–512 个技能文件')
    if (files.some(file => file.size > 4 * 1024 * 1024) || files.reduce((total, file) => total + file.size, 0) > 32 * 1024 * 1024) throw new Error('单文件不能超过 4 MiB，全部文件不能超过 32 MiB')
    const form = new FormData()
    files.forEach(file => form.append('files', file, file.webkitRelativePath || file.name))
    const query = upgrade && selected ? `?asset_id=${selected.id}&expected_version=${selected.version}` : `?visibility=${shared ? 'shared' : 'personal'}`
    const result = await request('/skill-packages/import-files' + query, { method: 'POST', body: form })
    await reload(result.asset.id)
    if (current()) setNotice('文件已检查并登记。请核对版本后选择安装。')
  }
  async function importConnection(file: File) {
    if (file.size > 128 * 1024) throw new Error('连接配置不能超过 128 KiB')
    const started = lifetime.current
    const text = await file.text()
    let parsed: any = null
    try { parsed = JSON.parse(text) } catch { /* Preview validates full document syntax. */ }
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed) && parsed.config !== undefined) {
      if (!parsed.config || Array.isArray(parsed.config) || typeof parsed.config !== 'object') throw new Error('导入配置格式无效')
      typedConfig(parsed.config, '导入配置')
    }
    if (!current() || started !== lifetime.current) return
    choose(null, 'mcp'); setImportText(text); setImportDraftDirty(true); setNotice('已载入配置草稿。先预览转换结果，再逐项添加。')
  }
  const editable = (!selected || selected.owned || selected.visibility === 'shared' && canAdmin) && !agentDraftDirty && !runtimeDraftDirty
  const definitionEditable = editable && !selected?.config.template_id
  function authField(key: string, value: any) {
    setConfig(previous => ({ ...previous, [key]: value }))
    try { const extra = JSON.parse(advanced); if (extra && !Array.isArray(extra) && typeof extra === 'object') { delete extra[key]; setAdvanced(JSON.stringify(extra, null, 2)) } } catch { /* Preserve invalid JSON for correction. */ }
  }
  let extra: Config = {}
  try { extra = advancedObject(advanced) } catch { /* Invalid drafts remain editable and never enter typed controls. */ }
  const headerNames = Array.isArray(extra.secret_header_names) ? extra.secret_header_names.filter((field: any) => typeof field === 'string') : []
  const credentialFields = config.auth_type === 'bearer' ? ['token'] : config.auth_type === 'api-key' ? ['api_key'] : config.auth_type === 'private-key-jwt' ? ['private_key'] : config.auth_type === 'enterprise' ? ['client_secret', 'idp.client_secret', 'idp.subject_token'] : ['oauth', 'client-credentials'].includes(config.auth_type) ? ['client_secret'] : config.auth_type === 'headers' ? headerNames.map((field: string) => 'header.' + field) : []
  const credentialLabels: Record<string, string> = { client_secret: 'MCP 客户端密钥', private_key: '客户端签名私钥（PEM）', 'idp.client_secret': '企业 IdP 客户端密钥', 'idp.subject_token': '当前用户的企业登录令牌' }
  if (config.transport === 'stdio') {
    const template = assets.find(value => value.id === extra.stdio_template_id)
    credentialFields.push(...(selected?.runtime_environment || template?.config.secret_env_names || []).map((field: string) => 'env.' + field))
  }
  const missingCredentials = credentialFields.filter(field => !(config.auth_type === 'oauth' && field === 'client_secret' && (!config.token_endpoint_auth_method || config.token_endpoint_auth_method === 'none')) && !selected?.credentials[field]?.configured)
  const selectedToolCount = (catalog?.catalog?.tools || []).filter(tool => tool.policy?.enabled).length
  const linked = !!selected && bindings.includes(selected.id)
  const connectionState = runtimeRecovery ? '正在自动恢复本机运行环境' : !mcpAccess?.allowed ? mcpAccess?.reason || '暂时无法确认当前账户的使用权限' : !selected?.enabled ? '连接已停用' : missingCredentials.length ? '需要填写服务凭据'
    : detailLoading ? '正在读取连接状态' : !catalog?.catalog ? '已添加，尚未连接'
      : catalog.stale ? '需要重新读取工具' : policyDirty() ? '工具选择尚未保存'
        : !selectedToolCount && catalog.catalog.tools.length ? linked ? '所有工具已关闭' : '请选择需要的工具' : !linked ? '尚未用于当前智能体' : '已为当前智能体配置'
  const close = () => {
    discardThen(() => { requests.current.forEach(controller => controller.abort()); onClose() })
  }
  const tabs = [['skill_package', '技能包'], ['mcp', 'MCP']]
  const utility = ['storage', 'history', 'mcp_diagnostics'].includes(tab)
  const sections = family === 'skill_package' ? [['skill_package', '我的技能包'], ['market_skill_package', '发现技能包']] : [['mcp', '我的连接'], ['market_mcp', '发现 MCP']]
  const advancedPage = utility || ['source', 'stdio_template'].includes(tab)
  const utilities = [['source', '仓库与私有来源'], ...(canAdmin ? [['stdio_template', '本机运行环境'], ['mcp_diagnostics', 'MCP 诊断']] : []), ['storage', '容量与配额'], ['history', '诊断记录']]
  const visibleAssets = assets.filter(asset => tab === 'mcp_diagnostics' ? asset.kind === 'mcp' && asset.owned && asset.visibility === 'personal' : asset.kind === tab)
  const assetLabel = ['mcp', 'mcp_diagnostics'].includes(tab) ? '连接' : tab === 'skill_package' ? '技能包' : tab === 'source' ? '来源' : '模板'
  const hasAssets = ['skill_package', 'mcp', 'source', 'stdio_template', 'mcp_diagnostics'].includes(tab)
  const saveAction = tab === 'mcp' && editable && (!selected || mcpPage === 'connection') ? { label: shared ? '保存共享模板' : '保存并连接', run: () => saveConnection(true) }
    : tab === 'skill_package' && (!selected || packageEditing) ? { label: packageEditing ? '发布新版本' : shared ? '发布共享技能包' : '保存技能包', run: saveSkill }
      : ['source', 'stdio_template'].includes(tab) && canAdmin && selected?.visibility !== 'personal' ? { label: tab === 'source' ? '保存技能来源' : '保存启动模板', run: saveManagedTemplate }
        : tab === 'source' && selected?.owned && selected.config.auth_type === 'token' ? { label: '保存来源令牌', run: saveSourceToken } : null
  const connectionDirty = Object.values(secretValues).some(Boolean) || formBaseline.current !== formValue()
  const mcpPolicySaveReady = !!selected && selected.kind === 'mcp' && selected.owned && selected.enabled
    && !busy && !runtimeRecovery && !detailLoading && !detailError && !agentDraftDirty && !runtimeDraftDirty
    && !!catalog?.catalog && !catalog.stale
  const mcpAssociationReady = mcpPolicySaveReady && !!mcpAccess?.allowed && !connectionDirty && !missingCredentials.length
    && !!(selectedToolCount || catalog.catalog.resources.length || catalog.catalog.prompts.length)
  function saveCurrent() {
    if (!saveAction) return
    const action = () => void perform('保存中', saveAction.run)
    if (packageDraftDirty) setConfirmation({ title: '放弃尚未添加的包信息？', description: '本次保存连接设置，包表单中的信息尚未提交。继续保存将放弃这些包信息。', confirmLabel: '放弃包信息并保存连接', action })
    else action()
  }

  return createPortal(<><dialog ref={dialog} onCancel={event => { event.preventDefault(); close() }} aria-labelledby="extensions-title" className={dialogStyles.shell}>
    <div className="flex h-full min-h-0 flex-col">
    <header className={dialogStyles.header}><div><h2 ref={title} tabIndex={-1} id="extensions-title" className={dialogStyles.title}>我的扩展</h2><p className={dialogStyles.subtitle}>安装技能、连接外部工具，为当前智能体扩展能力</p></div><button type="button" className={dialogStyles.close} aria-label="关闭我的扩展" onClick={close}><X className="h-5 w-5" /></button></header>
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex shrink-0 items-center justify-between gap-x-4 border-b border-slate-200 px-5 sm:px-6 dark:border-slate-800">
        <div role="tablist" aria-label="扩展类型" className="flex gap-5">{tabs.map(([kind, label]) => <button type="button" role="tab" key={kind} id={`extension-tab-${kind}`} aria-selected={family === kind} aria-controls="extension-content" tabIndex={family === kind ? 0 : -1} disabled={!loaded} onClick={() => { if (family !== kind || advancedPage) selectAsset(null, kind) }} onKeyDown={event => {
          const direction = ['ArrowDown', 'ArrowRight'].includes(event.key) ? 1 : ['ArrowUp', 'ArrowLeft'].includes(event.key) ? -1 : 0
          if (!direction && !['Home', 'End'].includes(event.key)) return
          event.preventDefault()
          const index = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (tabs.findIndex(value => value[0] === kind) + direction + tabs.length) % tabs.length
          if (selectAsset(null, tabs[index][0])) event.currentTarget.parentElement?.querySelector<HTMLButtonElement>(`#extension-tab-${tabs[index][0]}`)?.focus()
        }} className={`min-h-11 shrink-0 cursor-pointer border-b-2 py-3 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 disabled:cursor-default disabled:opacity-50 ${family === kind ? 'border-blue-600 text-blue-700 dark:border-blue-400 dark:text-blue-300' : 'border-transparent text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'}`}>{label}</button>)}</div>
        <details ref={more} className="relative" onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) event.currentTarget.open = false }} onKeyDown={event => { if (event.key === 'Escape' && more.current?.open) { event.preventDefault(); event.stopPropagation(); more.current.open = false; more.current.querySelector('summary')?.focus() } }}>
          <summary aria-label="更多扩展操作" className="flex min-h-9 cursor-pointer list-none items-center gap-1 rounded-md px-3 text-sm text-slate-600 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-blue-500 dark:text-slate-400 dark:hover:bg-slate-800">更多<ChevronDown aria-hidden="true" className="h-4 w-4" /></summary>
          <nav aria-label="扩展高级管理" className="absolute right-0 z-20 mt-1 min-w-44 rounded-md border border-slate-200 bg-white p-1 shadow-sm dark:border-slate-700 dark:bg-slate-900">{utilities.map(([kind, label]) => <button type="button" key={kind} id={`extension-utility-${kind}`} aria-current={tab === kind ? 'page' : undefined} disabled={!loaded} className="block min-h-9 w-full cursor-pointer rounded px-3 py-2 text-left text-sm hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-blue-500 disabled:opacity-50 dark:hover:bg-slate-800" onClick={() => { if (more.current) more.current.open = false; if (selectAsset(null, kind)) title.current?.focus() }}>{label}</button>)}</nav>
        </details>
      </div>
      {!advancedPage && <nav aria-label={family === 'skill_package' ? '技能功能' : 'MCP 功能'} className="flex shrink-0 gap-1 overflow-x-auto border-b border-slate-200 px-3 py-2 sm:px-4 dark:border-slate-800">{sections.map(([kind, label]) => <Button type="button" key={kind} size="sm" variant="ghost" aria-current={tab === kind ? 'page' : undefined} disabled={!loaded} className={`shrink-0 text-sm font-medium ${tab === kind ? 'bg-slate-100 text-slate-900 dark:bg-slate-800 dark:text-slate-100' : 'text-slate-500 dark:text-slate-400'}`} onClick={() => { if (tab !== kind) selectAsset(null, kind) }}>{label}</Button>)}</nav>}
      {advancedPage && <div className="flex min-h-12 shrink-0 items-center gap-3 border-b border-slate-200 px-5 text-sm dark:border-slate-800 sm:px-6"><button type="button" aria-label={`返回${family === 'skill_package' ? '我的技能' : '我的连接'}`} className="extension-action text-slate-500 dark:text-slate-400" disabled={!loaded} onClick={() => selectAsset(null, family === 'skill_package' ? 'skill_package' : 'mcp')}>返回{family === 'skill_package' ? '我的技能' : '我的连接'}</button><span className="text-slate-300 dark:text-slate-600">/</span><span>{utilities.find(([kind]) => kind === tab)?.[1]}</span></div>}
      <div id="extension-content" role={utility ? 'region' : 'tabpanel'} aria-labelledby={`extension-${advancedPage ? 'utility-' + tab : 'tab-' + family}`} className="flex min-h-0 min-w-0 flex-1 flex-col sm:flex-row">
      {hasAssets && <aside aria-label={`${assetLabel}列表`} className="grid shrink-0 grid-cols-[minmax(0,1fr)_auto] items-end gap-2 border-b border-slate-200 p-3 sm:flex sm:w-52 sm:min-h-0 sm:flex-col sm:items-stretch sm:border-b-0 sm:border-r sm:py-5 dark:border-slate-800">
        <label className="block text-sm sm:hidden">选择{assetLabel}<select aria-label="已保存的扩展" disabled={!loaded} className={input + ' mt-1'} value={selected?.id || ''} onChange={event => selectAsset(visibleAssets.find(asset => asset.id === event.target.value) || null)}><option value="">{visibleAssets.length ? `选择已保存的${assetLabel}` : `暂无已保存的${assetLabel}`}</option>{visibleAssets.map(asset => <option key={asset.id} value={asset.id}>{asset.name} · {asset.visibility === 'shared' ? '共享' : '个人'}{bindings.includes(asset.id) ? ' · 已关联' : ''}{!asset.enabled ? ' · 已停用' : ''}</option>)}</select></label>
        <div className="hidden min-h-0 flex-1 overflow-y-auto sm:block"><p className="mb-2 px-2 text-xs text-slate-500 dark:text-slate-400">{assetLabel} · {visibleAssets.length}</p><div className="space-y-1">{visibleAssets.map(asset => <button type="button" disabled={!loaded} aria-current={asset.id === selected?.id ? 'true' : undefined} key={asset.id} onClick={() => selectAsset(asset)} className={`block min-h-11 w-full cursor-pointer rounded-md px-2 py-2 text-left text-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 disabled:opacity-50 ${asset.id === selected?.id ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-200' : 'hover:bg-slate-100 dark:hover:bg-slate-800'}`}><span className="block truncate" title={asset.name}>{asset.name}</span><span className="text-xs text-slate-600 dark:text-slate-400">{asset.visibility === 'shared' ? '共享模板' : '个人'}{asset.kind === 'mcp' ? ` · ${asset.config?.transport === 'sse' ? 'SSE' : asset.config?.transport === 'stdio' ? '本机' : 'HTTP'}` : ''}{bindings.includes(asset.id) ? ' · 已关联' : ''}{!asset.enabled ? ' · 已停用' : ''}</span></button>)}</div>{!visibleAssets.length && <p className="px-2 py-4 text-xs text-slate-500 dark:text-slate-400">暂无已保存的{assetLabel}</p>}</div>
        {tab !== 'mcp_diagnostics' && <div className="flex flex-wrap gap-2 sm:order-first sm:flex-col">
        {(!['source', 'stdio_template'].includes(tab) || canAdmin) && <Button type="button" size="sm" variant="outline" disabled={!loaded} onClick={() => selectAsset(null)}>新建{assetLabel}</Button>}
        {tab === 'mcp' && <label className={`extension-upload ${!loaded ? 'pointer-events-none opacity-50' : ''}`}>导入连接 JSON<input type="file" accept=".json,application/json" className="sr-only" disabled={!loaded} onChange={event => { const file = event.target.files?.[0]; if (file) discardThen(() => void perform('读取连接配置', () => importConnection(file))); event.target.value = '' }} /></label>}
        </div>}
      </aside>}
      <main className={`extension-workspace space-y-5 overscroll-contain ${dialogStyles.content}`}>
        <fieldset disabled={!!busy || !!runtimeRecovery} className="min-w-0 space-y-5">
          {detailLoading && <p role="status" className="text-sm text-slate-500 dark:text-slate-400">读取扩展详情中…</p>}
          {detailError && <div className="space-y-2"><p role="alert" className="text-sm text-rose-600">{detailError}</p><Button type="button" size="sm" variant="outline" onClick={() => setDetailRetry(value => value + 1)}>重试读取详情</Button></div>}
          {tab === 'mcp' && !selected && <div className="rounded-lg border border-slate-200 p-4 dark:border-slate-800"><McpPackageInstallPanel key={packageFormKey} refreshKey={assets.length} onDraftChange={setPackageDraftDirty} onChanged={async () => { await reload('') }} onManage={id => { discardThen(() => void perform('读取扩展', () => reload(id))) }} /></div>}
          {tab === 'mcp' && !selected && <div className="rounded-lg border border-slate-200 p-4 dark:border-slate-800"><McpConfigImportPanel key={`import:${packageFormKey}`} initialText={importText} request={request} run={perform} onDraftChange={setImportDraftDirty} onAdded={async () => { const value = await request<{ assets: Asset[] }>(''); if (current()) setAssets(value.assets) }} onManage={id => { discardThen(() => void perform('读取扩展', () => reload(id))) }} /></div>}
          {['market_skill_package', 'market_mcp'].includes(tab) && <ExtensionMarketPanel key={tab} provider={tab === 'market_skill_package' ? 'skill-packages' : 'mcp'} onChanged={async () => { await reload('') }} onManage={async id => { await perform('读取扩展', () => reload(id)) }} onPrepareStdio={(packageName, reference) => {
            if (!canAdmin) return
            choose(null, 'stdio_template'); setName(packageName.slice(0, 128))
            setAdvanced(JSON.stringify({ market_package: reference, network: 'none', secret_env_names: [] }, null, 2))
          }} />}
          {tab === 'storage' && (usage ? <StorageUsage value={usage} /> : <Button type="button" variant="outline" onClick={() => void perform('读取容量', async () => { const value = await request<Usage>('/storage', { cache: 'no-store' }); if (current()) setUsage(value) })}>重试读取容量</Button>)}
          {tab === 'history' && <ExtensionHistoryPanel onSelect={id => { const asset = assets.find(value => value.id === id); if (asset) selectAsset(asset); else setNotice('对应扩展已变化，请关闭后重新打开我的扩展以核对。') }} />}
          {tab === 'mcp_diagnostics' && canAdmin && <>
            <h3 className="text-base font-semibold">{selected?.name || 'MCP 诊断'}</h3>
            {selected ? <>
              <p className="text-sm leading-6 text-slate-500 dark:text-slate-400">用于排查当前账户的连接限流、排队和协议通知。工具在调用时自动连接，日常使用无需操作此页。</p>
              <McpCapacityPanel key={`capacity:${selected.id}`} assetId={selected.id} version={selected.version} enabled={selected.enabled} />
              <details key={selected.id} onToggle={event => setDiagnostics(event.currentTarget.open)} className="border-t border-slate-200 pt-4 dark:border-slate-800">
                <summary aria-label="变更通知测试" className="w-fit cursor-pointer text-sm text-slate-500 dark:text-slate-400">变更通知测试</summary>
                {diagnostics && <div className="mt-4 space-y-4">
                  <p className="text-sm leading-6 text-slate-500 dark:text-slate-400">仅用于测试服务是否会主动通知工具、资源或提示发生变化。它不负责启动 MCP，也不是工具调用的前置步骤。</p>
                  <McpObservationPanel key={`observation:${selected.id}`} assetId={selected.id} personal resources={(catalog?.catalog?.resources || []).filter(resource => typeof resource.uri === 'string').map(resource => ({ uri: resource.uri, name: resource.name }))} enabled={selected.enabled} onCatalogStale={() => setCatalog(value => value ? { ...value, stale: true } : value)} />
                </div>}
              </details>
            </> : <p className="text-sm leading-6 text-slate-500 dark:text-slate-400">选择要排查的个人连接。此处不读取其他用户的凭据或运行调用。</p>}
          </>}
          {tab === 'mcp' && <>
            <h3 className="text-base font-semibold">{selected ? selected.name : '新建 MCP 连接'}</h3>
            {selected?.visibility === 'shared' && <div className="flex items-center justify-between gap-3 text-sm"><p className="text-slate-500 dark:text-slate-400">共享模板保存连接定义；个人授权保存在自己的连接中。</p><Button variant="outline" onClick={() => void perform('创建个人连接', async () => { const value = await request<Asset>(`/mcp/${selected.id}/clone`, json({ name: Array.from(selected.name).slice(0, 120).join('') + '（我的连接）' })); await reload(value.id) })}>创建个人连接</Button></div>}
            {selected && <div role="tablist" aria-label="MCP 连接内容" className="flex gap-4 border-b border-slate-200 dark:border-slate-800">{[['tools', '工具与使用'], ['connection', '连接设置']].filter(([page]) => page === 'connection' || selected.visibility !== 'shared').map(([page, label]) => <button key={page} type="button" role="tab" id={`mcp-page-${page}`} aria-selected={mcpPage === page} aria-controls={`mcp-content-${page}`} tabIndex={mcpPage === page ? 0 : -1} className={`min-h-10 cursor-pointer border-b-2 pb-2 text-sm font-medium focus-visible:outline-2 focus-visible:outline-blue-500 ${mcpPage === page ? 'border-blue-600 text-blue-700 dark:text-blue-300' : 'border-transparent text-slate-500 dark:text-slate-400'}`} onClick={() => setMcpPage(page)} onKeyDown={event => {
              if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
              event.preventDefault(); const next = selected.visibility === 'shared' ? 'connection' : event.key === 'Home' ? 'tools' : event.key === 'End' ? 'connection' : page === 'tools' ? 'connection' : 'tools'
              setMcpPage(next); event.currentTarget.parentElement?.querySelector<HTMLButtonElement>(`#mcp-page-${next}`)?.focus()
            }}>{label}</button>)}</div>}
            <div id="mcp-content-connection" role={selected ? 'tabpanel' : undefined} aria-labelledby={selected ? 'mcp-page-connection' : undefined} hidden={!!selected && mcpPage !== 'connection'} className={`space-y-5 ${!selected ? 'rounded-lg border border-slate-200 p-4 dark:border-slate-800' : ''}`}>
            {!selected && <p className="text-sm leading-6 text-slate-500 dark:text-slate-400">填写服务地址和服务商要求的凭据，保存后会连接并读取可用工具。</p>}
            {selected?.config.template_id && <p className="text-sm text-slate-500 dark:text-slate-400">连接定义沿用共享模板。可修改个人名称、凭据和工具权限；如需不同服务地址，请新建独立连接。</p>}
            <div className="grid gap-4 sm:grid-cols-2">
              <label className="space-y-1 text-sm">名称<input className={input} value={name} disabled={!editable} onChange={event => setName(event.target.value)} /></label>
              <label className="space-y-1 text-sm">连接方式<select aria-label="连接方式" className={input} value={config.transport} disabled={!definitionEditable} onChange={event => { try { const transport = event.target.value, value = advancedObject(advanced); if (transport !== 'stdio') { delete value.build_artifact_id; delete value.stdio_template_id; delete value.stdio_template_version; setAdvanced(JSON.stringify(value, null, 2)) }; setConfig({ ...config, transport, ...(transport === 'stdio' ? { url: '', auth_type: ['none', 'headers'].includes(config.auth_type) ? config.auth_type : 'none' } : {}), mode: transport === 'sse' ? 'legacy' : 'auto' }); setSecretValues({}); setError('') } catch (cause) { setError((cause as Error).message) } }}><option value="streamable-http">远程 HTTP（推荐）</option><option value="sse">远程 SSE（兼容旧服务）</option><option value="stdio">服务器本地服务（stdio）</option></select></label>
              {config.transport !== 'stdio' ? <label className="space-y-1 text-sm sm:col-span-2">服务地址<input className={input} placeholder="https://service.example/mcp" value={config.url} disabled={!definitionEditable} onChange={event => setConfig({ ...config, url: event.target.value })} /></label> : extra.build_artifact_id ? <p className="text-sm text-slate-500 dark:text-slate-400 sm:col-span-2">此服务使用系统已准备的固定版本容器。</p> : <label className="space-y-1 text-sm sm:col-span-2">本机服务<select aria-label="stdio 执行模板" className={input} value={typeof extra.stdio_template_id === 'string' ? extra.stdio_template_id : ''} disabled={!definitionEditable} onChange={event => { try { const value = advancedObject(advanced); setAdvanced(JSON.stringify({ ...value, stdio_template_id: event.target.value, stdio_template_version: 0 }, null, 2)); setError('') } catch (cause) { setError((cause as Error).message) } }}><option value="">选择已准备的本机服务</option>{assets.filter(value => value.kind === 'stdio_template' && value.enabled).map(value => <option key={value.id} value={value.id}>{value.name}</option>)}</select></label>}
              {config.transport === 'stdio' && extra.build_artifact_id && selected?.runtime_package?.identifier && <p className="break-all text-xs text-slate-500 dark:text-slate-400 sm:col-span-2">{selected.runtime_package.registry_type} · {selected.runtime_package.identifier} · {selected.runtime_package.resolved_version}</p>}
              {config.transport === 'stdio' && !extra.build_artifact_id && extra.stdio_template_id && <div className="space-y-2 text-xs leading-5 text-slate-500 dark:text-slate-400 sm:col-span-2">
                <p>镜像和启动命令由运行环境模板管理。{canAdmin ? '修改模板后，需要重新选择本机服务并保存连接，重新核对工具。' : '如需修改，请联系管理员；个人凭据仍在此连接中保存。'}</p>
                {canAdmin && assets.some(asset => asset.kind === 'stdio_template' && asset.id === extra.stdio_template_id) && <Button type="button" size="sm" variant="outline" onClick={() => {
                  const template = assets.find(asset => asset.kind === 'stdio_template' && asset.id === extra.stdio_template_id)
                  if (template) selectAsset(template, 'stdio_template')
                }}>管理此运行环境</Button>}
              </div>}
              {config.transport === 'stdio' && !extra.build_artifact_id && !assets.some(value => value.kind === 'stdio_template' && value.enabled) && <p className="text-sm leading-6 text-slate-500 dark:text-slate-400 sm:col-span-2">可以在“发现 MCP”中添加，或从 npm / PyPI 包自动准备本机服务。特殊运行环境由管理员提供。</p>}
              <label className="space-y-1 text-sm">认证方式<select aria-label="认证方式" className={input} value={config.auth_type} disabled={!definitionEditable} onChange={event => { const value = event.target.value; setSecretValues({}); setConfig({ ...config, auth_type: value, client_metadata_url: value === 'oauth' ? config.client_metadata_url || '' : '', token_endpoint_auth_method: value === 'private-key-jwt' ? 'none' : value !== 'oauth' && oauthTypes.includes(value) && (!config.token_endpoint_auth_method || config.token_endpoint_auth_method === 'none') ? 'client_secret_basic' : config.token_endpoint_auth_method || 'none' }) }}>{[['none', '无认证'], ['bearer', 'Bearer Token'], ['api-key', 'API Key'], ['headers', '自定义凭据头'], ['oauth', '个人 OAuth'], ['client-credentials', '机器 · Client Credentials'], ['private-key-jwt', '机器 · 私钥 JWT'], ['enterprise', '企业管理授权 · ID-JAG']].filter(([value]) => config.transport !== 'stdio' || value === 'none' || value === config.auth_type).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
              {config.auth_type === 'api-key' && <label className="space-y-1 text-sm">API Key 请求头名称<input aria-label="API Key 请求头名称" className={input} placeholder="X-API-Key" disabled={!definitionEditable} value={typeof extra.api_key_header === 'string' ? extra.api_key_header : 'X-API-Key'} onChange={event => { try { const next = { ...advancedObject(advanced) }; const value = event.target.value; if (!value || value === 'X-API-Key') delete next.api_key_header; else next.api_key_header = value; setAdvanced(JSON.stringify(next, null, 2)); setError('') } catch (cause) { setError((cause as Error).message) } }} /></label>}
              {config.auth_type === 'headers' && <label className="space-y-1 text-sm sm:col-span-2">自定义凭据头名称（逗号分隔）<input aria-label="自定义凭据头名称" className={input} placeholder="X-API-Key, X-Workspace-ID" disabled={!definitionEditable} value={Array.isArray(extra.secret_header_names) ? extra.secret_header_names.join(', ') : ''} onChange={event => { try { const names = event.target.value === '' ? [] : event.target.value.split(',').map(item => item.trim()); const next = { ...advancedObject(advanced) }; if (names.length) next.secret_header_names = names; else delete next.secret_header_names; setAdvanced(JSON.stringify(next, null, 2)); setError('') } catch (cause) { setError((cause as Error).message) } }} /></label>}
            </div>
            {oauthTypes.includes(config.auth_type) && <div className="grid gap-4 sm:grid-cols-2">
              <label className="space-y-1 text-sm">MCP 授权服务器 issuer<input aria-label="MCP 授权服务器 issuer" className={input} value={config.oauth_issuer || ''} disabled={!definitionEditable} placeholder={config.auth_type === 'oauth' ? '可选，填写后固定授权服务器' : 'https://auth.example.com'} onChange={event => authField('oauth_issuer', event.target.value)} /></label>
              <label className="space-y-1 text-sm">MCP client_id<input aria-label="MCP client_id" className={input} value={config.client_id || ''} disabled={!definitionEditable} placeholder={config.auth_type === 'oauth' ? '可选，留空使用动态注册' : '填写预注册客户端 ID'} onChange={event => authField('client_id', event.target.value)} /></label>
              <label className="space-y-1 text-sm">Scope（逗号或空格分隔）<input aria-label="OAuth scope" className={input} value={(config.scopes || []).join(', ')} disabled={!definitionEditable} onChange={event => authField('scopes', event.target.value === '' ? [] : event.target.value.split(/[\s,]+/))} /></label>
              {config.auth_type !== 'private-key-jwt' && <label className="space-y-1 text-sm">MCP 客户端认证<select aria-label="MCP 客户端认证" className={input} value={config.token_endpoint_auth_method || 'none'} disabled={!definitionEditable} onChange={event => authField('token_endpoint_auth_method', event.target.value)}>{config.auth_type === 'oauth' && <option value="none">公共客户端（无密钥）</option>}<option value="client_secret_basic">Client Secret Basic</option><option value="client_secret_post">Client Secret Post</option></select></label>}
              {config.auth_type === 'oauth' && <label className="space-y-1 text-sm sm:col-span-2">客户端元数据地址（CIMD，可选）<input aria-label="客户端元数据地址" className={input} value={config.client_metadata_url || ''} disabled={!definitionEditable} onChange={event => authField('client_metadata_url', event.target.value)} /></label>}
              {config.auth_type === 'private-key-jwt' && <><label className="space-y-1 text-sm">签名算法<select aria-label="JWT 签名算法" className={input} value={config.jwt_algorithm || 'RS256'} disabled={!definitionEditable} onChange={event => authField('jwt_algorithm', event.target.value)}><option value="RS256">RS256 · RSA 2048–4096</option><option value="ES256">ES256 · P-256</option></select></label><label className="space-y-1 text-sm">签名密钥 ID（kid，可选）<input aria-label="JWT kid" className={input} value={config.jwt_key_id || ''} disabled={!definitionEditable} onChange={event => authField('jwt_key_id', event.target.value)} /></label></>}
              {config.auth_type === 'enterprise' && <>
                <label className="space-y-1 text-sm">企业 IdP issuer<input aria-label="企业 IdP issuer" className={input} value={config.idp_issuer || ''} disabled={!definitionEditable} onChange={event => authField('idp_issuer', event.target.value)} /></label>
                <label className="space-y-1 text-sm">企业 IdP client_id<input aria-label="企业 IdP client_id" className={input} value={config.idp_client_id || ''} disabled={!definitionEditable} onChange={event => authField('idp_client_id', event.target.value)} /></label>
                <label className="space-y-1 text-sm">企业 IdP 客户端认证<select aria-label="企业 IdP 客户端认证" className={input} value={config.idp_token_auth_method || 'client_secret_post'} disabled={!definitionEditable} onChange={event => authField('idp_token_auth_method', event.target.value)}><option value="client_secret_basic">Client Secret Basic</option><option value="client_secret_post">Client Secret Post</option></select></label>
                <label className="space-y-1 text-sm">企业登录令牌类型<select aria-label="企业登录令牌类型" className={input} value={config.subject_token_type || authDefaults.subject_token_type} disabled={!definitionEditable} onChange={event => authField('subject_token_type', event.target.value)}><option value="urn:ietf:params:oauth:token-type:id_token">OIDC ID Token</option><option value="urn:ietf:params:oauth:token-type:access_token">Access Token</option></select></label>
                <p className="text-xs text-slate-500 dark:text-slate-400 sm:col-span-2">需要企业 IdP 支持 ID-JAG 令牌交换，并为当前用户允许此 MCP。企业登录令牌须单独提供，到期后更新；TC Studio 登录不会自动授权外部服务。</p>
              </>}
            </div>}
            <label className="block space-y-1 text-sm">用途与使用约束<textarea className={input} rows={3} value={config.description || ''} disabled={!definitionEditable} onChange={event => setConfig({ ...config, description: event.target.value })} /></label>
            {!shared && <details className="space-y-3"><summary className="cursor-pointer text-sm">外部服务资源权限</summary>
              <p className="text-xs text-slate-500 dark:text-slate-400">Roots / Sampling 为协议兼容功能。保存后，每次共享目录、调用模型和发送模型结果仍需单独确认。</p>
              <label className="flex items-center gap-2 text-sm"><input aria-label="允许工作区 URI 请求" type="checkbox" checked={!!config.roots_enabled} disabled={!editable} onChange={event => authField('roots_enabled', event.target.checked)} />允许请求工作区 URI</label>
              {config.roots_enabled && <div className="space-y-2">
                <p className="text-xs text-slate-500 dark:text-slate-400">仅填写外部服务已有工作区的 file:/// 地址。TC Studio 不读取这些路径，也不挂载宿主目录；空列表代表没有可共享目录。</p>
                {(config.roots || []).map((root: Config, index: number) => <div key={index} className="grid min-w-0 gap-2 sm:grid-cols-[1fr_2fr_auto]">
                  <input aria-label={`工作区 ${index + 1} 名称`} className={input} value={root.name || ''} disabled={!editable} placeholder="显示名称" onChange={event => authField('roots', config.roots.map((value: Config, at: number) => at === index ? { ...value, name: event.target.value } : value))} />
                  <input aria-label={`工作区 ${index + 1} URI`} className={input} value={root.uri || ''} disabled={!editable} placeholder="file:///projects/example" onChange={event => authField('roots', config.roots.map((value: Config, at: number) => at === index ? { ...value, uri: event.target.value } : value))} />
                  <button type="button" disabled={!editable} className="extension-action text-xs text-rose-600" onClick={() => authField('roots', config.roots.filter((_: Config, at: number) => at !== index))}>移除</button>
                </div>)}
                <button type="button" disabled={!editable || (config.roots || []).length >= 8} className="text-xs text-blue-600" onClick={() => authField('roots', [...(config.roots || []), { name: '', uri: '' }])}>添加工作区</button>
              </div>}
              <label className="flex items-center gap-2 text-sm"><input aria-label="允许模型采样请求" type="checkbox" checked={!!config.sampling_enabled} disabled={!editable} onChange={event => authField('sampling_enabled', event.target.checked)} />允许请求模型采样</label>
              {config.sampling_enabled && <div className="space-y-2">
                <label className="block text-sm">每次生成 Token 上限<input aria-label="模型采样 Token 上限" type="number" min={1} max={2048} className={input} value={config.sampling_max_tokens ?? 1024} disabled={!editable} onChange={event => authField('sampling_max_tokens', event.target.value === '' ? '' : Number(event.target.value))} /></label>
                <p className="text-xs text-slate-500 dark:text-slate-400">使用当前智能体模型，手动调用使用全局模型。每次工具或资源调用最多采样 2 次；本人每分钟最多 8 次。仅发送已确认的文本，不附带会话、知识库、凭据或工具。生成结果须再次确认才能交给外部服务。</p>
              </div>}
            </details>}
            <details><summary className="cursor-pointer text-sm">高级配置</summary>
              <div className="my-4 space-y-2">
                <label className="block space-y-1 text-sm">服务兼容方式<select aria-label="服务兼容方式" className={input} value={config.transport === 'sse' ? 'legacy' : config.mode || 'auto'} disabled={!definitionEditable || config.transport === 'sse'} onChange={event => setConfig({ ...config, mode: event.target.value })}><option value="auto">自动适配（推荐）</option><option value="legacy">旧版服务兼容</option><option value="2026-07-28">固定协议版本 · 2026-07-28</option></select></label>
                <p className="text-xs leading-5 text-slate-500 dark:text-slate-400">{config.transport === 'sse' ? 'SSE 连接使用旧式初始化握手，因此兼容方式已固定。' : config.mode === 'legacy' ? '直接使用旧式 initialize 握手，仍会协商双方支持的旧版协议。适用于不支持新能力探测的服务。' : config.mode === '2026-07-28' ? '2026-07-28 是 MCP 协议版本号，不是日期设置。直接按此版本通信，不再探测或回退；仅在服务明确要求时使用。' : '先探测服务能力；不支持新方式时退回旧式握手。通常无需修改。2026-07-28 是协议版本号。'}</p>
              </div>
              <div className="my-3 grid gap-3 sm:grid-cols-2">{budgetFields.map(field => <label key={field.key} className="space-y-1 text-sm">{field.label}<input aria-label={field.label} className={input} type="number" min={field.min} max={field.max} step={field.step} value={config[field.key] ?? field.value} disabled={!definitionEditable} onChange={event => {
                setConfig(previous => ({ ...previous, [field.key]: event.target.value === '' ? '' : Number(event.target.value) }))
                try { const extra = JSON.parse(advanced); if (extra && !Array.isArray(extra) && typeof extra === 'object') { budgetFields.forEach(item => delete extra[item.key]); setAdvanced(JSON.stringify(extra, null, 2)) } } catch { /* preserve invalid JSON draft */ }
              }} /></label>)}</div>
              <p className="my-2 text-xs text-slate-500 dark:text-slate-400">队列长度或等待秒数设为 0 时，满额直接拒绝。启动频率按获准建立连接计数，连接内的请求不重复计数。</p>
              <p className="my-2 text-xs text-slate-500 dark:text-slate-400">其他配置：api_key_header、secret_header_names、connect_timeout、call_timeout 和 stream_timeout。凭据填写在专用字段中。</p><textarea aria-label="MCP 高级配置 JSON" className={input + ' font-mono text-xs'} rows={8} value={advanced} disabled={!definitionEditable} onChange={event => { setAdvanced(event.target.value); try { const value = typedConfig(advancedObject(event.target.value), '高级配置'); setConfig(previous => ({ ...previous, ...value })) } catch { /* Preserve invalid JSON without corrupting the typed form. */ } }} />
            </details>
            {!shared && credentialFields.length > 0 && <div className="space-y-3"><p className="text-xs text-slate-500 dark:text-slate-400">凭据仅保存到当前个人连接。留空保留已保存的值。</p>{!secretAvailable && <p role="status" className="text-sm text-amber-700">部署管理员尚未配置扩展主密钥，暂时不能保存凭据。</p>}{credentialFields.map((field: string) => <label key={field} className="block space-y-1 text-sm">{credentialLabels[field] || field}{field === 'private_key' ? <textarea aria-label="客户端签名私钥（PEM）" autoComplete="off" spellCheck={false} rows={5} className={input + ' font-mono text-xs'} value={secretValues[field] || ''} disabled={!editable || !secretAvailable} placeholder={selected?.credentials[field]?.configured ? '已设置，留空保留' : '粘贴未加密的 PEM 私钥'} onChange={event => setSecretValues({ ...secretValues, [field]: event.target.value })} /> : <input aria-label={credentialLabels[field] || field} type="password" autoComplete="new-password" className={input} value={secretValues[field] || ''} disabled={!editable || !secretAvailable} placeholder={selected?.credentials[field]?.configured ? '已设置，留空保留' : '尚未设置'} onChange={event => setSecretValues({ ...secretValues, [field]: event.target.value })} />}{selected?.credentials[field]?.configured && <button type="button" disabled={dirty()} className="extension-action text-rose-600" onClick={() => void perform('清除凭据', async () => { await request(`/mcp/${selected.id}/credentials`, json({ values: { [field]: null }, expected_version: selected.version }, 'PUT')); await reload(selected.id) })}>清除已保存的值</button>}</label>)}</div>}
            {selected?.owned && config.transport === 'stdio' && extra.build_artifact_id && !selected.config.template_id && <McpRuntimeVersionsPanel key={`runtime:${selected.id}:${selected.version}`} assetId={selected.id} name={selected.name} version={selected.version} disabled={!!busy || connectionDirty || policyDirty() || agentDraftDirty} currentTools={catalog?.catalog?.tools || []} request={request} run={perform} onDraftChange={setRuntimeDraftDirty} onChanged={async () => { await reload(selected.id) }} />}
            {canAdmin && !selected && <label className="flex gap-2 text-sm"><input type="checkbox" checked={shared} onChange={event => { setShared(event.target.checked); setSecretValues({}) }} />保存为共享连接模板</label>}
            {editable && <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} />启用{shared ? '连接模板' : '个人连接'}</label>}
            {selected?.owned && oauthTypes.includes(selected.config.auth_type) && <details><summary className="cursor-pointer text-sm">断开授权与凭据管理</summary>
            {selected?.owned && oauthTypes.includes(selected.config.auth_type) && <section className="space-y-2 border-t border-slate-200 pt-4 text-sm dark:border-slate-800">
              <h4 className="font-medium">授权与断开</h4>
              {oauthStatus && <p className="text-slate-600 dark:text-slate-400">{oauthStatus.authorized ? `此个人连接已保存访问令牌${oauthStatus.expires_at ? ` · 有效期至 ${new Date(oauthStatus.expires_at * 1000).toLocaleString()}` : ''}${oauthStatus.refresh_available ? '（支持自动刷新）' : ''}` : '此个人连接未保存访问令牌'}{oauthStatus.remote_revocation ? ` · ${revocationLabels[oauthStatus.remote_revocation.state] || '请核对远端撤销状态'}` : ''}</p>}
              <div className="flex flex-wrap gap-2">
                <Button variant="outline" disabled={dirty()} onClick={() => void perform('清除本地授权', async () => { await request(`/mcp/${selected.id}/oauth/token?expected_version=${selected.version}`, { method: 'DELETE' }); await reload(selected.id); if (current()) setNotice('已清除当前连接的全部本地凭据，服务商授权未撤销') })}>仅清除本地授权</Button>
                <Button variant="outline" disabled={dirty()} onClick={() => void perform('请求远端撤销', async () => { let value; try { value = await request(`/mcp/${selected.id}/oauth/revoke`, json({ expected_version: selected.version })) } finally { await reload(selected.id) } if (current()) setNotice(`${value?.disconnected === false ? '上一次远端撤销尚未完成，当前本地授权仍保留' : '本地授权已断开'} · ${revocationLabels[value?.remote_revocation?.state] || '请核对远端撤销状态'}`) })}>{oauthStatus?.remote_revocation?.retry_available ? '重试远端撤销' : '撤销服务商令牌并断开'}</Button>
              </div>
              <p className="text-xs text-slate-500 dark:text-slate-400">断开会清除连接使用的令牌、客户端密钥及企业凭据。远端撤销失败时保留加密重试快照，最长 24 小时；不会撤销企业登录。{dirty() ? ' 请先保存当前更改。' : ''}</p>
            </section>}
            </details>}
            </div>
            {selected && selected.visibility !== 'shared' && <div id="mcp-content-tools" role="tabpanel" aria-labelledby="mcp-page-tools" hidden={mcpPage !== 'tools'} className="space-y-5">
              {selected.owned && <section aria-label="连接使用状态" className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <p role="status" className="text-sm font-medium">{connectionState}</p>
                  {missingCredentials.length || !selected.enabled ? <Button type="button" size="sm" variant="outline" onClick={() => setMcpPage('connection')}>{missingCredentials.length ? '填写凭据' : '启用连接'}</Button>
                    : <Button type="button" size="sm" variant="outline" disabled={dirty() || !!runtimeRecovery || detailLoading || !!detailError} onClick={() => void perform('连接并读取工具', () => connectMcp(selected))}>{runtimeRecovery ? '正在恢复运行环境…' : oauthLink ? '已完成授权，读取工具' : catalog?.catalog ? '重新读取工具' : selected.config.auth_type === 'oauth' ? '授权并读取工具' : '连接并读取工具'}</Button>}
                </div>
                {!catalog?.catalog && <p className="text-sm leading-6 text-slate-500 dark:text-slate-400">{missingCredentials.length ? '服务商要求提供凭据。填写并保存后，即可读取工具。' : '读取工具后，选择需要的功能并用于当前智能体。'}</p>}
                {catalog?.stale && catalog.catalog && <p className="text-sm text-amber-700 dark:text-amber-400">连接或远端工具已变化，请重新读取并检查工具。此前的目录不能用于新的授权。</p>}
              </section>}
              {oauthLink && <p className="text-sm"><a className="text-blue-600 underline" href={oauthLink} target="_blank" rel="noopener noreferrer">打开授权页面</a><span className="ml-3 text-slate-500 dark:text-slate-400">授权完成后返回这里读取工具。</span></p>}
              {catalog?.catalog && !catalog.stale && catalog.catalog.tools.some(tool => tool.needs_review) && <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-amber-300 bg-amber-50/70 px-3 py-2 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-200">
                <span>部分工具定义已变化并已自动取消授权。请在列表中核对后重新勾选启用，或保存停用状态以清除待检查标记。</span>
                {selected.owned && <Button type="button" size="sm" variant="outline" disabled={!mcpPolicySaveReady} onClick={() => void perform('确认变更并保存工具选择', () => saveToolSelection(false))}>保存当前审核状态</Button>}
              </div>}
              {catalog?.catalog && <McpToolList key={`${selected.id}:${selected.version}`} tools={catalog.catalog.tools} disabled={!selected.owned || !selected.enabled || catalog.stale || !!busy || !!runtimeRecovery || detailLoading || !!detailError || agentDraftDirty || runtimeDraftDirty} hasOtherCapabilities={!!(catalog.catalog.resources.length || catalog.catalog.resource_templates?.length || catalog.catalog.prompts.length)} onPolicyChange={(name, change) => {
                if (!selected.owned || !selected.enabled || catalog.stale || busy || runtimeRecovery || detailLoading || detailError || agentDraftDirty || runtimeDraftDirty) return
                setCatalog(value => value?.catalog ? { ...value, catalog: { ...value.catalog, tools: value.catalog.tools.map(tool => tool.name === name ? { ...tool, policy: { risk: 'write', require_approval: true, ...tool.policy, ...change } } : tool) } } : value)
              }} onBatchPolicyChange={(names, change) => {
                if (!selected.owned || !selected.enabled || catalog.stale || busy || runtimeRecovery || detailLoading || detailError || agentDraftDirty || runtimeDraftDirty) return
                const target = new Set(names)
                setCatalog(value => value?.catalog ? { ...value, catalog: { ...value.catalog, tools: value.catalog.tools.map(tool => target.has(tool.name) ? { ...tool, policy: { risk: 'write', require_approval: true, ...tool.policy, ...change } } : tool) } } : value)
              }} />}
              {catalog?.catalog && (catalog.catalog.resources.length > 0 || (catalog.catalog.resource_templates?.length || 0) > 0 || catalog.catalog.prompts.length > 0) && <details className="rounded-md border border-slate-200 px-3 py-2 text-xs dark:border-slate-800">
                <summary className="cursor-pointer font-medium text-slate-700 dark:text-slate-300">已发现的资源与提示（资源 {catalog.catalog.resources.length + (catalog.catalog.resource_templates?.length || 0)} · 提示 {catalog.catalog.prompts.length}）</summary>
                <div className="mt-3 space-y-3">
                  {catalog.catalog.resources.length > 0 && <div><p className="mb-1 font-medium">静态资源</p><ul className="space-y-1 text-slate-600 dark:text-slate-400">{catalog.catalog.resources.map((item: Config) => <li key={item.uri} className="break-all font-mono">{item.uri}{item.name ? ` · ${item.name}` : ''}</li>)}</ul></div>}
                  {(catalog.catalog.resource_templates?.length || 0) > 0 && <div><p className="mb-1 font-medium">参数化资源模板</p><ul className="space-y-1 text-slate-600 dark:text-slate-400">{catalog.catalog.resource_templates!.map((item: Config) => <li key={item.uriTemplate} className="break-all font-mono">{item.uriTemplate}{item.name ? ` · ${item.name}` : ''}</li>)}</ul></div>}
                  {catalog.catalog.prompts.length > 0 && <div><p className="mb-1 font-medium">提示模板</p><ul className="space-y-1 text-slate-600 dark:text-slate-400">{catalog.catalog.prompts.map((item: Config) => <li key={item.name} className="break-all"><span className="font-mono">{item.name}</span>{item.description ? ` — ${item.description}` : ''}</li>)}</ul></div>}
                </div>
              </details>}
            </div>}
          </>}
          {tab === 'skill_package' && jobs.jobs.length > 0 && <section className="space-y-3 border-b border-slate-200 pb-4 dark:border-slate-800" aria-label="待处理导入">
            <h3 className="text-base font-semibold">待处理导入</h3>
            <ul className="space-y-3">{jobs.jobs.map(job => <li key={job.id} className="flex flex-wrap items-center justify-between gap-3 text-sm">
              <div><p className="break-all font-medium">{job.asset_name || '技能包'}</p><p className="mt-1 text-slate-500 dark:text-slate-400">{job.can_resume ? '导入已中断，可以恢复' : job.state === 'queued' ? '等待导入' : '正在导入…'}</p></div>
              <div className="ml-auto flex gap-2">
                {job.can_resume && <Button type="button" size="sm" variant="outline" onClick={() => void perform('恢复导入', async () => { const value = await request<ExtensionJob>(`/jobs/${job.id}/resume`, { method: 'POST' }); await reload(''); if (current()) setNotice(value.state === 'succeeded' ? '导入已恢复。查看技能内容后选择安装。' : '任务状态已更新') })}>恢复导入</Button>}
                {job.can_cancel && <Button type="button" size="sm" variant="outline" onClick={() => void perform('取消导入', async () => { await request(`/jobs/${job.id}/cancel`, { method: 'POST' }); await reload(''); if (current()) setNotice('导入已取消') })}>取消导入</Button>}
              </div>
            </li>)}</ul>
            {jobs.next_cursor && <Button type="button" variant="outline" size="sm" onClick={() => void perform('读取待处理导入', loadEarlierJobs)}>查看更多待处理导入</Button>}
          </section>}
          {tab === 'skill_package' && <>
            <h3 className="text-base font-semibold">{selected?.name || '添加技能包'}</h3>
            {!selected && <>
              <p className="text-sm leading-6 text-slate-500 dark:text-slate-400">技能是一份给智能体的使用说明，可以附带脚本、示例和资料。导入后先查看内容，再选择安装并关联智能体。</p>
              {canAdmin && <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={shared} disabled={!!busy} onChange={event => setShared(event.target.checked)} />发布为共享技能包（管理员）</label>}
              {Object.keys(draftFiles).length > 0 && <p role="status" className="text-xs text-slate-500">草稿包含 {Object.keys(draftFiles).join('、')}；保存后再检查、安装及关联。</p>}
              <div className="flex flex-wrap gap-2" aria-label="技能导入方式">
                <label className="extension-upload">上传 ZIP<input type="file" accept=".zip" className="sr-only" disabled={!!busy} onChange={event => { const file = event.target.files?.[0]; if (file) discardThen(() => void perform('检查技能包', () => upload(file))); event.target.value = '' }} /></label>
                <label className="extension-upload">选择技能目录<input type="file" multiple {...{ webkitdirectory: '', directory: '' }} className="sr-only" disabled={!!busy} onChange={event => { const files = Array.from(event.target.files || []); if (files.length) discardThen(() => void perform('检查技能目录', () => uploadFiles(files))); event.target.value = '' }} /></label>
                <label className="extension-upload">选择多个文件<input type="file" multiple className="sr-only" disabled={!!busy} onChange={event => { const files = Array.from(event.target.files || []); if (files.length) discardThen(() => void perform('检查技能文件', () => uploadFiles(files))); event.target.value = '' }} /></label>
              </div>
              <section className="space-y-3 border-t border-slate-200 pt-4 dark:border-slate-700"><h4 className="text-sm font-medium">编写 SKILL.md</h4>
                <p className="text-xs leading-5 text-slate-500 dark:text-slate-400">保留顶部的 name、description 等信息，在下方编写任务指令。预览显示正文，保存会检查技能包结构；不会运行脚本或安装依赖。</p>
                <MarkdownEditor value={markdown} onChange={setMarkdown} disabled={!!busy} />
              </section>
            </>}
            {selected && <>
              {!detailLoading && !detailError && <SkillPackagePanel key={`${selected.id}:${selected.version}`} assetId={selected.id} versions={versions} installedVersion={selected.install?.version_id} enabled={selected.enabled} busy={!!busy || packageEditing} runtimes={runtimes} onArchive={editable ? versionId => setConfirmation({ title: '归档此历史版本？', description: '仅可归档非最新、未被安装及运行任务固定的版本。归档后无法恢复。', confirmLabel: '归档版本', destructive: true, action: () => void perform('归档版本', async () => { await request(`/skill-packages/${selected.id}/versions/${versionId}`, { method: 'DELETE' }); await reload(selected.id); if (current()) setNotice('历史版本已归档。') }) }) : undefined} onInstall={versionId => void perform('安装版本', async () => { await request(`/skill-packages/${selected.id}/install`, json({ version_id: versionId, expected_generation: selected.install?.generation || 0 })); await reload(selected.id); if (current()) setNotice('已安装所选版本。关联当前智能体后即可在会话中使用。') })} />}
              {packageEditing && <section className="space-y-3 border-t pt-4"><h4 className="text-sm font-medium">编辑 SKILL.md</h4><p className="text-xs text-slate-500">发布为不可变新版本，保留当前包的所有其他文件；已安装版本需手动切换。</p><MarkdownEditor value={markdown} onChange={setMarkdown} disabled={!!busy} /></section>}
              <section className="space-y-3 border-t border-slate-200 pt-4 dark:border-slate-700"><h4 className="text-sm font-medium">更新与管理</h4><div className="flex flex-wrap gap-2">
                {editable && <>
                  <Button type="button" variant="outline" size="sm" disabled={!!busy || packageEditing || !versions.length} onClick={() => void perform('读取 SKILL.md', async () => { const value = await request(`/skill-packages/${selected.id}/versions/${versions[0].id}/resources?path=SKILL.md`); if (value.text === null) throw new Error('说明超过在线编辑上限，请下载修改后上传'); setMarkdown(value.text); formBaseline.current = JSON.stringify([value.text]); setPackageEditing(true) })}>编辑 SKILL.md</Button>
                  <label className="extension-upload">选择多个文件更新<input type="file" multiple className="sr-only" disabled={!!busy || packageEditing} onChange={event => { const files = Array.from(event.target.files || []); if (files.length) void perform('检查文件新版本', () => uploadFiles(files, true)); event.target.value = '' }} /></label>
                  <label className="extension-upload">上传新版本 ZIP<input type="file" accept=".zip" className="sr-only" disabled={!!busy || packageEditing} onChange={event => { const file = event.target.files?.[0]; if (file) void perform('检查新版本', () => upload(file, true)); event.target.value = '' }} /></label>
                  <label className="extension-upload">从目录更新版本<input type="file" multiple {...{ webkitdirectory: '', directory: '' }} className="sr-only" disabled={!!busy || packageEditing} onChange={event => { const files = Array.from(event.target.files || []); if (files.length) void perform('检查目录新版本', () => uploadFiles(files, true)); event.target.value = '' }} /></label>
                </>}
                {selected.install && <>
                  <Button type="button" variant="outline" size="sm" onClick={() => void perform('导出已安装版本', () => downloadWithAuth(`/api/extensions/skill-packages/${selected.id}/export`, `${selected.name}.zip`))}>导出已安装版本</Button>
                  <Button type="button" variant="outline" size="sm" onClick={() => setConfirmation({ title: `卸载“${selected.name}”？`, description: '停止个人安装。技能包和历史版本会保留，可以重新安装；在各智能体中的个人关联将移除。', confirmLabel: '卸载技能', destructive: true, action: () => void perform('卸载技能', async () => { await request(`/skill-packages/${selected.id}/install?expected_generation=${selected.install!.generation}`, { method: 'DELETE' }); await reload(selected.id); if (current()) setNotice('已卸载个人版本，技能包仍然保留。') }) })}>卸载个人安装</Button>
                </>}
              </div>{canAdmin && selected.visibility === 'personal' && <div className="flex flex-wrap items-end gap-2"><label className="text-sm">共享副本名称<input aria-label="共享副本名称" className={input} value={sharedCopyName} onChange={event => setSharedCopyName(event.target.value)} /></label><Button variant="outline" disabled={!!busy || dirty() || !sharedCopyName.trim()} onClick={() => setConfirmation({ title: '发布共享技能包副本？', description: '复制当前包的全部文件，供其他智能体和用户查看使用。发布后可设为智能体公共模板。', confirmLabel: '发布共享副本', action: () => void perform('发布共享副本', async () => { const value = await request(`/skill-packages/${selected.id}/shared-copy`, json({ name: sharedCopyName, expected_version: selected.version })); await reload(value.asset.id); if (current()) setNotice('共享副本已发布，可安装或设为智能体公共模板。') }) })}>发布共享副本</Button></div>}<p className="text-xs text-slate-500 dark:text-slate-400">上传只增加可查看的版本；已安装版本保持固定，需要手动选择切换。</p></section>
            </>}
          </>}
          {['source', 'stdio_template'].includes(tab) && <>
            <h3 className="text-base font-semibold">{selected?.name || (tab === 'source' ? '仓库与私有来源' : '本机运行环境')}</h3>
            {tab === 'source' && <p className="text-sm leading-6 text-slate-500 dark:text-slate-400">用于反复从固定仓库版本或私有地址获取技能，普通安装无需配置。单次安装可返回“我的技能”上传文件，或在“发现技能”搜索。</p>}
            {tab === 'stdio_template' && <div className="space-y-2 text-sm leading-6 text-slate-500 dark:text-slate-400"><p>有些 MCP 没有可连接的网址，需要先在服务器上启动一个程序。启动模板由管理员指定程序镜像、启动参数和网络边界，让用户可以直接选择使用。</p><p>使用位置：MCP 连接 → 连接方式选择“本机容器（stdio）” → 选择此模板。连接远程 HTTP / SSE 服务时不需要模板。</p><p className="text-xs">它只负责启动 MCP 服务，不能用于给技能编写提示词。模板统一管理软件版本和运行限制，用户的实际密钥仍保存在各自的个人连接中。</p></div>}
            {selected?.kind === 'source' && selected.visibility === 'shared' && <div className="flex flex-wrap items-center gap-3 text-sm"><p className="text-slate-500 dark:text-slate-400">共享来源保存固定版本定义，访问令牌由每个用户分别授权。</p><Button variant="outline" disabled={!selected.enabled || dirty()} onClick={() => void perform('创建个人来源', () => createPersonalSource(selected))}>创建个人来源</Button></div>}
            {canAdmin && selected?.visibility !== 'personal' ? <>
              <label className="block space-y-1 text-sm">名称<input className={input} value={name} onChange={event => setName(event.target.value)} /></label>
              {tab === 'source' ? sourceFields() : stdioFields()}
              <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} />启用{tab === 'source' ? '来源' : '启动模板'}</label>
            </> : selected ? <><p className="text-sm text-slate-500 dark:text-slate-400">{selected.config.description}</p><pre className="overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(selected.config, null, 2)}</pre></> : <p className="text-sm text-slate-500 dark:text-slate-400">管理员发布的固定版本来源会显示在这里。也可以在技能页上传自己的 ZIP。</p>}
            {selected?.kind === 'source' && selected.owned && selected.config.auth_type === 'token' && <section className="space-y-3 border-t pt-4">
              <label className="block space-y-1 text-sm">个人来源访问令牌<input aria-label="个人来源访问令牌" type="password" autoComplete="new-password" className={input} disabled={!secretAvailable} value={secretValues['source.token'] || ''} placeholder={selected.credentials['source.token']?.configured ? '已设置，留空保留' : '尚未设置'} onChange={event => setSecretValues({ 'source.token': event.target.value })} /></label>
              <p className="text-xs text-slate-500 dark:text-slate-400">令牌仅用于此来源。GitLab 使用 PRIVATE-TOKEN，GitHub 与 ZIP 使用 Bearer。撤销不会删除已导入的个人版本。{!secretAvailable ? ' 部署尚未配置扩展主密钥，暂不能保存。' : ''}</p>
              <div className="flex flex-wrap gap-2">{selected.credentials['source.token']?.configured && <Button variant="outline" disabled={dirty()} onClick={() => void perform('清除来源令牌', async () => { await request(`/sources/${selected.id}/credentials`, json({ values: { 'source.token': null }, expected_version: selected.version }, 'PUT')); await reload(selected.id); if (current()) setNotice('令牌已从 TC Studio 清除。服务商侧令牌请在其账户设置中撤销。') })}>清除来源令牌</Button>}</div>
            </section>}
            {selected && tab === 'source' && <><label className="block space-y-1 text-sm">获取后登记到<select aria-label="来源导入目标" className={input} value={sourceUpgrade} disabled={!selected.enabled || dirty()} onChange={event => setSourceUpgrade(event.target.value)}><option value="">新建个人技能</option>{assets.filter(asset => asset.kind === 'skill_package' && asset.owned).map(asset => <option key={asset.id} value={asset.id}>已有技能：{asset.name}</option>)}</select></label><Button variant="outline" disabled={!selected.enabled || dirty() || selected.config.auth_type === 'token' && (!selected.owned || !selected.credentials['source.token']?.configured)} onClick={() => void perform('获取技能', async () => { const target = assets.find(asset => asset.id === sourceUpgrade); const query = `?expected_source_version=${selected.version}` + (target ? `&asset_id=${encodeURIComponent(target.id)}&expected_version=${target.version}` : ''); const value = await request(`/sources/${selected.id}/import${query}`, { method: 'POST' }); await reload(value.asset.id); if (current()) setNotice('来源已校验并登记版本。查看差异后选择安装。') })}>获取并检查已保存版本</Button></>}
          </>}
          {selected && selected.kind === 'skill_package' && <section className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 pt-4 text-sm dark:border-slate-800"><span>{bindings.includes(selected.id) ? '已关联当前智能体' : '尚未关联当前智能体'}</span><div className="ml-auto flex flex-wrap items-center gap-3"><Button variant="outline" disabled={!selected.install} onClick={() => void perform('保存智能体关联', () => setLink('bindings', selected.id, !bindings.includes(selected.id)))}>{bindings.includes(selected.id) ? '取消个人关联' : '关联到当前智能体'}</Button>{canAdmin && selected.visibility === 'shared' && <button type="button" className="extension-action text-xs text-blue-600" onClick={() => void perform('保存公共模板关联', () => setLink('templates', selected.id, !templates.includes(selected.id)))}>{templates.includes(selected.id) ? '从智能体公共配置移除' : '设为智能体公共模板'}</button>}</div></section>}
          {tab === 'mcp' && selected?.owned && linked && <div hidden={mcpPage !== 'tools'}><McpAgentToolsPanel key={`agent:${botId}:${selected.id}:${selected.version}`} botId={botId} assetId={selected.id} version={selected.version} tools={catalog?.catalog?.tools || []} disabled={!!busy || detailLoading || !!catalog?.stale || connectionDirty || policyDirty() || runtimeDraftDirty} request={request} run={perform} onDraftChange={setAgentDraftDirty} /></div>}
          {tab === 'mcp' && selected && selected.kind === 'mcp' && selected.owned && <section aria-label="当前智能体关联" className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 pt-4 text-sm dark:border-slate-800">
            <div><p>{linked ? '已关联当前智能体' : '尚未关联当前智能体'}</p><p className="mt-1 text-xs leading-5 text-slate-500 dark:text-slate-400">保存连接只保存连接定义和工具目录；关联智能体需要在这里明确保存。</p></div>
            <div className="ml-auto flex flex-wrap items-center gap-3">
              {linked && mcpPage === 'connection' && <Button type="button" variant="outline" onClick={() => setMcpPage('tools')}>查看已关联工具</Button>}
              {linked && <Button type="button" variant="outline" disabled={!!busy || dirty()} onClick={() => void perform('停止使用', async () => { await setLink('bindings', selected!.id, false); if (current()) setNotice('已停止在当前智能体中使用。连接和工具配置仍然保留。') })}>停止使用</Button>}
              {linked && policyDirty() && <Button type="button" variant="outline" disabled={!mcpPolicySaveReady} onClick={() => void perform('保存工具选择', () => saveToolSelection(false))}>保存工具选择</Button>}
              {!linked && <Button type="button" variant="outline" disabled={!!busy} onClick={() => mcpAssociationReady ? void perform('保存工具并关联当前智能体', () => saveToolSelection(true)) : setMcpPage('tools')}>{mcpAssociationReady ? '保存并关联当前智能体' : '选择工具并关联智能体'}</Button>}
            </div>
          </section>}
          {selected && tab === 'mcp' && canAdmin && selected.visibility === 'shared' && mcpPage === 'connection' && <Button variant="outline" onClick={() => void perform('保存公共模板关联', () => setLink('templates', selected.id, !templates.includes(selected.id)))}>{templates.includes(selected.id) ? '从智能体公共配置移除' : '设为智能体公共模板'}</Button>}
          {selected && editable && !utility && (tab !== 'mcp' || mcpPage === 'connection') && <section className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 pt-4 dark:border-slate-800">
            <span className="text-sm text-slate-500 dark:text-slate-400">删除后将移除此扩展及其关联</span><Button type="button" variant="outline" size="sm" aria-label={`删除${selected.visibility === 'shared' ? '共享模板' : '个人扩展'}`} className="text-rose-600 dark:text-rose-400" onClick={() => setConfirmation({ title: `删除“${selected.name}”？`, description: selected.kind === 'skill_package' ? '删除技能包及其所有个人安装和智能体关联。必要的后台审计会保留。此操作不能在界面中撤销。' : '停用并删除此扩展及智能体关联。已保存的本地凭据一并清除，外部服务上的授权需要另行撤销。此操作不能在界面中撤销。', confirmLabel: '删除扩展', destructive: true, action: () => void perform('删除扩展', async () => { const removed = selected.name; await request(`/${selected.id}?expected_version=${selected.version}`, { method: 'DELETE' }); choose(null); await reload(''); if (current()) setNotice(`已删除“${removed}”`) }) })}>删除{selected.visibility === 'shared' ? '共享模板' : '个人扩展'}</Button>
          </section>}
        </fieldset>

      </main>
      </div>
    </div>
    <footer className={dialogStyles.footer}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div aria-live="polite" className="min-w-0 flex-1 basis-48 text-sm">
          {busy ? <span role="status" className="inline-flex flex-wrap items-center gap-2 text-slate-500 dark:text-slate-400"><Loader2 className="h-4 w-4 animate-spin" />{busy}…<button type="button" className="extension-action text-xs underline" onClick={() => interrupt()}>中断等待</button></span>
            : error ? <div className="space-y-2"><p role="alert" className="max-h-24 overflow-y-auto break-words text-rose-600 dark:text-rose-400">{error}</p>{!loaded && <Button type="button" variant="outline" size="sm" onClick={() => void perform('加载中', () => reload())}>重试加载</Button>}</div>
              : notice ? <p role="status" className="max-h-24 overflow-y-auto break-words text-emerald-700 dark:text-emerald-400">{notice}</p>
                : policyDirty() ? <span className="text-slate-500 dark:text-slate-400">请先保存工具选择，再修改连接设置</span>
                  : (tab === 'mcp' ? connectionDirty : dirty()) ? <span className="text-slate-500 dark:text-slate-400">有未保存的更改</span>
                    : (agentDraftDirty || runtimeDraftDirty || importDraftDirty || packageDraftDirty) ? <span className="text-slate-500 dark:text-slate-400">{agentDraftDirty ? '智能体工具范围有未保存更改，请在上方保存' : runtimeDraftDirty ? '候选运行环境有未保存更改，请在上方操作' : importDraftDirty ? '导入草稿尚未完成导入' : '包表单有未添加的信息'}</span> : null}
        </div>
        <div className="ml-auto flex items-center gap-2">
          <Button type="button" variant="outline" onClick={close}>关闭</Button>
          {tab === 'mcp' && !linked && (!mcpAssociationReady || mcpPage === 'connection') && policyDirty() && <Button type="button" variant="outline" disabled={!mcpPolicySaveReady} onClick={() => void perform('保存工具选择', () => saveToolSelection(false))}>保存工具选择</Button>}
          {saveAction && <Button type="button" disabled={!!busy || !loaded || agentDraftDirty || runtimeDraftDirty || importDraftDirty || !(tab === 'mcp' ? connectionDirty : dirty()) || policyDirty() || tab === 'source' && selected?.visibility === 'personal' && !secretAvailable} onClick={saveCurrent}>{saveAction.label}</Button>}
        </div>
      </div>
    </footer>
    </div>
  </dialog>{confirmation && <ConfirmationDialog title={confirmation.title} description={confirmation.description} confirmLabel={confirmation.confirmLabel} destructive={confirmation.destructive} onCancel={() => setConfirmation(null)} onConfirm={() => { const action = confirmation.action; setConfirmation(null); action() }} />}</>, document.body)
}
