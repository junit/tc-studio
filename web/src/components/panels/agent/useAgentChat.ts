import type {
  Dispatch,
  MutableRefObject,
  SetStateAction,
} from 'react'
import { getAccessToken } from '@/lib/auth'
import {
  closePendingQuestions,
} from '@/lib/agent-questions'
import type { AgentQuestionFollowup } from '@/lib/agent-questions'
import {
  commandInvocation,
  selectedCommand,
} from '@/lib/slash-commands'
import type { SlashCommand } from '@/lib/slash-commands'
import type {
  ActiveRunSummary,
  AttachmentData,
  ChatMessage,
} from './types'

type ActiveRunsMap = Record<string, ActiveRunSummary>

interface UseAgentChatOptions {
  activeBotId: string
  inputMessage: string
  attachedFiles: AttachmentData[]
  slashArguments: Record<string, Record<string, string>>
  slashCommands: SlashCommand[]
  messages: ChatMessage[]
  activeRunsMap: ActiveRunsMap
  isBotBusy: boolean
  isStopping: boolean
  isClearingHistory: boolean
  isStartingNewTopic: boolean
  lastAssistantMessageId?: string
  requestEpochRef: MutableRefObject<number>
  abortControllerRef: MutableRefObject<AbortController | null>
  historyDeleteControllerRef: MutableRefObject<AbortController | null>
  lastTerminalRunRef: MutableRefObject<Record<string, string>>
  userScrolledUpRef: MutableRefObject<boolean>
  isCurrentPanel: () => boolean
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  invalidateHistoryRequests: () => void
  invalidateInteractionRequests: () => void
  markActiveRunChange: (botId: string) => void
  consumeSSEStream: (
    response: Response,
    assistantMsgId: string,
    botId: string,
    controller: AbortController,
  ) => Promise<void>
  fetchActiveRuns: () => Promise<void>
  scheduleStreamRecovery: (botId: string, epoch: number) => void
  loadBotDetails: (botId: string, requestEpoch?: number) => Promise<void>
  loadBotHistory: (
    botId: string,
    requestEpoch?: number,
    recovering?: boolean,
  ) => Promise<void>
  revokeDetachedPreviewUrls: (
    nextMessages: Array<{ attachments?: AttachmentData[] }>,
  ) => void
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>
  setInputMessage: Dispatch<SetStateAction<string>>
  setAttachedFiles: Dispatch<SetStateAction<AttachmentData[]>>
  setSlashMenuOpen: Dispatch<SetStateAction<boolean>>
  setSlashArguments: Dispatch<SetStateAction<Record<string, Record<string, string>>>>
  setIsGenerating: Dispatch<SetStateAction<boolean>>
  setActiveRunsMap: Dispatch<SetStateAction<ActiveRunsMap>>
  setIsStopping: Dispatch<SetStateAction<boolean>>
  setIsClearingHistory: Dispatch<SetStateAction<boolean>>
  setIsStartingNewTopic: Dispatch<SetStateAction<boolean>>
  setShowScrollBottom: Dispatch<SetStateAction<boolean>>
  setHasMoreHistory: Dispatch<SetStateAction<boolean>>
  setTotalHistoryCount: Dispatch<SetStateAction<number>>
  showToast: (
    toast: { type: 'success' | 'error' | 'info'; message: string },
    duration?: number,
  ) => void
}

export function useAgentChat({
  activeBotId,
  inputMessage,
  attachedFiles,
  slashArguments,
  slashCommands,
  messages,
  activeRunsMap,
  isBotBusy,
  isStopping,
  isClearingHistory,
  isStartingNewTopic,
  lastAssistantMessageId,
  requestEpochRef,
  abortControllerRef,
  historyDeleteControllerRef,
  lastTerminalRunRef,
  userScrolledUpRef,
  isCurrentPanel,
  isCurrentBotRequest,
  invalidateHistoryRequests,
  invalidateInteractionRequests,
  markActiveRunChange,
  consumeSSEStream,
  fetchActiveRuns,
  scheduleStreamRecovery,
  loadBotDetails,
  loadBotHistory,
  revokeDetachedPreviewUrls,
  setMessages,
  setInputMessage,
  setAttachedFiles,
  setSlashMenuOpen,
  setSlashArguments,
  setIsGenerating,
  setActiveRunsMap,
  setIsStopping,
  setIsClearingHistory,
  setIsStartingNewTopic,
  setShowScrollBottom,
  setHasMoreHistory,
  setTotalHistoryCount,
  showToast,
}: UseAgentChatOptions) {
  const handleRegenerate = async (messageId: string) => {
    if (!isCurrentPanel() || isBotBusy || isClearingHistory
      || messageId !== lastAssistantMessageId || !activeBotId) return
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    const requestToken = getAccessToken()
    invalidateHistoryRequests()

    const assistantMsgId = `ast-${Date.now()}`
    const placeholderMessage: ChatMessage = {
      id: assistantMsgId,
      role: 'assistant',
      content: '',
      isStreaming: true,
      streamStatus: 'thinking',
      currentStep: 1,
      startTime: Date.now(),
    }
    setIsGenerating(true)

    if (abortControllerRef.current) {
      abortControllerRef.current.abort()
    }
    const controller = new AbortController()
    abortControllerRef.current = controller

    try {
      const response = await fetch(`/api/agent/bots/${botId}/regenerate`, {
        method: 'POST',
        signal: controller.signal,
      })
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}))
        throw new Error(
          typeof errorData.detail === 'string'
            ? errorData.detail
            : `HTTP ${response.status}`,
        )
      }
      if (!isCurrentBotRequest(botId, requestEpoch) || requestToken !== getAccessToken()
        || abortControllerRef.current !== controller) {
        await response.body?.cancel().catch(() => undefined)
        return
      }
      setMessages((previous) =>
        previous.map((message) => message.id === messageId ? placeholderMessage : message)
      )
      await consumeSSEStream(response, assistantMsgId, botId, controller)
    } catch (error: any) {
      if (error.name !== 'AbortError' && isCurrentBotRequest(botId, requestEpoch)
        && requestToken === getAccessToken() && abortControllerRef.current === controller) {
        showToast({ type: 'error', message: error.message || '重新生成失败' })
        setMessages((previous) =>
          previous.map((message) =>
            message.id === assistantMsgId
              ? {
                  ...message,
                  isStreaming: false,
                  streamStatus: 'error',
                  content: `[重新生成异常] ${error.message}`,
                }
              : message
          )
        )
      }
    } finally {
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null
        setIsGenerating(false)
      }
    }
  }

  const handleSendMessage = async (
    textToSend?: string,
    questionFollowup?: AgentQuestionFollowup,
  ): Promise<boolean> => {
    const rawText = (textToSend ?? inputMessage).trim()
    const currentAttachments = questionFollowup ? [] : [...attachedFiles]
    const draftArguments = slashArguments
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    const requestToken = getAccessToken()
    if (!isCurrentPanel() || (!rawText && currentAttachments.length === 0)
      || isBotBusy || isClearingHistory || !botId) return false

    if (rawText === '/') {
      setSlashMenuOpen(true)
      return false
    }
    const selected = questionFollowup ? undefined : selectedCommand(rawText, slashCommands)
    let command
    try {
      command = selected
        ? commandInvocation(selected, slashArguments[selected.id] || {}, rawText)
        : undefined
    } catch (error) {
      showToast({ type: 'error', message: (error as Error).message })
      return false
    }

    const text = rawText || (currentAttachments.length > 0 ? '请分析并处理上传的文件附件。' : '')
    invalidateHistoryRequests()

    if (!questionFollowup) {
      setInputMessage('')
      setAttachedFiles([])
      setSlashMenuOpen(false)
      setSlashArguments({})
    }
    userScrolledUpRef.current = false
    setShowScrollBottom(false)
    const userMsgId = `usr-${Date.now()}`
    const assistantMsgId = `ast-${Date.now()}`

    setMessages((previous) => {
      const inheritedCommand = questionFollowup
        ? previous.find((message) =>
          (message.metadata?.persisted_message_id || message.id) === questionFollowup.message_id
        )?.metadata?.command
        : undefined
      const userMetadata = questionFollowup
        ? {
            question_followup: questionFollowup,
            ...(inheritedCommand ? { command: inheritedCommand } : {}),
          }
        : selected && command
          ? { command: { ...selected, arguments: command.arguments } }
          : undefined
      return [
        ...previous,
        {
          id: userMsgId,
          role: 'user',
          content: text,
          attachments: currentAttachments,
          metadata: userMetadata,
          timestamp: new Date().toISOString(),
        },
        {
          id: assistantMsgId,
          role: 'assistant',
          content: '',
          thought: '',
          codeBlocks: [],
          executionLogs: [],
          toolCalls: [],
          isStreaming: true,
          streamStatus: 'thinking',
          currentStep: 1,
          startTime: Date.now(),
          timestamp: new Date().toISOString(),
        },
      ]
    })

    setIsGenerating(true)
    markActiveRunChange(botId)
    setActiveRunsMap((previous) => ({
      ...previous,
      [botId]: {
        run_id: `run-${assistantMsgId}`,
        bot_id: botId,
        status: 'running',
        stream_status: 'thinking',
        start_time: Date.now() / 1000,
        user_message: text,
        current_step: 1,
      },
    }))
    if (abortControllerRef.current) {
      abortControllerRef.current.abort()
    }
    const controller = new AbortController()
    abortControllerRef.current = controller
    let accepted = false
    let rejected = false

    try {
      const response = await fetch(`/api/agent/bots/${botId}/chat`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          message: text,
          client_msg_id: assistantMsgId,
          attachments: currentAttachments.length > 0 ? currentAttachments : undefined,
          command,
          question_followup: questionFollowup,
        }),
        signal: controller.signal,
      })

      if (!response.ok) {
        rejected = true
        const errorData = await response.json().catch(() => ({}))
        throw new Error(
          typeof errorData.detail === 'string'
            ? errorData.detail
            : `HTTP ${response.status}`,
        )
      }

      accepted = true
      if (!isCurrentBotRequest(botId, requestEpoch) || requestToken !== getAccessToken()
        || abortControllerRef.current !== controller) {
        await response.body?.cancel().catch(() => undefined)
        return true
      }
      if (questionFollowup) {
        setMessages((previous) => {
          const inheritedCommand = previous.find((message) =>
            (message.metadata?.persisted_message_id || message.id) === questionFollowup.message_id
          )?.metadata?.command
          return previous.map((message) =>
            message.id === userMsgId
              ? {
                  ...message,
                  metadata: {
                    ...message.metadata,
                    question_followup: questionFollowup,
                    ...(inheritedCommand ? { command: inheritedCommand } : {}),
                  },
                }
              : message
          )
        })
      }
      await consumeSSEStream(response, assistantMsgId, botId, controller)
      return true
    } catch (error: any) {
      if (isCurrentBotRequest(botId, requestEpoch) && requestToken === getAccessToken()
        && abortControllerRef.current === controller) {
        if (rejected) {
          setMessages((previous) =>
            previous.filter((message) =>
              message.id !== userMsgId && message.id !== assistantMsgId
            )
          )
          markActiveRunChange(botId)
          setActiveRunsMap((previous) => {
            if (previous[botId]?.run_id !== `run-${assistantMsgId}`) return previous
            const next = { ...previous }
            delete next[botId]
            return next
          })
          if (!questionFollowup) {
            setInputMessage((current) => current || rawText)
            setAttachedFiles((current) => [
              ...current,
              ...currentAttachments.filter((attachment) =>
                !current.some((item) => item.id === attachment.id)
              ),
            ])
            setSlashArguments((current) =>
              Object.keys(current).length ? current : draftArguments
            )
          }
          showToast({ type: 'error', message: error.message || '请求被拒绝，请重试' })
        } else if (error.name !== 'AbortError') {
          setMessages((previous) =>
            previous.map((message) =>
              message.id === assistantMsgId
                ? {
                    ...message,
                    isStreaming: false,
                    streamStatus: 'error',
                    content: `❌ 请求连接中断: ${error.message || '网络连接中断'}，请检查后台任务状态。`,
                  }
                : message
            )
          )
        }
      }
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null
        setIsGenerating(false)
        if (!rejected && !accepted && isCurrentBotRequest(botId, requestEpoch)) {
          scheduleStreamRecovery(botId, requestEpoch)
        }
      }
      void fetchActiveRuns()
      return accepted
    }
  }

  const handleStopGeneration = async () => {
    if (!isCurrentPanel() || !activeBotId || isStopping || historyDeleteControllerRef.current) return
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    const requestToken = getAccessToken()
    const messageId = [...messages].reverse().find((message) => message.isStreaming)?.id
    setIsStopping(true)
    invalidateHistoryRequests()
    invalidateInteractionRequests()
    if (abortControllerRef.current) {
      abortControllerRef.current.abort()
      abortControllerRef.current = null
    }
    setIsGenerating(false)
    try {
      const response = await fetch(`/api/agent/bots/${botId}/stop`, { method: 'POST' })
      const data = await response.json().catch(() => ({}))
      if (!response.ok) {
        throw new Error(
          typeof data.detail === 'string'
            ? data.detail
            : `停止请求失败 (HTTP ${response.status})`,
        )
      }
      if (!isCurrentBotRequest(botId, requestEpoch) || requestToken !== getAccessToken()) return
      markActiveRunChange(botId)
      const knownRunId = activeRunsMap[botId]?.run_id
      setActiveRunsMap((previous) => {
        const currentRunId = previous[botId]?.run_id
        if (!currentRunId) return previous
        if (knownRunId && currentRunId !== knownRunId && !knownRunId.startsWith('run-')) {
          return previous
        }
        lastTerminalRunRef.current[botId] = currentRunId
        const next = { ...previous }
        delete next[botId]
        return next
      })
      setMessages((previous) =>
        previous.map((message) =>
          message.id === messageId
          || message.questionCards?.some((question) => question.status === 'pending')
          || (message.pendingApproval && !message.pendingApproval.decision)
            ? {
                ...message,
                isStreaming: false,
                streamStatus: 'done',
                pendingApproval: message.pendingApproval?.decision
                  ? message.pendingApproval
                  : undefined,
                questionCards: closePendingQuestions(
                  message.questionCards,
                  data.success ? 'cancelled' : 'closed',
                ),
                codeBlocks: message.codeBlocks?.map((code) =>
                  code.status === 'running'
                    ? { ...code, status: 'error' as const }
                    : code
                ),
              }
            : message
        )
      )
      showToast(
        { type: 'info', message: data.success ? '已中断智能体执行' : '当前任务已结束' },
        2000,
      )
    } catch (error: any) {
      if (isCurrentBotRequest(botId, requestEpoch) && requestToken === getAccessToken()) {
        showToast({
          type: 'error',
          message: `${error.message || '停止请求失败'}，任务可能仍在后台运行`,
        })
        await loadBotHistory(botId, requestEpoch)
      }
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch) && requestToken === getAccessToken()) {
        setIsStopping(false)
      }
      void fetchActiveRuns()
    }
  }

  const handleClearHistory = async () => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!isCurrentBotRequest(botId, requestEpoch) || historyDeleteControllerRef.current) return
    if (!confirm('确定清空当前智能体的会话历史吗？记忆和技能将被保留。')) return
    const controller = new AbortController()
    historyDeleteControllerRef.current = controller
    setIsClearingHistory(true)
    invalidateHistoryRequests()
    try {
      const response = await fetch(`/api/agent/bots/${botId}/history`, {
        method: 'DELETE',
        signal: controller.signal,
      })
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}))
        throw new Error(
          typeof errorData.detail === 'string'
            ? errorData.detail
            : `清空会话失败 (HTTP ${response.status})`,
        )
      }
      if (!isCurrentBotRequest(botId, requestEpoch)
        || historyDeleteControllerRef.current !== controller) return
      invalidateHistoryRequests()
      invalidateInteractionRequests()
      abortControllerRef.current?.abort()
      abortControllerRef.current = null
      setIsGenerating(false)
      markActiveRunChange(botId)
      const knownRunId = activeRunsMap[botId]?.run_id
      setActiveRunsMap((previous) => {
        const currentRunId = previous[botId]?.run_id
        if (!currentRunId) return previous
        if (knownRunId && currentRunId !== knownRunId && !knownRunId.startsWith('run-')) {
          return previous
        }
        lastTerminalRunRef.current[botId] = currentRunId
        const next = { ...previous }
        delete next[botId]
        return next
      })
      revokeDetachedPreviewUrls([])
      setMessages([])
      setHasMoreHistory(false)
      setTotalHistoryCount(0)
      void loadBotDetails(botId, requestEpoch)
      showToast({ type: 'success', message: '会话已清空' }, 2000)
    } catch (error: any) {
      if (isCurrentBotRequest(botId, requestEpoch) && error.name !== 'AbortError') {
        showToast({ type: 'error', message: error.message || '清空会话失败' })
      }
    } finally {
      if (historyDeleteControllerRef.current === controller) {
        historyDeleteControllerRef.current = null
        if (isCurrentBotRequest(botId, requestEpoch)) setIsClearingHistory(false)
      }
    }
  }

  const handleNewTopic = async () => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (
      !isCurrentBotRequest(botId, requestEpoch)
      || isStartingNewTopic
      || isClearingHistory
      || historyDeleteControllerRef.current
    ) return
    setIsStartingNewTopic(true)
    try {
      const response = await fetch(`/api/agent/bots/${botId}/topics/new`, {
        method: 'POST',
      })
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}))
        throw new Error(
          typeof errorData.detail === 'string'
            ? errorData.detail
            : `开启新话题失败 (HTTP ${response.status})`,
        )
      }
      const data = await response.json().catch(() => ({}))
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      invalidateInteractionRequests()
      abortControllerRef.current?.abort()
      abortControllerRef.current = null
      setIsGenerating(false)
      markActiveRunChange(botId)
      const knownRunId = activeRunsMap[botId]?.run_id
      setActiveRunsMap((previous) => {
        const currentRunId = previous[botId]?.run_id
        if (!currentRunId) return previous
        if (knownRunId && currentRunId !== knownRunId && !knownRunId.startsWith('run-')) {
          return previous
        }
        lastTerminalRunRef.current[botId] = currentRunId
        const next = { ...previous }
        delete next[botId]
        return next
      })
      if (data?.marker) {
        const marker = data.marker
        setMessages((prev) => [
          ...prev,
          {
            id: marker.id || `topic-${Date.now()}`,
            role: 'system',
            content: marker.content || '已开启新话题',
            metadata: marker.metadata || { kind: 'topic_boundary', reason: 'manual' },
            timestamp: marker.timestamp || new Date().toISOString(),
            isStreaming: false,
            streamStatus: 'done',
          },
        ])
        setTotalHistoryCount((count) => count + 1)
      }
      void loadBotDetails(botId, requestEpoch)
      showToast({ type: 'success', message: '已开启新话题，上文与沙箱变量已隔离' }, 2500)
    } catch (error: any) {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        showToast({ type: 'error', message: error?.message || '开启新话题失败' })
      }
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        setIsStartingNewTopic(false)
      }
    }
  }

  return {
    handleRegenerate,
    handleSendMessage,
    handleStopGeneration,
    handleClearHistory,
    handleNewTopic,
  }
}
