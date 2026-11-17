import { useEffect, useRef, useState } from 'react'
import { getAccessToken } from '@/lib/auth'

type Capacity = {
  asset_id: string; asset_version: number
  state: 'ready' | 'open' | 'backoff' | 'probing' | 'recovery_ready' | 'rate_limited'
  active: number; waiting: number; personal_active: number; personal_waiting: number; retry_after: number
  limits: { max_concurrency: number; queue_capacity: number; personal_active: number; personal_waiting: number }
}
const labels: Record<Capacity['state'], string> = {
  ready: '可接受请求', open: '连续失败，已暂停新请求', backoff: '退避等待中', probing: '正在确认服务恢复',
  recovery_ready: '等待下一次请求确认恢复', rate_limited: '已达到启动频率上限',
}

/** Reads saved facts only; polling never replaces or saves the connection draft. */
export function McpCapacityPanel({ assetId, version, enabled }: { assetId: string; version: number; enabled: boolean }) {
  const identity = getAccessToken()
  const epoch = useRef(0)
  const retry = useRef(() => {})
  const [value, setValue] = useState<Capacity | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    const generation = ++epoch.current
    let alive = true, authorized = true, reading = false
    let timer: ReturnType<typeof setTimeout> | undefined
    let requestDeadline: ReturnType<typeof setTimeout> | undefined
    let controller: AbortController | undefined
    const current = () => alive && epoch.current === generation && identity === getAccessToken()
    setValue(null); setError(''); setLoading(enabled)
    async function poll() {
      if (!current() || !enabled || reading) return
      reading = true
      clearTimeout(timer)
      controller = new AbortController()
      const active = controller
      const deadline = setTimeout(() => active.abort(), 10000)
      requestDeadline = deadline
      try {
        const response = await fetch(`/api/extensions/mcp/${encodeURIComponent(assetId)}/capacity`, {
          headers: identity ? { Authorization: `Bearer ${identity}` } : {}, signal: active.signal, cache: 'no-store',
        })
        if (!current()) return
        if ([401, 403, 404].includes(response.status)) {
          authorized = false
          setValue(null); setError('当前身份无法读取此连接的运行状态')
          return
        }
        if (!response.ok) throw new Error('capacity_unavailable')
        const data: Capacity = await response.json()
        if (!current()) return
        if (data.asset_id !== assetId || data.asset_version !== version || !Object.prototype.hasOwnProperty.call(labels, data.state)) throw new Error('capacity_changed')
        setValue(data); setError('')
      } catch {
        if (current()) { setValue(null); setError('调用容量暂时无法读取，请重试；如已修改连接，请重新选择该连接') }
      } finally {
        clearTimeout(deadline); reading = false
        if (current()) {
          setLoading(false)
          if (authorized && enabled) timer = setTimeout(() => void poll(), 2000)
        }
      }
    }
    retry.current = () => { authorized = true; void poll() }
    if (enabled) void poll()
    return () => { alive = false; clearTimeout(timer); clearTimeout(requestDeadline); controller?.abort() }
  }, [assetId, version, enabled, identity])

  return <section aria-label="工具调用容量" className="space-y-2 border-t border-slate-200 pt-4 dark:border-slate-800">
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm">
      <h4 className="font-medium">工具调用容量</h4>
      <span role="status">{!enabled ? '连接已停用' : loading ? '读取中' : value ? labels[value.state] : '状态不可用'}</span>
      {enabled && <button type="button" className="extension-action text-blue-600 disabled:opacity-40" disabled={loading} onClick={() => retry.current()}>刷新容量</button>}
    </div>
    {error && <p role="alert" className="text-sm text-rose-600">{error}</p>}
    {value && <>
      <dl className="grid gap-x-6 gap-y-1 text-sm sm:grid-cols-2">
        <div className="flex justify-between gap-2"><dt>此连接执行中的调用</dt><dd>{value.active} / {value.limits.max_concurrency}</dd></div>
        <div className="flex justify-between gap-2"><dt>此连接排队中的调用</dt><dd>{value.waiting} / {value.limits.queue_capacity}</dd></div>
        <div className="flex justify-between gap-2"><dt>本人所有连接执行中的调用</dt><dd>{value.personal_active} / {value.limits.personal_active}</dd></div>
        <div className="flex justify-between gap-2"><dt>本人所有连接排队中的调用</dt><dd>{value.personal_waiting} / {value.limits.personal_waiting}</dd></div>
      </dl>
      <p className="text-xs text-slate-500 dark:text-slate-400">数值表示当前调用数量 / 上限；不是服务进程数量，也不代表上游服务健康检查。</p>
      {value.retry_after > 0 && <p className="text-xs text-slate-500">约 {value.retry_after} 秒后可再次尝试。工具调用不会自动重发。</p>}
    </>}
  </section>
}
