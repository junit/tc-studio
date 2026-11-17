import { useEffect, useRef, useState } from 'react'
import { File, Folder, Download, Loader2, ChevronDown } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { MarkdownView } from '@/components/common/MarkdownView'
import { CodeEditor } from '@/components/common/CodeEditor'
import { getAccessToken, downloadWithAuth } from '@/lib/auth'
import { SkillReviewPanel, VersionDiffView } from './SkillReviewPanel'

export type SkillVersion = { id: string; digest: string; created_at?: number; manifest: Record<string, any> }
type RuntimeCatalog = { python: string; container_enabled: boolean; profiles: { id: string; label: string; suffixes: string[]; timeout: number }[] }
type Props = { assetId: string; versions: SkillVersion[]; installedVersion?: string; enabled: boolean; busy: boolean; runtimes: RuntimeCatalog | null; onInstall: (versionId: string) => void; onArchive?: (versionId: string) => void }
type Preview = { path: string; version_id: string; preview: 'text' | 'binary' | 'too_large'; text: string | null; size: number }
type FileNode = { name: string; path: string; children?: FileNode[] }
const field = 'rounded-md border border-slate-300 bg-white px-3 py-2 text-sm dark:border-slate-700 dark:bg-slate-950'

export function fileTree(paths: string[]): FileNode[] {
  const root: FileNode[] = []
  for (const path of paths) {
    let siblings = root
    const parts = path.split('/')
    parts.forEach((name, index) => {
      const directory = index < parts.length - 1
      let node = siblings.find(value => value.name === name)
      if (!node) { node = { name, path: parts.slice(0, index + 1).join('/'), ...(directory ? { children: [] } : {}) }; siblings.push(node) }
      if (node.children) siblings = node.children
    })
  }
  const sort = (nodes: FileNode[]) => {
    nodes.sort((a, b) => (a.name === 'SKILL.md' ? -1 : b.name === 'SKILL.md' ? 1 : 0) || Number(!!b.children) - Number(!!a.children) || a.name.localeCompare(b.name))
    nodes.forEach(node => { if (node.children) sort(node.children) })
  }
  sort(root)
  return root
}

function FileDirectory({ nodes, selected, onSelect }: { nodes: FileNode[]; selected: string; onSelect: (path: string) => void }) {
  return <ul className="space-y-0.5">{nodes.map(node => <li key={node.path}>{node.children ? <details open>
    <summary className="cursor-pointer rounded px-1 py-1.5 text-sm hover:bg-slate-100 dark:hover:bg-slate-800"><Folder aria-hidden="true" className="mr-1 inline h-4 w-4 text-slate-500" /><span className="break-all">{node.name}</span></summary>
    <div className="ml-3 border-l border-slate-200 pl-2 dark:border-slate-700"><FileDirectory nodes={node.children} selected={selected} onSelect={onSelect} /></div>
  </details> : <button type="button" title={node.path} aria-current={selected === node.path ? 'true' : undefined} onClick={() => onSelect(node.path)} className={`flex min-h-9 w-full items-start gap-1.5 rounded px-2 py-1.5 text-left text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 ${selected === node.path ? 'bg-blue-50 text-blue-700 dark:bg-blue-950 dark:text-blue-300' : 'hover:bg-slate-100 dark:hover:bg-slate-800'}`}>
    <File aria-hidden="true" className="mt-0.5 h-4 w-4 shrink-0 text-slate-500" /><span className="break-all">{node.name}</span>
  </button>}</li>)}</ul>
}

export function SkillFileBrowser({ assetId, version }: { assetId: string; version: SkillVersion }) {
  const paths = Object.keys(version.manifest.files)
  const [path, setPath] = useState(paths.includes('SKILL.md') ? 'SKILL.md' : paths[0] || '')
  const [query, setQuery] = useState('')
  const [directoryOpen, setDirectoryOpen] = useState(false)
  const [mode, setMode] = useState('preview')
  const [preview, setPreview] = useState<Preview | null>(null)
  const [loading, setLoading] = useState(false)
  const [downloading, setDownloading] = useState(false)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const identity = useRef(getAccessToken())
  const generation = useRef(0)
  const download = useRef(false)
  const root = `/api/extensions/skill-packages/${encodeURIComponent(assetId)}/versions/${encodeURIComponent(version.id)}`
  const resource = new URLSearchParams({ path }).toString()
  useEffect(() => {
    const at = ++generation.current
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 20000)
    setPreview(null); setError(''); setLoading(true)
    const current = () => at === generation.current && identity.current === getAccessToken()
    void fetch(`${root}/resources?${resource}`, { signal: controller.signal, cache: 'no-store' }).then(async response => {
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法读取技能文件')
      if (value.path !== path || value.version_id !== version.id) throw new Error('文件版本不匹配，请重试')
      if (current()) setPreview(value)
    }).catch(cause => { if (current()) setError(controller.signal.aborted ? '读取超时，请重试' : cause.message || '无法读取技能文件') })
      .finally(() => { clearTimeout(timer); if (current()) setLoading(false) })
    return () => { generation.current++; controller.abort(); clearTimeout(timer) }
  }, [root, resource, retry])
  async function saveFile() {
    if (download.current || identity.current !== getAccessToken()) return
    download.current = true
    const at = generation.current
    setDownloading(true); setError('')
    try { await downloadWithAuth(`${root}/download?${resource}`, path.split('/').pop()) }
    catch (cause) { if (at === generation.current && identity.current === getAccessToken()) setError(cause instanceof Error ? cause.message : '下载失败，请重试') }
    finally { download.current = false; if (at === generation.current && identity.current === getAccessToken()) setDownloading(false) }
  }
  // Markdown is passive: no automatic network requests, raw HTML, or charts.
  const markdown = /\.(md|markdown)$/i.test(path)
  const content = path === 'SKILL.md' ? preview?.text?.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, '') : preview?.text
  const filtered = paths.filter(value => value.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()))
  return <section aria-label="技能文件浏览" className="grid min-w-0 overflow-hidden rounded-md border border-slate-200 xl:grid-cols-[12rem_minmax(0,1fr)] dark:border-slate-700">
    <aside aria-label="技能文件目录" className="min-w-0 border-b border-slate-200 bg-slate-50 p-2 xl:border-b-0 xl:border-r dark:border-slate-700 dark:bg-slate-950/40">
      <button type="button" className="flex min-h-9 w-full items-center gap-2 px-1 text-left text-sm xl:hidden" aria-expanded={directoryOpen} aria-controls="skill-file-directory" onClick={() => setDirectoryOpen(value => !value)}><Folder aria-hidden="true" className="h-4 w-4" /><span>文件目录 · {paths.length}</span><ChevronDown aria-hidden="true" className={`ml-auto h-4 w-4 ${directoryOpen ? 'rotate-180' : ''}`} /></button>
      <div id="skill-file-directory" className={directoryOpen ? 'mt-2 xl:mt-0' : 'hidden xl:block'}>
        <label className="sr-only" htmlFor="skill-file-search">查找技能文件</label><input id="skill-file-search" type="search" className={field + ' mb-2 w-full min-w-0'} placeholder="查找文件…" value={query} onChange={event => setQuery(event.target.value)} />
        <div className="max-h-48 overflow-auto xl:max-h-[28rem]"><FileDirectory nodes={fileTree(filtered)} selected={path} onSelect={value => { setPath(value); setMode('preview'); setDownloading(false); setDirectoryOpen(false) }} />{!filtered.length && <p className="p-2 text-sm text-slate-500">没有匹配的文件</p>}</div>
      </div>
    </aside>
    <div className="min-w-0">
      <div className="flex min-h-12 flex-wrap items-center gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-700">
        <span className="min-w-0 flex-1 break-all font-mono text-xs">{path}</span>
        {markdown && <div aria-label="文件显示方式" className="flex gap-1"><Button type="button" size="sm" variant={mode === 'preview' ? 'secondary' : 'ghost'} aria-pressed={mode === 'preview'} onClick={() => setMode('preview')}>预览</Button><Button type="button" size="sm" variant={mode === 'source' ? 'secondary' : 'ghost'} aria-pressed={mode === 'source'} onClick={() => setMode('source')}>源码</Button></div>}
        <Button type="button" size="sm" variant="ghost" disabled={downloading} onClick={() => void saveFile()}><Download aria-hidden="true" className="mr-1 h-4 w-4" />{downloading ? '下载中…' : '下载文件'}</Button>
      </div>
      <div aria-live="polite" className="min-h-64 min-w-0">
        {loading && <p className="flex items-center gap-2 text-sm text-slate-500"><Loader2 className="h-4 w-4 animate-spin" />读取文件中…</p>}
        {error && <div className="space-y-2"><p role="alert" className="text-sm text-rose-600">{error}</p><Button type="button" size="sm" variant="outline" onClick={() => setRetry(value => value + 1)}>重试读取</Button></div>}
        {preview && !loading && (preview.preview === 'text' ? <div className="max-h-[32rem] min-w-0 overflow-auto">{markdown && mode === 'preview' ? <div className="p-4"><MarkdownView content={content || ''} passive /></div> : <CodeEditor key={path} value={preview.text || ''} filename={path} readOnly height="28rem" />}</div> : <p className="p-4 text-sm leading-6 text-slate-500">{preview.preview === 'binary' ? '这是二进制资源，浏览器不直接预览。' : '文件超过 256 KiB 预览上限。'}可下载原始文件查看（{preview.size.toLocaleString()} 字节）。</p>)}
      </div>
    </div>
  </section>
}

export function SkillPackagePanel({ assetId, versions, installedVersion, enabled, busy, runtimes, onInstall, onArchive }: Props) {
  const [choice, setChoice] = useState('')
  const [tab, setTab] = useState('files')
  const [comparison, setComparison] = useState<any>(null)
  const [error, setError] = useState('')
  const [loadingDiff, setLoadingDiff] = useState(false)
  const [diffRetry, setDiffRetry] = useState(0)
  const identity = useRef(getAccessToken())
  const version = versions.find(value => value.id === choice) || versions[0]
  const index = versions.findIndex(value => value.id === version?.id)
  const previous = versions[index + 1]
  useEffect(() => {
    if (tab !== 'diff' || !version || !previous) return
    const controller = new AbortController()
    let active = true
    const timer = setTimeout(() => controller.abort(), 20000)
    setComparison(null); setError(''); setLoadingDiff(true)
    const params = new URLSearchParams({ before: previous.id, after: version.id })
    void fetch(`/api/extensions/skill-packages/${encodeURIComponent(assetId)}/versions/diff?${params}`, { signal: controller.signal, cache: 'no-store' }).then(async response => {
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法比较技能版本')
      if (active && identity.current === getAccessToken()) setComparison(value)
    }).catch(cause => { if (active && identity.current === getAccessToken()) setError(controller.signal.aborted ? '比较超时，请重新选择版本后重试' : cause.message) })
      .finally(() => { clearTimeout(timer); if (active && identity.current === getAccessToken()) setLoadingDiff(false) })
    return () => { active = false; clearTimeout(timer); controller.abort() }
  }, [assetId, version?.id, previous?.id, tab, diffRetry])
  if (!version) return <p role="status" className="text-sm text-slate-500">此技能暂无可查看的版本。</p>
  const manifest = version.manifest
  const externalTypes: string[] = manifest.runtime?.external_script_types || manifest.runtime?.unsupported_script_types || []
  const missingTypes = externalTypes.filter(suffix => !runtimes?.container_enabled || !runtimes.profiles.some(profile => profile.suffixes.includes(suffix)))
  const scripts = Object.keys(manifest.files).filter(path => path.startsWith('scripts/') && (/\.(py|js|mjs|cjs|ts|sh|bash|rb|pl|r)$/i.test(path) || runtimes?.profiles.some(profile => profile.suffixes.some(suffix => path.endsWith(suffix)))))
  const installed = version.id === installedVersion
  return <section className="min-w-0 space-y-4" aria-label="技能版本详情">
    <div className="flex flex-wrap items-end gap-3">
      <label className="space-y-1 text-sm">查看版本<select aria-label="查看技能版本" className={field + ' block'} value={version.id} disabled={busy} onChange={event => { setChoice(event.target.value); setTab('files'); setComparison(null); setError('') }}>{versions.map((item, at) => <option key={item.id} value={item.id}>版本 {versions.length - at}{at === 0 ? ' · 最新' : ''}{item.id === installedVersion ? ' · 已安装' : ''}</option>)}</select></label>
      <Button type="button" className="ml-auto" disabled={busy || installed || !enabled} onClick={() => onInstall(version.id)}>{installed ? '此版本已安装' : installedVersion ? '切换安装到此版本' : '安装此版本'}</Button>
    </div>
    {index > 0 && onArchive && <Button type="button" variant="outline" size="sm" disabled={busy || installed} onClick={() => onArchive(version.id)}>归档此历史版本</Button>}
    <p className="text-sm leading-6">{manifest.description}</p>
    <p className="text-xs leading-5 text-slate-500">allowed-tools：{manifest.frontmatter?.['allowed-tools'] ? JSON.stringify(manifest.frontmatter['allowed-tools']) : '未声明'}。声明仅供参考，实际权限以智能体及平台策略为准。</p>
    {scripts.some(path => path.endsWith('.py')) && <p className="text-xs text-slate-500">Python 包脚本可用 read_package_file(path, encoding) 读取当前固定版本的包内文件；支持 utf-8 和 base64。容器脚本使用只读包目录，文件访问方式不同。</p>}
    <p className="text-xs text-slate-500">{Object.keys(manifest.files).length} 个文件 · 许可证：{manifest.source?.license || manifest.frontmatter?.license || '未声明'}。查看版本不会更改个人安装。</p>
    {externalTypes.length > 0 && (!runtimes ? <p className="text-xs text-slate-500">脚本运行环境尚未确认。可以阅读文件，执行时会重新检查。</p> : missingTypes.length > 0 && <p className="text-xs leading-5 text-amber-700 dark:text-amber-300">此技能含 {missingTypes.join('、')} 脚本，本部署尚未提供相应运行环境。可以阅读文件，这些脚本暂时无法执行。</p>)}
    {manifest.source?.authentication && <p className="text-xs text-slate-500">来源校验：{manifest.source.authentication === 'ed25519' ? '固定公钥签名及摘要通过' : '固定摘要通过，未验证发布者签名'}。内容是否适合使用仍需自行核对。</p>}
    <div role="tablist" aria-label="技能详情" className="flex flex-wrap gap-4 border-b border-slate-200 dark:border-slate-700">{[['files', '文件内容'], ...(previous ? [['diff', '版本差异']] : []), ...(scripts.length ? [['tests', '脚本测试']] : [])].map(([id, label]) => <button type="button" role="tab" key={id} aria-selected={tab === id} tabIndex={tab === id ? 0 : -1} className={`min-h-10 border-b-2 px-1 text-sm ${tab === id ? 'border-blue-600 text-blue-600 dark:text-blue-400' : 'border-transparent text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'}`} onClick={() => setTab(id)} onKeyDown={event => {
      const controls = Array.from(event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>('[role="tab"]') || [])
      const index = controls.indexOf(event.currentTarget)
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? controls.length - 1 : event.key === 'ArrowRight' ? (index + 1) % controls.length : event.key === 'ArrowLeft' ? (index + controls.length - 1) % controls.length : -1
      if (next >= 0) { event.preventDefault(); controls[next].click(); controls[next].focus() }
    }}>{label}</button>)}</div>
    {tab === 'files' && <SkillFileBrowser key={version.id} assetId={assetId} version={version} />}
    {tab === 'diff' && <>{loadingDiff && <p role="status" className="text-sm text-slate-500">正在比较版本…</p>}{error && <div className="space-y-2"><p role="alert" className="text-sm text-rose-600">{error}</p><Button type="button" size="sm" variant="outline" onClick={() => setDiffRetry(value => value + 1)}>重试比较</Button></div>}{comparison && <VersionDiffView value={comparison} />}</>}
    {tab === 'tests' && scripts.length > 0 && <SkillReviewPanel key={version.id} root={`/skill-packages/${assetId}`} target={{ version_id: version.id }} scripts={scripts} runtimes={runtimes} />}
    {!scripts.length && <p className="text-xs leading-5 text-slate-500">此版本以指令和资料为主，没有可单独测试的脚本。安装并关联智能体后，在会话中使用。</p>}
    <details className="text-xs text-slate-500"><summary className="cursor-pointer">版本信息</summary><dl className="mt-2 space-y-2"><div><dt>版本 ID</dt><dd className="break-all font-mono">{version.id}</dd></div><div><dt>内容 SHA-256</dt><dd className="break-all font-mono">{version.digest}</dd></div></dl></details>
  </section>
}
