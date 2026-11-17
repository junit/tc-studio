/** Shared by model settings and extension management. Keep the product's dialog scale in one place. */
export const dialogStyles = {
  shell: 'm-auto h-dvh max-h-dvh w-screen max-w-none overflow-hidden border border-slate-200 bg-white p-0 text-slate-900 backdrop:bg-slate-950/50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-100 sm:h-[min(780px,92dvh)] sm:max-h-[92dvh] sm:w-[min(960px,calc(100vw-3rem))] sm:rounded-lg',
  header: 'flex shrink-0 items-start justify-between gap-4 border-b border-slate-200 px-5 py-4 dark:border-slate-800 sm:px-6',
  title: 'text-lg font-semibold outline-none',
  subtitle: 'mt-1 text-sm text-slate-500 dark:text-slate-400',
  close: 'cursor-pointer rounded-md p-2 text-slate-500 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-blue-500 disabled:cursor-default disabled:opacity-40 dark:hover:bg-slate-800',
  content: 'min-h-0 min-w-0 flex-1 overflow-y-auto p-5 sm:p-6',
  footer: 'shrink-0 border-t border-slate-200 px-5 py-4 dark:border-slate-800 sm:px-6',
}
