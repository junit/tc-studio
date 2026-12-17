import React, { useMemo, type ReactNode } from 'react'
import { Archive, Check, Copy, Download, Edit3, Eye, FolderArchive, RotateCcw, Sparkles } from 'lucide-react'
import { downloadWithAuth } from '@/lib/auth'
import { AuthenticatedImage } from '@/components/common/AuthenticatedImage'
import { DEFAULT_MODEL_NAME } from '@/lib/defaults'
import { MarkdownView } from '@/components/common/MarkdownView'
import {
  applyQuestionFollowups, interactionsFromMetadata, lateAnswerMessage,
  type AgentQuestionAnswer, type AgentQuestionData, type AgentQuestionFollowup,
} from '@/lib/agent-questions'
import { AgentExecutionRun, buildAgentRunFromMessage } from './AgentMessageCards'
import { AgentQuestionCard } from './AgentQuestionCard'
import { ConsentGateCard } from './ConsentGateCard'
import { McpActivityInbox } from './McpActivityInbox'
import type { BotSummary } from './drawer/types'
import type { ActiveRunSummary, ChatMessage } from './types'

interface AgentChatMessagesProps {
  messages: ChatMessage[]
  bots: BotSummary[]
  activeBotId: string
  activeRun?: ActiveRunSummary
  modelName?: string
  lastAssistantMessageId?: string
  isBotBusy: boolean
  isStopping: boolean
  isClearingHistory: boolean
  isResolvingApproval: string | null
  submittingQuestionId: string | null
  copiedCodeId: string | null
  copyToClipboard: (text: string, id: string) => Promise<void>
  getAttachmentIcon: (category?: string, type?: string) => ReactNode
  setPreviewImage: (image: { url: string; name: string }) => void
  handleEditUserMessage: (message: ChatMessage) => void
  handleRegenerate: (messageId: string) => void
  handleExportAllFiles: () => void
  onOpenExtensions: (connectionId: string) => void
  handleApprovalDecision: (approvalId: string, decision: 'approve' | 'reject') => void
  handleQuestionResponse: (
    question: AgentQuestionData,
    action: 'answer' | 'skip',
    body?: { answers: AgentQuestionAnswer[] },
  ) => Promise<boolean>
  handleSendMessage: (text: string, followup: AgentQuestionFollowup) => Promise<boolean>
}

// 渲染包含智能体名称/协同的用户发言气泡 (支持自然语言及 @ 智能体)
const renderUserContentWithMentions = (content: string, allBots: BotSummary[]) => {
  if (!content) return null
  // 过滤出有实际名字的智能体（长度>=2），按名称长度降序排列优先匹配长词
  const botNames = allBots
    .map((b) => b.name)
    .filter((n) => n && n.length >= 2)
    .sort((a, b) => b.length - a.length)

  if (botNames.length === 0) return content

  // 匹配 @智能体名称 或 直接出现的智能体名称
  const escaped = botNames.map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')
  const regex = new RegExp(`(@?(?:${escaped}))`, 'g')
  const parts = content.split(regex)

  return parts.map((part, i) => {
    const cleanName = part.startsWith('@') ? part.slice(1) : part
    const matchedBot = allBots.find((b) => b.name === cleanName)
    if (matchedBot && cleanName) {
      return (
        <span
          key={i}
          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md font-bold text-blue-900 bg-white/95 dark:bg-slate-900/90 dark:text-blue-300 text-[11px] shadow-2xs mx-0.5 align-baseline"
        >
          <span>{matchedBot.avatar || '🤖'}</span>
          <span>{part.startsWith('@') ? part : `@${matchedBot.name}`}</span>
        </span>
      )
    }
    return <span key={i}>{part}</span>
  })
}

interface AgentMessageRowProps {
  msg: ChatMessage
  bots: BotSummary[]
  activeBotId: string
  activeRun?: ActiveRunSummary
  modelName?: string
  isLastAssistantMessage: boolean
  isBotBusy: boolean
  isStopping: boolean
  isClearingHistory: boolean
  isResolvingApproval: string | null
  submittingQuestionId: string | null
  copiedCodeId: string | null
  followupReplies: ChatMessage[]
  copyToClipboard: (text: string, id: string) => Promise<void>
  getAttachmentIcon: (category?: string, type?: string) => ReactNode
  setPreviewImage: (image: { url: string; name: string }) => void
  handleEditUserMessage: (message: ChatMessage) => void
  handleRegenerate: (messageId: string) => void
  handleExportAllFiles: () => void
  onOpenExtensions: (connectionId: string) => void
  handleApprovalDecision: (approvalId: string, decision: 'approve' | 'reject') => void
  handleQuestionResponse: (
    question: AgentQuestionData,
    action: 'answer' | 'skip',
    body?: { answers: AgentQuestionAnswer[] },
  ) => Promise<boolean>
  handleSendMessage: (text: string, followup: AgentQuestionFollowup) => Promise<boolean>
}

const AgentMessageRow = React.memo<AgentMessageRowProps>(({
  msg,
  bots,
  activeBotId,
  activeRun,
  modelName,
  isLastAssistantMessage,
  isBotBusy,
  isStopping,
  isClearingHistory,
  isResolvingApproval,
  submittingQuestionId,
  copiedCodeId,
  followupReplies,
  copyToClipboard,
  getAttachmentIcon,
  setPreviewImage,
  handleEditUserMessage,
  handleRegenerate,
  handleExportAllFiles,
  onOpenExtensions,
  handleApprovalDecision,
  handleQuestionResponse,
  handleSendMessage,
}) => {
  if (msg.role === 'system') {
    const reason = (msg.metadata as Record<string, unknown> | undefined)?.reason
    const label = msg.content || (reason === 'idle_timeout' ? '距离上次对话已超时，已自动开启新话题' : '已开启新话题')
    return (
      <div
        data-chat-message
        data-topic-boundary="true"
        role="separator"
        aria-label={label}
        className="w-full max-w-4xl mx-auto px-2 sm:px-4 my-2 flex items-center gap-3 text-[11px] text-slate-400 dark:text-slate-500 select-none"
      >
        <div className="flex-1 h-px bg-slate-200 dark:bg-slate-800" />
        <span className="px-3 py-1 rounded-full bg-slate-100/90 dark:bg-slate-900 border border-slate-200/80 dark:border-slate-800 text-slate-500 dark:text-slate-400 font-medium">
          {label} · 已隔离上文与沙箱变量
        </span>
        <div className="flex-1 h-px bg-slate-200 dark:bg-slate-800" />
      </div>
    )
  }

  if (msg.role === 'user') {
    return (
      /* 用户消息：无头像、无名字，纯粹极简右侧气泡，移动划过时才展示操作 */
      <div
        data-chat-message
        className="flex flex-col items-end w-full max-w-4xl mx-auto px-2 sm:px-4 group"
      >
        <div className="max-w-2xl p-3.5 rounded-2xl bg-blue-600 text-white text-xs leading-relaxed shadow-sm text-left select-text whitespace-pre-wrap">
          {/* 消息附带的文档/图片展示 */}
          {msg.attachments && msg.attachments.length > 0 && (
            <div className="mb-2 space-y-1.5 not-prose">
              {msg.attachments.map((att, attIdx) => (
                <div
                  key={att.id || attIdx}
                  className="flex items-center gap-2.5 p-2 rounded-xl bg-blue-700/70 border border-blue-400/40 text-white"
                >
                  {att.data_url || (att.category === 'image' && att.url) ? (
                    <AuthenticatedImage
                      src={att.data_url || att.url}
                      alt={att.name}
                      onClick={() => setPreviewImage({ url: att.url || att.data_url || '', name: att.name })}
                      className="w-10 h-10 object-cover rounded-lg border border-white/20 shrink-0 bg-black/10 cursor-zoom-in hover:opacity-85 hover:border-white/50 transition-all"
                      title="点击查看原图"
                    />
                  ) : (
                    <div className="w-8 h-8 rounded-lg bg-white/15 flex items-center justify-center shrink-0">
                      {getAttachmentIcon(att.category, att.type)}
                    </div>
                  )}
                  <div className="flex-1 min-w-0">
                    <div className="text-xs font-semibold truncate" title={att.name}>
                      {att.name}
                    </div>
                    <div className="text-[10px] text-blue-200 truncate">
                      {att.type?.toUpperCase()} · {att.size_formatted || `${Math.round(att.size / 1024)} KB`}
                    </div>
                  </div>
                  {att.url && (
                    <button
                      type="button"
                      onClick={() => {
                        void downloadWithAuth(att.url!, att.name)
                      }}
                      className="p-1 rounded-lg hover:bg-white/20 text-white/80 hover:text-white transition-colors cursor-pointer"
                      title="查看或下载文件"
                    >
                      <Download className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
          {msg.metadata?.command && (
            <div className="mb-2 text-[11px] text-blue-100" title={msg.metadata.command.version}>
              {msg.metadata.command.kind === 'skill' ? '技能包' : 'MCP 提示'} · {msg.metadata.command.name} · 版本 {msg.metadata.command.version.slice(0, 8)}
            </div>
          )}
          {renderUserContentWithMentions(msg.content, bots)}
        </div>

        {/* ChatGPT 风格 Hover/Focus 悬浮操作栏：默认隐藏不占界面，鼠标划过或键盘聚焦时平滑淡入 */}
        <div className="flex items-center gap-1.5 mt-1 mr-1 text-[11px] text-slate-400 opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-within:opacity-100 transition-opacity duration-150 select-none">
          {msg.timestamp && (
            <span className="text-[10px] text-slate-400/70 mr-1 font-mono">
              {new Date(msg.timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
            </span>
          )}
          <button
            type="button"
            onClick={() => copyToClipboard(msg.content, `${msg.id}-user-copy`)}
            className="p-1 rounded-md hover:bg-slate-200/60 dark:hover:bg-slate-800 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 transition-colors cursor-pointer"
            title="复制消息内容"
          >
            {copiedCodeId === `${msg.id}-user-copy` ? (
              <Check className="h-3.5 w-3.5 text-emerald-500" />
            ) : (
              <Copy className="h-3.5 w-3.5" />
            )}
          </button>
          <button
            type="button"
            onClick={() => handleEditUserMessage(msg)}
            className="p-1 rounded-md hover:bg-slate-200/60 dark:hover:bg-slate-800 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 transition-colors cursor-pointer"
            title="编辑并重新发送"
          >
            <Edit3 className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
    )
  }

  const run = buildAgentRunFromMessage({
    thought: msg.thought,
    codeBlocks: msg.codeBlocks,
    executionLogs: msg.executionLogs,
    toolCalls: msg.toolCalls,
    metadata: msg.metadata,
    orchestrations: msg.orchestrations || msg.metadata?.orchestrations,
    isStreaming: msg.isStreaming,
    streamStatus: msg.streamStatus,
    currentStep: msg.currentStep,
    elapsedSeconds: msg.elapsedSeconds,
  })

  const hasExecutionRun = Boolean(
    run.planning ||
      run.steps.length > 0 ||
      run.verification ||
      (run.orchestrations && run.orchestrations.length > 0) ||
      (msg.thought && msg.thought.trim())
  )

  return (
    /* 智能体消息：无头像、无名字，全宽优雅自适应阅读流 */
    <div
      data-chat-message
      className="w-full max-w-4xl mx-auto px-2 sm:px-4 space-y-2 text-left min-w-0 group"
    >
      {/* 会话内嵌执行轨迹 (第一级概览 + 第二级步骤 + 第三级技术按需展开) */}
      {hasExecutionRun && (
        <AgentExecutionRun
          run={run}
          isStreaming={Boolean(msg.isStreaming && msg.streamStatus !== 'answering')}
          currentStreamingStep={msg.currentStep || 1}
          streamingStage={msg.streamStatus === 'thinking' ? 'thinking' : 'executing'}
          onCopyText={copyToClipboard}
          copiedId={copiedCodeId}
        />
      )}

      {msg.isStreaming && activeBotId && activeRun?.status === 'running' && (
        <McpActivityInbox key={activeRun.run_id} botId={activeBotId} runId={activeRun.run_id} />
      )}

      {/* 人机协同高危操作安全门禁卡片 (Consent Gate) */}
      {msg.pendingApproval && (
        <ConsentGateCard
          approval={msg.pendingApproval}
          onOpenExtensions={onOpenExtensions}
          onDecide={(decision) => handleApprovalDecision(msg.pendingApproval!.approval_id, decision)}
          isResolving={isStopping || isClearingHistory || isResolvingApproval === msg.pendingApproval.approval_id}
        />
      )}

      {applyQuestionFollowups(
        msg.questionCards ?? interactionsFromMetadata(msg.metadata),
        msg.metadata?.persisted_message_id || msg.id,
        followupReplies,
      ).map((question) => (
        <AgentQuestionCard
          key={question.question_id}
          question={question}
          onSubmit={(answers) => void handleQuestionResponse(question, 'answer', { answers })}
          onSkip={() => void handleQuestionResponse(question, 'skip')}
          onAnswerLater={(answers) => handleSendMessage(lateAnswerMessage(question.questions, answers), {
            message_id: msg.metadata?.persisted_message_id || msg.id, question_id: question.question_id, answers,
          })}
          canAnswerLater={!isBotBusy && !isClearingHistory && isLastAssistantMessage}
          isSubmitting={isStopping || isClearingHistory || submittingQuestionId === question.question_id}
        />
      ))}

      {/* 最终业务回复正文 */}
      {(msg.content || msg.streamStatus === 'answering') && (
        <div className="min-w-0 max-w-full">
          <div className="p-4 rounded-2xl bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 text-xs leading-relaxed text-slate-800 dark:text-slate-100 shadow-xs relative min-w-0 max-w-full">
            {msg.content ? (
              <div className="relative">
                <MarkdownView content={msg.content} isStreaming={Boolean(msg.isStreaming)} />
                {msg.isStreaming && msg.streamStatus === 'answering' && (
                  <span className="inline-block w-2 h-4 bg-blue-500 dark:bg-blue-400 animate-pulse ml-1 align-middle rounded-xs" />
                )}
              </div>
            ) : (
              <div className="flex items-center gap-2 text-slate-400 text-xs py-1">
                <Sparkles className="h-3.5 w-3.5 animate-spin text-blue-500" />
                <span>正在流式组织最终专业回复...</span>
              </div>
            )}

            {/* 产出物与生成文件一键下载中心 (Artifacts & Output Files Hub) */}
            {msg.attachments && msg.attachments.length > 0 && (
              <div className="mt-3.5 pt-3 border-t border-slate-100 dark:border-slate-800/80 not-prose">
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center gap-1.5 text-[11px] font-semibold text-slate-700 dark:text-slate-300">
                    <FolderArchive className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400" />
                    <span>本次生成产出物 ({msg.attachments.length})</span>
                  </div>
                  {msg.attachments.length > 1 && (
                    <button
                      type="button"
                      onClick={handleExportAllFiles}
                      className="text-[10px] text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-1 cursor-pointer"
                      title="打包下载全部生成文件为 ZIP"
                    >
                      <Archive className="h-3 w-3" />
                      <span>打包下载全部 (.zip)</span>
                    </button>
                  )}
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  {msg.attachments.map((att, attIdx) => {
                    const dlUrl = att.url
                      ? att.url.includes('?')
                        ? `${att.url}&download=true`
                        : `${att.url}?download=true`
                      : ''
                    return (
                      <div
                        key={att.id || attIdx}
                        className="flex items-center justify-between gap-2.5 p-2.5 rounded-xl bg-slate-50/90 dark:bg-slate-950/70 border border-slate-200 dark:border-slate-800 hover:border-blue-300 dark:hover:border-blue-700 transition-all group/att shadow-2xs"
                      >
                        <div className="flex items-center gap-2.5 min-w-0 flex-1">
                          <div className="w-8 h-8 rounded-lg bg-blue-100/70 dark:bg-blue-950/80 border border-blue-200 dark:border-blue-800 flex items-center justify-center shrink-0">
                            {getAttachmentIcon(att.category, att.type)}
                          </div>
                          <div className="min-w-0 flex-1">
                            <div className="text-xs font-semibold text-slate-800 dark:text-slate-200 truncate" title={att.name}>
                              {att.name}
                            </div>
                            <div className="text-[10px] text-slate-400 flex items-center gap-1.5 mt-0.5 font-mono">
                              <span>{att.type?.toUpperCase()}</span>
                              <span>·</span>
                              <span>{att.size_formatted || `${Math.round(att.size / 1024)} KB`}</span>
                            </div>
                          </div>
                        </div>
                        <div className="flex items-center gap-1 shrink-0">
                          {att.category === 'image' && (
                            <button
                              type="button"
                              onClick={() => setPreviewImage({ url: att.url || att.data_url || '', name: att.name })}
                              className="p-1.5 rounded-lg hover:bg-slate-200 dark:hover:bg-slate-800 text-slate-500 hover:text-blue-600 transition-colors cursor-pointer"
                              title="预览原图"
                            >
                              <Eye className="h-3.5 w-3.5" />
                            </button>
                          )}
                          {dlUrl && (
                            <button
                              type="button"
                              onClick={() => {
                                void downloadWithAuth(dlUrl, att.name)
                              }}
                              className="flex items-center gap-1 px-2.5 py-1 rounded-lg bg-blue-600 hover:bg-blue-500 text-white text-[11px] font-medium shadow-xs transition-colors cursor-pointer"
                              title="点击立即下载该文件"
                            >
                              <Download className="h-3 w-3" />
                              <span>下载</span>
                            </button>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            )}
          </div>

          {/* ChatGPT 风格底部操作栏：默认隐藏，鼠标移动到消息或键盘聚焦时才显示，避免UI复杂 */}
          {!msg.isStreaming && msg.content && (
            <div className="flex items-center justify-between text-[11px] text-slate-400 select-none mt-1.5 px-1 opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-within:opacity-100 transition-opacity duration-150">
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => copyToClipboard(msg.content, `${msg.id}-answer`)}
                  className="p-1 rounded-md hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 transition-colors cursor-pointer"
                  title="复制回答"
                >
                  {copiedCodeId === `${msg.id}-answer` ? (
                    <span className="flex items-center gap-1 text-emerald-600 font-medium text-[10px]">
                      <Check className="h-3.5 w-3.5 text-emerald-500" />
                      <span>已复制</span>
                    </span>
                  ) : (
                    <Copy className="h-3.5 w-3.5" />
                  )}
                </button>

                {isLastAssistantMessage && <button
                  type="button"
                  onClick={() => handleRegenerate(msg.id)}
                  disabled={isBotBusy || isClearingHistory}
                  className="p-1 rounded-md hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 transition-colors cursor-pointer"
                  title="重新生成回答"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                </button>}
              </div>

              <div className="font-mono text-[10px] text-slate-400 flex items-center gap-1.5 flex-wrap">
                {msg.metadata?.metrics ? (
                  <>
                    <span className="px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400">
                      ⏱️ {msg.metadata.metrics.elapsed_seconds}s
                    </span>
                    <span
                      className="px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 cursor-help"
                      title={`输入 Token: ${msg.metadata.metrics.input_tokens} · 输出 Token: ${msg.metadata.metrics.output_tokens}`}
                    >
                      🔢 {msg.metadata.metrics.total_tokens} tokens
                    </span>
                    {(msg.metadata.metrics.context_usage?.context_window ?? 0) > 0 && (() => {
                      const usage = msg.metadata.metrics.context_usage!
                      const pct = Math.min(100, Math.round((usage.ratio || 0) * 100))
                      const tone = pct >= 85
                        ? 'bg-rose-50 dark:bg-rose-950/60 text-rose-600 dark:text-rose-400'
                        : pct >= 70
                          ? 'bg-amber-50 dark:bg-amber-950/60 text-amber-600 dark:text-amber-400'
                          : 'bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400'
                      return (
                        <span
                          className={`px-1.5 py-0.5 rounded cursor-help ${tone}`}
                          title={`当前上下文占用: ${usage.prompt_tokens} / ${usage.context_window} tokens（达到 70% 自动后台压缩）`}
                        >
                          🧠 {pct}%
                        </span>
                      )
                    })()}
                    {msg.metadata.metrics.code_executions > 0 && (
                      <span className="px-1.5 py-0.5 rounded bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400">
                        💻 {msg.metadata.metrics.code_executions}次执行
                      </span>
                    )}
                    <span className="text-slate-400">{msg.metadata.metrics.model || modelName}</span>
                  </>
                ) : (
                  <>
                    <span>{modelName || DEFAULT_MODEL_NAME}</span>
                    {msg.elapsedSeconds ? <span>· 耗时 {msg.elapsedSeconds}s</span> : null}
                  </>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
})

const EMPTY_FOLLOWUP_REPLIES: ChatMessage[] = []

export function AgentChatMessages({
  messages, bots, activeBotId, activeRun, modelName, lastAssistantMessageId,
  isBotBusy, isStopping, isClearingHistory, isResolvingApproval, submittingQuestionId,
  copiedCodeId, copyToClipboard, getAttachmentIcon, setPreviewImage, handleEditUserMessage,
  handleRegenerate, handleExportAllFiles, onOpenExtensions, handleApprovalDecision,
  handleQuestionResponse, handleSendMessage,
}: AgentChatMessagesProps) {
  const followupsByMessageId = useMemo(() => {
    const index = new Map<string, ChatMessage[]>()
    for (const message of messages) {
      if (message.role !== 'user') continue
      const followup = (message.metadata as Record<string, unknown> | undefined)?.question_followup as
        | { message_id?: unknown }
        | undefined
      if (followup && typeof followup.message_id === 'string' && followup.message_id) {
        const list = index.get(followup.message_id)
        if (list) {
          list.push(message)
        } else {
          index.set(followup.message_id, [message])
        }
      }
    }
    return index
  }, [messages])

  return (
    <>
      {messages.map((msg) => {
        const targetId = msg.metadata?.persisted_message_id || msg.id
        return (
          <AgentMessageRow
            key={msg.id}
            msg={msg}
            bots={bots}
            activeBotId={activeBotId}
            activeRun={msg.isStreaming ? activeRun : undefined}
            modelName={modelName}
            isLastAssistantMessage={msg.id === lastAssistantMessageId}
            isBotBusy={isBotBusy}
            isStopping={isStopping}
            isClearingHistory={isClearingHistory}
            isResolvingApproval={isResolvingApproval}
            submittingQuestionId={submittingQuestionId}
            copiedCodeId={copiedCodeId}
            followupReplies={followupsByMessageId.get(targetId) ?? EMPTY_FOLLOWUP_REPLIES}
            copyToClipboard={copyToClipboard}
            getAttachmentIcon={getAttachmentIcon}
            setPreviewImage={setPreviewImage}
            handleEditUserMessage={handleEditUserMessage}
            handleRegenerate={handleRegenerate}
            handleExportAllFiles={handleExportAllFiles}
            onOpenExtensions={onOpenExtensions}
            handleApprovalDecision={handleApprovalDecision}
            handleQuestionResponse={handleQuestionResponse}
            handleSendMessage={handleSendMessage}
          />
        )
      })}
    </>
  )
}
