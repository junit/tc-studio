/** Real AgentPanel handlers, real SSE decoder and question helpers; synthetic network and child views. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { setImmediate as nextTurn } from 'node:timers/promises'
import * as defaults from '../src/lib/defaults.ts'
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
  const animationFrames = []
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
    memo: component => component,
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
    ['@/stores/apiStore', { CLOUD_SERVICES: [], useApiStore: select => select({ apis: [], cloudServices: [], activeServiceId: 'im', showToast: toast => toasts.push(toast) }) }],
    ['@/lib/auth', { getAccessToken: () => identity }],
    ['@/lib/defaults', defaults], ['@/lib/agent-questions', questions], ['@/lib/slash-commands', commands], ['@/lib/sse', sse],
    ['@/lib/http', { extractApiError: async (_res, fallback) => fallback || 'error' }],
    ['@/lib/clipboard', { copyText: async () => true }],
    ['@/components/common/LazyBoundary', { LazyBoundary: 'LazyBoundary', lazyComponent: () => 'LazyComponent' }],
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
    requestAnimationFrame: callback => animationFrames.push(callback),
    setTimeout: callback => timer(callback), clearTimeout: id => timers.delete(id),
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
      else if (url.endsWith('/approvals')) body = { success: true, approvals: [] }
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
  async function flush() {
    for (let iteration = 0; iteration < 3; iteration++) {
      await nextTurn()
      render()
      for (const callback of animationFrames.splice(0)) callback()
    }
    render()
  }
  function elements(node = tree) {
    if (!node || typeof node !== 'object') return []
    if (typeof node.type === 'function') return elements(node.type(node.props))
    return [node, ...[node.props?.children].flat(Infinity)
      .filter(child => child && typeof child === 'object').flatMap(child => elements(child))]
  }
  function button(title) {
    const matches = elements().filter(element => element.type === 'button' && element.props.title === title)
    assert.equal(matches.length, 1, `Expected one button titled ${title}`)
    return matches[0]
  }
  function content() { return elements().filter(element => element.type === 'MarkdownView').map(element => element.props.content) }
  function messageViewport(scrollHeight, messageOffset = () => 0) {
    const viewport = () => elements().find(element => element.props.onScroll && element.props.onWheel)
    let scrollTop = 0
    const message = {
      getBoundingClientRect() {
        const top = messageOffset() - scrollTop
        return { top, bottom: top + 100 }
      },
    }
    const container = {
      clientHeight: 400,
      get scrollHeight() { return scrollHeight() },
      get scrollTop() { return scrollTop },
      set scrollTop(top) { scrollTop = Math.max(0, Math.min(top, this.scrollHeight - this.clientHeight)) },
      getBoundingClientRect() { return { top: 0, bottom: this.clientHeight } },
      querySelectorAll: () => [message],
      contains: node => node === message,
    }
    viewport().props.ref.current = container
    return {
      container,
      scrollTo(top) { container.scrollTop = top; viewport().props.onScroll(); render() },
      wheel(deltaY) { viewport().props.onWheel({ deltaY }); render() },
    }
  }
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
  return { calls, toasts, flush, render, elements, button, content, messageViewport, regeneration, send, draft, switchBot, tick, unmount, updatesAfterUnmount,
    identity: value => { identity = value },
    runs: () => elements().filter(element => element.type === 'AgentExecutionRun').map(element => element.props.run),
  }
}

test('the asset drawer opens the current bot tabs and reloads files and knowledge on selection', async t => {
  const panel = await mount(t)
  const settings = panel.elements().find(element => element.props.title === '智能体设置与资产')
  assert.ok(settings)
  settings.props.onClick()
  panel.render()
  assert.equal(panel.elements().find(element => element.type === 'AgentPromptTab').key, 'default_assistant')

  const select = (title, tabType, endpoint) => {
    const previousRequests = panel.calls.filter(call => call.url === endpoint).length
    panel.button(title).props.onClick()
    panel.render()
    assert.equal(panel.calls.filter(call => call.url === endpoint).length, previousRequests + 1)
    assert.ok(panel.elements().some(element => element.type === tabType))
    assert.ok(!panel.elements().some(element => element.type === 'AgentPromptTab'))
  }
  select('查看与管理该智能体处理过的所有文件与产出物', 'AgentFilesTab', '/api/agent/bots/default_assistant/files')
  select('挂载业务规范文档与排障手册 (Lightweight RAG)', 'AgentKnowledgeTab', '/api/agent/bots/default_assistant/knowledge/docs')
  panel.button('关闭设置').props.onClick()
  await panel.flush()
  assert.ok(!panel.elements().some(element => element.type === 'AgentKnowledgeTab'))
})

test('Enter confirms composition without selecting a command or submitting chat', async t => {
  const skill = { id: 'skill:summary', kind: 'skill', asset_id: 'summary', name: 'Summary', description: '',
    token: '/summary', version: 'v1', arguments: [] }
  const panel = await mount(t, [original], {
    response: (url, body) => url.endsWith('/commands') ? { commands: [skill] } : body,
  })
  const textarea = () => panel.elements().find(element => element.type === 'textarea')
  const press = ({ isComposing = false, shiftKey = false } = {}) => {
    let prevented = false
    textarea().props.onKeyDown({ key: 'Enter', shiftKey, nativeEvent: { isComposing }, preventDefault: () => { prevented = true } })
    panel.render()
    return prevented
  }
  panel.draft('/sum')
  assert.equal(press({ isComposing: true }), false)
  assert.equal(textarea().props.value, '/sum')
  assert.equal(press(), true)
  assert.equal(textarea().props.value, '/summary ')

  panel.draft('中文输入')
  assert.equal(press({ isComposing: true }), false)
  assert.equal(press({ shiftKey: true }), false)
  assert.equal(panel.calls.filter(call => call.method === 'POST').length, 0)
  assert.equal(press(), true)
  const request = panel.calls.find(call => call.url.endsWith('/chat') && call.method === 'POST')
  assert.equal(JSON.parse(request.options.body).message, '中文输入')
  request.stream([['done', {}]])
  await panel.flush()
})

test('switching bots discards a late command catalog and submits the current command version', async t => {
  const panel = await mount(t, [original], { defer: url => url.endsWith('/commands') })
  const oldRequest = panel.calls.findLast(call => call.url === '/api/agent/bots/default_assistant/commands')
  panel.switchBot('Synthetic Beta')
  assert.equal(oldRequest.options.signal.aborted, true)
  panel.draft('/syn')
  const slashMenu = () => panel.elements().find(element => element.type === 'SlashCommandMenu')
  assert.equal(slashMenu().props.loading, true)

  const skill = { id: 'skill:beta', kind: 'skill', asset_id: 'beta', name: 'Synthetic skill', description: '',
    token: '/synthetic', version: 'beta-v2', arguments: [] }
  const unrelated = { ...skill, id: 'skill:other', name: 'Other', token: '/other' }
  const betaRequest = panel.calls.findLast(call => call.url === '/api/agent/bots/beta/commands')
  betaRequest.respond({ commands: [skill, unrelated] })
  await panel.flush()
  oldRequest.respond({ commands: [{ ...skill, id: 'skill:alpha', version: 'alpha-v1' }] })
  await panel.flush()

  assert.equal(slashMenu().props.loading, false)
  assert.deepEqual(Array.from(slashMenu().props.commands, command => command.id), [skill.id])
  slashMenu().props.onSelect(slashMenu().props.commands[0])
  panel.render()
  assert.equal(panel.elements().find(element => element.type === 'SlashCommandSelection').props.command.version, skill.version)
  const request = panel.send('/synthetic details')
  assert.equal(request.url, '/api/agent/bots/beta/chat')
  assert.deepEqual(JSON.parse(request.options.body).command, { id: skill.id, version: skill.version, arguments: {} })
  request.stream([['done', {}]])
  await panel.flush()
})

test('mention suggestions match bot name, ID and description and insert the selected name', async t => {
  const panel = await mount(t, [original], {
    response: (url, body) => url === '/api/agent/bots'
      ? { bots: [bots[0], { ...bots[1], id: 'beta-worker', description: 'Audit checks' }] }
      : body,
  })
  const mentionOptions = () => {
    const dropdown = panel.elements().find(element => element.props.ref
      && panel.elements(element).some(child => child.props.children === '协同指挥智能体'))
    assert.ok(dropdown)
    return panel.elements(dropdown).filter(element => element.type === 'button')
  }
  for (const query of ['@BETA', '@worker', '@audit']) {
    panel.draft(query)
    const options = mentionOptions()
    assert.equal(options.length, 1)
    assert.equal(options[0].key, 'beta-worker')
  }
  mentionOptions()[0].props.onClick()
  panel.render()
  assert.equal(panel.elements().find(element => element.type === 'textarea').props.value, '@Synthetic Beta ')
})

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

test('scrolling near the top loads one earlier page and preserves the reading position', async t => {
  const older = { ...original, id: 'older', content: 'Earlier answer' }
  const panel = await mount(t, [{ ...original, id: 'current/answer' }], {
    defer: url => url.includes('before_id='),
    response: (url, body) => url.endsWith('/history?limit=30') ? { ...body, has_more: true, total: 2 } : body,
  })
  const hasEarlierMessage = () => panel.content().includes(older.content)
  const viewport = panel.messageViewport(
    () => hasEarlierMessage() ? 1300 : 1000,
    () => hasEarlierMessage() ? 290 : 20,
  )
  viewport.scrollTo(600)
  viewport.wheel(-80)
  viewport.scrollTo(60)
  viewport.scrollTo(35)
  const pages = panel.calls.filter(call => call.url.includes('before_id='))
  assert.equal(pages.length, 1)
  assert.equal(pages[0].url, '/api/agent/bots/default_assistant/history?limit=20&before_id=current%2Fanswer')

  pages[0].respond({ history: [older], total: 2, has_more: false })
  await panel.flush()
  assert.deepEqual(panel.content(), [older.content, original.content])
  assert.equal(viewport.container.scrollTop, 305)
  assert.ok(panel.elements().some(element => element.type === 'span'
    && [element.props.children].flat().join('') === '已展示全部历史会话（共 2 条记录）'))
  viewport.scrollTo(0)
  assert.equal(panel.calls.filter(call => call.url.includes('before_id=')).length, 1)
})

test('reading history pauses stream following and jumping to the latest restores it', async t => {
  const panel = await mount(t)
  let height = 1000
  const viewport = panel.messageViewport(() => height)
  const stream = panel.send()
  await panel.flush()
  assert.equal(viewport.container.scrollTop, 600)
  viewport.wheel(-80)
  viewport.scrollTo(300)

  height = 1200
  stream.stream([['chunk', { delta: 'First stream update' }]], true)
  await panel.flush()
  assert.equal(viewport.container.scrollTop, 300)
  const jumpToLatest = panel.elements().find(element => element.type === 'button'
    && panel.elements(element).some(child => child.props.children === '发现新内容，点击直达最新'))
  assert.ok(jumpToLatest)
  jumpToLatest.props.onClick()
  await panel.flush()
  assert.equal(viewport.container.scrollTop, 800)

  height = 1400
  stream.emit('chunk', { delta: ' Second stream update' })
  await panel.flush()
  assert.equal(viewport.container.scrollTop, 1000)
  stream.emit('done', {})
  stream.finish()
  await panel.flush()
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
  const hasAttachment = (elements) =>
    elements.some(element => [element.props?.children].flat(Infinity).includes('audit-input.csv'))
    && elements.some(element => element.type === 'button' && element.props?.title === '查看或下载文件')
  const panel = await mount(t, [user], {
    defer: (url, calls) => url.endsWith('/history?limit=30') && calls.filter(c => c.url.endsWith('/history?limit=30')).length > 1,
  })
  assert.ok(hasAttachment(panel.elements()))
  panel.send('Follow up').stream([['message', { content: 'Interim' }]])
  await panel.flush()
  panel.tick()
  panel.calls.findLast(call => call.url.endsWith('/history?limit=30')).respond({ history: [user, original], total: 2 })
  await panel.flush()
  assert.ok(panel.content().includes(original.content))
  assert.ok(hasAttachment(panel.elements()),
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

test('Option 2 suspended approval stays clickable after done and attaches resumed stream on approve', async t => {
  const panel = await mount(t, [original], {
    defer: url => url.endsWith('/chat/stream'),
  })
  const chat = panel.send('Run high risk op')
  chat.stream([
    ['approval_required', { approval_id: 'appr-opt2-1', api_path: 'ForbidLiveStream', target_summary: 'Stream s1', durable: true }],
    ['approval_resolved', { approval_id: 'appr-opt2-1', decision: 'suspended', durable: true, expires_at: Math.floor(Date.now() / 1000) + 3600 }],
    ['content', { content: '已转为持久化审批等待。' }],
    ['done', { status: 'done' }],
  ])
  await panel.flush()

  const cardAfterDone = panel.elements().find(element => element.type === 'ConsentGateCard' && element.props.approval?.approval_id === 'appr-opt2-1')
  assert.ok(cardAfterDone, 'Suspended durable approval card must stay visible after done')
  assert.equal(cardAfterDone.props.approval.decision, 'suspended')

  cardAfterDone.props.onDecide('approve')
  panel.render()
  const approvalCall = panel.calls.findLast(call => call.url.endsWith('/approvals/appr-opt2-1'))
  assert.ok(approvalCall)
  approvalCall.respond({ success: true, approval_id: 'appr-opt2-1', decision: 'approve', mode: 'durable', resumed_run_id: 'run-resumed-1' })
  await panel.flush()

  const attachCall = panel.calls.findLast(call => call.url.endsWith('/chat/stream'))
  assert.ok(attachCall, 'Approving a suspended durable card with resumed_run_id must attach to /chat/stream')
  attachCall.stream([
    ['content', { content: '已完成异步续跑。' }],
    ['done', { status: 'done' }],
  ])
  await panel.flush()
})

test('reloading with persisted suspended approvals renders interactive ConsentGateCard', async t => {
  const panel = await mount(t, [original], {
    response(url, fallback) {
      if (url.endsWith('/approvals')) {
        return {
          success: true,
          approvals: [{
            approval_id: 'appr-reloaded-1',
            api_path: 'DropLiveStream',
            target_summary: 'Stream s2',
            durable: true,
            decision: 'suspended',
          }],
        }
      }
      return fallback
    },
  })
  await panel.flush()
  const card = panel.elements().find(element => element.type === 'ConsentGateCard' && element.props.approval?.approval_id === 'appr-reloaded-1')
  assert.ok(card, 'Durable approval loaded from /approvals must render in AgentPanel')
  assert.equal(card.props.approval.decision, 'suspended')
})

test('switching away from a streaming bot aborts its SSE/switch requests, flushes stale RAF safely, and loads the target running bot in parallel', async t => {
  const panel = await mount(t, [original], {
    defer: (url, list) =>
      (url.endsWith('/history?limit=30') || url.endsWith('/active-run') || url.endsWith('/chat/stream'))
      && list.some(c => c.url.includes('/bots/beta/')),
  })

  // 1. Start streaming on Bot A (default_assistant) with an un-flushed thought_chunk RAF.
  const chatA = panel.send('Bot A slow thinking')
  chatA.stream([
    ['sync', { run: { run_id: 'run-alpha-1', status: 'running', stream_status: 'thinking', user_message: 'Bot A slow thinking' } }],
    ['thought_chunk', { delta: 'ALPHA_STALE_THOUGHT' }],
  ], true)
  await nextTurn()

  // 2. While Bot A is streaming, switch directly to Bot B (Synthetic Beta).
  panel.switchBot('Synthetic Beta')
  assert.equal(chatA.options.signal.aborted, true, 'Switching bot must abort the active SSE stream of Bot A')

  // Both /history and /active-run for Bot B must be dispatched immediately in parallel (not sequentially).
  const betaHistory = panel.calls.findLast(call => call.url === '/api/agent/bots/beta/history?limit=30')
  const betaActiveRun = panel.calls.findLast(call => call.url === '/api/agent/bots/beta/active-run')
  assert.ok(betaHistory, 'Bot B history fetch must start immediately')
  assert.ok(betaActiveRun, 'Bot B active-run fetch must start in parallel with history')
  assert.ok(betaHistory.options.signal, 'Bot B history fetch must carry switch AbortSignal')
  assert.equal(betaHistory.options.signal, betaActiveRun.options.signal)

  // Should display loading feedback instead of jumping straight into a dead blank welcome or Bot A messages.
  assert.ok(!panel.content().some(text => String(text).includes('Original answer to preserve')))

  // Tick once while Bot B initial load is still in flight; recovery must NOT cancel/restart Bot B loadBotHistory.
  panel.tick()
  assert.equal(panel.calls.filter(call => call.url === '/api/agent/bots/beta/history?limit=30').length, 1)

  // Finish Bot B parallel history + active-run response (Bot B is also running in background).
  betaHistory.respond({
    history: [{ id: 'beta-u1', role: 'user', content: 'Bot B check', metadata: {} }],
    total: 1,
    has_more: false,
  })
  betaActiveRun.respond({
    has_active_run: true,
    run: {
      run_id: 'run-beta-1',
      bot_id: 'beta',
      status: 'running',
      stream_status: 'thinking',
      user_message: 'Bot B check',
      thought: 'BETA_OWN_THOUGHT',
      content: '',
      current_step: 1,
    },
  })
  await panel.flush()

  // Bot B attaches to its own SSE stream and displays its own run without any leaked Bot A state.
  const streamB = panel.calls.findLast(call => call.url === '/api/agent/bots/beta/chat/stream')
  assert.ok(streamB, 'Switching to a running target bot must attach to its /chat/stream')
  streamB.stream([
    ['chunk', { delta: 'BETA_FINAL_ANSWER' }],
    ['done', { status: 'done', message_id: 'beta-a1' }],
  ])
  await panel.flush()

  const betaTexts = panel.content().map(String)
  assert.ok(betaTexts.some(text => text.includes('BETA_FINAL_ANSWER')))
  assert.ok(!panel.elements().some(el => String(el.props?.thought || '').includes('ALPHA_STALE_THOUGHT')),
    'Pending RAF thought_chunk from Bot A must never leak into Bot B')
  assert.ok(panel.runs().some(run => String(run?.thought || '').includes('BETA_OWN_THOUGHT')),
    'Bot B stream run must display its own thought')
  assert.ok(panel.elements().some(el => el.type === 'h2' && JSON.stringify(el).includes('Synthetic Beta')),
    'Header must reflect Bot B after switching')

  // Switching away mid-flight cleanly aborts previous non-SSE switch fetches too.
  panel.switchBot('Synthetic Alpha')
  assert.equal(betaHistory.options.signal.aborted, true, 'Switching again must abort previous bot switch requests')
})

test('fetchActiveRuns polling does not stack concurrent in-flight /api/agent/active-runs requests', async t => {
  let deferred = false
  const panel = await mount(t, [original], {
    defer: url => deferred && url === '/api/agent/active-runs',
  })
  const baseline = panel.calls.filter(c => c.url === '/api/agent/active-runs').length
  assert.equal(baseline, 1, 'Initial mount should fire only one /api/agent/active-runs request')
  deferred = true
  panel.tick()
  assert.equal(panel.calls.filter(c => c.url === '/api/agent/active-runs').length, baseline + 1)
  const pendingPoll = panel.calls.findLast(c => c.url === '/api/agent/active-runs')

  // Additional interval ticks while pendingPoll is still in flight must NOT spawn stacked requests.
  panel.tick()
  panel.tick()
  assert.equal(panel.calls.filter(c => c.url === '/api/agent/active-runs').length, baseline + 1)

  pendingPoll.respond({ active_runs: {} })
  await panel.flush()

  // Once resolved, the next tick can poll normally again.
  panel.tick()
  assert.equal(panel.calls.filter(c => c.url === '/api/agent/active-runs').length, baseline + 2)
})

test('top bar quick mode switcher updates service_scope immediately without opening drawer', async t => {
  const customBeta = { ...bots[1], readonly_definition: false, service_scope: 'all', permissions: { can_edit_definition: true } }
  const panel = await mount(t, [original], {
    response: (url, body) => (url === '/api/agent/bots/beta' ? { bot: customBeta } : body),
  })

  panel.switchBot('Synthetic Beta')
  await panel.flush()

  const switcher = panel.elements().find(el => el.type === 'select' && el.props['aria-label'] === '即时切换能力模式')
  assert.ok(switcher, 'Header quick mode switcher must render for editable bots')
  assert.equal(switcher.props.value, 'all')

  let stopped = false
  const switchPromise = switcher.props.onChange({
    target: { value: 'none' },
    stopPropagation: () => { stopped = true },
  })
  panel.render()

  assert.equal(stopped, true, 'Switching mode must call stopPropagation so it does not toggle drawer')
  const putCall = panel.calls.findLast(call => call.url === '/api/agent/bots/beta' && call.method === 'PUT')
  assert.ok(putCall)
  assert.equal(JSON.parse(putCall.options.body).service_scope, 'none')

  putCall.respond({
    success: true,
    bot: {
      ...customBeta,
      service_scope: 'none',
      runtime_profile: {
        mode: 'lightweight',
        service_scope: 'none',
        uses_sandbox: false,
        cloud_enabled: false,
        delegation_enabled: false,
        script_skills_enabled: false,
        visible_services: [],
        visible_apis_count: 0,
      },
    },
  })
  await switchPromise
  await panel.flush()

  const updatedSwitcher = panel.elements().find(el => el.type === 'select' && el.props['aria-label'] === '即时切换能力模式')
  assert.equal(updatedSwitcher.props.value, 'none')
  assert.ok(!panel.content().some(text => String(text).includes('支持自然语言协同')),
    'Lightweight mode should hide the multi-agent delegation badge in header')
  assert.ok(panel.toasts.some(item => String(item.message).includes('轻量对话模式')))
})

test('initial hydration keeps loading state without flashing empty or welcome screens', async t => {
  const hasText = (panel, needle) => panel.elements().some(el =>
    [el.props?.children].flat(Infinity).some(child => typeof child === 'string' && child.includes(needle))
  )
  const panel = await mount(t, [original], {
    defer: url => url === '/api/agent/bots' || url.endsWith('/history?limit=30'),
  })

  assert.ok(hasText(panel, '正在加载当前智能体会话...'))
  assert.ok(panel.elements().some(el => el.props?.['aria-label'] === '正在加载智能体列表'))
  assert.equal(hasText(panel, '暂无智能体'), false)
  assert.equal(hasText(panel, '未找到匹配的智能体'), false)
  assert.equal(hasText(panel, '欢迎使用'), false)
  assert.equal(hasText(panel, '加载中...'), false)

  panel.calls.findLast(call => call.url === '/api/agent/bots').respond({ bots })
  await panel.flush()
  assert.ok(hasText(panel, '正在加载当前智能体会话...'))
  assert.equal(hasText(panel, '欢迎使用'), false)
  assert.equal(hasText(panel, '查看历史审批记录'), false)

  panel.calls.findLast(call => call.url.endsWith('/history?limit=30')).respond({ history: [original], total: 1, has_more: false })
  await panel.flush()
  assert.equal(hasText(panel, '正在加载当前智能体会话...'), false)
  assert.deepEqual(panel.content(), [original.content])
})

test('initial /api/auth/me hydration does not abort or duplicate /commands fetch', async t => {
  const panel = await mount(t, [original], {
    defer: url => url === '/api/auth/me' || url === '/api/agent/bots' || url.endsWith('/commands'),
  })
  panel.calls.findLast(call => call.url === '/api/agent/bots').respond({ bots })
  await panel.flush()

  const commandCalls = panel.calls.filter(call => call.url === '/api/agent/bots/default_assistant/commands')
  assert.equal(commandCalls.length, 1)
  assert.equal(commandCalls[0].options.signal.aborted, false)

  panel.calls.findLast(call => call.url === '/api/auth/me').respond({
    subject: 'alice',
    auth_mode: 'oidc',
    is_admin: false,
  })
  await panel.flush()

  assert.equal(commandCalls[0].options.signal.aborted, false,
    'Initial auth hydration must not abort the in-flight /commands request')
  assert.equal(
    panel.calls.filter(call => call.url === '/api/agent/bots/default_assistant/commands').length,
    1,
    'Initial auth hydration must not trigger a duplicate /commands fetch',
  )

  commandCalls[0].respond({ commands: [] })
  await panel.flush()
})

test('AgentPanel sidebar renders compact search and category dropdown without hardcoded IM or running option', async t => {
  const customBots = [
    { id: 'default_assistant', name: 'Synthetic Alpha', service_scope: 'all', is_default: true },
    { id: 'orders_helper', name: '订单追踪专家', service_scope: 'orders' },
    { id: 'chat_helper', name: '日常助手', service_scope: 'none' },
  ]
  const panel = await mount(t, [original], {
    response: (url, body) => {
      if (url === '/api/agent/bots') return { bots: customBots }
      if (url === '/api/agent/active-runs') {
        return { active_runs: { orders_helper: { run_id: 'r1', bot_id: 'orders_helper', status: 'running' } } }
      }
      return body
    },
  })

  const buttonTexts = () => panel.elements()
    .filter(el => el.type === 'button')
    .map(el => panel.elements(el)
      .flatMap(c => [c.props?.children].flat(Infinity))
      .filter(v => typeof v === 'string' || typeof v === 'number')
      .map(String)
      .join(''))

  // Category select has 全部 / 通用 / 轻量 / ORDERS, never IM and never a dynamic 运行中 option.
  const categorySelect = panel.elements().find(el => el.type === 'select' && el.props['aria-label'] === '按分类筛选智能体')
  assert.ok(categorySelect)
  const optionTexts = panel.elements(categorySelect)
    .filter(el => el.type === 'option')
    .map(el => [el.props?.children].flat(Infinity).map(String).join(''))
  assert.deepEqual(optionTexts, ['全部 (3)', '通用 (1)', '轻量 (1)', 'ORDERS (1)'])

  // Header shows running-count toggle without shifting the filter row; clicking filters to running bots.
  const runningToggle = panel.elements().find(el => el.type === 'button' && el.props['aria-label'] === '仅看运行中的智能体')
  assert.ok(runningToggle)
  runningToggle.props.onClick()
  panel.render()
  assert.ok(buttonTexts().some(txt => txt.includes('订单追踪专家')))
  assert.equal(buttonTexts().some(txt => txt.includes('日常助手')), false)
  runningToggle.props.onClick()
  panel.render()

  // Search filters list down and exposes reset button when empty.
  const searchInput = panel.elements().find(el => el.type === 'input' && el.props['aria-label'] === '搜索智能体')
  assert.ok(searchInput)
  searchInput.props.onChange({ target: { value: '订单' } })
  panel.render()
  assert.ok(buttonTexts().some(txt => txt.includes('订单追踪专家')))
  assert.equal(buttonTexts().some(txt => txt.includes('日常助手')), false)

  searchInput.props.onChange({ target: { value: '不存在的名称' } })
  panel.render()
  const resetBtn = panel.elements().find(el => el.type === 'button' && el.props.children === '重置筛选条件')
  assert.ok(resetBtn)
  resetBtn.props.onClick()
  panel.render()
  assert.ok(buttonTexts().some(txt => txt.includes('日常助手')))
})
