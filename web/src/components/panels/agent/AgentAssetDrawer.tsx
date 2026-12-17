import type { ComponentProps } from 'react'
import { AnimatePresence, motion } from 'framer-motion'
import { BookOpen, Brain, FileText, FolderArchive, Settings, Shield, X, Zap } from 'lucide-react'
import { AgentFilesTab } from './drawer/AgentFilesTab'
import { AgentGuidelinesTab } from './drawer/AgentGuidelinesTab'
import { AgentKnowledgeTab } from './drawer/AgentKnowledgeTab'
import { AgentMemoryTab } from './drawer/AgentMemoryTab'
import { AgentPromptTab } from './drawer/AgentPromptTab'
import { AgentSkillsTab } from './drawer/AgentSkillsTab'
import type { BotSummary } from './drawer/types'

export type AgentAssetTab = 'prompt' | 'guidelines' | 'skills' | 'memory' | 'files' | 'knowledge'

interface AgentAssetDrawerProps {
  isDrawerOpen: boolean
  onClose: () => void
  windowWidth: number
  activeTab: AgentAssetTab
  onSelectTab: (tab: AgentAssetTab) => void
  activeBotId: string
  activeBot: (Pick<BotSummary, 'learned_guidelines' | 'script_skills' | 'memories' | 'files_count'> & {
    visibility?: 'private' | 'public'
    owner_id?: string | null
    permissions?: { can_edit_definition?: boolean }
  }) | null
  isAdminUser: boolean
  currentIdentity: { subject: string; authMode: string }
  ownershipSubject: string
  setOwnershipSubject: (subject: string) => void
  handleTransferOwnership: () => void
  prompt: ComponentProps<typeof AgentPromptTab>
  skills: ComponentProps<typeof AgentSkillsTab>
  files: ComponentProps<typeof AgentFilesTab>
  knowledge: ComponentProps<typeof AgentKnowledgeTab>
  onBatchDeleteGuidelines?: (ids: string[]) => Promise<boolean> | void
  onBatchDeleteMemories?: (keys: string[]) => Promise<boolean> | void
}

export function AgentAssetDrawer({
  isDrawerOpen, onClose, windowWidth, activeTab, onSelectTab, activeBotId, activeBot,
  isAdminUser, currentIdentity, ownershipSubject, setOwnershipSubject, handleTransferOwnership,
  prompt, skills, files, knowledge, onBatchDeleteGuidelines, onBatchDeleteMemories,
}: AgentAssetDrawerProps) {
  const isCompact = windowWidth < 1440

  return (
    <AnimatePresence>
      {isDrawerOpen && (
        <>
          {/* 紧凑/移动端屏幕下的背景遮罩 (点击自动关闭，防止挤压会话窗口) */}
          {isCompact && (
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: 0.15 }}
              onClick={() => onClose()}
              className="fixed inset-0 bg-slate-900/50 backdrop-blur-xs z-40"
            />
          )}
          <motion.aside
            initial={isCompact ? { x: '100%' } : { width: 0, opacity: 0 }}
            animate={isCompact ? { x: 0 } : { width: Math.min(640, windowWidth * 0.4), opacity: 1 }}
            exit={isCompact ? { x: '100%' } : { width: 0, opacity: 0 }}
            transition={isCompact ? { type: 'spring', damping: 25, stiffness: 250 } : { duration: 0.2 }}
            className={`${
              isCompact
                ? 'fixed inset-y-0 right-0 z-50 w-full sm:w-[580px] lg:w-[680px] max-w-[95vw] shadow-2xl'
                : 'relative z-20 shrink-0 shadow-xl'
            } border-l border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 flex flex-col h-full overflow-hidden`}
          >
            {/* 抽屉头部 */}
            <div className="p-3.5 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between bg-slate-50/50 dark:bg-slate-950/50">
              <div className="flex items-center gap-2">
                <div className="w-6 h-6 rounded-lg bg-blue-500/10 flex items-center justify-center text-blue-600 dark:text-blue-400">
                  <Settings className="h-3.5 w-3.5" />
                </div>
                <div>
                  <div className="text-xs font-bold text-slate-800 dark:text-slate-100 flex items-center gap-1.5">
                    <span>智能体设置</span>
                  </div>
                  <div className="text-[10px] text-slate-400">
                    人设设定 · 准则与技能 · 记忆与知识库挂载
                  </div>
                </div>
              </div>
              <button
                onClick={() => onClose()}
                className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-1 rounded-md cursor-pointer text-base leading-none"
                title="关闭设置"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            {activeBot?.visibility === 'public' && (
              <p className="px-3 pt-3 text-xs text-slate-500 dark:text-slate-400">
                共享助手人设；对话、偏好记忆、技能、文件与知识库仅属于当前用户。共享准则由对应范围的管理员显式维护。
              </p>
            )}

            {isAdminUser && activeBot && activeBot.visibility !== 'public' && (
              <div className="mx-3 mt-3 rounded-lg border border-amber-200 bg-amber-50 p-2.5 dark:border-amber-800 dark:bg-amber-950/30">
                <div className="mb-1 text-[11px] font-semibold text-amber-800 dark:text-amber-300">
                  {activeBot.owner_id ? '智能体所有权重新转移' : '历史智能体所有权迁移'}
                </div>
                {activeBot.owner_id && (
                  <div className="mb-1.5 text-[11px] text-amber-700 dark:text-amber-400">
                    当前所有者：<span className="font-mono">{activeBot.owner_id}</span>
                  </div>
                )}
                <div className="mb-1.5 text-[11px] text-amber-700 dark:text-amber-400">
                  当前身份：<span className="font-mono">{currentIdentity.subject || '加载中'}</span>
                  {currentIdentity.authMode === 'local' && '。本地模式填 local；所有浏览器共享此开发身份。'}
                </div>
                <div className="flex gap-1.5">
                  <input
                    value={ownershipSubject}
                    onChange={(event) => setOwnershipSubject(event.target.value)}
                    placeholder="输入目标用户 subject"
                    className="min-w-0 flex-1 rounded-md border border-amber-200 bg-white px-2 py-1 text-[11px] dark:border-amber-700 dark:bg-slate-900"
                  />
                  <button
                    type="button"
                    onClick={() => setOwnershipSubject(currentIdentity.subject)}
                    disabled={!currentIdentity.subject}
                    className="shrink-0 rounded-md border border-amber-200 px-2 py-1 text-[11px] disabled:opacity-50 dark:border-amber-700"
                  >
                    使用当前身份
                  </button>
                  <button
                    type="button"
                    onClick={handleTransferOwnership}
                    disabled={!ownershipSubject.trim()}
                    className="rounded-md bg-amber-600 px-2 py-1 text-[11px] font-semibold text-white disabled:opacity-50"
                  >
                    {activeBot.owner_id ? '重新转移' : '转移'}
                  </button>
                </div>
              </div>
            )}

            {/* Tab 切换栏 (6个 Tab: 人设设定、强化准则、自编技能、长期记忆、文件产出、企业知识库) */}
            <div className="flex items-center gap-1 border-b border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-950 p-1 text-xs overflow-x-auto scrollbar-none">
              <button
                onClick={() => onSelectTab('prompt')}
                className={`flex-1 min-w-[70px] whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                  activeTab === 'prompt'
                    ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                    : 'text-slate-500 hover:text-slate-700'
                }`}
                title="查看与编辑人设、实时组装提示词与智能体档案"
              >
                <FileText className="h-3 w-3 shrink-0" />
                <span>设定</span>
              </button>

              <button
                onClick={() => onSelectTab('guidelines')}
                className={`flex-1 min-w-[76px] whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                  activeTab === 'guidelines'
                    ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                    : 'text-slate-500 hover:text-slate-700'
                }`}
              >
                <Shield className="h-3 w-3 shrink-0" />
                <span>准则 ({activeBot?.learned_guidelines?.length || 0})</span>
              </button>

              <button
                onClick={() => onSelectTab('skills')}
                className={`flex-1 min-w-[76px] whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                  activeTab === 'skills'
                    ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                    : 'text-slate-500 hover:text-slate-700'
                }`}
              >
                <Zap className="h-3 w-3 shrink-0" />
                <span>技能 ({activeBot?.script_skills?.length || 0})</span>
              </button>

              <button
                onClick={() => onSelectTab('memory')}
                className={`flex-1 min-w-[76px] whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                  activeTab === 'memory'
                    ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                    : 'text-slate-500 hover:text-slate-700'
                }`}
              >
                <Brain className="h-3 w-3 shrink-0" />
                <span>记忆 ({activeBot?.memories?.length || 0})</span>
              </button>

              <button
                onClick={() => onSelectTab('files')}
                className={`flex-1 min-w-[76px] whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                  activeTab === 'files'
                    ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                    : 'text-slate-500 hover:text-slate-700'
                }`}
                title="查看与管理该智能体处理过的所有文件与产出物"
              >
                <FolderArchive className="h-3 w-3 shrink-0" />
                <span>文件 ({activeBot?.files_count ?? files.botFiles.length})</span>
              </button>

              <button
                onClick={() => onSelectTab('knowledge')}
                className={`flex-1 min-w-[82px] whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                  activeTab === 'knowledge'
                    ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                    : 'text-slate-500 hover:text-slate-700'
                }`}
                title="挂载业务规范文档与排障手册 (Lightweight RAG)"
              >
                <BookOpen className="h-3 w-3" />
                <span>知识库 ({knowledge.knowledgeDocs.length})</span>
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-3 text-xs space-y-3">
              {activeTab === 'prompt' && <AgentPromptTab key={activeBotId} {...prompt} />}
              {activeTab === 'guidelines' && (
                <AgentGuidelinesTab
                  guidelines={activeBot?.learned_guidelines || []}
                  isPublicBot={activeBot?.visibility === 'public'}
                  canEdit={Boolean(activeBot?.permissions?.can_edit_definition)}
                  onDeleteGuideline={prompt.onDeleteGuideline}
                  onBatchDeleteGuidelines={onBatchDeleteGuidelines}
                />
              )}
              {activeTab === 'skills' && <AgentSkillsTab {...skills} />}
              {activeTab === 'memory' && (
                <AgentMemoryTab
                  memories={activeBot?.memories || []}
                  onDeleteMemory={prompt.onDeleteMemory}
                  onBatchDeleteMemories={onBatchDeleteMemories}
                />
              )}
              {activeTab === 'files' && <AgentFilesTab {...files} />}
              {activeTab === 'knowledge' && <AgentKnowledgeTab {...knowledge} />}
            </div>
          </motion.aside>
        </>
      )}
    </AnimatePresence>
  )
}
