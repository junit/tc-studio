import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type Dispatch,
  type SetStateAction,
  type WheelEvent,
} from 'react'
import { executionStatus } from './runUtils'
import type { ChatMessage } from './types'

interface UseAgentHistoryScrollOptions {
  activeBotId: string
  messages: ChatMessage[]
  isGenerating: boolean
  hasMoreHistory: boolean
  requestEpochRef: { current: number }
  historyRequestSequenceRef: { current: number }
  historyDeleteControllerRef: { current: AbortController | null }
  isCurrentPanel: () => boolean
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>
  setHasMoreHistory: Dispatch<SetStateAction<boolean>>
  setTotalHistoryCount: Dispatch<SetStateAction<number>>
}

export function useAgentHistoryScroll({
  activeBotId,
  messages,
  isGenerating,
  hasMoreHistory,
  requestEpochRef,
  historyRequestSequenceRef,
  historyDeleteControllerRef,
  isCurrentPanel,
  isCurrentBotRequest,
  setMessages,
  setHasMoreHistory,
  setTotalHistoryCount,
}: UseAgentHistoryScrollOptions) {
  const messagesContainerRef = useRef<HTMLDivElement>(null)
  const userScrolledUpRef = useRef(false)
  const isProgrammaticScrollRef = useRef(false)
  const lastScrollTopRef = useRef(0)
  const earlierHistoryRequestRef = useRef<AbortController | null>(null)
  const historyAnchorRef = useRef<{
    message: HTMLElement
    offset: number
    isCurrent: () => boolean
  } | null>(null)
  const [showScrollBottom, setShowScrollBottom] = useState(false)
  const [isLoadingMoreHistory, setIsLoadingMoreHistory] = useState(false)

  const cancelEarlierHistory = () => {
    earlierHistoryRequestRef.current?.abort()
    earlierHistoryRequestRef.current = null
    historyAnchorRef.current = null
    if (isCurrentPanel()) setIsLoadingMoreHistory(false)
  }

  const setScrollTop = (container: HTMLDivElement, top: number) => {
    isProgrammaticScrollRef.current = true
    container.scrollTop = top
    lastScrollTopRef.current = container.scrollTop
    requestAnimationFrame(() => {
      isProgrammaticScrollRef.current = false
    })
  }

  const loadEarlierHistory = async () => {
    const firstMessageId = messages[0]?.id
    if (!isCurrentPanel() || !activeBotId || !firstMessageId || !hasMoreHistory
      || isLoadingMoreHistory || earlierHistoryRequestRef.current || historyDeleteControllerRef.current) return

    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    const historySequence = historyRequestSequenceRef.current
    const controller = new AbortController()
    earlierHistoryRequestRef.current = controller
    const isCurrentHistory = () => isCurrentBotRequest(botId, requestEpoch)
      && historySequence === historyRequestSequenceRef.current

    userScrolledUpRef.current = true
    setIsLoadingMoreHistory(true)

    try {
      const response = await fetch(`/api/agent/bots/${botId}/history?limit=20&before_id=${encodeURIComponent(firstMessageId)}`, {
        signal: controller.signal,
      })
      if (!response.ok) throw new Error('拉取更早历史失败')
      const data = await response.json()
      if (!isCurrentHistory() || earlierHistoryRequestRef.current !== controller) return
      if (!data.history?.length) {
        setHasMoreHistory(false)
        return
      }

      const olderMessages: ChatMessage[] = data.history.map((history: any) => ({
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

      const container = messagesContainerRef.current
      if (container && userScrolledUpRef.current) {
        const viewport = container.getBoundingClientRect()
        for (const message of container.querySelectorAll<HTMLElement>('[data-chat-message]')) {
          const bounds = message.getBoundingClientRect()
          if (bounds.top < viewport.bottom && bounds.bottom > viewport.top) {
            historyAnchorRef.current = { message, offset: bounds.top - viewport.top, isCurrent: isCurrentHistory }
            break
          }
        }
      }
      setMessages((previous) => [...olderMessages, ...previous])
      setHasMoreHistory(Boolean(data.has_more))
      setTotalHistoryCount(data.total || 0)
    } catch (error) {
      if (!controller.signal.aborted) console.error('Failed to load earlier history:', error)
    } finally {
      if (earlierHistoryRequestRef.current === controller) {
        earlierHistoryRequestRef.current = null
        if (isCurrentBotRequest(botId, requestEpoch)) setIsLoadingMoreHistory(false)
      }
    }
  }

  const handleWheel = (event: WheelEvent<HTMLDivElement>) => {
    if (event.deltaY < 0) {
      userScrolledUpRef.current = true
    } else if (event.deltaY > 0) {
      const container = messagesContainerRef.current
      if (container && container.scrollHeight - container.scrollTop - container.clientHeight <= 40) {
        userScrolledUpRef.current = false
        setShowScrollBottom(false)
      }
    }
  }

  const handleScroll = () => {
    const container = messagesContainerRef.current
    if (!container) return

    const currentTop = container.scrollTop
    const isScrollingUp = currentTop < lastScrollTopRef.current
    lastScrollTopRef.current = currentTop
    if (isProgrammaticScrollRef.current) return

    const distanceFromBottom = container.scrollHeight - currentTop - container.clientHeight
    if (isScrollingUp) {
      userScrolledUpRef.current = true
    } else if (distanceFromBottom <= 40) {
      userScrolledUpRef.current = false
    }

    if (distanceFromBottom > 160) {
      setShowScrollBottom(true)
    } else if (distanceFromBottom <= 50) {
      setShowScrollBottom(false)
    }

    if (currentTop <= 60) void loadEarlierHistory()
  }

  const scrollToBottom = () => {
    userScrolledUpRef.current = false
    setShowScrollBottom(false)
    const container = messagesContainerRef.current
    if (container) setScrollTop(container, container.scrollHeight)
  }

  useLayoutEffect(() => {
    const anchor = historyAnchorRef.current
    historyAnchorRef.current = null
    const container = messagesContainerRef.current
    if (!anchor?.isCurrent() || !userScrolledUpRef.current || !container?.contains(anchor.message)) return

    const offset = anchor.message.getBoundingClientRect().top - container.getBoundingClientRect().top
    if (offset !== anchor.offset) setScrollTop(container, container.scrollTop + offset - anchor.offset)
  }, [messages])

  useEffect(() => {
    const container = messagesContainerRef.current
    if (container && !userScrolledUpRef.current) setScrollTop(container, container.scrollHeight)
  }, [messages, isGenerating])

  return {
    messagesContainerRef,
    userScrolledUpRef,
    showScrollBottom,
    setShowScrollBottom,
    isLoadingMoreHistory,
    cancelEarlierHistory,
    loadEarlierHistory,
    handleScroll,
    handleWheel,
    scrollToBottom,
  }
}
