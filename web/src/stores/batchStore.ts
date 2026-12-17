import { create } from 'zustand'
import { authHeaders } from '../lib/auth'
import { extractApiError } from '../lib/http'
import { readSSEEvents } from '../lib/sse'

export interface LogItem {
  id: string
  time: string
  tag: 'SUCCESS' | 'FAILED' | 'INFO' | 'WARN'
  msg: string
  cost?: number
}

export interface BatchPreset {
  id: string
  service_type?: string
  title: string
  tag: string
  tag_color: string
  api_id: string
  command: string
  description: string
  filename: string
  columns: string[]
  recommended_delay: number
  sample_rows: any[]
  has_today_data?: boolean
}

export interface BatchGuidance {
  api_id: string
  rate_limit: string
  risk_level: 'NORMAL' | 'HIGH_RISK' | 'SINGLETON' | 'AI_EXPENSIVE'
  min_delay: number
  recommended_delay: number
  native_alternative?: {
    api_id: string
    name: string
    command: string
  } | null
  tip?: string | null
}

interface BatchState {
  apiId: string
  items: any[]
  fileName: string
  delaySec: number
  isDryRun: boolean
  activeTaskId: string | null
  isRunning: boolean
  isPaused: boolean
  progress: {
    current: number
    total: number
    percent: number
    success: number
    failed: number
  }
  logs: LogItem[]
  presets: BatchPreset[]
  activePresetId: string | null
  guidance: BatchGuidance | null
  highRiskConfirmed: boolean
  idempotencyKey: string | null
  failedItems: any[]
  errorMessage: string | null

  setApiId: (id: string) => void
  clearError: () => void
  setDelaySec: (sec: number) => void
  setDryRun: (dry: boolean) => void
  setHighRiskConfirmed: (confirmed: boolean) => void
  toggleDryRun: () => void
  setItems: (items: any[], fileName: string) => void
  clearItems: () => void
  loadTodayPreset: () => Promise<void>
  loadPresets: (options?: { force?: boolean }) => Promise<void>
  applyPreset: (preset: BatchPreset, loadSampleData?: boolean) => Promise<void>
  fetchGuidance: (apiId: string) => Promise<void>
  retryFailed: () => void
  addLog: (tag: LogItem['tag'], msg: string, cost?: number) => void
  clearLogs: () => void
  startBatch: () => Promise<void>
  connectSSE: (taskId: string) => void
  pauseBatch: () => Promise<void>
  resumeBatch: () => Promise<void>
  stopBatch: () => Promise<void>
}

let eventSource: { close: () => void } | null = null
let reconnectTimer: ReturnType<typeof setTimeout> | null = null
let guidanceController: AbortController | null = null
let guidanceEpoch = 0
let inFlightPresetsRequest: Promise<void> | null = null
// 每个 taskId 已处理过的事件键：后端重连时会重放全部历史事件，
// 以此避免失败项与日志被重复追加
const processedEventKeys = new Map<string, Set<string>>()
// 重试仅用于瞬时网络/服务端错误；认证、权限、任务不存在等终态不再重试
const SSE_NON_RETRYABLE_STATUS = new Set([401, 403, 404])
const SSE_TERMINAL_TASK_STATUSES = new Set(['COMPLETED', 'FAILED', 'CANCELLED', 'UNKNOWN'])
const SSE_MAX_RECONNECT_ATTEMPTS = 8

function extractBatchTargetLabel(item: Record<string, any> | null | undefined): string {
  if (!item || typeof item !== 'object') return ''
  const preferredKeys = [
    'StreamName',
    'DomainName',
    'AppName',
    'to_account',
    'To_Account',
    'GroupId',
    'UserID',
    'Account',
  ]
  for (const key of preferredKeys) {
    const val = item[key]
    if (val !== undefined && val !== null && val !== '' && typeof val !== 'object') {
      return String(val)
    }
  }
  for (const [key, val] of Object.entries(item)) {
    if (key.startsWith('_')) continue
    if (val !== undefined && val !== null && val !== '' && typeof val !== 'object') {
      return String(val)
    }
  }
  return ''
}

export const useBatchStore = create<BatchState>((set, get) => ({
  apiId: 'c2c_msg_withdraw',
  items: [],
  fileName: '',
  delaySec: 0.05,
  isDryRun: false,
  activeTaskId: null,
  isRunning: false,
  isPaused: false,
  progress: {
    current: 0,
    total: 0,
    percent: 0,
    success: 0,
    failed: 0,
  },
  logs: [],
  presets: [],
  activePresetId: null,
  guidance: null,
  highRiskConfirmed: false,
  idempotencyKey: null,
  failedItems: [],
  errorMessage: null,

  clearError: () => set({ errorMessage: null }),
  setApiId: (id: string) => {
    set({ apiId: id, activePresetId: null, highRiskConfirmed: false, idempotencyKey: null, errorMessage: null })
    get().fetchGuidance(id)
  },
  setDelaySec: (sec: number) => set({ delaySec: sec, idempotencyKey: null }),
  setDryRun: (dry: boolean) => set({ isDryRun: dry, highRiskConfirmed: false, idempotencyKey: null }),
  setHighRiskConfirmed: (confirmed: boolean) =>
    set({ highRiskConfirmed: confirmed, idempotencyKey: null }),
  toggleDryRun: () =>
    set((state) => ({ isDryRun: !state.isDryRun, idempotencyKey: null })),
  setItems: (items: any[], fileName: string) =>
    set({
      items,
      fileName,
      // The confirmation text covers the concrete target rows.  Any upload,
      // retry or history restore changes that target and requires a fresh
      // acknowledgement before a destructive batch can be submitted.
      highRiskConfirmed: false,
      idempotencyKey: null,
      failedItems: [],
      progress: { current: 0, total: items.length, percent: 0, success: 0, failed: 0 },
    }),

  clearItems: () =>
    set({
      items: [],
      fileName: '',
      highRiskConfirmed: false,
      idempotencyKey: null,
      failedItems: [],
      progress: { current: 0, total: 0, percent: 0, success: 0, failed: 0 },
    }),

  loadPresets: async (options) => {
    if (!options?.force && get().presets.length > 0) return
    if (!options?.force && inFlightPresetsRequest) return inFlightPresetsRequest
    const reqPromise = (async () => {
      try {
        const res = await fetch('/api/batch/presets')
        const json = await res.json()
        if (json.status === 'success') {
          set({ presets: json.data })
        }
      } catch (e: any) {
        console.warn('Failed to load batch presets:', e)
      } finally {
        if (inFlightPresetsRequest === reqPromise) {
          inFlightPresetsRequest = null
        }
      }
    })()
    inFlightPresetsRequest = reqPromise
    return reqPromise
  },

  applyPreset: async (preset: BatchPreset, loadSampleData = true) => {
    set({
      apiId: preset.api_id,
      activePresetId: preset.id,
      delaySec: preset.recommended_delay,
      highRiskConfirmed: false,
      idempotencyKey: null,
      errorMessage: null,
    })
    get().fetchGuidance(preset.api_id)

    if (loadSampleData && preset.sample_rows) {
      get().setItems(preset.sample_rows, preset.filename)
      get().addLog(
        'SUCCESS',
        `已载入预设「${preset.title}」的演示样本 (${preset.sample_rows.length} 条记录)`
      )
    }
  },

  fetchGuidance: async (apiId: string) => {
    guidanceController?.abort()
    const controller = new AbortController()
    guidanceController = controller
    const epoch = ++guidanceEpoch
    try {
      const res = await fetch(`/api/batch/guidance/${apiId}`, { signal: controller.signal })
      if (!res.ok) return
      const json = await res.json()
      if (controller.signal.aborted || epoch !== guidanceEpoch || get().apiId !== apiId) return
      if (json.status === 'success') {
        const g: BatchGuidance = json.data
        set({ guidance: g })
        if (g.min_delay && get().delaySec < g.min_delay) {
          set({ delaySec: g.recommended_delay })
          get().addLog(
            'WARN',
            `根据官方文档频控限制，已自动将执行间隔保护性调整为 ${g.recommended_delay}s`
          )
        }
      }
    } catch (e: any) {
      if (e?.name !== 'AbortError') console.warn('Failed to load guidance:', e)
    } finally {
      if (guidanceController === controller) guidanceController = null
    }
  },

  retryFailed: () => {
    const { failedItems, fileName } = get()
    if (failedItems.length === 0) return
    const retryFileName = fileName
      ? `${fileName.replace(/(_failed_retry)?(\.csv|\.json)?$/, '')}_failed_retry.csv`
      : 'failed_retry.csv'
    const count = failedItems.length
    get().setItems(failedItems, retryFileName)
    get().addLog(
      'WARN',
      `已自动提取 ${count} 条失败记录载入待执行区，可检查后直接点击「启动批处理」重试`
    )
  },

  addLog: (tag, msg, cost) => {
    const now = new Date()
    const time =
      now.toTimeString().split(' ')[0] +
      '.' +
      String(now.getMilliseconds()).padStart(3, '0')
    const item: LogItem = {
      id: Math.random().toString(36).substring(2, 9),
      time,
      tag,
      msg,
      cost,
    }
    set((state) => ({ logs: [...state.logs.slice(-200), item] }))
  },

  clearLogs: () => set({ logs: [] }),

  loadTodayPreset: async () => {
    const firstPreset = get().presets[0]
    if (firstPreset) {
      await get().applyPreset(firstPreset, true)
    }
  },

  startBatch: async () => {
    const { items, apiId, delaySec, isDryRun, guidance, highRiskConfirmed, isRunning } = get()
    if (isRunning || items.length === 0) return
    const isHighRisk = !isDryRun && guidance?.risk_level === 'HIGH_RISK'
    if (isHighRisk && !highRiskConfirmed) {
      const msg = '该接口属于高危操作，请先勾选确认框并核对目标范围。'
      set({ errorMessage: msg })
      get().addLog('WARN', msg)
      return
    }

    const idempotencyKey =
      get().idempotencyKey ||
      (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(36).slice(2)}`)
    set({
      isRunning: true,
      isPaused: false,
      errorMessage: null,
      idempotencyKey,
      failedItems: [],
      progress: { current: 0, total: items.length, percent: 0, success: 0, failed: 0 },
    })
    get().addLog(
      'INFO',
      `启动批量${isDryRun ? '【预览演练】' : ''}任务，目标接口: ${apiId}，总记录: ${items.length} 条`
    )

    try {
      const res = await fetch('/api/batch/create', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': idempotencyKey },
        body: JSON.stringify({
          api_id: apiId,
          items,
          delay_sec: delaySec,
          dry_run: isDryRun,
          confirm_high_risk: isHighRisk && highRiskConfirmed,
          approved_high_risk_paths: isHighRisk && highRiskConfirmed ? [apiId] : [],
        }),
      })
      if (!res.ok) {
        const msg = await extractApiError(res, '创建批处理任务失败')
        set({ isRunning: false, errorMessage: msg })
        get().addLog('FAILED', msg)
        return
      }
      const json = await res.json()
      if (json.status === 'success') {
        set({ activeTaskId: json.task_id, idempotencyKey: null, errorMessage: null })
        get().connectSSE(json.task_id)
      } else {
        const msg = json.detail || json.message || '创建批处理任务失败'
        set({ isRunning: false, errorMessage: msg })
        get().addLog('FAILED', msg)
      }
    } catch (e: any) {
      const msg = '请求失败: ' + (e?.message || '网络连接失败')
      set({ isRunning: false, errorMessage: msg })
      get().addLog('FAILED', msg)
    }
  },

  connectSSE: (taskId: string) => {
    const startStream = (attempt: number) => {
      if (reconnectTimer) {
        clearTimeout(reconnectTimer)
        reconnectTimer = null
      }
      if (eventSource) eventSource.close()
      const controller = new AbortController()
      const source = {
        close: () => {
          controller.abort()
          if (reconnectTimer) {
            clearTimeout(reconnectTimer)
            reconnectTimer = null
          }
        },
      }
      eventSource = source
      let terminal = false
      const isCurrentSource = () => eventSource === source && get().activeTaskId === taskId
      const stopStream = () => {
        source.close()
        if (eventSource === source) eventSource = null
        processedEventKeys.delete(taskId)
      }
      const scheduleReconnectOrSync = async () => {
        if (!isCurrentSource() || terminal) return
        try {
          const statusRes = await fetch(`/api/batch/${taskId}`, {
            headers: authHeaders(),
            signal: controller.signal,
          })
          if (statusRes.ok) {
            const statusJson = await statusRes.json()
            const taskStatus = String(statusJson?.data?.status || statusJson?.status || '').toUpperCase()
            if (SSE_TERMINAL_TASK_STATUSES.has(taskStatus)) {
              terminal = true
              set({ isRunning: false, isPaused: false })
              get().addLog(
                taskStatus === 'COMPLETED' ? 'INFO' : 'WARN',
                `任务已同步为终态: ${taskStatus}`
              )
              stopStream()
              return
            }
          }
        } catch (err: any) {
          if (err?.name === 'AbortError' || !isCurrentSource()) return
        }
        if (attempt >= SSE_MAX_RECONNECT_ATTEMPTS) {
          set({
            isRunning: false,
            errorMessage: '实时状态流多次重连失败，请在历史台账中核查最终执行结果',
          })
          get().addLog('FAILED', 'SSE 重连次数已达上限，请刷新或在历史台账核对任务状态')
          stopStream()
          return
        }
        const delayMs = Math.min(1000 * 2 ** attempt, 10_000)
        reconnectTimer = setTimeout(() => {
          reconnectTimer = null
          if (eventSource === source && get().activeTaskId === taskId && get().isRunning) {
            startStream(attempt + 1)
          }
        }, delayMs)
      }

      fetch(`/api/batch/${taskId}/events`, { headers: authHeaders(), signal: controller.signal })
        .then(async (response) => {
          if (!response.ok || !response.body) {
            if (SSE_NON_RETRYABLE_STATUS.has(response.status)) {
              set({ isRunning: false, errorMessage: `SSE 连接失败 (${response.status})，已停止自动重试` })
              get().addLog('FAILED', `SSE 连接失败 (${response.status})，已停止自动重试`)
              stopStream()
              return
            }
            throw new Error(`SSE 连接失败 (${response.status})`)
          }
          for await (const { data: rawData } of readSSEEvents(response.body)) {
            if (!isCurrentSource()) break
            if (!rawData) continue
            const seen = processedEventKeys.get(taskId) ?? new Set<string>()
            processedEventKeys.set(taskId, seen)
            try {
              const { type, data } = JSON.parse(rawData)
              if (type === 'start') {
                if (!seen.has('start')) {
                  seen.add('start')
                  get().addLog('INFO', `批次 [${data.task_id}] 正式开始执行...`)
                }
              } else if (type === 'progress') {
                set({
                  progress: {
                    current: data.current,
                    total: data.total,
                    percent: data.percent,
                    success: data.success,
                    failed: data.failed,
                  },
                })
                const eventKey = `progress:${data.current}:${data.is_ok ? 1 : 0}`
                if (!seen.has(eventKey)) {
                  seen.add(eventKey)
                  if (!data.is_ok && data.item) {
                    set((state) => ({
                      failedItems: [
                        ...state.failedItems,
                        { ...data.item, _status: undefined, _err_code: undefined, _err_info: undefined, _cost_ms: undefined },
                      ],
                    }))
                  }
                  const target = extractBatchTargetLabel(data.item)
                  get().addLog(
                    data.is_ok ? 'SUCCESS' : 'FAILED',
                    `[${data.current}/${data.total}] Target: ${target} | Code: ${data.err_code}`,
                    data.cost_ms
                  )
                }
              } else if (type === 'complete' || type === 'error') {
                terminal = true
                set({ isRunning: false })
                get().addLog(
                  type === 'complete' ? 'INFO' : 'FAILED',
                  type === 'complete'
                    ? `🎉 批量完成！成功: ${data.success} | 失败: ${data.failed}`
                    : `任务错误: ${data.message}`
                )
                stopStream()
                break
              }
            } catch (error) {
              console.warn('Invalid batch SSE payload', error)
            }
          }
          if (!terminal && isCurrentSource()) {
            await scheduleReconnectOrSync()
          }
        })
        .catch((error: any) => {
          if (error?.name === 'AbortError' || !isCurrentSource() || terminal) return
          void scheduleReconnectOrSync()
        })
    }

    startStream(0)
  },

  pauseBatch: async () => {
    const { activeTaskId } = get()
    if (!activeTaskId) return
    const response = await fetch(`/api/batch/${activeTaskId}/pause`, { method: 'POST', headers: authHeaders() })
    if (!response.ok) {
      throw new Error(await extractApiError(response, `暂停任务失败 (${response.status})`))
    }
    const result = await response.json().catch(() => ({}))
    if (result.status !== 'success') {
      throw new Error(result.detail || `暂停任务失败 (${response.status})`)
    }
    set({ isPaused: true })
    get().addLog('WARN', '批量任务已暂停')
  },

  resumeBatch: async () => {
    const { activeTaskId } = get()
    if (!activeTaskId) return
    const response = await fetch(`/api/batch/${activeTaskId}/resume`, { method: 'POST', headers: authHeaders() })
    if (!response.ok) {
      throw new Error(await extractApiError(response, `继续任务失败 (${response.status})`))
    }
    const result = await response.json().catch(() => ({}))
    if (result.status !== 'success') {
      throw new Error(result.detail || `继续任务失败 (${response.status})`)
    }
    set({ isPaused: false })
    get().addLog('INFO', '批量任务继续执行')
  },

  stopBatch: async () => {
    const { activeTaskId } = get()
    if (!activeTaskId) return
    if (!confirm('确定要终止当前批处理任务吗？')) return
    try {
      const response = await fetch(`/api/batch/${activeTaskId}/stop`, { method: 'POST', headers: authHeaders() })
      if (!response.ok) {
        throw new Error(await extractApiError(response, '后端未确认任务终止'))
      }
      const result = await response.json()
      if (!['CANCELLED', 'COMPLETED', 'FAILED'].includes(result.task_status)) {
        throw new Error(result.detail || '后端未确认任务终止')
      }
      set({ isRunning: result.task_status === 'RUNNING' })
      if (eventSource) {
        eventSource.close()
        eventSource = null
      }
      processedEventKeys.delete(activeTaskId)
      get().addLog('WARN', '批量任务已被用户强制终止')
    } catch (error: any) {
      set({ errorMessage: `终止任务失败: ${error.message}` })
      get().addLog('FAILED', `终止任务失败: ${error.message}`)
    }
  },
}))
