import type { LLMConfigData } from '../components/panels/agent/drawer/types.ts'

export type SettingsPage = 'model' | 'capabilities' | 'web'
export type WebsiteMode = 'disabled' | 'allowlist' | 'all_public'
export type WebsiteRules = { mode: WebsiteMode; allowed_domains: string[]; denied_domains: string[] }
export type DeploymentNetwork = {
  version: number
  values: { extension_private_origins: string[]; web_private_origins: string[] }
  sources: Record<'extension_private_origins' | 'web_private_origins', 'environment' | 'file' | 'database' | 'default'>
  proxy: string
}
export type Capability = {
  id: string
  title: string
  description: string
  contexts: string[]
  requires: string[]
  enabled: Record<string, boolean>
  default_enabled?: boolean
}
export type WebReadPolicy = {
  mode?: WebsiteMode
  allowed_domains: string[]
  denied_domains?: string[]
  allowed_ports: number[]
  connect_timeout_seconds: number
  total_timeout_seconds: number
  max_response_bytes: number
  max_text_chars: number
  max_concurrent_requests: number
  requests_per_minute: number
}
export type CapabilityCatalog = {
  version: number
  catalog_version: string
  disabled_ids: string[]
  enabled_ids?: string[]
  web_read?: WebReadPolicy
  extension_network?: WebsiteRules
  deployment_network?: DeploymentNetwork | null
  capabilities: Capability[]
}
export type CapabilityDraft = {
  disabledIds: string[]
  enabledIds: string[]
  webPolicy: WebReadPolicy
  domainText: string
  deniedDomainText: string
  extensionPolicy: WebsiteRules
  extensionAllowedText: string
  extensionDeniedText: string
  deploymentPolicy: DeploymentNetwork | null
  extensionOriginText: string
  webOriginText: string
}

export const defaultWebPolicy: WebReadPolicy = {
  mode: 'allowlist', denied_domains: [],
  allowed_domains: [], allowed_ports: [443], connect_timeout_seconds: 3, total_timeout_seconds: 10,
  max_response_bytes: 524288, max_text_chars: 40000, max_concurrent_requests: 2, requests_per_minute: 20,
}
export const webLimits = [
  ['connect_timeout_seconds', '连接超时（秒）', 1, 10],
  ['total_timeout_seconds', '整体超时（秒）', 2, 30],
  ['max_response_bytes', '响应字节上限', 1024, 2097152],
  ['max_text_chars', '返回文本字符上限', 100, 100000],
  ['max_concurrent_requests', '当前认证范围并发上限', 1, 8],
  ['requests_per_minute', '每分钟请求上限', 1, 120],
] as const

export function capabilityDraft(catalog: CapabilityCatalog): CapabilityDraft {
  const policy = { ...defaultWebPolicy, ...catalog.web_read }
  const extension = catalog.extension_network || { mode: 'all_public' as const, allowed_domains: [], denied_domains: [] }
  return {
    disabledIds: [...catalog.disabled_ids], enabledIds: [...(catalog.enabled_ids || [])],
    webPolicy: { ...policy, allowed_domains: [...policy.allowed_domains], allowed_ports: [...policy.allowed_ports] },
    domainText: policy.allowed_domains.join('\n'),
    deniedDomainText: (policy.denied_domains || []).join('\n'),
    extensionPolicy: { ...extension }, extensionAllowedText: extension.allowed_domains.join('\n'),
    extensionDeniedText: extension.denied_domains.join('\n'), deploymentPolicy: catalog.deployment_network || null,
    extensionOriginText: catalog.deployment_network?.values.extension_private_origins.join('\n') || '',
    webOriginText: catalog.deployment_network?.values.web_private_origins.join('\n') || '',
  }
}

export function selectedCapability(catalog: CapabilityCatalog, draft: CapabilityDraft, id: string): boolean {
  const item = catalog.capabilities.find((entry) => entry.id === id)
  return !!item && !draft.disabledIds.includes(id) && ((item.default_enabled ?? true) || draft.enabledIds.includes(id))
}

export function effectiveCapability(catalog: CapabilityCatalog, draft: CapabilityDraft, id: string, chain: string[] = []): boolean {
  if (chain.includes(id) || !selectedCapability(catalog, draft, id)) return false
  return catalog.capabilities.find((item) => item.id === id)!.requires.every((dependency) =>
    effectiveCapability(catalog, draft, dependency, [...chain, id]))
}

export function toggleCapability(catalog: CapabilityCatalog, draft: CapabilityDraft, id: string, checked: boolean): CapabilityDraft {
  const item = catalog.capabilities.find((entry) => entry.id === id)
  return {
    ...draft,
    disabledIds: [...draft.disabledIds.filter((value) => value !== id), ...(checked ? [] : [id])],
    enabledIds: [...draft.enabledIds.filter((value) => value !== id), ...(checked && item?.default_enabled === false ? [id] : [])],
  }
}

export function draftWebPolicy(draft: CapabilityDraft): WebReadPolicy {
  const allowed = lines(draft.domainText)
  return { ...draft.webPolicy, mode: allowed.length === 1 && allowed[0] === '*' ? 'all_public' : draft.webPolicy.mode || 'allowlist',
    allowed_domains: allowed.length === 1 && allowed[0] === '*' ? [] : allowed, denied_domains: lines(draft.deniedDomainText) }
}

export function lines(text: string): string[] { return [...new Set(text.split('\n').map((value) => value.trim()).filter(Boolean))] }
export function draftExtensionPolicy(draft: CapabilityDraft): WebsiteRules {
  const allowed = lines(draft.extensionAllowedText)
  return { ...draft.extensionPolicy, mode: draft.extensionPolicy.mode !== 'disabled' && allowed.length === 1 && allowed[0] === '*' ? 'all_public' : draft.extensionPolicy.mode,
    allowed_domains: allowed.length === 1 && allowed[0] === '*' ? [] : allowed, denied_domains: lines(draft.extensionDeniedText) }
}
export function deploymentChanged(catalog: CapabilityCatalog, draft: CapabilityDraft): boolean {
  const saved = catalog.deployment_network
  return !!saved && (JSON.stringify(lines(draft.extensionOriginText)) !== JSON.stringify(saved.values.extension_private_origins) ||
    JSON.stringify(lines(draft.webOriginText)) !== JSON.stringify(saved.values.web_private_origins))
}

// Compare editable fields only: masked credentials and API response metadata are not drafts.
export function modelValues(config: LLMConfigData) {
  return {
    provider: config.provider, model_name: config.model_name.trim(), base_url: config.base_url.trim(),
    temperature: config.temperature, max_steps: config.max_steps ?? 30,
    context_budget: config.context_budget ?? 32000, max_context_turns: config.max_context_turns ?? 25,
    summary_model_name: (config.summary_model_name ?? '').trim(),
    topic_idle_timeout_minutes: config.topic_idle_timeout_minutes ?? 240,
  }
}

export function modelChanged(config: LLMConfigData, saved: LLMConfigData, key: string): boolean {
  return !!key.trim() || JSON.stringify(modelValues(config)) !== JSON.stringify(modelValues(saved))
}

export function policyChanged(catalog: CapabilityCatalog, draft: CapabilityDraft): boolean {
  const ids = (values: string[]) => JSON.stringify([...values].sort())
  return ids(draft.disabledIds) !== ids(catalog.disabled_ids) ||
    ids(draft.enabledIds) !== ids(catalog.enabled_ids || []) ||
    JSON.stringify(draftWebPolicy(draft)) !== JSON.stringify({ ...defaultWebPolicy, ...catalog.web_read }) ||
    JSON.stringify(draftExtensionPolicy(draft)) !== JSON.stringify(catalog.extension_network || { mode: 'all_public', allowed_domains: [], denied_domains: [] })
}

export class SettingsValidationError extends Error {
  page: SettingsPage
  field: string
  constructor(message: string, page: SettingsPage, field: string) {
    super(message)
    this.page = page
    this.field = field
  }
}

// Match WebsiteRules and the stricter web canonical_domain without resolving DNS.
function settingsDomain(value: string, web: boolean): string | null {
  const wildcard = value.startsWith('*.')
  const raw = wildcard ? value.slice(2) : value
  if (!raw || value.length > 255 || web && raw.length > 253 || /[\s/:?#@%*\[\]\\]/.test(raw)) return null
  try {
    const host = new URL('https://' + raw).hostname.toLowerCase().replace(/\.+$/, '')
    if (!host || host.length > 253 || host.split('.').some(label => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))
      || /^\d+\.\d+\.\d+\.\d+$/.test(host)
      || web && (!host.includes('.') || /\.(?:localhost|local|internal)$/.test(host))) return null
    return (wildcard ? '*.' : '') + host
  } catch { return null }
}

export const modelLimits = [
  ['max_steps', '执行轮数上限', 1, 200, 1], ['temperature', '模型温度', 0, 2, 0.1],
  ['context_budget', '上下文字符预算', 1024, 2000000, 1], ['max_context_turns', '保留对话轮数', 1, 200, 1],
] as const

export function validateSettings(model: LLMConfigData, catalog: CapabilityCatalog, draft: CapabilityDraft, apiKey = '') {
  if (!model.model_name.trim()) throw new SettingsValidationError('请输入模型标识', 'model', 'model-name')
  for (const [value, limit, field, label] of [
    [model.provider, 64, 'model-provider', '模型提供商'], [model.model_name, 256, 'model-name', '模型标识'],
    [model.summary_model_name ?? '', 256, 'model-summary-name', '压缩模型标识'],
    [model.base_url, 2048, 'model-url', 'Base URL'], [apiKey, 4096, 'model-key', 'API Key'],
  ] as const) {
    if (value.length > limit) throw new SettingsValidationError(`${label}不能超过 ${limit} 个字符`, 'model', field)
  }
  const values = modelValues(model)
  for (const [key, label, min, max] of modelLimits) {
    const integer = key !== 'temperature'
    const value = values[key]
    if (!Number.isFinite(value) || (integer && !Number.isInteger(value)) || value < min || value > max) {
      throw new SettingsValidationError(`${label}必须为 ${min} 至 ${max} 的${integer ? '整数' : '数值'}`, 'model', `model-${key}`)
    }
  }
  if (!Number.isInteger(values.topic_idle_timeout_minutes) || values.topic_idle_timeout_minutes < 0 || values.topic_idle_timeout_minutes > 10080) {
    throw new SettingsValidationError('话题超时自动切段必须为 0 至 10080 的整数', 'model', 'model-topic_idle_timeout_minutes')
  }
  const policy = draftWebPolicy(draft)
  const extension = draftExtensionPolicy(draft)
  for (const [mode, field] of [[policy.mode, 'web-mode'], [extension.mode, 'extension-mode']] as const) {
    if (!['disabled', 'allowlist', 'all_public'].includes(mode || '')) throw new SettingsValidationError('请选择有效的网站访问方式', 'web', field)
  }
  for (const [values, field] of [[policy.allowed_domains, 'web-domains'], [policy.denied_domains || [], 'web-denied'],
    [extension.allowed_domains, 'extension-domains'], [extension.denied_domains, 'extension-denied']] as const) {
    if (values.length > 64) throw new SettingsValidationError('每份网站列表最多 64 项', 'web', field)
    const seen = new Set<string>()
    for (const value of values) {
      const host = settingsDomain(value, field.startsWith('web-'))
      if (!host) {
        throw new SettingsValidationError(field.startsWith('web-') ? '请输入完整域名或 *.example.com，不支持 IP、单标签主机及 .local/.internal/.localhost 域名' : '请输入有效域名或 *.example.com，不填写协议、路径、IP 或其它通配符', 'web', field)
      }
      if (seen.has(host)) throw new SettingsValidationError('域名不能重复（大小写、尾点和国际化域名按同一主机计算）', 'web', field)
      seen.add(host)
    }
  }
  if (policy.allowed_ports.length !== 1 || policy.allowed_ports[0] !== 443) throw new SettingsValidationError('网页读取仅支持 HTTPS 443 端口', 'web', 'web-domains')
  for (const [key, label, min, max] of webLimits) {
    if (!Number.isInteger(policy[key]) || policy[key] < min || policy[key] > max) {
      throw new SettingsValidationError(`${label}必须为 ${min} 至 ${max} 的整数`, 'web', `web-${key}`)
    }
  }
  if (policy.connect_timeout_seconds > policy.total_timeout_seconds) {
    throw new SettingsValidationError('连接超时不能大于整体超时', 'web', 'web-connect_timeout_seconds')
  }
  if (selectedCapability(catalog, draft, 'web_read') && policy.mode === 'allowlist' && !policy.allowed_domains.length) {
    throw new SettingsValidationError('启用网页读取前必须批准至少一个完整域名', 'web', 'web-domains')
  }
  if (draft.deploymentPolicy) {
    for (const [text, key, field] of [[draft.extensionOriginText, 'extension_private_origins', 'extension-origins'],
      [draft.webOriginText, 'web_private_origins', 'web-origins']] as const) {
      const values = lines(text)
      if (values.length > 64) throw new SettingsValidationError('每类例外最多 64 项', 'web', field)
      if (['environment', 'file'].includes(draft.deploymentPolicy.sources[key]) &&
        JSON.stringify(values) !== JSON.stringify(draft.deploymentPolicy.values[key])) {
        throw new SettingsValidationError('此字段由部署配置锁定，请修改对应环境变量或配置文件', 'web', field)
      }
      const seen = new Set<string>()
      for (const value of values) {
        let parsed: URL
        try { parsed = new URL(value) } catch { throw new SettingsValidationError('请输入准确的 http(s)://主机[:端口] 来源', 'web', field) }
        // Chromium can serialize a literal wildcard as %2A in hostname, unlike
        // Node's URL parser. Validate raw input as well as the parsed authority.
        if (value.length > 2048 || !/^https?:\/\/[^/?#]+\/?$/i.test(value) || /[*%@\\\s]/.test(value) || !['https:', 'http:'].includes(parsed.protocol) || parsed.username || parsed.password || parsed.search || parsed.hash ||
          !parsed.hostname || parsed.hostname.includes('*') || !['', '/'].includes(parsed.pathname) ||
          parsed.port === '0' ||
          (key === 'web_private_origins' && (parsed.protocol !== 'https:' || (parsed.port && parsed.port !== '443')))) {
          throw new SettingsValidationError('来源不能包含路径、凭据、查询或通配符；网页仅允许 HTTPS / 443', 'web', field)
        }
        if (key === 'web_private_origins' && !settingsDomain(parsed.hostname, true)) throw new SettingsValidationError('网页例外必须使用完整域名，不支持 IP、单标签主机及 .local/.internal/.localhost 域名', 'web', field)
        const canonical = `${parsed.protocol}//${parsed.hostname.toLowerCase().replace(/\.+$/, '')}${parsed.port ? ':' + parsed.port : ''}`
        if (seen.has(canonical)) throw new SettingsValidationError('准确来源不能重复（默认端口和尾斜杠按同一来源计算）', 'web', field)
        seen.add(canonical)
      }
    }
  }
}

export class SettingsRequestError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

export async function settingsRequest<T>(url: string, options: RequestInit = {}, fetcher: typeof fetch = fetch): Promise<T> {
  const controller = new AbortController()
  const abort = () => controller.abort()
  if (options.signal?.aborted) controller.abort()
  options.signal?.addEventListener('abort', abort, { once: true })
  const timer = setTimeout(abort, 30000)
  try {
    const response = await fetcher(url, { ...options, signal: controller.signal })
    const data = await response.json().catch(() => null)
    if (!response.ok || !data) {
      const detail = data?.detail
      const message = typeof detail === 'string' ? detail : Array.isArray(detail)
        ? detail.map((entry) => entry?.msg || '参数无效').join('；') : `请求失败（HTTP ${response.status}）`
      throw new SettingsRequestError(message, response.status)
    }
    return data as T
  } catch (cause) {
    if (controller.signal.aborted && !options.signal?.aborted) {
      throw new Error('请求超时，请重新载入核对服务器上的保存结果')
    }
    throw cause
  } finally {
    clearTimeout(timer)
    options.signal?.removeEventListener('abort', abort)
  }
}

export type SaveSettingsOptions = {
  model: LLMConfigData
  savedModel: LLMConfigData
  apiKey: string
  catalog: CapabilityCatalog
  draft: CapabilityDraft
  signal: AbortSignal
  onPolicySaved: (catalog: CapabilityCatalog) => void
  onModelSaved: (model: LLMConfigData) => void
  onDeploymentSaved?: (network: DeploymentNetwork) => void
  fetcher?: typeof fetch
}

export class SettingsSaveError extends Error {
  page: SettingsPage
  partial: boolean
  conflict: boolean
  constructor(cause: unknown, page: SettingsPage, partial: boolean, completed: string[] = []) {
    const detail = cause instanceof Error ? cause.message : '网络异常'
    super(`${partial ? `${completed.length ? completed.join('、') : '能力与网络访问'}已保存；` : ''}${page === 'model' ? '模型配置' : page === 'web' ? '部署网络配置' : '能力与网络访问'}保存失败：${detail}。未完成的更改已保留。`)
    this.page = page
    this.partial = partial
    this.conflict = cause instanceof SettingsRequestError && cause.status === 409
  }
}

// The credential file and scoped SQLite policy have separate persistence boundaries.
// Validate everything first, check policy CAS first, and acknowledge each confirmed write.
// A later model failure must never erase the remaining draft or pretend to roll back SQLite.
export async function saveSettings(options: SaveSettingsOptions) {
  const { model, savedModel, apiKey, catalog, draft, signal, onPolicySaved, onModelSaved, onDeploymentSaved, fetcher } = options
  validateSettings(model, catalog, draft, apiKey)
  let policySaved = false
  const completed: string[] = []
  let page: SettingsPage = 'capabilities'
  try {
    if (policyChanged(catalog, draft)) {
      const next = await settingsRequest<CapabilityCatalog>('/api/agent/capabilities', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, signal,
        body: JSON.stringify({ expected_version: catalog.version, catalog_version: catalog.catalog_version,
          disabled_ids: draft.disabledIds, enabled_ids: draft.enabledIds, web_read: draftWebPolicy(draft), extension_network: draftExtensionPolicy(draft) }),
      }, fetcher)
      if (signal.aborted) return
      onPolicySaved(next)
      policySaved = true
      completed.push('能力与网络访问')
    }
    page = 'web'
    if (deploymentChanged(catalog, draft) && draft.deploymentPolicy) {
      const next = await settingsRequest<DeploymentNetwork>('/api/agent/network/deployment', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, signal,
        body: JSON.stringify({ expected_version: draft.deploymentPolicy.version,
          extension_private_origins: lines(draft.extensionOriginText), web_private_origins: lines(draft.webOriginText) }),
      }, fetcher)
      if (signal.aborted) return
      onDeploymentSaved?.(next)
      policySaved = true
      completed.push('部署网络例外')
    }
    page = 'model'
    if (modelChanged(model, savedModel, apiKey)) {
      const next = await settingsRequest<{ success: boolean; config: LLMConfigData }>('/api/agent/config', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
        body: JSON.stringify({ ...modelValues(model), api_key: apiKey.trim() || undefined }),
      }, fetcher)
      if (signal.aborted) return
      if (!next.success || !next.config) throw new Error('服务端未确认保存结果')
      onModelSaved(next.config)
    }
  } catch (cause) {
    if (!signal.aborted) throw new SettingsSaveError(cause, page, policySaved, completed)
  }
}
