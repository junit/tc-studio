import { useRef, useState } from 'react'
import { EditorView } from '@uiw/react-codemirror'
import { Button } from '@/components/ui/button'
import { MarkdownView } from './MarkdownView'
import { CodeEditor } from './CodeEditor'

type Props = { value: string; onChange: (value: string) => void; disabled?: boolean; label?: string }
const formats = [
  { label: '标题', before: '## ', after: '', sample: '标题' },
  { label: '加粗', before: '**', after: '**', sample: '重点内容' },
  { label: '列表', before: '- ', after: '', sample: '列表项' },
  { label: '链接', before: '[', after: '](https://example.com)', sample: '链接文字' },
  { label: '代码块', before: '\n```\n', after: '\n```\n', sample: '代码' },
]

export function MarkdownEditor({ value, onChange, disabled = false, label = 'SKILL.md 内容' }: Props) {
  const [mode, setMode] = useState('edit')
  const view = useRef<EditorView | null>(null)
  function insert(format: typeof formats[number]) {
    const editor = view.current
    if (!editor || disabled) return
    const { from, to } = editor.state.selection.main
    const selected = editor.state.sliceDoc(from, to) || format.sample
    editor.dispatch({ changes: { from, to, insert: format.before + selected + format.after },
      selection: { anchor: from + format.before.length, head: from + format.before.length + selected.length } })
    editor.focus()
  }
  return <section aria-label="Markdown 编辑器" className="overflow-hidden rounded-md border border-slate-300 dark:border-slate-700">
    <div className="flex flex-wrap items-center gap-1 border-b border-slate-200 bg-slate-50 p-2 dark:border-slate-700 dark:bg-slate-950">
      <div aria-label="编辑器显示方式" className="mr-2 flex gap-1">{[['edit', '编辑'], ['preview', '预览'], ['split', '对照']].map(([id, title]) => <Button type="button" size="sm" variant={mode === id ? 'secondary' : 'ghost'} aria-pressed={mode === id} key={id} onClick={() => setMode(id)}>{title}</Button>)}</div>
      {mode !== 'preview' && formats.map(format => <Button type="button" key={format.label} size="sm" variant="ghost" disabled={disabled} onClick={() => insert(format)}>{format.label}</Button>)}
    </div>
    <div className={mode === 'split' ? 'grid min-w-0 lg:grid-cols-2' : 'min-w-0'}>
      <div hidden={mode === 'preview'} className={mode === 'split' ? 'min-w-0 border-b border-slate-200 lg:border-b-0 lg:border-r dark:border-slate-700' : 'min-w-0'}>
        <CodeEditor value={value} onChange={onChange} filename="SKILL.md" label={label} readOnly={disabled} onCreateEditor={editor => { view.current = editor }} />
      </div>
      {mode !== 'edit' && <div aria-label="Markdown 预览" className="h-96 min-w-0 overflow-auto p-4"><MarkdownView content={value.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, '')} passive /></div>}
    </div>
  </section>
}
