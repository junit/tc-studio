import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Button } from '@/components/ui/button'
import { CodeEditor } from '@/components/common/CodeEditor'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { ScriptSkillDirectTest } from './ScriptSkillEditor'
import { getAccessToken } from '@/lib/auth'

const editor = 'w-full rounded-md border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'
const initialCases = '[\n  {\n    "name": "基本用例",\n    "arguments": {},\n    "expected": null\n  }\n]'
const caseErrors: Record<string, string> = { invalid_arguments: '参数不满足契约', runtime_error: '脚本执行出错', result_mismatch: '结果不符预期', timeout: '执行超时', cancelled: '已取消', unsupported_result: '返回值无法表示为有限 JSON', invalid_code: '脚本预检失败' }
type RecordItem = { id: string; state: string; created_at: number; can_cancel: boolean; matches_target?: boolean; matches_runtime?: boolean; confirmation_digest?: string | null; runtime?: { label?: string; profile?: string; profile_fingerprint?: string; case_timeout_seconds?: number; total_timeout_seconds?: number }; target: { script?: string; revision?: number; version_id?: string; digest?: string }; result: { status: string; cases: { name: string; status: string; error_code?: string; artifacts?: { count: number; bytes: number } }[] } | null }
type RuntimeCatalog = { container_enabled: boolean; profiles: { id: string; label: string; suffixes: string[] }[] }
type Props = { root: string; target: { version_id?: string; revision?: number }; scripts?: string[]; runtimes?: RuntimeCatalog | null }
type ScriptSkillReviewProps = {
  botId: string
  name: string
  sourceRevision?: number
  source?: ReactNode
  actions?: ReactNode
  onChanged?: () => void
}

export function ScriptSkillReview({ botId, name, sourceRevision, source, actions, onChanged }: ScriptSkillReviewProps) {
  const root = `/script-skills/bots/${encodeURIComponent(botId)}/${encodeURIComponent(name)}`
  const [versions, setVersions] = useState<{ revision: number }[]>([])
  const [revision, setRevision] = useState(0)
  const [historicalSource, setHistoricalSource] = useState<{ code: string; revision: number; input_schema?: unknown } | null>(null)
  const [sourceError, setSourceError] = useState('')
  const [confirmAction, setConfirmAction] = useState<'rollback' | 'archive' | null>(null)
  const [mutating, setMutating] = useState(false)
  const sourceEpoch = useRef(0)
  const [comparison, setComparison] = useState<any>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [versionReadAttempt, setVersionReadAttempt] = useState(0)
  const requestEpoch = useRef(0)
  const identity = useRef(getAccessToken())
  const controllers = useRef(new Set<AbortController>())
  useEffect(() => {
    const at = ++requestEpoch.current
    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 10000)
    controllers.current.add(controller)
    setVersions([])
    setRevision(0)
    setComparison(null)
    setError('')
    setLoading(true)
    void fetch('/api/extensions' + root + '/versions', { signal: controller.signal }).then(async response => {
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法读取技能版本')
      const nextVersions = Array.isArray(value.versions)
        ? value.versions.filter((item: any) => Number.isInteger(item?.revision) && item.revision > 0)
        : []
      if (at === requestEpoch.current && identity.current === getAccessToken()) {
        setVersions(nextVersions)
        setRevision(nextVersions[0]?.revision || 0)
      }
    }).catch(cause => {
      if (at === requestEpoch.current && identity.current === getAccessToken()) {
        setError(controller.signal.aborted
          ? '读取技能版本超时，请重试'
          : cause instanceof Error ? cause.message : '无法读取技能版本')
      }
    }).finally(() => {
      clearTimeout(timeout)
      controllers.current.delete(controller)
      if (at === requestEpoch.current && identity.current === getAccessToken()) setLoading(false)
    })
    return () => {
      requestEpoch.current++
      clearTimeout(timeout)
      controllers.current.forEach(value => value.abort())
    }
  }, [root, versionReadAttempt])
  async function compare() {
    const at = requestEpoch.current
    const selectedIndex = versions.findIndex(value => value.revision === revision)
    const before = versions[selectedIndex + 1]?.revision
    if (!before || identity.current !== getAccessToken()) return
    const controller = new AbortController()
    controllers.current.add(controller)
    const timeout = setTimeout(() => controller.abort(), 10000)
    setLoading(true); setError('')
    try {
      const response = await fetch(`/api/extensions${root}/versions/diff?before=${before}&after=${revision}`, { signal: controller.signal })
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法比较技能版本')
      if (at === requestEpoch.current && identity.current === getAccessToken()) setComparison(value)
    } catch (cause) {
      if (at === requestEpoch.current && identity.current === getAccessToken()) {
        setError(controller.signal.aborted
          ? '比较技能版本超时，请重试'
          : cause instanceof Error ? cause.message : '比较失败')
      }
    } finally {
      clearTimeout(timeout)
      controllers.current.delete(controller)
      if (at === requestEpoch.current && identity.current === getAccessToken()) setLoading(false)
    }
  }
  useEffect(() => {
    const at = ++sourceEpoch.current
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 15000)
    setHistoricalSource(null); setSourceError('')
    if (revision > 0) void fetch(`/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(name)}/versions/${revision}`, { signal: controller.signal }).then(async response => {
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法读取此版本完整源码')
      if (at === sourceEpoch.current && identity.current === getAccessToken()) setHistoricalSource(value.skill)
    }).catch(cause => { if (at === sourceEpoch.current && identity.current === getAccessToken()) setSourceError(cause.message) })
      .finally(() => clearTimeout(timer))
    return () => { sourceEpoch.current++; controller.abort(); clearTimeout(timer) }
  }, [botId, name, revision, versionReadAttempt])
  async function mutate() {
    if (mutating || !confirmAction || identity.current !== getAccessToken()) return
    const at = requestEpoch.current
    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 15000)
    controllers.current.add(controller)
    setMutating(true); setError('')
    try {
      const path = `/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(name)}`
      const response = await fetch(path + (confirmAction === 'rollback' ? '/rollback' : `/versions/${revision}`), confirmAction === 'rollback'
        ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision, expected_revision: versions[0]?.revision }), signal: controller.signal }
        : { method: 'DELETE', signal: controller.signal })
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '版本操作失败')
      if (at === requestEpoch.current && identity.current === getAccessToken()) { setConfirmAction(null); setVersionReadAttempt(value => value + 1); onChanged?.() }
    } catch (cause) { if (at === requestEpoch.current && identity.current === getAccessToken() && !(cause instanceof DOMException && cause.name === 'AbortError')) { setConfirmAction(null); setError(cause instanceof Error ? cause.message : '版本操作失败') } }
    finally {
      clearTimeout(timeout)
      controllers.current.delete(controller)
      if (at === requestEpoch.current) setMutating(false)
    }
  }
  const sourceMatchesRevision = sourceRevision !== undefined && revision === sourceRevision
  const currentSourceReady = revision > 0 && revision === versions[0]?.revision && historicalSource?.revision === revision
  const historical = revision > 0 && revision !== versions[0]?.revision

  return <section className="space-y-3">
    {historicalSource?.revision === revision ? <>
      <CodeEditor filename={`${name}.py`} label={`版本 ${revision} 完整源码`} value={historicalSource.code} readOnly />
      <details className="text-xs"><summary className="cursor-pointer">入参契约</summary><pre className="max-h-48 overflow-auto whitespace-pre-wrap">{JSON.stringify(historicalSource.input_schema || {}, null, 2)}</pre></details>
    </> : sourceMatchesRevision && source}
    {sourceError && <p role="alert" className="text-sm text-rose-600">{sourceError}</p>}
    {versions.length > 0 && <div className="flex flex-wrap items-center gap-3"><label className="text-sm">历史版本 <select aria-label="脚本历史版本" disabled={loading || mutating} className="rounded-md border bg-transparent p-1 text-sm" value={revision} onChange={event => { setRevision(Number(event.target.value)); setComparison(null) }}>{versions.map(value => <option key={value.revision} value={value.revision}>版本 {value.revision}</option>)}</select></label>{versions.some((value, index) => value.revision === revision && versions[index + 1]) && <button type="button" className="extension-action text-xs text-blue-600" disabled={loading} onClick={() => void compare()}>与上一版本比较</button>}</div>}
    {error && <p role="alert" className="text-sm text-rose-600">{error}</p>}
    {comparison && <VersionDiffView value={comparison} />}
    {revision > 0 && <SkillReviewPanel key={`${root}:${revision}`} root={root} target={{ revision }} />}
    {historical && <div className="flex flex-wrap gap-3"><Button size="sm" disabled={mutating || !historicalSource} onClick={() => setConfirmAction('rollback')}>回滚到此版本</Button><Button size="sm" variant="outline" disabled={mutating} onClick={() => setConfirmAction('archive')}>归档此历史版本</Button></div>}
    {currentSourceReady && <ScriptSkillDirectTest key={revision} botId={botId} name={name} revision={revision} />}
    {sourceMatchesRevision && actions}
    {confirmAction && <ConfirmationDialog title={confirmAction === 'rollback' ? `回滚到版本 ${revision}？` : `归档版本 ${revision}？`} description={confirmAction === 'rollback' ? '会复制此历史源码和契约，发布为新的当前版本。已有历史保留。' : '归档后无法再查看或回滚此历史版本。当前版本保留。'} confirmLabel={confirmAction === 'rollback' ? '确认回滚' : '归档版本'} busy={mutating} destructive={confirmAction === 'archive'} onCancel={() => setConfirmAction(null)} onConfirm={() => void mutate()} />}
    {error && versions.length === 0 && <button type="button" className="extension-action text-xs text-blue-600" onClick={() => setVersionReadAttempt(value => value + 1)}>重新读取版本</button>}
  </section>
}

export function VersionDiffView({ value }: { value: any }) {
  const labels: Record<string, string> = { added: '新增', removed: '删除', modified: '修改', unchanged: '未变化' }
  return <section aria-label="版本差异" className="space-y-3 border-t border-slate-200 pt-3 dark:border-slate-800">
    {value.truncated && <p className="text-xs text-amber-700">差异已达显示上限，部分内容已省略。</p>}
    {(value.files || []).map((file: any) => <details key={file.path} className="text-xs" open={file.status !== 'unchanged'}>
      <summary className="cursor-pointer break-all">{labels[file.status] || file.status} · {file.path}</summary>
      {file.diff ? <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-all font-mono">{file.diff.replace(/^---[^\n]*\n\+\+\+[^\n]*\n/, () => `--- 旧版本/${file.path}\n+++ 新版本/${file.path}\n`)}</pre> : <p className="mt-1 text-slate-500">{file.binary ? '二进制文件，仅比较摘要和大小。' : file.omitted ? '内容超过预览大小或复杂度限制，已省略。' : '内容相同。'}</p>}
    </details>)}
    {value.contracts && <details className="text-xs"><summary className="cursor-pointer">入参契约</summary><pre className="max-h-48 overflow-auto whitespace-pre-wrap">{JSON.stringify(value.contracts, null, 2)}</pre></details>}
  </section>
}

export function SkillReviewPanel({ root, target, scripts, runtimes }: Props) {
  const [script, setScript] = useState(scripts?.[0] || '')
  const [casesText, setCasesText] = useState(initialCases)
  const [records, setRecords] = useState<RecordItem[]>([])
  const [busy, setBusy] = useState(false)
  const [cancelPending, setCancelPending] = useState(false)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [confirmation, setConfirmation] = useState<{ record: RecordItem; cases: unknown } | null>(null)
  const generation = useRef(0)
  const historyEpoch = useRef(0)
  const cancelRequested = useRef(false)
  const activeJob = useRef('')
  const executingJob = useRef('')
  const running = useRef<number | null>(null)
  const controllers = useRef(new Set<AbortController>())
  const identity = useRef(getAccessToken())
  const tokenKey = JSON.stringify([root, target, script])
  const current = (at: number) => at === generation.current && identity.current === getAccessToken()
  const params = { ...target, ...(scripts ? { script } : {}) }
  const container = Boolean(scripts && script && !script.endsWith('.py'))
  const profile = runtimes?.container_enabled ? runtimes.profiles.find(item => item.suffixes.some(suffix => script.endsWith(suffix))) : undefined
  const available = !container || Boolean(profile)

  async function request(url: string, payload?: unknown) {
    if (identity.current !== getAccessToken()) throw new Error('登录身份已改变，请重新打开技能')
    const controller = new AbortController()
    controllers.current.add(controller)
    const timeout = setTimeout(() => controller.abort(), 45000)
    try {
      const response = await fetch('/api/extensions' + url, { method: payload === undefined ? 'GET' : 'POST', signal: controller.signal,
        ...(payload === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }) })
      const value = await response.json()
      if (identity.current !== getAccessToken()) throw new Error('登录身份已改变，请重新打开技能')
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '技能验证请求失败')
      return value
    } finally { clearTimeout(timeout); controllers.current.delete(controller) }
  }
  const cancel = (id: string) => request(`/validations/${id}/cancel`, {})
  async function history(at: number) {
    const order = ++historyEpoch.current
    const query = new URLSearchParams(Object.entries(params).map(([key, value]) => [key, String(value)]))
    const value = await request(`${root}/validations?${query}`)
    if (current(at) && order === historyEpoch.current) setRecords(value.records)
  }
  useEffect(() => {
    const at = ++generation.current
    running.current = null
    setRecords([]); setError(''); setBusy(false); setCancelPending(false); setConfirmation(null); setLoading(true)
    if (!scripts || script) void history(at).catch(cause => { if (current(at)) setError(cause.message) }).finally(() => { if (current(at)) setLoading(false) })
    else setLoading(false)
    return () => {
      generation.current++
      historyEpoch.current++
      cancelRequested.current = true
      controllers.current.forEach(controller => controller.abort())
      if (activeJob.current && identity.current === getAccessToken()) void cancel(activeJob.current).catch(() => {})
      activeJob.current = ''
    }
  }, [tokenKey])

  async function execute(job: string, cases: unknown, at: number, runtimeConfirmation?: string | null) {
    if (!current(at) || executingJob.current === job) return
    executingJob.current = job
    setConfirmation(null)
    try {
      if (cancelRequested.current) await cancel(job)
      else await request(`/validations/${job}/execute`, { cases, ...(runtimeConfirmation ? { runtime_confirmation: runtimeConfirmation } : {}) })
      await history(at)
    } catch (cause) {
      await cancel(job).catch(() => {})
      if (current(at)) { setError(cause instanceof Error ? cause.message : '验证中断，请刷新记录核对'); await history(at).catch(() => {}) }
    } finally {
      if (activeJob.current === job) activeJob.current = ''
      if (executingJob.current === job) executingJob.current = ''
      if (running.current === at) running.current = null
      if (current(at)) { setBusy(false); setCancelPending(false) }
    }
  }

  async function cancelActive() {
    const at = generation.current
    const waiting = confirmation !== null
    const id = activeJob.current
    cancelRequested.current = true; setCancelPending(true)
    if (!id) return
    try {
      await cancel(id); await history(at)
      if (waiting && current(at)) { setConfirmation(null); setBusy(false); setCancelPending(false); if (activeJob.current === id) activeJob.current = ''; if (running.current === at) running.current = null }
    } catch (cause) { if (current(at)) { setError(cause instanceof Error ? cause.message : '取消失败，请重试'); setCancelPending(false) } }
  }

  async function run() {
    if (running.current !== null || busy || !available || scripts?.length === 0) return
    let cases: unknown
    try { cases = JSON.parse(casesText) }
    catch {
      setError('测试用例 JSON 格式无效，请检查引号、逗号和括号')
      return
    }
    const at = generation.current
    running.current = at
    cancelRequested.current = false
    historyEpoch.current++
    setBusy(true); setCancelPending(false); setError('')
    let job = ''
    let retain = false
    try {
      const started = await request(`${root}/validations`, { ...params, cases })
      job = started.id
      if (!current(at)) { await cancel(job); return }
      activeJob.current = job
      if (cancelRequested.current) { await cancel(job); await history(at); return }
      historyEpoch.current++
      setRecords(previous => [{ ...started, matches_target: true, matches_runtime: true }, ...previous].slice(0, 20))
      if (container) {
        if (!started.confirmation_digest) throw new Error('缺少本次容器运行确认，请重新登记验证')
        setConfirmation({ record: started, cases }); retain = true
      } else await execute(job, cases, at)
    } catch (cause) {
      if (job) await cancel(job).catch(() => {})
      if (current(at)) { setError(cause instanceof Error ? cause.message : '验证中断，请刷新记录核对'); await history(at).catch(() => {}) }
    } finally {
      if (!retain) {
        if (running.current === at) running.current = null
        if (activeJob.current === job) activeJob.current = ''
        if (current(at)) { setBusy(false); setCancelPending(false) }
      }
    }
  }

  return <section aria-label="技能合成验证" className="space-y-3 border-t border-slate-200 pt-4 dark:border-slate-800">
    <h4 className="text-sm font-medium">脚本测试（可选）</h4>
    {scripts?.length !== 0 && <p className="text-xs leading-5 text-slate-500">用于开发技能的人：给脚本提供一组输入，检查返回值是否符合预期。普通使用不需要先做此测试；也不会验证整份技能说明的效果。用例正文不保存，记录绑定所选版本及执行环境。</p>}
    {!!scripts?.length && <label className="block space-y-1 text-sm">待测试的脚本<select aria-label="验证脚本" className={editor} value={script} disabled={busy} onChange={event => setScript(event.target.value)}>{scripts.map(path => <option key={path} value={path}>{path}</option>)}</select></label>}
    {scripts?.length !== 0 && (container ? <p className="break-all text-xs text-slate-500">{profile ? `容器运行时：${profile.label}。执行前需确认本次版本和用例；测试文件在容器结束后清理，不加入会话。` : runtimes ? '此脚本当前没有启用的容器运行时，仍可查看历史记录。' : '容器运行时状态未知，暂不能执行；可重新打开技能后核对。'}</p> : <p className="text-xs text-slate-500">Python 使用独立受控进程，不提供云 API、网络或文件能力。</p>)}
    {(!scripts || scripts.length > 0) ? <>
      <label className="block space-y-1 text-sm">测试用例<textarea aria-label="合成验证用例 JSON" className={editor} rows={9} maxLength={128 * 1024} disabled={busy} value={casesText} onChange={event => setCasesText(event.target.value)} /></label>
      <div className="flex flex-wrap items-center gap-3"><Button size="sm" disabled={busy || loading || !available} onClick={() => void run()}>{confirmation ? '等待本次执行确认' : busy ? '正在运行测试…' : '运行测试用例'}</Button>{busy && <button type="button" disabled={cancelPending} className="extension-action text-xs text-rose-600" onClick={() => void cancelActive()}>{cancelPending ? '取消中…' : '取消验证'}</button>}<button type="button" disabled={loading} className="extension-action text-xs text-slate-500" onClick={() => { const at = generation.current; setLoading(true); void history(at).catch(cause => { if (current(at)) setError(cause.message) }).finally(() => { if (current(at)) setLoading(false) }) }}>刷新记录</button></div>
    </> : <p className="text-xs text-slate-500">此版本没有 scripts/ 脚本；指令和资料的业务效果需在实际任务中核验。</p>}
    {confirmation && <section aria-label="确认本次容器验证" className="space-y-2 border-t border-slate-200 pt-3 text-xs dark:border-slate-800">
      <p className="break-all font-medium">确认运行 {confirmation.record.runtime?.label || confirmation.record.runtime?.profile}</p>
      <p className="break-all">脚本：{confirmation.record.target.script} · 版本：{confirmation.record.target.version_id}</p>
      <details><summary className="cursor-pointer">核对内容与运行时摘要</summary><p className="break-all">包：{confirmation.record.target.digest}</p><p className="break-all">运行时：{confirmation.record.runtime?.profile_fingerprint}</p></details>
      <p>单例最长 {confirmation.record.runtime?.case_timeout_seconds} 秒，整组调度最长 {confirmation.record.runtime?.total_timeout_seconds} 秒，清理另限时。容器无网络及宿主凭据；测试文件只检查输出边界，随后清理。</p>
      <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-all">{JSON.stringify(confirmation.cases, null, 2)}</pre>
      <Button size="sm" disabled={cancelPending || cancelRequested.current} onClick={() => void execute(confirmation.record.id, confirmation.cases, generation.current, confirmation.record.confirmation_digest)}>确认并运行本次用例</Button>
    </section>}
    {error && <p role="alert" className="text-sm text-rose-600">{error}</p>}
    {records.length > 0 && <ul className="divide-y divide-slate-200 text-xs dark:divide-slate-800">{records.map(record => <li key={record.id} className="space-y-1 py-2">
      <div className="flex flex-wrap justify-between gap-2"><span>{record.result?.status === 'passed' ? '用例通过' : record.result?.status === 'failed' ? '用例未通过' : ({ queued: '等待执行', running: '执行中', cancelled: '已取消', interrupted: '执行中断', failed: '验证未完成' } as Record<string, string>)[record.state] || '验证未完成'}</span><time>{new Date(record.created_at * 1000).toLocaleString()}</time></div>
      {record.target.script && <p className="break-all text-slate-500">{record.target.script}</p>}
      {record.runtime?.label && <p className="break-all text-slate-500">容器运行时：{record.runtime.label}</p>}
      {record.matches_target === false && <p className="text-amber-700">记录来自其他版本或脚本，不能用于验证当前选择。</p>}
      {record.matches_runtime === false && <p className="text-amber-700">执行器已变更，需要重新验证。</p>}
      {record.result?.cases?.map(item => <p key={item.name} className="break-all">{item.name} · {item.status === 'passed' ? '通过' : item.status === 'cancelled' ? '取消' : `未通过（${caseErrors[item.error_code || ''] || '执行失败'}）`}{item.artifacts && ` · 测试产出 ${item.artifacts.count} 个文件 / ${item.artifacts.bytes} 字节，未加入会话`}</p>)}
      {record.can_cancel && <button type="button" className="extension-action text-rose-600" disabled={record.id === activeJob.current && cancelPending} onClick={() => { if (record.id === activeJob.current) { void cancelActive(); return } const at = generation.current; void cancel(record.id).then(() => history(at)).catch(cause => { if (current(at)) setError(cause.message) }) }}>取消此验证</button>}
    </li>)}</ul>}
  </section>
}
