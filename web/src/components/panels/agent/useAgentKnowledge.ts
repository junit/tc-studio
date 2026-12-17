import { useCallback, useEffect, useRef, useState, type ChangeEvent } from 'react'
import { extractApiError } from '@/lib/http'
import type { KnowledgeDoc } from './drawer/types'

interface UseAgentKnowledgeOptions {
  activeBotId: string
  requestEpochRef: { current: number }
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  showToast?: (
    toast: { type: 'success' | 'info' | 'warning' | 'error'; message: string },
    duration?: number,
  ) => void
}

export function useAgentKnowledge({
  activeBotId,
  requestEpochRef,
  isCurrentBotRequest,
  showToast,
}: UseAgentKnowledgeOptions) {
  const [knowledgeDocs, setKnowledgeDocs] = useState<KnowledgeDoc[]>([])
  const [isLoadingKnowledge, setIsLoadingKnowledge] = useState(false)
  const [isUploadingKnowledge, setIsUploadingKnowledge] = useState(false)
  const [knowledgeSearchQuery, setKnowledgeSearchQuery] = useState('')
  const [knowledgeSearchResults, setKnowledgeSearchResults] = useState<any[]>([])
  const [isSearchingKnowledge, setIsSearchingKnowledge] = useState(false)
  const [hasSearchedKnowledge, setHasSearchedKnowledge] = useState(false)
  const knowledgeFileInputRef = useRef<HTMLInputElement>(null)
  const searchAbortRef = useRef<AbortController | null>(null)
  const searchEpochRef = useRef(0)

  useEffect(() => {
    searchAbortRef.current?.abort()
    searchAbortRef.current = null
    searchEpochRef.current += 1
    setIsSearchingKnowledge(false)
    return () => {
      searchAbortRef.current?.abort()
      searchAbortRef.current = null
    }
  }, [activeBotId])

  const fetchKnowledgeDocs = useCallback(
    async (botId?: string, requestEpoch = requestEpochRef.current) => {
      const targetId = botId || activeBotId
      if (!targetId) return
      try {
        setIsLoadingKnowledge(true)
        const response = await fetch(
          `/api/agent/bots/${targetId}/knowledge/docs`,
        )
        if (response.ok) {
          const data = await response.json()
          if (isCurrentBotRequest(targetId, requestEpoch)) {
            setKnowledgeDocs(data.docs || [])
          }
        }
      } catch (error) {
        console.error('Failed to fetch knowledge docs:', error)
      } finally {
        if (isCurrentBotRequest(targetId, requestEpoch)) {
          setIsLoadingKnowledge(false)
        }
      }
    },
    [activeBotId, isCurrentBotRequest, requestEpochRef],
  )

  const handleUploadKnowledge = async (
    event: ChangeEvent<HTMLInputElement>,
  ) => {
    const file = event.target.files?.[0]
    if (!file || !activeBotId) return
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    try {
      setIsUploadingKnowledge(true)
      const formData = new FormData()
      formData.append('file', file)
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/upload`,
        {
          method: 'POST',
          body: formData,
        },
      )
      if (response.ok) {
        if (isCurrentBotRequest(botId, requestEpoch)) {
          showToast?.({ type: 'success', message: `知识文档「${file.name}」已上传并完成索引` })
          await fetchKnowledgeDocs(botId, requestEpoch)
        }
      } else {
        const msg = await extractApiError(response, '上传知识库文档失败')
        showToast?.({ type: 'error', message: msg })
      }
    } catch (error: any) {
      console.error('Upload knowledge error:', error)
      showToast?.({ type: 'error', message: error?.message ? `上传知识库文档异常: ${error.message}` : '上传知识库文档异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        setIsUploadingKnowledge(false)
      }
      event.target.value = ''
    }
  }

  const handleToggleKnowledgeDoc = async (
    docId: string,
    currentEnabled: boolean,
  ) => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    try {
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/docs/${docId}`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: !currentEnabled }),
        },
      )
      if (response.ok) {
        if (isCurrentBotRequest(botId, requestEpoch)) {
          setKnowledgeDocs((previous) =>
            previous.map((doc) =>
              doc.id === docId
                ? { ...doc, enabled: !currentEnabled }
                : doc,
            ),
          )
        }
      } else {
        showToast?.({ type: 'error', message: await extractApiError(response, '切换知识文档状态失败') })
      }
    } catch (error) {
      console.error('Toggle knowledge error:', error)
      showToast?.({ type: 'error', message: '切换知识文档状态异常' })
    }
  }

  const handleDeleteKnowledgeDoc = async (docId: string) => {
    if (!window.confirm('确定要删除此知识库文档及其所有索引切片吗？')) {
      return
    }
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    try {
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/docs/${docId}`,
        { method: 'DELETE' },
      )
      if (response.ok) {
        if (isCurrentBotRequest(botId, requestEpoch)) {
          setKnowledgeDocs((previous) =>
            previous.filter((doc) => doc.id !== docId),
          )
          showToast?.({ type: 'success', message: '知识库文档已删除' })
        }
      } else {
        showToast?.({ type: 'error', message: await extractApiError(response, '删除知识库文档失败') })
      }
    } catch (error) {
      console.error('Delete knowledge doc error:', error)
      showToast?.({ type: 'error', message: '删除知识库文档异常' })
    }
  }

  const handleTestSearchKnowledge = async () => {
    const query = knowledgeSearchQuery.trim()
    if (!query || !activeBotId) return
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    searchAbortRef.current?.abort()
    const controller = new AbortController()
    searchAbortRef.current = controller
    const searchEpoch = ++searchEpochRef.current
    try {
      setIsSearchingKnowledge(true)
      setHasSearchedKnowledge(true)
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/search`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ query, top_k: 4 }),
          signal: controller.signal,
        },
      )
      if (response.ok) {
        const data = await response.json()
        if (
          controller.signal.aborted
          || searchEpoch !== searchEpochRef.current
          || !isCurrentBotRequest(botId, requestEpoch)
        ) return
        setKnowledgeSearchResults(data.results || [])
      } else {
        if (!controller.signal.aborted && searchEpoch === searchEpochRef.current) {
          showToast?.({ type: 'error', message: await extractApiError(response, '检索测试失败') })
        }
      }
    } catch (error: any) {
      if (error?.name !== 'AbortError') {
        console.error('Search knowledge error:', error)
        showToast?.({ type: 'error', message: '检索测试异常' })
      }
    } finally {
      if (searchAbortRef.current === controller) searchAbortRef.current = null
      if (searchEpoch === searchEpochRef.current && isCurrentBotRequest(botId, requestEpoch)) {
        setIsSearchingKnowledge(false)
      }
    }
  }

  return {
    knowledgeDocs,
    setKnowledgeDocs,
    isLoadingKnowledge,
    setIsLoadingKnowledge,
    isUploadingKnowledge,
    setIsUploadingKnowledge,
    knowledgeSearchQuery,
    setKnowledgeSearchQuery,
    knowledgeSearchResults,
    setKnowledgeSearchResults,
    isSearchingKnowledge,
    setIsSearchingKnowledge,
    hasSearchedKnowledge,
    setHasSearchedKnowledge,
    knowledgeFileInputRef,
    fetchKnowledgeDocs,
    handleUploadKnowledge,
    handleToggleKnowledgeDoc,
    handleDeleteKnowledgeDoc,
    handleTestSearchKnowledge,
  }
}
