import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { getAccessToken } from '@/lib/auth'

export type McpWatch = {
  id: string; asset_id: string
  state: 'queued' | 'running' | 'reconnecting' | 'succeeded' | 'failed' | 'cancelled'
  created_at: number; updated_at: number; expires_at: number; protocol: string | null
  honored: { tools_list_changed?: boolean; resources_list_changed?: boolean; prompts_list_changed?: boolean; resource_subscriptions?: string[] } | null
  resource_uris: string[]; event_count: number; reconnects: number; catalog_stale: boolean; error_code: string | null
  resource_snapshots: { uri: string; digest: string; bytes: number; updated_at: number }[]
  catalog_snapshot: { digest: string; updated_at: number; tools: number; resources: number; resource_templates: number; prompts: number } | null
}
type Props = {
  assetId: string; personal: boolean; enabled?: boolean
  resources: { uri: string; name?: string }[]
  onCatalogStale?: () => void
}
const active = (watch: McpWatch | null) => !!watch && ['queued', 'running', 'reconnecting'].includes(watch.state)
const labels: Record<McpWatch['state'], string> = {
  queued: '等待启动', running: '监听中', reconnecting: '正在重连', succeeded: '已结束', failed: '监听失败', cancelled: '已停止',
}
const resourceLimit = 8
const resourceLimitError = '最多选择 8 个资源 URI，请先取消一项。'
const directoryNotices = [
  { key: 'tools_list_changed', label: '工具目录' },
  { key: 'resources_list_changed', label: '资源目录' },
  { key: 'prompts_list_changed', label: '提示目录' },
] as const

/** Observes saved connection state without saving drafts or refreshing catalogs. */
export function McpObservationPanel({ assetId, personal, enabled = true, resources, onCatalogStale }: Props) {
  const identity = getAccessToken()
  const [watch, setWatch] = useState<McpWatch | null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [actionError, setActionError] = useState('')
  const [selectionError, setSelectionError] = useState('')
  const [denied, setDenied] = useState(false)
  const epoch = useRef(0)
  const controls = useRef({ retry: () => {}, start: (_uris: string[]) => {}, stop: (_id: string) => {} })
  const staleCallback = useRef(onCatalogStale)
  staleCallback.current = onCatalogStale
  const choices = [...new Map(resources.filter(item => typeof item.uri === 'string' && item.uri)
    .map(item => [item.uri, item])).values()]
  const knownUris = useRef(new Set<string>())
  knownUris.current = new Set(choices.map(item => item.uri))
  const touched = useRef(false)
  const selectedUris = useRef<string[]>([])
  function selectUris(uris: string[]) {
    selectedUris.current = uris
    setSelected(uris)
  }

  useEffect(() => {
    const generation = ++epoch.current
    let alive = true, authorized = true, readEpoch = 0
    let timer: ReturnType<typeof setTimeout> | undefined
    let pollController: AbortController | undefined
    let mutation: AbortController | undefined
    let latest: McpWatch | null = null
    const settled = new Map<string, McpWatch>()
    const current = () => alive && epoch.current === generation && identity === getAccessToken()
    const url = `/api/extensions/mcp/${encodeURIComponent(assetId)}/observation`
    const headers = identity ? { Authorization: `Bearer ${identity}` } : {}
    touched.current = false
    setWatch(null); selectUris([]); setError(''); setActionError(''); setSelectionError(''); setDenied(false); setBusy(''); setLoading(personal)

    function accessDenied() {
      authorized = false
      clearTimeout(timer)
      setWatch(null); latest = null; setDenied(true)
      setActionError('')
      setError('当前身份无法读取此连接的监听，请核对权限后重试')
    }
    function apply(next: McpWatch | null) {
      if (next && next.asset_id !== assetId) throw new Error('监听状态与当前连接不匹配，请重新读取')
      const previous = latest
      next = next ? settled.get(next.id) || next : null
      if (next && !active(next)) {
        settled.set(next.id, next)
        if (settled.size > 32) settled.delete(settled.keys().next().value!)
      }
      latest = next
      setWatch(next)
      if (next && (!touched.current || active(next))) selectUris(next.resource_uris.filter(uri => knownUris.current.has(uri)))
      if (next?.catalog_stale && (!previous?.catalog_stale || previous.id !== next.id || previous.event_count !== next.event_count)) staleCallback.current?.()
    }
    function schedule() {
      clearTimeout(timer)
      if (current() && authorized && personal) timer = setTimeout(() => void poll(), 1500)
    }
    async function poll() {
      if (!current() || !authorized || !personal) return
      clearTimeout(timer)
      pollController?.abort()
      const controller = new AbortController(), at = ++readEpoch
      pollController = controller
      let timedOut = false
      const deadline = setTimeout(() => { timedOut = true; controller.abort() }, 10000)
      const clearDeadline = () => clearTimeout(deadline)
      controller.signal.addEventListener('abort', clearDeadline, { once: true })
      try {
        const response = await fetch(url, { headers, signal: controller.signal, cache: 'no-store' })
        if (!current() || at !== readEpoch || controller.signal.aborted) return
        if (response.status === 401 || response.status === 403) { accessDenied(); return }
        if (!response.ok) throw new Error('监听状态暂时无法同步，请重试')
        const data = await response.json()
        if (current() && at === readEpoch && !controller.signal.aborted) { apply(data.watch); setError('') }
      } catch {
        if (current() && at === readEpoch && (!controller.signal.aborted || timedOut)) setError(timedOut ? '监听状态同步超时，将自动重试' : '监听状态暂时无法同步，请重试')
      } finally {
        clearDeadline()
        controller.signal.removeEventListener('abort', clearDeadline)
        if (current() && at === readEpoch) { setLoading(false); schedule() }
      }
    }
    async function mutate(action: 'start' | 'stop', uris: string[] = [], expectedId?: string) {
      if (!current() || !authorized || !personal || mutation) return
      if (action === 'stop' && (!active(latest) || latest?.id !== expectedId)) return
      if (action === 'start' && active(latest)) return
      const requestedUris = [...new Set(uris.filter(uri => knownUris.current.has(uri)))]
      if (action === 'start' && requestedUris.length > resourceLimit) { setSelectionError(resourceLimitError); return }
      const baseId = latest?.id
      const controller = new AbortController()
      mutation = controller
      ++readEpoch; pollController?.abort(); schedule()
      setBusy(action); setError(''); setActionError(''); setSelectionError('')
      try {
        const response = await fetch(action === 'stop' ? url + '/stop' : url, {
          method: 'POST', signal: controller.signal,
          headers: { ...headers, 'Content-Type': 'application/json' },
          body: JSON.stringify(action === 'stop' ? { watch_id: expectedId } : { resource_uris: requestedUris }),
        })
        if (!current()) return
        if (response.status === 401 || response.status === 403) { accessDenied(); return }
        if (action === 'start' && response.status === 503) {
          const body = await response.json().catch(() => ({}))
          if (!current()) return
          if (body.detail === '此部署未启用 MCP 监听') {
            setActionError('此部署未启用 MCP 监听，请联系管理员')
            return
          }
        }
        if (!response.ok) throw new Error('mutation_failed')
        const data: { watch: McpWatch } = await response.json()
        if (!current() || !authorized) return
        if (action === 'stop' && data.watch.id !== expectedId) throw new Error('watch_changed')
        if (action === 'stop' ? latest?.id === expectedId : latest?.id === baseId || latest?.id === data.watch.id) apply(data.watch)
      } catch {
        if (current() && !controller.signal.aborted) setActionError(action === 'stop' ? '停止监听失败，请重新读取状态后重试' : '启动监听失败，请重试')
      } finally {
        if (current()) {
          mutation = undefined; setBusy('')
          if (authorized) void poll()
        }
      }
    }
    controls.current = {
      retry: () => { if (current()) { authorized = true; setDenied(false); setActionError(''); void poll() } },
      start: uris => { void mutate('start', uris) }, stop: id => { void mutate('stop', [], id) },
    }
    if (personal && assetId) void poll()
    return () => {
      alive = false; readEpoch++
      clearTimeout(timer); pollController?.abort(); mutation?.abort()
      controls.current = { retry: () => {}, start: () => {}, stop: () => {} }
    }
  }, [assetId, personal, identity])

  if (!personal) return null
  const running = active(watch)
  const snapshots = new Map((watch?.resource_snapshots || []).map(snapshot => [snapshot.uri, snapshot]))
  const honored = watch?.honored
  const confirmedDirectories = directoryNotices.filter(notice => honored?.[notice.key] === true)
  const confirmedUris = [...new Set(honored?.resource_subscriptions || [])]
  const unconfirmed = directoryNotices.filter(notice => honored?.[notice.key] !== true).map(notice => notice.label as string)
  const missingResources = watch?.resource_uris.filter(uri => !confirmedUris.includes(uri)).length || 0
  if (missingResources) unconfirmed.push(`${missingResources} 个所选资源`)
  const legacy = !!watch?.protocol && /^\d{4}-\d{2}-\d{2}$/.test(watch.protocol) && watch.protocol < '2026-07-28'
  return <section aria-label="MCP 变化监听" className="space-y-3 border-t border-slate-200 pt-4 dark:border-slate-800">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h4 className="text-sm font-medium">变化监听</h4>
      <Button type="button" size="sm" variant="outline" disabled={!!busy} onClick={() => controls.current.retry()}>重新读取状态</Button>
    </div>
    <dl className="flex flex-wrap gap-x-6 gap-y-2 text-sm">
      <div><dt className="text-xs text-slate-500">状态</dt><dd>{loading ? '正在读取…' : watch ? labels[watch.state] : '未启动'}</dd></div>
      <div><dt className="text-xs text-slate-500">已收到变化</dt><dd>{watch?.event_count ?? 0}</dd></div>
      <div><dt className="text-xs text-slate-500">重连次数</dt><dd>{watch?.reconnects ?? 0}</dd></div>
      <div><dt className="text-xs text-slate-500">实际协议</dt><dd className="break-all">{watch?.protocol || '尚未协商'}</dd></div>
    </dl>
    {watch && (honored ? <div className="space-y-1 text-xs text-slate-500">
      <p>{`已确认目录通知：${confirmedDirectories.map(notice => notice.label).join('、') || '无'}`}</p>
      <p>{`已确认资源订阅：${confirmedUris.length} / ${watch.resource_uris.length}`}</p>
      {confirmedUris.length > 0 && <ul aria-label="已确认资源订阅" className="space-y-1">{confirmedUris.map(uri => <li key={uri} className="break-all">{uri}</li>)}</ul>}
      {unconfirmed.length > 0 && <p role="status" className="text-amber-700 dark:text-amber-300">{`请求未完全兑现：${unconfirmed.join('、')}未获确认。`}</p>}
    </div> : <p className="text-xs text-slate-500">监听范围尚未确认。</p>)}
    {legacy && <p className="text-xs text-slate-500">历史协议每 10 秒检查连接、每 30 秒核对摘要；周期核对只能发现持续变化，不能保证瞬态变化零丢失。</p>}
    <p className="text-xs text-slate-500">订阅测试最多运行 15 分钟，离开此页后仍会继续，到期自动结束。每人最多 2 个连接，全站最多 16 个。</p>
    {watch?.catalog_stale && <p role="status" className="text-sm text-amber-700 dark:text-amber-300">目录已变化，请同步工具目录并重新审核工具权限。</p>}
    {watch?.state === 'failed' && <p className="text-sm text-amber-700 dark:text-amber-300">上次订阅测试失败。工具调用使用独立连接，能否调用请以实际调用结果为准。</p>}
    {choices.length > 0 && <fieldset disabled={loading || !!busy || running || denied} className="space-y-2">
      <legend className="text-sm">同时监听资源变化（可选）</legend>
      <div className="max-h-40 space-y-2 overflow-y-auto">{choices.map(resource => {
        const snapshot = selected.includes(resource.uri) ? snapshots.get(resource.uri) : undefined
        const updated = snapshot && Number.isFinite(snapshot.updated_at) ? new Date(snapshot.updated_at * 1000) : null
        return <label key={resource.uri} className="flex items-start gap-2 text-sm">
        <input type="checkbox" className="mt-1 shrink-0" checked={selected.includes(resource.uri)} onChange={event => {
          const values = selectedUris.current.filter(uri => knownUris.current.has(uri) && uri !== resource.uri)
          if (event.target.checked) values.push(resource.uri)
          if (values.length > resourceLimit) { setSelectionError(resourceLimitError); return }
          touched.current = true
          selectUris(values); setSelectionError('')
        }} />
        <span className="min-w-0 break-all">{resource.name || resource.uri}{resource.name && <span className="block text-xs text-slate-500">{resource.uri}</span>}
          {snapshot && <span className="block text-xs text-slate-500">摘要 {snapshot.digest.slice(0, 12)}{updated && <span> · 更新于 <time dateTime={updated.toISOString()}>{updated.toLocaleString()}</time></span>}</span>}
        </span>
      </label>})}</div>
      <p className="text-xs text-slate-500">启动及变化时读取所选资源，仅保留摘要。</p>
      <p className="text-xs text-slate-500">{`最多选择 ${resourceLimit} 个资源 URI，已选 ${selected.filter(uri => knownUris.current.has(uri)).length} 个。`}</p>
    </fieldset>}
    {selectionError && <p role="alert" className="text-sm text-rose-700 dark:text-rose-300">{selectionError}</p>}
    {(actionError || error) && <p role="alert" className="text-sm text-rose-700 dark:text-rose-300">{actionError || error}</p>}
    <div className="flex flex-wrap gap-2">
      <Button type="button" size="sm" disabled={loading || !!busy || running || denied || !enabled} onClick={() => controls.current.start(selectedUris.current)}>{busy === 'start' ? '正在启动…' : '启动监听'}</Button>
      <Button type="button" size="sm" variant="outline" disabled={loading || !!busy || !running || denied} onClick={() => { if (watch) controls.current.stop(watch.id) }}>{busy === 'stop' ? '正在停止…' : '停止监听'}</Button>
    </div>
  </section>
}
