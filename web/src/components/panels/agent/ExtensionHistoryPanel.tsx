import { useEffect, useRef, useState } from 'react'
import { getAccessToken } from '@/lib/auth'
import { Button } from '@/components/ui/button'

type RecordItem = { id: string; asset_id: string | null; asset_name: string | null; kind: string | null; asset_status: string; action: string; state: string; created_at: number; source: 'audit' | 'job' }
type Page = { records: RecordItem[]; next_cursor: string | null; retention: { audit_days: number; jobs_days: number; personal_audits: number } }
const actions: Record<string, string> = {
  save: '保存配置', delete: '删除扩展', 'version.publish': '登记技能版本', 'version.install': '安装技能版本', uninstall: '卸载技能',
  'catalog.sync': '同步 MCP 目录', 'tool.policy': '修改工具权限', 'tool.call': '工具调用结果登记',
  'credentials.update': '更新个人凭据', 'credentials.rotate': '轮换凭据', 'oauth.authorized': '完成授权',
  'oauth.revoke.requested': '请求远端撤销授权', 'oauth.disconnected': '清除本地授权', 'connection.test': '测试 MCP 连接',
  'bot.bind': '关联智能体', 'bot.unbind': '取消智能体关联', 'bot.template.bind': '添加智能体公共模板', 'bot.template.unbind': '移除智能体公共模板',
  'bot.tools': '调整智能体工具范围', 'runtime.prepare': '准备候选运行环境', 'runtime.repair': '自动恢复本机运行环境',
  'runtime.switch': '切换运行环境版本', 'runtime.discard': '删除候选运行环境',
  import: '导入技能包', install: '安装任务', sync: '同步任务', validation: '技能脚本测试', 'mcp-activity': 'MCP 工具 / 资源 / 提示调用',
  'mcp-watch': 'MCP 监听', 'mcp-input': 'MCP 交互确认', other: '扩展操作',
}
const states: Record<string, string> = { recorded: '已记录', queued: '等待处理', running: '处理中', reconnecting: '重新连接中', succeeded: '已完成', failed: '失败', cancelled: '已取消', interrupted: '已中断' }

export function ExtensionHistoryPanel({ onSelect }: { onSelect: (id: string) => void }) {
  const identity = useRef(getAccessToken()), generation = useRef(0), alive = useRef(true)
  const active = useRef<AbortController | null>(null)
  const deadline = useRef<ReturnType<typeof setTimeout> | null>(null)
  const [family, setFamily] = useState('')
  const [page, setPage] = useState<Page | null>(null)
  const [busy, setBusy] = useState(false), [error, setError] = useState('')
  const current = (at: number) => alive.current && at === generation.current && identity.current === getAccessToken()
  async function load(append = false) {
    active.current?.abort()
    if (deadline.current !== null) clearTimeout(deadline.current)
    if (identity.current !== getAccessToken()) { setPage(null); setBusy(false); setError('登录身份已改变，请重新打开我的扩展'); return }
    const at = ++generation.current, controller = new AbortController()
    active.current = controller
    setBusy(true); setError('')
    const timer = setTimeout(() => controller.abort(), 20000)
    deadline.current = timer
    try {
      const params = new URLSearchParams()
      if (family) params.set('family', family)
      if (append && page?.next_cursor) params.set('cursor', page.next_cursor)
      const response = await fetch('/api/extensions/history?' + params, { cache: 'no-store', signal: controller.signal })
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : value.detail?.message || '无法读取操作记录')
      if (current(at)) setPage(previous => append && previous ? { ...value, records: [...previous.records, ...value.records.filter((item: RecordItem) => !previous.records.some(record => record.id === item.id))] } : value)
    } catch (cause) {
      if (current(at)) setError(controller.signal.aborted ? '读取超时，请重试' : cause instanceof Error ? cause.message : '无法读取操作记录')
    } finally {
      clearTimeout(timer)
      if (active.current === controller) { active.current = null; deadline.current = null }
      if (current(at)) setBusy(false)
    }
  }
  useEffect(() => {
    alive.current = true
    setPage(null)
    void load()
    return () => { alive.current = false; generation.current++; active.current?.abort(); if (deadline.current !== null) clearTimeout(deadline.current) }
  }, [family])

  return <section className="space-y-4" aria-label="扩展操作记录">
    <div className="flex flex-wrap items-center justify-between gap-3"><h3 className="text-base font-semibold">诊断记录</h3><Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void load()}>刷新记录</Button></div>
    <p className="text-sm leading-6 text-slate-500">排查安装、连接或授权异常时，可在这里核对本人最近的操作与任务结果。</p>
    <label className="flex items-center gap-2 text-sm">筛选类型<select aria-label="操作记录类型" className="rounded-md border border-slate-300 bg-white px-3 py-2 dark:border-slate-700 dark:bg-slate-950" value={family} onChange={event => setFamily(event.target.value)}><option value="">全部扩展</option><option value="skill_package">技能与来源</option><option value="mcp">MCP 与启动模板</option></select></label>
    {busy && <p role="status" className="text-sm text-slate-500">读取操作记录中…</p>}
    {error && <div className="space-y-2"><p role="alert" className="text-sm text-rose-600">{error}</p><Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void load()}>重试读取记录</Button></div>}
    {page && !page.records.length && <p className="py-4 text-sm text-slate-500">暂无操作记录。</p>}
    <ol className="divide-y divide-slate-200 dark:divide-slate-800">{page?.records.map(record => <li key={record.id} className="space-y-2 py-4">
      <div className="flex flex-wrap items-start justify-between gap-2"><span className="text-sm font-medium">{actions[record.action] || actions.other}</span>{record.source === 'job' && <span className={`text-sm ${['failed', 'interrupted'].includes(record.state) ? 'text-rose-600 dark:text-rose-400' : 'text-slate-500'}`}>{states[record.state] || '状态待确认'}</span>}</div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm"><span className="min-w-0 break-all">{record.asset_name || '历史扩展'}</span><span className="text-xs text-slate-500">{({ skill: '技能', source: '技能来源', mcp: 'MCP', stdio_template: 'MCP 启动模板' } as Record<string, string>)[record.kind || ''] || '扩展'}</span>{record.asset_status === 'available' && record.asset_id && <button type="button" className="extension-action text-xs text-blue-600" onClick={() => onSelect(record.asset_id!)}>查看扩展</button>}</div>
      <time className="block text-xs text-slate-500" dateTime={new Date(record.created_at * 1000).toISOString()}>{new Date(record.created_at * 1000).toLocaleString()}</time>
      <details className="text-xs text-slate-500"><summary className="cursor-pointer">诊断详情</summary>{record.asset_status !== 'available' && <p className="mt-2">{record.asset_status === 'deleted' ? '该扩展目前已删除，以上仍是操作发生时的记录。' : '该扩展目前不可用，以上仍是操作发生时的记录。'}</p>}<p className="mt-2 break-all font-mono">{record.id}</p></details>
    </li>)}</ol>
    {page?.next_cursor && <Button type="button" variant="outline" disabled={busy} onClick={() => void load(true)}>查看更早操作</Button>}
    {page && <details className="border-t border-slate-200 pt-3 text-xs leading-5 text-slate-500 dark:border-slate-800"><summary className="cursor-pointer">记录保留规则</summary><p className="mt-2">操作审计保留 {page.retention.audit_days} 天，每人最多 {page.retention.personal_audits.toLocaleString()} 条；任务结果保留 {page.retention.jobs_days} 天，也受部署总额度限制。外部写入效果须在服务商侧核对。未完成的技能导入在“我的技能”中恢复或取消。</p></details>}
  </section>
}
