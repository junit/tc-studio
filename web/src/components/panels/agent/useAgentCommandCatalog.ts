import { useEffect, useMemo, useRef, useState } from 'react'
import { getAccessToken } from '@/lib/auth'
import { commandQuery, filterCommands, selectedCommand, type SlashCommand } from '@/lib/slash-commands'
import type { BotSummary } from './drawer/types'

interface UseAgentCommandCatalogOptions {
  activeBotId: string
  packagesRefresh: number
  identitySubject: string
  authMode: string
  inputMessage: string
  hasPendingQuestion: boolean
  bots: BotSummary[]
  mentionFilter: string
}

export function useAgentCommandCatalog({
  activeBotId,
  packagesRefresh,
  identitySubject,
  authMode,
  inputMessage,
  hasPendingQuestion,
  bots,
  mentionFilter,
}: UseAgentCommandCatalogOptions) {
  const [slashCommands, setSlashCommands] = useState<SlashCommand[]>([])
  const [slashCommandsLoading, setSlashCommandsLoading] = useState(false)
  const [slashCommandsError, setSlashCommandsError] = useState('')

  // Ignore initial empty -> resolved identity hydration to avoid aborting the first /commands fetch.
  const identityRef = useRef({ subject: identitySubject, authMode, version: 0 })
  if (identitySubject !== identityRef.current.subject || authMode !== identityRef.current.authMode) {
    const wasUninitialized = !identityRef.current.subject && !identityRef.current.authMode
    identityRef.current = {
      subject: identitySubject,
      authMode,
      version: wasUninitialized ? identityRef.current.version : identityRef.current.version + 1,
    }
  }
  const identityVersion = identityRef.current.version

  useEffect(() => {
    setSlashCommands([])
    setSlashCommandsError('')
    setSlashCommandsLoading(Boolean(activeBotId))
    if (!activeBotId) return

    const controller = new AbortController()
    const token = getAccessToken()
    const isCurrent = () => !controller.signal.aborted && token === getAccessToken()
    const loadCommands = async () => {
      try {
        const response = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/commands`, {
          signal: controller.signal,
        })
        if (!response.ok) throw new Error('无法读取命令列表，请稍后重试')
        const data = await response.json()
        if (isCurrent()) setSlashCommands(data.commands || [])
      } catch (error) {
        if (isCurrent()) setSlashCommandsError(error instanceof Error ? error.message : '无法读取命令列表，请稍后重试')
      } finally {
        if (isCurrent()) setSlashCommandsLoading(false)
      }
    }

    void loadCommands()
    return () => controller.abort()
  }, [activeBotId, packagesRefresh, identityVersion])

  const slashQuery = commandQuery(inputMessage)
  const filteredSlashCommands = useMemo(
    () => filterCommands(slashCommands, slashQuery ?? ''),
    [slashCommands, slashQuery],
  )
  const activeSlashCommand = hasPendingQuestion ? undefined : selectedCommand(inputMessage, slashCommands)
  const filteredMentionBots = useMemo(() => {
    const keyword = mentionFilter.trim().toLowerCase()
    if (!keyword) return bots
    return bots.filter(bot => [bot.name, bot.id, bot.description ?? '']
      .some(value => value.toLowerCase().includes(keyword)))
  }, [bots, mentionFilter])

  return {
    slashCommands,
    slashCommandsLoading,
    slashCommandsError,
    slashQuery,
    filteredSlashCommands,
    activeSlashCommand,
    filteredMentionBots,
  }
}
