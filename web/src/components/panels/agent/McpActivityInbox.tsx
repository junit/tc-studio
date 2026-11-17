import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { getAccessToken } from '@/lib/auth'

export type McpActivity = {
  id: string; asset_id: string; asset_name: string; kind: 'tool' | 'resource' | 'prompt'; name: string
  bot_id: string; run_id: string; state: 'running' | 'succeeded' | 'failed' | 'cancelled'
  progress: number | null; total: number | null; created_at: number; updated_at: number; error_code: string | null
}
type Props = { botId: string; assetId?: string; runId: string }
const kinds = { tool: '工具', resource: '资源', prompt: '提示' }

export function McpActivityInbox({ botId, assetId, runId }: Props) {
  const identity = getAccessToken()
  const [activities, setActivities] = useState<McpActivity[]>([])
  const [busy, setBusy] = useState<string[]>([])
  const [error, setError] = useState('')
  const [actionError, setActionError] = useState('')
  const epoch = useRef(0)
  const controls = useRef({ retry: () => {}, cancel: (_id: string) => {} })

  useEffect(() => {
    const generation = ++epoch.current
    let alive = true, authorized = true, readEpoch = 0
    let timer: ReturnType<typeof setTimeout> | undefined, pollController: AbortController | undefined
    const mutations = new Map<string, AbortController>(), settled = new Map<string, McpActivity>()
    const cancelling = new Set<string>()
    let latest: McpActivity[] = [], failedCancel: string | null = null
    const current = () => alive && generation === epoch.current && identity === getAccessToken()
    const matches = (item: McpActivity) => item.bot_id === botId && (!assetId || item.asset_id === assetId) && (!runId || item.run_id === runId)
    const headers = identity ? { Authorization: `Bearer ${identity}` } : {}
    const url = `/api/extensions/activities?bot_id=${encodeURIComponent(botId)}`
      + (assetId ? `&asset_id=${encodeURIComponent(assetId)}` : '') + (runId ? `&run_id=${encodeURIComponent(runId)}` : '')
    setActivities([]); setBusy([]); setError(''); setActionError('')

    function deny() {
      authorized = false; clearTimeout(timer); latest = []; failedCancel = null
      setActivities([]); setActionError(''); setError('当前身份无法读取活动，请核对权限后重试')
    }
    function apply(items: McpActivity[]) {
      latest = items.filter(matches).slice(0, 20).map(item => settled.get(item.id) || item)
      for (const item of latest) if (item.state !== 'running') { settled.set(item.id, item); cancelling.delete(item.id) }
      while (settled.size > 100) settled.delete(settled.keys().next().value!)
      // A refused cancel is moot once that activity is no longer running.
      if (failedCancel && !latest.some(item => item.id === failedCancel && item.state === 'running')) { failedCancel = null; setActionError('') }
      setActivities(latest)
      setBusy([...new Set([...mutations.keys(), ...cancelling])])
    }
    function schedule() {
      clearTimeout(timer)
      if (current() && authorized) timer = setTimeout(() => void poll(), 1500)
    }
    async function poll() {
      if (!current() || !authorized || !botId || !runId) return
      clearTimeout(timer); pollController?.abort()
      const controller = new AbortController(), at = ++readEpoch
      pollController = controller
      let timedOut = false
      const deadline = setTimeout(() => { timedOut = true; controller.abort() }, 10000)
      const clearDeadline = () => clearTimeout(deadline)
      controller.signal.addEventListener('abort', clearDeadline, { once: true })
      try {
        const response = await fetch(url, { headers, signal: controller.signal, cache: 'no-store' })
        if (!current() || at !== readEpoch || controller.signal.aborted) return
        if (response.status === 401 || response.status === 403) { deny(); return }
        if (!response.ok) throw new Error('poll_failed')
        const data: { activities: McpActivity[] } = await response.json()
        if (current() && authorized && at === readEpoch && !controller.signal.aborted) { apply(data.activities); setError('') }
      } catch {
        if (current() && at === readEpoch && (!controller.signal.aborted || timedOut)) setError(timedOut ? '活动同步超时，将自动重试' : '活动暂时无法同步，请重试')
      } finally {
        clearDeadline()
        controller.signal.removeEventListener('abort', clearDeadline)
        if (current() && at === readEpoch) schedule()
      }
    }
    async function cancel(id: string) {
      if (!current() || !authorized || mutations.has(id) || cancelling.has(id) || !latest.some(item => item.id === id && item.state === 'running')) return
      const controller = new AbortController()
      mutations.set(id, controller)
      ++readEpoch; pollController?.abort(); schedule()
      setBusy([...new Set([...mutations.keys(), ...cancelling])]); setError(''); setActionError(''); failedCancel = null
      try {
        const response = await fetch(`/api/extensions/activities/${encodeURIComponent(id)}/cancel`, {
          method: 'POST', headers, signal: controller.signal,
        })
        if (!current()) return
        if (response.status === 401 || response.status === 403) { deny(); return }
        if (!response.ok) throw new Error('cancel_failed')
        const data: { activity: McpActivity } = await response.json()
        if (!current() || !authorized) return
        if (data.activity.id !== id || !matches(data.activity)) throw new Error('activity_mismatch')
        if (data.activity.state === 'running') cancelling.add(id)
        else settled.set(id, data.activity)
        apply(latest.map(item => item.id === id ? data.activity : item))
      } catch {
        if (current() && !controller.signal.aborted) { failedCancel = id; setActionError('取消活动失败，请核对状态后重试') }
      } finally {
        if (current()) {
          mutations.delete(id); setBusy([...new Set([...mutations.keys(), ...cancelling])])
          if (authorized) void poll()
        }
      }
    }
    controls.current = {
      retry: () => { if (current()) { authorized = true; failedCancel = null; setActionError(''); void poll() } }, cancel: id => { void cancel(id) },
    }
    if (botId && runId) void poll()
    return () => {
      alive = false; readEpoch++; clearTimeout(timer); pollController?.abort()
      mutations.forEach(controller => controller.abort())
      controls.current = { retry: () => {}, cancel: () => {} }
    }
  }, [botId, assetId, runId, identity])

  const running = activities.filter(item => item.state === 'running')
  if (!botId || !runId || !running.length && !error && !actionError) return null
  return <section aria-label="当前外部工具调用" className="space-y-2 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <p className="text-slate-600 dark:text-slate-400">正在使用外部工具</p>
      {(error || actionError) && <Button type="button" size="sm" variant="outline" onClick={() => controls.current.retry()}>重试同步</Button>}
    </div>
    {(actionError || error) && <p role="alert" className="text-sm text-amber-700 dark:text-amber-300">{actionError || error}</p>}
    <ul className="divide-y divide-slate-200 dark:divide-slate-800">{running.map(item => {
      const progress = typeof item.progress === 'number' && Number.isFinite(item.progress) && item.progress >= 0 ? item.progress : null
      const total = typeof item.total === 'number' && Number.isFinite(item.total) && item.total >= 0 ? item.total : null
      return <li key={item.id} className="flex flex-wrap items-center justify-between gap-3 py-2 text-sm">
        <div className="min-w-0 flex-1 space-y-1">
          <p className="break-all">{item.asset_name} · {kinds[item.kind]} {item.name}</p>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500">
            <span>进行中</span>
            {progress !== null && <span>{`${progress}${total !== null ? ` / ${total}` : ''}`}</span>}
          </div>
          {item.state === 'running' && progress !== null && total !== null && total > 0
            && <progress className="block h-1.5 w-full max-w-xs" aria-label={`${item.name}进度`} max={total} value={Math.min(progress, total)} />}
        </div>
        {item.state === 'running' && <Button type="button" size="sm" variant="outline" disabled={busy.includes(item.id)} aria-label={`取消 ${item.name}`} onClick={() => controls.current.cancel(item.id)}>{busy.includes(item.id) ? '正在取消…' : '取消'}</Button>}
      </li>
    })}</ul>
  </section>
}
