import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { McpBuildStatus, type PackageInstallation } from './McpPackageInstallPanel'

type Package = { registry_type: string; identifier: string; version: string; entrypoint: string; arguments: string[]; secret_env_names: string[] }
type Version = { id: string; package: Package; resolved_version: string; state: string; current: boolean; validated: boolean; tools: { name: string; schema_digest: string }[]; credential_fields?: string[]; missing_credentials?: string[] }
type State = { asset_version: number; package: Package; resolved_version: string; versions: Version[] }
type Props = { assetId: string; name: string; version: number; disabled: boolean; currentTools: { name: string; schema_digest?: string }[];
  request: (url: string, options?: RequestInit) => Promise<any>; run: (label: string, action: () => Promise<unknown>) => Promise<void>;
  onChanged: () => Promise<void>; onDraftChange: (value: boolean) => void }
const input = 'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm dark:border-slate-700 dark:bg-slate-950'
const json = (value: unknown): RequestInit => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) })

export function McpRuntimeVersionsPanel(props: Props) {
  const callbacks = useRef(props); callbacks.current = props
  const alive = useRef(true)
  const [state, setState] = useState<State | null>(null), [draft, setDraft] = useState<Package | null>(null)
  const [args, setArgs] = useState('[]'), [env, setEnv] = useState(''), [error, setError] = useState(''), [retry, setRetry] = useState(0)
  const [baseline, setBaseline] = useState(''), [pending, setPending] = useState<PackageInstallation[]>([]), [confirm, setConfirm] = useState('')
  const [secretDraft, setSecretDraft] = useState<Record<string, string>>({})
  const draftValue = JSON.stringify([draft, args, env])
  const dirty = !!draft && draftValue !== baseline || Object.values(secretDraft).some(Boolean)
  const path = `/mcp/${props.assetId}/runtime-versions`
  // Reads and writes overlap (version reload, build completion, verify). A
  // read is applied only if it is the newest one and no write started since;
  // a write response only if no later write started.
  const clock = useRef({ reads: 0, writes: 0, writing: 0 })
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  useEffect(() => {
    let active = true
    const ticket = ++clock.current.reads
    setError('')
    void Promise.all([callbacks.current.request(path, { cache: 'no-store' }), callbacks.current.request('/mcp/installations', { cache: 'no-store' })]).then(([value, installations]) => {
      if (!active) return
      const argumentsText = JSON.stringify(value.package.arguments), environment = value.package.secret_env_names.join(', ')
      if (readCurrent(ticket)) setState(value)
      setDraft(value.package); setArgs(argumentsText); setEnv(environment); setBaseline(JSON.stringify([value.package, argumentsText, environment]))
      setPending(installations.items.filter((item: PackageInstallation & { target_asset_id?: string }) => item.kind === 'candidate' && item.target_asset_id === props.assetId && !['ready', 'cancelled'].includes(item.state)))
    }).catch(cause => { if (active) setError(cause instanceof Error ? cause.message : '读取运行版本失败') })
    return () => { active = false }
  }, [path, props.version, retry])
  useEffect(() => { callbacks.current.onDraftChange(dirty) }, [dirty])
  function readCurrent(ticket: number) { return alive.current && ticket === clock.current.reads && !clock.current.writing }
  async function refreshVersions() {
    const ticket = ++clock.current.reads
    const value = await callbacks.current.request(path, { cache: 'no-store' })
    if (readCurrent(ticket)) setState(value)
  }
  async function writeVersions(send: () => Promise<State>, optimistic?: (previous: State) => State) {
    const times = clock.current, ticket = ++times.writes
    times.reads++; times.writing++
    if (optimistic) setState(previous => previous && optimistic(previous))
    try {
      const value = await send()
      const applied = alive.current && ticket === times.writes
      if (applied) setState(value)
      return applied
    } finally { times.writing--; times.reads++ }
  }
  return <section aria-label="MCP 运行版本管理" className="space-y-4 border-t border-slate-200 pt-4 dark:border-slate-800">
    <h4 className="text-sm font-medium">包配置与运行版本</h4>
    <p className="text-xs leading-5 text-slate-500 dark:text-slate-400">准备和验证候选版本期间，当前连接继续使用原版本。验证只读取工具目录；切换后，新增或变更的工具仍需审核。旧版本保留，可验证后切回。</p>
    {error && <div className="space-y-2"><p role="alert" className="text-sm text-rose-600">{error}</p><Button size="sm" variant="outline" onClick={() => setRetry(value => value + 1)}>重新读取运行版本</Button></div>}
    {!state && !error && <p role="status" className="text-xs text-slate-500">读取运行版本中…</p>}
    {state && draft && <>
      <p className="break-all text-xs text-slate-500 dark:text-slate-400">当前使用：{state.package.identifier} · {state.resolved_version || state.package.version}</p>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="space-y-1 text-sm">包名<input aria-label="运行版本包名" className={input} disabled={props.disabled} value={draft.identifier} onChange={event => setDraft({ ...draft, identifier: event.target.value })} /></label>
        <label className="space-y-1 text-sm">版本<input aria-label="运行版本包版本" className={input} disabled={props.disabled} value={draft.version} onChange={event => setDraft({ ...draft, version: event.target.value })} /></label>
        <label className="space-y-1 text-sm">入口<input aria-label="运行版本入口" className={input} disabled={props.disabled} value={draft.entrypoint} onChange={event => setDraft({ ...draft, entrypoint: event.target.value })} /></label>
        <label className="space-y-1 text-sm">环境变量名称<input aria-label="运行版本环境变量名称" className={input} disabled={props.disabled} value={env} onChange={event => setEnv(event.target.value)} /></label>
      </div>
      <label className="block space-y-1 text-sm">启动参数（JSON 数组）<textarea aria-label="运行版本启动参数" rows={3} className={input + ' font-mono text-xs'} disabled={props.disabled} value={args} onChange={event => setArgs(event.target.value)} /></label>
      <p className="text-xs text-slate-500 dark:text-slate-400">已有凭据在连接设置修改。候选版本准备完成后，可在该版本下填写新增变量，不影响当前版本使用的凭据。</p>
      <div className="flex justify-end"><Button size="sm" variant="outline" disabled={props.disabled} onClick={() => void props.run('准备候选运行版本', async () => {
        let argumentsValue: unknown
        try { argumentsValue = JSON.parse(args) } catch { throw new Error('启动参数必须是有效的 JSON 字符串数组') }
        if (!Array.isArray(argumentsValue) || argumentsValue.some(value => typeof value !== 'string')) throw new Error('启动参数必须是 JSON 字符串数组')
        const result = await callbacks.current.request(path, json({ name: props.name, expected_version: props.version, package: { ...draft, arguments: argumentsValue, secret_env_names: env.split(',').map(value => value.trim()).filter(Boolean) } }))
        if (alive.current) { setPending(previous => [result.installation, ...previous.filter(value => value.id !== result.installation.id)]); setBaseline(draftValue); callbacks.current.onDraftChange(false) }
      })}>准备候选版本</Button></div>
      {pending.map(item => <McpBuildStatus key={item.id} item={item} onManage={() => {}} onUpdate={value => { if (alive.current) setPending(previous => previous.map(item => item.id === value.id ? value : item)) }} onInstalled={refreshVersions} />)}
      {state.versions.length > 0 && <ul className="divide-y divide-slate-200 dark:divide-slate-800">{state.versions.map(version => {
        const before = new Map(props.currentTools.map(tool => [tool.name, tool.schema_digest])), after = new Map(version.tools.map(tool => [tool.name, tool.schema_digest]))
        const added = version.tools.filter(tool => !before.has(tool.name)), changed = version.tools.filter(tool => before.has(tool.name) && before.get(tool.name) !== tool.schema_digest), removed = props.currentTools.filter(tool => !after.has(tool.name))
        return <li key={version.id} className="space-y-2 py-3">
          <p className="break-all text-sm">{version.package.identifier} · {version.resolved_version || version.package.version} {version.current ? '（当前使用）' : version.state === 'retained' ? '（保留版本）' : '（候选版本）'}</p>
          {!version.current && <>
            {!!version.credential_fields?.length && <div className="space-y-2">
              {version.credential_fields.map(name => <label key={name} className="block space-y-1 text-sm">{name}<input type="password" autoComplete="new-password" aria-label={`候选版本变量 ${name}`} className={input} disabled={props.disabled} value={secretDraft[`${version.id}:${name}`] || ''} placeholder={version.missing_credentials?.includes(name) ? '尚未填写' : '已填写，留空保留'} onChange={event => setSecretDraft(previous => ({ ...previous, [`${version.id}:${name}`]: event.target.value }))} /></label>)}
              <div className="flex justify-end"><Button size="sm" variant="outline" disabled={props.disabled || !version.credential_fields.some(name => secretDraft[`${version.id}:${name}`])} onClick={() => void props.run('保存候选版本新增凭据', async () => {
                const values = Object.fromEntries(version.credential_fields!.filter(name => secretDraft[`${version.id}:${name}`]).map(name => ['env.' + name, secretDraft[`${version.id}:${name}`]]))
                const applied = await writeVersions(() => callbacks.current.request(`${path}/${version.id}/credentials`, { ...json({ expected_version: props.version, values }), method: 'PUT' }))
                if (applied) { setSecretDraft(previous => Object.fromEntries(Object.entries(previous).filter(([key]) => !key.startsWith(version.id + ':')))) }
              })}>保存新增变量</Button></div>
            </div>}
            {!!version.missing_credentials?.length && <p className="break-all text-xs text-amber-700 dark:text-amber-400">验证前需填写：{version.missing_credentials.join('、')}</p>}
            {version.validated && <div className="text-xs leading-5 text-slate-500 dark:text-slate-400"><p>验证通过 · 新增 {added.length} 项，变化 {changed.length} 项，移除 {removed.length} 项</p>{[...added, ...changed, ...removed].length > 0 && <p className="break-all">{[...added, ...changed, ...removed].map(tool => tool.name).join('、')}</p>}</div>}
            <div className="flex flex-wrap justify-end gap-2">
              <Button size="sm" variant="outline" disabled={props.disabled || dirty || !!version.missing_credentials?.length} onClick={() => void props.run('验证候选运行版本', async () => { const applied = await writeVersions(() => callbacks.current.request(`${path}/${version.id}/validate`, json({ expected_version: props.version })), previous => ({ ...previous, versions: previous.versions.map(item => item.id === version.id ? { ...item, validated: false, tools: [] } : item) })); if (applied) setConfirm('') })}>验证连接与工具</Button>
              <Button size="sm" variant="outline" disabled={props.disabled || dirty || !version.validated} onClick={() => setConfirm(version.id)}>使用此版本</Button>
              <Button size="sm" variant="outline" disabled={props.disabled || dirty} onClick={() => void props.run('移除保留运行版本', async () => { await writeVersions(async () => { await callbacks.current.request(`${path}/${version.id}?expected_version=${props.version}`, { method: 'DELETE' }); return callbacks.current.request(path, { cache: 'no-store' }) }) })}>移除此版本</Button>
            </div>
            {confirm === version.id && <div className="space-y-2 border-l-2 border-slate-300 pl-3 text-sm dark:border-slate-600"><p>切换当前连接到此版本？智能体关联和凭据保留，在途任务将因连接版本变化而停止。</p><div className="flex justify-end gap-2"><Button size="sm" variant="outline" onClick={() => setConfirm('')}>暂不切换</Button><Button size="sm" disabled={props.disabled || dirty} onClick={() => void props.run('切换运行版本', async () => { await callbacks.current.request(`${path}/${version.id}/activate`, json({ expected_version: props.version })); if (alive.current) { callbacks.current.onDraftChange(false); await callbacks.current.onChanged() } })}>确认切换运行版本</Button></div></div>}
          </>}
        </li>
      })}</ul>}
    </>}
  </section>
}
