// Pure state helpers for agent questions (the ask_user tool).  Kept free of
// React so they can run under `node --experimental-strip-types --test`.

export interface AgentQuestionOption {
  label: string
  description?: string
  recommended?: boolean
}

export interface AgentQuestionItem {
  id: string
  question: string
  header?: string
  multi_select?: boolean
  allow_other?: boolean
  options: AgentQuestionOption[]
}

/** Hide only a complete repeated numbered option list; retain the original payload. */
export function questionHeading(item: AgentQuestionItem): string {
  const boundary = /[?？]\s*(?=[①-④])/u.exec(item.question)
  if (!boundary) return item.question
  const suffix = item.question.slice(boundary.index + boundary[0].length)
  const entries = [...suffix.matchAll(/[①-④]/gu)]
  const labels = item.options.map(option => /^\s*([①-④])/u.exec(option.label)?.[1])
  if (entries.length < 2 || entries.length !== labels.length || labels.some(label => !label)
    || new Set(labels).size !== labels.length || !/[?？]\s*$/u.test(suffix)
    || entries.some(entry => !labels.includes(entry[0]))) return item.question
  if (new Set(entries.map(entry => entry[0])).size !== entries.length) return item.question
  // A semicolon/newline separates options. Inline numbered background stays intact.
  if (entries.slice(1).some(entry => !/[;；\n]\s*$/u.test(suffix.slice(0, entry.index)))) return item.question
  return item.question.slice(0, boundary.index + 1)
}

export type AgentQuestionStatus =
  | 'pending'
  | 'answered'
  | 'answered_late'
  | 'skipped'
  | 'replied'
  | 'timeout'
  | 'cancelled'
  | 'unavailable'
  | 'closed'

export interface AgentQuestionAnswer {
  question_id: string
  question?: string
  selected: string[]
  other?: string | null
}

export interface AgentQuestionFollowup {
  message_id: string
  question_id: string
  answers: AgentQuestionAnswer[]
}

export interface AgentQuestionData {
  run_id?: string
  question_id: string
  questions: AgentQuestionItem[]
  timeout_seconds?: number
  /** Client epoch milliseconds after which the server stops waiting. */
  deadline?: number
  status: AgentQuestionStatus
  answers?: AgentQuestionAnswer[]
  text?: string | null
}

export interface QuestionDraft {
  selected: string[]
  other: string
  otherActive: boolean
}

export type QuestionDrafts = Record<string, QuestionDraft>

const RESOLVED_STATUSES = new Set<AgentQuestionStatus>([
  'answered', 'skipped', 'replied', 'timeout', 'cancelled', 'unavailable', 'closed',
])

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}

function normalizeItems(raw: unknown): AgentQuestionItem[] {
  if (!Array.isArray(raw)) return []
  return raw.flatMap((entry, index) => {
    const item = asRecord(entry)
    const question = typeof item.question === 'string' ? item.question : ''
    const options = Array.isArray(item.options)
      ? item.options.flatMap((option) => {
          const value = asRecord(option)
          return typeof value.label === 'string'
            ? [{
                label: value.label,
                description: typeof value.description === 'string' ? value.description : '',
                recommended: value.recommended === true,
              }]
            : []
        })
      : []
    if (!question || options.length === 0) return []
    return [{
      id: typeof item.id === 'string' ? item.id : `q${index + 1}`,
      question,
      header: typeof item.header === 'string' ? item.header : '',
      multi_select: item.multi_select === true,
      allow_other: item.allow_other !== false,
      options,
    }]
  })
}

function normalizeAnswers(raw: unknown): AgentQuestionAnswer[] {
  if (!Array.isArray(raw)) return []
  return raw.flatMap((entry) => {
    const item = asRecord(entry)
    if (typeof item.question_id !== 'string') return []
    return [{
      question_id: item.question_id,
      question: typeof item.question === 'string' ? item.question : undefined,
      selected: Array.isArray(item.selected) ? item.selected.filter((v): v is string => typeof v === 'string') : [],
      other: typeof item.other === 'string' && item.other ? item.other : null,
    }]
  })
}

/** Build card state from a `question_required` event or a run snapshot. */
export function receiveQuestion(payload: unknown, now: number = Date.now()): AgentQuestionData | null {
  const data = asRecord(payload)
  if (typeof data.question_id !== 'string') return null
  const questions = normalizeItems(data.questions)
  if (questions.length === 0) return null
  const timeout = typeof data.timeout_seconds === 'number' ? data.timeout_seconds : undefined
  // Prefer the server's remaining budget: a reconnecting client must not
  // restart the countdown from the full timeout.
  const remaining = typeof data.remaining_seconds === 'number' ? data.remaining_seconds : timeout
  return {
    run_id: typeof data.run_id === 'string' ? data.run_id : undefined,
    question_id: data.question_id,
    questions,
    timeout_seconds: timeout,
    deadline: typeof remaining === 'number' ? now + Math.max(0, remaining) * 1000 : undefined,
    status: 'pending',
  }
}

/** Apply a `question_resolved` event or a local successful submission. */
export function applyQuestionResolution(question: AgentQuestionData, payload: unknown): AgentQuestionData {
  const data = asRecord(payload)
  if (typeof data.question_id === 'string' && data.question_id !== question.question_id) return question
  const status = typeof data.status === 'string' && RESOLVED_STATUSES.has(data.status as AgentQuestionStatus)
    ? (data.status as AgentQuestionStatus)
    : 'closed'
  return {
    ...question,
    status,
    answers: status === 'answered' ? normalizeAnswers(data.answers) : question.answers,
    text: status === 'replied' && typeof data.text === 'string' ? data.text : question.text ?? null,
  }
}

/** Insert a new question or replace the card with the same id. */
export function upsertQuestion(list: AgentQuestionData[] | undefined, question: AgentQuestionData): AgentQuestionData[] {
  const current = list || []
  const index = current.findIndex((item) => item.question_id === question.question_id)
  if (index < 0) return [...current, question]
  const next = [...current]
  next[index] = { ...next[index], ...question }
  return next
}

export function resolveQuestionInList(list: AgentQuestionData[] | undefined, payload: unknown): AgentQuestionData[] | undefined {
  if (!list) return list
  return list.map((item) => applyQuestionResolution(item, payload))
}

/** Close cards that are still waiting once the run ends or the server lost them. */
export function closePendingQuestions(
  list: AgentQuestionData[] | undefined,
  status: AgentQuestionStatus = 'closed',
  keepId?: string,
): AgentQuestionData[] | undefined {
  if (!list) return list
  return list.map((item) => (item.status === 'pending' && item.question_id !== keepId ? { ...item, status } : item))
}

export function findPendingQuestion(list: AgentQuestionData[] | undefined): AgentQuestionData | undefined {
  return list?.find((item) => item.status === 'pending')
}

/** Read-only cards for a persisted assistant turn (`metadata.interactions`). */
export function interactionsFromMetadata(metadata: unknown): AgentQuestionData[] {
  const raw = asRecord(metadata).interactions
  if (!Array.isArray(raw)) return []
  return raw.flatMap((entry) => {
    const item = asRecord(entry)
    if (item.kind !== undefined && item.kind !== 'question') return []
    if (typeof item.question_id !== 'string') return []
    const questions = normalizeItems(item.questions)
    if (questions.length === 0) return []
    const status = typeof item.status === 'string' && RESOLVED_STATUSES.has(item.status as AgentQuestionStatus)
      ? (item.status as AgentQuestionStatus)
      : 'closed'
    return [{
      question_id: item.question_id,
      questions,
      status,
      answers: normalizeAnswers(item.answers),
      text: typeof item.text === 'string' ? item.text : null,
    }]
  })
}

/** Overlay accepted late answers without rewriting the original timeout event. */
export function applyQuestionFollowups(
  cards: AgentQuestionData[],
  messageId: string,
  messages: Array<{ role: string; metadata?: unknown }>,
): AgentQuestionData[] {
  return cards.map(card => {
    if (card.status !== 'timeout') return card
    const reply = messages.find(message => {
      const followup = asRecord(asRecord(message.metadata).question_followup)
      return message.role === 'user' && followup.message_id === messageId && followup.question_id === card.question_id
    })
    if (!reply) return card
    const followup = asRecord(asRecord(reply.metadata).question_followup)
    return { ...card, status: 'answered_late', answers: normalizeAnswers(followup.answers) }
  })
}

export function emptyDrafts(questions: AgentQuestionItem[]): QuestionDrafts {
  return Object.fromEntries(questions.map((item) => [item.id, { selected: [], other: '', otherActive: false }]))
}

export function toggleOption(draft: QuestionDraft, question: AgentQuestionItem, label: string): QuestionDraft {
  if (!question.options.some((option) => option.label === label)) return draft
  if (!question.multi_select) {
    // Radio semantics: a fixed choice replaces the custom answer.  Leaving the
    // inactive text visible beside the checked option reads as two answers.
    return { selected: [label], other: '', otherActive: false }
  }
  const selected = draft.selected.includes(label)
    ? draft.selected.filter((value) => value !== label)
    : question.options.map((option) => option.label).filter((value) => value === label || draft.selected.includes(value))
  return { ...draft, selected }
}

export function activateOther(draft: QuestionDraft, question: AgentQuestionItem): QuestionDraft {
  if (question.allow_other === false) return draft
  return { ...draft, otherActive: true, selected: question.multi_select ? draft.selected : [] }
}

export function setOtherText(draft: QuestionDraft, question: AgentQuestionItem, text: string): QuestionDraft {
  if (question.allow_other === false) return draft
  return activateOther({ ...draft, other: text }, question)
}

export function isQuestionAnswered(draft: QuestionDraft | undefined, question: AgentQuestionItem): boolean {
  if (!draft) return false
  return draft.selected.length > 0 || (question.allow_other !== false && draft.otherActive && draft.other.trim().length > 0)
}

export function canSubmitAnswers(drafts: QuestionDrafts, questions: AgentQuestionItem[]): boolean {
  return questions.length > 0 && questions.every((question) => isQuestionAnswered(drafts[question.id], question))
}

export function buildAnswerPayload(drafts: QuestionDrafts, questions: AgentQuestionItem[]): AgentQuestionAnswer[] {
  return questions.map((question) => {
    const draft = drafts[question.id] || { selected: [], other: '', otherActive: false }
    const other = question.allow_other !== false && draft.otherActive ? draft.other.trim() : ''
    return { question_id: question.id, selected: [...draft.selected], other: other || null }
  })
}

/** Number keys 1-4 select an option of the active question. */
export function optionForShortcut(question: AgentQuestionItem, key: string): string | null {
  if (!/^[1-9]$/.test(key)) return null
  return question.options[Number(key) - 1]?.label ?? null
}

/** The question number shortcuts act on: the first one not yet answered. */
export function activeQuestionIndex(drafts: QuestionDrafts, questions: AgentQuestionItem[]): number {
  const index = questions.findIndex((question) => !isQuestionAnswered(drafts[question.id], question))
  return index < 0 ? Math.max(0, questions.length - 1) : index
}

export function remainingSeconds(deadline: number | undefined, now: number = Date.now()): number | null {
  if (typeof deadline !== 'number') return null
  return Math.max(0, Math.ceil((deadline - now) / 1000))
}

export function formatRemaining(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds))
  return `${Math.floor(safe / 60)}:${String(safe % 60).padStart(2, '0')}`
}

export function answerSummary(question: AgentQuestionItem, answers: AgentQuestionAnswer[] | undefined): string {
  const answer = answers?.find((item) => item.question_id === question.id)
  if (!answer) return ''
  const parts = [...answer.selected]
  if (answer.other) parts.push(`其他：${answer.other}`)
  return parts.join('、')
}

/** Text for answering a timed-out question in a new message. */
export function lateAnswerMessage(questions: AgentQuestionItem[], answers: AgentQuestionAnswer[]): string {
  const lines = questions.map((question, index) => {
    const summary = answerSummary(question, answers) || '（未选择）'
    return `${index + 1}. ${question.question}\n   → ${summary}`
  })
  return `补充回答你刚才的问题：\n${lines.join('\n')}`
}

export const QUESTION_STATUS_LABELS: Record<AgentQuestionStatus, string> = {
  pending: '等待你的选择',
  answered: '已回答',
  answered_late: '已补答',
  skipped: '已跳过',
  replied: '已直接回复',
  timeout: '已超时',
  cancelled: '已取消',
  unavailable: '不可用',
  closed: '已结束',
}
