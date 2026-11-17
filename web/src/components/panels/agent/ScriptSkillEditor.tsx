import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Button } from '@/components/ui/button'
import { CodeEditor } from '@/components/common/CodeEditor'
import { getAccessToken } from '@/lib/auth'
import type { ScriptSkillItem } from './drawer/types'

const field = 'block w-full rounded-md border border-slate-300 bg-transparent px-3 py-2 text-sm dark:border-slate-700'

export function ScriptSkillEditor({ botId, skill, onSaved, onClose }: { botId: string; skill?: ScriptSkillItem | null; onSaved: () => void | Promise<void>; onClose: () => void }) {
  const [name, setName] = useState(skill?.name || '')
  const [description, setDescription] = useState(skill?.description || '')
  const [code, setCode] = useState(skill?.code || 'def execute(**kwargs):\n    return kwargs\n')
  const [format, setFormat] = useState<ScriptSkillItem['schema_format']>(skill?.schema_format || 'description-map')
  const [schema, setSchema] = useState(JSON.stringify(skill?.input_schema || {}, null, 2))
  const [revision, setRevision] = useState(skill?.revision || 0)
  const [loading, setLoading] = useState(Boolean(skill))
  const [ready, setReady] = useState(!skill)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const identity = useRef(getAccessToken())
  const alive = useRef(true)
  const saving = useRef(false)
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null
    dialog.current?.showModal()
    return () => { dialog.current?.close(); if (previous?.isConnected) previous.focus() }
  }, [])
  useEffect(() => {
    alive.current = true
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 15000)
    if (skill) void fetch(`/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(skill.name)}`, { signal: controller.signal }).then(async response => {
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法读取脚本技能')
      if (alive.current && identity.current === getAccessToken()) {
        const current = value.skill as ScriptSkillItem
        setReady(true); setCode(current.code); setDescription(current.description); setRevision(current.revision)
        setFormat(current.schema_format); setSchema(JSON.stringify(current.input_schema || {}, null, 2))
      }
    }).catch(cause => { if (alive.current) setError(cause.message || '读取失败，请重新打开') })
      .finally(() => { clearTimeout(timer); if (alive.current) setLoading(false) })
    return () => { alive.current = false; controller.abort(); clearTimeout(timer) }
  }, [botId, skill?.name])
  async function save() {
    if (saving.current || !ready || loading || identity.current !== getAccessToken()) return
    let contract: unknown
    try { contract = JSON.parse(schema); if (!contract || typeof contract !== 'object' || Array.isArray(contract)) throw new Error() }
    catch { setError('入参契约必须是 JSON 对象'); return }
    if (!/^[A-Za-z0-9_]{1,128}$/.test(name) || !code.trim()) { setError('请填写合法英文标识及 Python 代码'); return }
    saving.current = true; setBusy(true); setError('')
    try {
      const response = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/script-skills`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name, description, python_code: code, schema_format: format, input_schema: contract, expected_revision: revision }) })
      const value = await response.json()
      if (!response.ok) throw new Error(response.status === 409 ? '已有其他修改，请关闭并重新打开后合并；当前草稿仍保留在编辑器中。' : typeof value.detail === 'string' ? value.detail : '保存失败')
      if (alive.current && identity.current === getAccessToken()) await onSaved()
    } catch (cause) { if (alive.current && identity.current === getAccessToken()) setError(cause instanceof Error ? cause.message : '保存失败') }
    finally { saving.current = false; if (alive.current) setBusy(false) }
  }
  return createPortal(<dialog ref={dialog} aria-label={skill ? '编辑脚本技能' : '新建脚本技能'}
    onCancel={event => { event.preventDefault(); if (!busy) onClose() }}
    className="m-auto max-h-[92vh] w-[min(48rem,calc(100vw-2rem))] space-y-4 overflow-auto rounded-lg border border-slate-200 bg-white p-5 text-slate-900 backdrop:bg-slate-950/60 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100">
    <h3 className="font-semibold">{skill ? `编辑脚本技能 · 版本 ${revision}` : '新建脚本技能'}</h3>
    <p className="text-xs text-slate-500">脚本保存到当前智能体的个人空间。参数说明用于模型理解；JSON Schema 会在执行前校验参数。</p>
    <label className="block space-y-1 text-sm">脚本英文标识<input className={field} value={name} disabled={Boolean(skill) || busy || loading} onChange={event => setName(event.target.value)} /></label>
    <label className="block space-y-1 text-sm">功能描述<input className={field} value={description} disabled={busy || loading} onChange={event => setDescription(event.target.value)} /></label>
    <label className="block space-y-1 text-sm">入参契约格式<select className={field} value={format} disabled={busy || loading} onChange={event => setFormat(event.target.value as ScriptSkillItem['schema_format'])}><option value="description-map">参数说明字典</option><option value="json-schema-2020-12">JSON Schema 2020-12</option></select></label>
    <CodeEditor filename="input_schema.json" label="入参契约 JSON" value={schema} onChange={setSchema} readOnly={busy || loading} height="10rem" />
    <CodeEditor filename={`${name || 'script'}.py`} label="Python 脚本" value={code} onChange={setCode} readOnly={busy || loading} height="20rem" />
    {loading && <p role="status">正在读取当前版本…</p>}{error && <p role="alert" className="text-sm text-rose-600">{error}</p>}
    <div className="flex justify-end gap-2"><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button disabled={busy || !ready || loading || Boolean(skill && !revision)} onClick={() => void save()}>{busy ? '保存中…' : '保存脚本技能'}</Button></div>
  </dialog>, document.body)
}

export function ScriptSkillDirectTest({ botId, name, revision }: { botId: string; name: string; revision: number }) {
  const [argumentsText, setArgumentsText] = useState('{}')
  const [result, setResult] = useState<unknown>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const identity = useRef(getAccessToken())
  const alive = useRef(true)
  const executing = useRef(false)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  async function run() {
    if (executing.current || identity.current !== getAccessToken()) return
    let kwargs: unknown
    try { kwargs = JSON.parse(argumentsText); if (!kwargs || typeof kwargs !== 'object' || Array.isArray(kwargs)) throw new Error() }
    catch { setError('调试参数必须是 JSON 对象'); return }
    executing.current = true; setBusy(true); setError(''); setResult(null)
    try {
      const response = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(name)}/run`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kwargs, expected_revision: revision }) })
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '直接调试失败')
      if (alive.current && identity.current === getAccessToken()) setResult(value)
    } catch (cause) { if (alive.current && identity.current === getAccessToken()) setError(cause instanceof Error ? cause.message : '调试失败') }
    finally { executing.current = false; if (alive.current) setBusy(false) }
  }
  return <details className="space-y-3 border-t pt-3"><summary className="cursor-pointer text-sm">直接参数调试</summary>
    <p className="text-xs text-slate-500">使用真实平台能力直接执行当前版本，可能产生业务副作用；需要交互审批的调用会拒绝。聊天运行由智能体组织任务。</p>
    <CodeEditor filename="arguments.json" label="直接调试参数 JSON" value={argumentsText} onChange={setArgumentsText} readOnly={busy} height="8rem" />
    <Button size="sm" disabled={busy} onClick={() => void run()}>{busy ? '执行中…' : '执行参数调试'}</Button>
    {error && <p role="alert" className="text-sm text-rose-600">{error}</p>}{result !== null && <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(result, null, 2)}</pre>}
  </details>
}
