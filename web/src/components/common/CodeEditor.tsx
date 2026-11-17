import { useEffect, useMemo, useRef, useState } from 'react'
import CodeMirror, { EditorView } from '@uiw/react-codemirror'
import { openSearchPanel, search } from '@codemirror/search'
import { EditorState, type Extension } from '@codemirror/state'
import { Button } from '@/components/ui/button'
import { useThemeStore } from '@/stores/themeStore'
import { editorLanguage } from '@/lib/editor-languages'

type Props = {
  value: string; filename: string; label?: string; onChange?: (value: string) => void
  readOnly?: boolean; height?: string; onCreateEditor?: (view: EditorView) => void
}

const typography = EditorView.theme({
  '&': { fontSize: '13px' },
  '.cm-scroller': { fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace', lineHeight: '1.7' },
  '.cm-content': { padding: '12px 0' },
  '.cm-panels input': { maxWidth: '100%' },
})
const searchAtTop = search({ top: true })
const phrases = EditorState.phrases.of({
  Find: '查找', Replace: '替换', next: '下一个', previous: '上一个', all: '全选匹配项',
  'match case': '区分大小写', regexp: '正则表达式', 'by word': '全词匹配', replace: '替换', 'replace all': '全部替换',
  close: '关闭查找', 'Go to line': '跳转到行', go: '跳转', 'current match': '当前匹配项', 'on line': '所在行',
  'replaced match on line $': '已替换第 $ 行的匹配项', 'replaced $ matches': '已替换 $ 个匹配项',
})

/** Shared CodeMirror 6 surface for editable Markdown and read-only package source. */
export function CodeEditor({ value, filename, label = filename, onChange, readOnly = false, height = '24rem', onCreateEditor }: Props) {
  const isDark = useThemeStore(state => state.isDark)
  const editor = useRef<EditorView | null>(null)
  const [language, setLanguage] = useState<Extension>([])
  const [wrap, setWrap] = useState(/\.(md|markdown)$/i.test(filename))
  const [notice, setNotice] = useState('')
  const [completionEnabled, setCompletionEnabled] = useState(!readOnly)
  // Keep completion state once installed: pending CodeMirror callbacks can
  // outlive a temporary read-only transition while a form is saving.
  useEffect(() => { if (!readOnly) setCompletionEnabled(true) }, [readOnly])
  const generation = useRef(0)
  const copying = useRef(false)
  useEffect(() => {
    const at = ++generation.current
    setLanguage([]); setNotice('')
    void editorLanguage(filename).then(value => { if (at === generation.current) setLanguage(value) })
      .catch(() => { if (at === generation.current) setNotice('语法高亮加载失败，仍可查看和编辑原文。') })
    return () => { generation.current++ }
  }, [filename])
  const extensions = useMemo(() => [language, typography, searchAtTop, phrases,
    EditorView.contentAttributes.of({ 'aria-label': label }), ...(wrap ? [EditorView.lineWrapping] : []),
  ], [language, label, wrap])
  async function copy() {
    if (copying.current) return
    const at = generation.current
    copying.current = true
    try { await navigator.clipboard.writeText(value); if (at === generation.current) setNotice('已复制') }
    catch { if (at === generation.current) setNotice('无法访问剪贴板，请选中文本后复制。') }
    finally { copying.current = false }
  }
  return <section aria-label={readOnly ? '文件源码' : '源码编辑器'} className="min-w-0 overflow-hidden">
    <div className="flex flex-wrap items-center justify-end gap-1 border-b border-slate-200 px-2 py-1 dark:border-slate-700">
      {notice && <span role="status" className="mr-auto text-xs text-slate-500 dark:text-slate-400">{notice}</span>}
      <Button type="button" size="sm" variant="ghost" onClick={() => { if (editor.current) openSearchPanel(editor.current) }}>查找{readOnly ? '' : '与替换'}</Button>
      <Button type="button" size="sm" variant="ghost" aria-pressed={wrap} onClick={() => setWrap(value => !value)}>自动换行</Button>
      <Button type="button" size="sm" variant="ghost" onClick={() => void copy()}>复制</Button>
    </div>
    <CodeMirror value={value} onChange={onChange} theme={isDark ? 'dark' : 'light'} height={height}
      aria-label={label} extensions={extensions} editable={!readOnly} readOnly={readOnly} indentWithTab={!readOnly}
      onCreateEditor={view => { editor.current = view; onCreateEditor?.(view) }}
      basicSetup={{ lineNumbers: true, foldGutter: true, bracketMatching: true, highlightSelectionMatches: true,
        searchKeymap: true, highlightActiveLine: !readOnly, highlightActiveLineGutter: !readOnly, autocompletion: completionEnabled }} />
  </section>
}
