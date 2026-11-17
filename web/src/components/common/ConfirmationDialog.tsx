import { useEffect, useId, useRef } from 'react'
import { createPortal } from 'react-dom'
import { Button } from '@/components/ui/button'

type Props = { title: string; description: string; confirmLabel: string; busy?: boolean; destructive?: boolean; onConfirm: () => void; onCancel: () => void }

/** Native modal provides focus containment, Escape handling and top-layer stacking. */
export function ConfirmationDialog({ title, description, confirmLabel, busy = false, destructive = false, onConfirm, onCancel }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const cancel = useRef<HTMLButtonElement>(null)
  const id = useId()
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null
    dialog.current?.showModal()
    cancel.current?.focus()
    return () => { dialog.current?.close(); if (previous?.isConnected) previous.focus() }
  }, [])
  return createPortal(<dialog ref={dialog} aria-labelledby={`${id}-title`} aria-describedby={`${id}-description`}
    onCancel={event => { event.preventDefault(); if (!busy) onCancel() }}
    className="m-auto w-[min(28rem,calc(100vw-2rem))] rounded-lg border border-slate-200 bg-white p-6 text-slate-900 shadow-lg backdrop:bg-slate-950/50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100">
    <h2 id={`${id}-title`} className="text-lg font-semibold">{title}</h2>
    <p id={`${id}-description`} className="mt-3 whitespace-pre-line text-sm leading-6 text-slate-600 dark:text-slate-400">{description}</p>
    <div className="mt-6 flex flex-wrap justify-end gap-2">
      <Button type="button" ref={cancel} variant="outline" disabled={busy} onClick={onCancel}>取消</Button>
      <Button type="button" variant={destructive ? 'destructive' : 'default'} disabled={busy} onClick={onConfirm}>{busy ? '处理中…' : confirmLabel}</Button>
    </div>
  </dialog>, document.body)
}
