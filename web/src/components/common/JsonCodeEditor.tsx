import { lazy, Suspense } from 'react'
import type { JsonCodeEditorProps } from './JsonCodeEditorImpl'

export type { JsonCodeEditorProps }

const JsonCodeEditorImpl = lazy(() =>
  import('./JsonCodeEditorImpl').then(({ JsonCodeEditor }) => ({ default: JsonCodeEditor }))
)

export function JsonCodeEditor(props: JsonCodeEditorProps) {
  return (
    <Suspense
      fallback={
        <div className="flex min-h-24 items-center justify-center text-xs text-slate-500 dark:text-slate-400">
          JSON 编辑器加载中…
        </div>
      }
    >
      <JsonCodeEditorImpl {...props} />
    </Suspense>
  )
}
