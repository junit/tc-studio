import test from 'node:test'
import assert from 'node:assert/strict'
import {
  activateOther, activeQuestionIndex, applyQuestionFollowups, applyQuestionResolution, buildAnswerPayload, canSubmitAnswers,
  closePendingQuestions, emptyDrafts, findPendingQuestion, formatRemaining, interactionsFromMetadata,
  lateAnswerMessage, optionForShortcut, receiveQuestion, remainingSeconds, resolveQuestionInList,
  setOtherText, toggleOption, upsertQuestion,
} from '../src/lib/agent-questions.ts'
import type { AgentQuestionData } from '../src/lib/agent-questions.ts'

test('accepted late answers remain linked after history reload and leave the timeout record unchanged', () => {
  const cards: AgentQuestionData[] = [{ question_id: 'ask-late', status: 'timeout', questions: [{
    id: 'q1', question: '采用哪种方式？', options: [{ label: 'CSS' }, { label: '图文' }],
  }] }]
  const original = structuredClone(cards)
  const messages = [{ role: 'user', metadata: { question_followup: {
    message_id: 'msg-original', question_id: 'ask-late', answers: [{ question_id: 'q1', selected: ['CSS'] }],
  } } }]
  const overlaid = applyQuestionFollowups(cards, 'msg-original', messages)
  assert.equal(overlaid[0].status, 'answered_late')
  assert.deepEqual(overlaid[0].answers?.[0].selected, ['CSS'])
  assert.deepEqual(cards, original)
  assert.deepEqual(applyQuestionFollowups(cards, 'msg-unrelated', messages), cards)
  assert.deepEqual(applyQuestionFollowups(cards, 'msg-original', []), cards)
})

function event(overrides: Record<string, unknown> = {}) {
  return {
    run_id: 'run_a',
    question_id: 'ask_1',
    timeout_seconds: 300,
    remaining_seconds: 120,
    questions: [
      {
        id: 'q1', question: '导出哪种格式？', header: '格式', multi_select: false, allow_other: true,
        options: [{ label: 'CSV', description: '表格', recommended: true }, { label: 'PDF', description: '' }],
      },
      {
        id: 'q2', question: '包含哪些字段？', multi_select: true, allow_other: false,
        options: [{ label: '时间' }, { label: '用户' }, { label: '金额' }],
      },
    ],
    ...overrides,
  }
}

function pending(): AgentQuestionData {
  const question = receiveQuestion(event(), 1_000)
  assert.ok(question)
  return question
}

test('receiveQuestion keeps the server deadline and rejects malformed payloads', () => {
  const question = pending()
  assert.equal(question.status, 'pending')
  assert.equal(question.run_id, 'run_a')
  // Reconnecting clients count down from the remaining budget, not the full timeout.
  assert.equal(question.deadline, 1_000 + 120_000)
  assert.equal(remainingSeconds(question.deadline, 1_000 + 60_500), 60)
  assert.equal(remainingSeconds(question.deadline, 1_000 + 500_000), 0)
  assert.equal(receiveQuestion(null), null)
  assert.equal(receiveQuestion({ question_id: 'x', questions: [] }), null)
  assert.equal(receiveQuestion({ questions: event().questions }), null)
  const withoutRemaining = receiveQuestion(event({ remaining_seconds: undefined }), 0)
  assert.equal(withoutRemaining?.deadline, 300_000)
})

test('recommended options are not preselected and every question must be answered', () => {
  const question = pending()
  const drafts = emptyDrafts(question.questions)
  assert.deepEqual(drafts.q1.selected, [])
  assert.equal(canSubmitAnswers(drafts, question.questions), false)
  drafts.q1 = toggleOption(drafts.q1, question.questions[0], 'CSV')
  assert.equal(canSubmitAnswers(drafts, question.questions), false)
  drafts.q2 = toggleOption(drafts.q2, question.questions[1], '用户')
  assert.equal(canSubmitAnswers(drafts, question.questions), true)
})

test('single select replaces the choice and "other" clears it', () => {
  const [single] = pending().questions
  let draft = emptyDrafts([single]).q1
  draft = toggleOption(draft, single, 'CSV')
  draft = toggleOption(draft, single, 'PDF')
  assert.deepEqual(draft.selected, ['PDF'])
  draft = setOtherText(draft, single, '  Excel  ')
  assert.deepEqual(draft.selected, [])
  assert.equal(draft.otherActive, true)
  assert.deepEqual(buildAnswerPayload({ q1: draft }, [single]), [{ question_id: 'q1', selected: [], other: 'Excel' }])
  draft = toggleOption(draft, single, 'CSV')
  assert.equal(draft.otherActive, false)
  // The discarded custom text must not stay visible beside the chosen option.
  assert.equal(draft.other, '')
  assert.deepEqual(buildAnswerPayload({ q1: draft }, [single]), [{ question_id: 'q1', selected: ['CSV'], other: null }])
  assert.equal(toggleOption(draft, single, '不存在'), draft)
})

test('multi select keeps the custom answer alongside checked options', () => {
  const multi = { ...pending().questions[1], allow_other: true }
  let draft = emptyDrafts([multi]).q2
  draft = toggleOption(draft, multi, '时间')
  draft = setOtherText(draft, multi, '渠道')
  draft = toggleOption(draft, multi, '金额')
  assert.deepEqual(draft, { selected: ['时间', '金额'], other: '渠道', otherActive: true })
  assert.deepEqual(buildAnswerPayload({ q2: draft }, [multi]), [{ question_id: 'q2', selected: ['时间', '金额'], other: '渠道' }])
})

test('multi select toggles in option order and respects allow_other=false', () => {
  const multi = pending().questions[1]
  let draft = emptyDrafts([multi]).q2
  draft = toggleOption(draft, multi, '金额')
  draft = toggleOption(draft, multi, '时间')
  assert.deepEqual(draft.selected, ['时间', '金额'])
  draft = toggleOption(draft, multi, '金额')
  assert.deepEqual(draft.selected, ['时间'])
  assert.equal(activateOther(draft, multi), draft)
  assert.equal(setOtherText(draft, multi, 'x'), draft)
})

test('number shortcuts target the first unanswered question', () => {
  const question = pending()
  const drafts = emptyDrafts(question.questions)
  assert.equal(activeQuestionIndex(drafts, question.questions), 0)
  assert.equal(optionForShortcut(question.questions[0], '2'), 'PDF')
  assert.equal(optionForShortcut(question.questions[0], '3'), null)
  assert.equal(optionForShortcut(question.questions[0], 'a'), null)
  drafts.q1 = toggleOption(drafts.q1, question.questions[0], 'CSV')
  assert.equal(activeQuestionIndex(drafts, question.questions), 1)
})

test('resolution, upsert and close only touch the matching or pending cards', () => {
  const first = pending()
  const second = { ...receiveQuestion(event({ question_id: 'ask_2' }), 0)! }
  let list = upsertQuestion(upsertQuestion(undefined, first), second)
  assert.equal(list.length, 2)
  list = upsertQuestion(list, { ...first, run_id: 'run_b' })
  assert.equal(list.length, 2)
  assert.equal(list[0].run_id, 'run_b')
  assert.equal(applyQuestionResolution(first, { question_id: 'other', status: 'skipped' }), first)
  list = resolveQuestionInList(list, {
    question_id: 'ask_1', status: 'answered',
    answers: [{ question_id: 'q1', question: '导出哪种格式？', selected: ['CSV'], other: null }],
  })!
  assert.equal(list[0].status, 'answered')
  assert.deepEqual(list[0].answers?.[0].selected, ['CSV'])
  assert.equal(findPendingQuestion(list)?.question_id, 'ask_2')
  assert.equal(applyQuestionResolution(second, { question_id: 'ask_2', status: 'bogus' }).status, 'closed')
  const replied = applyQuestionResolution(second, { question_id: 'ask_2', status: 'replied', text: '先导出 CSV' })
  assert.equal(replied.text, '先导出 CSV')
  const kept = closePendingQuestions(list, 'cancelled', 'ask_2')!
  assert.equal(kept[1].status, 'pending')
  const closed = closePendingQuestions(list, 'cancelled')!
  assert.deepEqual(closed.map((item) => item.status), ['answered', 'cancelled'])
  assert.equal(findPendingQuestion(closed), undefined)
})

test('history interactions render as read-only cards', () => {
  const cards = interactionsFromMetadata({
    interactions: [
      { kind: 'question', question_id: 'ask_1', status: 'timeout', questions: event().questions, answers: [] },
      { kind: 'question', question_id: 'ask_2', status: 'answered', questions: event().questions,
        answers: [{ question_id: 'q1', selected: ['PDF'], other: '' }] },
      { kind: 'other', question_id: 'x', questions: event().questions },
      { question_id: 'ask_3', questions: [] },
      'garbage',
    ],
  })
  assert.deepEqual(cards.map((card) => [card.question_id, card.status]), [['ask_1', 'timeout'], ['ask_2', 'answered']])
  assert.equal(cards[1].answers?.[0].other, null)
  assert.deepEqual(interactionsFromMetadata(undefined), [])
  assert.deepEqual(interactionsFromMetadata({ interactions: 'x' }), [])
})

test('late answers become a readable chat message', () => {
  const question = pending()
  const text = lateAnswerMessage(question.questions, [
    { question_id: 'q1', selected: [], other: 'Excel' },
    { question_id: 'q2', selected: ['时间', '金额'], other: null },
  ])
  assert.equal(text, '补充回答你刚才的问题：\n1. 导出哪种格式？\n   → 其他：Excel\n2. 包含哪些字段？\n   → 时间、金额')
  assert.equal(formatRemaining(299), '4:59')
  assert.equal(formatRemaining(-3), '0:00')
})
