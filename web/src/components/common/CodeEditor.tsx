import { lazy, Suspense, type ComponentProps } from 'react'

const CodeEditorImpl = lazy(() =>
  import('./CodeEditorImpl').then(({ CodeEditor }) => ({ default: CodeEditor }))
)

export function CodeEditor(props: ComponentProps<typeof CodeEditorImpl>) {
  return (
    <Suspense fallback={<div className="flex min-h-24 items-center justify-center text-sm text-slate-500 dark:text-slate-400">代码编辑器加载中…</div>}>
      <CodeEditorImpl {...props} />
    </Suspense>
  )
}
