import React, { useEffect, useRef } from 'react'
import type { SlashCommand } from '@/lib/slash-commands'

interface Props {
  commands: SlashCommand[]
  selectedIndex: number
  loading: boolean
  error: string
  onSelect: (command: SlashCommand) => void
  onHover: (index: number) => void
}

export const SlashCommandMenu: React.FC<Props> = ({ commands, selectedIndex, loading, error, onSelect, onHover }) => {
  const listRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    listRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' })
  }, [selectedIndex])
  return (
  <div className="absolute bottom-full left-2 right-2 z-50 mb-2 overflow-hidden rounded-md border border-slate-200 bg-white shadow-sm sm:left-4 sm:right-4 dark:border-slate-700 dark:bg-slate-900">
    <div className="border-b border-slate-200 px-3 py-2 text-xs text-slate-500 dark:border-slate-700">技能包与 MCP 提示 · ↑↓ 选择 · Enter / Tab 插入 · Esc 关闭</div>
    <div ref={listRef} id="agent-slash-commands" role="listbox" aria-label="可用 Slash Commands" className="max-h-64 overflow-y-auto">
      {loading ? <p role="status" className="px-3 py-3 text-sm text-slate-500">正在读取可用命令…</p>
        : error ? <p role="alert" className="px-3 py-3 text-sm text-rose-600">{error}</p>
        : commands.length === 0 ? <p role="status" className="px-3 py-3 text-sm text-slate-500">没有匹配命令。请先关联并启用技能包，或同步 MCP 提示目录。</p>
        : commands.map((command, index) => (
          <button key={command.id} id={`slash-command-${index}`} type="button" role="option" aria-selected={index === selectedIndex}
            onMouseDown={event => event.preventDefault()} onMouseEnter={() => onHover(index)} onClick={() => onSelect(command)}
            className={`block w-full px-3 py-2 text-left text-sm ${index === selectedIndex ? 'bg-slate-100 dark:bg-slate-800' : 'hover:bg-slate-50 dark:hover:bg-slate-800'}`}>
            <span className="flex items-baseline justify-between gap-3"><span className="break-all font-mono text-slate-900 dark:text-slate-100">{command.token}</span><span className="shrink-0 text-xs text-slate-500">{command.kind === 'skill' ? '技能包' : 'MCP 提示'}</span></span>
            <span className="mt-1 block line-clamp-2 text-xs text-slate-500">{command.description || command.name}</span>
          </button>
        ))}
    </div>
  </div>
  )
}

export const SlashCommandSelection: React.FC<{
  command: SlashCommand
  values: Record<string, string>
  onChange: (name: string, value: string) => void
  onRemove: () => void
}> = ({ command, values, onChange, onRemove }) => (
  <div className="mb-2 space-y-2 rounded-md border border-slate-200 bg-white p-3 text-sm dark:border-slate-700 dark:bg-slate-900" aria-label="本轮已选命令">
    <div className="flex items-center justify-between gap-2">
      <span className="min-w-0 break-all text-slate-700 dark:text-slate-200">{command.kind === 'skill' ? '技能包' : 'MCP 提示'} · {command.name} <span className="text-xs text-slate-500" title={command.version}>版本 {command.version.slice(0, 8)}</span></span>
      <button type="button" className="shrink-0 text-xs text-slate-500 hover:underline" onClick={onRemove}>取消命令</button>
    </div>
    {command.arguments.map(field => <label key={field.name} className="block space-y-1">
      <span className="text-xs text-slate-600 dark:text-slate-300">{field.name}{field.required ? '（必填）' : '（可选）'}</span>
      <input aria-label={`MCP 参数 ${field.name}`} required={field.required} maxLength={16384} value={values[field.name] ?? ''}
        onChange={event => onChange(field.name, event.target.value)}
        className="block w-full rounded-md border border-slate-300 bg-transparent px-2 py-1.5 text-sm outline-none focus:border-slate-500 dark:border-slate-600" />
      {field.description && <span className="block text-xs text-slate-500">{field.description}</span>}
    </label>)}
  </div>
)
