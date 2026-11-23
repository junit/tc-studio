import React, { useEffect, useMemo, useRef, useState } from 'react'
import { CheckCircle2, Clock, Loader2, MessageCircleQuestion, MessageSquareReply, SkipForward, XCircle } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  activeQuestionIndex,
  answerSummary,
  buildAnswerPayload,
  canSubmitAnswers,
  emptyDrafts,
  formatRemaining,
  optionForShortcut,
  questionHeading,
  QUESTION_STATUS_LABELS,
  remainingSeconds,
  setOtherText,
  toggleOption,
} from '@/lib/agent-questions'
import type { AgentQuestionAnswer, AgentQuestionData, QuestionDrafts } from '@/lib/agent-questions'

interface AgentQuestionCardProps {
  question: AgentQuestionData
  onSubmit?: (answers: AgentQuestionAnswer[]) => void
  onSkip?: () => void
  /** The parent submits answers with their original message/question references. */
  onAnswerLater?: (answers: AgentQuestionAnswer[]) => Promise<boolean>
  canAnswerLater?: boolean
  isSubmitting?: boolean
}

const RESOLVED_TONE: Record<string, string> = {
  answered: 'border-emerald-300 dark:border-emerald-800 bg-emerald-50/60 dark:bg-emerald-950/30',
  answered_late: 'border-emerald-300 dark:border-emerald-800 bg-emerald-50/60 dark:bg-emerald-950/30',
  replied: 'border-emerald-300 dark:border-emerald-800 bg-emerald-50/60 dark:bg-emerald-950/30',
}

export const AgentQuestionCard: React.FC<AgentQuestionCardProps> = ({
  question,
  onSubmit,
  onSkip,
  onAnswerLater,
  canAnswerLater = false,
  isSubmitting = false,
}) => {
  const [drafts, setDrafts] = useState<QuestionDrafts>(() => emptyDrafts(question.questions))
  const [lateMode, setLateMode] = useState(false)
  const [sendingLate, setSendingLate] = useState(false)
  const [now, setNow] = useState(() => Date.now())
  const cardRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    setDrafts(emptyDrafts(question.questions))
    setLateMode(false)
  }, [question.question_id])

  const isPending = question.status === 'pending'
  useEffect(() => {
    if (!isPending || typeof question.deadline !== 'number') return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [isPending, question.deadline])

  const remaining = isPending ? remainingSeconds(question.deadline, now) : null
  const expiredLocally = remaining === 0
  const interactive = (isPending && !expiredLocally && Boolean(onSubmit))
    || (lateMode && question.status === 'timeout' && canAnswerLater && Boolean(onAnswerLater))
  const busy = isSubmitting || sendingLate
  const submittable = canSubmitAnswers(drafts, question.questions)
  const activeIndex = useMemo(() => activeQuestionIndex(drafts, question.questions), [drafts, question.questions])

  const submit = async () => {
    if (!interactive || !submittable || busy) return
    const answers = buildAnswerPayload(drafts, question.questions)
    if (lateMode) {
      setSendingLate(true)
      try {
        if (await onAnswerLater?.(answers)) setLateMode(false)
      } finally {
        setSendingLate(false)
      }
      return
    }
    onSubmit?.(answers)
  }

  const handleKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (!interactive || busy || event.nativeEvent.isComposing) return
    const inTextField = event.target instanceof HTMLInputElement || event.target instanceof HTMLTextAreaElement
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault()
      if (submittable) {
        submit()
        return
      }
      const pendingId = question.questions[activeIndex]?.id
      if (pendingId) {
        cardRef.current
          ?.querySelector<HTMLElement>(`[data-question-id="${CSS.escape(pendingId)}"] button, [data-question-id="${CSS.escape(pendingId)}"] input`)
          ?.focus()
      }
      return
    }
    if (inTextField || event.metaKey || event.ctrlKey || event.altKey) return
    const target = question.questions[activeIndex]
    const label = target ? optionForShortcut(target, event.key) : null
    if (target && label) {
      event.preventDefault()
      setDrafts((prev) => ({ ...prev, [target.id]: toggleOption(prev[target.id], target, label) }))
    }
  }

  const statusLabel = lateMode && question.status === 'timeout' ? '补充回答' : QUESTION_STATUS_LABELS[question.status]
  const tone = interactive
    ? 'border-blue-300 dark:border-blue-800 bg-blue-50/50 dark:bg-blue-950/20 shadow-md'
    : RESOLVED_TONE[question.status] || 'border-slate-300 dark:border-slate-700 bg-slate-50 dark:bg-slate-900'

  return (
    <div
      ref={cardRef}
      className={`w-full my-2.5 p-3.5 rounded-2xl border text-xs space-y-3 ${tone}`}
      onKeyDown={handleKeyDown}
      tabIndex={interactive ? 0 : undefined}
      role="group"
      aria-label="智能体提问"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 font-semibold text-slate-800 dark:text-slate-100">
          {question.status === 'answered' || question.status === 'answered_late' || question.status === 'replied'
            ? <CheckCircle2 className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
            : question.status === 'timeout'
              ? <Clock className="h-4 w-4 text-slate-500" />
              : question.status === 'cancelled' || question.status === 'closed'
                ? <XCircle className="h-4 w-4 text-slate-500" />
                : <MessageCircleQuestion className="h-4 w-4 text-blue-600 dark:text-blue-400" />}
          <span>{interactive && !lateMode ? '智能体需要你的选择' : '智能体的提问'}</span>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          {remaining !== null && remaining > 0 && (
            <span className="text-[10px] text-slate-500 dark:text-slate-400 tabular-nums" aria-live="off">
              剩余 {formatRemaining(remaining)}
            </span>
          )}
          <Badge variant="outline" className="text-[10px]">
            {expiredLocally ? '等待超时处理' : statusLabel}
          </Badge>
        </div>
      </div>

      <div className="space-y-3">
        {question.questions.map((item, index) => {
          const draft = drafts[item.id]
          const groupId = `${question.question_id}-${item.id}`
          const summary = answerSummary(item, question.answers)
          return (
            <div key={item.id} data-question-id={item.id} className="space-y-1.5">
              <div id={groupId} className="flex items-start gap-1.5 text-slate-800 dark:text-slate-100">
                {item.header && (
                  <Badge className="bg-blue-100 text-blue-800 dark:bg-blue-900/70 dark:text-blue-100 border-blue-200 dark:border-blue-800 text-[10px] shrink-0">
                    {item.header}
                  </Badge>
                )}
                <span className="font-medium leading-relaxed">
                  {question.questions.length > 1 ? `${index + 1}. ` : ''}{questionHeading(item)}
                  {item.multi_select && <span className="ml-1 text-[10px] text-slate-500">（可多选）</span>}
                </span>
              </div>

              {interactive ? (
                <div role={item.multi_select ? 'group' : 'radiogroup'} aria-labelledby={groupId} className="space-y-1.5">
                  {item.options.map((option, optionIndex) => {
                    const checked = Boolean(draft?.selected.includes(option.label))
                    return (
                      <button
                        key={option.label}
                        type="button"
                        role={item.multi_select ? 'checkbox' : 'radio'}
                        aria-checked={checked}
                        disabled={busy}
                        onClick={() => setDrafts((prev) => ({ ...prev, [item.id]: toggleOption(prev[item.id], item, option.label) }))}
                        className={`w-full text-left px-3 py-2 rounded-xl border transition-colors cursor-pointer flex items-start gap-2 ${
                          checked
                            ? 'border-blue-500 bg-white dark:bg-slate-900 ring-2 ring-blue-500/20'
                            : 'border-slate-200 dark:border-slate-800 bg-white/80 dark:bg-slate-950/60 hover:border-blue-300 dark:hover:border-blue-700'
                        }`}
                      >
                        <span className={`mt-0.5 h-4 w-4 shrink-0 flex items-center justify-center text-[10px] font-semibold border ${
                          item.multi_select ? 'rounded' : 'rounded-full'
                        } ${checked ? 'bg-blue-600 border-blue-600 text-white' : 'border-slate-300 dark:border-slate-600 text-slate-500'}`}>
                          {index === activeIndex && optionIndex < 9 ? optionIndex + 1 : checked ? '✓' : ''}
                        </span>
                        <span className="min-w-0 flex-1">
                          <span className="flex items-center gap-1.5 text-slate-800 dark:text-slate-100">
                            <span className="break-words">{option.label}</span>
                            {option.recommended && (
                              <Badge className="bg-amber-100 text-amber-800 dark:bg-amber-900/60 dark:text-amber-100 border-amber-200 dark:border-amber-800 text-[10px]">
                                推荐
                              </Badge>
                            )}
                          </span>
                          {option.description && (
                            <span className="block text-[11px] text-slate-500 dark:text-slate-400 leading-snug mt-0.5">{option.description}</span>
                          )}
                        </span>
                      </button>
                    )
                  })}
                  {item.allow_other !== false && (
                    <div className={`px-3 py-2 rounded-xl border ${
                      draft?.otherActive
                        ? 'border-blue-500 bg-white dark:bg-slate-900'
                        : 'border-dashed border-slate-300 dark:border-slate-700 focus-within:border-blue-300 dark:focus-within:border-blue-700'
                    }`}>
                      {/* Typing, not focus, switches to the custom answer: tabbing
                          through the card must not clear an already chosen option. */}
                      <input
                        type="text"
                        value={draft?.other || ''}
                        maxLength={500}
                        disabled={busy}
                        onChange={(event) => {
                          const value = event.target.value
                          setDrafts((prev) => ({ ...prev, [item.id]: setOtherText(prev[item.id], item, value) }))
                        }}
                        placeholder="其他（自己填写）"
                        aria-label={`${item.question} 的其他回答`}
                        className="w-full bg-transparent border-0 focus:outline-hidden text-xs text-slate-800 dark:text-slate-100 placeholder-slate-400"
                      />
                    </div>
                  )}

                </div>
              ) : (
                <div className="pl-1 text-[11px] text-slate-600 dark:text-slate-300">
                  {summary
                    ? <span>→ {summary}</span>
                    : <span className="text-slate-400">{item.options.map((option) => option.label).join(' / ')}</span>}
                </div>
              )}
            </div>
          )
        })}
      </div>

      {!interactive && question.status === 'replied' && question.text && (
        <div className="flex items-start gap-1.5 text-[11px] text-slate-700 dark:text-slate-200">
          <MessageSquareReply className="h-3.5 w-3.5 mt-0.5 shrink-0" />
          <span className="break-words whitespace-pre-wrap">你直接回复：{question.text}</span>
        </div>
      )}
      {!interactive && question.status === 'skipped' && (
        <p className="text-[11px] text-slate-500">你跳过了提问，相关事项仍待确认；后续方案中的假设不代表你的决定。</p>
      )}
      {!interactive && question.status === 'timeout' && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-[11px] text-slate-500">等待已超时，问题仍未确认；此前方案仅供参考，可补答后继续访谈。</p>
          {canAnswerLater && onAnswerLater && (
            <Button size="sm" variant="outline" className="h-7 text-xs" onClick={() => setLateMode(true)}>
              补答并继续访谈
            </Button>
          )}
        </div>
      )}
      {!interactive && question.status === 'answered_late' && (
        <p className="text-[11px] text-slate-500">原运行已超时，补答已提交到后续运行；此前相关假设需依据本次回答重新评估。</p>
      )}
      {!interactive && question.status === 'cancelled' && (
        <p className="text-[11px] text-slate-500">任务已停止，提问已取消。</p>
      )}
      {!interactive && question.status === 'closed' && (
        <p className="text-[11px] text-slate-500">提问已结束。</p>
      )}

      {interactive && (
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pt-0.5">
          <span className="text-[10px] text-slate-500 dark:text-slate-400 leading-tight">
            {lateMode
              ? '关联原问题开启新一轮，修正假设并继续访谈'
              : '数字键选择 · Enter 提交 · 也可以直接在下方输入框回复'}
          </span>
          <div className="flex items-center gap-2 justify-end shrink-0">
            {lateMode ? (
              <Button size="sm" variant="outline" className="h-8 text-xs" disabled={busy} onClick={() => setLateMode(false)}>
                取消
              </Button>
            ) : (
              <Button size="sm" variant="outline" className="h-8 text-xs" disabled={isSubmitting} onClick={() => onSkip?.()}>
                <SkipForward className="h-3.5 w-3.5 mr-1" />
                跳过
              </Button>
            )}
            <Button size="sm" className="h-8 text-xs" disabled={!submittable || busy} onClick={() => void submit()}>
              {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin mr-1" /> : <CheckCircle2 className="h-3.5 w-3.5 mr-1" />}
              {lateMode ? '发送回答' : '提交'}
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}
