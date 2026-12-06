import { useCallback, useRef, useState, type ChangeEvent } from 'react'
import type { KnowledgeDoc } from './drawer/types'

interface UseAgentKnowledgeOptions {
  activeBotId: string
  requestEpochRef: { current: number }
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
}

export function useAgentKnowledge({
  activeBotId,
  requestEpochRef,
  isCurrentBotRequest,
}: UseAgentKnowledgeOptions) {
  const [knowledgeDocs, setKnowledgeDocs] = useState<KnowledgeDoc[]>([])
  const [isLoadingKnowledge, setIsLoadingKnowledge] = useState(false)
  const [isUploadingKnowledge, setIsUploadingKnowledge] = useState(false)
  const [knowledgeSearchQuery, setKnowledgeSearchQuery] = useState('')
  const [knowledgeSearchResults, setKnowledgeSearchResults] = useState<any[]>([])
  const [isSearchingKnowledge, setIsSearchingKnowledge] = useState(false)
  const [hasSearchedKnowledge, setHasSearchedKnowledge] = useState(false)
  const knowledgeFileInputRef = useRef<HTMLInputElement>(null)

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
          await fetchKnowledgeDocs(botId, requestEpoch)
        }
      } else {
        const error = await response.json()
        window.alert(error.detail || '上传知识库文档失败')
      }
    } catch (error) {
      console.error('Upload knowledge error:', error)
      window.alert('上传知识库文档异常')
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
      if (response.ok && isCurrentBotRequest(botId, requestEpoch)) {
        setKnowledgeDocs((previous) =>
          previous.map((doc) =>
            doc.id === docId
              ? { ...doc, enabled: !currentEnabled }
              : doc,
          ),
        )
      }
    } catch (error) {
      console.error('Toggle knowledge error:', error)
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
      if (response.ok && isCurrentBotRequest(botId, requestEpoch)) {
        setKnowledgeDocs((previous) =>
          previous.filter((doc) => doc.id !== docId),
        )
      }
    } catch (error) {
      console.error('Delete knowledge doc error:', error)
    }
  }

  const handleTestSearchKnowledge = async () => {
    const query = knowledgeSearchQuery.trim()
    if (!query || !activeBotId) return
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    try {
      setIsSearchingKnowledge(true)
      setHasSearchedKnowledge(true)
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/search`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ query, top_k: 4 }),
        },
      )
      if (response.ok) {
        const data = await response.json()
        if (!isCurrentBotRequest(botId, requestEpoch)) return
        setKnowledgeSearchResults(data.results || [])
      }
    } catch (error) {
      console.error('Search knowledge error:', error)
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) {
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
