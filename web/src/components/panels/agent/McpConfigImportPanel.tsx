import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { McpBuildStatus, type PackageInstallation } from './McpPackageInstallPanel'

type Entry = { name: string; supported: boolean; reason?: string; kind?: 'package' | 'remote'; package?: { registry_type: string; identifier: string; version: string; entrypoint: string; arguments: string[] }; config?: { url: string }; credential_names?: string[]; unresolved?: string[] }
type Result = { installation?: PackageInstallation; asset_id?: string; credentials_pending?: boolean; unresolved?: string[] }
type Props = { initialText: string; request: (url: string, options?: RequestInit) => Promise<any>;
  run: (label: string, action: () => Promise<unknown>) => Promise<void>; onDraftChange: (value: boolean) => void;
  onAdded: () => Promise<void>; onManage: (id: string) => void }
const json = (value: unknown): RequestInit => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) })

export function McpConfigImportPanel(props: Props) {
  const callbacks = useRef(props); callbacks.current = props
  const alive = useRef(true)
  const [text, setText] = useState(props.initialText), [entries, setEntries] = useState<Entry[]>([])
  const [definitions, setDefinitions] = useState<Record<string, unknown>>({}), [results, setResults] = useState<Record<string, Result>>({})
  const [reviewed, setReviewed] = useState('')
  const dirty = !!text.trim() && (!entries.length || entries.some(entry => !entry.supported || !results[entry.name]))
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  useEffect(() => { callbacks.current.onDraftChange(dirty) }, [dirty])
  return <details open={!!props.initialText || undefined} className="space-y-3" aria-label="导入 MCP 配置">
    <summary className="w-fit cursor-pointer text-sm font-medium">导入 MCP 配置</summary>
    <p className="text-xs leading-5 text-slate-500 dark:text-slate-400">支持远程连接、常见 npx / uvx 配置及多个 mcpServers 条目。先预览转换结果，再逐项添加；不会自动关联智能体或许可工具。</p>
    <label className="block space-y-1 text-sm">配置 JSON<textarea aria-label="待导入 MCP 配置 JSON" rows={8} autoComplete="off" spellCheck={false} className="w-full rounded-md border border-slate-300 bg-white px-3 py-2 font-mono text-xs dark:border-slate-700 dark:bg-slate-950" value={text} onChange={event => { setText(event.target.value); setEntries([]); setResults({}); setReviewed('') }} /></label>
    <div className="flex justify-end"><Button size="sm" variant="outline" disabled={!text.trim()} onClick={() => void props.run('预览 MCP 配置', async () => {
      if (new TextEncoder().encode(text).length > 128 * 1024) throw new Error('连接配置不能超过 128 KiB')
      let document: any
      try { document = JSON.parse(text) } catch { throw new Error('连接配置不是有效的 JSON，请检查引号、逗号和括号') }
      const value = await callbacks.current.request('/mcp/import/preview', json({ document }))
      if (alive.current) { setEntries(value.entries); setDefinitions(document.mcpServers || document.servers || { [document.name || '导入的 MCP']: document.config || Object.fromEntries(Object.entries(document).filter(([name]) => name !== 'name')) }); setResults({}); setReviewed(text) }
    })}>预览配置</Button></div>
    {entries.length > 0 && <ul className="divide-y divide-slate-200 dark:divide-slate-800">{entries.map(entry => <li key={entry.name} className="space-y-2 py-3">
      <p className="break-all text-sm font-medium">{entry.name}</p>
      {!entry.supported ? <p className="break-words text-xs text-amber-700 dark:text-amber-400">{entry.reason}。原配置保留在上方，可修改后重新预览。</p> : <>
        <p className="break-all text-xs text-slate-500 dark:text-slate-400">{entry.kind === 'package' ? `${entry.package?.registry_type} · ${entry.package?.identifier} · ${entry.package?.version}` : entry.config?.url}</p>
        {entry.package && <p className="break-all text-xs text-slate-500 dark:text-slate-400">入口：{entry.package.entrypoint || '自动识别'}；启动参数：{JSON.stringify(entry.package.arguments)}</p>}
        {!!entry.credential_names?.length && <p className="break-all text-xs text-slate-500 dark:text-slate-400">凭据名称：{entry.credential_names.join('、')}。字面值加密保存，不会交给构建进程。</p>}
        {!!entry.unresolved?.length && <p className="break-all text-xs text-amber-700 dark:text-amber-400">需在个人连接填写：{entry.unresolved.join('、')}。不会读取服务器的同名环境变量。</p>}
        {results[entry.name]?.credentials_pending && <p role="status" className="text-xs text-amber-700 dark:text-amber-400">连接已添加，凭据保存未完成。请打开连接填写后再使用。</p>}
        {results[entry.name]?.installation ? <McpBuildStatus item={results[entry.name].installation!} onUpdate={value => { if (alive.current) setResults(previous => ({ ...previous, [entry.name]: { ...previous[entry.name], installation: value } })) }} onInstalled={() => callbacks.current.onAdded()} onManage={id => callbacks.current.onManage(id)} />
          : results[entry.name]?.asset_id ? <div className="flex justify-end"><Button size="sm" variant="outline" aria-label={`管理 ${entry.name}`} onClick={() => callbacks.current.onManage(results[entry.name].asset_id!)}>管理 {entry.name}</Button></div>
            : <div className="flex justify-end"><Button size="sm" variant="outline" aria-label={`导入 ${entry.name}`} disabled={reviewed !== text} onClick={() => void props.run(`导入 ${entry.name}`, async () => {
              const value = await callbacks.current.request('/mcp/import', json({ name: entry.name, definition: definitions[entry.name] }))
              if (alive.current) { setResults(previous => ({ ...previous, [entry.name]: value })); await callbacks.current.onAdded() }
            })}>导入 {entry.name}</Button></div>}
      </>}
    </li>)}</ul>}
  </details>
}
