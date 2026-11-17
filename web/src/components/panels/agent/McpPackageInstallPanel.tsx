import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { getAccessToken } from '@/lib/auth'

export type PackageInstallation = { id: string; name: string; state: string; asset_id: string | null; error: string | null; kind?: string }
const activeStates = new Set(['queued', 'preparing', 'resolving', 'installing', 'packaging', 'succeeded'])
const labels: Record<string, string> = { queued: '等待准备', preparing: '准备运行环境', resolving: '解析并下载依赖', installing: '安装已校验的依赖', packaging: '保存运行环境', succeeded: '创建个人连接', installed: '已添加', ready: '候选版本已准备，可验证后切换', repaired: '运行环境已恢复', failed: '准备失败', cancelled: '已取消', removed: '连接已删除' }
const input = 'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

async function read(response: Response) {
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : data.detail?.message || '读取安装状态失败')
  return data
}

export function McpBuildStatus({ item, onUpdate, onInstalled, onManage }: { item: PackageInstallation; onUpdate: (item: PackageInstallation) => void; onInstalled: () => Promise<void>; onManage: (id: string) => void }) {
  const repairing = ['template_repair', 'artifact_repair'].includes(item.kind || '')
  const callbacks = useRef({ onUpdate, onInstalled }), identity = useRef(getAccessToken())
  const alive = useRef(true)
  callbacks.current = { onUpdate, onInstalled }
  const [error, setError] = useState(''), [busy, setBusy] = useState(false)
  const actions = useRef<AbortController | null>(null)
  const polling = useRef<AbortController | null>(null), mutation = useRef(0)
  const actionTimeout = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => { alive.current = true; return () => { alive.current = false; actions.current?.abort(); clearTimeout(actionTimeout.current) } }, [])
  useEffect(() => {
    if (!activeStates.has(item.state)) return
    let mounted = true, timer: ReturnType<typeof setTimeout>, timeout: ReturnType<typeof setTimeout> | undefined, controller: AbortController | undefined
    async function poll() {
      if (!mounted || identity.current !== getAccessToken()) return
      if (actions.current) { timer = setTimeout(poll, 2000); return }
      const at = mutation.current
      controller = new AbortController()
      polling.current = controller
      timeout = setTimeout(() => controller?.abort(), 15000)
      try {
        const next: PackageInstallation = await read(await fetch(`/api/extensions/mcp/installations/${item.id}`, { cache: 'no-store', signal: controller.signal }))
        if (!mounted || identity.current !== getAccessToken()) return
        if (controller.signal.aborted) throw new Error('读取状态超时')
        if (at === mutation.current) {
          setError(''); callbacks.current.onUpdate(next)
          if (['installed', 'repaired', 'ready'].includes(next.state)) { await callbacks.current.onInstalled(); return }
          if (!activeStates.has(next.state)) return
        }
      } catch (cause) {
        if (mounted && at === mutation.current && identity.current === getAccessToken()) setError(controller.signal.aborted ? '读取状态超时，正在重试' : cause instanceof Error ? cause.message : '状态暂不可用')
      } finally { clearTimeout(timeout); if (polling.current === controller) polling.current = null }
      if (mounted && identity.current === getAccessToken()) timer = setTimeout(poll, 2000)
    }
    timer = setTimeout(poll, 500)
    return () => { mounted = false; clearTimeout(timer); clearTimeout(timeout); controller?.abort() }
  }, [item.id, item.state])
  async function action(operation: string) {
    if (actions.current || identity.current !== getAccessToken()) return
    mutation.current++
    polling.current?.abort()
    const controller = new AbortController(); actions.current = controller
    const timeout = setTimeout(() => controller.abort(), 15000)
    actionTimeout.current = timeout
    setBusy(true); setError('')
    try {
      const next = await read(await fetch(`/api/extensions/mcp/installations/${item.id}/${operation}`, { method: 'POST', signal: controller.signal }))
      if (alive.current && !controller.signal.aborted && identity.current === getAccessToken()) callbacks.current.onUpdate(next)
    } catch (cause) {
      if (alive.current && identity.current === getAccessToken()) setError(controller.signal.aborted ? '等待超时，请核对安装状态后重试' : cause instanceof Error ? cause.message : '操作失败')
    } finally { clearTimeout(timeout); actions.current = null; if (alive.current && identity.current === getAccessToken()) setBusy(false) }
  }
  return <div role="group" className="min-w-0 space-y-1.5" aria-label={`${item.name} 安装状态`}>
    <div className="flex flex-wrap items-center justify-end gap-3">
      <span role="status" className="text-xs text-slate-500 dark:text-slate-400">{item.kind === 'candidate' && item.state === 'succeeded' ? '保存候选版本' : repairing && item.state === 'succeeded' ? '发布恢复的运行环境' : labels[item.state] || '状态暂不可用'}</span>
      {activeStates.has(item.state) && <Button size="sm" variant="outline" disabled={busy} onClick={() => void action('cancel')}>{repairing ? '取消恢复' : '取消添加'}</Button>}
      {['failed', 'cancelled'].includes(item.state) && <Button size="sm" variant="outline" disabled={busy} onClick={() => void action('retry')}>重试</Button>}
      {item.state === 'installed' && item.asset_id && <Button size="sm" variant="outline" onClick={() => onManage(item.asset_id!)}>配置使用</Button>}
    </div>
    {(error || item.error) && <p role="alert" className="max-w-xl break-words text-xs leading-5 text-rose-600 dark:text-rose-400">{error || item.error}</p>}
  </div>
}

export function McpPackageInstallPanel({ onChanged, onManage, refreshKey, onDraftChange }: { onChanged: () => Promise<void>; onManage: (id: string) => void; refreshKey: number; onDraftChange?: (dirty: boolean) => void }) {
  const identity = useRef(getAccessToken()), callbacks = useRef({ onChanged, onManage })
  const alive = useRef(true)
  callbacks.current = { onChanged, onManage }
  const [items, setItems] = useState<PackageInstallation[]>([]), [enabled, setEnabled] = useState<boolean | null>(null)
  const [reading, setReading] = useState(true), [readError, setReadError] = useState(''), [readRetry, setReadRetry] = useState(0)
  const [registry, setRegistry] = useState('npm'), [name, setName] = useState(''), [version, setVersion] = useState('latest')
  const [entry, setEntry] = useState(''), [args, setArgs] = useState('[]'), [environment, setEnvironment] = useState('')
  const draft = JSON.stringify([registry, name, version, entry, args, environment])
  const [savedDraft, setSavedDraft] = useState(draft)
  const [busy, setBusy] = useState(false), [error, setError] = useState('')
  const itemsEpoch = useRef(0)
  const action = useRef<AbortController | null>(null)
  const actionTimeout = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => { alive.current = true; return () => { alive.current = false; action.current?.abort(); clearTimeout(actionTimeout.current) } }, [])
  useEffect(() => { if (identity.current === getAccessToken()) onDraftChange?.(draft !== savedDraft) }, [draft, savedDraft, onDraftChange])
  useEffect(() => {
    let active = true
    const at = itemsEpoch.current
    const current = () => active && identity.current === getAccessToken()
    const controller = new AbortController(), timeout = setTimeout(() => {
      controller.abort()
      if (current()) { setReadError('读取安装任务超时，请重试'); setReading(false) }
    }, 15000)
    setReading(true); setReadError('')
    void fetch('/api/extensions/mcp/installations', { cache: 'no-store', signal: controller.signal }).then(read).then(value => {
      if (!controller.signal.aborted && current()) { if (at === itemsEpoch.current) setItems(value.items); setEnabled(value.enabled) }
    }).catch(cause => { if (!controller.signal.aborted && current()) setReadError(cause instanceof Error ? cause.message : '读取安装任务失败') })
      .finally(() => { clearTimeout(timeout); if (!controller.signal.aborted && current()) setReading(false) })
    return () => { active = false; clearTimeout(timeout); controller.abort() }
  }, [refreshKey, readRetry])
  const update = (next: PackageInstallation) => { itemsEpoch.current++; setItems(previous => [next, ...previous.filter(item => item.id !== next.id)]) }
  async function add() {
    if (action.current || identity.current !== getAccessToken()) return
    const controller = new AbortController(); action.current = controller
    const timeout = setTimeout(() => controller.abort(), 15000)
    actionTimeout.current = timeout
    setBusy(true); setError('')
    try {
      const argumentsValue = JSON.parse(args)
      if (!Array.isArray(argumentsValue) || argumentsValue.some(value => typeof value !== 'string')) throw new Error('启动参数必须是 JSON 字符串数组，如 ["--timezone", "Asia/Shanghai"]')
      const value = await read(await fetch('/api/extensions/mcp/installations', { method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
        body: JSON.stringify({ name: name.trim().slice(0, 128), package: { registry_type: registry, identifier: name.trim(), version: version.trim() || 'latest', entrypoint: entry.trim(), arguments: argumentsValue, secret_env_names: environment.split(',').map(value => value.trim()).filter(Boolean) } }) }))
      if (alive.current && !controller.signal.aborted && identity.current === getAccessToken()) { update(value.installation); setSavedDraft(draft) }
    } catch (cause) { if (alive.current && identity.current === getAccessToken()) setError(controller.signal.aborted ? '等待超时，任务可能已提交。重新打开我的连接可核对，重复添加不会创建重复任务。' : cause instanceof SyntaxError ? '启动参数必须是有效的 JSON 字符串数组，如 ["--timezone", "Asia/Shanghai"]' : cause instanceof Error ? cause.message : '添加失败') }
    finally { clearTimeout(timeout); action.current = null; if (alive.current && identity.current === getAccessToken()) setBusy(false) }
  }
  const visibleItems = items.filter(item => item.kind !== 'candidate' && !['removed', 'cancelled'].includes(item.state))
  const completedStates = new Set(['installed', 'repaired', 'ready'])
  const activeItems = visibleItems.filter(item => !completedStates.has(item.state))
  const completedItems = visibleItems.filter(item => completedStates.has(item.state))
  return <section aria-label="从包添加 MCP" className="space-y-4">
    {reading && <p role="status" className="text-sm text-slate-500 dark:text-slate-400">读取安装任务中…</p>}
    {readError && <div className="space-y-2"><p role="alert" className="break-words text-sm text-rose-600 dark:text-rose-400">{readError}</p><Button type="button" size="sm" variant="outline" disabled={reading} onClick={() => setReadRetry(value => value + 1)}>重试读取安装任务</Button></div>}
    {activeItems.length > 0 && <ul className="divide-y divide-slate-200 dark:divide-slate-800">{activeItems.map(item => <li key={item.id} className="flex flex-wrap items-start justify-between gap-3 py-3"><span className="min-w-0 break-all text-sm">{item.name}</span><McpBuildStatus item={item} onUpdate={update} onInstalled={() => callbacks.current.onChanged()} onManage={id => callbacks.current.onManage(id)} /></li>)}</ul>}
    {completedItems.length > 0 && <details open={completedItems.length <= 2} className="rounded-md border border-slate-200 px-3 py-2 dark:border-slate-800">
      <summary className="cursor-pointer text-xs font-medium text-slate-600 dark:text-slate-300">{`已完成准备的包环境（${completedItems.length}）`}</summary>
      <ul className="mt-2 divide-y divide-slate-200 dark:divide-slate-800">{completedItems.map(item => <li key={item.id} className="flex flex-wrap items-start justify-between gap-3 py-2.5"><span className="min-w-0 break-all text-sm">{item.name}</span><McpBuildStatus item={item} onUpdate={update} onInstalled={() => callbacks.current.onChanged()} onManage={id => callbacks.current.onManage(id)} /></li>)}</ul>
    </details>}
    <details className="space-y-4">
      <summary className="w-fit cursor-pointer text-sm font-medium">从 npm / PyPI 包添加</summary>
      <p className="text-xs leading-5 text-slate-500 dark:text-slate-400">输入服务提供方给出的包名。系统在容器中准备依赖，完成后在我的连接中配置使用。版本范围首次解析后固定。</p>
      {enabled === false && <p className="text-sm text-slate-500 dark:text-slate-400">管理员尚未启用自动容器构建。</p>}
      <div className="grid gap-3 sm:grid-cols-[7rem_minmax(0,1fr)_9rem]">
        <label className="space-y-1 text-sm">包来源<select aria-label="MCP 包来源" className={input} value={registry} onChange={event => setRegistry(event.target.value)}><option value="npm">npm</option><option value="pypi">PyPI</option></select></label>
        <label className="space-y-1 text-sm">包名<input aria-label="MCP 包名" className={input} value={name} maxLength={214} onChange={event => setName(event.target.value)} placeholder={registry === 'npm' ? '@modelcontextprotocol/server-everything' : 'mcp-server-time'} /></label>
        <label className="space-y-1 text-sm">版本<input aria-label="MCP 包版本" className={input} value={version} maxLength={128} onChange={event => setVersion(event.target.value)} /></label>
      </div>
      <details className="space-y-3"><summary className="w-fit cursor-pointer text-xs text-slate-500 dark:text-slate-400">启动参数与凭据名称（可选）</summary>
        <label className="block space-y-1 text-sm">入口名称<input className={input} value={entry} onChange={event => setEntry(event.target.value)} placeholder="通常自动识别；包包含多个入口时填写" /></label>
        <label className="block space-y-1 text-sm">启动参数（JSON 数组）<input className={input} value={args} onChange={event => setArgs(event.target.value)} /></label>
        <label className="block space-y-1 text-sm">环境变量名称<input className={input} value={environment} onChange={event => setEnvironment(event.target.value)} placeholder="如 API_KEY, ACCESS_TOKEN" /></label>
        <p className="text-xs text-slate-500 dark:text-slate-400">这里只填变量名称，密钥在准备完成后的个人连接中填写。</p>
      </details>
      <div className="flex justify-end"><Button size="sm" disabled={!enabled || !name.trim() || busy} onClick={() => void add()}>{busy ? '添加中…' : '添加'}</Button></div>
    </details>
    {error && <p role="alert" className="break-words text-sm text-rose-600 dark:text-rose-400">{error}</p>}
  </section>
}
