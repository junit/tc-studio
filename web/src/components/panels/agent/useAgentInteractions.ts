import { useState, type Dispatch, type MutableRefObject, type SetStateAction } from 'react'
import {
  applyQuestionResolution,
} from '@/lib/agent-questions'
import type {
  AgentQuestionAnswer,
  AgentQuestionData,
} from '@/lib/agent-questions'
import type {
  ActiveRunSummary,
  ChatMessage,
} from './types'

type ActiveRunsMap = Record<string, ActiveRunSummary>

interface UseAgentInteractionsOptions {
  activeBotId: string
  requestEpochRef: MutableRefObject<number>
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  isStopping: boolean
  historyDeleteControllerRef: MutableRefObject<AbortController | null>
  questionSubmissionRef: MutableRefObject<AbortController | null>
  approvalSubmissionRef: MutableRefObject<AbortController | null>
  activeRunsMap: ActiveRunsMap
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>
  attachResumedRun?: (botId: string, resumedRunId: string) => void
  onDurableDecisionSettled?: (
    botId: string,
    approvalId: string,
    decision?: 'approve' | 'reject' | 'expired',
  ) => void
  showToast: (
    toast: { type: 'success' | 'error' | 'info'; message: string },
    duration?: number,
  ) => void
}

export function useAgentInteractions({
  activeBotId,
  requestEpochRef,
  isCurrentBotRequest,
  isStopping,
  historyDeleteControllerRef,
  questionSubmissionRef,
  approvalSubmissionRef,
  activeRunsMap,
  setMessages,
  attachResumedRun,
  onDurableDecisionSettled,
  showToast,
}: UseAgentInteractionsOptions) {
  const [isResolvingApproval, setIsResolvingApproval] = useState<string | null>(null)
  const [submittingQuestionId, setSubmittingQuestionId] = useState<string | null>(null)

  const invalidateInteractionRequests = () => {
    questionSubmissionRef.current?.abort()
    questionSubmissionRef.current = null
    approvalSubmissionRef.current?.abort()
    approvalSubmissionRef.current = null
    setSubmittingQuestionId(null)
    setIsResolvingApproval(null)
  }

  const handleApprovalDecision = async (
    approvalId: string,
    decision: 'approve' | 'reject',
  ) => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!isCurrentBotRequest(botId, requestEpoch) || isStopping
      || historyDeleteControllerRef.current || approvalSubmissionRef.current) return
    const controller = new AbortController()
    approvalSubmissionRef.current = controller
    const isCurrentSubmission = () =>
      isCurrentBotRequest(botId, requestEpoch)
      && approvalSubmissionRef.current === controller
    try {
      setIsResolvingApproval(approvalId)
      const response = await fetch(
        `/api/agent/bots/${botId}/approvals/${encodeURIComponent(approvalId)}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ decision }),
          signal: controller.signal,
        },
      )
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}))
        if (response.status === 410 && isCurrentSubmission()) {
          setMessages((previous) =>
            previous.map((message) =>
              message.pendingApproval?.approval_id === approvalId
                ? { ...message, pendingApproval: { ...message.pendingApproval, decision: 'expired' } }
                : message,
            ),
          )
          onDurableDecisionSettled?.(botId, approvalId, 'expired')
        } else if (response.status === 409 && isCurrentSubmission()) {
          onDurableDecisionSettled?.(botId, approvalId, undefined)
        }
        throw new Error(errorData.detail || '提交授权决议失败')
      }
      const resultData = await response.json().catch(() => ({}))
      if (!isCurrentSubmission()) return
      showToast({
        type: decision === 'approve' ? 'success' : 'info',
        message: resultData?.resumed_run_id
          ? '已批准，正在自动执行并唤醒智能体继续收尾'
          : decision === 'approve'
            ? '已授权高危操作执行'
            : '已拒绝此高危操作',
      })
      setMessages((previous) =>
        previous.map((message) => {
          if (message.pendingApproval?.approval_id !== approvalId) return message
          return {
            ...message,
            pendingApproval: { ...message.pendingApproval, decision },
            streamStatus: decision === 'approve' ? 'executing' : message.streamStatus,
          }
        })
      )
      onDurableDecisionSettled?.(botId, approvalId, decision)
      if (decision === 'approve' && typeof resultData?.resumed_run_id === 'string' && resultData.resumed_run_id) {
        attachResumedRun?.(botId, resultData.resumed_run_id)
      }
    } catch (error: any) {
      if (isCurrentSubmission() && error.name !== 'AbortError') {
        showToast({ type: 'error', message: error.message || '操作失败' })
      }
    } finally {
      if (approvalSubmissionRef.current === controller) {
        approvalSubmissionRef.current = null
        if (isCurrentBotRequest(botId, requestEpoch)) setIsResolvingApproval(null)
      }
    }
  }

  const updateQuestionCard = (
    questionId: string,
    update: (question: AgentQuestionData) => AgentQuestionData,
  ) => {
    setMessages((previous) =>
      previous.map((message) =>
        message.questionCards?.some((question) => question.question_id === questionId)
          ? {
              ...message,
              questionCards: message.questionCards.map((question) =>
                question.question_id === questionId ? update(question) : question
              ),
            }
          : message
      )
    )
  }

  const handleQuestionResponse = async (
    question: AgentQuestionData,
    action: 'answer' | 'skip' | 'reply',
    body: { answers?: AgentQuestionAnswer[]; text?: string } = {},
  ): Promise<boolean> => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!isCurrentBotRequest(botId, requestEpoch) || isStopping
      || historyDeleteControllerRef.current || questionSubmissionRef.current
      || question.status !== 'pending') return false
    const runId = question.run_id || activeRunsMap[botId]?.run_id
    if (!botId || !runId) {
      showToast({ type: 'error', message: '无法定位当前任务，请刷新页面后重试' })
      return false
    }
    const controller = new AbortController()
    questionSubmissionRef.current = controller
    const isCurrentSubmission = () =>
      isCurrentBotRequest(botId, requestEpoch)
      && questionSubmissionRef.current === controller
    try {
      setSubmittingQuestionId(question.question_id)
      const response = await fetch(
        `/api/agent/bots/${botId}/questions/${encodeURIComponent(question.question_id)}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            run_id: runId,
            action,
            answers: body.answers || [],
            text: body.text,
          }),
          signal: controller.signal,
        },
      )
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}))
        if (!isCurrentSubmission()) return false
        if (response.status === 404 || response.status === 409) {
          updateQuestionCard(question.question_id, (current) =>
            current.status === 'pending' ? { ...current, status: 'closed' } : current
          )
        }
        throw new Error(
          typeof errorData.detail === 'string'
            ? errorData.detail
            : '提交回答失败，请检查后重试',
        )
      }
      if (!isCurrentSubmission()) return false
      const status = action === 'answer' ? 'answered' : action === 'skip' ? 'skipped' : 'replied'
      updateQuestionCard(question.question_id, (current) =>
        applyQuestionResolution(current, {
          question_id: current.question_id,
          status,
          answers: (body.answers || []).map((answer) => ({
            ...answer,
            question: current.questions.find((item) => item.id === answer.question_id)?.question,
          })),
          text: body.text,
        })
      )
      return true
    } catch (error: any) {
      if (isCurrentSubmission() && error.name !== 'AbortError') {
        showToast({ type: 'error', message: error.message || '提交回答失败' })
      }
      return false
    } finally {
      if (questionSubmissionRef.current === controller) {
        questionSubmissionRef.current = null
        if (isCurrentBotRequest(botId, requestEpoch)) setSubmittingQuestionId(null)
      }
    }
  }

  return {
    isResolvingApproval,
    submittingQuestionId,
    invalidateInteractionRequests,
    handleApprovalDecision,
    handleQuestionResponse,
  }
}
