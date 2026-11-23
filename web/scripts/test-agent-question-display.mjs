import assert from 'node:assert/strict'
import { test } from 'node:test'
import * as helpers from '../src/lib/agent-questions.ts'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('AgentQuestionCard')
const stem = '会议直播的「直播」由谁承载？'
const rawQuestion = stem + '①音视频流走腾讯云直播 CSS（RTMP/WebRTC 推拉流），IM 只做聊天室与信令；②音视频走 IM 的 TRTC/AVChatRoom 音视频能力；③纯 IM 图文直播（无音视频流，只有文字+图片+PPT 链接）？'
const options = [
  { label: '①CSS 推拉流 + IM 聊天室（职责分离）', description: 'IM 只承担聊天/信令/公告，音视频由 CSS 承载', recommended: true },
  { label: '②IM 音视频（TRTC/AVChatRoom）', description: '音视频与聊天同通道' },
  { label: '③纯 IM 图文直播', description: '无音视频流，仅文字/图片/PPT 链接' },
]
const icons = Object.fromEntries(['CheckCircle2', 'Clock', 'Loader2', 'MessageCircleQuestion', 'MessageSquareReply', 'SkipForward', 'XCircle'].map(name => [name, name]))
function mount(t, question, extra = {}) {
  return mountComponent(t, compiled, 'AgentQuestionCard', { question, ...extra }, [
    ['@/lib/agent-questions', helpers], ['@/components/ui/badge', { Badge: 'Badge' }], ['lucide-react', icons],
  ])
}
function title(host) {
  const heading = host.elements().find(element => element.props.className === 'font-medium leading-relaxed')
  assert.ok(heading)
  return host.text(heading)
}

test('question card shows the stem once and keeps all option labels and descriptions and answer values', async t => {
  const submitted = []
  const question = { question_id: 'ask-display', status: 'pending', questions: [{ id: 'q1', question: rawQuestion, options }] }
  const original = structuredClone(question)
  const host = mount(t, question, { onSubmit: answers => submitted.push(answers) })
  assert.equal(title(host).trim(), stem)
  const radios = host.elements().filter(element => element.props.role === 'radio')
  assert.equal(radios.length, 3)
  for (let i = 0; i < options.length; i++) {
    assert.ok(host.text(radios[i]).includes(options[i].label))
    assert.ok(host.text(radios[i]).includes(options[i].description))
  }
  radios[1].props.onClick()
  host.render()
  const submit = host.elements().find(element => element.type === 'button' && host.text(element).trim() === '提交')
  assert.ok(submit && !submit.props.disabled)
  submit.props.onClick()
  await host.flush()
  assert.deepEqual(submitted, [[{ question_id: 'q1', selected: [options[1].label], other: null }]])
  assert.deepEqual(question, original)
})

test('display cleanup also works when recommendation reorders numbered options', t => {
  const host = mount(t, { question_id: 'ask-reordered', status: 'closed', questions: [{ id: 'q1', question: rawQuestion, options: [options[1], options[0], options[2]] }] })
  assert.equal(title(host).trim(), stem)
})

for (const question of [
  '是否同时覆盖①直播与②点播？',
  '请比较①直播、②点播后说明采用哪种架构？',
  '如何管理角色？例如①主持人、②嘉宾、③观众有哪些权限？',
  '如何管理角色？①主持人和②嘉宾都需要审核吗？',
  '如何管理角色？①主持人和②嘉宾与③观众都需要审核吗？',
]) {
  test('preserves question context rather than treating every number as a duplicate: ' + question, t => {
    const host = mount(t, { question_id: 'ask-context', status: 'closed', questions: [{ id: 'q1', question, options }] })
    assert.equal(title(host).trim(), question)
  })
}

test('keeps the original question when its numbering is not repeated by the actual options', t => {
  const host = mount(t, { question_id: 'ask-unnumbered', status: 'closed', questions: [{
    id: 'q1', question: rawQuestion, options: [{ label: '方案一' }, { label: '方案二' }, { label: '方案三' }],
  }] })
  assert.equal(title(host).trim(), rawQuestion)
})

test('timeout offers a structured continuation and preserves choices on failed submission', async t => {
  const submitted = []
  const question = { question_id: 'ask-late', status: 'timeout', questions: [{ id: 'q1', question: stem, options }] }
  const host = mount(t, question, {
    canAnswerLater: true,
    onAnswerLater: async answers => { submitted.push(answers); return false },
  })
  assert.ok(host.text().includes('未确认'))
  const button = text => host.elements().find(element => element.type === 'button' && host.text(element).trim() === text)
  assert.ok(button('补答并继续访谈'))
  button('补答并继续访谈').props.onClick()
  host.render()
  host.elements().filter(element => element.props.role === 'radio')[1].props.onClick()
  host.render()
  button('发送回答').props.onClick()
  await host.flush()
  assert.deepEqual(submitted, [[{ question_id: 'q1', selected: [options[1].label], other: null }]])
  assert.ok(button('发送回答'))
  assert.equal(host.elements().filter(element => element.props.role === 'radio')[1].props['aria-checked'], true)
})

test('a late-answer card stops editing when its source is no longer eligible', async t => {
  const question = { question_id: 'ask-late-stale', status: 'timeout', questions: [{ id: 'q1', question: stem, options }] }
  const host = mount(t, question, { canAnswerLater: true, onAnswerLater: async () => true })
  await host.click('补答并继续访谈')
  assert.equal(host.elements().filter(element => element.props.role === 'radio').length, 3)
  host.rerender({ canAnswerLater: false })
  assert.equal(host.elements().filter(element => element.props.role === 'radio').length, 0)
  assert.ok(!host.elements().some(element => element.type === 'button' && host.text(element).trim() === '发送回答'))
})

test('pending submission disables option and text edits as well as resubmission', t => {
  const question = { question_id: 'ask-busy', status: 'pending', questions: [{ id: 'q1', question: stem, options }] }
  const host = mount(t, question, { isSubmitting: true, onSubmit: () => {} })
  const group = host.elements().find(element => element.props.role === 'group' && element.props['aria-label'] === '智能体提问')
  let prevented = false
  group.props.onKeyDown({ key: '1', target: {}, nativeEvent: {}, preventDefault() { prevented = true } })
  host.render()
  assert.equal(host.elements().filter(element => element.props.role === 'radio')[0].props['aria-checked'], false)
  assert.equal(prevented, false)
})
