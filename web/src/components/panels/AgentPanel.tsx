import React, { useState, useEffect, useLayoutEffect, useRef, useMemo, useCallback } from 'react'
import {
  Bot,
  Sparkles,
  Send,
  Square,
  Plus,
  Trash2,
  Edit3,
  Brain,
  Zap,
  Settings,
  AtSign,
  RefreshCw,
  Copy,
  Check,
  Shield,
  Search,
  ExternalLink,
  History,
  Key,
  Server,
  ArrowRight,
  FileText,
  Lock,
  ArrowDown,
  CheckCircle2,
  Loader2,
  Paperclip,
  FileSpreadsheet,
  Image as ImageIcon,
  X,
  Download,
  Share2,
  Globe,
  Menu,
  Blocks,
  MessageCircleQuestion,
  MessageSquarePlus,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  DEFAULT_BASE_URL,
  DEFAULT_MODEL_NAME,
  DEFAULT_PROVIDER_ID,
  getServiceBadgeClasses,
  getServiceMeta,
} from '@/lib/defaults'
import { CLOUD_SERVICES, useApiStore } from '@/stores/apiStore'
import { MarkdownView } from '@/components/common/MarkdownView'
import { CodeEditor } from '@/components/common/CodeEditor'
import { AuthenticatedImage } from '@/components/common/AuthenticatedImage'
import { downloadWithAuth, getAccessToken, openWithAuth } from '@/lib/auth'
import { SlashCommandMenu, SlashCommandSelection } from './agent/SlashCommandMenu'
import { AgentChatMessages } from './agent/AgentChatMessages'
import { ConsentGateCard, type ApprovalData } from './agent/ConsentGateCard'
import { AgentAssetDrawer, type AgentAssetTab } from './agent/AgentAssetDrawer'
import { findPendingQuestion } from '@/lib/agent-questions'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { LazyBoundary, lazyComponent } from '@/components/common/LazyBoundary'
import { copyText } from '@/lib/clipboard'
import { extractApiError } from '@/lib/http'
import { McpInputInbox } from './agent/McpInputInbox'
import type { ScriptSkillItem } from './agent/drawer/types'
import type {
  ActiveRunSummary,
  AttachmentData,
  ChatMessage,
} from './agent/types'
import { useAgentAttachments } from './agent/useAgentAttachments'
import { useAgentFiles } from './agent/useAgentFiles'
import { useAgentKnowledge } from './agent/useAgentKnowledge'
import { useAgentRun } from './agent/useAgentRun'
import { useAgentInteractions } from './agent/useAgentInteractions'
import { useAgentChat } from './agent/useAgentChat'
import { useAgentHistoryScroll } from './agent/useAgentHistoryScroll'
import { useAgentCommandCatalog } from './agent/useAgentCommandCatalog'
import { useAgentComposer } from './agent/useAgentComposer'
import {
  buildBotFilterOptions,
  classifyBotCategory,
  countRunningBots,
  filterAndSortBots,
  partitionBotSections,
} from './agent/botListUtils'
import {
  BotSummary,
  LLMConfigData,
} from './agent/drawer/types'


const AVATAR_PRESETS = ['🤖', '⚡', '🛡️', '🔍', '📊', '🚀', '💬', '👑', '🛠️', '🎯', '💡', '🐧', '🐱', '🦊', '🌐']

const AgentSettingsDialog = lazyComponent(() =>
  import('./agent/AgentSettingsDialog').then(({ AgentSettingsDialog }) => ({ default: AgentSettingsDialog }))
)
const ExtensionManagerDialog = lazyComponent(() =>
  import('./agent/ExtensionManagerDialog').then(({ ExtensionManagerDialog }) => ({ default: ExtensionManagerDialog }))
)
const AgentTopologyViewer = lazyComponent(() =>
  import('@/components/agent/AgentTopologyViewer').then(({ AgentTopologyViewer }) => ({ default: AgentTopologyViewer }))
)
const ScriptSkillEditor = lazyComponent(() =>
  import('./agent/ScriptSkillEditor').then(({ ScriptSkillEditor }) => ({ default: ScriptSkillEditor }))
)
const ScriptSkillReview = lazyComponent(() =>
  import('./agent/SkillReviewPanel').then(({ ScriptSkillReview }) => ({ default: ScriptSkillReview }))
)

function formatChatTime(timestamp?: string): string {
  if (!timestamp) return ''
  try {
    const date = new Date(timestamp)
    if (isNaN(date.getTime())) return ''
    const now = new Date()
    const isToday =
      date.getDate() === now.getDate() &&
      date.getMonth() === now.getMonth() &&
      date.getFullYear() === now.getFullYear()
    if (isToday) {
      return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })
    }
    const yesterday = new Date(now)
    yesterday.setDate(yesterday.getDate() - 1)
    const isYesterday =
      date.getDate() === yesterday.getDate() &&
      date.getMonth() === yesterday.getMonth() &&
      date.getFullYear() === yesterday.getFullYear()
    if (isYesterday) {
      return '昨天'
    }
    const isThisYear = date.getFullYear() === now.getFullYear()
    if (isThisYear) {
      return `${date.getMonth() + 1}/${date.getDate()}`
    }
    return `${date.getFullYear()}/${date.getMonth() + 1}/${date.getDate()}`
  } catch {
    return ''
  }
}

function getAttachmentIcon(category?: string, type?: string) {
  if (category === 'table' || type === 'xlsx' || type === 'csv' || type === 'xls') {
    return <FileSpreadsheet className="h-4 w-4 text-emerald-500" />
  }
  if (category === 'image') {
    return <ImageIcon className="h-4 w-4 text-purple-500" />
  }
  return <FileText className="h-4 w-4 text-blue-500" />
}

const BOT_AVATAR_PRESETS = [
  '🤖', '🛡️', '⚡', '🔍', '📊', '🛠️', '🎯', '💡',
  '🚀', '👑', '🧙', '🧭', '💬', '🎧', '🦾', '🧪',
]

const inferAvatarFromText = (text: string): string => {
  const t = text.toLowerCase()
  if (/风控|安全|拦截|黑名单|防护|违规|审核|security|risk/.test(t)) return '🛡️'
  if (/巡检|排查|监控|检测|诊断|健康|inspector|monitor/.test(t)) return '🔍'
  if (/群|社群|讨论组|成员|group/.test(t)) return '👥'
  if (/消息|聊天|对话|通知|推送|广播|撤回|msg|chat/.test(t)) return '💬'
  if (/数据|分析|统计|报表|对账|活跃|data|stats|metrics/.test(t)) return '📊'
  if (/运维|压测|性能|系统|高可用|ops|perf/.test(t)) return '⚡'
  if (/测试|验证|自动化|回归|test|qa/.test(t)) return '🧪'
  if (/客服|答疑|服务|接待|service|support/.test(t)) return '🎧'
  if (/文档|知识|帮助|规范|doc|wiki/.test(t)) return '📚'
  return '🤖'
}

export const AgentPanel: React.FC = () => {
  const showToast = useApiStore((state) => state.showToast)
  const apis = useApiStore((state) => state.apis)
  const activeServiceId = useApiStore((state) => state.activeServiceId)
  const cloudServices = useApiStore((state) => state.cloudServices)
  const availableServices = cloudServices.length > 0 ? cloudServices : CLOUD_SERVICES
  const totalApisCount =
    availableServices.reduce((sum, s) => sum + (s.api_count || 0), 0) || apis.length

  // 智能体列表与当前选中
  const [bots, setBots] = useState<BotSummary[]>([])
  const [isLoadingBots, setIsLoadingBots] = useState<boolean>(true)
  const [activeBotId, setActiveBotId] = useState<string>('')
  const [activeBot, setActiveBot] = useState<any>(null)

  // 智能体动态分类筛选、运行态过滤与搜索
  const [botFilter, setBotFilter] = useState<string>('all')
  const [onlyRunningBots, setOnlyRunningBots] = useState<boolean>(false)
  const [botSearchQuery, setBotSearchQuery] = useState<string>('')

  // 会话状态
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [durableApprovals, setDurableApprovals] = useState<ApprovalData[]>([])
  const [approvalHistory, setApprovalHistory] = useState<ApprovalData[]>([])
  const [showApprovalHistory, setShowApprovalHistory] = useState(false)
  const [loadingApprovalHistory, setLoadingApprovalHistory] = useState(false)
  const approvalHistoryAbortRef = useRef<AbortController | null>(null)
  const [hasMoreHistory, setHasMoreHistory] = useState<boolean>(false)
  const [totalHistoryCount, setTotalHistoryCount] = useState<number>(0)
  const [isLoadingHistory, setIsLoadingHistory] = useState<boolean>(false)
  const isChatHydrating = isLoadingBots || isLoadingHistory
  const [historyLoadError, setHistoryLoadError] = useState<string | null>(null)
  const [inputMessage, setInputMessage] = useState<string>('')
  const [isGenerating, setIsGenerating] = useState<boolean>(false)
  const [isStopping, setIsStopping] = useState(false)
  const [isClearingHistory, setIsClearingHistory] = useState(false)
  const [isStartingNewTopic, setIsStartingNewTopic] = useState(false)
  const historyDeleteControllerRef = useRef<AbortController | null>(null)
  const pendingQuestion = useMemo(() => {
    for (let index = messages.length - 1; index >= 0; index--) {
      const question = findPendingQuestion(messages[index].questionCards)
      if (question) return question
    }
    return undefined
  }, [messages])
  const lastAssistantMessageId = useMemo(
    () => [...messages].reverse().find((msg) => msg.role === 'assistant')?.id,
    [messages],
  )
  const abortControllerRef = useRef<AbortController | null>(null)
  const botSwitchAbortRef = useRef<AbortController | null>(null)
  const activeRunsInFlightRef = useRef<AbortController | null>(null)
  const isHistoryLoadingRef = useRef<boolean>(false)
  const activeBotIdRef = useRef(activeBotId)
  const botRequestEpochRef = useRef(0)
  const panelLifetimeRef = useRef({ mounted: true, token: getAccessToken() })
  const questionSubmissionRef = useRef<AbortController | null>(null)
  const approvalSubmissionRef = useRef<AbortController | null>(null)
  const historyRequestSequenceRef = useRef(0)
  const historyRetryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const streamRecoveryRef = useRef({ timer: null as ReturnType<typeof setTimeout> | null, attempts: 0, inFlight: false, retryRequested: false })
  const isCurrentPanel = () => panelLifetimeRef.current.mounted && panelLifetimeRef.current.token === getAccessToken()
  const isCurrentBotRequest = (botId: string, epoch: number) =>
    isCurrentPanel() && activeBotIdRef.current === botId && botRequestEpochRef.current === epoch
  const cancelStreamRecovery = () => {
    if (streamRecoveryRef.current.timer !== null) clearTimeout(streamRecoveryRef.current.timer)
    streamRecoveryRef.current = { timer: null, attempts: 0, inFlight: false, retryRequested: false }
  }
  const invalidateHistoryRequests = (resetRecovery = true) => {
    if (resetRecovery) cancelStreamRecovery()
    historyRequestSequenceRef.current++
    if (historyRetryTimerRef.current !== null) clearTimeout(historyRetryTimerRef.current)
    historyRetryTimerRef.current = null
    cancelEarlierHistory()
  }
  const scheduleStreamRecovery = (botId: string, epoch: number) => {
    if (!isCurrentBotRequest(botId, epoch) || historyDeleteControllerRef.current || isHistoryLoadingRef.current) return
    const recovery = streamRecoveryRef.current
    if (recovery.inFlight) { recovery.retryRequested = true; return }
    if (recovery.timer !== null) return
    const delay = Math.min(15000, 1000 * 2 ** Math.min(recovery.attempts++, 4))
    recovery.timer = setTimeout(async () => {
      recovery.timer = null
      if (!isCurrentBotRequest(botId, epoch) || abortControllerRef.current
        || historyDeleteControllerRef.current || isHistoryLoadingRef.current) return
      recovery.inFlight = true
      recovery.retryRequested = false
      try {
        await loadBotHistory(botId, epoch, true)
      } finally {
        recovery.inFlight = false
        if (streamRecoveryRef.current === recovery && recovery.retryRequested) scheduleStreamRecovery(botId, epoch)
      }
    }, delay)
  }
  const messagesEndRef = useRef<HTMLDivElement>(null)

  const {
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
  } = useAgentAttachments({
    activeBotId,
    requestEpochRef: botRequestEpochRef,
    isCurrentBotRequest,
    showToast,
  })

  // 全局所有智能体的后台运行状态（映射 bot_id -> ActiveRunSummary）
  const [activeRunsMap, setActiveRunsMap] = useState<Record<string, ActiveRunSummary>>({})
  const activeRunPollSequenceRef = useRef(0)
  const activeRunRevisionsRef = useRef<Record<string, number>>({})
  const lastTerminalRunRef = useRef<Record<string, string>>({})
  const markActiveRunChange = (botId: string) => {
    activeRunRevisionsRef.current[botId] = (activeRunRevisionsRef.current[botId] || 0) + 1
  }
  const isBotBusy = isGenerating || isStopping || activeRunsMap[activeBotId]?.status === 'running'

  const runningBotsCount = useMemo(
    () => countRunningBots(bots, activeRunsMap),
    [bots, activeRunsMap],
  )

  useEffect(() => {
    if (runningBotsCount === 0 && onlyRunningBots) {
      setOnlyRunningBots(false)
    }
  }, [runningBotsCount, onlyRunningBots])

  const botFilterOptions = useMemo(
    () => buildBotFilterOptions(bots, availableServices),
    [bots, availableServices],
  )

  useEffect(() => {
    if (botFilter !== 'all' && !botFilterOptions.some((opt) => opt.key === botFilter)) {
      setBotFilter('all')
    }
  }, [botFilter, botFilterOptions])

  const filteredBots = useMemo(
    () => filterAndSortBots(bots, activeRunsMap, availableServices, {
      filterKey: botFilter,
      searchQuery: botSearchQuery,
      onlyRunning: onlyRunningBots,
    }),
    [bots, activeRunsMap, availableServices, botFilter, botSearchQuery, onlyRunningBots],
  )

  const botSections = useMemo(
    () => partitionBotSections(filteredBots, activeRunsMap, {
      groupWhenLarge: botFilter === 'all' && !onlyRunningBots && !botSearchQuery.trim(),
    }),
    [filteredBots, activeRunsMap, botFilter, onlyRunningBots, botSearchQuery],
  )

  useLayoutEffect(() => {
    panelLifetimeRef.current.mounted = true
    return () => {
      panelLifetimeRef.current.mounted = false
      botRequestEpochRef.current++
      activeRunPollSequenceRef.current++
      invalidateHistoryRequests()
      invalidateInteractionRequests()
      abortControllerRef.current?.abort()
      abortControllerRef.current = null
      botSwitchAbortRef.current?.abort()
      botSwitchAbortRef.current = null
      activeRunsInFlightRef.current?.abort()
      activeRunsInFlightRef.current = null
      isHistoryLoadingRef.current = false
      historyDeleteControllerRef.current?.abort()
      historyDeleteControllerRef.current = null
    }
  }, [])

  // 查询全局正在运行的智能体任务列表（同时防止慢网下并发轮询打满连接池）
  const fetchActiveRuns = useCallback(async () => {
    if (!isCurrentPanel() || activeRunsInFlightRef.current) return
    const sequence = ++activeRunPollSequenceRef.current
    const revisions = { ...activeRunRevisionsRef.current }
    const token = getAccessToken()
    const pollController = new AbortController()
    activeRunsInFlightRef.current = pollController
    try {
      const res = await fetch('/api/agent/active-runs', { signal: pollController.signal })
      if (res.ok) {
        const data = await res.json()
        if (isCurrentPanel() && data.active_runs && sequence === activeRunPollSequenceRef.current && token === getAccessToken()) {
          setActiveRunsMap(previous => {
            if (!isCurrentPanel() || sequence !== activeRunPollSequenceRef.current || token !== getAccessToken()) return previous
            const next: Record<string, ActiveRunSummary> = {}
            for (const botId of new Set([...Object.keys(previous), ...Object.keys(data.active_runs)])) {
              // A poll started before a local/SSE transition cannot overwrite it.
              if ((revisions[botId] || 0) !== (activeRunRevisionsRef.current[botId] || 0)) {
                if (previous[botId]) next[botId] = previous[botId]
                continue
              }
              const run = data.active_runs[botId]
              if (run?.status === 'running' && run.run_id !== lastTerminalRunRef.current[botId]) next[botId] = run
            }
            return next
          })
        }
      }
    } catch (error: any) {
      if (error?.name !== 'AbortError') {
        // 忽略短暂网络闪断
      }
    } finally {
      if (activeRunsInFlightRef.current === pollController) {
        activeRunsInFlightRef.current = null
      }
    }
  }, [])

  const hasActiveRuns = Object.keys(activeRunsMap).length > 0 || isGenerating

  useEffect(() => {
    fetchActiveRuns()
  }, [fetchActiveRuns])

  // 定时与自适应轮询后台运行任务（有活跃任务时以 1.8s 高频刷新，无活跃任务时以 3.5s 低频轮询）
  useEffect(() => {
    const timer = setInterval(() => {
      fetchActiveRuns()
    }, hasActiveRuns ? 1800 : 3500)
    return () => clearInterval(timer)
  }, [fetchActiveRuns, hasActiveRuns])

  // Another tab can start a run, and a disconnected reader can miss its end.
  // Re-read the authoritative turn before attaching; the summary alone cannot
  // restore answers, attachments or question outcomes.
  useEffect(() => {
    if (
      activeRunsMap[activeBotId]?.status === 'running'
      && !isGenerating
      && !isStopping
      && !abortControllerRef.current
      && !isHistoryLoadingRef.current
      && !isLoadingHistory
    ) {
      scheduleStreamRecovery(activeBotId, botRequestEpochRef.current)
    }
  }, [activeBotId, activeRunsMap, isGenerating, isStopping, isLoadingHistory])

  const {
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
  } = useAgentHistoryScroll({
    activeBotId,
    messages,
    isGenerating,
    hasMoreHistory,
    requestEpochRef: botRequestEpochRef,
    historyRequestSequenceRef,
    historyDeleteControllerRef,
    isCurrentPanel,
    isCurrentBotRequest,
    setMessages,
    setHasMoreHistory,
    setTotalHistoryCount,
  })

  const handleEditUserMessage = (msg: ChatMessage) => {
    setInputMessage(msg.content)
    const command = msg.metadata?.command
    setSlashArguments(command ? { [command.id]: { ...command.arguments } } : {})
    setIsSlashMenuOpen(false)
    if (msg.attachments && msg.attachments.length > 0) {
      setAttachedFiles(msg.attachments)
    }
    showToast({ type: 'info', message: '已载入输入框，修改后回车即可重新发送' })
    setTimeout(() => {
      const textarea = textareaRef.current
      if (textarea) {
        textarea.focus()
        textarea.setSelectionRange(textarea.value.length, textarea.value.length)
      }
    }, 50)
  }

  // 资产右侧抽屉 / Tab
  const [activeTab, setActiveTab] = useState<AgentAssetTab>('prompt')
  const [isDrawerOpen, setIsDrawerOpen] = useState<boolean>(false)
  const [showTopologyModal, setShowTopologyModal] = useState<boolean>(false)

  // 响应式屏幕尺寸与抽屉自适应状态
  const [windowWidth, setWindowWidth] = useState<number>(() =>
    typeof window !== 'undefined' ? window.innerWidth : 1280
  )
  const isMobile = windowWidth < 1024
  const [isMobileListOpen, setIsMobileListOpen] = useState<boolean>(false)

  useEffect(() => {
    const handleResize = () => setWindowWidth(window.innerWidth)
    window.addEventListener('resize', handleResize)
    return () => window.removeEventListener('resize', handleResize)
  }, [])

  // 知识库管理状态 (Enterprise Knowledge Base / RAG)
  // 上传知识库文档
  // 图片点击大图全屏预览弹窗状态 (Image Lightbox)
  const [previewImage, setPreviewImage] = useState<{ url: string; name?: string } | null>(null)

  // 监听键盘 Escape 键关闭大图预览
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setPreviewImage(null)
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [])

  const [isSavingBasePrompt, setIsSavingBasePrompt] = useState<boolean>(false)

  // 门禁与导出状态
  const [showExportMenu, setShowExportMenu] = useState<boolean>(false)
  const exportMenuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (exportMenuRef.current && !exportMenuRef.current.contains(e.target as Node)) {
        setShowExportMenu(false)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [])

  const [isExporting, setIsExporting] = useState<boolean>(false)

  const handleExportChat = async (format: 'markdown' | 'html') => {
    setShowExportMenu(false)
    if (messages.length === 0) {
      showToast({ type: 'info', message: '当前会话暂无记录可供导出' })
      return
    }

    try {
      setIsExporting(true)
      showToast({
        type: 'info',
        message: `正在生成 ${format === 'markdown' ? 'Markdown' : 'HTML'} 格式排障报告...`,
      })

      const filename = await downloadWithAuth(`/api/agent/bots/${activeBotId}/export?format=${format}`)
      showToast({
        type: 'success',
        message: `报告「${filename || 'report'}」已生成并开始下载`,
      })
    } catch (err: any) {
      console.error('Export chat failed:', err)
      showToast({ type: 'error', message: `导出异常: ${err.message || '网络连接失败'}` })
    } finally {
      setIsExporting(false)
    }
  }

  const handlePreviewHtml = () => {
    setShowExportMenu(false)
    if (messages.length === 0) {
      showToast({ type: 'info', message: '当前会话暂无记录可供预览' })
      return
    }
    openWithAuth(`/api/agent/bots/${activeBotId}/export?format=html&preview=true`).catch((error) =>
      showToast({ type: 'error', message: error.message || '预览失败' })
    )
  }

  // 编辑智能体资料弹窗 (名称、头像、描述、能力模式)
  const [isEditProfileModalOpen, setIsEditProfileModalOpen] = useState<boolean>(false)
  const [editProfileData, setEditProfileData] = useState({ name: '', avatar: '🤖', description: '', service_scope: 'all' })
  const [isSavingProfile, setIsSavingProfile] = useState<boolean>(false)
  const [isSwitchingScope, setIsSwitchingScope] = useState<boolean>(false)

  // 复制反馈
  const [copiedCodeId, setCopiedCodeId] = useState<string | null>(null)
  const copyEpoch = useRef(0)
  const copyTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => {
    copyEpoch.current++
    setCopiedCodeId(null)
    return () => { copyEpoch.current++; clearTimeout(copyTimer.current) }
  }, [activeBotId])

  // 弹窗状态
  const [isCreateBotModalOpen, setIsCreateBotModalOpen] = useState<boolean>(false)
  const [newBotData, setNewBotData] = useState<{ name: string; goal: string; avatar: string; service_scope: string }>({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
  const [userSelectedAvatar, setUserSelectedAvatar] = useState<boolean>(false)
  const [botTemplates, setBotTemplates] = useState<any[]>([])
  const [selectedTemplateId, setSelectedTemplateId] = useState<string | null>(null)
  const [isCreatingBot, setIsCreatingBot] = useState<boolean>(false)
  const [createProgressStage, setCreateProgressStage] = useState<number>(0)
  const [isSkillModalOpen, setIsSkillModalOpen] = useState<boolean>(false)
  const [inspectingSkill, setInspectingSkill] = useState<ScriptSkillItem | null>(null)

  // 沉淀技能弹窗
  const [isSaveSkillModalOpen, setIsSaveSkillModalOpen] = useState<boolean>(false)
  const [extensionDialog, setExtensionDialog] = useState<{ connectionId?: string; packageId?: string; tab?: 'skill_package' | 'mcp'; draft?: { markdown: string; files: Record<string, string> } } | null>(null)
  const [editingScriptSkill, setEditingScriptSkill] = useState<ScriptSkillItem | null>(null)
  const [deletingScriptSkill, setDeletingScriptSkill] = useState<string | null>(null)
  const [deletingScriptBusy, setDeletingScriptBusy] = useState(false)
  const [deletingGuidelineId, setDeletingGuidelineId] = useState<string | null>(null)
  const [deletingMemoryKey, setDeletingMemoryKey] = useState<string | null>(null)
  const [deletingMetaBusy, setDeletingMetaBusy] = useState(false)
  const createBotTimersRef = useRef<ReturnType<typeof setTimeout>[]>([])
  useEffect(() => {
    return () => {
      createBotTimersRef.current.forEach((timer) => clearTimeout(timer))
      createBotTimersRef.current = []
    }
  }, [])
  const [packagesRefresh, setPackagesRefresh] = useState(0)

  // 模型配置
  const [isModelModalOpen, setIsModelModalOpen] = useState<boolean>(false)
  const modelSettingsTriggerRef = useRef<HTMLButtonElement>(null)

  const [ownershipSubject, setOwnershipSubject] = useState('')

  const handleTransferOwnership = async () => {
    const subject = ownershipSubject.trim()
    if (!activeBotId || !subject) return
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/ownership`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ owner_id: subject }),
      })
      const data = await res.json()
      if (!res.ok) throw new Error(data.detail || '转移失败')
      showToast({ type: 'success', message: '智能体所有权已转移' })
      setOwnershipSubject('')
      await fetchBots()
      await loadBotDetails(activeBotId)
    } catch (error: any) {
      showToast({ type: 'error', message: error.message || '转移失败' })
    }
  }


  // 二次确认删除智能体弹窗
  const [isDeleteConfirmModalOpen, setIsDeleteConfirmModalOpen] = useState<boolean>(false)
  const [deleteConfirmInput, setDeleteConfirmInput] = useState<string>('')
  const [isDeletingBot, setIsDeletingBot] = useState<boolean>(false)

  // @智能体协同指挥下拉
  const [isMentionDropdownOpen, setIsMentionDropdownOpen] = useState<boolean>(false)
  const [mentionFilter, setMentionFilter] = useState<string>('')
  const [selectedMentionIndex, setSelectedMentionIndex] = useState<number>(0)
  const [isSlashMenuOpen, setIsSlashMenuOpen] = useState(false)
  const [selectedSlashIndex, setSelectedSlashIndex] = useState(0)
  const [slashArguments, setSlashArguments] = useState<Record<string, Record<string, string>>>({})
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const mentionDropdownRef = useRef<HTMLDivElement>(null)
  const [llmConfig, setLlmConfig] = useState<LLMConfigData>({
    provider: DEFAULT_PROVIDER_ID,
    model_name: DEFAULT_MODEL_NAME,
    base_url: DEFAULT_BASE_URL,
    temperature: 0.2,
    max_steps: 30,
    context_budget: 32000,
    max_context_turns: 25,
    summary_model_name: '',
    topic_idle_timeout_minutes: 240,
  })
  const [isAdminUser, setIsAdminUser] = useState(false)
  const [currentIdentity, setCurrentIdentity] = useState({ subject: '', authMode: '' })

  useEffect(() => {
    fetch('/api/auth/me')
      .then((response) => response.ok ? response.json() : null)
      .then((data) => {
        if (!isCurrentPanel()) return
        setIsAdminUser(Boolean(data?.is_admin))
        setCurrentIdentity({ subject: data?.subject || '', authMode: data?.auth_mode || '' })
      })
      .catch(() => { if (isCurrentPanel()) setIsAdminUser(false) })
  }, [])


  // 动态推荐指令刷新状态
  const [isRefreshingPrompts, setIsRefreshingPrompts] = useState<boolean>(false)

  const fetchBotTemplates = async () => {
    try {
      const res = await fetch('/api/agent/templates')
      const data = await res.json()
      if (isCurrentPanel() && data && data.templates) {
        setBotTemplates(data.templates)
      }
    } catch (e) {
      console.error('Failed to fetch bot templates:', e)
    }
  }

  // 初始化拉取智能体列表、LLM 配置与角色模板
  useEffect(() => {
    fetchBots({ refreshActiveRuns: false })
    fetchLlmConfig()
    fetchBotTemplates()
  }, [])

  // 切换智能体时拉取详情与历史
  useLayoutEffect(() => {
    if (activeBotId) {
      activeBotIdRef.current = activeBotId
      const requestEpoch = ++botRequestEpochRef.current
      invalidateHistoryRequests()
      invalidateInteractionRequests()
      if (abortControllerRef.current) {
        abortControllerRef.current.abort()
        abortControllerRef.current = null
      }
      botSwitchAbortRef.current?.abort()
      botSwitchAbortRef.current = new AbortController()
      isHistoryLoadingRef.current = true
      setIsLoadingHistory(true)
      setHistoryLoadError(null)
      setIsGenerating(false)
      setIsStopping(false)
      historyDeleteControllerRef.current?.abort()
      historyDeleteControllerRef.current = null
      setIsClearingHistory(false)
      const summaryBot = bots.find((item) => item.id === activeBotId)
      setActiveBot(summaryBot ? { ...summaryBot } : null)
      setIsRefreshingPrompts(false)
      setIsSavingBasePrompt(false)
      setIsSavingProfile(false)
      setMessages([])
      setDurableApprovals([])
      approvalHistoryAbortRef.current?.abort()
      approvalHistoryAbortRef.current = null
      setApprovalHistory([])
      setShowApprovalHistory(false)
      setLoadingApprovalHistory(false)
      setHasMoreHistory(false)
      setTotalHistoryCount(0)
      setInputMessage('')
      setSlashArguments({})
      setIsSlashMenuOpen(false)
      resetAttachments()
      setBotFiles([])
      setIsLoadingFiles(false)
      setKnowledgeDocs([])
      setKnowledgeSearchQuery('')
      setKnowledgeSearchResults([])
      setHasSearchedKnowledge(false)
      setIsSearchingKnowledge(false)
      setIsUploadingKnowledge(false)
      setIsLoadingKnowledge(false)
      setInspectingSkill(null)
      setIsSkillModalOpen(false)
      setIsSaveSkillModalOpen(false)
      setDeletingScriptSkill(null)
      setDeletingScriptBusy(false)
      setIsEditProfileModalOpen(false)
      setIsModelModalOpen(false)
      setPreviewImage(null)
      loadBotDetails(activeBotId, requestEpoch)
      loadBotHistory(activeBotId, requestEpoch)
    }
  }, [activeBotId])

  // 创建智能体期间，屏蔽 ESC 键关闭窗口
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && isCreateBotModalOpen) {
        if (isCreatingBot) {
          e.preventDefault()
          e.stopPropagation()
        } else {
          setIsCreateBotModalOpen(false)
        }
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [isCreateBotModalOpen, isCreatingBot])


  const {
    slashCommands,
    slashCommandsLoading,
    slashCommandsError,
    slashQuery,
    filteredSlashCommands,
    activeSlashCommand,
    filteredMentionBots,
  } = useAgentCommandCatalog({
    activeBotId,
    packagesRefresh,
    identitySubject: currentIdentity.subject,
    authMode: currentIdentity.authMode,
    inputMessage,
    hasPendingQuestion: Boolean(pendingQuestion),
    bots,
    mentionFilter,
  })

  const fetchBots = async (options?: { refreshActiveRuns?: boolean }) => {
    if (!isCurrentPanel()) return
    try {
      const res = await fetch('/api/agent/bots')
      if (!res.ok) return
      const data = await res.json()
      if (!isCurrentPanel()) return
      if (data.bots) {
        setBots(data.bots)
        if (!data.bots.some((b: BotSummary) => b.id === activeBotIdRef.current) && data.bots.length > 0) {
          const fallbackBot = data.bots.find((b: BotSummary) => b.is_default) || data.bots[0]
          setIsLoadingHistory(true)
          setActiveBotId(fallbackBot.id)
        }
      }
      if (options?.refreshActiveRuns !== false) {
        fetchActiveRuns()
      }
    } catch (e) {
      console.error('Failed to fetch bots:', e)
    } finally {
      if (isCurrentPanel()) {
        setIsLoadingBots(false)
      }
    }
  }

  const fetchApprovalHistory = async (botId: string, requestEpoch = botRequestEpochRef.current) => {
    if (!isCurrentBotRequest(botId, requestEpoch)) return
    approvalHistoryAbortRef.current?.abort()
    const controller = new AbortController()
    approvalHistoryAbortRef.current = controller
    setLoadingApprovalHistory(true)
    try {
      const res = await fetch(
        `/api/agent/bots/${botId}/approvals?include_resolved=true&limit=20`,
        { signal: controller.signal },
      )
      if (!res.ok) return
      const data = await res.json().catch(() => ({}))
      if (!isCurrentBotRequest(botId, requestEpoch) || controller.signal.aborted) return
      const items = Array.isArray(data?.approvals) ? (data.approvals as ApprovalData[]) : []
      setApprovalHistory(items.filter((item) => item.decision && item.decision !== 'suspended'))
    } catch {
      // Best-effort approval history fetch.
    } finally {
      if (approvalHistoryAbortRef.current === controller) {
        approvalHistoryAbortRef.current = null
      }
      if (isCurrentBotRequest(botId, requestEpoch) && !controller.signal.aborted) {
        setLoadingApprovalHistory(false)
      }
    }
  }

  const fetchDurableApprovals = async (botId: string, requestEpoch = botRequestEpochRef.current) => {
    if (!isCurrentBotRequest(botId, requestEpoch)) return
    const signal = botSwitchAbortRef.current?.signal
    try {
      const res = await fetch(`/api/agent/bots/${botId}/approvals`, { signal })
      if (!res.ok) return
      const data = await res.json().catch(() => ({}))
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      setDurableApprovals(Array.isArray(data?.approvals) ? data.approvals : [])
    } catch {
      // Best-effort durable approval hydration.
    }
  }

  const loadBotDetails = async (botId: string, requestEpoch = botRequestEpochRef.current) => {
    if (!isCurrentBotRequest(botId, requestEpoch)) return
    const signal = botSwitchAbortRef.current?.signal
    try {
      const res = await fetch(`/api/agent/bots/${botId}`, { signal })
      if (!res.ok) return
      const data = await res.json()
      if (data.bot && isCurrentBotRequest(botId, requestEpoch)) {
        setActiveBot(data.bot)
      }
      if (isCurrentBotRequest(botId, requestEpoch)) {
        fetchBotFiles(botId, requestEpoch)
        fetchKnowledgeDocs(botId, requestEpoch)
        void fetchDurableApprovals(botId, requestEpoch)
      }
    } catch (e: any) {
      if (e?.name !== 'AbortError') {
        console.error('Failed to load bot details:', e)
      }
    } finally {
      console.debug('Bot details loaded:', botId)
    }
  }

  const {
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
  } = useAgentFiles({
    activeBotId,
    requestEpochRef: botRequestEpochRef,
    botSwitchAbortRef,
    isCurrentBotRequest,
    loadBotDetails,
    showToast,
  })

  const {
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
    handleRetryKnowledgeDoc,
    handleBatchDeleteKnowledgeDocs,
    handleTestSearchKnowledge,
  } = useAgentKnowledge({
    activeBotId,
    requestEpochRef: botRequestEpochRef,
    botSwitchAbortRef,
    isCurrentBotRequest,
    showToast,
  })

  const {
    consumeSSEStream,
    attachToActiveRunStream,
    loadBotHistory,
  } = useAgentRun({
    abortControllerRef,
    botSwitchAbortRef,
    isHistoryLoadingRef,
    requestEpochRef: botRequestEpochRef,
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
  })

  const {
    isResolvingApproval,
    submittingQuestionId,
    invalidateInteractionRequests,
    handleApprovalDecision,
    handleQuestionResponse,
  } = useAgentInteractions({
    activeBotId,
    requestEpochRef: botRequestEpochRef,
    isCurrentBotRequest,
    isStopping,
    historyDeleteControllerRef,
    questionSubmissionRef,
    approvalSubmissionRef,
    activeRunsMap,
    setMessages,
    attachResumedRun: (botId, resumedRunId) => {
      if (!isCurrentBotRequest(botId, botRequestEpochRef.current)) return
      const placeholderId = `ast-${Date.now()}`
      setMessages((previous) => [
        ...previous,
        {
          id: placeholderId,
          role: 'assistant',
          content: '',
          isStreaming: true,
          streamStatus: 'executing',
          currentStep: 1,
          startTime: Date.now(),
        },
      ])
      setIsGenerating(true)
      void fetchActiveRuns()
      void attachToActiveRunStream(botId, placeholderId, resumedRunId)
    },
    onDurableDecisionSettled: (botId, approvalId, decision) => {
      if (decision) {
        setDurableApprovals((previous) =>
          previous.map((item) =>
            item.approval_id === approvalId ? { ...item, decision } : item,
          ),
        )
      }
      void fetchDurableApprovals(botId, botRequestEpochRef.current)
      if (showApprovalHistory) {
        void fetchApprovalHistory(botId, botRequestEpochRef.current)
      }
    },
    showToast,
  })

  const {
    handleRegenerate,
    handleSendMessage,
    handleStopGeneration,
    handleClearHistory,
    handleNewTopic,
  } = useAgentChat({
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
    requestEpochRef: botRequestEpochRef,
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
    setSlashMenuOpen: setIsSlashMenuOpen,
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
  })

  const {
    handleInputChange,
    handleInputKeyDown,
    handleComposerSubmit,
    handleSelectSlashCommand,
    handleSelectMentionBot,
    handleStartMention,
  } = useAgentComposer({
    activeBotId,
    inputMessage,
    pendingQuestion,
    isGenerating,
    hasAttachments: attachedFiles.length > 0,
    submittingQuestionId,
    requestEpochRef: botRequestEpochRef,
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
    canSubmit: () => isCurrentPanel() && !isStopping && !historyDeleteControllerRef.current,
    isCurrentBotRequest,
    handleSendMessage,
    submitQuestionReply: (question, text) => handleQuestionResponse(question, 'reply', { text }),
    onReplyWithAttachments: () => showToast({ type: 'info', message: '回复提问时不能附带文件，请先移除附件' }),
  })

  const fetchLlmConfig = async () => {
    try {
      const res = await fetch('/api/agent/config')
      const data = await res.json()
      if (isCurrentPanel() && data.config) {
        setLlmConfig(data.config)
      }
    } catch (e) {
      console.error('Failed to fetch llm config:', e)
    }
  }

  const handleCreateBot = async () => {
    if (!newBotData.name.trim()) {
      showToast({ type: 'warning', message: '请填写智能体名称' })
      return
    }
    if (isCreatingBot) return

    setIsCreatingBot(true)
    setCreateProgressStage(1)

    // 阶段进度展示，提供清晰的智能体构建进度感知
    createBotTimersRef.current.forEach((timer) => clearTimeout(timer))
    const timer1 = setTimeout(() => {
      setCreateProgressStage(2)
    }, 700)
    const timer2 = setTimeout(() => {
      setCreateProgressStage(3)
    }, 1500)
    createBotTimersRef.current = [timer1, timer2]

    try {
      const payload: any = {
        name: newBotData.name.trim(),
        goal: newBotData.goal.trim(),
        avatar: newBotData.avatar || '🤖',
        service_scope: newBotData.service_scope || 'auto',
      }
      if (selectedTemplateId) {
        const tmpl = botTemplates.find((t) => t.id === selectedTemplateId)
        if (tmpl && tmpl.name === newBotData.name.trim()) {
          payload.description = tmpl.description
          payload.base_prompt = tmpl.base_prompt
          payload.suggested_prompts = tmpl.suggested_prompts
        }
      }
      const res = await fetch('/api/agent/bots', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      const data = await res.json()
      if (res.ok && data.success) {
        clearTimeout(timer1)
        clearTimeout(timer2)
        setCreateProgressStage(4)
        // 稍作停顿让用户看到完成反馈
        await new Promise((r) => setTimeout(r, 600))
        showToast({ type: 'success', message: `🎉 专属智能体「${data.bot.name}」已创建就绪！` }, 3500)
        setIsCreateBotModalOpen(false)
        setNewBotData({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
        setUserSelectedAvatar(false)
        setSelectedTemplateId(null)
        setIsCreatingBot(false)
        setCreateProgressStage(0)
        await fetchBots()
        setActiveBotId(data.bot.id)
      } else {
        clearTimeout(timer1)
        clearTimeout(timer2)
        setIsCreatingBot(false)
        setCreateProgressStage(0)
        showToast({ type: 'warning', message: data.detail || '创建失败，请稍后重试' })
      }
    } catch (e: any) {
      clearTimeout(timer1)
      clearTimeout(timer2)
      setIsCreatingBot(false)
      setCreateProgressStage(0)
      showToast({ type: 'warning', message: e.message || '网络异常，请重试' })
    }
  }

  // 触发二次确认删除弹窗
  const handleDeleteActiveBot = () => {
    if (!activeBot || activeBot.is_default || activeBot.readonly_definition) {
      showToast({ type: 'warning', message: '默认助手受系统内置保护，不可删除' })
      return
    }
    setDeleteConfirmInput('')
    setIsDeleteConfirmModalOpen(true)
  }

  // 二次确认执行彻底删除智能体并清理全部关联数据
  const handleConfirmDeleteActiveBot = async () => {
    if (!activeBot || activeBot.is_default || activeBot.readonly_definition) return
    if (deleteConfirmInput.trim() !== activeBot.name.trim()) {
      showToast({ type: 'warning', message: '输入的智能体名称不匹配' })
      return
    }

    setIsDeletingBot(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBot.id}`, { method: 'DELETE' })
      const data = await res.json()
      if (res.ok && data.success) {
        showToast({ type: 'success', message: `智能体「${activeBot.name}」及其全部关联数据已彻底清理删除` }, 3000)
        setIsDeleteConfirmModalOpen(false)
        setDeleteConfirmInput('')
        setIsDrawerOpen(false)
        await fetchBots()
        const nextDefault = bots.find((b) => b.id !== activeBot.id && b.is_default) || bots.find((b) => b.id !== activeBot.id)
        if (nextDefault) setActiveBotId(nextDefault.id)
      } else {
        showToast({ type: 'error', message: data.detail || '删除智能体失败' })
      }
    } catch (e: any) {
      showToast({ type: 'error', message: e.message || '网络异常' })
    } finally {
      setIsDeletingBot(false)
    }
  }

  const handleRefreshSuggestedPrompts = async () => {
    if (!activeBotId || isRefreshingPrompts) return
    const botId = activeBotId
    const requestEpoch = botRequestEpochRef.current
    setIsRefreshingPrompts(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/suggested-prompts`, {
        method: 'POST',
      })
      const data = await res.json()
      if (res.ok && data.success && data.suggested_prompts) {
        if (!isCurrentBotRequest(botId, requestEpoch)) return
        setActiveBot((prev: any) => ({
          ...prev,
          suggested_prompts: data.suggested_prompts,
        }))
        showToast({ type: 'success', message: '已根据智能体人设换一批全新推荐问题！' }, 2000)
      } else {
        showToast({ type: 'warning', message: data.detail || '刷新推荐失败' })
      }
    } catch {
      showToast({ type: 'warning', message: '网络异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) setIsRefreshingPrompts(false)
    }
  }

  const handleDeleteGuideline = async (gId: string) => {
    setDeletingMetaBusy(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/guidelines/${gId}`, { method: 'DELETE' })
      if (res.ok) {
        showToast({ type: 'success', message: '准则已删除' })
        setDeletingGuidelineId(null)
        loadBotDetails(activeBotId)
      } else {
        showToast({ type: 'error', message: await extractApiError(res, '删除准则失败') })
      }
    } catch {
      showToast({ type: 'error', message: '删除失败' })
    } finally {
      setDeletingMetaBusy(false)
    }
  }

  const handleDeleteMemory = async (key: string) => {
    setDeletingMetaBusy(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/memory/${encodeURIComponent(key)}`, {
        method: 'DELETE',
      })
      if (res.ok) {
        showToast({ type: 'success', message: `记忆 [${key}] 已删除` })
        setDeletingMemoryKey(null)
        loadBotDetails(activeBotId)
      } else {
        showToast({ type: 'error', message: await extractApiError(res, '删除记忆失败') })
      }
    } catch {
      showToast({ type: 'error', message: '删除失败' })
    } finally {
      setDeletingMetaBusy(false)
    }
  }

  const handleBatchDeleteGuidelines = async (guidelineIds: string[]): Promise<boolean> => {
    const uniqueIds = Array.from(new Set(guidelineIds.filter(Boolean)))
    if (!activeBotId || uniqueIds.length === 0) return false
    if (!window.confirm(`确定要批量删除选中的 ${uniqueIds.length} 条行为准则吗？`)) return false
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/guidelines/batch-delete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ guideline_ids: uniqueIds }),
      })
      if (res.ok) {
        const data = await res.json()
        showToast({ type: 'success', message: `已批量删除 ${data.deleted_count ?? uniqueIds.length} 条准则` })
        loadBotDetails(activeBotId)
        return true
      }
      showToast({ type: 'error', message: await extractApiError(res, '批量删除准则失败') })
    } catch {
      showToast({ type: 'error', message: '批量删除准则失败' })
    }
    return false
  }

  const handleBatchDeleteMemories = async (keys: string[]): Promise<boolean> => {
    const uniqueKeys = Array.from(new Set(keys.filter(Boolean)))
    if (!activeBotId || uniqueKeys.length === 0) return false
    if (!window.confirm(`确定要批量删除选中的 ${uniqueKeys.length} 条记忆吗？`)) return false
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/memories/batch-delete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ keys: uniqueKeys }),
      })
      if (res.ok) {
        const data = await res.json()
        showToast({ type: 'success', message: `已批量删除 ${data.deleted_count ?? uniqueKeys.length} 条记忆` })
        loadBotDetails(activeBotId)
        return true
      }
      showToast({ type: 'error', message: await extractApiError(res, '批量删除记忆失败') })
    } catch {
      showToast({ type: 'error', message: '批量删除记忆失败' })
    }
    return false
  }

  const handleSaveBasePrompt = async (newPrompt: string) => {
    if (!activeBotId) return
    const botId = activeBotId
    const requestEpoch = botRequestEpochRef.current
    if (activeBot?.readonly_definition) {
      showToast({ type: 'warning', message: '内置智能体基础设定受系统保护，不可修改' })
      return
    }
    setIsSavingBasePrompt(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ base_prompt: newPrompt }),
      })
      const data = await res.json()
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      if (res.ok) {
        showToast({ type: 'success', message: '智能体人设与提示词已更新！' })
        if (data.bot) {
          setActiveBot(data.bot)
        } else {
          loadBotDetails(activeBotId)
        }
        fetchBots()
      } else {
        showToast({ type: 'warning', message: data.detail || '保存提示词失败' })
      }
    } catch (e: any) {
      showToast({ type: 'warning', message: e.message || '网络异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) setIsSavingBasePrompt(false)
    }
  }

  const handleOpenEditProfileModal = () => {
    if (!activeBot || activeBot.readonly_definition) {
      showToast({ type: 'info', message: '内置智能体信息受保护，不可编辑' })
      return
    }
    setEditProfileData({
      name: activeBot.name || '',
      avatar: activeBot.avatar || '🤖',
      description: activeBot.description || '',
      service_scope: (activeBot.service_scope || 'all').toLowerCase(),
    })
    setIsEditProfileModalOpen(true)
  }

  const handleSaveProfile = async () => {
    if (!activeBotId || activeBot?.readonly_definition) return
    const botId = activeBotId
    const requestEpoch = botRequestEpochRef.current
    if (!editProfileData.name.trim()) {
      showToast({ type: 'warning', message: '智能体名称不能为空' })
      return
    }
    setIsSavingProfile(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: editProfileData.name.trim(),
          avatar: editProfileData.avatar.trim() || '🤖',
          description: editProfileData.description.trim(),
          service_scope: editProfileData.service_scope || 'all',
        }),
      })
      const data = await res.json()
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      if (res.ok) {
        showToast({ type: 'success', message: '智能体资料已更新！' })
        setIsEditProfileModalOpen(false)
        if (data.bot) {
          setActiveBot(data.bot)
          setBots((prev) =>
            prev.map((item) =>
              item.id === botId
                ? {
                    ...item,
                    name: data.bot.name ?? item.name,
                    avatar: data.bot.avatar ?? item.avatar,
                    description: data.bot.description ?? item.description,
                    service_scope: data.bot.service_scope ?? item.service_scope,
                  }
                : item,
            ),
          )
        } else {
          loadBotDetails(activeBotId)
        }
        fetchBots()
      } else {
        showToast({ type: 'warning', message: data.detail || '保存失败' })
      }
    } catch (e: any) {
      showToast({ type: 'warning', message: e.message || '网络异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) setIsSavingProfile(false)
    }
  }

  const handleQuickSwitchServiceScope = async (nextScope: string) => {
    if (!activeBotId || isSwitchingScope) return
    if (activeBot?.readonly_definition || activeBot?.permissions?.can_edit_definition === false) return
    const normalized = (nextScope || 'all').trim().toLowerCase()
    const current = (activeBot?.service_scope || 'all').trim().toLowerCase()
    if (normalized === current) return
    const botId = activeBotId
    const requestEpoch = botRequestEpochRef.current
    setIsSwitchingScope(true)
    try {
      const res = await fetch(`/api/agent/bots/${botId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service_scope: normalized }),
      })
      const data = await res.json()
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      if (res.ok && data.bot) {
        setActiveBot(data.bot)
        setBots((prev) =>
          prev.map((item) =>
            item.id === botId
              ? { ...item, service_scope: data.bot.service_scope || normalized }
              : item,
          ),
        )
        const modeLabel =
          normalized === 'none'
            ? '轻量对话模式'
            : normalized === 'all'
            ? '全量业务模式'
            : `指定业务域 (${normalized})`
        showToast({ type: 'success', message: `已切换为${modeLabel}，下一轮即刻生效` })
      } else {
        showToast({ type: 'warning', message: data.detail || '模式切换失败' })
      }
    } catch (e: any) {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        showToast({ type: 'warning', message: e.message || '模式切换失败' })
      }
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) setIsSwitchingScope(false)
    }
  }
  const handleDeleteSkill = async (skillName: string) => {
    if (deletingScriptBusy) return
    const botId = activeBotId
    const at = botRequestEpochRef.current
    setDeletingScriptBusy(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/script-skills/${encodeURIComponent(skillName)}`, {
        method: 'DELETE',
      })
      if (res.ok) {
        showToast({ type: 'success', message: `技能 [${skillName}] 已删除` })
        if (isCurrentBotRequest(botId, at)) { setDeletingScriptSkill(null); loadBotDetails(botId); fetchBots() }
      } else throw new Error('删除失败')
    } catch {
      if (isCurrentBotRequest(botId, at)) showToast({ type: 'error', message: '删除失败' })
    } finally { if (isCurrentBotRequest(botId, at)) setDeletingScriptBusy(false) }
  }
  const generatePackageDraft = async (skill: ScriptSkillItem) => {
    const botId = activeBotId
    const at = botRequestEpochRef.current
    try {
      const response = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(skill.name)}/package-draft?revision=${skill.revision}`)
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法生成草稿')
      if (isCurrentBotRequest(botId, at)) setExtensionDialog({ tab: 'skill_package', draft: value })
    } catch (cause) { if (isCurrentBotRequest(botId, at)) showToast({ type: 'error', message: cause instanceof Error ? cause.message : '无法生成草稿' }) }
  }

  const copyToClipboard = async (text: string, id: string) => {
    const at = copyEpoch.current
    clearTimeout(copyTimer.current)
    setCopiedCodeId(null)
    const ok = await copyText(text)
    if (at !== copyEpoch.current) return
    if (ok) {
      setCopiedCodeId(id)
      copyTimer.current = setTimeout(() => setCopiedCodeId(null), 2000)
    } else {
      showToast({ type: 'error', message: '复制失败，请检查剪贴板权限后重试' })
    }
  }
  return (
    <div className="flex h-full w-full overflow-hidden bg-slate-50 dark:bg-slate-950 relative">
      {/* 移动端智能体抽屉遮罩 (Backdrop) */}
      {isMobile && isMobileListOpen && (
        <div
          onClick={() => setIsMobileListOpen(false)}
          className="fixed inset-0 bg-slate-900/60 backdrop-blur-xs z-40 lg:hidden animate-in fade-in duration-200"
        />
      )}

      {/* 1. 左侧智能体列表栏 (类似微信/WhatsApp风格的会话抽屉，移动端适配轻巧滑出抽屉) */}
      <aside
        className={`border-r border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 flex flex-col shrink-0 transition-transform duration-200 ${
          isMobile
            ? `fixed inset-y-0 left-0 z-50 w-72 max-w-[85vw] shadow-2xl ${
                isMobileListOpen ? 'translate-x-0' : '-translate-x-full'
              }`
            : 'w-64 lg:w-72 h-full'
        }`}
      >
        <div className="h-14 shrink-0 px-3.5 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <div className="h-7 w-7 rounded-lg bg-blue-600/10 text-blue-600 dark:text-blue-400 flex items-center justify-center shrink-0">
              <Bot className="h-4 w-4" />
            </div>
            <span className="text-xs font-bold text-slate-800 dark:text-slate-100 truncate">智能体工作台</span>
            {runningBotsCount > 0 && (
              <button
                type="button"
                aria-label="仅看运行中的智能体"
                aria-pressed={onlyRunningBots}
                onClick={() => setOnlyRunningBots((prev) => !prev)}
                title={onlyRunningBots ? '显示全部状态的智能体' : `有 ${runningBotsCount} 个智能体正在运行，点击仅查看运行中`}
                className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[10px] font-mono font-semibold border transition-colors cursor-pointer shrink-0 ${
                  onlyRunningBots
                    ? 'bg-blue-600 text-white border-blue-600'
                    : 'bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400 border-blue-200/80 dark:border-blue-800 hover:bg-blue-100 dark:hover:bg-blue-900/60'
                }`}
              >
                <span className={`h-1.5 w-1.5 rounded-full animate-pulse ${onlyRunningBots ? 'bg-white' : 'bg-blue-500'}`} />
                <span>{runningBotsCount}</span>
              </button>
            )}
          </div>
          <button
            onClick={() => setIsCreateBotModalOpen(true)}
            className="flex items-center gap-1 px-2.5 py-1 rounded-lg bg-blue-600 text-white hover:bg-blue-500 text-[11px] font-medium transition-all shadow-xs cursor-pointer shrink-0"
            title="创建专属智能体"
          >
            <Plus className="h-3 w-3" />
            <span>新建</span>
          </button>
        </div>

        {/* 单行紧凑工具栏：搜索 + 动态分类下拉 */}
        <div className="px-2.5 py-2 border-b border-slate-100 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/40 flex items-center gap-1.5 shrink-0">
          <div className="relative flex-1 min-w-0 flex items-center">
            <Search className="absolute left-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
            <input
              type="text"
              aria-label="搜索智能体"
              value={botSearchQuery}
              onChange={(e) => setBotSearchQuery(e.target.value)}
              placeholder="搜索智能体..."
              className="w-full h-7 pl-8 pr-6 text-[11px] rounded-lg border border-slate-200/80 dark:border-slate-700/80 bg-white dark:bg-slate-900 text-slate-800 dark:text-slate-200 placeholder-slate-400 focus:outline-hidden focus:ring-1 focus:ring-blue-500"
            />
            {botSearchQuery && (
              <button
                type="button"
                aria-label="清空智能体搜索"
                onClick={() => setBotSearchQuery('')}
                className="absolute right-1.5 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-0.5 cursor-pointer"
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>

          <select
            aria-label="按分类筛选智能体"
            value={botFilter}
            disabled={isLoadingBots && bots.length === 0}
            onChange={(e) => setBotFilter(e.target.value)}
            title="按能力模式与业务域筛选智能体"
            className="h-7 max-w-[108px] shrink-0 rounded-lg border border-slate-200/80 dark:border-slate-700/80 bg-white dark:bg-slate-900 px-2 text-[11px] font-medium text-slate-700 dark:text-slate-200 focus:outline-hidden focus:ring-1 focus:ring-blue-500 cursor-pointer disabled:opacity-60"
          >
            {isLoadingBots && bots.length === 0 ? (
              <option value="all">全部</option>
            ) : (
              botFilterOptions.map((opt) => (
                <option key={opt.key} value={opt.key}>
                  {opt.label} ({opt.count})
                </option>
              ))
            )}
          </select>
        </div>

        {/* 智能体微信/WhatsApp风格列表 */}
        <div className="flex-1 overflow-y-auto p-2 space-y-1">
          {isLoadingBots && bots.length === 0 ? (
            <div className="space-y-2 py-1" aria-label="正在加载智能体列表">
              {[0, 1, 2].map((item) => (
                <div
                  key={item}
                  className="flex items-center gap-3 p-2.5 rounded-xl bg-slate-100/70 dark:bg-slate-800/40 animate-pulse"
                >
                  <div className="w-11 h-11 rounded-2xl bg-slate-200/80 dark:bg-slate-700/60 shrink-0" />
                  <div className="flex-1 space-y-2 min-w-0">
                    <div className="h-3 w-24 rounded bg-slate-200/80 dark:bg-slate-700/60" />
                    <div className="h-2.5 w-32 rounded bg-slate-200/60 dark:bg-slate-800" />
                  </div>
                </div>
              ))}
            </div>
          ) : filteredBots.length === 0 ? (
            <div className="py-8 px-3 text-center space-y-2">
              <p className="text-xs text-slate-400 dark:text-slate-500">
                {bots.length === 0 ? '暂无智能体，点击右上角「新建」创建' : '未找到匹配的智能体'}
              </p>
              {bots.length > 0 && (botFilter !== 'all' || onlyRunningBots || botSearchQuery.trim()) && (
                <button
                  type="button"
                  onClick={() => {
                    setBotFilter('all')
                    setOnlyRunningBots(false)
                    setBotSearchQuery('')
                  }}
                  className="text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                >
                  重置筛选条件
                </button>
              )}
            </div>
          ) : (
            botSections.map((section) => (
              <div key={section.key} className="space-y-1">
                {section.title && (
                  <div className="px-2 pt-2 pb-0.5 flex items-center justify-between text-[10px] font-semibold text-slate-400 dark:text-slate-500 select-none">
                    <span>{section.title}</span>
                    <span className="font-mono">{section.bots.length}</span>
                  </div>
                )}
                {section.bots.map((bot) => {
                  const isActive = bot.id === activeBotId
                  const timeStr = formatChatTime(bot.last_message?.timestamp || bot.updated_at || bot.created_at)
                  const isDefault = Boolean(bot.is_default)
                  const activeRun = activeRunsMap[bot.id]
                  const isRunning = Boolean(activeRun && activeRun.status === 'running')
                  const streamStatus = activeRun?.stream_status || 'thinking'
                  const currentStep = activeRun?.current_step || 1
                  const runningLabel = streamStatus === 'waiting_approval'
                    ? '待确认'
                    : streamStatus === 'waiting_input'
                    ? '待选择'
                    : streamStatus === 'executing'
                    ? `执行中${currentStep > 1 ? ` #${currentStep}` : ''}`
                    : streamStatus === 'coding'
                    ? '编写中'
                    : streamStatus === 'answering'
                    ? '回复中'
                    : '思考中'
                  const runningDescription = streamStatus === 'waiting_approval'
                    ? '等待确认操作……'
                    : streamStatus === 'waiting_input'
                    ? '等待你的选择……'
                    : streamStatus === 'executing'
                    ? '正在执行 Python / 工具代码……'
                    : streamStatus === 'coding'
                    ? '正在编写执行代码……'
                    : streamStatus === 'answering'
                    ? '正在组织并输出回答……'
                    : '正在分析问题……'
                  const category = classifyBotCategory(bot, availableServices)

                  return (
                    <button
                      key={bot.id}
                      onClick={() => {
                        setActiveBotId(bot.id)
                        if (isMobile) setIsMobileListOpen(false)
                      }}
                      className={`w-full text-left p-2.5 rounded-xl transition-all cursor-pointer flex items-center gap-3 border ${
                        isActive
                          ? 'bg-blue-50/90 dark:bg-blue-950/50 border-blue-200 dark:border-blue-800/80 shadow-xs'
                          : isRunning
                          ? 'bg-blue-50/40 dark:bg-blue-950/30 border-blue-200/60 dark:border-blue-800/50 text-slate-700 dark:text-slate-300 shadow-2xs hover:bg-blue-50/60 dark:hover:bg-blue-950/50'
                          : 'bg-transparent hover:bg-slate-100/80 dark:hover:bg-slate-800/50 border-transparent text-slate-700 dark:text-slate-300'
                      }`}
                    >
                      {/* 头像 */}
                      <div className="relative shrink-0">
                        <div
                          className={`w-11 h-11 rounded-2xl flex items-center justify-center text-xl shadow-2xs border transition-all ${
                            isActive
                              ? 'bg-blue-100 dark:bg-blue-900/60 border-blue-200 dark:border-blue-700 scale-102'
                              : 'bg-slate-100 dark:bg-slate-800 border-slate-200 dark:border-slate-700/80'
                          } ${
                            isRunning
                              ? 'ring-2 ring-blue-500/80 dark:ring-blue-400/90 shadow-sm shadow-blue-500/25'
                              : ''
                          }`}
                        >
                          {bot.avatar || '🤖'}
                        </div>
                        {/* 运行中呼吸光效水波纹指示灯 */}
                        {isRunning && (
                          <span className="absolute -top-1 -right-1 flex h-3 w-3 z-10" title="正在执行任务中">
                            <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-blue-400 opacity-75"></span>
                            <span className="relative inline-flex rounded-full h-3 w-3 bg-blue-500 border border-white dark:border-slate-900"></span>
                          </span>
                        )}
                        {isDefault && (
                          <span className="absolute -bottom-1 -right-1 px-1 py-0.2 rounded-full text-[8px] bg-amber-500 text-white font-bold shadow-2xs leading-none z-10">
                            内置
                          </span>
                        )}
                      </div>

                      {/* 会话信息与最新消息 */}
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center justify-between gap-1 mb-1">
                          <div className="flex items-center gap-1.5 min-w-0 flex-1">
                            <span
                              className={`text-xs font-bold truncate ${
                                isActive ? 'text-blue-600 dark:text-blue-400' : 'text-slate-900 dark:text-slate-100'
                              }`}
                            >
                              {bot.name}
                            </span>
                            {category.kind === 'lightweight' ? (
                              <span className="px-1 py-0.2 rounded text-[8px] font-mono font-semibold bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-800 shrink-0">
                                轻量
                              </span>
                            ) : category.kind === 'service' ? (
                              <span className={`px-1 py-0.2 rounded text-[8px] font-mono font-bold border shrink-0 ${getServiceBadgeClasses(category.badgeColor)}`}>
                                {category.tag || category.label}
                              </span>
                            ) : (
                              <span className="px-1 py-0.2 rounded text-[8px] font-mono font-semibold bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 shrink-0">
                                通用
                              </span>
                            )}
                          </div>
                        {timeStr && (
                            <span className="text-[10px] text-slate-400 shrink-0 font-mono">
                              {timeStr}
                            </span>
                        )}
                      </div>

                      <p className="text-[11px] text-slate-500 dark:text-slate-400 leading-tight flex items-center gap-1 min-w-0">
                        {isRunning && (
                          <span className="inline-flex items-center gap-1 shrink-0 text-blue-600 dark:text-blue-400" role="status">
                            {streamStatus === 'waiting_approval'
                              ? <Shield className="w-2.5 h-2.5" />
                              : streamStatus === 'waiting_input'
                              ? <MessageCircleQuestion className="w-2.5 h-2.5" />
                              : <Loader2 className="w-2.5 h-2.5 animate-spin" />}
                            <span>[{runningLabel}]</span>
                          </span>
                        )}
                        <span className="truncate">
                          {isRunning ? (
                            <span className="text-blue-600 dark:text-blue-400">我：{runningDescription}</span>
                          ) : bot.last_message ? (
                            <>
                              <span className="text-slate-400 dark:text-slate-500">
                                {bot.last_message.role === 'user' ? '我: ' : ''}
                              </span>
                              <span>{bot.last_message.content || '...'}</span>
                            </>
                          ) : (
                            <span className="text-slate-400 dark:text-slate-500 italic">
                              {bot.description || '点击开始对话...'}
                            </span>
                          )}
                        </span>
                      </p>

                      {/* 资产统计微徽章 */}
                      {(bot.script_skills_count || bot.guidelines_count || bot.memories_count) ? (
                        <div className="flex items-center gap-2 mt-1 text-[9px] text-slate-400">
                          {bot.script_skills_count ? <span>⚡{bot.script_skills_count}</span> : null}
                          {bot.guidelines_count ? <span>🛡️{bot.guidelines_count}</span> : null}
                          {bot.memories_count ? <span>🧠{bot.memories_count}</span> : null}
                        </div>
                      ) : null}
                    </div>
                  </button>
                  )
                })}
              </div>
            ))
          )}
        </div>

        {/* 底部模型接入状态 */}
        <div className="p-3 border-t border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900/60">
          <div className="flex items-center justify-between mb-1">
            <span className="text-[10px] font-semibold text-slate-400 uppercase tracking-wider">大模型引擎</span>
            {isAdminUser && (
            <button
              ref={modelSettingsTriggerRef}
              aria-haspopup="dialog"
              aria-expanded={isModelModalOpen}
              onClick={() => setIsModelModalOpen(true)}
              className="text-[11px] text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-0.5 cursor-pointer"
            >
              <Settings className="h-3 w-3" />
              <span>配置</span>
            </button>
            )}
          </div>
          <div className="flex items-center gap-2 text-xs font-mono text-slate-600 dark:text-slate-300">
            <span className={`h-2 w-2 rounded-full ${llmConfig.has_api_key ? 'bg-emerald-500' : 'bg-amber-500'}`} />
            <span className="truncate">{llmConfig.model_name || DEFAULT_MODEL_NAME}</span>
          </div>
        </div>
      </aside>

      {/* 2. 中间主区域：会话沙箱与代码执行 */}
      <section className="flex-1 min-w-0 flex flex-col h-full overflow-hidden bg-slate-50 dark:bg-slate-950 relative">
        {/* 会话顶部状态栏 */}
        <div className="h-14 border-b border-slate-200 dark:border-slate-800 bg-white/80 dark:bg-slate-900/80 px-3 sm:px-4 flex items-center justify-between backdrop-blur-sm z-10 shrink-0 min-w-0">
          <div className="flex items-center gap-2 min-w-0 flex-1">
            {isMobile && (
              <button
                type="button"
                onClick={() => setIsMobileListOpen(true)}
                className="lg:hidden flex items-center justify-center h-8 w-8 rounded-lg border border-slate-200 dark:border-slate-750 bg-white dark:bg-slate-800 text-slate-700 dark:text-slate-200 shrink-0 cursor-pointer shadow-2xs hover:border-blue-400"
                title="打开智能体列表"
              >
                <Menu className="h-4 w-4 text-blue-600 dark:text-blue-400" />
              </button>
            )}
            <div
              onClick={() => setIsDrawerOpen(!isDrawerOpen)}
              className="flex items-center gap-2 min-w-0 cursor-pointer group hover:opacity-85 transition-opacity"
              title="点击打开设置与智能体详情"
            >
              {isLoadingBots && !activeBot ? (
                <div className="flex items-center gap-2 min-w-0">
                  <div className="w-6 h-6 rounded-lg bg-slate-200/80 dark:bg-slate-800 animate-pulse shrink-0" />
                  <div className="space-y-1.5">
                    <div className="h-3.5 w-28 rounded bg-slate-200/80 dark:bg-slate-800 animate-pulse" />
                    <div className="h-2.5 w-44 rounded bg-slate-200/60 dark:bg-slate-800/70 animate-pulse" />
                  </div>
                </div>
              ) : (
                <>
                  <span className="text-xl group-hover:scale-105 transition-transform shrink-0">{activeBot?.avatar || '🤖'}</span>
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5 sm:gap-2 flex-wrap">
                      <h2 className="text-xs sm:text-sm font-bold text-slate-900 dark:text-slate-100 group-hover:text-blue-600 dark:group-hover:text-blue-400 transition-colors truncate">
                        <span>{activeBot?.name || '智能体助手'}</span>
                      </h2>
                      {activeBot?.readonly_definition ? (
                        activeBot?.can_create_bots || activeBot?.is_default ? (
                          <Badge variant="secondary" className="font-mono text-[9px] px-1.5 py-0 bg-amber-50 text-amber-700 dark:bg-amber-950 dark:text-amber-300 border border-amber-200 dark:border-amber-800 font-semibold shrink-0">
                            孵化核心 · 全量业务
                          </Badge>
                        ) : (
                          <Badge variant="secondary" className="font-mono text-[9px] px-1.5 py-0 bg-blue-50 text-blue-700 dark:bg-blue-950 dark:text-blue-300 border border-blue-200 dark:border-blue-800 shrink-0">
                            专属域 · {getServiceMeta(availableServices, (activeBot?.service_scope || 'all').toLowerCase()).shortName}
                          </Badge>
                        )
                      ) : activeBot ? (
                        <select
                          aria-label="即时切换能力模式"
                          value={(activeBot.service_scope || 'all').toLowerCase()}
                          disabled={isSwitchingScope || activeBot?.permissions?.can_edit_definition === false}
                          onClick={(e) => e.stopPropagation()}
                          onChange={(e) => {
                            e.stopPropagation()
                            void handleQuickSwitchServiceScope(e.target.value)
                          }}
                          title="实时切换当前智能体运行模式（下一轮对话即刻生效，保留人设与历史）"
                          className={`h-5 text-[10px] font-medium rounded-md px-1.5 border cursor-pointer shrink-0 transition-colors focus:outline-hidden ${
                            (activeBot.service_scope || 'all').toLowerCase() === 'none'
                              ? 'bg-emerald-50 dark:bg-emerald-950/70 text-emerald-700 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800'
                              : 'bg-blue-50 dark:bg-blue-950/70 text-blue-700 dark:text-blue-300 border-blue-200 dark:border-blue-800'
                          } disabled:opacity-50`}
                        >
                          <option value="none">💬 轻量对话</option>
                          <option value="all">☁️ 全量业务</option>
                          {availableServices.map((svc) => (
                            <option key={svc.id} value={svc.id.toLowerCase()}>
                              {svc.protocol === 'openapi' ? '🔌' : '☁️'} 仅 {svc.shortName || svc.name} ({svc.id})
                            </option>
                          ))}
                          {activeBot.service_scope &&
                            !['none', 'all'].includes(activeBot.service_scope.toLowerCase()) &&
                            !availableServices.some((s) => s.id.toLowerCase() === activeBot.service_scope.toLowerCase()) && (
                              <option value={activeBot.service_scope.toLowerCase()}>
                                🔌 仅 {activeBot.service_scope}
                              </option>
                            )}
                        </select>
                      ) : null}
                      {(activeBot?.service_scope || 'all').toLowerCase() !== 'none' &&
                        activeBot?.runtime_profile?.delegation_enabled !== false && (
                          <Badge variant="outline" className="text-[9px] px-1.5 py-0 text-slate-500 border-slate-200 dark:border-slate-800 hidden xl:inline-flex items-center gap-1 font-normal" title="无需输入 @ 符号，直接在对话中使用自然语言（如'让风控官查违规'）即可自动调度协同">
                            <AtSign className="h-2.5 w-2.5 text-blue-500" />
                            <span>支持自然语言协同</span>
                          </Badge>
                        )}
                    </div>
                    <p className="text-[10px] text-slate-400 truncate max-w-xs sm:max-w-md">
                      {activeBot?.description ||
                        ((activeBot?.service_scope || 'all').toLowerCase() === 'none'
                          ? '轻量对话模式 · 聚焦自然沟通、长期记忆与文档知识库'
                          : '统一业务接口网关与自动化运维代码编排')}
                    </p>
                  </div>
                </>
              )}
            </div>
          </div>

          <div className="flex items-center gap-1 sm:gap-1.5 shrink-0">
            <Button
              variant="outline"
              size="sm"
              onClick={() => setShowTopologyModal(true)}
              className="h-8 px-2 sm:px-2.5 text-xs font-medium text-slate-700 dark:text-slate-300 hover:text-sky-600 dark:hover:text-sky-400 cursor-pointer"
              title="查看多智能体协同网络拓扑架构与流转视图"
            >
              <Share2 className="h-3.5 w-3.5 sm:mr-1 text-sky-500" />
              <span className="hidden sm:inline">协同拓扑</span>
              <span className="sm:hidden">拓扑</span>
            </Button>

            {/* 导出排障记录报告下拉菜单 */}
            <div className="relative" ref={exportMenuRef}>
              <Button
                variant="outline"
                size="sm"
                onClick={() => setShowExportMenu(!showExportMenu)}
                disabled={isExporting}
                className="h-8 px-2 sm:px-2.5 text-xs font-medium text-slate-700 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer"
                title="导出会话排障记录为 Markdown 或独立 HTML 报告"
              >
                {isExporting ? (
                  <Loader2 className="h-3.5 w-3.5 sm:mr-1 text-blue-500 animate-spin" />
                ) : (
                  <Download className="h-3.5 w-3.5 sm:mr-1 text-blue-500" />
                )}
                <span>
                  {isExporting ? (
                    '生成中...'
                  ) : (
                    <>
                      <span className="hidden sm:inline">导出报告</span>
                      <span className="sm:hidden">导出</span>
                    </>
                  )}
                </span>
              </Button>

              {showExportMenu && (
                <div className="absolute right-0 top-full mt-1.5 w-56 bg-white dark:bg-slate-900 rounded-xl border border-slate-200 dark:border-slate-800 shadow-xl p-1.5 z-50 text-xs space-y-1 animate-in fade-in duration-100">
                  <button
                    type="button"
                    onClick={() => handleExportChat('html')}
                    disabled={isExporting}
                    className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
                  >
                    <Globe className="h-4 w-4 text-emerald-500 shrink-0" />
                    <div className="flex-1 min-w-0">
                      <div className="font-semibold text-slate-900 dark:text-slate-100 flex items-center justify-between">
                        <span>下载 HTML 报告</span>
                        <span className="text-[10px] text-emerald-600 dark:text-emerald-400 font-mono">.html</span>
                      </div>
                      <div className="text-[10px] text-slate-400 truncate">单文件自包含、支持离线交互与打印</div>
                    </div>
                  </button>

                  <button
                    type="button"
                    onClick={handlePreviewHtml}
                    className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
                  >
                    <ExternalLink className="h-4 w-4 text-blue-500 shrink-0" />
                    <div className="flex-1 min-w-0">
                      <div className="font-semibold text-slate-900 dark:text-slate-100">新标签页预览 HTML</div>
                      <div className="text-[10px] text-slate-400 truncate">免下载直接在浏览器查看与快速打印</div>
                    </div>
                  </button>

                  <div className="h-px bg-slate-100 dark:bg-slate-800 my-1" />

                  <button
                    type="button"
                    onClick={() => handleExportChat('markdown')}
                    disabled={isExporting}
                    className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
                  >
                    <FileText className="h-4 w-4 text-indigo-500 shrink-0" />
                    <div className="flex-1 min-w-0">
                      <div className="font-semibold text-slate-900 dark:text-slate-100 flex items-center justify-between">
                        <span>下载 Markdown 报告</span>
                        <span className="text-[10px] text-indigo-600 dark:text-indigo-400 font-mono">.md</span>
                      </div>
                      <div className="text-[10px] text-slate-400 truncate">完整思维链与沙箱执行原始代码</div>
                    </div>
                  </button>
                </div>
              )}
            </div>

            <Button variant="outline" size="sm" className="h-8 px-2 sm:px-2.5 text-xs font-medium text-slate-700 dark:text-slate-300" title="我的扩展" onClick={() => setExtensionDialog({})}>
              <Blocks className="h-3.5 w-3.5 sm:mr-1 text-slate-500" />
              <span className="hidden sm:inline">我的扩展</span>
            </Button>
            <Button
              variant="outline"
              size="sm"
              onClick={handleNewTopic}
              disabled={isStartingNewTopic || isClearingHistory}
              className="h-8 px-2 sm:px-2.5 text-xs font-medium text-slate-700 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400"
              aria-label="开启新话题"
              title="开启新话题（保留长期记忆与滚动历史，隔离上文与沙箱变量）"
            >
              <MessageSquarePlus className="h-3.5 w-3.5 sm:mr-1" />
              <span className="hidden sm:inline">{isStartingNewTopic ? '切换中' : '新话题'}</span>
            </Button>
            <Button
              variant="outline"
              size="sm"
              onClick={handleClearHistory}
              disabled={isClearingHistory || isStartingNewTopic}
              className="h-8 px-2 sm:px-2.5 text-xs font-medium text-slate-700 dark:text-slate-300 hover:text-rose-600 dark:hover:text-rose-400"
              aria-label="清空聊天记录"
              title="清空聊天记录"
            >
              <History className="h-3.5 w-3.5 sm:mr-1" />
              <span className="hidden sm:inline">{isClearingHistory ? '正在清空' : '清空'}</span>
            </Button>

            <Button
              variant="outline"
              size="sm"
              onClick={() => setIsDrawerOpen(!isDrawerOpen)}
              className={`h-8 px-2 sm:px-2.5 text-xs font-medium cursor-pointer ${
                isDrawerOpen
                  ? 'bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400 border-blue-300 dark:border-blue-700'
                  : 'text-slate-700 dark:text-slate-300'
              }`}
              title="智能体设置与资产"
            >
              <Settings className="h-3.5 w-3.5 sm:mr-1 text-slate-500" />
              <span className="hidden sm:inline">设置</span>
              {(activeBot?.guidelines_count || activeBot?.script_skills_count || activeBot?.memories_count) ? (
                <span className="ml-1 px-1.5 py-0.2 rounded-full text-[9px] bg-blue-600 text-white font-mono">
                  {(activeBot?.guidelines_count || 0) + (activeBot?.script_skills_count || 0) + (activeBot?.memories_count || 0)}
                </span>
              ) : null}
            </Button>
          </div>
        </div>

        {/* 聊天气泡列表 */}
        <div
          ref={messagesContainerRef}
          onScroll={handleScroll}
          onWheel={handleWheel}
          className="flex-1 overflow-y-auto overflow-x-hidden px-2.5 sm:px-4 py-4 sm:py-5 space-y-6 relative min-w-0"
          style={{ overflowAnchor: 'auto' }}
        >
          {messages.length === 0 ? (
            isChatHydrating ? (
              <div className="h-full flex flex-col items-center justify-center text-center p-6 max-w-md mx-auto">
                <Loader2 className="h-7 w-7 text-blue-500 animate-spin mb-3" />
                <p className="text-xs font-medium text-slate-500 dark:text-slate-400">正在加载当前智能体会话...</p>
              </div>
            ) : historyLoadError ? (
              <div className="h-full flex flex-col items-center justify-center text-center p-6 max-w-md mx-auto space-y-3">
                <p className="text-xs text-rose-500 font-medium">{historyLoadError}</p>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => activeBotId && void loadBotHistory(activeBotId, botRequestEpochRef.current)}
                  className="text-xs cursor-pointer"
                >
                  <RefreshCw className="h-3.5 w-3.5 mr-1.5" />
                  <span>重试加载</span>
                </Button>
              </div>
            ) : (
            <div className="h-full flex flex-col items-center justify-center text-center p-6 max-w-xl mx-auto">
              <div className="h-16 w-16 rounded-2xl bg-gradient-to-tr from-blue-600 to-indigo-600 text-white flex items-center justify-center shadow-lg shadow-blue-500/20 mb-4">
                <Bot className="h-8 w-8" />
              </div>
              <h3 className="text-base font-bold text-slate-800 dark:text-slate-100 mb-1">
                欢迎使用 {activeBot?.name || 'TC 架构智能体'}
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400 mb-6 leading-relaxed">
                我具备直接调度腾讯云多业务全量接口（动态挂载 {totalApisCount} 项官方接口）、编写与执行 Python 脚本、以及根据您的要求<strong>自我沉淀技能</strong>和<strong>强化提示词</strong>的超能力。
              </p>

              {/* 快捷指令引导 */}
              <div className="w-full text-left">
                <div className="flex items-center justify-between mb-2 select-none">
                  <span className="text-[11px] font-semibold text-slate-500 dark:text-slate-400 uppercase tracking-wider flex items-center gap-1.5">
                    <Sparkles className="h-3.5 w-3.5 text-amber-500" />
                    <span>针对「{activeBot?.name || '当前智能体'}」的人格推荐指令：</span>
                  </span>
                  <button
                    onClick={handleRefreshSuggestedPrompts}
                    disabled={isRefreshingPrompts || !activeBot?.permissions?.can_edit_definition}
                    className="text-[11px] text-blue-600 dark:text-blue-400 hover:text-blue-700 dark:hover:text-blue-300 flex items-center gap-1 cursor-pointer font-medium disabled:opacity-40 transition-colors"
                    title="点击根据当前智能体人设，通过大模型换一批推荐指令"
                  >
                    <RefreshCw className={`h-3 w-3 ${isRefreshingPrompts ? 'animate-spin' : ''}`} />
                    <span>换一换</span>
                  </button>
                </div>
                <div className="grid grid-cols-1 gap-2">
                  {(activeBot?.suggested_prompts && activeBot.suggested_prompts.length > 0
                    ? activeBot.suggested_prompts
                    : [
                        `结合全量 ${totalApisCount} 项腾讯云接口，为我分析【${activeBot?.name || '当前智能体'}】的核心能力清单`,
                        '编写 Python 脚本批量检查关键管理员账号或活跃直播流在线状态',
                        '扫描当前系统中的全部群组与推流域名并输出基础信息报表',
                        '将我常用的排查参数与测试流 ID/群 ID 记录在你的长期记忆中',
                      ]
                  ).map((prompt: string, idx: number) => (
                    <button
                      key={idx}
                      onClick={() => handleSendMessage(prompt)}
                      className="p-2.5 text-xs text-left rounded-xl bg-white dark:bg-slate-900 border border-slate-200/80 dark:border-slate-800 hover:border-blue-400 dark:hover:border-blue-600 text-slate-700 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 transition-all shadow-2xs cursor-pointer flex items-center justify-between group"
                    >
                      <span className="truncate">{prompt}</span>
                      <ArrowRight className="h-3 w-3 opacity-0 group-hover:opacity-100 transition-opacity text-blue-500 shrink-0 ml-2" />
                    </button>
                  ))}
                </div>
              </div>
            </div>
            )
          ) : (
            <>
              {/* 顶部会话历史起点与向上翻页加载状态 */}
              {hasMoreHistory ? (
                <div className="flex items-center justify-center py-2 text-[11px] text-slate-400 select-none">
                  {isLoadingMoreHistory ? (
                    <div className="flex items-center gap-1.5 px-3 py-1 rounded-full bg-slate-100 dark:bg-slate-800 text-blue-600 dark:text-blue-400">
                      <Sparkles className="h-3.5 w-3.5 animate-spin" />
                      <span>正在加载更早历史会话...</span>
                    </div>
                  ) : (
                    <button
                      onClick={loadEarlierHistory}
                      className="flex items-center gap-1 px-3 py-1 rounded-full bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 dark:hover:bg-slate-700 text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 transition-colors cursor-pointer text-[11px]"
                    >
                      <ArrowDown className="h-3 w-3 rotate-180" />
                      <span>向上滑动或点击加载更早历史</span>
                    </button>
                  )}
                </div>
              ) : (
                <div className="flex items-center justify-center gap-2 py-2 text-[11px] text-slate-400/60 select-none">
                  <div className="h-px bg-slate-200 dark:bg-slate-800/80 w-12" />
                  <span>已展示全部历史会话（共 {totalHistoryCount || messages.length} 条记录）</span>
                  <div className="h-px bg-slate-200 dark:bg-slate-800/80 w-12" />
                </div>
              )}

              <AgentChatMessages
                key={activeBotId}
                messages={messages}
                bots={bots}
                activeBotId={activeBotId}
                activeRun={activeRunsMap[activeBotId]}
                modelName={activeBot?.model_override?.model_name || llmConfig.model_name}
                lastAssistantMessageId={lastAssistantMessageId}
                isBotBusy={isBotBusy}
                isStopping={isStopping}
                isClearingHistory={isClearingHistory}
                isResolvingApproval={isResolvingApproval}
                submittingQuestionId={submittingQuestionId}
                copiedCodeId={copiedCodeId}
                copyToClipboard={copyToClipboard}
                getAttachmentIcon={getAttachmentIcon}
                setPreviewImage={setPreviewImage}
                handleEditUserMessage={handleEditUserMessage}
                handleRegenerate={handleRegenerate}
                handleExportAllFiles={handleExportAllFiles}
                onOpenExtensions={(connectionId) => setExtensionDialog({ connectionId })}
                handleApprovalDecision={handleApprovalDecision}
                handleQuestionResponse={handleQuestionResponse}
                handleSendMessage={handleSendMessage}
              />
            </>
          )}
          {activeBotId && activeRunsMap[activeBotId]?.status === 'running' && <McpInputInbox key={activeBotId} botId={activeBotId} runId={activeRunsMap[activeBotId]?.run_id} />}
          {durableApprovals
            .filter(
              (item) =>
                (!item.decision || item.decision === 'suspended')
                && !messages.some((msg) => msg.pendingApproval?.approval_id === item.approval_id),
            )
            .map((item) => (
              <div key={item.approval_id} className="max-w-4xl mx-auto px-2 sm:px-4">
                <ConsentGateCard
                  approval={item}
                  onDecide={(decision) => handleApprovalDecision(item.approval_id, decision)}
                  isResolving={isStopping || isClearingHistory || isResolvingApproval === item.approval_id}
                />
              </div>
            ))}
          {activeBotId && !isChatHydrating && (
            <div className="max-w-4xl mx-auto px-2 sm:px-4 pt-1">
              <button
                type="button"
                onClick={() => {
                  const next = !showApprovalHistory
                  setShowApprovalHistory(next)
                  if (next) {
                    void fetchApprovalHistory(activeBotId, botRequestEpochRef.current)
                  }
                }}
                className="inline-flex items-center gap-1.5 text-[11px] text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 cursor-pointer"
              >
                <History className="h-3 w-3" />
                <span>
                  {showApprovalHistory
                    ? `收起历史审批记录${approvalHistory.length > 0 ? ` (${approvalHistory.length})` : ''}`
                    : '查看历史审批记录'}
                </span>
              </button>
              {showApprovalHistory && (
                <div className="mt-2 space-y-2">
                  {loadingApprovalHistory ? (
                    <div className="text-[11px] text-slate-400 flex items-center gap-1.5">
                      <Loader2 className="h-3 w-3 animate-spin" />
                      <span>正在加载历史审批记录...</span>
                    </div>
                  ) : approvalHistory.length === 0 ? (
                    <div className="text-[11px] text-slate-400">暂无已处理的持久审批记录</div>
                  ) : (
                    approvalHistory.map((item) => (
                      <ConsentGateCard
                        key={`hist-${item.approval_id}`}
                        approval={item}
                        onDecide={() => {}}
                        isResolving={true}
                      />
                    ))
                  )}
                </div>
              )}
            </div>
          )}
          <div ref={messagesEndRef} />

          {/* 浮动“直达最新”气泡：瞬时直达底部，移除迟缓的滚动动画 */}
          {showScrollBottom && (
            <button
              onClick={() => scrollToBottom()}
              className="sticky bottom-2 left-1/2 -translate-x-1/2 z-20 flex items-center gap-1.5 px-3.5 py-1.5 rounded-full bg-blue-600 hover:bg-blue-500 text-white text-xs font-semibold shadow-lg hover:shadow-xl transition-all cursor-pointer animate-in fade-in slide-in-from-bottom-2 duration-150"
            >
              <ArrowDown className="h-3.5 w-3.5" />
              <span>发现新内容，点击直达最新</span>
            </button>
          )}
        </div>

        {/* 底部输入框：去除通栏白色底框与生硬顶边框，改用悬浮自适应现代聊天卡片 */}
        <div className="p-4 pt-1 shrink-0 bg-transparent relative z-10">
          <div className="max-w-4xl mx-auto px-2 sm:px-4 relative" data-slash-composer>
            {isSlashMenuOpen && !pendingQuestion && !isGenerating && slashQuery !== null && <SlashCommandMenu
              commands={filteredSlashCommands} selectedIndex={selectedSlashIndex} loading={slashCommandsLoading} error={slashCommandsError}
              onSelect={handleSelectSlashCommand} onHover={setSelectedSlashIndex} />}
            {activeSlashCommand && <SlashCommandSelection command={activeSlashCommand} values={slashArguments[activeSlashCommand.id] || {}}
              onChange={(name, value) => setSlashArguments(previous => ({ ...previous, [activeSlashCommand.id]: { ...previous[activeSlashCommand.id], [name]: value } }))}
              onRemove={() => { setInputMessage(value => value.replace(/^\s*\S+\s*/, '')); setIsSlashMenuOpen(false) }} />}
            {/* @智能体协同指挥浮动选择面板 */}
            {isMentionDropdownOpen && filteredMentionBots.length > 0 && (
              <div
                ref={mentionDropdownRef}
                className="absolute bottom-full mb-2.5 left-2 sm:left-4 w-80 max-w-[calc(100vw-32px)] bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl shadow-2xl overflow-hidden z-50 p-1.5 animate-in fade-in slide-in-from-bottom-2 duration-150"
              >
                <div className="px-2.5 py-1.5 text-[10px] font-semibold text-slate-400 dark:text-slate-500 flex items-center justify-between border-b border-slate-100 dark:border-slate-800 mb-1">
                  <span className="flex items-center gap-1 text-blue-600 dark:text-blue-400">
                    <AtSign className="h-3 w-3" />
                    <span>协同指挥智能体</span>
                  </span>
                  <span>↑↓ 选择 · Enter 插入</span>
                </div>
                <div className="max-h-48 overflow-y-auto space-y-0.5">
                  {filteredMentionBots.map((bot, idx) => (
                    <button
                      key={bot.id}
                      type="button"
                      onClick={() => handleSelectMentionBot(bot)}
                      onMouseEnter={() => setSelectedMentionIndex(idx)}
                      className={`w-full text-left px-2.5 py-2 rounded-xl flex items-center gap-2.5 transition-colors cursor-pointer ${
                        selectedMentionIndex === idx
                          ? 'bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400'
                          : 'hover:bg-slate-50 dark:hover:bg-slate-800/60 text-slate-700 dark:text-slate-200'
                      }`}
                    >
                      <span className="text-lg leading-none shrink-0">{bot.avatar || '🤖'}</span>
                      <div className="flex-1 min-w-0">
                        <div className="text-xs font-bold truncate flex items-center gap-1.5">
                          <span>{bot.name}</span>
                          {(bot.can_create_bots || bot.is_default) && (
                            <span className="text-[9px] px-1.5 py-0.2 rounded-full bg-amber-100 dark:bg-amber-900/40 text-amber-700 dark:text-amber-300 font-normal">
                              孵化核心
                            </span>
                          )}
                        </div>
                        <div className="text-[10px] text-slate-400 dark:text-slate-500 truncate">
                          {bot.description || '协助处理专业 IM 业务需求'}
                        </div>
                      </div>
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* 待发送附件展示栏 */}
            {attachedFiles.length > 0 && (
              <div className="flex flex-wrap items-center gap-2 mb-2 p-1.5 bg-slate-50 dark:bg-slate-800/60 rounded-xl border border-slate-200 dark:border-slate-700/60">
                {attachedFiles.map((att, idx) => (
                  <div
                    key={att.id || idx}
                    className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 text-xs shadow-2xs group"
                  >
                    {att.data_url || (att.category === 'image' && att.url) ? (
                      <AuthenticatedImage
                        src={att.data_url || att.url}
                        alt={att.name}
                        onClick={() => setPreviewImage({ url: att.url || att.data_url || '', name: att.name })}
                        className="w-4 h-4 object-cover rounded-xs cursor-zoom-in hover:opacity-80"
                        title="点击查看原图"
                      />
                    ) : (
                      getAttachmentIcon(att.category, att.type)
                    )}
                    <span className="max-w-[150px] truncate text-slate-700 dark:text-slate-200 font-medium" title={att.name}>
                      {att.name}
                    </span>
                    <span className="text-[10px] text-slate-400">
                      ({att.size_formatted || `${Math.round(att.size / 1024)} KB`})
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        revokeLocalPreviewUrl(attachedFiles[idx]?.data_url)
                        setAttachedFiles((prev) => prev.filter((_, i) => i !== idx))
                      }}
                      className="text-slate-400 hover:text-rose-500 transition-colors ml-0.5 cursor-pointer"
                      title="移除附件"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  </div>
                ))}
                {isUploadingFile && (
                  <div className="flex items-center gap-1 px-2 py-1 text-xs text-blue-500 font-medium animate-pulse">
                    <Loader2 className="w-3 h-3 animate-spin" />
                    <span>解析上传中...</span>
                  </div>
                )}
              </div>
            )}

            <div
              onDragOver={handleDragOver}
              onDragLeave={handleDragLeave}
              onDrop={handleDrop}
              className={`flex items-end gap-2 bg-white dark:bg-slate-900 rounded-2xl border p-2.5 shadow-sm transition-all ${
                isDraggingOver
                  ? 'border-blue-500 bg-blue-50/20 dark:bg-blue-950/20 ring-2 ring-blue-500/20'
                  : 'border-slate-200/90 dark:border-slate-800 hover:border-slate-300 dark:hover:border-slate-700 focus-within:border-blue-500 dark:focus-within:border-blue-500 focus-within:ring-2 focus-within:ring-blue-500/10'
              }`}
            >
              <textarea
                ref={textareaRef}
                value={inputMessage}
                onChange={handleInputChange}
                onKeyDown={handleInputKeyDown}
                onPaste={handlePaste}
                aria-label="消息输入"
                aria-controls={isSlashMenuOpen && !pendingQuestion && !isGenerating && slashQuery !== null ? 'agent-slash-commands' : undefined}
                aria-activedescendant={isSlashMenuOpen && !pendingQuestion && !isGenerating && slashQuery !== null && filteredSlashCommands.length ? `slash-command-${selectedSlashIndex}` : undefined}
                placeholder={
                  pendingQuestion
                    ? '直接输入文字回复智能体的提问（Enter 发送），或在上方卡片中选择'
                    : attachedFiles.length > 0
                    ? `已附加 ${attachedFiles.length} 个文件，可直接按 Enter 发送自动解析，或补充具体分析需求...`
                    : `给 ${activeBot?.name || '智能体'} 发送指令，输入 / 选择技能与 MCP 提示、@智能体协同，或调度 ${totalApisCount} 项云接口... (Enter 发送)`
                }
                rows={2}
                className="flex-1 bg-transparent resize-none border-0 focus:outline-hidden text-xs text-slate-800 dark:text-slate-100 placeholder-slate-400 p-1 leading-relaxed"
              />

              {/* 文件上传触发按钮 */}
              <label
                title="上传文件 (DOCX, XLSX, CSV, TXT, PDF, 图片等)"
                className={`h-8.5 px-2 rounded-xl text-slate-500 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors flex items-center gap-1 text-xs font-medium cursor-pointer shrink-0 ${
                  isUploadingFile ? 'opacity-50 cursor-not-allowed' : ''
                }`}
              >
                {isUploadingFile ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-blue-500" />
                ) : (
                  <Paperclip className="h-3.5 w-3.5 text-blue-500" />
                )}
                <span className="hidden sm:inline text-[11px] font-medium text-slate-600 dark:text-slate-300">
                  {isUploadingFile ? '上传中' : '文件'}
                </span>
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  onChange={handleFileInputChange}
                  disabled={isUploadingFile || isGenerating}
                  className="hidden"
                  accept=".docx,.xlsx,.xls,.csv,.txt,.json,.md,.log,.pdf,image/*"
                />
              </label>

              {/* 快捷输入 @ 协同指挥按钮 */}
              <button
                type="button"
                onClick={handleStartMention}
                title="协同指挥其他智能体 (@)"
                className="h-8.5 px-2 rounded-xl text-slate-500 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors flex items-center gap-1 text-xs font-medium cursor-pointer shrink-0"
              >
                <AtSign className="h-3.5 w-3.5 text-blue-500" />
                <span className="hidden sm:inline text-[11px] font-medium text-slate-600 dark:text-slate-300">协同</span>
              </button>

              {pendingQuestion && (
                <button
                  type="button"
                  onClick={() => void handleComposerSubmit()}
                  disabled={isStopping || isClearingHistory || !inputMessage.trim() || submittingQuestionId !== null}
                  title="回复智能体的提问"
                  aria-label="回复智能体的提问"
                  className="h-8.5 w-8.5 rounded-xl bg-blue-600 hover:bg-blue-500 disabled:opacity-40 text-white flex items-center justify-center shadow-xs cursor-pointer transition-transform active:scale-95 shrink-0"
                >
                  <Send className="h-4 w-4" />
                </button>
              )}
              {isBotBusy ? (
                <button
                  type="button"
                  onClick={handleStopGeneration}
                  disabled={isStopping || isClearingHistory}
                  className="h-8.5 px-3 rounded-xl bg-rose-600 hover:bg-rose-500 text-white flex items-center gap-1.5 text-xs font-semibold shadow-xs cursor-pointer transition-colors"
                >
                  <Square className="h-3.5 w-3.5" />
                  <span>{isStopping ? '正在停止' : '停止'}</span>
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => void handleComposerSubmit()}
                  disabled={isClearingHistory || (!inputMessage.trim() && attachedFiles.length === 0)}
                  className="h-8.5 w-8.5 rounded-xl bg-blue-600 hover:bg-blue-500 disabled:opacity-40 text-white flex items-center justify-center shadow-xs cursor-pointer transition-transform active:scale-95 shrink-0"
                >
                  <Send className="h-4 w-4" />
                </button>
              )}
            </div>
            <div className="text-center mt-1.5 select-none">
              <span className="text-[10px] text-slate-400 dark:text-slate-500 truncate block max-w-xs sm:max-w-none mx-auto">
                支持上传 DOCX、XLSX、CSV、TXT、PDF 与图片 · 支持 Python 脚本处理、自然语言多 Agent 协同 · Enter 发送
              </span>
            </div>
          </div>
        </div>
      </section>

      <AgentAssetDrawer
        isDrawerOpen={isDrawerOpen}
        onClose={() => setIsDrawerOpen(false)}
        windowWidth={windowWidth}
        activeTab={activeTab}
        onSelectTab={(tab) => {
          setActiveTab(tab)
          if (tab === 'files') void fetchBotFiles()
          if (tab === 'knowledge') void fetchKnowledgeDocs()
        }}
        activeBotId={activeBotId}
        activeBot={activeBot}
        isAdminUser={isAdminUser}
        currentIdentity={currentIdentity}
        ownershipSubject={ownershipSubject}
        setOwnershipSubject={setOwnershipSubject}
        handleTransferOwnership={handleTransferOwnership}
        prompt={{
          activeBot,
          llmConfig,
          botFilesCount: botFiles.length,
          onSaveBasePrompt: handleSaveBasePrompt,
          isSavingBasePrompt,
          onOpenEditProfileModal: handleOpenEditProfileModal,
          onOpenModelModal: () => setIsModelModalOpen(true),
          onDeleteActiveBot: handleDeleteActiveBot,
          onDeleteGuideline: (gId) => setDeletingGuidelineId(gId),
          onDeleteMemory: (key) => setDeletingMemoryKey(key),
          onInspectSkill: (skill) => {
            setInspectingSkill(skill)
            setIsSkillModalOpen(true)
          },
          showToast,
        }}
        skills={{
          scriptSkills: activeBot?.script_skills || [],
          isPublicBot: activeBot?.visibility === 'public',
          onInspectScriptSkill: (skill) => {
            setInspectingSkill(skill)
            setIsSkillModalOpen(true)
          },
          onDeleteScriptSkill: setDeletingScriptSkill,
          botId: activeBotId,
          refreshKey: packagesRefresh,
          onOpenPackages: (packageId) => setExtensionDialog({ tab: 'skill_package', packageId }),
          onEditScriptSkill: (skill) => {
            setEditingScriptSkill(skill)
            setIsSaveSkillModalOpen(true)
          },
          onPackageDraft: (skill) => void generatePackageDraft(skill),
          onCreateScriptSkill: () => {
            setEditingScriptSkill(null)
            setIsSaveSkillModalOpen(true)
          },
          onRunScriptSkill: (name) => handleSendMessage(`请运行脚本技能 ${name}`),
        }}
        files={{
          botFiles,
          isLoadingFiles,
          isCleaningFiles,
          onCleanupOrphanFiles: handleCleanupOrphanFiles,
          onExportAllFiles: handleExportAllFiles,
          onDeleteBotFile: handleDeleteBotFile,
          onBatchDeleteBotFiles: handleBatchDeleteBotFiles,
          onPreviewImage: setPreviewImage,
          getAttachmentIcon,
        }}
        knowledge={{
          activeBotId,
          isPublicBot: activeBot?.visibility === 'public',
          knowledgeDocs,
          isLoadingKnowledge,
          isUploadingKnowledge,
          isSearchingKnowledge,
          knowledgeSearchQuery,
          setKnowledgeSearchQuery,
          knowledgeSearchResults,
          hasSearchedKnowledge,
          knowledgeFileInputRef,
          onUploadKnowledge: handleUploadKnowledge,
          onToggleKnowledgeDoc: handleToggleKnowledgeDoc,
          onDeleteKnowledgeDoc: handleDeleteKnowledgeDoc,
          onRetryKnowledgeDoc: handleRetryKnowledgeDoc,
          onBatchDeleteKnowledgeDocs: handleBatchDeleteKnowledgeDocs,
          onTestSearchKnowledge: handleTestSearchKnowledge,
        }}
        onBatchDeleteGuidelines={handleBatchDeleteGuidelines}
        onBatchDeleteMemories={handleBatchDeleteMemories}
      />

      {/* 二次确认删除智能体安全弹窗 */}
      {isDeleteConfirmModalOpen && activeBot && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/60 backdrop-blur-xs animate-in fade-in duration-150"
          onClick={() => {
            if (!isDeletingBot) {
              setIsDeleteConfirmModalOpen(false)
              setDeleteConfirmInput('')
            }
          }}
        >
          <div
            className="bg-white dark:bg-slate-900 border border-rose-200 dark:border-rose-900/60 rounded-3xl w-full max-w-md shadow-2xl p-6 space-y-4"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start gap-3.5 border-b border-slate-100 dark:border-slate-800 pb-4">
              <div className="w-11 h-11 rounded-2xl bg-rose-50 dark:bg-rose-950/60 border border-rose-200/80 dark:border-rose-900 flex items-center justify-center shrink-0">
                <Trash2 className="w-5 h-5 text-rose-600" />
              </div>
              <div>
                <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">二次确认：彻底删除智能体</h3>
                <p className="text-[11px] text-rose-500 font-semibold mt-0.5">⚠️ 高危不可逆操作：数据将从磁盘彻底抹除</p>
              </div>
            </div>

            <div className="text-xs text-slate-600 dark:text-slate-300 space-y-2 bg-slate-50 dark:bg-slate-950/50 p-3.5 rounded-2xl border border-slate-200/80 dark:border-slate-800/80 leading-relaxed">
              <p className="font-semibold text-slate-800 dark:text-slate-100">
                确定要删除智能体「<span className="text-rose-600 dark:text-rose-400">{activeBot.name}</span>」吗？
              </p>
              <p className="text-[11px] text-slate-500 dark:text-slate-400">
                执行后系统将严格清理并彻底抹除以下全部数据：
              </p>
              <ul className="text-[11px] text-slate-500 dark:text-slate-400 list-disc list-inside space-y-1 pl-1">
                <li>智能体人设身份与配置文件 (<code className="text-slate-600 dark:text-slate-300">config.json</code>)</li>
                <li>该智能体积累的全部长期事实记忆 (<code className="text-slate-600 dark:text-slate-300">memory.json</code>)</li>
                <li>该智能体自主沉淀的全部 Python 专属技能代码 (<code className="text-slate-600 dark:text-slate-300">skills/*.py</code>)</li>
                <li>全部历史对话记录与分析执行轨迹 (<code className="text-slate-600 dark:text-slate-300">history.json</code>)</li>
                <li>立即中断并终止后台运行中的所有会话任务与沙箱</li>
              </ul>
            </div>

            <div className="space-y-1.5">
              <label className="text-[11px] text-slate-600 dark:text-slate-400 font-medium">
                请输入智能体名称「<span className="text-slate-900 dark:text-slate-100 font-bold select-all">{activeBot.name}</span>」以完成二次确认：
              </label>
              <input
                type="text"
                value={deleteConfirmInput}
                onChange={(e) => setDeleteConfirmInput(e.target.value)}
                placeholder={`输入「${activeBot.name}」确认删除`}
                className="w-full text-xs px-3.5 py-2.5 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 focus:outline-hidden focus:border-rose-500 dark:focus:border-rose-500 focus:ring-2 focus:ring-rose-500/10 text-slate-800 dark:text-slate-100"
                autoFocus
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && deleteConfirmInput.trim() === activeBot.name.trim() && !isDeletingBot) {
                    handleConfirmDeleteActiveBot()
                  }
                }}
              />
            </div>

            <div className="flex justify-end gap-2 pt-2 border-t border-slate-100 dark:border-slate-800">
              <Button
                variant="outline"
                size="sm"
                disabled={isDeletingBot}
                onClick={() => {
                  setIsDeleteConfirmModalOpen(false)
                  setDeleteConfirmInput('')
                }}
                className="text-xs"
              >
                取消
              </Button>
              <Button
                variant="destructive"
                size="sm"
                disabled={deleteConfirmInput.trim() !== activeBot.name.trim() || isDeletingBot}
                onClick={handleConfirmDeleteActiveBot}
                className="bg-rose-600 hover:bg-rose-500 text-white text-xs font-semibold shadow-xs disabled:opacity-40"
              >
                {isDeletingBot ? (
                  <div className="flex items-center gap-1.5">
                    <RefreshCw className="h-3 w-3 animate-spin" />
                    <span>正在彻底清理...</span>
                  </div>
                ) : (
                  '我已了解后果，确认彻底删除'
                )}
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* 4. 新建智能体弹窗（Grok 风格：居中头像选择、自生成 ID 与提示词、进度锁定） */}
      {isCreateBotModalOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/60 backdrop-blur-xs p-4"
          onClick={() => {
            if (!isCreatingBot) {
              setIsCreateBotModalOpen(false)
              setNewBotData({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
              setUserSelectedAvatar(false)
              setSelectedTemplateId(null)
            }
          }}
        >
          <div
            className="w-full max-w-lg bg-white dark:bg-slate-900 rounded-3xl border border-slate-200 dark:border-slate-800 p-4 sm:p-6 shadow-2xl space-y-4 max-h-[92vh] overflow-y-auto"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100 flex items-center gap-2">
                <Bot className="h-4 w-4 text-blue-600" />
                <span>创建专属智能体</span>
              </h3>
              {!isCreatingBot && (
                <button
                  onClick={() => {
                    setIsCreateBotModalOpen(false)
                    setNewBotData({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
                    setUserSelectedAvatar(false)
                    setSelectedTemplateId(null)
                  }}
                  className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer p-1 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
                  title="关闭"
                >
                  <span className="text-lg leading-none">&times;</span>
                </button>
              )}
            </div>

            {isCreatingBot ? (
              <div className="py-4 flex flex-col items-center text-center space-y-5">
                {/* 居中脉冲头像 */}
                <div className="relative">
                  <div className="w-20 h-20 rounded-full bg-linear-to-tr from-blue-500/20 via-indigo-500/20 to-purple-500/20 border-2 border-blue-500/40 flex items-center justify-center text-4xl shadow-lg relative z-10 animate-bounce duration-1000">
                    {newBotData.avatar || '🤖'}
                  </div>
                  <div className="absolute inset-0 rounded-full bg-blue-500/20 blur-xl animate-pulse" />
                </div>

                <div>
                  <h4 className="text-sm font-bold text-slate-900 dark:text-slate-100">
                    正在为您创建专属智能体「{newBotData.name}」
                  </h4>
                  <p className="text-xs text-slate-500 dark:text-slate-400 mt-1">
                    大模型正在自主生成系统人设、编排 REST 接口与沙箱策略
                  </p>
                </div>

                {/* 阶段进度清单 */}
                <div className="w-full bg-slate-50 dark:bg-slate-950/70 rounded-2xl border border-slate-200/80 dark:border-slate-800/80 p-4 space-y-3.5 text-left">
                  {/* Stage 1 */}
                  <div className="flex items-center gap-3">
                    <div className="shrink-0">
                      {createProgressStage > 1 ? (
                        <CheckCircle2 className="w-4 h-4 text-emerald-500" />
                      ) : createProgressStage === 1 ? (
                        <Loader2 className="w-4 h-4 text-blue-500 animate-spin" />
                      ) : (
                        <div className="w-4 h-4 rounded-full border border-slate-300 dark:border-slate-700" />
                      )}
                    </div>
                    <div className="flex-1 min-w-0">
                      <p className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                        角色定位与人设提示词生成
                      </p>
                      <p className="text-[11px] text-slate-400">
                        {createProgressStage > 1 ? '人设定位与思维链逻辑已确立' : '正在分析业务目标并构建 System Prompt...'}
                      </p>
                    </div>
                  </div>

                  {/* Stage 2 */}
                  <div className="flex items-center gap-3">
                    <div className="shrink-0">
                      {createProgressStage > 2 ? (
                        <CheckCircle2 className="w-4 h-4 text-emerald-500" />
                      ) : createProgressStage === 2 ? (
                        <Loader2 className="w-4 h-4 text-blue-500 animate-spin" />
                      ) : (
                        <div className="w-4 h-4 rounded-full border border-slate-300 dark:border-slate-700" />
                      )}
                    </div>
                    <div className="flex-1 min-w-0">
                      <p className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                        {newBotData.service_scope === 'none'
                          ? '通用对话与知识/记忆能力装配'
                          : `腾讯云多业务全量接口权限绑定 (${totalApisCount} APIs)`}
                      </p>
                      <p className="text-[11px] text-slate-400">
                        {createProgressStage > 2
                          ? '能力边界与上下文装配完成'
                          : newBotData.service_scope === 'none'
                          ? '正在装配轻量对话、记忆与文档工具链...'
                          : '正在装配多云 API 工具链与调用准则...'}
                      </p>
                    </div>
                  </div>

                  {/* Stage 3 */}
                  <div className="flex items-center gap-3">
                    <div className="shrink-0">
                      {createProgressStage >= 4 ? (
                        <CheckCircle2 className="w-4 h-4 text-emerald-500" />
                      ) : createProgressStage === 3 ? (
                        <Loader2 className="w-4 h-4 text-blue-500 animate-spin" />
                      ) : (
                        <div className="w-4 h-4 rounded-full border border-slate-300 dark:border-slate-700" />
                      )}
                    </div>
                    <div className="flex-1 min-w-0">
                      <p className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                        专属工作空间与执行引擎注册
                      </p>
                      <p className="text-[11px] text-slate-400">
                        {createProgressStage >= 4 ? '智能体引擎就绪，正在接入控制台...' : '正在初始化记忆体与 Python 执行上下文...'}
                      </p>
                    </div>
                  </div>
                </div>

                {/* 进度条与防关闭提示 */}
                <div className="w-full space-y-2">
                  <div className="h-1.5 w-full bg-slate-100 dark:bg-slate-800 rounded-full overflow-hidden">
                    <div
                      className="h-full bg-linear-to-r from-blue-600 to-indigo-600 transition-all duration-500 rounded-full"
                      style={{
                        width:
                          createProgressStage === 1
                            ? '35%'
                            : createProgressStage === 2
                            ? '70%'
                            : createProgressStage === 3
                            ? '90%'
                            : '100%',
                      }}
                    />
                  </div>
                  <div className="flex items-center justify-center gap-1.5 text-[11px] text-amber-600 dark:text-amber-400 font-medium pt-1">
                    <Lock className="w-3.5 h-3.5" />
                    <span>智能体正在自主构建中，请勿关闭或刷新窗口</span>
                  </div>
                </div>
              </div>
            ) : (
              <div className="space-y-4 text-xs">
                {/* 1. Grok Bot 风格：居中头像与头像选择器 */}
                <div className="flex flex-col items-center text-center">
                  <div className="relative group">
                    <div className="w-20 h-20 rounded-full bg-linear-to-b from-blue-500/10 to-indigo-500/10 dark:from-blue-900/30 dark:to-indigo-900/30 border-2 border-blue-500/30 dark:border-blue-500/40 flex items-center justify-center text-4xl shadow-md transition-all group-hover:scale-105">
                      {newBotData.avatar || '🤖'}
                    </div>
                    <div className="absolute -bottom-1 -right-1 bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-full p-1 shadow-xs text-slate-500">
                      <Sparkles className="w-3.5 h-3.5 text-amber-500" />
                    </div>
                  </div>
                  <p className="text-[11px] text-slate-400 dark:text-slate-500 mt-2 font-medium">选择智能体头像</p>

                  {/* 头像预设快捷选择 */}
                  <div className="flex items-center justify-center gap-1.5 flex-wrap max-w-xs mx-auto mt-2 p-1.5 bg-slate-50 dark:bg-slate-950/60 rounded-2xl border border-slate-200/60 dark:border-slate-800/60">
                    {BOT_AVATAR_PRESETS.map((emoji) => (
                      <button
                        key={emoji}
                        type="button"
                        onClick={() => {
                          setNewBotData((prev) => ({ ...prev, avatar: emoji }))
                          setUserSelectedAvatar(true)
                        }}
                        className={`w-7 h-7 rounded-lg flex items-center justify-center text-base transition-all cursor-pointer ${
                          newBotData.avatar === emoji
                            ? 'bg-white dark:bg-slate-800 ring-2 ring-blue-500 scale-110 shadow-xs'
                            : 'hover:bg-white/80 dark:hover:bg-slate-800/80 opacity-75 hover:opacity-100'
                        }`}
                        title={`选择 ${emoji}`}
                      >
                        {emoji}
                      </button>
                    ))}
                  </div>
                </div>

                {/* 1.5 预设业务角色模板（一键套用） */}
                {botTemplates.length > 0 && (
                  <div className="space-y-1.5 text-left">
                    <div className="flex items-center justify-between">
                      <label className="text-xs font-semibold text-slate-700 dark:text-slate-300 flex items-center gap-1.5">
                        <Sparkles className="w-3.5 h-3.5 text-amber-500" />
                        <span>预设业务角色（一键套用）</span>
                      </label>
                      {selectedTemplateId && (
                        <button
                          type="button"
                          onClick={() => {
                            setSelectedTemplateId(null)
                            setNewBotData({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
                            setUserSelectedAvatar(false)
                          }}
                          className="text-[11px] text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                        >
                          重置表单
                        </button>
                      )}
                    </div>
                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                      {botTemplates.map((tmpl) => {
                        const isSelected = selectedTemplateId === tmpl.id
                        return (
                          <button
                            key={tmpl.id}
                            type="button"
                            onClick={() => {
                              setSelectedTemplateId(tmpl.id)
                              setNewBotData({
                                name: tmpl.name,
                                goal: tmpl.goal,
                                avatar: tmpl.avatar,
                                service_scope: (tmpl.service_scope as 'auto' | 'none' | 'all') || 'all',
                              })
                              setUserSelectedAvatar(true)
                            }}
                            className={`flex flex-col items-start text-left p-2.5 rounded-2xl border transition-all cursor-pointer relative group ${
                              isSelected
                                ? 'bg-blue-50/90 dark:bg-blue-950/50 border-blue-500 ring-2 ring-blue-500/20 shadow-xs'
                                : 'bg-slate-50/80 dark:bg-slate-950/60 border-slate-200/80 dark:border-slate-800/80 hover:border-blue-400 dark:hover:border-blue-600 hover:bg-slate-100/50'
                            }`}
                          >
                            <div className="flex items-center gap-1.5 w-full">
                              <span className="text-xl leading-none">{tmpl.avatar}</span>
                              <span className="text-xs font-bold text-slate-900 dark:text-slate-100 truncate">
                                {tmpl.name}
                              </span>
                            </div>
                            <p className="text-[11px] text-slate-500 dark:text-slate-400 line-clamp-2 mt-1 leading-tight">
                              {tmpl.description}
                            </p>
                          </button>
                        )
                      })}
                    </div>
                  </div>
                )}

                {/* 2. 智能体名称 */}
                <div className="space-y-1">
                  <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300">
                    智能体名称 <span className="text-rose-500">*</span>
                  </label>
                  <input
                    type="text"
                    value={newBotData.name}
                    onChange={(e) => {
                      const val = e.target.value
                      let avatar = newBotData.avatar
                      if (!userSelectedAvatar) {
                        avatar = inferAvatarFromText(`${val} ${newBotData.goal}`)
                      }
                      setNewBotData({ ...newBotData, name: val, avatar })
                    }}
                    placeholder="如: 社群风控官、IM巡检专家、测试小管家"
                    className="w-full px-3.5 py-2.5 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs font-medium focus:border-blue-500 focus:outline-hidden"
                  />
                </div>

                {/* 3. 职责与业务目标 */}
                <div className="space-y-1">
                  <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300">
                    职责与业务目标（希望它做什么）
                  </label>
                  <textarea
                    value={newBotData.goal}
                    onChange={(e) => {
                      const val = e.target.value
                      let avatar = newBotData.avatar
                      if (!userSelectedAvatar) {
                        avatar = inferAvatarFromText(`${newBotData.name} ${val}`)
                      }
                      setNewBotData({ ...newBotData, goal: val, avatar })
                    }}
                    placeholder="简要描述您希望它解决的场景，例如：'日常闲聊问答、文案润色' 或 '负责群聊发言巡检与告警'..."
                    rows={3}
                    className="w-full px-3.5 py-2.5 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs leading-relaxed focus:border-blue-500 focus:outline-hidden resize-none"
                  />
                </div>

                {/* 3.5 能力模式（轻量对话 / 云业务全量） */}
                <div className="space-y-1.5">
                  <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300">
                    能力装配模式
                  </label>
                  <div className="grid grid-cols-3 gap-2">
                    {[
                      { id: 'auto', label: '自动判断', desc: '按名称与目标匹配' },
                      { id: 'none', label: '轻量对话', desc: '免挂业务API·省 Token' },
                      { id: 'all', label: '全量业务', desc: `挂载 ${totalApisCount} 项云与OpenAPI` },
                    ].map((opt) => {
                      const active = newBotData.service_scope === opt.id
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          onClick={() => setNewBotData({ ...newBotData, service_scope: opt.id })}
                          className={`p-2 rounded-xl border text-left transition-all cursor-pointer ${
                            active
                              ? 'bg-blue-50 dark:bg-blue-950/50 border-blue-500 ring-1 ring-blue-500/30'
                              : 'bg-slate-50 dark:bg-slate-950 border-slate-200 dark:border-slate-800 hover:border-blue-300'
                          }`}
                        >
                          <div className="text-[11px] font-bold text-slate-800 dark:text-slate-100">{opt.label}</div>
                          <div className="text-[10px] text-slate-500 dark:text-slate-400 mt-0.5 truncate">{opt.desc}</div>
                        </button>
                      )
                    })}
                  </div>
                  <div className="flex items-center gap-2 pt-1">
                    <span className="text-[11px] text-slate-500 dark:text-slate-400 shrink-0">或限定单一业务域:</span>
                    <select
                      value={['auto', 'none', 'all'].includes(newBotData.service_scope) ? '' : newBotData.service_scope}
                      onChange={(e) => {
                        const val = e.target.value
                        setNewBotData({ ...newBotData, service_scope: val || 'auto' })
                      }}
                      className="flex-1 px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-[11px] text-slate-700 dark:text-slate-300"
                    >
                      <option value="">不限定单一域（按上方卡片选择）</option>
                      {availableServices.map((svc) => (
                        <option key={svc.id} value={svc.id.toLowerCase()}>
                          {svc.protocol === 'openapi' ? '[OpenAPI] ' : '[腾讯云] '}
                          {svc.name} ({svc.id} · {svc.api_count ?? 0} 项)
                        </option>
                      ))}
                    </select>
                  </div>
                  <p className="text-[11px] text-slate-400 dark:text-slate-500 pt-0.5">
                    {newBotData.service_scope === 'none'
                      ? '💬 轻量对话模式：聚焦自然对话、记忆与文档知识库，跳过业务 API 说明与沙箱开销。'
                      : newBotData.service_scope === 'all'
                      ? '☁️ 全量业务模式：自动挂载全部腾讯云与已导入 OpenAPI 业务接口及 Python 沙箱。'
                      : newBotData.service_scope === 'auto'
                      ? '💡 自动判断：闲聊/通用写作类自动启用轻量模式；业务与运维类自动挂载接口与沙箱。'
                      : `🔌 指定业务域 (${newBotData.service_scope})：仅向该智能体开放所属服务接口，安全隔离更精准。`}
                  </p>
                </div>

                {/* 4. 底部操作栏 */}
                <div className="flex justify-end gap-2 pt-3 border-t border-slate-100 dark:border-slate-800">
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      setIsCreateBotModalOpen(false)
                      setNewBotData({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
                      setUserSelectedAvatar(false)
                      setSelectedTemplateId(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    size="sm"
                    onClick={handleCreateBot}
                    disabled={!newBotData.name.trim()}
                    className="bg-linear-to-r from-blue-600 to-indigo-600 hover:from-blue-500 hover:to-indigo-500 text-white font-semibold shadow-xs disabled:opacity-40"
                  >
                    🚀 一键智能创建
                  </Button>
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {/* 5. 查看自编技能代码弹窗 */}
      {isSkillModalOpen && inspectingSkill && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/60 backdrop-blur-xs p-4">
          <div className="w-full max-w-2xl bg-white dark:bg-slate-900 rounded-2xl border border-slate-200 dark:border-slate-800 p-4 sm:p-5 shadow-2xl space-y-4 max-h-[92vh] overflow-y-auto">
            <div className="flex items-center justify-between">
              <div>
                <h3 className="text-sm font-bold font-mono text-blue-600 dark:text-blue-400">
                  {inspectingSkill.name}
                </h3>
                <p className="text-xs text-slate-500">{inspectingSkill.description}</p>
              </div>
              <button onClick={() => setIsSkillModalOpen(false)} className="text-slate-400 hover:text-slate-600 cursor-pointer">
                &times;
              </button>
            </div>

            <LazyBoundary>
              <ScriptSkillReview
                key={`${activeBotId}:${inspectingSkill.name}`}
                botId={activeBotId}
                name={inspectingSkill.name}
                onChanged={() => { setIsSkillModalOpen(false); loadBotDetails(activeBotId); fetchBots() }}
                sourceRevision={(inspectingSkill as ScriptSkillItem & { revision?: number }).revision}
                source={
                  <div className="rounded-xl bg-white dark:bg-slate-950 border border-slate-200 dark:border-slate-800 overflow-hidden">
                    <CodeEditor
                      value={inspectingSkill.code}
                      filename={`${inspectingSkill.name || 'skill'}.py`}
                      label={inspectingSkill.name || '脚本源码'}
                      readOnly
                      height="22rem"
                    />
                  </div>
                }
                actions={
                  <div className="flex justify-between items-center pt-2">
                    <div className="flex items-center gap-3">
                      <span className="text-[11px] text-slate-400 font-mono">创建于: {inspectingSkill.created_at?.slice(0, 10)}</span>
                      <button
                        type="button"
                        onClick={() => void copyToClipboard(inspectingSkill.code, 'skill-source')}
                        className="text-[11px] text-slate-400 hover:text-slate-200 flex items-center gap-1 cursor-pointer"
                      >
                        <Copy className="h-3 w-3" />
                        <span>{copiedCodeId === 'skill-source' ? '已复制代码' : '复制代码'}</span>
                      </button>
                    </div>
                    <Button
                      size="sm"
                      onClick={() => {
                        setIsSkillModalOpen(false)
                        handleSendMessage(`运行脚本技能 ${inspectingSkill.name}`)
                      }}
                      className="bg-blue-600 hover:bg-blue-500 text-white cursor-pointer"
                    >
                      在聊天中运行 ▶
                    </Button>
                  </div>
                }
              />
            </LazyBoundary>
          </div>
        </div>
      )}

      {/* 服务级配置与当前认证范围的能力策略，共用一个草稿/保存入口。 */}
      {isModelModalOpen && isAdminUser && (
        <LazyBoundary>
          <AgentSettingsDialog onClose={() => setIsModelModalOpen(false)} onModelSaved={setLlmConfig} returnFocusTo={modelSettingsTriggerRef.current} />
        </LazyBoundary>
      )}

      {/* 6.5 编辑智能体资料弹窗 (名称、头像、描述) */}
      {isEditProfileModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/60 backdrop-blur-xs p-4">
          <div className="w-full max-w-md bg-white dark:bg-slate-900 rounded-2xl border border-slate-200 dark:border-slate-800 p-4 sm:p-5 shadow-2xl space-y-4 max-h-[92vh] overflow-y-auto">
            <div className="flex items-center justify-between border-b border-slate-100 dark:border-slate-800 pb-3">
              <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100 flex items-center gap-2">
                <Edit3 className="h-4 w-4 text-blue-500" />
                <span>编辑智能体资料</span>
              </h3>
              <button
                onClick={() => setIsEditProfileModalOpen(false)}
                className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer text-lg leading-none"
              >
                &times;
              </button>
            </div>

            <div className="space-y-3.5 text-xs">
              <div>
                <label className="block text-slate-600 dark:text-slate-400 mb-1.5 font-medium">选择或输入头像 (Emoji)</label>
                <div className="flex items-center gap-2 mb-2">
                  <div className="w-10 h-10 rounded-xl bg-blue-50 dark:bg-blue-950/60 border border-blue-200 dark:border-blue-800 flex items-center justify-center text-xl shrink-0">
                    {editProfileData.avatar || '🤖'}
                  </div>
                  <input
                    type="text"
                    value={editProfileData.avatar}
                    onChange={(e) => setEditProfileData({ ...editProfileData, avatar: e.target.value })}
                    placeholder="Emoji"
                    maxLength={4}
                    className="w-20 px-3 py-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs text-center font-mono"
                  />
                  <span className="text-[11px] text-slate-400">点击下方快速预设：</span>
                </div>
                <div className="flex flex-wrap gap-1.5 p-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800">
                  {AVATAR_PRESETS.map((emoji) => (
                    <button
                      key={emoji}
                      type="button"
                      onClick={() => setEditProfileData({ ...editProfileData, avatar: emoji })}
                      className={`w-7 h-7 rounded-lg text-sm flex items-center justify-center transition-all cursor-pointer ${
                        editProfileData.avatar === emoji
                          ? 'bg-blue-100 dark:bg-blue-900 border border-blue-400 scale-110 shadow-2xs'
                          : 'hover:bg-white dark:hover:bg-slate-800'
                      }`}
                    >
                      {emoji}
                    </button>
                  ))}
                </div>
              </div>

              <div>
                <label className="block text-slate-600 dark:text-slate-400 mb-1 font-medium">智能体名称</label>
                <input
                  type="text"
                  value={editProfileData.name}
                  onChange={(e) => setEditProfileData({ ...editProfileData, name: e.target.value })}
                  placeholder="如: 群组风控助手"
                  className="w-full px-3 py-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs font-medium"
                />
              </div>

              <div>
                <label className="block text-slate-600 dark:text-slate-400 mb-1 font-medium">业务职责与定位描述</label>
                <textarea
                  value={editProfileData.description}
                  onChange={(e) => setEditProfileData({ ...editProfileData, description: e.target.value })}
                  placeholder="简要描述该智能体的专属场景和分工..."
                  rows={3}
                  className="w-full px-3 py-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs resize-none"
                />
              </div>

              <div>
                <label className="block text-slate-600 dark:text-slate-400 mb-1 font-medium">能力装配模式</label>
                <select
                  value={editProfileData.service_scope}
                  onChange={(e) => setEditProfileData({ ...editProfileData, service_scope: e.target.value })}
                  className="w-full px-3 py-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs font-medium"
                >
                  <option value="none">轻量对话模式 (none · 免挂载业务接口，无沙箱)</option>
                  <option value="all">全量业务模式 (all · 腾讯云 + 全部 OpenAPI + 沙箱)</option>
                  {availableServices.map((svc) => (
                    <option key={svc.id} value={svc.id.toLowerCase()}>
                      指定业务域 ({svc.id} · {svc.name}{svc.protocol === 'openapi' ? ' [OpenAPI]' : ''})
                    </option>
                  ))}
                  {editProfileData.service_scope &&
                    editProfileData.service_scope !== 'none' &&
                    editProfileData.service_scope !== 'all' &&
                    !availableServices.some((s) => s.id.toLowerCase() === editProfileData.service_scope.toLowerCase()) && (
                      <option value={editProfileData.service_scope}>
                        指定域 ({editProfileData.service_scope})
                      </option>
                    )}
                </select>
                <p className="text-[10px] text-slate-400 mt-1">
                  切换模式后下一轮对话即刻生效；历史与人设保持兼容，也可随时在顶部快捷切换。
                </p>
              </div>
            </div>

            <div className="flex items-center justify-end gap-2 pt-2 border-t border-slate-100 dark:border-slate-800">
              <Button
                variant="outline"
                size="sm"
                onClick={() => setIsEditProfileModalOpen(false)}
                disabled={isSavingProfile}
                className="cursor-pointer"
              >
                取消
              </Button>
              <Button
                size="sm"
                onClick={handleSaveProfile}
                disabled={isSavingProfile || !editProfileData.name.trim()}
                className="bg-blue-600 hover:bg-blue-500 text-white font-semibold cursor-pointer"
              >
                {isSavingProfile ? '保存中...' : '保存资料'}
              </Button>
            </div>
          </div>
        </div>
      )}

      {extensionDialog && (
        <LazyBoundary>
          <ExtensionManagerDialog key={activeBotId} botId={activeBotId} initialConnection={extensionDialog.connectionId} initialPackage={extensionDialog.packageId} initialTab={extensionDialog.tab} initialDraft={extensionDialog.draft} onClose={() => { setExtensionDialog(null); setPackagesRefresh(value => value + 1) }} />
        </LazyBoundary>
      )}

      {isSaveSkillModalOpen && (
        <LazyBoundary>
          <ScriptSkillEditor key={`${activeBotId}:${editingScriptSkill?.name || 'new'}`} botId={activeBotId} skill={editingScriptSkill} onClose={() => setIsSaveSkillModalOpen(false)} onSaved={async () => {
            const botId = activeBotId, at = botRequestEpochRef.current
            await loadBotDetails(botId, at)
            if (!isCurrentBotRequest(botId, at)) return
            setIsSaveSkillModalOpen(false); fetchBots(); setActiveTab('skills'); setIsDrawerOpen(true)
          }} />
        </LazyBoundary>
      )}
      {deletingScriptSkill && <ConfirmationDialog title={`删除脚本技能“${deletingScriptSkill}”？`} description="删除当前用户在此智能体中的脚本技能及版本记录。" confirmLabel="删除脚本技能" destructive busy={deletingScriptBusy} onCancel={() => setDeletingScriptSkill(null)} onConfirm={() => void handleDeleteSkill(deletingScriptSkill)} />}
      {deletingGuidelineId && <ConfirmationDialog title="删除行为准则？" description="将从当前智能体删除该条自适应准则，删除后不可恢复。" confirmLabel="删除准则" destructive busy={deletingMetaBusy} onCancel={() => { if (!deletingMetaBusy) setDeletingGuidelineId(null) }} onConfirm={() => void handleDeleteGuideline(deletingGuidelineId)} />}
      {deletingMemoryKey && <ConfirmationDialog title={`删除记忆“${deletingMemoryKey}”？`} description="删除该条持久化键值记忆，删除后智能体将不再携带该上下文。" confirmLabel="删除记忆" destructive busy={deletingMetaBusy} onCancel={() => { if (!deletingMetaBusy) setDeletingMemoryKey(null) }} onConfirm={() => void handleDeleteMemory(deletingMemoryKey)} />}

      {/* 图片点击放大全屏灯箱预览 (Image Lightbox) */}
      {previewImage && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 backdrop-blur-xs p-4 sm:p-8 animate-in fade-in duration-150 select-none"
          onClick={() => setPreviewImage(null)}
        >
          <div
            className="relative max-w-5xl max-h-[90vh] flex flex-col items-center bg-slate-900/95 rounded-2xl border border-white/15 shadow-2xl overflow-hidden p-3.5 select-text"
            onClick={(e) => e.stopPropagation()}
          >
            {/* 顶部工具栏 */}
            <div className="w-full flex items-center justify-between pb-2 mb-2 border-b border-white/10 text-white/90 text-xs px-2 shrink-0">
              <span className="truncate max-w-md font-medium text-slate-200" title={previewImage.name || '图片预览'}>
                {previewImage.name || '图片预览'}
              </span>
              <div className="flex items-center gap-2">
                {previewImage.url.startsWith('/api/') ? (
                  <button
                    type="button"
                    onClick={() => {
                      downloadWithAuth(previewImage.url, previewImage.name || 'image.png').catch((error) =>
                        showToast({ type: 'error', message: error?.message || '下载原图失败' })
                      )
                    }}
                    className="p-1.5 rounded-lg bg-white/10 hover:bg-white/20 text-white transition-colors cursor-pointer"
                    title="下载原图"
                  >
                    <Download className="h-4 w-4" />
                  </button>
                ) : (
                  <a
                    href={previewImage.url}
                    target="_blank"
                    rel="noreferrer"
                    download={previewImage.name || 'image.png'}
                    className="p-1.5 rounded-lg bg-white/10 hover:bg-white/20 text-white transition-colors cursor-pointer"
                    title="在新标签页打开 / 下载原图"
                  >
                    <ExternalLink className="h-4 w-4" />
                  </a>
                )}
                <button
                  type="button"
                  onClick={() => setPreviewImage(null)}
                  className="p-1.5 rounded-lg bg-white/10 hover:bg-white/20 text-white transition-colors cursor-pointer"
                  title="关闭 (Esc)"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>

            {/* 原图展示区 */}
            <div className="flex-1 overflow-auto flex items-center justify-center max-h-[80vh] w-full p-1">
              <AuthenticatedImage
                src={previewImage.url}
                alt={previewImage.name || '预览'}
                className="max-w-full max-h-[75vh] object-contain rounded-lg shadow-md select-none"
              />
            </div>
          </div>
        </div>
      )}

      {/* 多智能体协同网络拓扑全息视图弹窗 */}
      {showTopologyModal && (
        <LazyBoundary>
          <AgentTopologyViewer
            mode="modal"
            isOpen={showTopologyModal}
            onClose={() => setShowTopologyModal(false)}
            onSelectBot={(botId) => {
              setActiveBotId(botId)
              setShowTopologyModal(false)
            }}
            activeBotId={activeBotId}
          />
        </LazyBoundary>
      )}
    </div>
  )
}
