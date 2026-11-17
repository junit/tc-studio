/**
 * State regressions over the actual SkillReviewPanel.tsx, compiled in memory
 * with the existing Vite dependency. No copied component logic or DOM library.
 *
 * Run from the repository root: rtk proxy node web/scripts/test-skill-review.mjs
 * The small hooks/JSX host controls effects and fetch response ordering; it is
 * not a browser renderer. All imports are external and explicitly stubbed, so
 * product auth, configuration, storage and network are never accessed.
 */
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { setImmediate as nextTurn } from 'node:timers/promises'
import { test } from 'node:test'
import vm from 'node:vm'
import { build } from 'vite'

const componentPath = fileURLToPath(new URL('../src/components/panels/agent/SkillReviewPanel.tsx', import.meta.url))
const built = await build({
  configFile: false,
  root: fileURLToPath(new URL('../', import.meta.url)),
  publicDir: false,
  logLevel: 'silent',
  build: {
    write: false,
    emptyOutDir: false,
    minify: false,
    sourcemap: false,
    lib: { entry: componentPath, formats: ['cjs'] },
    rollupOptions: { external: (_id, importer) => Boolean(importer) },
  },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(bundle => bundle.output)
assert.equal(output.length, 1, 'Expected one in-memory component chunk')
assert.equal(output[0].type, 'chunk')
const compiledComponent = new vm.Script(output[0].code, { filename: componentPath })

const ROOT = '/skill-packages/synthetic-review-asset'
const API_ROOT = '/api/extensions' + ROOT
const JOB = {
  id: 'synthetic-review-job', state: 'queued', created_at: 1,
  can_cancel: true, target: { script: 'scripts/example.py' }, result: null,
}
const PASSED = {
  ...JOB, state: 'succeeded', can_cancel: false,
  matches_target: true, matches_runtime: true,
  result: { status: 'passed', cases: [] },
}
const CANCELLED = { ...JOB, state: 'cancelled', can_cancel: false }

function mountPanel(t, overrides = {}) {
  const hooks = [], effects = [], requests = [], timers = new Map()
  const props = { root: ROOT, target: { version_id: 'version-one' }, scripts: ['scripts/example.py'], ...overrides }
  let cursor = 0, dirty = true, mounted = true, tree, timerId = 0

  function hook(kind, initialize) {
    const index = cursor++
    if (!hooks[index]) hooks[index] = { kind, ...initialize() }
    assert.equal(hooks[index].kind, kind, 'Hook order changed')
    return hooks[index]
  }

  const react = {
    useState(initial) {
      const slot = hook('state', () => ({ value: typeof initial === 'function' ? initial() : initial }))
      return [slot.value, update => {
        if (!mounted) return
        const value = typeof update === 'function' ? update(slot.value) : update
        if (!Object.is(value, slot.value)) { slot.value = value; dirty = true }
      }]
    },
    useRef(initial) { return hook('ref', () => ({ current: initial })) },
    useEffect(effect, dependencies) {
      const slot = hook('effect', () => ({ dependencies: undefined, cleanup: undefined }))
      if (dependencies === undefined || slot.dependencies === undefined
        || dependencies.length !== slot.dependencies.length
        || dependencies.some((value, index) => !Object.is(value, slot.dependencies[index]))) {
        effects.push(() => { slot.cleanup?.(); slot.cleanup = effect() })
        slot.dependencies = dependencies?.slice()
      }
    },
  }
  const jsx = (type, elementProps) => ({ type, props: elementProps || {} })
  const jsxRuntime = { jsx, jsxs: jsx, Fragment: Symbol('Fragment') }
  const modules = new Map([
    ['react', react], ['react/jsx-runtime', jsxRuntime],
    ['@/components/ui/button', { Button: 'button' }],
    ['@/components/common/CodeEditor', { CodeEditor: 'CodeEditor' }],
    ['@/components/common/ConfirmationDialog', { ConfirmationDialog: 'ConfirmationDialog' }],
    ['./ScriptSkillEditor', { ScriptSkillDirectTest: 'ScriptSkillDirectTest' }],
    ['@/lib/auth', { getAccessToken: () => 'synthetic-review-identity' }],
  ])
  const exports = {}
  compiledComponent.runInNewContext({
    exports, module: { exports },
    require(id) {
      assert.ok(modules.has(id), `Unstubbed component import: ${id}`)
      return modules.get(id)
    },
    AbortController, URLSearchParams, console,
    setTimeout(callback, delay) { const id = ++timerId; timers.set(id, { callback, delay }); return id },
    clearTimeout(id) { timers.delete(id) },
    fetch(url, init = {}) {
      assert.ok(typeof url === 'string' && url.startsWith('/api/extensions/'), 'Only synthetic extension requests are allowed')
      return new Promise(resolve => {
        const request = {
          url, method: init.method || 'GET', signal: init.signal, settled: false,
          payload: init.body ? JSON.parse(init.body) : undefined,
          respond(value, status = 200) {
            assert.ok(!request.settled, `Response already delivered: ${url}`)
            request.settled = true
            // Intentionally permit delivery after abort: correctness must also
            // cover a response already in flight when target cleanup happens.
            const snapshot = structuredClone(value)
            resolve({ ok: status >= 200 && status < 300, json: async () => snapshot })
          },
        }
        requests.push(request)
      })
    },
  })
  assert.equal(typeof exports.SkillReviewPanel, 'function')

  function render() {
    for (let iteration = 0; dirty || effects.length; iteration++) {
      assert.ok(iteration < 25, 'Component effects did not settle')
      dirty = false
      cursor = 0
      tree = exports.SkillReviewPanel(props)
      while (effects.length) effects.shift()()
    }
  }
  async function flush() { await nextTurn(); render() }
  function elements(node) {
    if (!node || typeof node !== 'object') return []
    return [node, ...[node.props.children].flat(Infinity).flatMap(child => elements(child))]
  }
  function text(node) {
    if (node === undefined || node === null || typeof node === 'boolean') return ''
    if (Array.isArray(node)) return node.map(text).join(' ')
    return typeof node === 'object' ? text(node.props.children) : String(node)
  }
  function button(label) {
    const matches = elements(tree).filter(node => node.type === 'button' && text(node.props.children) === label)
    assert.equal(matches.length, 1, `Expected one button: ${label}`)
    return matches[0]
  }
  async function click(label) {
    const selected = button(label)
    assert.ok(!selected.props.disabled, `Button is disabled: ${label}`)
    selected.props.onClick()
    render()
    await flush()
  }
  function pending(method, path) {
    const matches = requests.filter(request => !request.settled && request.method === method && request.url === path)
    assert.equal(matches.length, 1, `Expected one pending ${method} ${path}`)
    return matches[0]
  }
  function history() {
    const matches = requests.filter(request => !request.settled && request.method === 'GET'
      && request.url.startsWith(API_ROOT + '/validations?'))
    assert.equal(matches.length, 1, 'Expected one pending history request')
    return matches[0]
  }
  async function ready(canRun = true) {
    render()
    history().respond({ records: [] })
    await flush()
    assert.equal(Boolean(button('运行测试用例').props.disabled), !canRun)
  }
  t.after(() => {
    mounted = false
    for (const slot of hooks) if (slot.kind === 'effect') slot.cleanup?.()
    timers.clear()
  })
  return {
    ready, flush, click, pending, history, requests,
    text: () => text(tree).replace(/\s+/g, ' ').trim(),
    button,
    elements: () => elements(tree),
    changeTarget(version_id) { props.target = { version_id }; dirty = true; render() },
  }
}

test('cancelling while registration is pending cancels the returned job without executing it', async t => {
  const panel = mountPanel(t)
  await panel.ready()
  await panel.click('运行测试用例')
  const registration = panel.pending('POST', API_ROOT + '/validations')
  await panel.click('取消验证')
  registration.respond(JOB)
  await panel.flush()

  assert.equal(panel.requests.filter(request => request.url.endsWith('/execute')).length, 0,
    'A cancelled registration must never send an execute request')
  const cancellation = panel.pending('POST', '/api/extensions/validations/' + JOB.id + '/cancel')
  cancellation.respond(CANCELLED)
  await panel.flush()
  for (const request of panel.requests) {
    if (!request.settled && request.method === 'GET') request.respond({ records: [CANCELLED] })
  }
  await panel.flush()
  assert.ok(!panel.button('运行测试用例').props.disabled, 'Cancellation must release the busy state')
  assert.equal(panel.requests.filter(request => request.url.endsWith('/execute')).length, 0)
})

test('an empty script list shows guidance without an empty selector or execution controls', async t => {
  const panel = mountPanel(t, { scripts: [] })
  await panel.flush()
  assert.ok(panel.text().includes('此版本没有 scripts/ 脚本'))
  assert.ok(!panel.elements().some(node => node.type === 'select' || node.type === 'textarea'))
  assert.ok(!panel.text().includes('运行测试用例') && !panel.text().includes('Python 使用独立受控进程'))
  assert.equal(panel.requests.length, 0)
})

test('an older history response cannot overwrite the completed validation', async t => {
  const panel = mountPanel(t)
  await panel.ready()
  await panel.click('运行测试用例')
  panel.pending('POST', API_ROOT + '/validations').respond(JOB)
  await panel.flush()
  const execution = panel.pending('POST', '/api/extensions/validations/' + JOB.id + '/execute')

  await panel.click('刷新记录')
  const oldHistory = panel.history()
  execution.respond(PASSED)
  await panel.flush()
  const newerHistory = panel.requests.filter(request => !request.settled
    && request.method === 'GET' && request !== oldHistory)
  assert.equal(newerHistory.length, 1, 'Execution completion must refresh history')
  newerHistory[0].respond({ records: [PASSED] })
  await panel.flush()
  assert.ok(panel.text().includes('用例通过'))

  oldHistory.respond({ records: [{ ...JOB, state: 'running' }] })
  await panel.flush()
  assert.ok(panel.text().includes('用例通过'), 'A late snapshot must preserve the completed result')
  assert.ok(!panel.text().includes('执行中'), 'A late snapshot must not restore the running state')
  assert.ok(!panel.text().includes('取消此验证'), 'A late snapshot must not restore a cancellation action')
  assert.ok(!panel.button('运行测试用例').props.disabled)
})

test('history for a previous target cannot replace the newly selected target', async t => {
  const panel = mountPanel(t)
  await panel.ready()
  await panel.click('刷新记录')
  const oldHistory = panel.history()

  panel.changeTarget('version-two')
  await panel.flush()
  assert.ok(oldHistory.signal.aborted, 'Target cleanup must abort the old request')
  const newerHistory = panel.requests.filter(request => !request.settled
    && request.method === 'GET' && request !== oldHistory)
  assert.equal(newerHistory.length, 1)
  assert.equal(new URL(newerHistory[0].url, 'https://synthetic.invalid').searchParams.get('version_id'), 'version-two')
  newerHistory[0].respond({ records: [{ ...PASSED, id: 'version-two-result' }] })
  await panel.flush()

  oldHistory.respond({ records: [{ ...JOB, id: 'version-one-result', state: 'running' }] })
  await panel.flush()
  assert.ok(panel.text().includes('用例通过'), 'The current target result must remain visible')
  assert.ok(!panel.text().includes('执行中'), 'The previous target result must remain hidden')
  assert.ok(!panel.text().includes('取消此验证'))
  assert.ok(!panel.button('运行测试用例').props.disabled)
})

const SHELL_PROPS = {
  scripts: ['scripts/report.sh', 'scripts/example.py'],
  runtimes: { container_enabled: true, profiles: [{ id: 'bash', label: 'Bash', suffixes: ['.sh'] }] },
}
const SHELL_JOB = {
  ...JOB, target: { script: 'scripts/report.sh', version_id: 'version-one', digest: 'a'.repeat(64) },
  confirmation_digest: 'c'.repeat(64),
  runtime: { profile: 'bash', label: 'Bash', profile_fingerprint: 'b'.repeat(64), case_timeout_seconds: 5, total_timeout_seconds: 18 },
}

async function registerShell(panel) {
  await panel.ready()
  await panel.click('运行测试用例')
  const registration = panel.pending('POST', API_ROOT + '/validations')
  assert.equal(registration.payload.script, 'scripts/report.sh')
  registration.respond(SHELL_JOB)
  await panel.flush()
  assert.equal(panel.requests.filter(request => request.url.endsWith('/execute')).length, 0)
  assert.ok(panel.text().includes('确认运行 Bash'))
}

test('container validation confirms the exact registered runtime and immutable cases before execution', async t => {
  const panel = mountPanel(t, SHELL_PROPS)
  await registerShell(panel)
  assert.ok(panel.text().includes('单例最长 5 秒') && panel.text().includes('整组调度最长 18 秒'))
  await panel.click('确认并运行本次用例')
  const execution = panel.pending('POST', '/api/extensions/validations/' + JOB.id + '/execute')
  assert.equal(execution.payload.runtime_confirmation, SHELL_JOB.confirmation_digest)
  assert.deepEqual(execution.payload.cases, [{ name: '基本用例', arguments: {}, expected: null }])
  execution.respond({ ...SHELL_JOB, state: 'succeeded' })
  await panel.flush()
  panel.history().respond({ records: [{ ...SHELL_JOB, state: 'succeeded', can_cancel: false,
    result: { status: 'passed', cases: [{ name: '基本用例', status: 'passed', artifacts: { count: 1, bytes: 9 } }] } }] })
  await panel.flush()
  assert.ok(panel.text().includes('用例通过') && panel.text().includes('未加入会话'))
  assert.ok(!panel.text().includes('已清理'))
  assert.ok(!panel.button('运行测试用例').props.disabled)
})

for (const action of ['取消验证', '取消此验证']) test('cancelling a container confirmation releases its job without executing: ' + action, async t => {
  const panel = mountPanel(t, SHELL_PROPS)
  await registerShell(panel)
  await panel.click(action)
  panel.pending('POST', '/api/extensions/validations/' + JOB.id + '/cancel').respond(CANCELLED)
  await panel.flush()
  panel.history().respond({ records: [CANCELLED] })
  await panel.flush()
  assert.equal(panel.requests.filter(request => request.url.endsWith('/execute')).length, 0)
  assert.ok(!panel.text().includes('确认运行 Bash'))
  assert.ok(!panel.button('运行测试用例').props.disabled)
})

for (const runtimes of [null, { container_enabled: false, profiles: [] }, { container_enabled: true, profiles: [] }]) {
  test('unavailable container runtime preserves readable history but cannot start: ' + JSON.stringify(runtimes), async t => {
    const panel = mountPanel(t, { ...SHELL_PROPS, runtimes })
    await panel.ready(false)
    assert.ok(panel.text().includes(runtimes ? '没有启用的容器运行时' : '状态未知'))
    assert.equal(panel.requests.filter(request => request.method === 'POST').length, 0)
  })
}

test('double-clicking the container confirmation sends a single execute request', async t => {
  const panel = mountPanel(t, SHELL_PROPS)
  await registerShell(panel)
  const action = panel.button('确认并运行本次用例').props.onClick
  action(); action()
  await panel.flush()
  assert.equal(panel.requests.filter(request => request.url.endsWith('/execute')).length, 1)
})

test('repeated run events before rendering register only one validation', async t => {
  const panel = mountPanel(t)
  await panel.ready()
  const run = panel.button('运行测试用例').props.onClick
  run(); run()
  await panel.flush()
  assert.equal(panel.requests.filter(request => request.method === 'POST' && request.url === API_ROOT + '/validations').length, 1)
})

test('expired container execution reports the error and releases controls after cancellation', async t => {
  const panel = mountPanel(t, SHELL_PROPS)
  await registerShell(panel)
  await panel.click('确认并运行本次用例')
  panel.pending('POST', '/api/extensions/validations/' + JOB.id + '/execute').respond({ detail: '验证已经过期' }, 409)
  await panel.flush()
  panel.pending('POST', '/api/extensions/validations/' + JOB.id + '/cancel').respond(CANCELLED)
  await panel.flush()
  panel.history().respond({ records: [CANCELLED] })
  await panel.flush()
  assert.ok(panel.text().includes('验证已经过期'))
  assert.ok(!panel.button('运行测试用例').props.disabled)
})

test('failed confirmation cancellation remains retryable and never grants execution', async t => {
  const panel = mountPanel(t, SHELL_PROPS)
  await registerShell(panel)
  await panel.click('取消验证')
  panel.pending('POST', '/api/extensions/validations/' + JOB.id + '/cancel').respond({ detail: '取消暂不可用' }, 503)
  await panel.flush()
  assert.ok(panel.button('确认并运行本次用例').props.disabled)
  assert.ok(!panel.button('取消验证').props.disabled)
  await panel.click('取消验证')
  panel.pending('POST', '/api/extensions/validations/' + JOB.id + '/cancel').respond(CANCELLED)
  await panel.flush()
  panel.history().respond({ records: [CANCELLED] }); await panel.flush()
  assert.equal(panel.requests.filter(request => request.url.endsWith('/execute')).length, 0)
  assert.ok(!panel.button('运行测试用例').props.disabled)
})

test('a registration arriving after switching versions is cancelled without showing its confirmation', async t => {
  const panel = mountPanel(t, SHELL_PROPS)
  await panel.ready()
  await panel.click('运行测试用例')
  const registration = panel.pending('POST', API_ROOT + '/validations')
  panel.changeTarget('version-two'); await panel.flush()
  registration.respond(SHELL_JOB); await panel.flush()
  panel.pending('POST', '/api/extensions/validations/' + JOB.id + '/cancel').respond(CANCELLED)
  panel.history().respond({ records: [] }); await panel.flush()
  assert.ok(!panel.text().includes('确认运行 Bash'))
  assert.equal(panel.requests.filter(request => request.url.endsWith('/execute')).length, 0)
})
