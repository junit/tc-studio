import type {
  Dispatch,
  MutableRefObject,
  SetStateAction,
} from 'react'
import { getAccessToken } from '@/lib/auth'
import { readSSEEvents } from '@/lib/sse'
import {
  closePendingQuestions,
  interactionsFromMetadata,
  receiveQuestion,
  resolveQuestionInList,
  upsertQuestion,
} from '@/lib/agent-questions'
import type {
  ActiveRunSummary,
  ChatMessage,
} from './types'
import { executionStatus } from './runUtils'

type ActiveRunsMap = Record<string, ActiveRunSummary>

function applyChunkDeltaToMessage(
  msg: ChatMessage,
  thoughtDelta: string,
  contentDelta: string,
): ChatMessage {
  const updated: ChatMessage = { ...msg }
  if (thoughtDelta) {
    updated.thought = (updated.thought || '') + thoughtDelta
    if (!contentDelta) updated.streamStatus = 'thinking'
  }
  if (contentDelta) {
    let text = contentDelta
    updated.streamStatus = 'answering'
    if (updated.codeBlocks) {
      updated.codeBlocks = updated.codeBlocks.map((code) =>
        code.status === 'running' ? { ...code, status: 'success' as const } : code
      )
    }
    if (text.includes('<think>')) {
      const thinkMatch = text.match(/<think>([\s\S]*?)(?:<\/think>|$)/i)
      if (thinkMatch) {
        const extracted = thinkMatch[1].trim()
        if (extracted) {
          updated.thought = (updated.thought ? updated.thought + '\n\n' : '') + extracted
        }
        text = text.replace(/<think>[\s\S]*?(?:<\/think>|$)/gi, '').trim()
      }
    }
    updated.content = (updated.content || '') + text
  }
  return updated
}

interface UseAgentRunOptions {
  abortControllerRef: MutableRefObject<AbortController | null>
  botSwitchAbortRef?: MutableRefObject<AbortController | null>
  isHistoryLoadingRef?: MutableRefObject<boolean>
  requestEpochRef: MutableRefObject<number>
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  setIsGenerating: Dispatch<SetStateAction<boolean>>
  setIsLoadingHistory?: Dispatch<SetStateAction<boolean>>
  setHistoryLoadError?: Dispatch<SetStateAction<string | null>>
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>
  setActiveRunsMap: Dispatch<SetStateAction<ActiveRunsMap>>
  markActiveRunChange: (botId: string) => void
  lastTerminalRunRef: MutableRefObject<Record<string, string>>
  fetchActiveRuns: () => Promise<void>
  scheduleStreamRecovery: (botId: string, epoch: number) => void
  cancelStreamRecovery: () => void
  fetchBotFiles: (botId?: string, requestEpoch?: number) => Promise<void>
  loadBotDetails: (botId: string, requestEpoch?: number) => Promise<void>
  fetchBots: () => Promise<void>
  historyRequestSequenceRef: MutableRefObject<number>
  historyRetryTimerRef: MutableRefObject<ReturnType<typeof setTimeout> | null>
  invalidateHistoryRequests: (resetRecovery?: boolean) => void
  userScrolledUpRef: MutableRefObject<boolean>
  messagesContainerRef: MutableRefObject<HTMLDivElement | null>
  revokeDetachedPreviewUrls: (
    nextMessages: Array<{ attachments?: ChatMessage['attachments'] }>,
  ) => void
  setShowScrollBottom: Dispatch<SetStateAction<boolean>>
  setHasMoreHistory: Dispatch<SetStateAction<boolean>>
  setTotalHistoryCount: Dispatch<SetStateAction<number>>
}

export function useAgentRun({
  abortControllerRef,
  botSwitchAbortRef,
  isHistoryLoadingRef,
  requestEpochRef,
  isCurrentBotRequest,
  setIsGenerating,
  setIsLoadingHistory,
  setHistoryLoadError,
  setMessages,
  setActiveRunsMap,
  markActiveRunChange,
  lastTerminalRunRef,
  fetchActiveRuns,
  scheduleStreamRecovery,
  cancelStreamRecovery,
  fetchBotFiles,
  loadBotDetails,
  fetchBots,
  historyRequestSequenceRef,
  historyRetryTimerRef,
  invalidateHistoryRequests,
  userScrolledUpRef,
  messagesContainerRef,
  revokeDetachedPreviewUrls,
  setShowScrollBottom,
  setHasMoreHistory,
  setTotalHistoryCount,
}: UseAgentRunOptions) {
  const consumeSSEStream = async (
    response: Response,
    assistantMsgId: string,
    botId: string,
    controller: AbortController,
    expectedRunId?: string,
  ) => {
    const body = response.body
    const requestEpoch = requestEpochRef.current
    const requestToken = getAccessToken()
    let terminalEventReceived = false
    let terminalFailed = false
    let streamRunId = expectedRunId
    let replacedRun = false
    let pendingThoughtDelta = ''
    let pendingContentDelta = ''
    let rafHandle: number | ReturnType<typeof setTimeout> | null = null

    const cancelScheduledFlush = () => {
      if (rafHandle === null) return
      if (typeof cancelAnimationFrame === 'function' && typeof rafHandle === 'number') {
        cancelAnimationFrame(rafHandle)
      } else if (typeof clearTimeout === 'function') {
        clearTimeout(rafHandle as ReturnType<typeof setTimeout>)
      }
      rafHandle = null
    }

    const flushPendingChunks = () => {
      cancelScheduledFlush()
      if (!pendingThoughtDelta && !pendingContentDelta) return
      if (abortControllerRef.current !== controller || !isCurrentBotRequest(botId, requestEpoch)
        || requestToken !== getAccessToken()) {
        pendingThoughtDelta = ''
        pendingContentDelta = ''
        return
      }
      const thoughtDelta = pendingThoughtDelta
      const contentDelta = pendingContentDelta
      pendingThoughtDelta = ''
      pendingContentDelta = ''
      setMessages((prev) =>
        prev.map((msg) => (msg.id === assistantMsgId ? applyChunkDeltaToMessage(msg, thoughtDelta, contentDelta) : msg))
      )
    }

    const scheduleChunkFlush = () => {
      if (rafHandle !== null) return
      if (typeof requestAnimationFrame === 'function') {
        rafHandle = requestAnimationFrame(() => {
          rafHandle = null
          flushPendingChunks()
        })
      } else if (typeof setTimeout === 'function') {
        rafHandle = setTimeout(() => {
          rafHandle = null
          flushPendingChunks()
        }, 16)
      } else {
        flushPendingChunks()
      }
    }

    if (!body) throw new Error('无法读取响应流')

    try {
      for await (const { event: currentEvent, data: rawData } of readSSEEvents(body)) {
        if (abortControllerRef.current !== controller || !isCurrentBotRequest(botId, requestEpoch)
          || requestToken !== getAccessToken()) return
        if (!rawData) continue

        try {
          const parsed = JSON.parse(rawData)
          const payload = parsed.run || parsed
          if (typeof payload.run_id === 'string') {
            if (streamRunId && streamRunId !== payload.run_id) {
              replacedRun = true
              return
            }
            streamRunId = payload.run_id
          }
          if (currentEvent === 'thought_chunk') {
            const delta = payload.delta || ''
            if (delta) {
              pendingThoughtDelta += delta
              scheduleChunkFlush()
            }
            continue
          }
          if (currentEvent === 'chunk') {
            const delta = payload.delta || ''
            if (delta) {
              pendingContentDelta += delta
              scheduleChunkFlush()
            }
            continue
          }

          flushPendingChunks()

          const terminalStatus = currentEvent === 'sync' ? payload.status : currentEvent
          const isTerminalEvent = terminalStatus === 'done' || terminalStatus === 'error' || terminalStatus === 'stopped'
          if (isTerminalEvent) {
            terminalEventReceived = true
            terminalFailed = terminalStatus === 'error' || terminalStatus === 'stopped'
              || payload.status === 'error' || payload.status === 'stopped'
            if (streamRunId) lastTerminalRunRef.current[botId] = streamRunId
          }

          markActiveRunChange(botId)
          setActiveRunsMap((prev) => {
            if (isTerminalEvent) {
              if (!prev[botId] || (streamRunId && prev[botId].run_id !== streamRunId
                && prev[botId].run_id !== `run-${assistantMsgId}`)) return prev
              const next = { ...prev }
              delete next[botId]
              return next
            }
            if (currentEvent === 'sync') {
              return {
                ...prev,
                [botId]: {
                  run_id: payload.run_id || prev[botId]?.run_id || '',
                  bot_id: botId,
                  status: 'running',
                  stream_status: payload.stream_status || 'thinking',
                  start_time: payload.start_time,
                  current_step: payload.current_step || 1,
                  user_message: payload.user_message || prev[botId]?.user_message || '',
                  pending_approval: payload.pending_approval !== undefined
                    ? payload.pending_approval
                    : prev[botId]?.pending_approval,
                  pending_question: receiveQuestion(payload.pending_question) ?? undefined,
                },
              }
            }
            const run = prev[botId]
            if (!run) return prev
            if (currentEvent === 'code_start') {
              return { ...prev, [botId]: { ...run, stream_status: 'executing', current_step: payload.step || run.current_step || 1 } }
            }
            if (currentEvent === 'approval_required') {
              return { ...prev, [botId]: { ...run, stream_status: 'waiting_approval', pending_approval: payload } }
            }
            if (currentEvent === 'approval_resolved') {
              return { ...prev, [botId]: { ...run, stream_status: payload.decision === 'approve' ? 'executing' : run.stream_status, pending_approval: undefined } }
            }
            if (currentEvent === 'question_required') {
              return { ...prev, [botId]: { ...run, stream_status: 'waiting_input', pending_question: receiveQuestion(payload) ?? undefined } }
            }
            if (currentEvent === 'question_resolved') {
              return { ...prev, [botId]: { ...run, stream_status: 'executing', pending_question: undefined } }
            }
            if (currentEvent === 'answer_start') {
              return { ...prev, [botId]: { ...run, stream_status: 'answering' } }
            }
            return prev
          })

          setMessages((prev) =>
            prev.map((msg) => {
              if (msg.id !== assistantMsgId) return msg

              const updated = { ...msg }

              if (currentEvent === 'start') {
                if (payload.command) updated.metadata = { ...updated.metadata, command: payload.command }
              } else if (currentEvent === 'sync') {
                const run = payload
                if (run.command) updated.metadata = { ...updated.metadata, command: run.command }
                if (typeof run.message_id === 'string') {
                  updated.metadata = { ...updated.metadata, persisted_message_id: run.message_id }
                }
                if (Array.isArray(run.interactions)) {
                  updated.metadata = { ...updated.metadata, interactions: run.interactions }
                  updated.questionCards = interactionsFromMetadata(updated.metadata)
                }
                if (run.thought) updated.thought = run.thought
                if (run.code_blocks && Array.isArray(run.code_blocks)) {
                  updated.codeBlocks = run.code_blocks.map((code: any) => ({
                    ...code,
                    status: executionStatus(code.status, true),
                  }))
                }
                if (run.execution_logs && Array.isArray(run.execution_logs)) {
                  updated.executionLogs = run.execution_logs.map((log: any) => ({
                    ...log,
                    status: executionStatus(log.status),
                  }))
                }
                if (run.content) updated.content = run.content
                if (run.status === 'error') updated.content = `❌ **执行遇到错误**: ${run.error || '未知异常'}`
                if (Array.isArray(run.attachments)) updated.attachments = run.attachments
                if (run.stream_status) updated.streamStatus = run.stream_status
                if (run.current_step) updated.currentStep = run.current_step
                if (run.pending_approval !== undefined) updated.pendingApproval = run.pending_approval
                const syncedQuestion = receiveQuestion(run.pending_question)
                if (syncedQuestion) {
                  updated.questionCards = upsertQuestion(
                    closePendingQuestions(updated.questionCards, 'closed', syncedQuestion.question_id),
                    syncedQuestion,
                  )
                } else if (run.pending_question === null) {
                  updated.questionCards = closePendingQuestions(updated.questionCards)
                }
                if (run.status === 'done' || run.status === 'error' || run.status === 'stopped') {
                  updated.isStreaming = false
                  updated.streamStatus = run.status === 'error' ? 'error' : 'done'
                  updated.questionCards = closePendingQuestions(updated.questionCards, run.status === 'stopped' ? 'cancelled' : 'closed')
                }
              } else if (currentEvent === 'thought') {
                const clean = (payload.content || '').trim()
                if (clean) {
                  updated.thought = (updated.thought ? updated.thought + '\n\n' : '') + clean
                }
              } else if (currentEvent === 'code_start') {
                updated.streamStatus = 'executing'
                updated.currentStep = payload.step || 1
                const existingCodes = [...(updated.codeBlocks || [])]
                const index = existingCodes.findIndex((code) => (code.step || 1) === (payload.step || 1))
                const item = { step: payload.step || 1, code: payload.code || '', status: 'running' as const }
                if (index >= 0) {
                  existingCodes[index] = item
                } else {
                  existingCodes.push(item)
                }
                updated.codeBlocks = existingCodes
              } else if (currentEvent === 'code') {
                updated.codeBlocks = [
                  ...(updated.codeBlocks || []),
                  { step: payload.step || 1, code: payload.code || '', status: 'running' as const },
                ]
              } else if (currentEvent === 'execution_chunk') {
                const stepNum = payload.step || 1
                const delta = typeof payload.delta === 'string' ? payload.delta : ''
                if (delta) {
                  const existingLogs = [...(updated.executionLogs || [])]
                  const logIndex = existingLogs.findIndex((log) => (log.step || 1) === stepNum)
                  if (logIndex >= 0) {
                    const nextOut = `${existingLogs[logIndex].output || ''}${delta}`.slice(-16000)
                    existingLogs[logIndex] = { ...existingLogs[logIndex], output: nextOut, status: 'running' }
                  } else {
                    existingLogs.push({ step: stepNum, output: delta.slice(-16000), status: 'running' })
                  }
                  updated.executionLogs = existingLogs
                }
              } else if (currentEvent === 'execution_result') {
                const stepNum = payload.step || 1
                const status = executionStatus(payload.status)
                const existingLogs = [...(updated.executionLogs || [])]
                const logIndex = existingLogs.findIndex((log) => (log.step || 1) === stepNum)
                const logItem = {
                  step: stepNum,
                  output: payload.output || '',
                  status,
                  ...(typeof payload.kind === 'string' ? { kind: payload.kind } : {}),
                }
                if (logIndex >= 0) {
                  existingLogs[logIndex] = logItem
                } else {
                  existingLogs.push(logItem)
                }
                updated.executionLogs = existingLogs

                if (updated.codeBlocks) {
                  updated.codeBlocks = updated.codeBlocks.map((code) =>
                    (code.step || 1) === stepNum ? { ...code, status } : code
                  )
                }
              } else if (currentEvent === 'execution' || currentEvent === 'tool') {
                const stepNum = payload.step || 1
                const status = executionStatus(payload.status)
                updated.executionLogs = [
                  ...(updated.executionLogs || []),
                  { step: stepNum, output: payload.output || '', status },
                ]
                if (updated.codeBlocks) {
                  updated.codeBlocks = updated.codeBlocks.map((code) =>
                    (code.step || 1) === stepNum ? { ...code, status } : code
                  )
                }
              } else if (currentEvent === 'approval_required') {
                updated.pendingApproval = payload
                updated.streamStatus = 'waiting_approval'
              } else if (currentEvent === 'approval_resolved') {
                if (updated.pendingApproval && updated.pendingApproval.approval_id === payload.approval_id) {
                  updated.pendingApproval = {
                    ...updated.pendingApproval,
                    decision: payload.decision,
                    durable: payload.durable ?? updated.pendingApproval.durable,
                    expires_at: payload.expires_at ?? updated.pendingApproval.expires_at,
                  }
                }
                if (payload.decision === 'approve') {
                  updated.streamStatus = 'executing'
                }
              } else if (currentEvent === 'question_required') {
                const question = receiveQuestion(payload)
                if (question) {
                  updated.questionCards = upsertQuestion(updated.questionCards, question)
                  updated.streamStatus = 'waiting_input'
                }
              } else if (currentEvent === 'question_resolved') {
                updated.questionCards = resolveQuestionInList(updated.questionCards, payload)
                updated.streamStatus = 'executing'
              } else if (currentEvent === 'orchestration') {
                const existingOrchestrations = [...(updated.orchestrations || [])]
                existingOrchestrations.push(payload)
                updated.orchestrations = existingOrchestrations
              } else if (currentEvent === 'answer_start') {
                updated.streamStatus = 'answering'
                if (payload.reset) {
                  updated.content = ''
                }
                if (updated.codeBlocks) {
                  updated.codeBlocks = updated.codeBlocks.map((code) =>
                    code.status === 'running' ? { ...code, status: 'success' as const } : code
                  )
                }
              } else if (currentEvent === 'message') {
                let text = payload.content || ''
                updated.streamStatus = 'answering'
                if (updated.codeBlocks) {
                  updated.codeBlocks = updated.codeBlocks.map((code) =>
                    code.status === 'running' ? { ...code, status: 'success' as const } : code
                  )
                }
                if (text.includes('<think>')) {
                  const thinkMatch = text.match(/<think>([\s\S]*?)(?:<\/think>|$)/i)
                  if (thinkMatch) {
                    const extracted = thinkMatch[1].trim()
                    if (extracted) {
                      updated.thought = (updated.thought ? updated.thought + '\n\n' : '') + extracted
                    }
                    text = text.replace(/<think>[\s\S]*?(?:<\/think>|$)/gi, '').trim()
                  }
                }
                updated.content = text || updated.content
              } else if (currentEvent === 'done' || currentEvent === 'stopped') {
                updated.isStreaming = false
                if (typeof payload.message_id === 'string') {
                  updated.metadata = { ...updated.metadata, persisted_message_id: payload.message_id }
                }
                updated.streamStatus = payload.status === 'error' ? 'error' : 'done'
                updated.questionCards = closePendingQuestions(
                  updated.questionCards,
                  currentEvent === 'stopped' || payload.status === 'stopped' ? 'cancelled' : 'closed',
                )
                if (payload.orchestrations) {
                  updated.orchestrations = payload.orchestrations
                }
                if (payload.attachments && payload.attachments.length > 0) {
                  updated.attachments = payload.attachments
                } else if (payload.files && payload.files.length > 0) {
                  updated.attachments = payload.files
                }
                if (updated.codeBlocks) {
                  updated.codeBlocks = updated.codeBlocks.map((code) =>
                    code.status === 'running' ? { ...code, status: terminalFailed ? 'error' as const : 'success' as const } : code
                  )
                }
                if (updated.startTime) {
                  updated.elapsedSeconds = Number(((Date.now() - updated.startTime) / 1000).toFixed(1))
                }
              } else if (currentEvent === 'error') {
                updated.isStreaming = false
                updated.streamStatus = 'error'
                updated.content = `❌ **执行遇到错误**: ${payload.error || '未知异常'}`
                updated.questionCards = closePendingQuestions(updated.questionCards)
              }

              return updated
            })
          )
          if (terminalEventReceived) break
        } catch (error) {
          console.warn('Error parsing SSE json:', error)
        }
      }
    } finally {
      cancelScheduledFlush()
      const isCurrentController = abortControllerRef.current === controller
      if (!isCurrentBotRequest(botId, requestEpoch) || requestToken !== getAccessToken() || !isCurrentController) return
      flushPendingChunks()
      if (isCurrentController) {
        setIsGenerating(false)
        abortControllerRef.current = null
      }
      void fetchActiveRuns()

      if (!isCurrentController || !isCurrentBotRequest(botId, requestEpoch) || requestToken !== getAccessToken()) return

      if (!terminalEventReceived && !controller.signal.aborted) {
        scheduleStreamRecovery(botId, requestEpoch)
        setMessages((prev) =>
          prev.map((message) => message.id === assistantMsgId
            ? {
                ...message,
                isStreaming: false,
                streamStatus: 'error',
                content: `${message.content || ''}\n\n${replacedRun ? '后台任务已变化，正在同步最新会话。' : '❌ 连接意外中断，正在尝试恢复。'}`.trim(),
                codeBlocks: message.codeBlocks?.map((code) =>
                  code.status === 'running' ? { ...code, status: 'error' as const } : code
                ),
              }
            : message
          )
        )
      } else if (terminalEventReceived) {
        cancelStreamRecovery()
      }

      setMessages((prev) =>
        prev.map((message) => {
          if (message.id === assistantMsgId) {
            const elapsed = message.startTime ? Number(((Date.now() - message.startTime) / 1000).toFixed(1)) : undefined
            return {
              ...message,
              isStreaming: false,
              streamStatus: message.streamStatus === 'error' ? 'error' : 'done',
              pendingApproval: terminalEventReceived && !message.pendingApproval?.decision ? undefined : message.pendingApproval,
              elapsedSeconds: message.elapsedSeconds || elapsed,
              codeBlocks: message.codeBlocks?.map((code) =>
                (!terminalEventReceived || terminalFailed) && code.status === 'running'
                  ? { ...code, status: 'error' as const }
                  : terminalEventReceived && code.status === 'running'
                    ? { ...code, status: 'success' as const }
                    : code
              ),
            }
          }
          return message
        })
      )

      fetchBotFiles(botId, requestEpoch)
      loadBotDetails(botId, requestEpoch)
      fetchBots()
    }
  }

  const attachToActiveRunStream = async (
    botId: string,
    assistantMsgId: string,
    runId: string,
  ) => {
    const requestEpoch = requestEpochRef.current
    if (!isCurrentBotRequest(botId, requestEpoch)) return
    const requestToken = getAccessToken()
    if (abortControllerRef.current) {
      abortControllerRef.current.abort()
    }
    const controller = new AbortController()
    abortControllerRef.current = controller
    try {
      const response = await fetch(`/api/agent/bots/${botId}/chat/stream`, {
        signal: controller.signal,
      })
      if (response.status === 404) {
        if (abortControllerRef.current === controller) {
          abortControllerRef.current = null
          setIsGenerating(false)
        }
        if (isCurrentBotRequest(botId, requestEpoch) && requestToken === getAccessToken()) {
          void loadBotHistory(botId, requestEpoch, true)
          void fetchActiveRuns()
        }
        return
      }
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`)
      }
      if (!isCurrentBotRequest(botId, requestEpoch) || requestToken !== getAccessToken()
        || abortControllerRef.current !== controller) {
        await response.body?.cancel().catch(() => undefined)
        return
      }
      await consumeSSEStream(response, assistantMsgId, botId, controller, runId)
    } catch (error: any) {
      if (error.name !== 'AbortError' && isCurrentBotRequest(botId, requestEpoch)
        && requestToken === getAccessToken() && abortControllerRef.current === controller) {
        console.error('Failed to attach to active run stream:', error)
        setMessages((prev) =>
          prev.map((message) =>
            message.id === assistantMsgId
              ? {
                  ...message,
                  isStreaming: false,
                  streamStatus: 'error',
                  content: message.content || `❌ 连接中断: ${error.message || '网络连接失败'}`,
                }
              : message
          )
        )
      }
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null
        setIsGenerating(false)
        if (isCurrentBotRequest(botId, requestEpoch)) scheduleStreamRecovery(botId, requestEpoch)
      }
    }
  }

  const loadBotHistory = async (
    botId: string,
    requestEpoch = requestEpochRef.current,
    recovering = false,
  ) => {
    if (!isCurrentBotRequest(botId, requestEpoch)) return
    invalidateHistoryRequests(!recovering)
    const sequence = historyRequestSequenceRef.current
    const switchSignal = botSwitchAbortRef?.current?.signal
    const isCurrentHistory = () =>
      isCurrentBotRequest(botId, requestEpoch)
      && sequence === historyRequestSequenceRef.current
      && !switchSignal?.aborted

    if (isHistoryLoadingRef) isHistoryLoadingRef.current = true
    setIsLoadingHistory?.(true)
    setHistoryLoadError?.(null)

    try {
      userScrolledUpRef.current = false
      setShowScrollBottom(false)

      const [response, activeResponse] = await Promise.all([
        fetch(`/api/agent/bots/${botId}/history?limit=30`, { signal: switchSignal }),
        fetch(`/api/agent/bots/${botId}/active-run`, { signal: switchSignal }),
      ])
      if (!isCurrentHistory()) return
      if (!response.ok) throw new Error(`读取会话失败 (HTTP ${response.status})`)
      if (!activeResponse.ok) throw new Error(`读取后台任务失败 (HTTP ${activeResponse.status})`)

      const [data, runJson] = await Promise.all([response.json(), activeResponse.json()])
      if (!isCurrentHistory()) return
      setHasMoreHistory(Boolean(data.has_more))
      setTotalHistoryCount(data.total || data.history?.length || 0)

      let initialMessages: ChatMessage[] = []
      if (data.history) {
        initialMessages = data.history.map((history: any) => ({
          id: history.id || `msg-${Math.random()}`,
          role: history.role,
          content: history.content,
          attachments: history.metadata?.attachments || [],
          thought: history.metadata?.thought || '',
          codeBlocks: (history.metadata?.code_blocks || []).map((code: any) => ({
            ...code,
            status: executionStatus(code.status),
          })),
          executionLogs: (history.metadata?.execution_logs || []).map((log: any) => ({
            ...log,
            status: executionStatus(log.status),
          })),
          toolCalls: history.metadata?.tool_calls || [],
          orchestrations: history.metadata?.orchestrations || [],
          metadata: history.metadata || {},
          timestamp: history.timestamp,
          isStreaming: false,
          streamStatus: 'done',
        }))
      }

      if (typeof runJson.has_active_run !== 'boolean') throw new Error('后台任务状态不完整')
      const activeRunData = runJson.has_active_run && runJson.run?.status === 'running'
        ? runJson.run
        : null
      if (activeRunData && (typeof activeRunData.run_id !== 'string' || !activeRunData.run_id)) {
        throw new Error('后台任务缺少编号')
      }
      if (!isCurrentHistory()) return

      if (activeRunData) {
        const lastMessage = initialMessages[initialMessages.length - 1]
        if (!lastMessage || lastMessage.role !== 'user' || lastMessage.content !== activeRunData.user_message) {
          initialMessages.push({
            id: activeRunData.user_msg_id || `usr-${Date.now()}`,
            role: 'user',
            content: activeRunData.user_message,
            metadata: {
              ...(activeRunData.command ? { command: activeRunData.command } : {}),
              ...(activeRunData.question_followup ? { question_followup: activeRunData.question_followup } : {}),
            },
            attachments: activeRunData.attachments || [],
            timestamp: activeRunData.start_time
              ? new Date(activeRunData.start_time * 1000).toISOString()
              : new Date().toISOString(),
          })
        }

        const assistantMsgId = activeRunData.assistant_msg_id || `ast-${Date.now()}`
        const inProgressAssistant: ChatMessage = {
          id: assistantMsgId,
          role: 'assistant',
          content: activeRunData.content || '',
          thought: activeRunData.thought || '',
          codeBlocks: (activeRunData.code_blocks || []).map((code: any) => ({
            ...code,
            status: executionStatus(code.status, true),
          })),
          executionLogs: (activeRunData.execution_logs || []).map((log: any) => ({
            ...log,
            status: executionStatus(log.status),
          })),
          pendingApproval: activeRunData.pending_approval || undefined,
          questionCards: (() => {
            const cards = interactionsFromMetadata(activeRunData)
            const question = receiveQuestion(activeRunData.pending_question)
            return question ? upsertQuestion(cards, question) : cards
          })(),
          toolCalls: [],
          metadata: {
            ...(activeRunData.command ? { command: activeRunData.command } : {}),
            ...(activeRunData.message_id ? { persisted_message_id: activeRunData.message_id } : {}),
            interactions: activeRunData.interactions || [],
          },
          isStreaming: true,
          streamStatus: activeRunData.stream_status || 'thinking',
          currentStep: activeRunData.current_step || 1,
          startTime: activeRunData.start_time ? activeRunData.start_time * 1000 : Date.now(),
          timestamp: new Date().toISOString(),
        }
        initialMessages.push(inProgressAssistant)

        revokeDetachedPreviewUrls(initialMessages)
        setMessages(initialMessages)
        setIsGenerating(true)
        markActiveRunChange(botId)
        setActiveRunsMap((prev) => ({
          ...prev,
          [botId]: {
            run_id: activeRunData.run_id,
            bot_id: botId,
            status: 'running',
            stream_status: activeRunData.stream_status || 'thinking',
            start_time: activeRunData.start_time,
            current_step: activeRunData.current_step || 1,
            user_message: activeRunData.user_message,
            pending_approval: activeRunData.pending_approval,
            pending_question: receiveQuestion(activeRunData.pending_question) ?? undefined,
          },
        }))

        requestAnimationFrame(() => {
          if (messagesContainerRef.current) {
            messagesContainerRef.current.scrollTop = messagesContainerRef.current.scrollHeight
          }
        })

        if (isCurrentHistory()) {
          void attachToActiveRunStream(botId, assistantMsgId, activeRunData.run_id)
        }
      } else {
        cancelStreamRecovery()
        markActiveRunChange(botId)
        setActiveRunsMap((prev) => {
          if (!prev[botId]) return prev
          const next = { ...prev }
          delete next[botId]
          return next
        })
        revokeDetachedPreviewUrls(initialMessages)
        setMessages(initialMessages)
        setIsGenerating(false)

        requestAnimationFrame(() => {
          if (messagesContainerRef.current) {
            messagesContainerRef.current.scrollTop = messagesContainerRef.current.scrollHeight
          }
        })

        const lastMessage = initialMessages[initialMessages.length - 1]
        if (lastMessage && lastMessage.role === 'user') {
          historyRetryTimerRef.current = setTimeout(async () => {
            historyRetryTimerRef.current = null
            if (!isCurrentHistory()) return
            try {
              const retryResponse = await fetch(`/api/agent/bots/${botId}/history?limit=30`)
              const retryData = await retryResponse.json()
              if (isCurrentHistory() && retryResponse.ok && retryData.history
                && retryData.history.length > initialMessages.length) {
                setHasMoreHistory(Boolean(retryData.has_more))
                setTotalHistoryCount(retryData.total || retryData.history.length || 0)
                const nextRetryMessages = retryData.history.map((history: any) => ({
                  id: history.id || `msg-${Math.random()}`,
                  role: history.role,
                  content: history.content,
                  attachments: history.metadata?.attachments || [],
                  thought: history.metadata?.thought || '',
                  codeBlocks: (history.metadata?.code_blocks || []).map((code: any) => ({
                    ...code,
                    status: executionStatus(code.status),
                  })),
                  executionLogs: (history.metadata?.execution_logs || []).map((log: any) => ({
                    ...log,
                    status: executionStatus(log.status),
                  })),
                  toolCalls: history.metadata?.tool_calls || [],
                  orchestrations: history.metadata?.orchestrations || [],
                  metadata: history.metadata || {},
                  timestamp: history.timestamp,
                  isStreaming: false,
                  streamStatus: 'done' as const,
                }))
                revokeDetachedPreviewUrls(nextRetryMessages)
                setMessages(nextRetryMessages)
                requestAnimationFrame(() => {
                  if (messagesContainerRef.current) {
                    messagesContainerRef.current.scrollTop = messagesContainerRef.current.scrollHeight
                  }
                })
              }
            } catch (error) {
              console.warn('Failed to parse retry history', error)
            }
          }, 800)
        }
      }
    } catch (error: any) {
      if (error?.name === 'AbortError' || switchSignal?.aborted) return
      console.error('Failed to load history:', error)
      if (isCurrentHistory()) {
        setHistoryLoadError?.(error?.message || '读取会话失败，请重试')
        scheduleStreamRecovery(botId, requestEpoch)
      }
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch) && sequence === historyRequestSequenceRef.current) {
        if (isHistoryLoadingRef) isHistoryLoadingRef.current = false
        setIsLoadingHistory?.(false)
      }
    }
  }

  return {
    consumeSSEStream,
    attachToActiveRunStream,
    loadBotHistory,
  }
}
