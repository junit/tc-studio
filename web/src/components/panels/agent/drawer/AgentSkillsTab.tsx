import React, { useEffect, useState } from 'react'
import { getAccessToken } from '@/lib/auth'
import { Code2, Trash2 } from 'lucide-react'
import { ScriptSkillItem } from './types'

interface AgentSkillsTabProps {
  scriptSkills: ScriptSkillItem[]
  isPublicBot?: boolean
  onInspectScriptSkill: (skill: ScriptSkillItem) => void
  onDeleteScriptSkill: (skillName: string) => void
  onRunScriptSkill: (skillName: string) => void
  onCreateScriptSkill: () => void
  onEditScriptSkill: (skill: ScriptSkillItem) => void
  onPackageDraft: (skill: ScriptSkillItem) => void
  botId: string
  refreshKey?: number
  onOpenPackages: (packageId?: string) => void
}

export const AgentSkillsTab: React.FC<AgentSkillsTabProps> = ({
  scriptSkills,
  isPublicBot = false,
  onInspectScriptSkill,
  onDeleteScriptSkill,
  onRunScriptSkill,
  onCreateScriptSkill,
  onEditScriptSkill, onPackageDraft, botId, refreshKey, onOpenPackages,
}) => {
  const [packages, setPackages] = useState<{ id: string; name: string; install?: { enabled: boolean } }[]>([])
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    let active = true
    const token = getAccessToken()
    setPackages([]); setError('')
    void Promise.all(['/api/extensions', `/api/extensions/bots/${encodeURIComponent(botId)}/bindings`].map(async path => {
      const response = await fetch(path, { signal: controller.signal })
      if (!response.ok) throw new Error('无法读取已关联技能包')
      return response.json()
    })).then(([catalog, links]) => {
      if (active && token === getAccessToken()) setPackages(catalog.assets.filter((item: any) => item.kind === 'skill_package' && [...links.personal, ...links.templates].includes(item.id)))
    }).catch(cause => { if (active && token === getAccessToken()) setError(cause.message) })
    return () => { active = false; controller.abort() }
  }, [botId, refreshKey])
  return (
    <div className="space-y-3">
      <h3 className="text-sm font-semibold">专属脚本技能</h3>
      <div className="flex items-start justify-between gap-3 text-xs text-slate-500">
        <p>{isPublicBot ? '我的脚本技能仅当前用户可见。保存会检查语法和源码完整性，业务结果需另行验证。' : '保存可复用的 Python 脚本；保存与业务验证分别记录。'}</p>
        <button type="button" onClick={onCreateScriptSkill} className="shrink-0 text-blue-600 hover:underline">新建脚本技能</button>
      </div>

      {(!scriptSkills || scriptSkills.length === 0) ? (
        <div className="text-center py-8 text-slate-400 text-xs">
          当前智能体尚未保存脚本技能。<br />
          可以手工创建，或让智能体保存可复用的脚本。
        </div>
      ) : (
        scriptSkills.map((s: ScriptSkillItem) => (
          <div
            key={s.name}
            className="p-3 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-2xs relative group"
          >
            <div className="flex items-center justify-between gap-1 mb-1">
              <span className="font-bold font-mono text-blue-600 dark:text-blue-400 text-xs">
                {s.name}
              </span>
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => onInspectScriptSkill(s)}
                  className="text-slate-400 hover:text-blue-500 p-0.5 rounded cursor-pointer"
                  title="查看脚本代码"
                  aria-label="查看脚本代码"
                >
                  <Code2 className="h-3 w-3" />
                </button>
                <button
                  type="button"
                  onClick={() => onDeleteScriptSkill(s.name)}
                  className="text-slate-400 hover:text-rose-500 p-0.5 rounded cursor-pointer"
                  title="删除技能"
                  aria-label="删除技能"
                >
                  <Trash2 className="h-3 w-3" />
                </button>
              </div>
            </div>
            <p className="text-slate-600 dark:text-slate-400 text-[11px] line-clamp-2 mb-2">
              {s.description || '无详细描述'}
            </p>
            <div className="flex items-center justify-between text-[10px] text-slate-400">
              <span>创建: {s.created_at?.slice(0, 10)}</span>
              <div className="flex items-center gap-1.5">
                <button type="button" className="text-blue-600 hover:underline" onClick={() => onEditScriptSkill(s)}>编辑</button>
                <button type="button" className="text-blue-600 hover:underline" onClick={() => onPackageDraft(s)}>生成技能包草稿</button>
                <button
                  type="button"
                  onClick={() => onInspectScriptSkill(s)}
                  className="px-1.5 py-0.5 rounded border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800 text-[10px] cursor-pointer"
                >
                  源码
                </button>
                <button
                  type="button"
                  onClick={() => onRunScriptSkill(s.name)}
                  className="px-2 py-0.5 rounded bg-blue-50 dark:bg-blue-950 text-blue-600 dark:text-blue-400 hover:bg-blue-100 font-semibold cursor-pointer text-[10px]"
                >
                  聊天运行
                </button>
              </div>
            </div>
          </div>
        ))
      )}
      <section className="space-y-3 border-t border-slate-200 pt-4 dark:border-slate-800">
        <div className="flex items-center justify-between gap-2"><h3 className="text-sm font-semibold">已关联技能包</h3><button type="button" className="text-xs text-blue-600 hover:underline" onClick={() => onOpenPackages()}>管理技能包</button></div>
        <p className="text-xs text-slate-500">SKILL.md、参考资料及可选脚本组成的可共享包；可与专属脚本独立使用。</p>
        {error && <p role="alert" className="text-xs text-rose-600">{error}</p>}
        {!packages.length && !error && <p className="text-xs text-slate-400">尚未关联技能包</p>}
        {packages.map(item => <button type="button" key={item.id} className="block w-full rounded-md border border-slate-200 p-3 text-left text-xs dark:border-slate-800" onClick={() => onOpenPackages(item.id)}>{item.name}<span className="ml-2 text-slate-500">{item.install?.enabled ? '已安装' : '待安装'} · 查看与管理</span></button>)}
      </section>
    </div>
  )
}
