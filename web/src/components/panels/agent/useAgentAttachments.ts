import {
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type ClipboardEvent,
  type DragEvent,
} from 'react'
import type { AttachmentData } from './types'

interface UseAgentAttachmentsOptions {
  activeBotId: string
  requestEpochRef: { current: number }
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  showToast: (
    toast: { type: 'success' | 'error'; message: string },
    duration?: number,
  ) => void
}

export function useAgentAttachments({
  activeBotId,
  requestEpochRef,
  isCurrentBotRequest,
  showToast,
}: UseAgentAttachmentsOptions) {
  const [attachedFiles, setAttachedFiles] = useState<AttachmentData[]>([])
  const attachedFilesRef = useRef(attachedFiles)
  attachedFilesRef.current = attachedFiles
  const localPreviewUrlsRef = useRef<Set<string>>(new Set())
  const [isUploadingFile, setIsUploadingFile] = useState(false)
  const [isDraggingOver, setIsDraggingOver] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)

  const revokeLocalPreviewUrl = (url?: string) => {
    if (
      url
      && url.startsWith('blob:')
      && localPreviewUrlsRef.current.delete(url)
    ) {
      URL.revokeObjectURL(url)
    }
  }

  const revokeDetachedPreviewUrls = (
    nextMessages: Array<{ attachments?: AttachmentData[] }>,
  ) => {
    const retained = new Set<string>()
    for (const message of [
      ...nextMessages,
      { attachments: attachedFilesRef.current },
    ]) {
      for (const attachment of message.attachments || []) {
        if (attachment.data_url?.startsWith('blob:')) {
          retained.add(attachment.data_url)
        }
      }
    }
    for (const url of [...localPreviewUrlsRef.current]) {
      if (!retained.has(url)) revokeLocalPreviewUrl(url)
    }
  }

  const resetAttachments = () => {
    for (const url of localPreviewUrlsRef.current) {
      URL.revokeObjectURL(url)
    }
    localPreviewUrlsRef.current.clear()
    setAttachedFiles([])
    setIsUploadingFile(false)
    setIsDraggingOver(false)
  }

  useEffect(() => {
    const tracked = localPreviewUrlsRef.current
    return () => {
      tracked.forEach((url) => URL.revokeObjectURL(url))
      tracked.clear()
    }
  }, [])

  const uploadFiles = async (files: FileList | File[]) => {
    if (!files || files.length === 0) return
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    let pendingPreviewUrl: string | undefined
    setIsUploadingFile(true)
    try {
      for (const file of Array.from(files)) {
        if (!isCurrentBotRequest(botId, requestEpoch)) return

        let localPreviewUrl: string | undefined
        if (file.type.startsWith('image/')) {
          try {
            localPreviewUrl = URL.createObjectURL(file)
            pendingPreviewUrl = localPreviewUrl
            localPreviewUrlsRef.current.add(localPreviewUrl)
          } catch (error) {
            console.warn('Failed to create local preview URL', error)
          }
        }

        const formData = new FormData()
        formData.append('file', file)
        const response = await fetch(
          `/api/agent/bots/${botId}/upload`,
          {
            method: 'POST',
            body: formData,
          },
        )
        if (response.ok) {
          const data = await response.json()
          if (!isCurrentBotRequest(botId, requestEpoch)) {
            revokeLocalPreviewUrl(localPreviewUrl)
            return
          }
          if (data.file) {
            setAttachedFiles((previous) => [
              ...previous,
              {
                ...data.file,
                data_url: localPreviewUrl || data.file.data_url,
              },
            ])
            pendingPreviewUrl = undefined
            showToast(
              {
                type: 'success',
                message: `已成功解析附件「${file.name}」`,
              },
              2500,
            )
          } else {
            revokeLocalPreviewUrl(localPreviewUrl)
          }
        } else {
          revokeLocalPreviewUrl(localPreviewUrl)
          if (isCurrentBotRequest(botId, requestEpoch)) {
            showToast(
              {
                type: 'error',
                message: `文件「${file.name}」上传失败`,
              },
              3500,
            )
          }
        }
      }
    } catch (error) {
      revokeLocalPreviewUrl(pendingPreviewUrl)
      if (isCurrentBotRequest(botId, requestEpoch)) {
        const message = error instanceof Error ? error.message : '网络连接失败'
        showToast({
          type: 'error',
          message: `附件上传异常: ${message}`,
        })
      }
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        setIsUploadingFile(false)
        if (fileInputRef.current) fileInputRef.current.value = ''
      }
    }
  }

  const handleFileInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    if (event.target.files && event.target.files.length > 0) {
      uploadFiles(event.target.files)
    }
  }

  const handlePaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    if (
      event.clipboardData
      && event.clipboardData.files
      && event.clipboardData.files.length > 0
    ) {
      event.preventDefault()
      uploadFiles(event.clipboardData.files)
    }
  }

  const handleDragOver = (event: DragEvent) => {
    event.preventDefault()
    event.stopPropagation()
    setIsDraggingOver(true)
  }

  const handleDragLeave = (event: DragEvent) => {
    event.preventDefault()
    event.stopPropagation()
    setIsDraggingOver(false)
  }

  const handleDrop = (event: DragEvent) => {
    event.preventDefault()
    event.stopPropagation()
    setIsDraggingOver(false)
    if (event.dataTransfer?.files && event.dataTransfer.files.length > 0) {
      uploadFiles(event.dataTransfer.files)
    }
  }

  return {
    attachedFiles,
    attachedFilesRef,
    setAttachedFiles,
    isUploadingFile,
    isDraggingOver,
    fileInputRef,
    uploadFiles,
    handleFileInputChange,
    handlePaste,
    handleDragOver,
    handleDragLeave,
    handleDrop,
    revokeLocalPreviewUrl,
    revokeDetachedPreviewUrls,
    resetAttachments,
  }
}
