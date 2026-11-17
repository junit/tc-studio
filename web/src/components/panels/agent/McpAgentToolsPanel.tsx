import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import type { McpTool } from './McpToolList'

type Selection = { generation: number; asset_version: number; mode: 'connection' | 'selected'; tools: Record<string, string>; available: Record<string, string>; effective: string[] }
type Props = { botId: string; assetId: string; version: number; tools: McpTool[]; disabled: boolean;
  request: (url: string, options?: RequestInit) => Promise<any>; run: (label: string, action: () => Promise<unknown>) => Promise<void>; onDraftChange: (value: boolean) => void }

export function McpAgentToolsPanel(props: Props) {
  const callbacks = useRef(props); callbacks.current = props
  const alive = useRef(true)
  const [saved, setSaved] = useState<Selection | null>(null), [mode, setMode] = useState<'connection' | 'selected'>('connection')
  const [chosen, setChosen] = useState<Record<string, string>>({}), [error, setError] = useState(''), [retry, setRetry] = useState(0)
  const [query, setQuery] = useState(''), [page, setPage] = useState(1)
  const path = `/bots/${encodeURIComponent(props.botId)}/mcp/${props.assetId}/tools`
  const dirty = !!saved && (mode !== saved.mode || JSON.stringify(chosen) !== JSON.stringify(saved.tools))
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  useEffect(() => {
    let active = true
    setSaved(null); setError('')
    void callbacks.current.request(path, { cache: 'no-store' }).then((value: Selection) => {
      if (active) { setSaved(value); setMode(value.mode); setChosen(value.tools) }
    }).catch(cause => { if (active) setError(cause instanceof Error ? cause.message : '读取智能体工具范围失败') })
    return () => { active = false }
  }, [path, props.version, retry])
  useEffect(() => { callbacks.current.onDraftChange(dirty) }, [dirty])
  const available = props.tools.filter(tool => tool.policy?.enabled && !tool.needs_review && tool.schema_digest === tool.policy.schema_digest)
  const filtered = available.filter(tool => [tool.name, tool.title].some(value => value?.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())))
  const currentPage = Math.min(page, Math.max(1, Math.ceil(filtered.length / 20)))
  return <section aria-label="当前智能体工具范围" className="space-y-3 border-t border-slate-200 pt-4 dark:border-slate-800">
    <h4 className="text-sm font-medium">当前智能体工具范围</h4>
    <p className="text-xs leading-5 text-slate-500 dark:text-slate-400">上方选择保存此连接的许可，供关联它的智能体共用。这里可以为当前智能体进一步缩小范围，其他智能体不受影响；调用确认规则沿用连接设置。</p>
    {error && <div className="space-y-2"><p role="alert" className="text-sm text-rose-600 dark:text-rose-400">{error}</p><Button size="sm" variant="outline" onClick={() => setRetry(value => value + 1)}>重试读取工具范围</Button></div>}
    {!saved && !error && <p role="status" className="text-xs text-slate-500 dark:text-slate-400">读取工具范围中…</p>}
    {saved && <>
      <label className="flex items-center gap-2 text-sm"><input type="radio" name={`agent-tools-${props.assetId}`} aria-label="使用连接已许可的工具" checked={mode === 'connection'} disabled={props.disabled} onChange={() => { setMode('connection'); setChosen({}) }} />使用连接已许可的工具</label>
      <label className="flex items-center gap-2 text-sm"><input type="radio" name={`agent-tools-${props.assetId}`} aria-label="只使用为当前智能体选择的工具" checked={mode === 'selected'} disabled={props.disabled} onChange={() => { setMode('selected'); setChosen(Object.fromEntries(available.filter(tool => saved.effective.includes(tool.name)).map(tool => [tool.name, tool.schema_digest!]))) }} />只使用以下工具</label>
      {mode === 'selected' && <div className="space-y-2 pl-6">
        <p className="text-xs text-slate-500 dark:text-slate-400">可以全部取消；之后新增或变更的工具不会自动加入此范围。</p>
        {available.length > 20 && <input type="search" aria-label="搜索智能体可选工具" className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm dark:border-slate-700 dark:bg-slate-950" value={query} onChange={event => { setQuery(event.target.value); setPage(1) }} />}
        {filtered.slice((currentPage - 1) * 20, currentPage * 20).map(tool => <label key={tool.name} className="flex min-h-8 items-start gap-2 break-all text-sm"><input type="checkbox" className="mt-1" aria-label={`当前智能体使用 ${tool.name}`} disabled={props.disabled} checked={chosen[tool.name] === tool.schema_digest} onChange={event => setChosen(previous => { const value = { ...previous }; if (event.target.checked) value[tool.name] = tool.schema_digest!; else delete value[tool.name]; return value })} />{tool.title || tool.name}</label>)}
        {filtered.length > 20 && <div className="flex items-center justify-end gap-2"><Button size="sm" variant="outline" disabled={currentPage === 1} onClick={() => setPage(currentPage - 1)}>上一页范围</Button><span className="text-xs">{currentPage} / {Math.ceil(filtered.length / 20)}</span><Button size="sm" variant="outline" disabled={currentPage * 20 >= filtered.length} onClick={() => setPage(currentPage + 1)}>下一页范围</Button></div>}
        {!available.length && <p className="text-xs text-slate-500 dark:text-slate-400">此连接尚无已审核许可的工具，请先保存连接工具选择。</p>}
      </div>}
      <div className="flex justify-end"><Button size="sm" variant="outline" disabled={props.disabled || !dirty} onClick={() => void props.run('保存智能体工具范围', async () => {
        const tools = mode === 'connection' ? {} : Object.fromEntries(available.filter(tool => chosen[tool.name] === tool.schema_digest).map(tool => [tool.name, tool.schema_digest!]))
        const value = await callbacks.current.request(path, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ expected_generation: saved.generation, expected_version: props.version, mode, tools }) })
        if (alive.current) { setSaved(value); setMode(value.mode); setChosen(value.tools); callbacks.current.onDraftChange(false) }
      })}>保存当前智能体工具范围</Button></div>
    </>}
  </section>
}
