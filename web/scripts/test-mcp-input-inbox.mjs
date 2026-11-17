/**
 * Run: rtk proxy node web/scripts/test-mcp-input-inbox.mjs
 * Compiles the actual Inbox TSX in memory with existing Vite. Only its hooks,
 * child-card boundary, identity, network and clock are stubbed; no DOM, service,
 * real configuration or user data. Aborted fetches may deliberately finish late.
 */
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { setImmediate as nextTurn } from 'node:timers/promises'
import { test } from 'node:test'
import vm from 'node:vm'
import { build } from 'vite'

const componentPath = fileURLToPath(new URL('../src/components/panels/agent/McpInputInbox.tsx', import.meta.url))
const built = await build({
  configFile: false,
  root: fileURLToPath(new URL('../', import.meta.url)),
  publicDir: false,
  logLevel: 'silent',
  build: {
    write: false, emptyOutDir: false, minify: false, sourcemap: false,
    lib: { entry: componentPath, formats: ['cjs'] },
    rollupOptions: { external: (_id, importer) => Boolean(importer) },
  },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(bundle => bundle.output)
assert.equal(output.length, 1, 'Expected one component chunk, with no runtime imports bundled')
assert.equal(output[0].type, 'chunk')
const compiledComponent = new vm.Script(output[0].code, { filename: componentPath })
const request = (id, botId = 'synthetic-bot-a') => ({
  id, run_id: `run-${botId}`, bot_id: botId,
  asset_id: `asset-${botId}`, asset_name: '测试连接', message: '测试输入请求',
  mode: 'form', schema: { type: 'object', properties: {} }, expires_at: 2000000000, state: 'waiting',
})

function mountInbox(t, botId = 'synthetic-bot-a') {
  const hooks = [], effects = [], sent = [], timers = new Map()
  let props = { botId }, cursor = 0, dirty = true, mounted = true, tree
  let clock = 0, timerId = 0
  const identity = 'synthetic-inbox-test-identity'

  function hook(kind, initialize) {
    const index = cursor++
    if (!hooks[index]) hooks[index] = { kind, ...initialize() }
    assert.equal(hooks[index].kind, kind, 'Hook order changed')
    return hooks[index]
  }
  const react = {
    useState(initialValue) {
      const slot = hook('state', () => ({ value: typeof initialValue === 'function' ? initialValue() : initialValue }))
      return [slot.value, update => {
        assert.ok(mounted, 'A stale completion updated an unmounted component')
        const value = typeof update === 'function' ? update(slot.value) : update
        if (!Object.is(value, slot.value)) { slot.value = value; dirty = true }
      }]
    },
    useRef(initialValue) { return hook('ref', () => ({ current: initialValue })) },
    useEffect(effect, dependencies) {
      const slot = hook('effect', () => ({ dependencies: undefined, cleanup: undefined }))
      if (dependencies === undefined || slot.dependencies === undefined || dependencies.length !== slot.dependencies.length
        || dependencies.some((value, index) => !Object.is(value, slot.dependencies[index]))) {
        effects.push(() => { slot.cleanup?.(); slot.cleanup = effect() })
        slot.dependencies = dependencies?.slice()
      }
    },
  }
  const jsx = (type, elementProps) => ({ type, props: elementProps || {} })
  const modules = new Map([
    ['react', react], ['react/jsx-runtime', { jsx, jsxs: jsx, Fragment: Symbol('Fragment') }],
    ['@/lib/auth', { getAccessToken: () => identity }],
    ['./McpInputCard', { McpInputCard: 'McpInputCard' }],
  ])
  const exports = {}
  compiledComponent.runInNewContext({
    exports, module: { exports },
    require(id) { assert.ok(modules.has(id), `Unexpected runtime import: ${id}`); return modules.get(id) },
    AbortController,
    setTimeout(callback, delay) {
      assert.ok(Number.isFinite(delay) && delay >= 0, 'Expected a bounded polling delay')
      const id = ++timerId
      timers.set(id, { callback, at: clock + delay })
      return id
    },
    clearTimeout(id) { timers.delete(id) },
    fetch(url, options = {}) {
      return new Promise((resolve, reject) => {
        const call = { url, options, method: options.method || 'GET', settled: false }
        function settle(callback, value) {
          assert.ok(!call.settled, 'Fetch already settled')
          call.settled = true
          callback(value)
        }
        call.respond = (body = {}, status = 200) => settle(resolve, {
          ok: status >= 200 && status < 300, status,
          json: async () => structuredClone(body),
        })
        call.reject = (cause = new Error('synthetic network failure')) => settle(reject, cause)
        sent.push(call)
      })
    },
  })
  assert.equal(typeof exports.McpInputInbox, 'function')

  function render() {
    for (let iteration = 0; dirty || effects.length; iteration++) {
      assert.ok(iteration < 25, 'Component effects did not settle')
      dirty = false; cursor = 0
      tree = exports.McpInputInbox(props)
      while (effects.length) effects.shift()()
    }
  }
  async function flush() { await nextTurn(); if (mounted) render() }
  function elements(node = tree) {
    if (!node || typeof node !== 'object') return []
    return [node, ...[node.props.children].flat(Infinity)
      .filter(child => child && typeof child === 'object').flatMap(child => elements(child))]
  }
  function text(node) {
    if (node === undefined || node === null || typeof node === 'boolean') return ''
    if (Array.isArray(node)) return node.map(text).join(' ')
    return typeof node === 'object' ? text(node.props.children) : String(node)
  }
  const cards = () => elements().filter(element => element.type === 'McpInputCard')
  function card(id) {
    const matches = cards().filter(element => element.props.request.id === id)
    assert.equal(matches.length, 1, `Expected one visible request: ${id}`)
    return matches[0]
  }
  function unmount() {
    for (const slot of hooks) if (slot.kind === 'effect') { slot.cleanup?.(); slot.cleanup = undefined }
    mounted = false
    assert.equal(timers.size, 0, 'Polling timer leaked after unmount')
  }
  t.after(() => { if (mounted) unmount() })
  render()
  return {
    sent, flush, unmount,
    ids: () => cards().map(element => element.props.request.id),
    errors: () => elements().filter(element => element.props.role === 'status').map(element => text(element)),
    timerCount: () => timers.size,
    switchBot(value) { props = { botId: value }; dirty = true; render() },
    respond(id, action = 'accept', content = { value: 'synthetic answer' }) {
      return card(id).props.onRespond(id, action, content)
    },
    advance(milliseconds) {
      clock += milliseconds
      for (let iteration = 0; iteration < 25; iteration++) {
        const due = [...timers].filter(([, timer]) => timer.at <= clock)
        if (!due.length) break
        for (const [id, timer] of due) { timers.delete(id); timer.callback() }
        assert.ok(iteration < 24, 'Polling timers did not settle')
      }
      render()
    },
  }
}

test('a late poll from the previous BOT cannot replace current BOT requests', async t => {
  const inbox = mountInbox(t)
  const oldPoll = inbox.sent[0]
  inbox.switchBot('synthetic-bot-b')
  assert.ok(oldPoll.options.signal.aborted, 'Target cleanup must abort the old poll')
  assert.equal(inbox.sent[1].url, '/api/extensions/inputs?bot_id=synthetic-bot-b')
  inbox.sent[1].respond({ requests: [request('input-b', 'synthetic-bot-b')] })
  await inbox.flush()
  assert.deepEqual(inbox.ids(), ['input-b'])

  oldPoll.respond({ requests: [request('input-a')] })
  await inbox.flush()
  assert.deepEqual(inbox.ids(), ['input-b'])
  assert.equal(inbox.timerCount(), 1, 'The old completion must not add a polling timer')
  inbox.advance(1500)
  assert.equal(inbox.sent.length, 3)
  assert.equal(inbox.sent[2].url, '/api/extensions/inputs?bot_id=synthetic-bot-b')
})

test('an old BOT reply keeps its original run and cannot remove or refresh the new BOT requests', async t => {
  const inbox = mountInbox(t)
  inbox.sent[0].respond({ requests: [request('input-a')] })
  await inbox.flush()
  const completion = inbox.respond('input-a')
  const oldPost = inbox.sent[1]
  assert.equal(oldPost.method, 'POST')
  assert.equal(oldPost.url, '/api/extensions/inputs/input-a/respond')
  assert.deepEqual(JSON.parse(oldPost.options.body), {
    run_id: 'run-synthetic-bot-a', action: 'accept', content: { value: 'synthetic answer' },
  })

  inbox.switchBot('synthetic-bot-b')
  inbox.sent[2].respond({ requests: [request('input-b', 'synthetic-bot-b')] })
  await inbox.flush()
  const sentBeforeCompletion = inbox.sent.length
  oldPost.respond()
  await completion
  await inbox.flush()
  assert.deepEqual(inbox.ids(), ['input-b'])
  assert.equal(inbox.sent.length, sentBeforeCompletion, 'The stale reply must not refresh the new target')
  assert.equal(inbox.timerCount(), 1)
})

test('neither an older poll nor a stale refresh snapshot can resurrect a locally settled request', async t => {
  const inbox = mountInbox(t)
  const answered = request('input-a'), other = request('input-other')
  inbox.sent[0].respond({ requests: [answered, other] })
  await inbox.flush()
  inbox.advance(1500)
  const oldPoll = inbox.sent[1]
  const completion = inbox.respond('input-a')
  inbox.sent[2].respond()
  await completion
  await inbox.flush()
  assert.deepEqual(inbox.ids(), ['input-other'])
  assert.ok(oldPoll.options.signal.aborted, 'The response-triggered refresh must supersede the old poll')

  inbox.sent[3].respond({ requests: [answered, other] })
  await inbox.flush()
  assert.deepEqual(inbox.ids(), ['input-other'], 'A stale server snapshot must filter the settled request')
  oldPoll.respond({ requests: [answered, other] })
  await inbox.flush()
  assert.deepEqual(inbox.ids(), ['input-other'])
  assert.equal(inbox.timerCount(), 1, 'An obsolete read must not create another retry timer')
})

test('a failed poll retains visible requests and the next successful poll clears the error and resumes polling', async t => {
  const inbox = mountInbox(t)
  inbox.sent[0].respond({ requests: [request('input-before-failure')] })
  await inbox.flush()
  inbox.advance(1500)
  inbox.sent[1].reject()
  await inbox.flush()
  assert.deepEqual(inbox.ids(), ['input-before-failure'])
  assert.deepEqual(inbox.errors(), ['synthetic network failure'])
  assert.equal(inbox.timerCount(), 1, 'Network failure must release the poll and schedule exactly one retry')

  inbox.advance(1500)
  assert.equal(inbox.sent.length, 3, 'The retry must issue a new poll')
  inbox.sent[2].respond({ requests: [request('input-after-recovery')] })
  await inbox.flush()
  assert.deepEqual(inbox.ids(), ['input-after-recovery'])
  assert.deepEqual(inbox.errors(), [])
  assert.equal(inbox.timerCount(), 1)
  inbox.advance(1500)
  assert.equal(inbox.sent.length, 4, 'Successful recovery must resume regular polling')
  inbox.unmount()
  assert.ok(inbox.sent[3].options.signal.aborted, 'Unmount must abort the next pending poll')
})

for (const status of [401, 403]) {
  test(`HTTP ${status} clears requests and stops automatic polling`, async t => {
    const inbox = mountInbox(t)
    inbox.sent[0].respond({ requests: [request('input-before-denial')] })
    await inbox.flush()
    inbox.advance(1500)
    inbox.sent[1].respond({ detail: 'synthetic access denial' }, status)
    await inbox.flush()
    assert.deepEqual(inbox.ids(), [], 'An access denial must clear pending requests')

    const sentBeforeAdvance = inbox.sent.length
    inbox.advance(1500)
    await inbox.flush()
    assert.equal(inbox.sent.length, sentBeforeAdvance,
      `HTTP ${status} must stop polling; returning from try must not schedule another poll in finally`)
    assert.equal(inbox.timerCount(), 0)
  })
}

test('runId scopes input polling query for delegated runs', async t => {
  const inbox = mountInbox(t)
  inbox.sent[0].respond({ requests: [] }); await inbox.flush()
  const compiled = compiledComponent
  const runHooks = [], runEffects = [], runSent = []
  let c = 0
  const reactRun = {
    useState(init) { const idx = c++; if (!runHooks[idx]) runHooks[idx] = typeof init === 'function' ? init() : init; return [runHooks[idx], v => { runHooks[idx] = typeof v === 'function' ? v(runHooks[idx]) : v }] },
    useRef(init) { const idx = c++; if (!runHooks[idx]) runHooks[idx] = { current: init }; return runHooks[idx] },
    useEffect(fn) { runEffects.push(fn) },
  }
  const ex = {}
  compiled.runInNewContext({
    exports: ex, module: { exports: ex }, AbortController, setTimeout: () => 1, clearTimeout() {},
    require: id => id === 'react' ? reactRun : id === 'react/jsx-runtime' ? { jsx: () => null, jsxs: () => null } : id === '@/lib/auth' ? { getAccessToken: () => 'tok' } : { McpInputCard: 'McpInputCard' },
    fetch: (url) => { runSent.push(url); return new Promise(() => {}) },
  })
  c = 0; ex.McpInputInbox({ botId: 'root-bot', runId: 'run-sub-1' }); while (runEffects.length) runEffects.shift()()
  assert.equal(runSent[0], '/api/extensions/inputs?bot_id=root-bot&run_id=run-sub-1')
})
