/** Real AgentPanel handlers, real SSE decoder and question helpers; synthetic network and child views. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { setImmediate as nextTurn } from 'node:timers/promises'
import * as questions from '../src/lib/agent-questions.ts'
import * as commands from '../src/lib/slash-commands.ts'
import * as sse from '../src/lib/sse.ts'
import { compileComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('../AgentPanel')
const bots = [{ id: 'default_assistant', name: 'Synthetic Alpha' }, { id: 'beta', name: 'Synthetic Beta' }]
const original = { id: 'original-answer', role: 'assistant', content: 'Original answer to preserve', metadata: {
  command: { id: 'skill:a', kind: 'skill', name: 'grilling', version: 'v1', arguments: {} },
  interactions: [{ kind: 'question', question_id: 'past-question', status: 'timeout', questions: [
    { id: 'q1', question: 'Choose a direction?', options: [{ label: 'A' }, { label: 'B' }] },
  ] }],
} }

async function mount(t, history = [original], network = {}) {
  const hooks = [], effects = [], layouts = [], calls = [], toasts = [], timers = new Map(), updatesAfterUnmount = []
  let cursor = 0, dirty = true, mounted = true, tree, timerId = 0, identity = 'synthetic-identity'
  function hook(kind, initialize) {
    const index = cursor++
    if (!hooks[index]) hooks[index] = { kind, ...initialize() }
    assert.equal(hooks[index].kind, kind)
    return hooks[index]
  }
  const changed = (before, after) => !before || !after || before.length !== after.length
    || after.some((value, index) => !Object.is(value, before[index]))
  function effect(queue, callback, dependencies) {
    const slot = hook('effect', () => ({}))
    if (changed(slot.dependencies, dependencies)) {
      slot.dependencies = dependencies?.slice()
      queue.push(() => { slot.cleanup?.(); slot.cleanup = callback() })
    }
  }
  const jsx = (type, props, key) => ({ type, props: props || {}, key })
  const react = {
    createElement: (type, props, ...children) => jsx(type, { ...props, children }),
    useState(initial) {
      const slot = hook('state', () => ({ value: typeof initial === 'function' ? initial() : initial }))
      return [slot.value, update => {
        if (!mounted) { updatesAfterUnmount.push(update); return }
        const value = typeof update === 'function' ? update(slot.value) : update
        if (!Object.is(value, slot.value)) { slot.value = value; dirty = true }
      }]
    },
    useRef(initial) { return hook('ref', () => ({ current: initial })) },
    useMemo(factory, dependencies) {
      const slot = hook('memo', () => ({}))
      if (changed(slot.dependencies, dependencies)) { slot.dependencies = dependencies?.slice(); slot.value = factory() }
      return slot.value
    },
    useCallback(callback, dependencies) { return react.useMemo(() => callback, dependencies) },
    useEffect(callback, dependencies) { effect(effects, callback, dependencies) },
    useLayoutEffect(callback, dependencies) { effect(layouts, callback, dependencies) },
  }
  const viewModule = new Proxy({}, { get: (_target, name) => name === '__esModule' ? false : String(name) })
  const modules = new Map([
    ['react', react], ['react/jsx-runtime', { jsx, jsxs: jsx, Fragment: 'Fragment' }],
    ['framer-motion', { motion: viewModule, AnimatePresence: 'AnimatePresence' }],
    ['@/stores/apiStore', { useApiStore: select => select({ apis: [], activeServiceId: 'im', showToast: toast => toasts.push(toast) }) }],
    ['@/lib/auth', { getAccessToken: () => identity }],
    ['@/lib/agent-questions', questions], ['@/lib/slash-commands', commands], ['@/lib/sse', sse],
    ['./agent/AgentMessageCards', { AgentExecutionRun: 'AgentExecutionRun',
      buildAgentRunFromMessage: message => ({ ...message, steps: message.codeBlocks || [] }) }],
  ])
  const exports = {}
  function timer(callback, repeat = false) {
    const id = ++timerId
    timers.set(id, () => { if (!repeat) timers.delete(id); return callback() })
    return id
  }
  compiled.runInNewContext({
    exports, module: { exports }, AbortController, TextEncoder, TextDecoder, URL, URLSearchParams, FormData, confirm: () => true,
    requestAnimationFrame: callback => callback(), setTimeout: callback => timer(callback), clearTimeout: id => timers.delete(id),
    setInterval: callback => timer(callback, true), clearInterval: id => timers.delete(id),
    document: { addEventListener() {}, removeEventListener() {}, querySelector: () => null },
    window: { innerWidth: 1440, addEventListener() {}, removeEventListener() {} },
    console: { debug() {}, warn() {}, error() {} },
    require(id) { return modules.get(id) || viewModule },
    fetch(url, options = {}) {
      const call = { url, options, method: options.method || 'GET' }
      calls.push(call)
      if (call.method !== 'GET' || network.defer?.(url, calls)) return new Promise((resolve, reject) => {
        call.respond = (body, status = 200) => resolve(new Response(JSON.stringify(body), { status }))
        call.headers = () => resolve(new Response(new ReadableStream({ start(controller) {
          call.finishJson = body => { controller.enqueue(new TextEncoder().encode(JSON.stringify(body))); controller.close() }
        } }), { headers: { 'Content-Type': 'application/json' } }))
        call.reject = () => reject(new Error('Synthetic network failure'))
        call.stream = (events, keepOpen = false) => {
          const encoder = new TextEncoder()
          const stream = new ReadableStream({ start(controller) {
            call.emit = (event, data) => controller.enqueue(encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`))
            for (const [event, data] of events) call.emit(event, data)
            call.finish = () => controller.close()
            if (!keepOpen) controller.close()
          } })
          resolve(new Response(stream, { headers: { 'Content-Type': 'text/event-stream' } }))
        }
      })
      let body = {}
      if (url === '/api/agent/bots') body = { bots }
      else if (url === '/api/auth/me') body = { subject: 'synthetic', auth_mode: 'local', is_admin: false }
      else if (url.endsWith('/history?limit=30')) body = { history: structuredClone(history), total: history.length }
      else if (url.endsWith('/active-run')) body = { has_active_run: false }
      else if (url === '/api/agent/active-runs') body = { active_runs: {} }
      else if (bots.some(bot => url === `/api/agent/bots/${bot.id}`)) body = { bot: bots.find(bot => url.endsWith(bot.id)) }
      body = network.response?.(url, body) ?? body
      return Promise.resolve(new Response(JSON.stringify(body)))
    },
  })
  function render() {
    if (!mounted) return
    for (let iteration = 0; dirty || layouts.length || effects.length; iteration++) {
      assert.ok(iteration < 30, 'Effects did not settle')
      cursor = 0; dirty = false
      tree = exports.AgentPanel()
      while (layouts.length) layouts.shift()()
      while (effects.length) effects.shift()()
    }
  }
  async function flush() { for (let i = 0; i < 3; i++) { await nextTurn(); render() } }
  function elements(node = tree) {
    if (!node || typeof node !== 'object') return []
    return [node, ...[node.props?.children].flat(Infinity)
      .filter(child => child && typeof child === 'object').flatMap(child => elements(child))]
  }
  function button(title) {
    const matches = elements().filter(element => element.type === 'button' && element.props.title === title)
    assert.equal(matches.length, 1, `Expected one button titled ${title}`)
    return matches[0]
  }
  function content() { return elements().filter(element => element.type === 'MarkdownView').map(element => element.props.content) }
  function regeneration() {
    button('重新生成回答').props.onClick(); render()
    return calls.findLast(call => call.url.endsWith('/regenerate') && call.method === 'POST')
  }
  function draft(text) {
    let textarea = elements().find(element => element.type === 'textarea')
    textarea.props.onChange({ target: { value: text, selectionStart: text.length, style: {} } }); render()
  }
  function send(text = 'Synthetic task') {
    draft(text)
    const textarea = elements().find(element => element.type === 'textarea')
    textarea.props.onKeyDown({ key: 'Enter', shiftKey: false, nativeEvent: { isComposing: false }, preventDefault() {} }); render()
    return calls.findLast(call => call.url.endsWith('/chat') && call.method === 'POST')
  }
  function switchBot(name) {
    const target = elements().find(element => element.type === 'button'
      && elements(element).some(child => child.type === 'span' && [child.props.children].flat().includes(name)))
    assert.ok(target, `Missing bot ${name}`)
    target.props.onClick(); render()
  }
  function tick() {
    for (const callback of [...timers.values()]) callback()
    render()
  }
  function unmount() {
    if (!mounted) return
    for (const slot of hooks) if (slot.kind === 'effect') slot.cleanup?.()
    mounted = false
  }
  t.after(unmount)
  render(); await flush()
  return { calls, toasts, flush, render, elements, button, content, regeneration, send, draft, switchBot, tick, unmount, updatesAfterUnmount,
    identity: value => { identity = value },
    runs: () => elements().filter(element => element.type === 'AgentExecutionRun').map(element => element.props.run),
  }
}

test('a rejected regeneration restores the complete original answer and question context', async t => {
  const panel = await mount(t)
  assert.deepEqual(panel.content(), [original.content])
  const call = panel.regeneration()
  assert.equal(call.url, '/api/agent/bots/default_assistant/regenerate')
  call.respond({ detail: 'Skill version is no longer available' }, 409)
  await panel.flush()
  assert.deepEqual(panel.content(), [original.content])
  const card = panel.elements().find(element => element.type === 'AgentQuestionCard')
  assert.equal(card.props.question.question_id, 'past-question')
  assert.equal(card.props.canAnswerLater, true)
  assert.match(panel.toasts.at(-1).message, /version/)
})

test('only the latest answer offers regeneration because the API regenerates the latest turn', async t => {
  const panel = await mount(t, [{ ...original, id: 'older', content: 'An older answer' }, original])
  assert.equal(panel.elements().filter(element => element.type === 'button'
    && element.props.title === '重新生成回答' && !element.props.disabled).length, 1)
})

test('a stale regeneration failure cannot stop a new bot stream or show an old error', async t => {
  const panel = await mount(t)
  const oldRequest = panel.regeneration()
  panel.switchBot('Synthetic Beta'); await panel.flush()
  const newRequest = panel.send()
  assert.equal(newRequest.url, '/api/agent/bots/beta/chat')
  oldRequest.respond({ detail: 'An old error from Alpha' }, 409)
  await panel.flush()
  assert.equal(panel.toasts.length, 0)
  assert.ok(panel.elements().some(element => element.type === 'span' && [element.props.children].flat().includes('停止')),
    'The Beta stream must remain active')
  newRequest.stream([['done', {}]]); await panel.flush()
})

for (const event of ['execution_result', 'execution', 'tool']) {
  test(`${event} retains explicit error status while streaming and after completion`, async t => {
    const panel = await mount(t)
    const request = panel.regeneration()
    request.stream([
      ['code_start', { step: 1, code: 'print(undefined)' }],
      [event, { step: 1, output: 'Execution failed', status: 'error' }],
    ], true)
    await panel.flush()
    let run = panel.runs().at(-1)
    assert.equal(run.codeBlocks[0].status, 'error')
    assert.equal(run.executionLogs[0].status, 'error')
    request.emit('answer_start', {})
    request.emit('chunk', { delta: 'Please correct the input' })
    request.emit('done', { message_id: 'new-answer' }); request.finish()
    await panel.flush()
    run = panel.runs().at(-1)
    assert.equal(run.codeBlocks[0].status, 'error')
    assert.equal(run.executionLogs[0].status, 'error')
  })
}

test('legacy execution events without a status still complete successfully', async t => {
  const panel = await mount(t)
  panel.regeneration().stream([
    ['code_start', { step: 1, code: 'print(1)' }],
    ['execution_result', { step: 1, output: '1' }],
    ['done', {}],
  ])
  await panel.flush()
  assert.equal(panel.runs().at(-1).executionLogs[0].status, 'success')
})

test('stopping a waiting interview closes its unanswered card after the stop is accepted', async t => {
  const panel = await mount(t)
  const stream = panel.regeneration()
  stream.stream([['question_required', { run_id: 'question-run', question_id: 'pending-question',
    questions: [{ id: 'q1', question: 'Continue?', options: [{ label: 'A' }, { label: 'B' }] }],
    timeout_seconds: 120,
  }]], true)
  await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'AgentQuestionCard').props.question.status, 'pending')
  panel.elements().find(element => element.type === 'button'
    && panel.elements(element).some(child => child.type === 'span' && child.props.children === '停止')).props.onClick()
  panel.render()
  const stop = panel.calls.findLast(call => call.url.endsWith('/stop'))
  assert.equal(panel.elements().find(element => element.type === 'AgentQuestionCard').props.isSubmitting, true)
  panel.send('A reply during stopping')
  assert.equal(panel.calls.filter(call => call.method === 'POST').length, 2, 'No answer or new task while stop is pending')
  stop.respond({ success: true }); stream.finish()
  await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'AgentQuestionCard').props.question.status, 'cancelled')
})

test('an HTTP rejection of stopping is surfaced rather than reported as a successful stop', async t => {
  const panel = await mount(t)
  const stream = panel.regeneration()
  stream.stream([], true); await panel.flush()
  panel.elements().find(element => element.type === 'button'
    && panel.elements(element).some(child => child.type === 'span' && child.props.children === '停止')).props.onClick()
  panel.render()
  panel.calls.findLast(call => call.url.endsWith('/stop')).respond({ detail: 'Synthetic stop rejected' }, 403)
  stream.finish(); await panel.flush()
  assert.equal(panel.toasts.at(-1).type, 'error')
  assert.match(panel.toasts.at(-1).message, /停止|stop/)
})

test('a rejected ordinary chat restores its draft and never leaves a generating message', async t => {
  const panel = await mount(t)
  panel.send('Retain my unsent draft').respond({ detail: 'Chat permission revoked' }, 403)
  await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, 'Retain my unsent draft')
  assert.deepEqual(panel.content(), [original.content])
  assert.equal(panel.button('重新生成回答').props.disabled, false)
  assert.match(panel.toasts.at(-1).message, /permission/)
})

test('a delayed active-run poll cannot resurrect a run after its terminal SSE event', async t => {
  let deferred = false
  const panel = await mount(t, [original], { defer: url => deferred && url === '/api/agent/active-runs' })
  const stream = panel.regeneration()
  stream.stream([['sync', { run_id: 'finished-run', status: 'running', stream_status: 'executing' }]], true)
  await panel.flush()
  deferred = true
  panel.tick()
  const oldPoll = panel.calls.findLast(call => call.url === '/api/agent/active-runs')
  assert.equal(typeof oldPoll.respond, 'function')
  stream.emit('done', { message_id: 'finished-message' }); stream.finish()
  await panel.flush()
  oldPoll.respond({ active_runs: { default_assistant: { run_id: 'finished-run', status: 'running', stream_status: 'executing' } } })
  await panel.flush()
  assert.equal(panel.elements().some(element => element.type === 'McpInputInbox'), false,
    'A completed run must not regain a live MCP input inbox')
})

test('late answers cannot be offered while a known detached run is active', async t => {
  let deferred = false
  const panel = await mount(t, [original], { defer: url => deferred && url === '/api/agent/active-runs' })
  deferred = true; panel.tick()
  panel.calls.findLast(call => call.url === '/api/agent/active-runs').respond({ active_runs: {
    default_assistant: { run_id: 'other-tab-run', status: 'running', stream_status: 'thinking' },
  } })
  await panel.flush()
  const card = panel.elements().find(element => element.type === 'AgentQuestionCard')
  assert.equal(card.props.canAnswerLater, false)
})

test('a terminal sync snapshot retains timeout cards and their persisted source for late answers', async t => {
  const panel = await mount(t)
  panel.regeneration().stream([['sync', { run: { run_id: 'terminal-run', status: 'done', stream_status: 'done',
    message_id: 'persisted-source', content: 'A draft pending confirmation',
    interactions: original.metadata.interactions,
  } }]])
  await panel.flush()
  const card = panel.elements().find(element => element.type === 'AgentQuestionCard')
  assert.ok(card, 'The completed snapshot must retain the timed-out questions')
  assert.equal(card.props.question.status, 'timeout')
  assert.equal(card.props.canAnswerLater, true)
  const answering = card.props.onAnswerLater([{ question_id: 'q1', selected: ['A'] }])
  panel.render()
  const request = panel.calls.findLast(call => call.url.endsWith('/chat'))
  assert.equal(JSON.parse(request.options.body).question_followup.message_id, 'persisted-source')
  request.stream([['done', {}]]); await answering; await panel.flush()
})

test('a stopped reconnect snapshot never converts failed unfinished code into success', async t => {
  const panel = await mount(t)
  panel.regeneration().stream([['sync', { run: { run_id: 'stopped-run', status: 'stopped', stream_status: 'done',
    code_blocks: [{ step: 1, code: 'do_work()', status: 'failed' }],
  } }]])
  await panel.flush()
  assert.equal(panel.runs().at(-1).codeBlocks[0].status, 'error')
})

test('rejecting an ordinary chat preserves a newer composer draft', async t => {
  const panel = await mount(t)
  const request = panel.send('An earlier draft')
  panel.draft('My next draft')
  request.respond({ detail: 'Rejected' }, 403)
  await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, 'My next draft')
  assert.deepEqual(panel.content(), [original.content])
})

test('rejected uploads return to the composer without a ghost turn', async t => {
  const attachment = { id: 'attachment', name: 'notes.txt', size: 10, path: '/synthetic/notes', type: 'txt' }
  const panel = await mount(t, [{ id: 'user-file', role: 'user', content: 'Read my file',
    metadata: { attachments: [attachment] } }])
  panel.button('编辑并重新发送').props.onClick(); panel.render()
  const request = panel.send('Read my file')
  assert.deepEqual(JSON.parse(request.options.body).attachments, [attachment])
  request.respond({ detail: 'Rejected' }, 403)
  await panel.flush()
  const retried = panel.send('Read my file')
  assert.deepEqual(JSON.parse(retried.options.body).attachments, [attachment])
  retried.stream([['done', {}]]); await panel.flush()
})

test('an accepted chat with an interrupted SSE stream retains the accepted turn', async t => {
  const panel = await mount(t)
  panel.send('Accepted task').stream([['sync', { run: { run_id: 'accepted-run', status: 'running' } }],
    ['chunk', { delta: 'Partial output' }]])
  await panel.flush()
  assert.ok(panel.elements().some(element => [element.props.children].flat().includes('Accepted task')))
  assert.match(panel.content().at(-1), /Partial output.*\n\n.*连接意外中断/)
  assert.equal(panel.elements().filter(element => element.type === 'button' && element.props.title === '复制回答').length, 2)
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, '')
})

test('a lost HTTP response keeps the uncertain turn but clears its streaming flag', async t => {
  const panel = await mount(t)
  panel.send('Uncertain task').reject()
  await panel.flush()
  assert.ok(panel.elements().some(element => [element.props.children].flat().includes('Uncertain task')))
  assert.match(panel.content().at(-1), /后台任务状态/)
  assert.equal(panel.elements().filter(element => element.type === 'button' && element.props.title === '复制回答').length, 2)
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, '')
})

test('a stale chat rejection cannot overwrite the next bot draft or messages', async t => {
  const panel = await mount(t)
  const old = panel.send('Alpha task')
  panel.switchBot('Synthetic Beta'); await panel.flush()
  panel.draft('Beta draft')
  old.respond({ detail: 'Old rejection' }, 403); await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, 'Beta draft')
  assert.equal(panel.toasts.length, 0)
  assert.deepEqual(panel.content(), [original.content])
})

test('an older poll cannot override a newer poll, and genuinely new runs remain visible', async t => {
  let deferred = false
  const panel = await mount(t, [original], { defer: url => deferred && url === '/api/agent/active-runs' })
  const stream = panel.regeneration()
  stream.stream([['sync', { run: { run_id: 'previous-run', status: 'running' } }],
    ['message', { content: 'Previous task complete' }],
    ['done', { message_id: 'previous-message' }]])
  await panel.flush()
  deferred = true; panel.tick()
  const first = panel.calls.findLast(call => call.url === '/api/agent/active-runs')
  panel.tick()
  const second = panel.calls.findLast(call => call.url === '/api/agent/active-runs')
  second.respond({ active_runs: { default_assistant: { run_id: 'brand-new-run', status: 'running' } } })
  await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'McpInputInbox').props.runId, 'brand-new-run')
  first.respond({ active_runs: {} }); await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'McpInputInbox').props.runId, 'brand-new-run')
  assert.equal(panel.button('重新生成回答').props.disabled, true)
  const posts = panel.calls.filter(call => call.method === 'POST').length
  panel.send('Do not interrupt it')
  assert.equal(panel.calls.filter(call => call.method === 'POST').length, posts)
})

test('a live reconnect restores previous answers and the current pending question together', async t => {
  const panel = await mount(t)
  const request = panel.regeneration()
  request.stream([['sync', { run: { run_id: 'resumed-run', status: 'running', stream_status: 'waiting_input',
    interactions: [
      { ...original.metadata.interactions[0], status: 'answered',
        answers: [{ question_id: 'q1', selected: ['A'] }] },
      { ...original.metadata.interactions[0], question_id: 'current-question', status: 'pending' },
    ],
    pending_question: { run_id: 'resumed-run', question_id: 'current-question',
      questions: original.metadata.interactions[0].questions, remaining_seconds: 20 },
  } }]], true)
  await panel.flush()
  const cards = panel.elements().filter(element => element.type === 'AgentQuestionCard')
  assert.equal(cards.length, 2)
  assert.equal(cards[0].props.question.status, 'answered')
  assert.deepEqual([...cards[0].props.question.answers[0].selected], ['A'])
  assert.equal(cards[1].props.question.status, 'pending')
  assert.equal(cards[1].props.question.run_id, 'resumed-run')
  request.emit('done', {}); request.finish(); await panel.flush()
})

test('history recovery hydrates resolved question cards before the SSE reader attaches', async t => {
  const panel = await mount(t, [original], {
    defer: url => url.endsWith('/chat/stream'),
    response: (url, body) => url.endsWith('/active-run')
      ? { has_active_run: true, run: { run_id: 'detached-run', assistant_msg_id: 'detached-answer', status: 'running',
        user_message: 'Continue the interview', interactions: original.metadata.interactions,
        command: original.metadata.command } }
      : body,
  })
  const cards = panel.elements().filter(element => element.type === 'AgentQuestionCard')
  assert.equal(cards.length, 2)
  assert.equal(cards[1].props.question.question_id, 'past-question')
  assert.equal(cards[1].props.question.status, 'timeout')
  assert.equal(cards[1].props.canAnswerLater, false)
  panel.calls.findLast(call => call.url.endsWith('/chat/stream')).stream([['done', {}]])
  await panel.flush()
})

for (const terminal of [['done', { status: 'stopped' }], ['error', { error: 'Failed run' }]]) {
  test(`${terminal[0]} live termination never marks unfinished code as successful`, async t => {
    const panel = await mount(t)
    panel.regeneration().stream([['code_start', { step: 1, code: 'do_work()' }], terminal])
    await panel.flush()
    assert.equal(panel.runs().at(-1).codeBlocks[0].status, 'error')
  })
}

test('old failed execution statuses load as errors from persisted history', async t => {
  const panel = await mount(t, [{ ...original, metadata: {
    code_blocks: [{ step: 1, code: 'old_work()', status: 'failed' }],
    execution_logs: [{ step: 1, output: 'Failed work', status: 'failed' }],
  } }])
  assert.equal(panel.runs().at(-1).codeBlocks[0].status, 'error')
  assert.equal(panel.runs().at(-1).executionLogs[0].status, 'error')
})

test('a poll started before a question event cannot erase its newer waiting state', async t => {
  let deferred = false
  const panel = await mount(t, [original], { defer: url => deferred && url === '/api/agent/active-runs' })
  deferred = true
  const stream = panel.regeneration()
  stream.stream([['sync', { run: { run_id: 'waiting-run', status: 'running' } }]], true)
  await panel.flush()
  deferred = true; panel.tick()
  const oldPoll = panel.calls.findLast(call => call.url === '/api/agent/active-runs')
  stream.emit('question_required', { run_id: 'waiting-run', question_id: 'new-question',
    questions: original.metadata.interactions[0].questions, remaining_seconds: 30 })
  await panel.flush()
  oldPoll.respond({ active_runs: {} }); await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'McpInputInbox').props.runId, 'waiting-run')
  assert.equal(panel.elements().find(element => element.type === 'AgentQuestionCard').props.question.status, 'pending')
  stream.emit('done', {}); stream.finish(); await panel.flush()
})

test('an old identity poll cannot reveal an input inbox in a changed identity', async t => {
  let deferred = false
  const panel = await mount(t, [original], { defer: url => deferred && url === '/api/agent/active-runs' })
  deferred = true; panel.tick()
  const oldPoll = panel.calls.findLast(call => call.url === '/api/agent/active-runs')
  panel.identity('replacement-identity')
  oldPoll.respond({ active_runs: { default_assistant: { run_id: 'old-identity-run', status: 'running' } } })
  await panel.flush()
  assert.equal(panel.elements().some(element => element.type === 'McpInputInbox'), false)
})

test('unmount aborts the pending chat reader without stopping the background run or writing stale UI', async t => {
  const panel = await mount(t)
  const pending = panel.send('Continue in the background')
  panel.unmount()
  pending.stream([['done', {}]])
  await panel.flush()
  assert.equal(pending.options.signal.aborted, true)
  assert.equal(panel.updatesAfterUnmount.length, 0)
  assert.equal(panel.calls.some(call => call.url.endsWith('/stop')), false)
})

test('a stream finishing after unmount cannot restart polling or refresh stale assets', async t => {
  const panel = await mount(t)
  const stream = panel.send('Background stream')
  stream.stream([['sync', { run: { run_id: 'unmounted-run', status: 'running' } }]], true)
  await panel.flush()
  panel.unmount()
  const reads = panel.calls.length
  stream.emit('done', {}); stream.finish(); await panel.flush()
  assert.equal(panel.updatesAfterUnmount.length, 0)
  assert.equal(panel.calls.length, reads)
})

test('initial history arriving after a submitted task cannot erase that task', async t => {
  const panel = await mount(t, [original], { defer: url => url.endsWith('/history?limit=30') })
  const history = panel.calls.find(call => call.url.endsWith('/history?limit=30'))
  const chat = panel.send('A task submitted while history is loading')
  assert.ok(chat, 'This branch currently accepts submission during initial history loading')
  history.respond({ history: [original], total: 1 })
  await panel.flush()
  chat.stream([['message', { content: 'The new task result' }], ['done', {}]])
  await panel.flush()
  assert.ok(panel.content().includes('The new task result'))
})

test('a history response from an earlier identity cannot render in the current identity', async t => {
  const panel = await mount(t, [original], { defer: url => url.endsWith('/history?limit=30') })
  const history = panel.calls.find(call => call.url.endsWith('/history?limit=30'))
  history.headers()
  await panel.flush() // Headers were accepted before the identity changed; the JSON body is still loading.
  panel.identity('replacement-identity')
  history.finishJson({ history: [{ ...original, content: 'Private answer from earlier identity' }], total: 1 })
  await panel.flush()
  assert.equal(panel.content().includes('Private answer from earlier identity'), false)
})

test('a rejected history deletion preserves messages and never announces success', async t => {
  const panel = await mount(t)
  panel.elements().find(element => element.props.title === '清空聊天记录').props.onClick(); panel.render()
  panel.calls.findLast(call => call.method === 'DELETE').respond({ detail: 'History deletion denied' }, 403)
  await panel.flush()
  assert.deepEqual(panel.content(), [original.content])
  assert.equal(panel.toasts.at(-1).type, 'error')
})

async function waitForQuestion(panel, id) {
  const stream = panel.send(`Interview ${id}`)
  stream.stream([['question_required', { run_id: `run-${id}`, question_id: id,
    questions: [{ id: 'q1', question: 'Choose?', options: [{ label: 'A' }, { label: 'B' }] }],
    timeout_seconds: 120,
  }]], true)
  await panel.flush()
  return panel.elements().find(element => element.type === 'AgentQuestionCard'
    && element.props.question.question_id === id)
}

test('an earlier question response cannot clear the busy state of another bot question', async t => {
  const panel = await mount(t)
  const alpha = await waitForQuestion(panel, 'alpha-question')
  alpha.props.onSubmit([{ question_id: 'q1', selected: ['A'] }]); panel.render()
  const old = panel.calls.findLast(call => call.url.includes('/questions/'))
  panel.switchBot('Synthetic Beta'); await panel.flush()
  const beta = await waitForQuestion(panel, 'beta-question')
  beta.props.onSubmit([{ question_id: 'q1', selected: ['B'] }]); panel.render()
  old.respond({ detail: 'Alpha question already closed' }, 409)
  await panel.flush()
  assert.equal(panel.toasts.some(toast => toast.message.includes('Alpha')), false)
  assert.equal(panel.elements().find(element => element.type === 'AgentQuestionCard'
    && element.props.question.question_id === 'beta-question').props.isSubmitting, true)
})

test('question responses after unmount never write component state or global notices', async t => {
  const panel = await mount(t)
  const card = await waitForQuestion(panel, 'unmounted-question')
  card.props.onSkip(); panel.render()
  const request = panel.calls.findLast(call => call.url.includes('/questions/'))
  panel.unmount()
  request.respond({ success: true })
  await panel.flush()
  assert.equal(panel.updatesAfterUnmount.length, 0)
  assert.equal(panel.toasts.length, 0)
})

test('a question card cannot submit twice while its first response is pending', async t => {
  const panel = await mount(t)
  const card = await waitForQuestion(panel, 'duplicate-question')
  card.props.onSkip()
  card.props.onSkip()
  panel.render()
  assert.equal(panel.calls.filter(call => call.url.includes('/questions/')).length, 1)
})

test('the composer cannot answer a question while history deletion is pending', async t => {
  const panel = await mount(t)
  await waitForQuestion(panel, 'clearing-question')
  panel.elements().find(element => element.props.title === '清空聊天记录').props.onClick(); panel.render()
  panel.send('A reply during history deletion')
  assert.equal(panel.calls.some(call => call.url.includes('/questions/')), false)
})

test('a late history page cannot restore messages after successful deletion', async t => {
  const panel = await mount(t, [original], { defer: url => url.includes('before_id='),
    response: (url, body) => url.endsWith('/history?limit=30') ? { ...body, has_more: true, total: 2 } : body })
  panel.elements().find(element => element.type === 'button'
    && panel.elements(element).some(child => child.type === 'span'
      && child.props.children === '向上滑动或点击加载更早历史')).props.onClick()
  panel.render()
  const page = panel.calls.findLast(call => call.url.includes('before_id='))
  panel.elements().find(element => element.props.title === '清空聊天记录').props.onClick(); panel.render()
  panel.calls.findLast(call => call.method === 'DELETE').respond({ success: true })
  await panel.flush()
  page.respond({ history: [{ ...original, id: 'earlier', content: 'Earlier deleted answer' }], total: 2 })
  await panel.flush()
  assert.deepEqual(panel.content(), [])
})

test('an accepted reply from a previous bot cannot erase the next bot draft', async t => {
  const panel = await mount(t)
  await waitForQuestion(panel, 'reply-question')
  panel.send('Alpha reply')
  const request = panel.calls.findLast(call => call.url.includes('/questions/'))
  panel.switchBot('Synthetic Beta'); await panel.flush()
  panel.draft('Beta draft to preserve')
  request.respond({ success: true }); await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, 'Beta draft to preserve')
})

test('an approval response after unmount cannot update state or show a success notice', async t => {
  const panel = await mount(t)
  const stream = panel.send('Synthetic gated task')
  stream.stream([['approval_required', { approval_id: 'unmounted-approval', run_id: 'approval-run',
    tool_name: 'synthetic_mutation', status: 'pending' }]], true)
  await panel.flush()
  panel.elements().find(element => element.type === 'ConsentGateCard').props.onDecide('approve'); panel.render()
  const request = panel.calls.findLast(call => call.url.includes('/approvals/'))
  panel.unmount()
  request.respond({ success: true }); await panel.flush()
  assert.equal(panel.updatesAfterUnmount.length, 0)
  assert.equal(panel.toasts.length, 0)
})

test('an accepted reply preserves a newer draft typed while it was being submitted', async t => {
  const panel = await mount(t)
  await waitForQuestion(panel, 'draft-question')
  panel.send('My submitted reply')
  const request = panel.calls.findLast(call => call.url.includes('/questions/'))
  panel.draft('A newer draft')
  request.respond({ success: true }); await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, 'A newer draft')
  assert.equal(panel.elements().find(element => element.type === 'AgentQuestionCard'
    && element.props.question.question_id === 'draft-question').props.question.status, 'replied')
})

test('a double approval click sends one decision and a rejection leaves it retryable', async t => {
  const panel = await mount(t)
  const stream = panel.send('Synthetic approval task')
  stream.stream([['approval_required', { approval_id: 'duplicate-approval', run_id: 'approval-run', status: 'pending' }]], true)
  await panel.flush()
  const card = panel.elements().find(element => element.type === 'ConsentGateCard')
  card.props.onDecide('approve'); card.props.onDecide('approve'); panel.render()
  assert.equal(panel.calls.filter(call => call.url.includes('/approvals/')).length, 1)
  panel.calls.findLast(call => call.url.includes('/approvals/')).respond({ detail: 'Approval forbidden' }, 403)
  await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'ConsentGateCard').props.isResolving, false)
  assert.equal(panel.toasts.at(-1).type, 'error')
})

test('rejected deletion preserves a live question, its draft and the continuing stream', async t => {
  const panel = await mount(t)
  await waitForQuestion(panel, 'preserved-question')
  const stream = panel.calls.findLast(call => call.url.endsWith('/chat'))
  panel.draft('Answer draft')
  panel.elements().find(element => element.props.title === '清空聊天记录').props.onClick(); panel.render()
  panel.calls.findLast(call => call.method === 'DELETE').respond({ detail: 'Deletion denied' }, 403)
  await panel.flush()
  assert.equal(stream.options.signal.aborted, false)
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, 'Answer draft')
  assert.equal(panel.elements().find(element => element.type === 'AgentQuestionCard'
    && element.props.question.question_id === 'preserved-question').props.question.status, 'pending')
  stream.emit('message', { content: 'Stream remains attached' }); await panel.flush()
  assert.ok(panel.content().includes('Stream remains attached'))
})

test('accepted deletion invalidates the live reader before any late SSE can restore messages', async t => {
  const panel = await mount(t)
  const stream = panel.send('Synthetic task to clear')
  stream.stream([['message', { content: 'Partial result' }]], true); await panel.flush()
  panel.elements().find(element => element.props.title === '清空聊天记录').props.onClick(); panel.render()
  panel.calls.findLast(call => call.method === 'DELETE').respond({ success: true }); await panel.flush()
  stream.emit('message', { content: 'Deleted result must stay hidden' }); stream.emit('done', {}); stream.finish()
  await panel.flush()
  assert.equal(stream.options.signal.aborted, true)
  assert.deepEqual(panel.content(), [])
})

test('a deletion accepted for the earlier bot cannot clear the new bot answer', async t => {
  const panel = await mount(t)
  panel.elements().find(element => element.props.title === '清空聊天记录').props.onClick(); panel.render()
  const request = panel.calls.findLast(call => call.method === 'DELETE')
  panel.switchBot('Synthetic Beta'); await panel.flush()
  panel.send('Beta task').stream([['message', { content: 'Beta answer' }], ['done', {}]])
  await panel.flush()
  request.respond({ success: true }); await panel.flush()
  assert.equal(request.options.signal.aborted, true)
  assert.ok(panel.content().includes('Beta answer'))
  assert.equal(panel.toasts.some(toast => toast.message === '会话已清空'), false)
})

test('the delayed last-turn history refresh preserves uploaded attachments', async t => {
  const user = { id: 'user-with-file', role: 'user', content: 'Analyze the uploaded file', metadata: {
    attachments: [{ id: 'file-1', name: 'audit-input.csv', category: 'document', type: 'csv', size: 24,
      url: '/api/agent/bots/default_assistant/uploads/audit-input.csv' }],
  } }
  const panel = await mount(t, [user], { defer: url => url.endsWith('/history') })
  assert.ok(panel.elements().some(element => element.type === 'a' && element.props.download === 'audit-input.csv'))
  panel.tick()
  panel.calls.findLast(call => call.url.endsWith('/history')).respond({ history: [user, original], total: 2 })
  await panel.flush()
  assert.ok(panel.content().includes(original.content))
  assert.ok(panel.elements().some(element => element.type === 'a' && element.props.download === 'audit-input.csv'),
    'Completing the last turn must retain its original uploaded file')
})

test('a detached interview recovers its final result and timeout card without another send', async t => {
  let persisted = [original]
  const panel = await mount(t, persisted, { response(url, body) {
    return url.includes('/history') ? { history: persisted, total: persisted.length } : body
  } })
  const request = panel.send('Interview interrupted by the network')
  request.stream([['sync', { run: { run_id: 'detached-interview', status: 'running' } }],
    ['question_required', { run_id: 'detached-interview', question_id: 'detached-question',
      questions: original.metadata.interactions[0].questions, remaining_seconds: 10 }]], true)
  await panel.flush()
  persisted = [...persisted, { id: 'detached-user', role: 'user', content: 'Interview interrupted by the network' },
    { id: 'detached-result', role: 'assistant', content: 'The server finished while the reader was disconnected',
      metadata: { interactions: [{ ...original.metadata.interactions[0], question_id: 'detached-question' }] } }]
  request.finish(); await panel.flush()
  panel.tick(); await panel.flush()
  assert.ok(panel.content().includes(persisted.at(-1).content), 'Polling must recover the persisted result after SSE EOF')
  const card = panel.elements().find(element => element.type === 'AgentQuestionCard'
    && element.props.question.question_id === 'detached-question')
  assert.equal(card.props.question.status, 'timeout')
  assert.equal(card.props.canAnswerLater, true)
  assert.equal(panel.calls.filter(call => call.url.endsWith('/chat') && call.method === 'POST').length, 1)
})

test('a replaced run between snapshot and attach cannot put its answer under the previous task', async t => {
  let current = { run_id: 'snapshot-run', assistant_msg_id: 'snapshot-assistant', status: 'running',
    user_message: 'Task visible in the earlier snapshot', content: 'Earlier partial answer' }
  const panel = await mount(t, [original], { defer: url => url.endsWith('/chat/stream'), response(url, body) {
    if (url.endsWith('/active-run')) return { has_active_run: true, run: current }
    return body
  } })
  const attach = panel.calls.findLast(call => call.url.includes('/chat/stream'))
  current = { run_id: 'replacement-run', assistant_msg_id: 'replacement-assistant', status: 'running',
    user_message: 'A different task started in another tab', content: 'Replacement answer' }
  attach.stream([['sync', { run: current }], ['done', { message_id: 'replacement-result' }]])
  await panel.flush()
  const earlier = panel.elements().find(element => element.key === 'snapshot-assistant')
  assert.ok(!panel.elements(earlier).some(element => element.type === 'MarkdownView'
    && element.props.content === 'Replacement answer'), 'A new run must never overwrite the earlier task answer')
  panel.tick(); await panel.flush()
  const replacement = panel.calls.findLast(call => call.url.includes('/chat/stream'))
  assert.notEqual(replacement, attach)
  replacement.stream([['sync', { run: current }], ['done', { message_id: 'replacement-result' }]])
  await panel.flush()
  assert.ok(panel.content().includes('Replacement answer'))
  assert.ok(panel.elements().some(element => element.type === 'span'
    && [element.props.children].flat().includes(current.user_message)))
})

test('a failed active-run lookup cannot erase a known background task or permit a replacement send', async t => {
  const run = { run_id: 'known-background-run', status: 'running', user_message: 'Keep this running' }
  const panel = await mount(t, [original], { defer: (url, calls) => url.endsWith('/active-run')
    || url === '/api/agent/active-runs' && calls.filter(call => call.url === url).length > 1, response(url, body) {
    return url === '/api/agent/active-runs' ? { active_runs: { default_assistant: run } } : body
  } })
  panel.calls.findLast(call => call.url.endsWith('/active-run')).respond({ detail: 'Temporary failure' }, 503)
  await panel.flush()
  assert.ok(panel.elements().filter(element => element.type === 'button' && element.props.title === '重新生成回答')
    .every(element => element.props.disabled))
  panel.send('Must not replace the existing task')
  assert.equal(panel.calls.filter(call => call.url.endsWith('/chat') && call.method === 'POST').length, 0)
  assert.equal(panel.elements().find(element => element.type === 'McpInputInbox').props.runId, run.run_id)
})

for (const terminal of ['stop', 'done', 'error', 'sync']) {
  test(`${terminal} closes an unresolved approval instead of offering authorization for a finished task`, async t => {
    const panel = await mount(t)
    const request = panel.send('Synthetic approval lifecycle')
    request.stream([['approval_required', { approval_id: 'closing-approval', api_path: '/synthetic/high-risk' }]], true)
    await panel.flush()
    assert.ok(panel.elements().some(element => element.type === 'ConsentGateCard' && !element.props.approval.decision))
    if (terminal === 'stop') {
      panel.elements().find(element => element.type === 'button'
        && panel.elements(element).some(child => child.type === 'span' && child.props.children === '停止')).props.onClick()
      panel.calls.findLast(call => call.url.endsWith('/stop')).respond({ success: true })
    } else if (terminal === 'sync') {
      request.emit('sync', { run: { status: 'stopped', pending_approval: null } })
    } else {
      request.emit(terminal, terminal === 'error' ? { error: 'Synthetic failure' } : {})
    }
    request.finish(); await panel.flush()
    assert.equal(panel.elements().some(element => element.type === 'ConsentGateCard' && !element.props.approval.decision), false)
  })
}

test('polling a task started in another tab restores its actual interview and attaches once', async t => {
  let remote
  const panel = await mount(t, [original], { defer: url => url.endsWith('/chat/stream'), response(url, body) {
    if (url === '/api/agent/active-runs') return { active_runs: remote ? { default_assistant: remote } : {} }
    if (url.endsWith('/active-run') && remote) return { has_active_run: true, run: remote }
    return body
  } })
  remote = { run_id: 'another-tab', assistant_msg_id: 'another-tab-assistant', status: 'running',
    user_message: 'The interview from another tab', stream_status: 'waiting_input',
    pending_question: { run_id: 'another-tab', question_id: 'remote-question',
      questions: original.metadata.interactions[0].questions, remaining_seconds: 20 } }
  panel.tick(); await panel.flush()
  panel.tick(); await panel.flush()
  const attachments = panel.calls.filter(call => call.url.endsWith('/chat/stream'))
  assert.equal(attachments.length, 1)
  const card = panel.elements().find(element => element.type === 'AgentQuestionCard'
    && element.props.question.question_id === 'remote-question')
  assert.equal(card.props.question.status, 'pending')
  assert.equal(card.props.question.run_id, 'another-tab')
  attachments[0].stream([['sync', { run: remote }]], true)
  await panel.flush()
  panel.tick(); await panel.flush()
  assert.equal(panel.calls.filter(call => call.url.endsWith('/chat/stream')).length, 1,
    'Healthy streaming must not be replaced by every poll')
})

test('recovery never starts concurrent history reads while the prior recovery is still pending', async t => {
  let recovering = false
  const panel = await mount(t, [original], { defer: url => recovering && url.endsWith('/history?limit=30') })
  const request = panel.send('Slow recovery')
  request.stream([['sync', { run: { run_id: 'slow-recovery', status: 'running' } }]])
  await panel.flush()
  recovering = true
  panel.tick(); await panel.flush()
  const pending = panel.calls.findLast(call => call.url.endsWith('/history?limit=30'))
  const count = panel.calls.filter(call => call.url.endsWith('/history?limit=30')).length
  for (let i = 0; i < 3; i++) { panel.tick(); await panel.flush() }
  assert.equal(panel.calls.filter(call => call.url.endsWith('/history?limit=30')).length, count)
  pending.respond({ history: [original], total: 1 }); await panel.flush()
})

for (const action of ['switch', 'unmount', 'clear']) {
  test(`${action} invalidates an already scheduled stream recovery`, async t => {
    const panel = await mount(t)
    panel.send('Disconnected task').stream([['sync', { run: { run_id: 'scheduled-recovery', status: 'running' } }]])
    await panel.flush()
    if (action === 'switch') { panel.switchBot('Synthetic Beta'); await panel.flush() }
    else if (action === 'unmount') panel.unmount()
    else {
      panel.elements().find(element => element.props.title === '清空聊天记录').props.onClick()
      panel.calls.findLast(call => call.method === 'DELETE').respond({ success: true }); await panel.flush()
    }
    const alphaHistoryReads = panel.calls.filter(call => call.url === '/api/agent/bots/default_assistant/history?limit=30').length
    panel.tick(); await panel.flush()
    assert.equal(panel.calls.filter(call => call.url === '/api/agent/bots/default_assistant/history?limit=30').length, alphaHistoryReads)
    assert.equal(panel.updatesAfterUnmount.length, 0)
  })
}

test('a normal terminal event preserves a decided approval and schedules no recovery', async t => {
  const panel = await mount(t)
  panel.send('A normally completed approval').stream([
    ['approval_required', { approval_id: 'decided-approval', api_path: '/synthetic/high-risk' }],
    ['approval_resolved', { approval_id: 'decided-approval', decision: 'approve' }],
    ['done', {}],
  ])
  await panel.flush()
  const count = panel.calls.filter(call => call.url.includes('/history')).length
  panel.tick(); await panel.flush()
  assert.equal(panel.calls.filter(call => call.url.includes('/history')).length, count)
  assert.equal(panel.elements().find(element => element.type === 'ConsentGateCard').props.approval.decision, 'approve')
})

test('stopping a detached interview closes its card even when no local message is streaming', async t => {
  const run = { run_id: 'detached-stop', status: 'running', stream_status: 'waiting_input' }
  let running = false
  const panel = await mount(t, [original], { response(url, body) {
    return url === '/api/agent/active-runs' && running ? { active_runs: { default_assistant: run } } : body
  } })
  const request = panel.send('Detached interview to stop')
  running = true
  request.stream([['sync', { run }],
    ['question_required', { run_id: run.run_id, question_id: 'detached-stop-question',
      questions: original.metadata.interactions[0].questions, remaining_seconds: 10 }]])
  await panel.flush()
  panel.elements().find(element => element.type === 'button'
    && panel.elements(element).some(child => child.type === 'span' && child.props.children === '停止')).props.onClick()
  panel.calls.findLast(call => call.url.endsWith('/stop')).respond({ success: true })
  await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'AgentQuestionCard'
    && element.props.question.question_id === 'detached-stop-question').props.question.status, 'cancelled')
})

for (const outcome of ['rejected', 'network-error']) {
  for (const action of ['switch', 'unmount']) {
    test(`${outcome} upload from an abandoned view cannot show a stale notice after ${action}`, async t => {
      const panel = await mount(t)
      const fileInput = panel.elements().find(element => element.type === 'input' && element.props.type === 'file'
        && typeof element.props.onChange === 'function')
      fileInput.props.onChange({ target: { files: [new File(['synthetic'], 'earlier-view.txt', { type: 'text/plain' })] } })
      panel.render()
      const upload = panel.calls.findLast(call => call.url.endsWith('/upload'))
      assert.ok(upload, 'The actual upload handler must reach the deferred fetch')
      if (action === 'switch') { panel.switchBot('Synthetic Beta'); await panel.flush() }
      else panel.unmount()
      if (outcome === 'rejected') upload.respond({ detail: 'Synthetic rejection' }, 403)
      else upload.reject()
      await panel.flush()
      assert.equal(panel.toasts.length, 0)
      assert.equal(panel.updatesAfterUnmount.length, 0)
    })
  }
}

for (const outcome of ['accepted', 'network-error']) {
  test(`${outcome} image upload transfers or releases exactly its own local preview`, async t => {
    const revoked = []
    t.mock.method(URL, 'createObjectURL', () => 'blob:fourth-upload-preview')
    t.mock.method(URL, 'revokeObjectURL', value => revoked.push(value))
    const panel = await mount(t)
    panel.elements().find(element => element.type === 'input' && element.props.type === 'file'
      && typeof element.props.onChange === 'function').props.onChange({
      target: { files: [new File(['synthetic-image'], 'preview.png', { type: 'image/png' })] },
    })
    panel.render()
    const upload = panel.calls.findLast(call => call.url.endsWith('/upload'))
    if (outcome === 'accepted') upload.respond({ file: { id: 'image-id', name: 'preview.png', type: 'image', size: 12 } })
    else upload.reject()
    await panel.flush()
    if (outcome === 'accepted') {
      assert.equal(revoked.length, 0, 'A successfully attached preview must remain available')
      const chat = panel.send('Analyze the image')
      assert.equal(JSON.parse(chat.options.body).attachments[0].data_url, 'blob:fourth-upload-preview')
      chat.stream([['done', {}]]); await panel.flush()
    } else {
      assert.deepEqual(revoked, ['blob:fourth-upload-preview'])
      assert.equal(panel.toasts.at(-1).type, 'error', 'A current-view failure must still be reported')
    }
  })
}

test('recovering a disconnected task preserves a newer unsent image preview and draft', async t => {
  const revoked = []
  t.mock.method(URL, 'createObjectURL', () => 'blob:recovery-draft-image')
  t.mock.method(URL, 'revokeObjectURL', value => revoked.push(value))
  const panel = await mount(t)
  panel.send('Disconnected background task').stream([['sync', { run: { run_id: 'draft-recovery', status: 'running' } }]])
  await panel.flush()
  panel.elements().find(element => element.type === 'input' && element.props.type === 'file'
    && typeof element.props.onChange === 'function').props.onChange({
    target: { files: [new File(['image'], 'next-message.png', { type: 'image/png' })] },
  })
  panel.calls.findLast(call => call.url.endsWith('/upload')).respond({ file: { id: 'next-image', name: 'next-message.png', type: 'image', size: 5 } })
  await panel.flush()
  panel.draft('A new draft written after the disconnection')
  panel.tick(); await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, 'A new draft written after the disconnection')
  assert.equal(revoked.includes('blob:recovery-draft-image'), false, 'History synchronization must retain an unsent draft preview')
})
