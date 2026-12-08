import { useEffect, type ChangeEvent, type Dispatch, type KeyboardEvent, type RefObject, type SetStateAction } from 'react'
import type { AgentQuestionData } from '@/lib/agent-questions'
import { commandQuery, insertCommand, type SlashCommand } from '@/lib/slash-commands'
import type { BotSummary } from './drawer/types'

interface UseAgentComposerOptions {
  activeBotId: string
  inputMessage: string
  pendingQuestion?: AgentQuestionData
  isGenerating: boolean
  hasAttachments: boolean
  submittingQuestionId: string | null
  requestEpochRef: { current: number }
  textareaRef: RefObject<HTMLTextAreaElement | null>
  mentionDropdownRef: RefObject<HTMLDivElement | null>
  isSlashMenuOpen: boolean
  selectedSlashIndex: number
  filteredSlashCommands: SlashCommand[]
  isMentionDropdownOpen: boolean
  selectedMentionIndex: number
  filteredMentionBots: BotSummary[]
  setInputMessage: Dispatch<SetStateAction<string>>
  setIsSlashMenuOpen: Dispatch<SetStateAction<boolean>>
  setSelectedSlashIndex: Dispatch<SetStateAction<number>>
  setIsMentionDropdownOpen: Dispatch<SetStateAction<boolean>>
  setSelectedMentionIndex: Dispatch<SetStateAction<number>>
  setMentionFilter: Dispatch<SetStateAction<string>>
  canSubmit: () => boolean
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  handleSendMessage: () => Promise<boolean>
  submitQuestionReply: (question: AgentQuestionData, text: string) => Promise<boolean>
  onReplyWithAttachments: () => void
}

export function useAgentComposer({
  activeBotId,
  inputMessage,
  pendingQuestion,
  isGenerating,
  hasAttachments,
  submittingQuestionId,
  requestEpochRef,
  textareaRef,
  mentionDropdownRef,
  isSlashMenuOpen,
  selectedSlashIndex,
  filteredSlashCommands,
  isMentionDropdownOpen,
  selectedMentionIndex,
  filteredMentionBots,
  setInputMessage,
  setIsSlashMenuOpen,
  setSelectedSlashIndex,
  setIsMentionDropdownOpen,
  setSelectedMentionIndex,
  setMentionFilter,
  canSubmit,
  isCurrentBotRequest,
  handleSendMessage,
  submitQuestionReply,
  onReplyWithAttachments,
}: UseAgentComposerOptions) {
  const handleSelectSlashCommand = (command: SlashCommand) => {
    setInputMessage(insertCommand(inputMessage, command))
    setIsSlashMenuOpen(false)
    setIsMentionDropdownOpen(false)
    requestAnimationFrame(() => textareaRef.current?.focus())
  }

  // 点击外部关闭 @智能体协同下拉框与 / Slash 命令菜单
  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      const target = e.target as Node | null
      if (
        mentionDropdownRef.current &&
        target &&
        !mentionDropdownRef.current.contains(target) &&
        textareaRef.current &&
        !textareaRef.current.contains(target)
      ) {
        setIsMentionDropdownOpen(false)
      }
      if (target instanceof Element && !target.closest('[data-slash-composer]')) {
        setIsSlashMenuOpen(false)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [])

  const handleInputChange = (e: ChangeEvent<HTMLTextAreaElement>) => {
    const val = e.target.value
    setInputMessage(val)
    setIsSlashMenuOpen(!pendingQuestion && !isGenerating && commandQuery(val) !== null)
    setSelectedSlashIndex(0)

    const cursorPos = e.target.selectionStart ?? val.length
    const textBeforeCursor = val.slice(0, cursorPos)
    const match = textBeforeCursor.match(/@([^\s@]*)$/)
    if (match) {
      setMentionFilter(match[1])
      setIsMentionDropdownOpen(true)
      setSelectedMentionIndex(0)
    } else {
      setIsMentionDropdownOpen(false)
    }
  }

  const handleInputKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.nativeEvent.isComposing) return
    if (isSlashMenuOpen && !pendingQuestion && !isGenerating) {
      if (e.key === 'Escape') {
        e.preventDefault()
        setIsSlashMenuOpen(false)
        return
      }
      if (filteredSlashCommands.length > 0) {
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          e.preventDefault()
          setSelectedSlashIndex(index => (index + (e.key === 'ArrowDown' ? 1 : -1) + filteredSlashCommands.length) % filteredSlashCommands.length)
          return
        }
        if (e.key === 'Enter' || e.key === 'Tab') {
          e.preventDefault()
          handleSelectSlashCommand(filteredSlashCommands[selectedSlashIndex] || filteredSlashCommands[0])
          return
        }
      }
    }
    if (isMentionDropdownOpen && filteredMentionBots.length > 0) {
      if (e.key === 'ArrowDown') {
        e.preventDefault()
        setSelectedMentionIndex((prev) => (prev + 1) % filteredMentionBots.length)
        return
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault()
        setSelectedMentionIndex((prev) => (prev - 1 + filteredMentionBots.length) % filteredMentionBots.length)
        return
      }
      if (e.key === 'Enter' || e.key === 'Tab') {
        e.preventDefault()
        handleSelectMentionBot(filteredMentionBots[selectedMentionIndex] || filteredMentionBots[0])
        return
      }
      if (e.key === 'Escape') {
        e.preventDefault()
        setIsMentionDropdownOpen(false)
        return
      }
    }

    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      void handleComposerSubmit()
    }
  }

  // While the agent waits on a question, the composer answers it instead of
  // starting a new turn (which would stop the waiting run).
  const handleComposerSubmit = async () => {
    if (!canSubmit()) return
    if (!pendingQuestion) {
      handleSendMessage()
      return
    }
    const text = inputMessage.trim()
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!text || submittingQuestionId) return
    if (hasAttachments) {
      onReplyWithAttachments()
      return
    }
    if (await submitQuestionReply(pendingQuestion, text) && isCurrentBotRequest(botId, requestEpoch)) {
      setInputMessage(current => current === inputMessage ? '' : current)
    }
  }

  const handleSelectMentionBot = (bot: BotSummary) => {
    const textarea = textareaRef.current
    const cursorPos = textarea?.selectionStart ?? inputMessage.length
    const textBeforeCursor = inputMessage.slice(0, cursorPos)
    const textAfterCursor = inputMessage.slice(cursorPos)
    const replacedBefore = textBeforeCursor.replace(/@([^\s@]*)$/, `@${bot.name} `)
    const nextVal = replacedBefore + textAfterCursor
    setInputMessage(nextVal)
    setIsMentionDropdownOpen(false)
    setTimeout(() => {
      if (textarea) {
        textarea.focus()
        const newPos = replacedBefore.length
        textarea.setSelectionRange(newPos, newPos)
      }
    }, 10)
  }

  const handleStartMention = () => {
    const prefix = !inputMessage || inputMessage.endsWith(' ') ? inputMessage : inputMessage + ' '
    setInputMessage(prefix + '@')
    setMentionFilter('')
    setIsMentionDropdownOpen(true)
    setSelectedMentionIndex(0)
    setTimeout(() => textareaRef.current?.focus(), 10)
  }

  return {
    handleInputChange,
    handleInputKeyDown,
    handleComposerSubmit,
    handleSelectSlashCommand,
    handleSelectMentionBot,
    handleStartMention,
  }
}
