import { useCallback, useState } from 'react'
import { downloadWithAuth } from '@/lib/auth'
import { extractApiError } from '@/lib/http'
import type { BotFileItem } from './drawer/types'

interface UseAgentFilesOptions {
  activeBotId: string
  requestEpochRef: { current: number }
  botSwitchAbortRef?: { current: AbortController | null }
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  loadBotDetails: (botId: string, requestEpoch?: number) => Promise<void>
  showToast: (
    toast: { type: 'success' | 'error'; message: string },
    duration?: number,
  ) => void
}

export function useAgentFiles({
  activeBotId,
  requestEpochRef,
  botSwitchAbortRef,
  isCurrentBotRequest,
  loadBotDetails,
  showToast,
}: UseAgentFilesOptions) {
  const [botFiles, setBotFiles] = useState<BotFileItem[]>([])
  const [isLoadingFiles, setIsLoadingFiles] = useState(false)
  const [isCleaningFiles, setIsCleaningFiles] = useState(false)

  const fetchBotFiles = useCallback(
    async (botId?: string, requestEpoch = requestEpochRef.current) => {
      const targetId = botId || activeBotId
      if (!targetId) return
      const signal = botSwitchAbortRef?.current?.signal
      setIsLoadingFiles(true)
      try {
        const response = await fetch(`/api/agent/bots/${targetId}/files`, { signal })
        if (response.ok) {
          const data = await response.json()
          if (isCurrentBotRequest(targetId, requestEpoch)) {
            setBotFiles(data.files || [])
          }
        }
      } catch (error: any) {
        if (error?.name !== 'AbortError') {
          console.error('Failed to fetch bot files', error)
        }
      } finally {
        if (isCurrentBotRequest(targetId, requestEpoch)) {
          setIsLoadingFiles(false)
        }
      }
    },
    [activeBotId, botSwitchAbortRef, isCurrentBotRequest, requestEpochRef],
  )

  const handleDeleteBotFile = async (filename: string) => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!botId || !window.confirm(`确定要彻底删除文件「${filename}」吗？`)) {
      return
    }
    try {
      const response = await fetch(
        `/api/agent/bots/${botId}/files/${encodeURIComponent(filename)}`,
        { method: 'DELETE' },
      )
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      if (response.ok) {
        showToast({ type: 'success', message: '文件已彻底删除' })
        fetchBotFiles(botId, requestEpoch)
        loadBotDetails(botId, requestEpoch)
      } else {
        showToast({ type: 'error', message: await extractApiError(response, '删除文件失败') })
      }
    } catch {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        showToast({ type: 'error', message: '删除网络异常' })
      }
    }
  }

  const handleCleanupOrphanFiles = async () => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!botId) return
    setIsCleaningFiles(true)
    try {
      const response = await fetch(
        `/api/agent/bots/${botId}/files/cleanup`,
        { method: 'POST' },
      )
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      if (response.ok) {
        const data = await response.json()
        if (!isCurrentBotRequest(botId, requestEpoch)) return
        showToast({
          type: 'success',
          message: `已成功清理 ${data.cleaned_count || 0} 个无用孤儿文件`,
        })
        fetchBotFiles(botId, requestEpoch)
        loadBotDetails(botId, requestEpoch)
      } else {
        showToast({ type: 'error', message: await extractApiError(response, '清理失败') })
      }
    } catch {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        showToast({ type: 'error', message: '清理网络异常' })
      }
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        setIsCleaningFiles(false)
      }
    }
  }

  const handleExportAllFiles = () => {
    downloadWithAuth(
      `/api/agent/bots/${activeBotId}/files-export`,
      `${activeBotId}_files.zip`,
    ).catch((error) => {
      showToast({
        type: 'error',
        message: error.message || '下载失败',
      })
    })
  }

  const handleBatchDeleteBotFiles = async (filenames: string[]): Promise<boolean> => {
    const uniqueNames = Array.from(new Set(filenames.filter(Boolean)))
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!botId || uniqueNames.length === 0) return false
    if (!window.confirm(`确定要批量彻底删除选中的 ${uniqueNames.length} 个文件吗？`)) {
      return false
    }
    try {
      const response = await fetch(
        `/api/agent/bots/${botId}/files/batch-delete`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ filenames: uniqueNames }),
        },
      )
      if (!isCurrentBotRequest(botId, requestEpoch)) return false
      if (response.ok) {
        const data = await response.json()
        showToast({ type: 'success', message: `已批量删除 ${data.deleted_count ?? uniqueNames.length} 个文件` })
        fetchBotFiles(botId, requestEpoch)
        loadBotDetails(botId, requestEpoch)
        return true
      }
      showToast({ type: 'error', message: await extractApiError(response, '批量删除文件失败') })
    } catch {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        showToast({ type: 'error', message: '批量删除网络异常' })
      }
    }
    return false
  }

  return {
    botFiles,
    setBotFiles,
    isLoadingFiles,
    setIsLoadingFiles,
    isCleaningFiles,
    fetchBotFiles,
    handleDeleteBotFile,
    handleBatchDeleteBotFiles,
    handleCleanupOrphanFiles,
    handleExportAllFiles,
  }
}
