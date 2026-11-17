import type { CapabilityCatalog, CapabilityDraft, SettingsPage, WebsiteMode } from '@/lib/agent-settings'
import { effectiveCapability, selectedCapability, toggleCapability, webLimits } from '@/lib/agent-settings'

const contextLabels: Record<string, string> = { agent: '主会话', delegate: '协同任务', script_skill: '脚本技能', skill_package_script: '技能包脚本' }
const inputClass = 'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'
const groups = [
  { title: '数据与内容', ids: ['files', 'pdf', 'charts', 'knowledge', 'memory', 'prompt'] },
  { title: '执行与协作', ids: ['cloud', 'live_urls', 'script_skills', 'skill_packages', 'skill_package_scripts', 'mcp', 'delegation', 'bot_creation'] },
]

function WebsiteFields({ prefix, mode, allowed, denied, onMode, onAllowed, onDenied, errorField }: {
  prefix: 'web' | 'extension'; mode: WebsiteMode; allowed: string; denied: string; errorField: string
  onMode: (mode: WebsiteMode) => void; onAllowed: (text: string) => void; onDenied: (text: string) => void
}) {
  return <div className="space-y-4">
    <div>
      <label htmlFor={`${prefix}-mode`} className="mb-2 block text-sm font-medium">访问范围</label>
      <select id={`${prefix}-mode`} value={mode} onChange={(event) => onMode(event.target.value as WebsiteMode)} className={inputClass}>
        <option value="disabled">关闭</option><option value="allowlist">仅允许指定网站</option><option value="all_public">允许所有公网 HTTPS 网站</option>
      </select>
    </div>
    {mode === 'allowlist' && <div>
      <label htmlFor={`${prefix}-domains`} className="mb-2 block text-sm font-medium">允许域名</label>
      <textarea id={`${prefix}-domains`} aria-label={prefix === 'web' ? '允许域名' : '扩展允许域名'} value={allowed} rows={3} maxLength={16384}
        aria-invalid={errorField === `${prefix}-domains`} spellCheck={false} onChange={(event) => onAllowed(event.target.value)}
        placeholder="docs.python.org" className={`${inputClass} font-mono`} />
    </div>}
    {mode !== 'disabled' && <div>
      <label htmlFor={`${prefix}-denied`} className="mb-2 block text-sm font-medium">拒绝域名</label>
      <textarea id={`${prefix}-denied`} aria-label={prefix === 'web' ? '网页拒绝域名' : '扩展拒绝域名'} value={denied} rows={3} maxLength={16384}
        aria-invalid={errorField === `${prefix}-denied`} spellCheck={false} onChange={(event) => onDenied(event.target.value)}
        placeholder="填写不允许访问的网站，可留空" className={`${inputClass} font-mono`} />
    </div>}
    {mode !== 'disabled' && <p className="text-sm leading-6 text-slate-500 dark:text-slate-400">每行一个域名，可用 *.example.com 匹配子域名；根域需单独填写。拒绝规则优先。单独的 * 表示所有公网，不会放开内网。</p>}
  </div>
}

type Props = {
  catalog: CapabilityCatalog
  draft: CapabilityDraft
  onChange: (draft: CapabilityDraft) => void
  page: SettingsPage
  onPageChange: (page: SettingsPage) => void
  disabled: boolean
  errorField: string
}

// All draft state and persistence belong to the settings dialog. Switching sections
// never saves, reloads, or discards edits.
export function CapabilitySettings({ catalog, draft, onChange, page, onPageChange, disabled, errorField }: Props) {
  const selected = (id: string) => selectedCapability(catalog, draft, id)
  const webAvailable = catalog.capabilities.some((item) => item.id === 'web_read')
  const known = groups.flatMap((group) => group.ids)
  const sections = [...groups, { title: '其他能力', ids: catalog.capabilities.filter((item) => !known.includes(item.id) && item.id !== 'web_read').map((item) => item.id) }]
  return (
    <>
      <section id="settings-panel-capabilities" role="tabpanel" aria-labelledby="settings-tab-capabilities" hidden={page !== 'capabilities'}>
        <h3 className="text-base font-semibold">能力权限</h3>
        <p className="mt-1 text-sm leading-6 text-slate-500 dark:text-slate-400">作用于当前认证范围内的所有智能体。停用依赖项会使相关能力不可用，已有用户权限和审批规则仍然有效。</p>
        <fieldset disabled={disabled} aria-label="智能体能力管理" className="mt-5 space-y-6">
          {sections.map((group) => {
            const items = catalog.capabilities.filter((item) => group.ids.includes(item.id))
            if (!items.length) return null
            return <div key={group.title}>
              <h4 className="border-b border-slate-200 pb-2 text-sm font-medium dark:border-slate-800">{group.title}</h4>
              <div className="divide-y divide-slate-100 dark:divide-slate-800">
                {items.map((item) => {
                  const missing = item.requires.filter((id) => !effectiveCapability(catalog, draft, id))
                  return <label key={item.id} className="flex cursor-pointer items-start gap-3 py-4">
                    <input type="checkbox" aria-label={item.title} checked={selected(item.id)}
                      onChange={(event) => onChange(toggleCapability(catalog, draft, item.id, event.target.checked))}
                      className="mt-1 h-4 w-4 shrink-0 accent-blue-600 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-500" />
                    <span className="min-w-0 flex-1">
                      <span className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                        <span className="text-sm font-medium">{item.title}</span>
                        <span className="text-xs text-slate-500 dark:text-slate-400">{item.contexts.map((ctx) => contextLabels[ctx] || ctx).join(' / ')}</span>
                      </span>
                      <span className="mt-1 block text-sm leading-6 text-slate-500 dark:text-slate-400">{item.description}</span>
                      {selected(item.id) && missing.length > 0 && <span className="mt-1 block text-sm text-amber-700 dark:text-amber-400">依赖未启用：{missing.map((id) => catalog.capabilities.find((entry) => entry.id === id)?.title || id).join('、')}。此能力当前不可用。</span>}
                    </span>
                  </label>
                })}
              </div>
            </div>
          })}
        </fieldset>
        {webAvailable && <div className="mt-5 border-t border-slate-200 pt-4 dark:border-slate-800">
          <button type="button" onClick={() => onPageChange('web')} className="rounded text-sm font-medium text-blue-600 underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-blue-500 dark:text-blue-400">配置网络访问 →</button>
          <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">网页读取默认关闭；启用时选择访问范围，可按需限制或拒绝网站。</p>
        </div>}
      </section>
      {webAvailable && <section id="settings-panel-web" role="tabpanel" aria-labelledby="settings-tab-web" hidden={page !== 'web'}>
        <h3 className="text-base font-semibold">网络访问</h3>
        <p className="mt-1 text-sm leading-6 text-slate-500 dark:text-slate-400">网站规则作用于当前认证范围。保存后，后续网络请求按最新规则检查。</p>
        <fieldset disabled={disabled} aria-label="网页访问策略" className="mt-5 space-y-5">
          <div><h4 className="text-sm font-semibold">网页读取</h4><p className="mt-1 text-sm leading-6 text-slate-500 dark:text-slate-400">读取网页文本，仅 HTTPS / 443，不跟随跳转，不携带账号凭据。关闭会保留已填规则。</p></div>
          <WebsiteFields prefix="web" mode={selected('web_read') ? draft.webPolicy.mode || 'allowlist' : 'disabled'} allowed={draft.domainText}
            denied={draft.deniedDomainText} errorField={errorField}
            onMode={(mode) => onChange({ ...toggleCapability(catalog, draft, 'web_read', mode !== 'disabled'),
              webPolicy: { ...draft.webPolicy, mode: mode === 'disabled' ? draft.webPolicy.mode : mode } })}
            onAllowed={(text) => onChange({ ...draft, domainText: text })} onDenied={(text) => onChange({ ...draft, deniedDomainText: text })} />
          <details className="group border-t border-slate-200 pt-4 dark:border-slate-800">
            <summary className="cursor-pointer rounded text-sm font-medium focus-visible:outline-2 focus-visible:outline-blue-500">高级限制</summary>
            <div className="mt-4 grid grid-cols-1 gap-4 sm:grid-cols-2">
              {webLimits.map(([key, label, min, max]) => <div key={key}>
                <label htmlFor={`web-${key}`} className="mb-2 block text-sm">{label}</label>
                <input id={`web-${key}`} type="number" aria-label={label} min={min} max={max} step={1}
                  aria-invalid={errorField === `web-${key}`} value={Number.isFinite(draft.webPolicy[key]) ? draft.webPolicy[key] : ''}
                  onChange={(event) => onChange({ ...draft, webPolicy: { ...draft.webPolicy, [key]: event.target.valueAsNumber } })}
                  className={inputClass} />
              </div>)}
            </div>
            <p className="mt-4 text-sm leading-6 text-slate-500 dark:text-slate-400">配额跨服务进程共享，认证范围和用户同时计数。自然分钟窗口；同一数据库硬上限为 8 个并发、240 次/分钟。</p>
          </details>
        </fieldset>
        <fieldset disabled={disabled} aria-label="扩展网络访问策略" className="mt-6 space-y-4 border-t border-slate-200 pt-5 dark:border-slate-800">
          <div><h4 className="text-sm font-semibold">技能来源与 MCP HTTP</h4><p className="mt-1 text-sm leading-6 text-slate-500 dark:text-slate-400">适用于发现、来源下载、MCP HTTP 连接及其授权服务。授权服务的域名也需符合规则；stdio 容器网络由启动模板控制。</p></div>
          <WebsiteFields prefix="extension" mode={draft.extensionPolicy.mode} allowed={draft.extensionAllowedText} denied={draft.extensionDeniedText}
            errorField={errorField} onMode={(mode) => onChange({ ...draft, extensionPolicy: { ...draft.extensionPolicy, mode } })}
            onAllowed={(text) => onChange({ ...draft, extensionAllowedText: text })} onDenied={(text) => onChange({ ...draft, extensionDeniedText: text })} />
        </fieldset>
        {draft.deploymentPolicy && <details className="mt-6 border-t border-slate-200 pt-5 dark:border-slate-800">
          <summary className="cursor-pointer rounded text-sm font-medium focus-visible:outline-2 focus-visible:outline-blue-500">部署级私网例外</summary>
          <p className="mt-3 text-sm leading-6 text-slate-500 dark:text-slate-400">影响当前部署中的所有认证范围。仅为可信内网服务或代理映射批准准确来源；网站允许规则仍然有效，云元数据地址仍被拒绝。</p>
          <fieldset disabled={disabled} className="mt-4 space-y-4">
            {([
              ['extension_private_origins', 'extension-origins', '技能与 MCP 的准确来源', draft.extensionOriginText, 'extensionOriginText'],
              ['web_private_origins', 'web-origins', '网页读取的准确来源', draft.webOriginText, 'webOriginText'],
            ] as const).map(([key, id, label, value, draftKey]) => {
              const source = draft.deploymentPolicy!.sources[key]
              const locked = source === 'environment' || source === 'file'
              return <div key={id}>
                <label htmlFor={id} className="mb-2 block text-sm font-medium">{label}</label>
                <textarea id={id} value={value} readOnly={locked} aria-invalid={errorField === id} rows={3} maxLength={16384} spellCheck={false}
                  onChange={(event) => onChange({ ...draft, [draftKey]: event.target.value })} placeholder="https://service.example.com"
                  className={`${inputClass} font-mono ${locked ? 'bg-slate-50 dark:bg-slate-900' : ''}`} />
                <p className="mt-2 text-sm leading-6 text-slate-500 dark:text-slate-400">{locked ? `由${source === 'environment' ? '环境变量' : '部署配置文件'}锁定，在对应来源修改。` : '每行一个 scheme://主机[:端口]，不填写路径或通配符；保存后持续生效。'}</p>
              </div>
            })}
            {draft.deploymentPolicy.proxy && <p className="text-sm break-all text-slate-500 dark:text-slate-400">扩展代理：{draft.deploymentPolicy.proxy}（部署配置）</p>}
          </fieldset>
        </details>}
      </section>}
      {!webAvailable && <section id="settings-panel-web" role="tabpanel" aria-labelledby="settings-tab-web" hidden={page !== 'web'}>
        <h3 className="text-base font-semibold">网络访问</h3>
        <p className="mt-2 text-sm leading-6 text-slate-500 dark:text-slate-400">当前服务尚未部署网页读取能力。请先完成服务版本升级，再配置访问权限。</p>
      </section>}
    </>
  )
}
