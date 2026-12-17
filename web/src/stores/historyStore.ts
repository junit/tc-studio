import { create } from 'zustand'
import { extractApiError } from '@/lib/http'

const HISTORY_DETAIL_PAGE_SIZE = 5000
const HISTORY_DETAIL_MAX_PAGES = 20

export interface HistoryItem {
  task_id: string
  api_id: string
  api_name?: string
  service_type?: string
  total: number
  success: number
  failed: number
  duration_sec: number
  status: string
  created_at: string
  result_count?: number
  result_offset?: number
  result_limit?: number
  result_total?: number
  result_has_more?: boolean
  results?: any[]
}

interface HistoryState {
  historyList: HistoryItem[]
  selectedTask: HistoryItem | null
  isLoading: boolean
  hasLoaded: boolean
  lastFetchedAt: number
  isDetailLoading: boolean

  fetchHistory: (options?: { force?: boolean; ifStaleMs?: number }) => Promise<void>
  fetchDetail: (taskId: string, loadAll?: boolean) => Promise<void>
  clearSelected: () => void
  deleteHistory: (taskId: string) => Promise<boolean>
  batchDeleteHistory: (taskIds: string[]) => Promise<{ deletedIds: string[]; skippedActiveIds: string[] } | null>
  clearAllHistory: () => Promise<boolean>
}

export const useHistoryStore = create<HistoryState>((set, get) => {
  let detailAbortController: AbortController | null = null
  let inFlightHistoryRequest: Promise<void> | null = null

  return {
    historyList: [],
    selectedTask: null,
    isLoading: false,
    hasLoaded: false,
    lastFetchedAt: 0,
    isDetailLoading: false,

  fetchHistory: async (options) => {
    const state = get()
    if (
      !options?.force
      && options?.ifStaleMs
      && state.hasLoaded
      && Date.now() - state.lastFetchedAt < options.ifStaleMs
    ) {
      return
    }
    if (!options?.force && inFlightHistoryRequest) {
      return inFlightHistoryRequest
    }
    const reqPromise = (async () => {
      set({ isLoading: true })
      try {
        const res = await fetch('/api/history')
        const json = await res.json()
        if (json.status === 'success') {
          set({
            historyList: json.data || [],
            isLoading: false,
            hasLoaded: true,
            lastFetchedAt: Date.now(),
          })
        } else {
          set({ isLoading: false, hasLoaded: true })
        }
      } catch (e) {
        console.error('Fetch history failed', e)
        set({ isLoading: false, hasLoaded: true })
      } finally {
        if (inFlightHistoryRequest === reqPromise) {
          inFlightHistoryRequest = null
        }
      }
    })()
    inFlightHistoryRequest = reqPromise
    return reqPromise
  },

    fetchDetail: async (taskId: string, loadAll = false) => {
      // A newly selected history item supersedes an in-flight detail request.
      detailAbortController?.abort()
      const controller = new AbortController()
      detailAbortController = controller
      set({ isDetailLoading: true })

      try {
        const pageSize = HISTORY_DETAIL_PAGE_SIZE
        let offset = 0
        let detail: HistoryItem | null = null
        const maxPages = loadAll ? HISTORY_DETAIL_MAX_PAGES : 1

        for (let pageNumber = 0; pageNumber < maxPages; pageNumber += 1) {
          const query = loadAll ? `?offset=${offset}&limit=${pageSize}` : ''
          const res = await fetch(`/api/history/${taskId}${query}`, { signal: controller.signal })
          // AbortController cancellation can race a response that already
          // resolved, so check ownership before allowing stale data to win.
          if (controller.signal.aborted || detailAbortController !== controller) return

          const json = await res.json()
          if (controller.signal.aborted || detailAbortController !== controller) return
          if (json.status !== 'success') return

          const page = json.data as HistoryItem
          const results = Array.isArray(page.results) ? page.results : []
          detail = detail
            ? { ...detail, ...page, results: [...(detail.results || []), ...results] }
            : { ...page, results }

          if (!loadAll || !page.result_has_more) break
          offset += results.length || pageSize
        }

        if (detailAbortController === controller) set({ selectedTask: detail })
      } catch (e) {
        if (!controller.signal.aborted) console.error('Fetch detail failed', e)
      } finally {
        if (detailAbortController === controller) {
          detailAbortController = null
          set({ isDetailLoading: false })
        }
      }
    },

  deleteHistory: async (taskId: string) => {
    try {
      const res = await fetch(`/api/history/${taskId}`, { method: 'DELETE' })
      if (!res.ok) {
        console.error('Delete history failed:', await extractApiError(res, `HTTP ${res.status}`))
        return false
      }
      const json = await res.json()
      if (json.status === 'success') {
        set((state) => ({
          historyList: state.historyList.filter((h) => h.task_id !== taskId),
          selectedTask: state.selectedTask?.task_id === taskId ? null : state.selectedTask,
        }))
        return true
      }
    } catch (e) {
      console.error('Delete history failed', e)
    }
    return false
  },

  batchDeleteHistory: async (taskIds: string[]) => {
    const uniqueIds = Array.from(new Set(taskIds.filter(Boolean)))
    if (uniqueIds.length === 0) return { deletedIds: [], skippedActiveIds: [] }
    try {
      const res = await fetch('/api/history/batch-delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ task_ids: uniqueIds }),
      })
      if (!res.ok) {
        console.error('Batch delete history failed:', await extractApiError(res, `HTTP ${res.status}`))
        return null
      }
      const json = await res.json()
      const deletedIds: string[] = Array.isArray(json.deleted_ids) ? json.deleted_ids : []
      const skippedActiveIds: string[] = Array.isArray(json.skipped_active_ids) ? json.skipped_active_ids : []
      const deletedSet = new Set(deletedIds)
      set((state) => ({
        historyList: state.historyList.filter((h) => !deletedSet.has(h.task_id)),
        selectedTask: state.selectedTask && deletedSet.has(state.selectedTask.task_id) ? null : state.selectedTask,
      }))
      return { deletedIds, skippedActiveIds }
    } catch (e) {
      console.error('Batch delete history failed', e)
    }
    return null
  },

  clearAllHistory: async () => {
    try {
      const res = await fetch('/api/history', { method: 'DELETE' })
      if (!res.ok) {
        console.error('Clear all history failed:', await extractApiError(res, `HTTP ${res.status}`))
        return false
      }
      const json = await res.json()
      if (json.status === 'success') {
        set({ historyList: [], selectedTask: null })
        await get().fetchHistory({ force: true })
        return true
      }
    } catch (e) {
      console.error('Clear all history failed', e)
    }
    return false
  },

    clearSelected: () => {
      detailAbortController?.abort()
      detailAbortController = null
      set({ selectedTask: null, isDetailLoading: false })
    },
  }
})
