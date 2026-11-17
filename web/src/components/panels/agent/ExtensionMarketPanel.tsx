import { useEffect, useRef, useState } from 'react'
import { getAccessToken } from '@/lib/auth'
import { Button } from '@/components/ui/button'
import { MarkdownView } from '@/components/common/MarkdownView'
import { CodeEditor } from '@/components/common/CodeEditor'
import { McpBuildStatus } from './McpPackageInstallPanel'

type Config = Record<string, any>
type Page = { items: Config[]; next_cursor: string | null; skipped: number; truncated?: boolean }
type Operation = { controller: AbortController; timer: ReturnType<typeof setTimeout> }
type Failure = { message: string; network?: string }
type Props = {
  provider: 'skill-packages' | 'mcp'
  onChanged: () => Promise<void>
  onManage: (id: string) => Promise<void>
  onPrepareStdio: (name: string, reference: Config) => void
}
const input = 'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'
const itemKey = (provider: string, item: Config) => provider === 'skill-packages' ? `${item.repository.toLowerCase()}/${item.skill}` : `${item.name}@${item.version}`

export function ExtensionMarketPanel({ provider, onChanged, onManage, onPrepareStdio }: Props) {
  const identity = useRef(getAccessToken())
  const alive = useRef(true), generation = useRef(0), active = useRef(new Map<string, Operation>())
  const [query, setQuery] = useState(''), [searched, setSearched] = useState('')
  const [page, setPage] = useState<Page | null>(null)
  const [busy, setBusy] = useState<Record<string, boolean>>({}), [errors, setErrors] = useState<Record<string, Failure>>({})
  const hasWork = Object.keys(busy).length > 0
  const error = errors['']?.message || errors.search?.message
  const networkError = Object.values(errors).find(value => value.network)?.network
  const current = (at: number) => alive.current && at === generation.current && identity.current === getAccessToken()
  const abortAll = () => { generation.current++; active.current.forEach(({ controller, timer }) => { clearTimeout(timer); controller.abort() }); active.current.clear() }
  const cancel = () => { abortAll(); setBusy({}) }
  const clear = () => { cancel(); setQuery(''); setSearched(''); setPage(null); setErrors({}) }
  useEffect(() => {
    alive.current = true
    clear()
    return () => { alive.current = false; abortAll() }
  }, [provider])

  async function operation(key: string, url: string, body: Config | undefined, apply: (value: any) => void | Promise<void>) {
    if (active.current.has(key) || active.current.has('search')) return
    if (identity.current !== getAccessToken()) { setErrors({ '': { message: '登录身份已改变，请重新打开我的扩展' } }); return }
    const at = generation.current, controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), url.startsWith('skill-packages/') ? 160000 : 40000)
    const task = { controller, timer }
    active.current.set(key, task)
    const relevant = () => current(at) && active.current.get(key) === task
    setBusy(previous => ({ ...previous, [key]: true }))
    setErrors(previous => { const next = { ...previous }; delete next[key]; return next })
    try {
      const response = await fetch('/api/extensions/market/' + url, {
        method: body ? 'POST' : 'GET', cache: 'no-store', signal: controller.signal,
        ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
      })
      const value = await response.json()
      if (controller.signal.aborted) throw new Error('等待超时')
      if (!response.ok) {
        if (relevant()) setErrors(previous => ({ ...previous, [key]: {
          message: typeof value.detail === 'string' ? value.detail : value.detail?.message || `请求失败（HTTP ${response.status}）`,
          network: ['market_network_policy', 'market_website_policy', 'market_dns'].includes(value.detail?.code) ? value.detail.code : undefined,
        } }))
        return
      }
      if (relevant()) await apply(value)
    } catch (cause) {
      if (relevant()) setErrors(previous => ({ ...previous, [key]: { message: controller.signal.aborted ? '等待超时。请重新搜索核对状态后重试。' : cause instanceof Error ? cause.message : '请求失败' } }))
    } finally {
      clearTimeout(timer)
      if (relevant()) setBusy(previous => { const next = { ...previous }; delete next[key]; return next })
      if (active.current.get(key) === task) active.current.delete(key)
    }
  }
  function search(next = false) {
    if (active.current.size) return
    const term = next ? searched : query.trim()
    if (term.length < 2 || term.length > 100) { setErrors({ '': { message: '请输入 2–100 个字符的搜索词' } }); return }
    if (!next) { setPage(null); setSearched('') }
    void operation('search', `${provider}?q=${encodeURIComponent(term)}` + (next && page?.next_cursor ? '&cursor=' + encodeURIComponent(page.next_cursor) : ''), undefined, value => {
      setSearched(term); setPage(previous => next && previous ? { ...value, items: [...previous.items, ...value.items.filter((item: Config) => !previous.items.some(old => itemKey(provider, old) === itemKey(provider, item)))] } : value)
    })
  }
  function updateItem(key: string, change: (value: Config) => Config) {
    setPage(previous => previous ? { ...previous, items: previous.items.map(item => itemKey(provider, item) === key ? change(item) : item) } : previous)
  }
  function previewSkill(item: Config) {
    const key = itemKey(provider, item)
    void operation(key, 'skill-packages/resolve', { repository: item.repository, skill: item.skill }, value => {
      updateItem(key, previous => ({ ...previous, review: value }))
    })
  }
  function installSkill(item: Config) {
    const key = itemKey(provider, item), review = item.review
    if (!review || !review.bundle_digest || !review.markdown) return
    void operation(key, 'skill-packages/import', { source: review.source, instructions_digest: review.instructions_digest, bundle_digest: review.bundle_digest, install: true }, async value => {
      updateItem(key, previous => ({ ...previous, review: undefined, installation: { asset_id: value.asset.id, state: 'installed' } }))
      await onChanged()
    })
  }
  function addMcp(item: Config, option: Config) {
    const key = itemKey(provider, item)
    void operation(key, 'mcp/add', { name: item.name, version: item.version, option_id: option.id }, async value => {
      if (value.installation) {
        updateItem(key, previous => ({ ...previous, options: previous.options.map((entry: Config) => entry.id === option.id ? { ...entry, installation: value.installation } : entry) }))
        return
      }
      updateItem(key, previous => ({ ...previous, options: previous.options.map((entry: Config) => entry.id === option.id ? { ...entry, asset_id: value.asset.id, asset_enabled: value.asset.enabled, asset_stale: false } : entry) }))
      await onChanged()
    })
  }
  const manage = (id: string) => { void onManage(id).catch(cause => { if (alive.current && identity.current === getAccessToken()) setErrors(previous => ({ ...previous, '': { message: cause instanceof Error ? cause.message : '无法打开扩展设置' } })) }) }
  function mcpAction(item: Config, option: Config | undefined) {
    const key = itemKey(provider, item)
    if (option?.installation && !['removed', 'installed'].includes(option.installation.state)) return <McpBuildStatus item={option.installation} onUpdate={next => updateItem(key, previous => ({ ...previous, options: previous.options.map((entry: Config) => entry.id === option.id ? { ...entry, installation: next, ...(next.asset_id ? { asset_id: next.asset_id, asset_enabled: true } : {}) } : entry) }))} onInstalled={onChanged} onManage={manage} />
    if (option?.asset_id) return <div className="flex items-center justify-end gap-3"><span className="text-sm text-slate-500 dark:text-slate-400">{option.asset_enabled === false ? '已停用' : option.asset_stale ? '需更新' : '已添加'}</span><Button size="sm" variant="outline" disabled={!!busy[key] || !!busy.search || option.asset_stale && !option.available} onClick={() => option.asset_stale ? addMcp(item, option) : manage(option.asset_id)}>{option.asset_stale ? busy[key] ? '更新中…' : '更新' : '配置使用'}</Button></div>
    if (option?.available) return <Button size="sm" disabled={!!busy[key] || !!busy.search} aria-label={`添加 ${item.title || item.name}${option === item.options[0] ? '' : ` · ${option.label}`}`} onClick={() => addMcp(item, option)}>{busy[key] ? '添加中…' : '添加'}</Button>
    if (option?.can_prepare && option.package) return <Button size="sm" variant="outline" disabled={!!busy[key] || !!busy.search} onClick={() => onPrepareStdio(item.title || item.name, option.package)}>准备运行环境</Button>
    return <Button size="sm" variant="outline" disabled>暂不可添加</Button>
  }

  return <section className="min-w-0 space-y-4" aria-label="扩展市场">
    <h3 className="text-base font-semibold">{provider === 'skill-packages' ? '发现技能包' : '发现 MCP'}</h3>
    <p className="text-sm text-slate-500 dark:text-slate-400">{provider === 'skill-packages' ? '从 skills.sh 搜索技能包，查看固定版本内容后确认安装。' : '从 MCP 官方目录添加到我的连接。'}搜索词会发给该目录。</p>
    <div className="flex flex-wrap items-end gap-2">
      <label className="min-w-40 flex-1 space-y-1 text-sm">搜索词<input aria-label="扩展搜索词" placeholder={provider === 'mcp' ? '搜索服务名称，如 github' : '搜索技能，如 pdf'} maxLength={100} className={input} value={query} onChange={event => { if (active.current.size) cancel(); setQuery(event.target.value); setPage(null); setErrors({}) }} onKeyDown={event => { if (event.key === 'Enter' && !event.nativeEvent?.isComposing && event.keyCode !== 229) { event.preventDefault(); search() } }} /></label>
      <Button type="button" disabled={hasWork} onClick={() => search()}>{busy.search ? '搜索中…' : '搜索'}</Button>
      {!!query && <Button type="button" variant="ghost" onClick={clear} aria-label="清空搜索">清空</Button>}
      {hasWork && <Button type="button" variant="ghost" onClick={cancel}>停止等待</Button>}
    </div>
    {provider === 'mcp' && <p className="text-xs text-slate-500 dark:text-slate-400">按服务名称搜索。添加后点击“配置使用”，按提示连接、选择工具并用于当前智能体。</p>}
    {error && <p role="alert" className="break-words text-sm text-rose-600 dark:text-rose-400">{error}</p>}
    {networkError === 'market_website_policy' && <p className="text-sm text-slate-500 dark:text-slate-400">请管理员在「配置 → 网络访问 → 技能来源与 MCP HTTP」检查网站规则。私网例外不能覆盖拒绝域名。</p>}
    {!!networkError && networkError !== 'market_website_policy' && <details className="space-y-3 rounded-md border border-slate-200 p-3 text-sm dark:border-slate-700" open>
      <summary className="cursor-pointer font-medium">部署网络配置在哪里？</summary>
      <p className="text-slate-500 dark:text-slate-400">这是 TC Studio 后端发出的请求。部署管理员可在「配置 → 网络访问 → 部署级私网例外」管理；也支持独立的 network.toml 配置文件和环境变量。页面会说明哪些字段已被部署配置锁定。</p>
      <p className="text-slate-500 dark:text-slate-400">先检查 DNS 是否返回正常公网地址。如果使用可信代理的 Fake-IP 或内部解析，管理员可批准下面的准确来源：</p>
      <pre className="overflow-x-auto whitespace-pre-wrap break-all rounded border border-slate-200 p-3 text-xs dark:border-slate-700">TC_STUDIO_EXTENSION_PRIVATE_ORIGINS=https://skills.sh,https://registry.modelcontextprotocol.io,https://api.github.com</pre>
      <p className="text-slate-500 dark:text-slate-400">该设置只批准列出的来源，目录请求不跟随跳转，TLS 校验仍然生效。技能解析还会访问 GitHub API。需要 HTTP 代理时另设 TC_STUDIO_EXTENSION_PROXY_URL；通用 HTTPS_PROXY / ALL_PROXY 不会被扩展请求自动读取。</p>
      <p className="text-slate-500 dark:text-slate-400">页面保存无需重启；修改挂载的 network.toml 后，后续请求会读取新值。Docker 使用环境变量时，可放在项目根目录 .env，修改后运行 docker compose up -d --force-recreate tc-studio。直接启动使用 export 时需重启后端；本机浏览器的网络设置不影响容器。</p>
    </details>}
    {page && <p role="status" className="text-sm text-slate-500 dark:text-slate-400">{page.items.length ? `“${searched}” · ${page.items.length} 个结果` : `未找到与“${searched}”匹配的结果。`}</p>}
    <ul className="divide-y divide-slate-200 dark:divide-slate-800">{(page?.items || []).map(item => {
      const key = itemKey(provider, item), installation = item.installation
      const options: Config[] = item.options || []
      const primary = options.find(option => option.asset_id) || options.find(option => option.available && option.transport === 'streamable-http') || options.find(option => option.available) || options[0]
      return <li key={key} data-market-result={key} className="min-w-0 py-4">
        <div className="flex min-w-0 items-start justify-between gap-4">
          <div className="min-w-0 flex-1 space-y-1.5">
            <p className="break-words text-sm font-medium [overflow-wrap:anywhere]">{item.title || item.name}</p>
            {provider === 'skill-packages' ? <p className="break-all text-xs leading-5 text-slate-500 dark:text-slate-400">{item.repository} · {item.skill}<span className="ml-2">{Number(item.installs || 0).toLocaleString()} 次安装</span></p> : <>
              <p className="break-words text-sm leading-6 text-slate-500 dark:text-slate-400">{item.description}</p>
              <p className="break-all text-xs leading-5 text-slate-500 dark:text-slate-400">{item.name} · {Array.from(new Set(options.map(option => option.label))).join(' / ') || '需要自定义配置'}</p>
              {primary?.package && <p className="break-all text-xs leading-5 text-slate-500 dark:text-slate-400">{primary.package.identifier} · {primary.package.version}</p>}
              {!primary?.available && <p className="text-xs leading-5 text-slate-500 dark:text-slate-400">{primary?.reason || (item.status !== 'active' ? '此服务已下架或不再维护。' : '目录未提供可直接添加的连接，需要服务提供方补充配置。')}</p>}
            </>}
          </div>
          <div role="group" className="flex shrink-0 items-center justify-end gap-3" aria-label={`${item.title || item.name} 操作`}>
            {provider === 'skill-packages' ? installation && installation.state !== 'available' ? <><span className="text-sm text-slate-500 dark:text-slate-400">{installation.state === 'installed' ? '已安装' : installation.state === 'disabled' ? '已停用' : '已添加'}</span><Button size="sm" variant="outline" disabled={!!busy[key] || !!busy.search} onClick={() => manage(installation.asset_id)}>管理</Button></> : <Button size="sm" disabled={!!busy[key] || !!busy.search} aria-label={`预览 ${item.name}`} onClick={() => previewSkill(item)}>{busy[key] ? '读取中…' : '预览技能包'}</Button> : mcpAction(item, primary)}
          </div>
        </div>
        {provider === 'mcp' && options.length > 1 && <details className="mt-3 text-xs text-slate-500 dark:text-slate-400"><summary className="w-fit cursor-pointer">其它连接方式</summary><ul className="mt-2 space-y-3">{options.filter(option => option !== primary).map(option => <li key={option.id} className="flex items-start justify-between gap-4"><div className="min-w-0 space-y-1"><p>{option.label}</p><p className="break-all">{option.package?.identifier || option.config?.url}</p>{!option.available && !option.asset_id && <p className="leading-5">{option.reason}</p>}</div><div className="shrink-0">{mcpAction(item, option)}</div></li>)}</ul></details>}
        {provider === 'skill-packages' && item.review && <section aria-label="市场技能包审阅" className="mt-4 space-y-3 border-t border-slate-200 pt-4 dark:border-slate-700">
          <h4 className="text-sm font-medium">确认安装 · {item.review.name}</h4>
          <p className="break-all text-xs text-slate-500">固定提交：{item.review.source.commit} · 内容摘要：{item.review.bundle_digest}</p>
          <p className="text-xs text-slate-500">{item.review.files?.length || 0} 个文件。Python 使用平台受控进程；其他脚本需要部署提供对应容器运行时。</p>
          <p className="text-xs text-slate-500">脚本类型：{JSON.stringify(item.review.runtime)}。allowed-tools 为声明信息，实际权限以智能体及平台策略为准。</p>
          <details><summary className="cursor-pointer text-xs">文件清单</summary><pre className="max-h-40 overflow-auto text-xs">{item.review.files?.join('\n')}</pre></details>
          <div className="max-h-80 overflow-auto"><MarkdownView content={item.review.markdown.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, '')} passive /></div>
          <details><summary className="cursor-pointer text-xs">完整 SKILL.md</summary><CodeEditor value={item.review.markdown} filename="SKILL.md" readOnly height="20rem" /></details>
          <div className="flex flex-wrap gap-2"><Button size="sm" disabled={!!busy[key]} onClick={() => installSkill(item)}>{busy[key] ? '导入安装中…' : '确认导入并安装'}</Button><Button size="sm" variant="outline" disabled={!!busy[key]} onClick={() => updateItem(key, previous => ({ ...previous, review: undefined }))}>取消预览</Button></div>
        </section>}
        {errors[key] && <p role="alert" className="mt-2 break-words text-sm text-rose-600 dark:text-rose-400">{errors[key].message}</p>}
      </li>
    })}</ul>
    {!!page?.skipped && <p className="text-xs text-slate-500 dark:text-slate-400">已忽略 {page.skipped} 条格式不兼容的结果。</p>}
    {page?.truncated && <p className="text-xs text-slate-500 dark:text-slate-400">显示前 20 条匹配结果，请缩小搜索范围。</p>}
    {page?.next_cursor && <Button variant="outline" disabled={hasWork || query.trim() !== searched} onClick={() => search(true)}>加载更多结果</Button>}
  </section>
}
